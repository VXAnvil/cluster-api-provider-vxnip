package agent

import (
	"context"
	"crypto/subtle"
	"crypto/tls"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/netip"
	"sort"
	"strings"
	"time"

	corev1 "k8s.io/api/core/v1"
	apiextensionsv1 "k8s.io/apiextensions-apiserver/pkg/apis/apiextensions/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/util/retry"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"

	api "github.com/VXAnvil/cluster-api-provider-vxnip/api/v1alpha1"
	"github.com/VXAnvil/cluster-api-provider-vxnip/internal/bootstrap"
	"github.com/VXAnvil/cluster-api-provider-vxnip/internal/discovery"
)

const hostFinalizer = "vxnip.infrastructure.cluster.x-k8s.io/host"

// Server shares the controller's direct Kubernetes client. Credentials and task
// payloads live in Secrets, never in Host status or HTTP logs.
type Server struct {
	client.Client
	Namespace, Address, CertFile, KeyFile string
	InstallerBundle                       string
}

type report struct {
	Hardware               discovery.Hardware `json:"hardware"`
	NodeIP                 string             `json:"nodeIP"`
	Credential             string             `json:"credential,omitempty"`
	Result                 *receipt           `json:"result,omitempty"`
	AddressRecoveryVersion int                `json:"addressRecoveryVersion,omitempty"`
}

type receipt struct {
	ID      string `json:"id"`
	Digest  string `json:"digest"`
	Success bool   `json:"success"`
}

type command struct {
	ID      string            `json:"id"`
	Digest  string            `json:"digest"`
	Request bootstrap.Request `json:"request"`
	Payload []byte            `json:"payload"`
}

func (s *Server) NeedLeaderElection() bool { return true }

func (s *Server) Start(ctx context.Context) error {
	server := &http.Server{Addr: s.Address, Handler: s.Handler(), ReadHeaderTimeout: 5 * time.Second,
		ReadTimeout: 15 * time.Second, WriteTimeout: 30 * time.Second, IdleTimeout: 60 * time.Second,
		MaxHeaderBytes: 16 * 1024, TLSConfig: &tls.Config{MinVersion: tls.VersionTLS12}}
	go func() {
		<-ctx.Done()
		shutdown, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		_ = server.Shutdown(shutdown)
	}()
	err := server.ListenAndServeTLS(s.CertFile, s.KeyFile)
	if errors.Is(err, http.ErrServerClosed) {
		return nil
	}
	return err
}

func (s *Server) Handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("POST /v1/agent/enroll", s.enroll)
	mux.HandleFunc("POST /v1/agent/check-in", s.checkIn)
	mux.HandleFunc("POST /v1/agent/bootstrap", s.bootstrap)
	mux.HandleFunc("GET /v1/agent/installer-bundle", s.installerBundle)
	mux.HandleFunc("GET /v1/agent/status", s.nodeStatus)
	mux.HandleFunc("POST /v1/agent/retire", s.retire)
	return mux
}

// nodeStatus observes an authenticated node without dispatching a task or
// modifying its inventory. Installers use it to verify existing installations.
func (s *Server) nodeStatus(w http.ResponseWriter, r *http.Request) {
	id := r.URL.Query().Get("machineID")
	if !discovery.ValidMachineID(id) || !s.authenticate(r.Context(), id, token(r)) {
		http.Error(w, "node identity rejected", http.StatusForbidden)
		return
	}
	var host api.VXNIPHost
	if err := s.Get(r.Context(), client.ObjectKey{Name: "host-" + id[:32]}, &host); err != nil {
		http.Error(w, "node registration unavailable", http.StatusServiceUnavailable)
		return
	}
	ready := host.DeletionTimestamp.IsZero() && host.Spec.ConnectionMode == "Agent" && host.Annotations[api.AgentRetiredAnnotation] != "true" && host.Status.DiscoveryReady &&
		host.Status.ObservedAt != nil && time.Since(host.Status.ObservedAt.Time) <= 2*time.Minute
	respond(w, map[string]any{"host": host.Name, "verified": ready, "observedAt": host.Status.ObservedAt,
		"allocated": host.Status.Claim != nil, "bootstrapAllowed": host.Spec.AllowBootstrap && host.Annotations[api.AgentRetiredAnnotation] != "true"})
}

func decode(w http.ResponseWriter, r *http.Request) (report, error) {
	var body report
	r.Body = http.MaxBytesReader(w, r.Body, 2*1024*1024)
	decoder := json.NewDecoder(r.Body)
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&body); err != nil {
		return body, err
	}
	if !discovery.ValidMachineID(body.Hardware.ID) || body.Hardware.OS == "" || body.Hardware.LogicalCPUs < 1 {
		return body, fmt.Errorf("invalid inventory")
	}
	addr, err := netip.ParseAddr(body.NodeIP)
	if err != nil || !addr.Is4() || !addr.IsGlobalUnicast() {
		return body, fmt.Errorf("invalid node IP")
	}
	var interfaces []struct {
		Addresses []string `json:"addresses"`
	}
	if err := json.Unmarshal(body.Hardware.Interfaces, &interfaces); err != nil {
		return body, err
	}
	for _, iface := range interfaces {
		for _, candidate := range iface.Addresses {
			if prefix, err := netip.ParsePrefix(candidate); err == nil && prefix.Addr() == addr {
				return body, nil
			}
		}
	}
	return body, fmt.Errorf("node IP is absent from local interfaces")
}

func token(r *http.Request) string {
	return strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
}
func identityName(id string) string { return "vxnip-agent-" + id[:32] }

func (s *Server) enroll(w http.ResponseWriter, r *http.Request) {
	body, err := decode(w, r)
	if err != nil || !discovery.ValidMachineID(body.Credential) || !discovery.ValidMachineID(token(r)) {
		http.Error(w, "invalid enrollment", http.StatusBadRequest)
		return
	}
	ctx := r.Context()
	credentialHash := digest([]byte(body.Credential))
	if err := s.bindInvitation(ctx, token(r), body); err != nil {
		http.Error(w, "invitation expired, already used, or identity differs", http.StatusForbidden)
		return
	}
	identity := corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: identityName(body.Hardware.ID), Namespace: s.Namespace},
		Data: map[string][]byte{"machineID": []byte(body.Hardware.ID), "credentialHash": []byte(credentialHash)}}
	if err := s.Create(ctx, &identity); apierrors.IsAlreadyExists(err) {
		var old corev1.Secret
		if err := s.Get(ctx, client.ObjectKeyFromObject(&identity), &old); err != nil ||
			string(old.Data["machineID"]) != body.Hardware.ID || string(old.Data["credentialHash"]) != credentialHash {
			http.Error(w, "node identity already enrolled; revoke explicitly before replacement", http.StatusConflict)
			return
		}
	} else if err != nil {
		http.Error(w, "identity storage unavailable", http.StatusServiceUnavailable)
		return
	}
	if err := s.publish(ctx, body, true); err != nil {
		http.Error(w, "host registration rejected; inspect manager journal", http.StatusConflict)
		return
	}
	respond(w, map[string]string{"host": "host-" + body.Hardware.ID[:32]})
}

func (s *Server) authenticate(ctx context.Context, id, credential string) bool {
	if !discovery.ValidMachineID(credential) {
		return false
	}
	var identity corev1.Secret
	if s.Get(ctx, client.ObjectKey{Namespace: s.Namespace, Name: identityName(id)}, &identity) != nil {
		return false
	}
	return string(identity.Data["machineID"]) == id && string(identity.Data["revoked"]) != "true" &&
		subtle.ConstantTimeCompare(identity.Data["credentialHash"], []byte(digest([]byte(credential)))) == 1
}

func (s *Server) publish(ctx context.Context, body report, enroll bool) error {
	name := "host-" + body.Hardware.ID[:32]
	return retry.RetryOnConflict(retry.DefaultRetry, func() error {
		var host api.VXNIPHost
		err := s.Get(ctx, client.ObjectKey{Name: name}, &host)
		if apierrors.IsNotFound(err) && enroll {
			host = api.VXNIPHost{ObjectMeta: metav1.ObjectMeta{Name: name, Finalizers: []string{hostFinalizer}},
				Spec: api.VXNIPHostSpec{MachineID: body.Hardware.ID, ConnectionMode: "Agent", NodeIP: body.NodeIP,
					AllowBootstrap: true, ManagedAddress: true}}
			if err := s.Create(ctx, &host); err != nil {
				return err
			}
		} else if err != nil {
			return err
		}
		if !host.DeletionTimestamp.IsZero() || host.Spec.MachineID != body.Hardware.ID || host.Annotations[api.AgentRetiredAnnotation] == "true" {
			return fmt.Errorf("host unavailable")
		}
		if host.Spec.ConnectionMode != "Agent" && !enroll {
			return fmt.Errorf("Agent transport not enrolled")
		}
		moving := host.Spec.NodeIP != body.NodeIP && host.Status.Claim != nil
		if moving && !host.Spec.ManagedAddress {
			return fmt.Errorf("allocated node address is not Agent-managed")
		}
		if host.Spec.ConnectionMode != "Agent" || host.Spec.NodeIP != body.NodeIP && !moving {
			host.Spec.ConnectionMode, host.Spec.SSHTarget = "Agent", ""
			host.Spec.NodeIP = body.NodeIP
			if err := s.Update(ctx, &host); err != nil {
				return err
			}
		}
		data, err := json.Marshal(body.Hardware)
		if err != nil {
			return err
		}
		now := metav1.Now()
		host.Status.Hardware, host.Status.ObservedAt = &apiextensionsv1.JSON{Raw: data}, &now
		host.Status.ObservedGeneration = host.Generation
		host.Status.ReportedNodeIP = body.NodeIP
		host.Status.AddressRecoveryVersion = body.AddressRecoveryVersion
		host.Status.DiscoveryReady, host.Status.DiscoveryReason = true, "Verified"
		host.Status.DiscoveryMessage = "Authenticated outbound Agent heartbeat and inventory received."
		if moving {
			host.Status.DiscoveryReady, host.Status.DiscoveryReason = false, "AddressChanged"
			host.Status.DiscoveryMessage = "Authenticated address change observed; original allocation retained until coordinated recovery is verified."
		}
		meta.SetStatusCondition(&host.Status.Conditions, metav1.Condition{Type: "DiscoveryReady", Status: metav1.ConditionTrue,
			Reason: host.Status.DiscoveryReason, Message: host.Status.DiscoveryMessage, ObservedGeneration: host.Generation})
		if moving {
			meta.SetStatusCondition(&host.Status.Conditions, metav1.Condition{Type: "DiscoveryReady", Status: metav1.ConditionFalse,
				Reason: host.Status.DiscoveryReason, Message: host.Status.DiscoveryMessage, ObservedGeneration: host.Generation})
		}
		controllerutil.AddFinalizer(&host, hostFinalizer)
		return s.Status().Update(ctx, &host)
	})
}

func (s *Server) checkIn(w http.ResponseWriter, r *http.Request) {
	body, err := decode(w, r)
	if err != nil {
		http.Error(w, "invalid heartbeat", http.StatusBadRequest)
		return
	}
	ctx := r.Context()
	if !s.authenticate(ctx, body.Hardware.ID, token(r)) {
		http.Error(w, "Agent authentication rejected", http.StatusForbidden)
		return
	}
	if err := s.publish(ctx, body, false); err != nil {
		http.Error(w, "host update rejected", http.StatusConflict)
		return
	}
	var host api.VXNIPHost
	if err := s.Get(ctx, client.ObjectKey{Name: "host-" + body.Hardware.ID[:32]}, &host); err != nil {
		http.Error(w, "host unavailable", http.StatusServiceUnavailable)
		return
	}
	if body.Result != nil {
		if err := s.record(ctx, &host, *body.Result); err != nil {
			http.Error(w, "receipt rejected", http.StatusConflict)
			return
		}
	}
	task, err := s.next(ctx, &host)
	if err != nil {
		http.Error(w, "task storage unavailable", http.StatusServiceUnavailable)
		return
	}
	respond(w, map[string]any{"task": task})
}

func owns(host *api.VXNIPHost, task *corev1.Secret) bool {
	return task.Labels[taskHostLabel] == host.Name && string(task.Data["machineID"]) == host.Spec.MachineID &&
		host.Status.Claim != nil && string(task.Data["ownerUID"]) == string(host.Status.Claim.UID)
}

func (s *Server) record(ctx context.Context, host *api.VXNIPHost, result receipt) error {
	if !strings.HasPrefix(result.ID, "vxnip-task-") {
		return fmt.Errorf("invalid receipt")
	}
	return retry.RetryOnConflict(retry.DefaultRetry, func() error {
		var task corev1.Secret
		if err := s.Get(ctx, client.ObjectKey{Namespace: s.Namespace, Name: result.ID}, &task); err != nil {
			return err
		}
		// A receipt can be retried after the controller has released the old
		// claim; completed receipts remain bound to their original host/digest.
		if task.Labels[taskHostLabel] != host.Name || string(task.Data["machineID"]) != host.Spec.MachineID ||
			string(task.Data["digest"]) != result.Digest {
			return fmt.Errorf("receipt identity differs")
		}
		phase := "Failed"
		if result.Success {
			phase = "Complete"
		}
		old := string(task.Data["phase"])
		if old == "Complete" || old == "Failed" {
			if old != phase {
				return fmt.Errorf("receipt already finalized")
			}
			return nil
		}
		if old != "Running" || !owns(host, &task) {
			return fmt.Errorf("task not running for this allocation")
		}
		task.Data["phase"] = []byte(phase)
		delete(task.Data, "request") // Do not retain bootstrap Secrets after receipt.
		return s.Update(ctx, &task)
	})
}

func (s *Server) next(ctx context.Context, host *api.VXNIPHost) (*command, error) {
	var tasks corev1.SecretList
	if err := s.List(ctx, &tasks, client.InNamespace(s.Namespace), client.MatchingLabels{taskHostLabel: host.Name}); err != nil {
		return nil, err
	}
	sort.Slice(tasks.Items, func(i, j int) bool { return tasks.Items[i].CreationTimestamp.Before(&tasks.Items[j].CreationTimestamp) })
	for i := range tasks.Items {
		task := &tasks.Items[i]
		phase := string(task.Data["phase"])
		if (phase != "Pending" && phase != "Running") || !owns(host, task) {
			continue
		}
		var request bootstrap.Request
		if err := json.Unmarshal(task.Data["request"], &request); err != nil {
			return nil, err
		}
		if digest(task.Data["request"]) != string(task.Data["digest"]) || request.OwnerUID != string(host.Status.Claim.UID) ||
			request.MachineID != host.Spec.MachineID {
			return nil, fmt.Errorf("task content identity differs")
		}
		if strings.HasPrefix(request.Action, "apply") && host.Status.ReportedNodeIP != "" && host.Status.ReportedNodeIP != host.Spec.NodeIP {
			continue // A changing address must not run an old bootstrap plan.
		}
		if request.Action == "readdress-nvke" && !validAddressTask(host, request) {
			return nil, fmt.Errorf("address recovery no longer matches the current claim and reported address")
		}
		// An apply that has not started must not run after allocation deletion.
		if phase == "Pending" && strings.HasPrefix(request.Action, "apply") {
			var machine api.VXNIPMachine
			machine.SetGroupVersionKind(api.GroupVersion.WithKind("VXNIPMachine"))
			err := s.Get(ctx, client.ObjectKey{Namespace: host.Status.Claim.Namespace, Name: host.Status.Claim.Name}, &machine)
			if apierrors.IsNotFound(err) {
				machine.SetGroupVersionKind(api.InfrastructureGroupVersion.WithKind("VXNIPMachine"))
				err = s.Get(ctx, client.ObjectKey{Namespace: host.Status.Claim.Namespace, Name: host.Status.Claim.Name}, &machine)
			}
			if err != nil {
				return nil, err
			}
			if machine.UID != host.Status.Claim.UID || !machine.DeletionTimestamp.IsZero() {
				task.Data["phase"] = []byte("Cancelled")
				delete(task.Data, "request")
				if err := s.Update(ctx, task); err != nil {
					return nil, err
				}
				continue
			}
		}
		task.Data["phase"] = []byte("Running")
		if err := s.Update(ctx, task); err != nil {
			return nil, err
		}
		return &command{ID: task.Name, Digest: string(task.Data["digest"]), Request: request, Payload: task.Data["request"]}, nil
	}
	return nil, nil
}

func respond(w http.ResponseWriter, body any) {
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(body)
}
