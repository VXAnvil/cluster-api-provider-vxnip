# Worker address recovery

An allocated Agent host reports its current address in `status.reportedNodeIP`.
When it differs from `spec.nodeIP`, discovery becomes `AddressChanged`. The
original claim and address remain in place. New bootstrap tasks are blocked.
The Agent tracks its selected interface and refuses an ambiguous replacement.

The matching VXNIP manager coordinates recovery with NVKE's worker address
observer. It binds a generation to the original Host, infrastructure Machine,
CAPI Machine and workload Node UIDs, cordons the worker, prepares scoped peer
rules, and waits for NVKE to commit its stored node address. Only then can a
`readdress-nvke` task update the owned kubelet address files. The local helper
uses durable checkpoints and can resume after an interrupted restart.

After the same Node reports its new InternalIP and Ready, the manager verifies
bidirectional Pod traffic and Service DNS/HTTP. It marks the generation Verified
before changing Host spec. The CRD rejects an allocated address change without
this original-claim proof. Scheduling is restored only when recovery owns the
cordon; an administrator's existing cordon is retained.

This is worker recovery, not a control-plane endpoint migration or an overlay
VPN. Underlay routes, firewall permissions and a reachable manager/tenant API
remain required. Unsupported or conflicting identities stop recovery and retain
the allocation and diagnostics. No kubeadm reset, identity re-enrollment, model
file removal or SSH is involved. Existing agents and clusters are not upgraded
by pushing these changes.

Offline coverage includes real local API admission checks, authenticated report
and task binding, helper interruption/replay, and preservation of sample model
data. Hardware and changing real cluster addresses are separate acceptance work.
