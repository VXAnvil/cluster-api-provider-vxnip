package bootstrap

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"time"

	"github.com/VXAnvil/cluster-api-provider-vxnip/internal/discovery"
)

type Request struct {
	Action    string       `json:"action"`
	MachineID string       `json:"machineID"`
	OwnerUID  string       `json:"ownerUID"`
	Plan      *Plan        `json:"plan,omitempty"`
	Agent     *AgentPlan   `json:"agent,omitempty"`
	Address   *AddressPlan `json:"address,omitempty"`
}

// AddressPlan changes only an existing worker's owned address configuration.
type AddressPlan struct {
	ID      string `json:"id"`
	FromIP  string `json:"fromIP"`
	ToIP    string `json:"toIP"`
	Attempt int    `json:"attempt,omitempty"`
}

type Runner interface {
	Run(context.Context, string, Request) error
}

// ErrPending means a durable Agent task has not yet returned a receipt.
var ErrPending = errors.New("waiting for node Agent receipt")

type SSH struct{}

func (SSH) Run(ctx context.Context, target string, request Request) error {
	ctx, cancel := context.WithTimeout(ctx, 12*time.Minute)
	defer cancel()
	cmd, err := discovery.SSHCommand(ctx, target, "sudo -n /usr/local/sbin/vxnip-kubeadm")
	if err != nil {
		return err
	}
	data, err := json.Marshal(request)
	if err != nil {
		return err
	}
	cmd.Stdin = bytes.NewReader(data)
	// The kubeadm output can contain credentials. The remote helper keeps it
	// in a root-only log and returns an exit code without echoing the payload.
	if err := cmd.Run(); err != nil {
		return fmt.Errorf("remote bootstrap %s on %s: %w (check the helper and root-only log)", request.Action, target, err)
	}
	return nil
}
