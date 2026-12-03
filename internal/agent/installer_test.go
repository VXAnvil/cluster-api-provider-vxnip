package agent

import (
	"context"
	"encoding/json"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	api "github.com/VXAnvil/cluster-api-provider-vxnip/api/v1alpha1"
	corev1 "k8s.io/api/core/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

func TestUnboundInviteReservesFirstNodeAndAllowsDownloadResume(t *testing.T) {
	s, body, invitation := fixture(t)
	s.InstallerBundle = filepath.Join(t.TempDir(), "installer.tar.gz")
	if err := os.WriteFile(s.InstallerBundle, []byte("verified node bundle"), 0600); err != nil {
		t.Fatal(err)
	}
	key := client.ObjectKey{Namespace: s.Namespace, Name: "vxnip-invite-" + digest([]byte(invitation))[:40]}
	var invite corev1.Secret
	if err := s.Get(context.Background(), key, &invite); err != nil {
		t.Fatal(err)
	}
	delete(invite.Data, "machineID")
	if err := s.Update(context.Background(), &invite); err != nil {
		t.Fatal(err)
	}
	raw := exchange(t, s, "/v1/agent/bootstrap", invitation, body, http.StatusOK)
	var result map[string]any
	if err := json.Unmarshal(raw, &result); err != nil {
		t.Fatal(err)
	}
	if result["bundleSHA256"] != digest([]byte("verified node bundle")) {
		t.Fatalf("bundle hash not pinned: %s", raw)
	}
	// Reserving an install must not make an unprepared node allocatable.
	var hosts api.VXNIPHostList
	if err := s.List(context.Background(), &hosts); err != nil {
		t.Fatal(err)
	}
	if len(hosts.Items) != 0 {
		t.Fatal("an unprepared node became allocatable")
	}
	if err := s.Get(context.Background(), key, &invite); err != nil {
		t.Fatal(err)
	}
	if string(invite.Data["machineID"]) != body.Hardware.ID {
		t.Fatal("invitation did not bind identity")
	}
	invite.Data["expires"] = []byte(time.Now().Add(-time.Minute).UTC().Format(time.RFC3339))
	if err := s.Update(context.Background(), &invite); err != nil {
		t.Fatal(err)
	}
	exchange(t, s, "/v1/agent/bootstrap", invitation, body, http.StatusOK)
	other := body
	other.Hardware.ID = strings.Repeat("d", 64)
	exchange(t, s, "/v1/agent/bootstrap", invitation, other, http.StatusForbidden)
	other = body
	other.Credential = strings.Repeat("e", 64)
	exchange(t, s, "/v1/agent/bootstrap", invitation, other, http.StatusForbidden)
	exchange(t, s, "/v1/agent/enroll", invitation, body, http.StatusOK)
	if getHost(t, s, body).Spec.ConnectionMode != "Agent" {
		t.Fatal("node did not enroll")
	}
}

func TestExpiredUnclaimedInviteCannotStartInstaller(t *testing.T) {
	s, body, invitation := fixture(t)
	s.InstallerBundle = filepath.Join(t.TempDir(), "bundle")
	if err := os.WriteFile(s.InstallerBundle, []byte("bundle"), 0600); err != nil {
		t.Fatal(err)
	}
	var invite corev1.Secret
	key := client.ObjectKey{Namespace: s.Namespace, Name: "vxnip-invite-" + digest([]byte(invitation))[:40]}
	if err := s.Get(context.Background(), key, &invite); err != nil {
		t.Fatal(err)
	}
	invite.Data["expires"] = []byte(time.Now().Add(-time.Minute).UTC().Format(time.RFC3339))
	if err := s.Update(context.Background(), &invite); err != nil {
		t.Fatal(err)
	}
	exchange(t, s, "/v1/agent/bootstrap", invitation, body, http.StatusForbidden)
}

func TestUnscopedInviteCannotAdoptExistingHost(t *testing.T) {
	s, body, invitation := fixture(t)
	key := client.ObjectKey{Namespace: s.Namespace, Name: "vxnip-invite-" + digest([]byte(invitation))[:40]}
	var invite corev1.Secret
	if err := s.Get(context.Background(), key, &invite); err != nil {
		t.Fatal(err)
	}
	delete(invite.Data, "machineID")
	if err := s.Update(context.Background(), &invite); err != nil {
		t.Fatal(err)
	}
	host := &api.VXNIPHost{}
	host.Name = "host-" + body.Hardware.ID[:32]
	host.Spec.MachineID = body.Hardware.ID
	host.Spec.SSHTarget = "operator@existing"
	if err := s.Create(context.Background(), host); err != nil {
		t.Fatal(err)
	}
	exchange(t, s, "/v1/agent/enroll", invitation, body, http.StatusForbidden)
}
