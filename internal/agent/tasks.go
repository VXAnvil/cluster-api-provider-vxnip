// Package agent implements durable, outbound-only node control.
package agent

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"strings"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"

	api "github.com/VXAnvil/cluster-api-provider-vxnip/api/v1alpha1"
	"github.com/VXAnvil/cluster-api-provider-vxnip/internal/bootstrap"
)

const taskHostLabel = "vxnip.nvke.dev/agent-host"

func digest(data []byte) string {
	value := sha256.Sum256(data)
	return hex.EncodeToString(value[:])
}

// Runner persists a task before returning Pending. Reconciliation never waits
// on a network session, and a controller restart cannot lose an operation.
type Runner struct {
	client.Client
	Namespace string
	Legacy    bootstrap.Runner
}

func (r *Runner) Run(ctx context.Context, target string, request bootstrap.Request) error {
	if !strings.HasPrefix(target, "agent:") {
		if r.Legacy == nil {
			return fmt.Errorf("legacy SSH control is disabled; enroll the node Agent")
		}
		return r.Legacy.Run(ctx, target, request)
	}
	var host api.VXNIPHost
	if err := r.Get(ctx, client.ObjectKey{Name: strings.TrimPrefix(target, "agent:")}, &host); err != nil {
		return err
	}
	if host.Spec.ConnectionMode != "Agent" || host.Spec.MachineID != request.MachineID ||
		host.Status.Claim == nil || string(host.Status.Claim.UID) != request.OwnerUID {
		return fmt.Errorf("Agent task does not match the current host allocation")
	}
	if request.Action == "readdress-nvke" && !validAddressTask(&host, request) {
		return fmt.Errorf("address task does not match the coordinated recovery")
	}
	data, err := json.Marshal(request)
	if err != nil {
		return err
	}
	name := "vxnip-task-" + digest(data)[:48]
	var task corev1.Secret
	err = r.Get(ctx, client.ObjectKey{Namespace: r.Namespace, Name: name}, &task)
	if apierrors.IsNotFound(err) {
		task = corev1.Secret{
			ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: r.Namespace,
				Labels: map[string]string{taskHostLabel: host.Name},
				OwnerReferences: []metav1.OwnerReference{{APIVersion: api.GroupVersion.String(),
					Kind: "VXNIPHost", Name: host.Name, UID: host.UID}}},
			Data: map[string][]byte{"request": data, "digest": []byte(digest(data)),
				"machineID": []byte(request.MachineID), "ownerUID": []byte(request.OwnerUID), "phase": []byte("Pending")},
		}
		if err := r.Create(ctx, &task); err != nil && !apierrors.IsAlreadyExists(err) {
			return err
		}
		return bootstrap.ErrPending
	}
	if err != nil {
		return err
	}
	if string(task.Data["digest"]) != digest(data) || task.Labels[taskHostLabel] != host.Name ||
		string(task.Data["ownerUID"]) != request.OwnerUID || string(task.Data["machineID"]) != request.MachineID {
		return fmt.Errorf("Agent task identity mismatch")
	}
	switch string(task.Data["phase"]) {
	case "Complete":
		return nil
	case "Failed", "Cancelled":
		return fmt.Errorf("node Agent %s failed; inspect its local root-only journal", request.Action)
	default:
		return bootstrap.ErrPending
	}
}
