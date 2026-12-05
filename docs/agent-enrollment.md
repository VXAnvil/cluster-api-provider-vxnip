# Outbound node Agent

VXNIP's Agent path registers nodes through authenticated HTTPS. The controller writes durable tasks into Kubernetes Secrets; a node polls for its own tasks, calls the existing root-owned `vxnip-kubeadm` helper locally, and uploads a receipt. There is no incoming Agent listener on the node and no SSH fallback for an Agent host. The node owner authorizes a local root service once; no `NOPASSWD` rule is needed.

This replaces VXNIP's transport for inventory and allocation lifecycle operations. NVKE still uses its existing Agent/SPIRE protocols, and Kubernetes requires the existing control-plane and inter-node network paths. The HTTPS polling channel does not tunnel Pod traffic or replace the cluster's network.

The installers that set up a manager and enroll nodes live in [vxnip-utils](https://github.com/VXAnvil/vxnip-utils). See its [Agent installation guide](https://github.com/VXAnvil/vxnip-utils/blob/main/docs/agent-enrollment.md) for the commands. This page describes what the Provider serves and what an installer must provide.

## Enrollment and polling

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

`VXNIP_ENABLE_LEGACY_SSH=1` explicitly enables the old discovery/helper backend for existing SSH hosts. An Agent host never falls back to it. The historical management initialization script, enrollment scripts and pinned cluster-creation executor in vxnip-utils still select that backend explicitly; their published runtime archives have not been rewritten. Use the Agent installers for the new path. New Agent deployments do not need a Provider SSH key or host `NOPASSWD` rule.

Agent control requires the controller's existing Host/status privileges plus Secret get/list/create/update permissions in `VXNIP_AGENT_NAMESPACE` (default `default`). Set `VXNIP_AGENT_LISTEN_ADDR`, `VXNIP_AGENT_TLS_CERT`, and `VXNIP_AGENT_TLS_KEY` when deploying without the supplied systemd installer; see [Run the controller](development.md#run-the-controller). Agent HTTP serving runs only on the elected controller leader.

## Installer bundle and invitation contract

The controller serves these routes over HTTPS on `VXNIP_AGENT_LISTEN_ADDR`:

| Route | Use |
| --- | --- |
| `POST /v1/agent/enroll` | First registration with an invitation |
| `POST /v1/agent/check-in` | Inventory report, task poll and receipt upload |
| `POST /v1/agent/bootstrap` | Claim an invitation and get the installer bundle's metadata |
| `GET /v1/agent/installer-bundle` | Download the installer bundle |
| `GET /v1/agent/status` | Read-only online status for an enrolled node |
| `POST /v1/agent/retire` | Retire a released Agent connection |

### Bootstrap response

`POST /v1/agent/bootstrap` takes the invitation token as `Authorization: Bearer <token>` and a JSON body with `hardware` (the probe output), `nodeIP` and a 64-character hex `credential` generated by the node. `nodeIP` must be a global unicast IPv4 address that appears in `hardware.interfaces`. Unknown fields are rejected, and a malformed body returns a plain 400. On success it binds the invitation to that credential and returns:

```json
{"schema": 1, "bundlePath": "/v1/agent/installer-bundle", "bundleSHA256": "<hex>", "bundleSize": 12345, "sessionSeconds": 7200}
```

An installer must reject any other `schema` or `bundlePath`, download `bundlePath`, and check the size and SHA-256 before it unpacks anything. A rejected invitation returns `{"reason": ...}` with one of `InvalidInvitation`, `InvitationExpired`, `InvitationUsed`, `ExistingHost` or `ManagerUnavailable`.

### Installer bundle

The bundle is a gzip-compressed tar file at the path in `VXNIP_AGENT_INSTALLER_BUNDLE` (or `vxnip-agent-server --bundle`). The Provider reads it on each request and does not look inside it. It must be non-empty and at most 4 MiB. Otherwise bootstrap returns 503 and the download returns 404. The bundle carries no site credentials; its download needs no token.

The bundle holds these four Provider files at their repository paths. Builders take them unchanged from a pinned Provider commit:

| File in the bundle | Installed on the node as |
| --- | --- |
| `scripts/vxnip-kubeadm` | `/usr/local/sbin/vxnip-kubeadm`, root-owned, mode 0755 |
| `scripts/vxnip-node-agent.py` | `/usr/local/libexec/vxnip-node-agent`, run by `vxnip-node-agent.service` |
| `internal/discovery/probe.py` | `/usr/local/libexec/vxnip-agent-probe.py` |
| `scripts/install-node-agent.sh` | Run from the unpacked tree; it installs the two files above and the service |

`install-node-agent.sh` expects the repository layout (`scripts/` and `internal/discovery/` side by side) and an existing `/usr/local/sbin/vxnip-kubeadm`. Its argument is a private directory with `config.json` and `ca.crt`; it writes them to `/etc/vxnip-agent/`. Everything else in the bundle belongs to the installer that built it.

`config.json` holds these keys:

| Key | Value |
| --- | --- |
| `endpoint` | The Agent server as a canonical HTTPS URL: no user, path, query or fragment |
| `machineID` | This machine's ID hash, as the probe reports it in `machine_id_hash` |
| `nodeIP` | The node address sent with every enrollment and check-in |
| `invitation` | The invitation code, used once for `/v1/agent/enroll` and then removed from the file |
| `credential` | Optional; the Agent generates one if it is missing. An installer that already called `/v1/agent/bootstrap` must write the same credential, because the invitation is bound to it |

### Invitations

`scripts/issue-agent-invitation.py` creates one invitation per run. The code given to the machine owner is `vxnip1.<token>.<pin>`, where `<token>` is 64 random hex characters and `<pin>` is the SHA-256 of the manager certificate in DER form. The token is the bearer value for `bootstrap` and `enroll`.

The issuer stores an `Opaque` Secret in the Agent namespace (`VXNIP_AGENT_NAMESPACE`, default `default`) named `vxnip-invite-<first 40 hex characters of sha256(token)>`:

| Key | Set by | Value |
| --- | --- | --- |
| `expires` | Issuer | RFC 3339 UTC time, 15 minutes after issue |
| `machineID` | Issuer (optional) | 64-character VXNIP identity hash for a machine-bound invitation; the controller fills it on first use otherwise |
| `credentialHash` | Controller | SHA-256 of the node credential that claimed it |
| `reservedUntil` | Controller | RFC 3339 UTC time, two hours after first use |

An unbound invitation without `machineID` cannot adopt an existing Host. After first use only the same identity and credential can use it, until `reservedUntil`.
