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
import ssl
import subprocess


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--machine-id")
    parser.add_argument("--node-ip")
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--ca-file", type=Path, required=True)
    parser.add_argument("--namespace", default="default")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.machine_id and not re.fullmatch(r"[0-9a-f]{64}", args.machine_id):
        parser.error("machine ID must be the full VXNIP identity hash")
    if bool(args.machine_id) != bool(args.node_ip):
        parser.error("legacy scoped invitations require both --machine-id and --node-ip")
    if args.machine_id and not args.output:
        parser.error("legacy scoped invitations require --output")
    os.umask(0o077)
    if args.output:
        args.output.mkdir(mode=0o700, parents=True, exist_ok=False)
    token = secrets.token_hex(32)
    expires = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ")
    record = {"apiVersion":"v1", "kind":"Secret", "metadata":{
        "name":"vxnip-invite-" + hashlib.sha256(token.encode()).hexdigest()[:40], "namespace":args.namespace},
        "type":"Opaque", "stringData":{"expires":expires}}
    if args.machine_id:
        record["stringData"]["machineID"] = args.machine_id
    pin = hashlib.sha256(ssl.PEM_cert_to_DER_cert(args.ca_file.read_text())).hexdigest()
    code = "vxnip1." + token + "." + pin
    subprocess.run(["kubectl", "--request-timeout=20s", "create", "-f", "-"],
                   input=json.dumps(record).encode(), check=True, stdout=subprocess.DEVNULL)
    if args.output:
        (args.output / "invitation-code").write_text(code + "\n")
        if args.machine_id:
            shutil.copyfile(args.ca_file, args.output / "ca.crt")
            (args.output / "config.json").write_text(json.dumps({"endpoint":args.endpoint,
                "machineID":args.machine_id, "nodeIP":args.node_ip, "invitation":token}, indent=2))
        print(f"Private invitation written to {args.output}; start within 15 minutes (expires {expires}).")
    else:
        print(f"Manager: {args.endpoint}\nInvitation: {code}\nStart within 15 minutes. The first node to use this invitation owns it.")


if __name__ == "__main__":
    main()
