package controllers

import (
	"context"
	"strings"
	"testing"
	"time"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	api "github.com/VXAnvil/cluster-api-provider-vxnip/api/v1alpha1"
	"github.com/VXAnvil/cluster-api-provider-vxnip/internal/bootstrap"
)

func TestOfflineAgentRetainsClaimWithoutSSH(t *testing.T) {
	ctx := context.Background()
	scheme := runtime.NewScheme()
	must(t, api.SchemeBuilder.AddToScheme(scheme))
	observed := metav1.NewTime(time.Now().Add(-3 * time.Minute))
	host := &api.VXNIPHost{ObjectMeta: metav1.ObjectMeta{Name: "host-" + strings.Repeat("a", 32), Finalizers: []string{hostFinalizer}},
		Spec:   api.VXNIPHostSpec{MachineID: strings.Repeat("a", 64), ConnectionMode: "Agent"},
		Status: api.VXNIPHostStatus{ObservedAt: &observed, DiscoveryReady: true, Claim: &api.HostClaim{Namespace: "default", Name: "worker", UID: "allocation"}}}
	c := fake.NewClientBuilder().WithScheme(scheme).WithStatusSubresource(host).WithObjects(host).Build()
	// A nil discovery backend would panic if Agent hosts tried to use SSH.
	r := HostReconciler{Client: c}
	_, err := r.Reconcile(ctx, request(host))
	must(t, err)
	must(t, c.Get(ctx, client.ObjectKeyFromObject(host), host))
	if host.Status.DiscoveryReady || host.Status.DiscoveryReason != "AgentOffline" || host.Status.Claim == nil || host.Status.Claim.UID != "allocation" {
		t.Fatalf("offline Agent lost ownership or remained allocatable: %+v", host.Status)
	}
}

func TestPendingAgentResetKeepsFinalizerUntilReceipt(t *testing.T) {
	ctx := context.Background()
	scheme := runtime.NewScheme()
	must(t, api.SchemeBuilder.AddToScheme(scheme))
	machine := &api.VXNIPMachine{ObjectMeta: metav1.ObjectMeta{Name: "worker", Namespace: "default", UID: "allocation", Finalizers: []string{machineFinalizer}},
		Spec:   api.VXNIPMachineSpec{HostRef: "host-" + strings.Repeat("b", 32), BootstrapMode: "NVKE"},
		Status: api.VXNIPMachineStatus{Phase: "Provisioned", BootstrapStarted: true}}
	host := &api.VXNIPHost{ObjectMeta: metav1.ObjectMeta{Name: machine.Spec.HostRef, Finalizers: []string{hostFinalizer}},
		Spec:   api.VXNIPHostSpec{MachineID: strings.Repeat("b", 64), ConnectionMode: "Agent"},
		Status: api.VXNIPHostStatus{Claim: &api.HostClaim{Namespace: machine.Namespace, Name: machine.Name, UID: machine.UID}}}
	c := fake.NewClientBuilder().WithScheme(scheme).WithStatusSubresource(host, machine).WithObjects(host, machine).Build()
	must(t, c.Delete(ctx, machine))
	r := MachineReconciler{Client: c, Bootstrap: kubeadmFunc(func(_ context.Context, target string, req bootstrap.Request) error {
		if target != "agent:"+host.Name || req.Action != "reset-nvke" || req.OwnerUID != "allocation" {
			t.Fatalf("wrong transport or request: %s %+v", target, req)
		}
		return bootstrap.ErrPending
	})}
	result, err := r.Reconcile(ctx, request(machine))
	must(t, err)
	must(t, c.Get(ctx, client.ObjectKeyFromObject(machine), machine))
	must(t, c.Get(ctx, client.ObjectKeyFromObject(host), host))
	if result.RequeueAfter == 0 || host.Status.Claim == nil || len(machine.Finalizers) == 0 || !machine.Status.BootstrapStarted || machine.Status.Reason == "ResetFailed" {
		t.Fatalf("pending Agent receipt released ownership: %+v", machine.Status)
	}
}

func TestRetiredAgentCannotAcquireEvenAnUnbootstrappedReservation(t *testing.T) {
	ctx := context.Background()
	scheme := runtime.NewScheme()
	must(t, api.SchemeBuilder.AddToScheme(scheme))
	observed := metav1.Now()
	host := &api.VXNIPHost{ObjectMeta: metav1.ObjectMeta{Name: "retired", Finalizers: []string{hostFinalizer},
		Annotations: map[string]string{api.AgentRetiredAnnotation: "true"}},
		Spec:   api.VXNIPHostSpec{MachineID: strings.Repeat("a", 64), ConnectionMode: "Agent"},
		Status: api.VXNIPHostStatus{ObservedAt: &observed, DiscoveryReady: true}}
	machine := &api.VXNIPMachine{ObjectMeta: metav1.ObjectMeta{Name: "worker", Namespace: "default", UID: "new-allocation"},
		Spec: api.VXNIPMachineSpec{HostRef: host.Name}}
	c := fake.NewClientBuilder().WithScheme(scheme).WithStatusSubresource(host, machine).WithObjects(host, machine).Build()
	r := MachineReconciler{Client: c}
	_, err := r.Reconcile(ctx, request(machine))
	must(t, err)
	must(t, c.Get(ctx, client.ObjectKeyFromObject(host), host))
	must(t, c.Get(ctx, client.ObjectKeyFromObject(machine), machine))
	if host.Status.Claim != nil || machine.Status.Reason != "HostRetired" {
		t.Fatalf("retired Agent acquired a reservation: %+v", machine.Status)
	}
}
