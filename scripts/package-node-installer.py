#!/usr/bin/env python3
"""Build the small node installer bundle; no site credentials are packaged."""
import argparse
import gzip
import io
from pathlib import Path
import tarfile

ROOT = Path(__file__).resolve().parents[1]
FILES = [
    "scripts/prepare-agent-node.sh", "scripts/prepare-nvke-baremetal-worker.sh",
    "scripts/prepare-nvke-baremetal-cloud-init.sh", "scripts/vxnip-kubeadm",
    "scripts/ovn-portmap.py", "scripts/install-node-agent.sh", "scripts/vxnip-node-agent.py",
    "internal/discovery/probe.py", "config/vxnip-ovn-portmap.service", "config/node-install-runtime.json",
]


def pack(output):
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(".next")
    with temporary.open("wb") as output_file, gzip.GzipFile(filename="", mode="wb", fileobj=output_file, mtime=0) as compressed, tarfile.open(fileobj=compressed, mode="w") as archive:
        for name in FILES + ["skills/vxnip-cluster/references/runtime-artifacts.json"]:
            path = ROOT / name
            if not path.is_file() or path.is_symlink():
                raise ValueError("installer input is missing or a symlink: " + name)
            content = path.read_bytes()
            target = "config/node-artifacts.json" if name.endswith("runtime-artifacts.json") else name
            info = tarfile.TarInfo(target)
            info.size, info.mode = len(content), 0o644
            archive.addfile(info, io.BytesIO(content))
    temporary.replace(output)
    output.chmod(0o644)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    pack(parser.parse_args().output)
