package controllers

import (
	"context"
	"os"
	"strings"
	"testing"

	api "github.com/VXAnvil/cluster-api-provider-vxnip/api/v1alpha1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/envtest"
)

func TestAddressChangeAdmissionRequiresVerifiedOriginalClaim(t *testing.T) {
	if os.Getenv("KUBEBUILDER_ASSETS") == "" {
		t.Skip("set KUBEBUILDER_ASSETS for local API admission checks")
	}
	environment := &envtest.Environment{CRDDirectoryPaths: []string{"../../config/crd"}, ErrorIfCRDPathMissing: true}
	config, err := environment.Start()
	must(t, err)
	t.Cleanup(func() { must(t, environment.Stop()) })
	scheme := runtime.NewScheme()
	must(t, api.SchemeBuilder.AddToScheme(scheme))
	c, err := client.New(config, client.Options{Scheme: scheme})
	must(t, err)
	ctx := context.Background()
	host := &api.VXNIPHost{ObjectMeta: metav1.ObjectMeta{Name: "host-" + strings.Repeat("a", 32)},
		Spec: api.VXNIPHostSpec{MachineID: strings.Repeat("a", 64), ConnectionMode: "Agent", AllowBootstrap: true, ManagedAddress: true, NodeIP: "10.0.0.20"}}
	must(t, c.Create(ctx, host))
	for _, test := range []struct {
		name, phase, owner, reported string
		mutateIdentity               bool
	}{
		{"unverified", "Prepared", "original-claim", "10.0.0.30", false},
		{"wrong-claim", "Verified", "another-claim", "10.0.0.30", false},
		{"wrong-report", "Verified", "original-claim", "10.0.0.40", false},
		{"changed-identity", "Verified", "original-claim", "10.0.0.30", true},
	} {
		t.Run(test.name, func(t *testing.T) {
			must(t, c.Get(ctx, client.ObjectKeyFromObject(host), host))
			host.Status.Claim = &api.HostClaim{Namespace: "default", Name: "worker", UID: "original-claim"}
			host.Status.ReportedNodeIP = test.reported
			host.Status.AddressRecovery = &api.HostAddressRecovery{ID: strings.Repeat("b", 32), FromIP: "10.0.0.20", ToIP: "10.0.0.30", OwnerUID: types.UID(test.owner), Phase: test.phase}
			must(t, c.Status().Update(ctx, host))
			candidate := host.DeepCopy()
			candidate.Spec.NodeIP = "10.0.0.30"
			if test.mutateIdentity {
				candidate.Spec.MachineID = strings.Repeat("c", 64)
			}
			if err := c.Update(ctx, candidate); !apierrors.IsInvalid(err) {
				t.Fatalf("unverified move accepted: %v", err)
			}
		})
	}
	must(t, c.Get(ctx, client.ObjectKeyFromObject(host), host))
	host.Status.ReportedNodeIP = "10.0.0.30"
	host.Status.AddressRecovery = &api.HostAddressRecovery{ID: strings.Repeat("b", 32), FromIP: "10.0.0.20", ToIP: "10.0.0.30", OwnerUID: "original-claim", Phase: "Verified"}
	must(t, c.Status().Update(ctx, host))
	host.Spec.NodeIP = "10.0.0.30"
	must(t, c.Update(ctx, host))
}
