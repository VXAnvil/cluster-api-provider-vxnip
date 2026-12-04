package agent

import (
	"crypto/subtle"
	"encoding/json"
	"fmt"
	"net/http"

	api "github.com/VXAnvil/cluster-api-provider-vxnip/api/v1alpha1"
	"github.com/VXAnvil/cluster-api-provider-vxnip/internal/discovery"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/client-go/util/retry"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

// retire revokes a node's connection only after local allocation cleanup has
// been acknowledged. A resource-version-protected retirement annotation first
// prevents a new reservation from racing with credential retirement. Host spec
// allocation settings remain immutable under the published CRD's CEL rules.
func (s *Server) retire(w http.ResponseWriter, r *http.Request) {
	var body struct {
		MachineID string `json:"machineID"`
	}
	r.Body = http.MaxBytesReader(w, r.Body, 1024)
	decoder := json.NewDecoder(r.Body)
	decoder.DisallowUnknownFields()
	if decoder.Decode(&body) != nil || !discovery.ValidMachineID(body.MachineID) {
		http.Error(w, "invalid retirement request", http.StatusBadRequest)
		return
	}
	id := body.MachineID
	key := client.ObjectKey{Namespace: s.Namespace, Name: identityName(id)}
	var identity corev1.Secret
	if s.Get(r.Context(), key, &identity) != nil || string(identity.Data["machineID"]) != id ||
		subtle.ConstantTimeCompare(identity.Data["credentialHash"], []byte(digest([]byte(token(r))))) != 1 ||
		(string(identity.Data["revoked"]) == "true" && string(identity.Data["retired"]) != "true") {
		http.Error(w, "node identity rejected", http.StatusForbidden)
		return
	}
	hostKey := client.ObjectKey{Name: "host-" + id[:32]}
	var host api.VXNIPHost
	err := retry.RetryOnConflict(retry.DefaultRetry, func() error {
		if err := s.Get(r.Context(), hostKey, &host); err != nil {
			return err
		}
		if host.Spec.MachineID != id || host.Spec.ConnectionMode != "Agent" || host.Status.Claim != nil || !host.DeletionTimestamp.IsZero() {
			return fmt.Errorf("release the current allocation before retiring this node")
		}
		if host.Annotations[api.AgentRetiredAnnotation] == "true" {
			return nil
		}
		if host.Annotations == nil {
			host.Annotations = map[string]string{}
		}
		host.Annotations[api.AgentRetiredAnnotation] = "true"
		return s.Update(r.Context(), &host)
	})
	if err != nil {
		http.Error(w, "release the current allocation before retiring this node", http.StatusConflict)
		return
	}
	var tasks corev1.SecretList
	if s.List(r.Context(), &tasks, client.InNamespace(s.Namespace), client.MatchingLabels{taskHostLabel: host.Name}) != nil {
		http.Error(w, "retirement temporarily unavailable", http.StatusServiceUnavailable)
		return
	}
	for _, task := range tasks.Items {
		if phase := string(task.Data["phase"]); phase == "Pending" || phase == "Running" {
			http.Error(w, "wait for pending node tasks before retiring", http.StatusConflict)
			return
		}
	}
	err = retry.RetryOnConflict(retry.DefaultRetry, func() error {
		if err := s.Get(r.Context(), key, &identity); err != nil {
			return err
		}
		if subtle.ConstantTimeCompare(identity.Data["credentialHash"], []byte(digest([]byte(token(r))))) != 1 ||
			(string(identity.Data["revoked"]) == "true" && string(identity.Data["retired"]) != "true") {
			return fmt.Errorf("credential changed during retirement")
		}
		identity.Data["revoked"], identity.Data["retired"] = []byte("true"), []byte("true")
		return s.Update(r.Context(), &identity)
	})
	if err != nil {
		http.Error(w, "retirement temporarily unavailable", http.StatusServiceUnavailable)
		return
	}
	respond(w, map[string]bool{"retired": true})
}
