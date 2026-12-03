# Outbound node Agent

VXNIP's Agent path registers nodes through authenticated HTTPS. The controller writes durable tasks into Kubernetes Secrets; a node polls for its own tasks, calls the existing root-owned `vxnip-kubeadm` helper locally, and uploads a receipt. There is no incoming Agent listener on the node and no SSH fallback for an Agent host. The node owner authorizes a local root service once; no `NOPASSWD` rule is needed.

This replaces VXNIP's transport for inventory and allocation lifecycle operations. NVKE still uses its existing Agent/SPIRE protocols, and Kubernetes requires the existing control-plane and inter-node network paths. The HTTPS polling channel does not tunnel Pod traffic or replace the cluster's network.

## Existing-site migration

Build the controller for the manager's native Linux architecture. For AMD64:

```sh
CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -trimpath -o vxnip-controller ./cmd/vxnip-controller
```

Transfer the source's install scripts, generated CRDs, and binary to the manager. On the manager, run the one-time installation using its existing management state directory (the directory containing `site`, `bundle`, and `management.kubeconfig`):

```sh
sudo bash scripts/install-agent-manager.sh /path/to/site ./vxnip-controller 192.168.50.10
```

The installer validates the CRDs against the API before applying them, installs a separate controller binary and systemd drop-in, and listens on `https://192.168.50.10:19443`. It disables the old SSH enrollment service and management-side SSH identity recovery timer. Existing cluster/Node/allocation identities are preserved. Enroll all existing hosts, including Docker control-plane hosts, before changing allocations. While a legacy host has not enrolled, its existing workload keeps running but its inventory cannot be refreshed by the new controller.

The server certificate is copied to each node's invitation directory as `ca.crt` and used as its explicit TLS trust anchor. The generated certificate expires after 90 days; renew and redistribute trust through an administrator-controlled channel before expiry. No insecure TLS mode is implemented.

## Enroll a prepared machine

Prepare the local container runtime, CNI, kubeadm/NVKE dependencies and root-owned helper first. Existing prepared nodes can install the Agent without resetting their allocation. The initial installer changes neither Kubernetes membership nor the driver/runtime.

For an unallocated machine, the local preparation wrapper uses the pinned worker artifacts and skips Provider SSH keys, SSH users and sudoers rules:

```sh
sudo bash scripts/prepare-agent-node.sh baremetal --check /path/to/verified-artifacts
sudo bash scripts/prepare-agent-node.sh baremetal --apply /path/to/verified-artifacts
# Or, inside a clean dedicated VM:
sudo bash scripts/prepare-agent-node.sh vm --apply /path/to/verified-artifacts
```

The bare-metal path preserves the shared Docker/containerd runtime and existing NVIDIA driver and creates the existing isolated NVKE runtime. Its prerequisites, clean-node checks and optional storage directory still apply. GPU/CDI preparation remains the documented explicit opt-in. Never run clean-node preparation on an allocated machine merely to install the Agent.

Get the VXNIP identity hash and a local routable IPv4 address on the node. The hash uses the fixed `vxnip:` namespace:

```sh
python3 -c 'import hashlib,pathlib; print(hashlib.sha256(("vxnip:"+pathlib.Path("/etc/machine-id").read_text().strip()).encode()).hexdigest())'
```

On the manager, select its management kubeconfig, then issue an invitation bound to that exact identity:

```sh
export KUBECONFIG=/path/to/site/management.kubeconfig
python3 scripts/issue-agent-invitation.py \
  --machine-id FULL_64_CHARACTER_HASH --node-ip 192.168.50.11 \
  --endpoint https://192.168.50.10:19443 \
  --ca-file /path/to/site/agent-control/ca.crt \
  --output /private/node-invitation
```

Transfer the invitation privately to the named machine and install there:

```sh
sudo bash scripts/install-node-agent.sh /private/node-invitation
```

An invitation expires after 15 minutes and binds to the node-generated credential on first use. Interrupted enrollment retries with the same durable credential. A different credential cannot reuse the invitation or overwrite an existing identity. The node removes the invitation from its installed configuration after enrollment. A persistent random credential, hashed in a management Secret, authenticates subsequent polls over verified TLS. This is bearer authentication; it is not Teleport or mTLS attestation.

The node reports inventory every five seconds, including while a helper is running. Its Host has `spec.connectionMode: Agent`, no `sshTarget`, and a `Verified` discovery condition. Hosts without a fresh heartbeat become `AgentOffline` after two minutes and cannot acquire new allocations. A stale/offline node retains its current allocation.

## Allocation, departure and failures

Create/scale the existing CAPI or NVKE pool normally. The Host claim binds a task to the physical identity and the allocation's Kubernetes UID. The task supports only `apply`, `apply-nvke`, `reset`, and `reset-nvke`. It never carries a shell command. Bootstrap configuration stays in a Secret and is removed from the task after its final receipt.

Deleting/scaling down a Machine queues a local reset. Its finalizer and Host claim remain until a successful Agent receipt arrives. An offline Agent or failed reset cannot release the machine. A pending apply is cancelled if its Machine is deleted before dispatch. A dispatched operation completes before the Agent accepts another operation.

Task IDs are hashes of the complete request. Controller restarts read the same Secret. Node receipts and private helper logs live in `/var/lib/vxnip-agent`; a lost HTTP acknowledgment returns the saved receipt without rerunning the helper. After a node process crash, only a matching committed helper state or retired reset marker can prove completion. An ambiguous operation is reported failed and retains ownership for inspection; it is not replayed automatically.

Inspect without displaying bootstrap payloads:

```sh
systemctl status vxnip-node-agent
journalctl -u vxnip-node-agent -n 30
kubectl get vxniphosts
kubectl get secrets -l vxnip.nvke.dev/agent-host=HOST_NAME \
  -o custom-columns=NAME:.metadata.name,PHASE:.data.phase
```

The phase in that Secret listing is base64 encoded. Decode only the phase field if needed; do not dump task Secrets or installed Agent configurations into shared logs. Investigate a failed operation locally before resetting its Machine. An unavailable node intentionally blocks departure rather than freeing an uncleared host.

Revoke an identity by patching `stringData.revoked: 'true'` on `vxnip-agent-<first-32-identity-characters>` in the configured Agent namespace. Revocation prevents inventory and task exchanges; it does not silently reset/release the host. Re-enrollment with a replacement credential requires explicitly retiring the old identity and issuing a new machine-bound invitation.

## Legacy compatibility

`VXNIP_ENABLE_LEGACY_SSH=1` explicitly enables the old discovery/helper backend for existing SSH hosts. An Agent host never falls back to it. The historical `init-nvke-management.sh`, enrollment scripts and pinned cluster-creation executor still select that backend explicitly; their published runtime archives have not been rewritten. Use this Agent installer for the new path. New Agent deployments do not need a Provider SSH key or host `NOPASSWD` rule.

Agent control requires the controller's existing Host/status privileges plus Secret get/list/create/update permissions in `VXNIP_AGENT_NAMESPACE` (default `default`). Set `VXNIP_AGENT_LISTEN_ADDR`, `VXNIP_AGENT_TLS_CERT`, and `VXNIP_AGENT_TLS_KEY` when deploying without the supplied systemd installer. Agent HTTP serving runs only on the elected controller leader.
