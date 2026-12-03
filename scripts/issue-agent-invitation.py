#!/usr/bin/python3
"""Issue one machine-bound, short-lived outbound Agent invitation."""
import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--machine-id", required=True)
    parser.add_argument("--node-ip", required=True)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--ca-file", type=Path, required=True)
    parser.add_argument("--namespace", default="default")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not re.fullmatch(r"[0-9a-f]{64}", args.machine_id):
        parser.error("machine ID must be the full VXNIP identity hash")
    os.umask(0o077)
    args.output.mkdir(mode=0o700, parents=True, exist_ok=False)
    token = secrets.token_hex(32)
    expires = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ")
    record = {"apiVersion":"v1", "kind":"Secret", "metadata":{
        "name":"vxnip-invite-" + hashlib.sha256(token.encode()).hexdigest()[:40], "namespace":args.namespace},
        "type":"Opaque", "stringData":{"machineID":args.machine_id, "expires":expires}}
    subprocess.run(["kubectl", "--request-timeout=20s", "create", "-f", "-"],
                   input=json.dumps(record).encode(), check=True, stdout=subprocess.DEVNULL)
    shutil.copyfile(args.ca_file, args.output / "ca.crt")
    (args.output / "config.json").write_text(json.dumps({"endpoint":args.endpoint,
        "machineID":args.machine_id, "nodeIP":args.node_ip, "invitation":token}, indent=2))
    print(f"Private invitation written to {args.output}; expires {expires}. Transfer it to the named node and run install-node-agent.sh locally.")


if __name__ == "__main__":
    main()
