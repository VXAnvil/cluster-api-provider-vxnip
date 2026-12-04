package agent

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	api "github.com/VXAnvil/cluster-api-provider-vxnip/api/v1alpha1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

func retireRequest(s *Server, id, credential string) *httptest.ResponseRecorder {
	r := httptest.NewRequest(http.MethodPost, "/v1/agent/retire", strings.NewReader(`{"machineID":"`+id+`"}`))
	r.Header.Set("Authorization", "Bearer "+credential)
	w := httptest.NewRecorder()
	s.Handler().ServeHTTP(w, r)
	return w
}

func TestNodeRetirementRequiresReleasedClaimAndRevokesCredential(t *testing.T) {
	s, body, invite := fixture(t)
	exchange(t, s, "/v1/agent/enroll", invite, body, http.StatusOK)
	host := getHost(t, s, body)
	originalSpec := host.Spec
	host.Status.Claim = &api.HostClaim{Name: "allocated-worker", UID: types.UID("allocation-id")}
	if err := s.Status().Update(context.Background(), host); err != nil {
		t.Fatal(err)
	}
	if w := retireRequest(s, body.Hardware.ID, body.Credential); w.Code != http.StatusConflict {
		t.Fatalf("allocated retirement returned %d: %s", w.Code, w.Body.String())
	}
	if !getHost(t, s, body).Spec.AllowBootstrap {
		t.Fatal("an allocated retirement changed bootstrap eligibility")
	}
	host.Status.Claim = nil
	if err := s.Status().Update(context.Background(), host); err != nil {
		t.Fatal(err)
	}
	for i := 0; i < 2; i++ { // A lost success response can safely be retried.
		if w := retireRequest(s, body.Hardware.ID, body.Credential); w.Code != http.StatusOK {
			t.Fatalf("released retirement returned %d: %s", w.Code, w.Body.String())
		}
	}
	retired := getHost(t, s, body)
	if retired.Spec != originalSpec || retired.Annotations[api.AgentRetiredAnnotation] != "true" || s.authenticate(context.Background(), body.Hardware.ID, body.Credential) {
		t.Fatal("retired node can still allocate or authenticate")
	}
	exchange(t, s, "/v1/agent/check-in", body.Credential, body, http.StatusForbidden)
}

func TestNodeRetirementWaitsForPendingTasksAndRejectsRevokedCredentials(t *testing.T) {
	s, body, invite := fixture(t)
	exchange(t, s, "/v1/agent/enroll", invite, body, http.StatusOK)
	host := getHost(t, s, body)
	task := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: "pending", Namespace: s.Namespace,
		Labels: map[string]string{taskHostLabel: host.Name}}, Data: map[string][]byte{"phase": []byte("Pending")}}
	if err := s.Create(context.Background(), task); err != nil {
		t.Fatal(err)
	}
	if w := retireRequest(s, body.Hardware.ID, body.Credential); w.Code != http.StatusConflict {
		t.Fatalf("pending task retirement returned %d", w.Code)
	}
	if !s.authenticate(context.Background(), body.Hardware.ID, body.Credential) {
		t.Fatal("retirement revoked a node with pending work")
	}
	var identity corev1.Secret
	if err := s.Get(context.Background(), client.ObjectKey{Namespace: s.Namespace, Name: identityName(body.Hardware.ID)}, &identity); err != nil {
		t.Fatal(err)
	}
	identity.Data["revoked"] = []byte("true")
	if err := s.Update(context.Background(), &identity); err != nil {
		t.Fatal(err)
	}
	if w := retireRequest(s, body.Hardware.ID, body.Credential); w.Code != http.StatusForbidden {
		t.Fatalf("revoked credential retirement returned %d", w.Code)
	}
}
