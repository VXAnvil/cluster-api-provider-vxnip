# Examples

| File | Use |
| --- | --- |
| [nvke-two-hosts.yaml.tmpl](nvke-two-hosts.yaml.tmpl) | NVKE cluster and worker allocation through the generic infrastructure adapter |
| [kubeadm-two-vm.yaml.tmpl](kubeadm-two-vm.yaml.tmpl) | Standalone CAPI cluster using kubeadm bootstrap |

For template variables and prerequisites, see [development examples](../docs/development.md). The Docker control-plane and GPU worker examples are in [vxnip-utils](https://github.com/VXAnvil/vxnip-utils/tree/main/examples).

Replace the example addresses with routable addresses and non-overlapping networks. Keep hostnames and machine IDs unique.
