package agent

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"strings"
	"testing"

	api "github.com/VXAnvil/cluster-api-provider-vxnip/api/v1alpha1"
	"github.com/VXAnvil/cluster-api-provider-vxnip/internal/bootstrap"
	"k8s.io/apimachinery/pkg/types"
)

func TestAllocatedAddressReportRetainsOriginalClaimUntilRecovery(t *testing.T) {
	s, body, invitation := fixture(t)
	exchange(t, s, "/v1/agent/enroll", invitation, body, http.StatusOK)
	host := getHost(t, s, body)
	uid := types.UID("12345678-1234-1234-1234-123456789abc")
	host.Status.Claim = &api.HostClaim{Name: "worker", Namespace: "default", UID: uid}
	if err := s.Status().Update(context.Background(), host); err != nil {
		t.Fatal(err)
	}
	body.NodeIP = "10.0.0.30"
	body.Hardware.Interfaces = json.RawMessage(`[{"name":"eth0","addresses":["10.0.0.30/24"]}]`)
	body.AddressRecoveryVersion = 1
	exchange(t, s, "/v1/agent/check-in", body.Credential, body, http.StatusOK)
	host = getHost(t, s, body)
	if host.Spec.NodeIP != "10.0.0.28" || host.Status.ReportedNodeIP != body.NodeIP || host.Status.DiscoveryReady || host.Status.Claim.UID != uid {
		t.Fatalf("address report bypassed allocation recovery: %+v", host)
	}
	host.Status.AddressRecovery = &api.HostAddressRecovery{ID: strings.Repeat("d", 32), FromIP: host.Spec.NodeIP, ToIP: body.NodeIP, OwnerUID: uid, Phase: "Prepared"}
	if err := s.Status().Update(context.Background(), host); err != nil {
		t.Fatal(err)
	}
	request := bootstrap.Request{Action: "readdress-nvke", MachineID: body.Hardware.ID, OwnerUID: string(uid),
		Address: &bootstrap.AddressPlan{ID: strings.Repeat("d", 32), FromIP: host.Spec.NodeIP, ToIP: body.NodeIP, Attempt: 1}}
	runner := &Runner{Client: s.Client, Namespace: s.Namespace}
	if err := runner.Run(context.Background(), "agent:"+host.Name, request); !errors.Is(err, bootstrap.ErrPending) {
		t.Fatal(err)
	}
	raw := exchange(t, s, "/v1/agent/check-in", body.Credential, body, http.StatusOK)
	var response struct {
		Task *command `json:"task"`
	}
	if err := json.Unmarshal(raw, &response); err != nil || response.Task == nil || response.Task.Request.Action != "readdress-nvke" || response.Task.Request.Address.Attempt != 1 {
		t.Fatalf("missing coordinated task: %s %v", raw, err)
	}
	request.Address.ToIP = "10.0.0.99"
	if err := runner.Run(context.Background(), "agent:"+host.Name, request); err == nil {
		t.Fatal("unreported address was accepted")
	}
}

func TestAddressTaskRequiresMatchingGenerationAndClaim(t *testing.T) {
	host := &api.VXNIPHost{Spec: api.VXNIPHostSpec{ConnectionMode: "Agent", ManagedAddress: true, NodeIP: "10.0.0.20"},
		Status: api.VXNIPHostStatus{ReportedNodeIP: "10.0.0.30", Claim: &api.HostClaim{UID: "claim"},
			AddressRecovery: &api.HostAddressRecovery{ID: strings.Repeat("a", 32), FromIP: "10.0.0.20", ToIP: "10.0.0.30", OwnerUID: "claim", Phase: "Prepared"}}}
	request := bootstrap.Request{Action: "readdress-nvke", OwnerUID: "claim", Address: &bootstrap.AddressPlan{ID: strings.Repeat("a", 32), FromIP: "10.0.0.20", ToIP: "10.0.0.30"}}
	if !validAddressTask(host, request) {
		t.Fatal("valid move rejected")
	}
	for _, mutate := range []func(*api.VXNIPHost){
		func(h *api.VXNIPHost) { h.Status.Claim.UID = "other" },
		func(h *api.VXNIPHost) { h.Status.ReportedNodeIP = "10.0.0.40" },
		func(h *api.VXNIPHost) { h.Status.AddressRecovery.Phase = "Verified" },
		func(h *api.VXNIPHost) { h.Status.AddressRecovery.ID = strings.Repeat("b", 32) },
	} {
		changed := host.DeepCopy()
		mutate(changed)
		if validAddressTask(changed, request) {
			t.Fatal("stale recovery accepted")
		}
	}
}
