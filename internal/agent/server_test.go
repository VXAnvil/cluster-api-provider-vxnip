package agent

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	api "github.com/VXAnvil/cluster-api-provider-vxnip/api/v1alpha1"
	"github.com/VXAnvil/cluster-api-provider-vxnip/internal/bootstrap"
	"github.com/VXAnvil/cluster-api-provider-vxnip/internal/discovery"
)

func fixture(t *testing.T) (*Server, report, string) {
	t.Helper()
	scheme := runtime.NewScheme()
	if err := corev1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	if err := api.SchemeBuilder.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	api.AddInfrastructureToScheme(scheme)
	invitation := strings.Repeat("b", 64)
	id := strings.Repeat("a", 64)
	invite := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: "vxnip-invite-" + digest([]byte(invitation))[:40], Namespace: "default"},
		Data: map[string][]byte{"machineID": []byte(id), "expires": []byte(time.Now().Add(time.Minute).UTC().Format(time.RFC3339))}}
	c := fake.NewClientBuilder().WithScheme(scheme).WithStatusSubresource(&api.VXNIPHost{}).WithObjects(invite).Build()
	s := &Server{Client: c, Namespace: "default"}
	body := report{NodeIP: "10.0.0.28", Credential: strings.Repeat("c", 64), Hardware: discovery.Hardware{
		ID: id, OS: "Ubuntu", LogicalCPUs: 12, Interfaces: json.RawMessage(`[{"addresses":["10.0.0.28/24"]}]`)}}
	return s, body, invitation
}

func exchange(t *testing.T, s *Server, path, credential string, body report, status int) []byte {
	t.Helper()
	data, err := json.Marshal(body)
	if err != nil {
		t.Fatal(err)
	}
	r := httptest.NewRequest(http.MethodPost, path, bytes.NewReader(data))
	r.Header.Set("Authorization", "Bearer "+credential)
	w := httptest.NewRecorder()
	s.Handler().ServeHTTP(w, r)
	if w.Code != status {
		t.Fatalf("%s: status=%d, want %d: %s", path, w.Code, status, w.Body.String())
	}
	return w.Body.Bytes()
}

func getHost(t *testing.T, s *Server, body report) *api.VXNIPHost {
	t.Helper()
	var host api.VXNIPHost
	if err := s.Get(context.Background(), client.ObjectKey{Name: "host-" + body.Hardware.ID[:32]}, &host); err != nil {
		t.Fatal(err)
	}
	return &host
}

func TestOutboundLifecycleSurvivesControllerRestart(t *testing.T) {
	ctx := context.Background()
	s, body, invitation := fixture(t)
	exchange(t, s, "/v1/agent/enroll", invitation, body, http.StatusOK)
	// A dropped enrollment response can be retried using the same identity.
	exchange(t, s, "/v1/agent/enroll", invitation, body, http.StatusOK)
	host := getHost(t, s, body)
	if host.Spec.ConnectionMode != "Agent" || host.Spec.SSHTarget != "" || !host.Status.DiscoveryReady {
		t.Fatalf("unexpected enrolled host: %+v", host)
	}
	uid := types.UID("12345678-1234-1234-1234-123456789abc")
	host.Status.Claim = &api.HostClaim{Namespace: "default", Name: "worker", UID: uid}
	if err := s.Status().Update(ctx, host); err != nil {
		t.Fatal(err)
	}
	machine := &api.VXNIPMachine{ObjectMeta: metav1.ObjectMeta{Name: "worker", Namespace: "default", UID: uid}}
	machine.SetGroupVersionKind(api.GroupVersion.WithKind("VXNIPMachine"))
	if err := s.Create(ctx, machine); err != nil {
		t.Fatal(err)
	}
	runner := &Runner{Client: s.Client, Namespace: s.Namespace}
	request := bootstrap.Request{Action: "apply-nvke", MachineID: body.Hardware.ID, OwnerUID: string(uid)}
	if err := runner.Run(ctx, "agent:"+host.Name, request); !errors.Is(err, bootstrap.ErrPending) {
		t.Fatalf("want Pending, got %v", err)
	}
	raw := exchange(t, s, "/v1/agent/check-in", body.Credential, body, http.StatusOK)
	var response struct {
		Task *command `json:"task"`
	}
	if err := json.Unmarshal(raw, &response); err != nil || response.Task == nil {
		t.Fatalf("missing task: %s", raw)
	}
	task := response.Task
	// A lost dispatch response returns the identical task; node receipts prevent replay.
	raw = exchange(t, s, "/v1/agent/check-in", body.Credential, body, http.StatusOK)
	if !bytes.Contains(raw, []byte(task.ID)) {
		t.Fatalf("task was lost: %s", raw)
	}
	body.Result = &receipt{ID: task.ID, Digest: strings.Repeat("d", 64), Success: true}
	exchange(t, s, "/v1/agent/check-in", body.Credential, body, http.StatusConflict)
	body.Result.Digest = task.Digest
	exchange(t, s, "/v1/agent/check-in", body.Credential, body, http.StatusOK)
	// A new controller instance consumes the durable success receipt.
	restarted := &Runner{Client: s.Client, Namespace: s.Namespace}
	if err := restarted.Run(ctx, "agent:"+host.Name, request); err != nil {
		t.Fatal(err)
	}
	var stored corev1.Secret
	if err := s.Get(ctx, client.ObjectKey{Namespace: s.Namespace, Name: task.ID}, &stored); err != nil {
		t.Fatal(err)
	}
	if _, found := stored.Data["request"]; found {
		t.Fatal("completed task retained bootstrap credentials")
	}
	body.Result = nil
	request.Action = "reset-nvke"
	if err := restarted.Run(ctx, "agent:"+host.Name, request); !errors.Is(err, bootstrap.ErrPending) {
		t.Fatal(err)
	}
	raw = exchange(t, s, "/v1/agent/check-in", body.Credential, body, http.StatusOK)
	if err := json.Unmarshal(raw, &response); err != nil || response.Task == nil || response.Task.Request.Action != "reset-nvke" {
		t.Fatalf("missing reset: %s", raw)
	}
	body.Result = &receipt{ID: response.Task.ID, Digest: response.Task.Digest, Success: true}
	exchange(t, s, "/v1/agent/check-in", body.Credential, body, http.StatusOK)
	if err := restarted.Run(ctx, "agent:"+host.Name, request); err != nil {
		t.Fatal(err)
	}
}

func TestIdentityScopeRevocationAndNoSSHFallback(t *testing.T) {
	s, body, invitation := fixture(t)
	wrong := body
	wrong.Hardware.ID = strings.Repeat("d", 64)
	exchange(t, s, "/v1/agent/enroll", invitation, wrong, http.StatusForbidden)
	exchange(t, s, "/v1/agent/enroll", invitation, body, http.StatusOK)
	wrong = body
	wrong.Credential = strings.Repeat("d", 64)
	exchange(t, s, "/v1/agent/enroll", invitation, wrong, http.StatusForbidden)
	exchange(t, s, "/v1/agent/check-in", strings.Repeat("e", 64), body, http.StatusForbidden)
	wrong = body
	wrong.NodeIP = "10.0.0.99"
	exchange(t, s, "/v1/agent/check-in", body.Credential, wrong, http.StatusBadRequest)
	var identity corev1.Secret
	if err := s.Get(context.Background(), client.ObjectKey{Namespace: s.Namespace, Name: identityName(body.Hardware.ID)}, &identity); err != nil {
		t.Fatal(err)
	}
	identity.Data["revoked"] = []byte("true")
	if err := s.Update(context.Background(), &identity); err != nil {
		t.Fatal(err)
	}
	exchange(t, s, "/v1/agent/check-in", body.Credential, body, http.StatusForbidden)
	runner := &Runner{Client: s.Client, Namespace: s.Namespace}
	if err := runner.Run(context.Background(), "ubuntu@worker", bootstrap.Request{}); err == nil {
		t.Fatal("SSH fallback was enabled")
	}
}

func TestAllocatedHostMigrationPreservesClaim(t *testing.T) {
	s, body, invitation := fixture(t)
	claim := &api.HostClaim{Namespace: "default", Name: "worker", UID: "original-allocation"}
	host := &api.VXNIPHost{ObjectMeta: metav1.ObjectMeta{Name: "host-" + body.Hardware.ID[:32]},
		Spec:   api.VXNIPHostSpec{MachineID: body.Hardware.ID, SSHTarget: "ubuntu@old", NodeIP: body.NodeIP, AllowBootstrap: true},
		Status: api.VXNIPHostStatus{Claim: claim}}
	if err := s.Create(context.Background(), host); err != nil {
		t.Fatal(err)
	}
	exchange(t, s, "/v1/agent/enroll", invitation, body, http.StatusOK)
	host = getHost(t, s, body)
	if host.Status.Claim == nil || *host.Status.Claim != *claim || host.Spec.ConnectionMode != "Agent" || host.Spec.SSHTarget != "" {
		t.Fatal("migration changed allocation")
	}
}

func TestAuthenticatedStatusDoesNotDispatchOrMutate(t *testing.T) {
	s, body, invitation := fixture(t)
	exchange(t, s, "/v1/agent/enroll", invitation, body, http.StatusOK)
	before := getHost(t, s, body)
	task := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: "pending-task", Namespace: s.Namespace, Labels: map[string]string{taskHostLabel: before.Name}}, Data: map[string][]byte{"phase": []byte("Pending")}}
	if err := s.Create(context.Background(), task); err != nil {
		t.Fatal(err)
	}
	r := httptest.NewRequest(http.MethodGet, "/v1/agent/status?machineID="+body.Hardware.ID, nil)
	r.Header.Set("Authorization", "Bearer "+body.Credential)
	w := httptest.NewRecorder()
	s.Handler().ServeHTTP(w, r)
	if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), `"verified":true`) {
		t.Fatalf("status failed: %d %s", w.Code, w.Body.String())
	}
	after := getHost(t, s, body)
	if after.ResourceVersion != before.ResourceVersion {
		t.Fatal("status endpoint changed the Host")
	}
	if err := s.Get(context.Background(), client.ObjectKeyFromObject(task), task); err != nil {
		t.Fatal(err)
	}
	if string(task.Data["phase"]) != "Pending" {
		t.Fatal("status endpoint dispatched a task")
	}
	r.Header.Set("Authorization", "Bearer "+strings.Repeat("d", 64))
	w = httptest.NewRecorder()
	s.Handler().ServeHTTP(w, r)
	if w.Code != http.StatusForbidden {
		t.Fatal("status endpoint accepted wrong credential")
	}
}
