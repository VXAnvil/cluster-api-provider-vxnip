#!/bin/bash
set -euo pipefail
[[ $# == 1 && $EUID == 0 ]] || { echo "Usage: sudo bash $0 private-invitation-directory" >&2; exit 2; }
repo=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
bundle=$(realpath "$1")
test -s "$bundle/config.json"
test -s "$bundle/ca.crt"
test -x /usr/local/sbin/vxnip-kubeadm
install -d -o root -g root -m 0700 /etc/vxnip-agent /var/lib/vxnip-agent
if [[ -e /etc/vxnip-agent/config.json ]]; then
    echo "Agent already configured; preserve its credential and inspect before replacing it." >&2
    exit 1
fi
install -o root -g root -m 0600 "$bundle/config.json" /etc/vxnip-agent/config.json
install -o root -g root -m 0600 "$bundle/ca.crt" /etc/vxnip-agent/ca.crt
install -D -o root -g root -m 0755 "$repo/scripts/vxnip-node-agent.py" /usr/local/libexec/vxnip-node-agent
install -D -o root -g root -m 0644 "$repo/internal/discovery/probe.py" /usr/local/libexec/vxnip-agent-probe.py
cat >/etc/systemd/system/vxnip-node-agent.service <<'UNIT'
[Unit]
Description=VXNIP outbound node Agent
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 /usr/local/libexec/vxnip-node-agent
Restart=on-failure
RestartSec=5s
UMask=0077
KillMode=process
TimeoutStopSec=800s

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now vxnip-node-agent.service
echo "Agent started. Registration and allocation tasks use outbound HTTPS; no SSH authorization was added."
