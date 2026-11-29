#!/bin/bash
set -euo pipefail
[[ $# == 1 && ( $1 == --check || $1 == --apply ) ]] || {
    echo "Usage: $0 --check|--apply (new local-gateway node only)" >&2; exit 2;
}
repo=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
[[ $EUID == 0 && -x /opt/cni/bin/vxnip-portmap ]] || {
    echo 'Root and the checksum-verified vxnip-portmap binary are required.' >&2; exit 1;
}
command -v nft >/dev/null || { echo 'Install nftables before enabling the chain.' >&2; exit 1; }
[[ ! -e /etc/kubernetes/kubelet.conf && ! -e /etc/kubernetes/bootstrap-kubelet.conf ]] || {
    echo 'Use a separately planned maintenance procedure for an allocated node.' >&2; exit 1;
}
[[ ! -e /etc/cni/net.d/10-ovn-kubernetes.conf && ! -e /etc/cni/net.d/05-vxnip-ovn-portmap.conflist ]] || {
    echo 'Expected a new node without an installed CNI.' >&2; exit 1;
}
[[ $1 == --apply ]] || exit 0
install -D -m 0755 "$repo/scripts/ovn-portmap.py" /usr/local/libexec/vxnip-ovn-portmap
install -D -m 0644 "$repo/config/vxnip-ovn-portmap.service" /etc/systemd/system/vxnip-ovn-portmap.service
systemctl daemon-reload
systemctl enable --now vxnip-ovn-portmap.service
