#!/usr/bin/python3
"""Outbound-only VXNIP inventory and allocation executor. No SSH or sudo."""
import argparse
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import secrets
import signal
import ssl
import subprocess
import time
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

ACTIONS = {"apply", "apply-nvke", "reset", "reset-nvke"}
HELPER = Path("/usr/local/sbin/vxnip-kubeadm")
HELPER_STATE = Path("/var/lib/vxnip-kubeadm")
MAX_BYTES = 2 * 1024 * 1024


def atomic_json(path, data):
    temporary = path.with_suffix(".next")
    with temporary.open("w") as output:
        os.fchmod(output.fileno(), 0o600)
        json.dump(data, output, sort_keys=True)
        output.flush()
        os.fsync(output.fileno())
    temporary.replace(path)
    descriptor = os.open(str(path.parent), os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def machine_id():
    value = Path("/etc/machine-id").read_text().strip()
    return hashlib.sha256(("vxnip:" + value).encode()).hexdigest()


def inventory(probe):
    result = subprocess.run(["/usr/bin/python3", str(probe)], check=True,
                            capture_output=True, timeout=20)
    if len(result.stdout) > MAX_BYTES:
        raise ValueError("inventory exceeds limit")
    return json.loads(result.stdout)


class Agent:
    def __init__(self, config, state, probe):
        self.config_path, self.state, self.probe = config, state, probe
        self.config = json.loads(config.read_text())
        parsed = urlsplit(self.config["endpoint"])
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.query or parsed.fragment or parsed.path not in {"", "/"}:
            raise ValueError("use a canonical HTTPS Agent endpoint")
        if self.config["machineID"] != machine_id():
            raise ValueError("configuration belongs to another physical machine")
        self.config.setdefault("credential", secrets.token_hex(32))
        atomic_json(config, self.config)  # Persist before enrollment, so retries keep identity.
        self.tls = ssl.create_default_context(cafile=str(config.parent / "ca.crt"))
        self.process = None
        self.active = None
        self.log = None
        self.stopping = False

    def post(self, path, data, credential):
        request = Request(self.config["endpoint"].rstrip("/") + path,
                          data=json.dumps(data).encode(),
                          headers={"Content-Type": "application/json", "Authorization": "Bearer " + credential})
        with urlopen(request, context=self.tls, timeout=25) as response:
            raw = response.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise ValueError("manager response exceeds limit")
            return json.loads(raw)

    def finish(self, path, result):
        atomic_json(path, result)
        self.active = None

    def execute(self, task):
        request = task["request"]
        if request.get("action") not in ACTIONS or request.get("machineID") != self.config["machineID"]:
            raise ValueError("task action or machine identity rejected")
        # Go's encoder uses compact JSON in field order; retain that order.
        encoded = json.dumps(request, separators=(",", ":"), ensure_ascii=False).encode()
        actual = hashlib.sha256(encoded).hexdigest()
        # JSON escaping differs between encoders for <, > and &, so the wire
        # request includes its original canonical bytes as a separate field.
        import base64
        if "payload" in task:
            encoded = base64.b64decode(task["payload"], validate=True)
            if json.loads(encoded) != request:
                raise ValueError("task payload differs")
            actual = hashlib.sha256(encoded).hexdigest()
        if task["digest"] != actual or task["id"] != "vxnip-task-" + actual[:48]:
            raise ValueError("task digest rejected")
        receipt_path = self.state / (task["id"] + ".json")
        if receipt_path.exists():
            receipt = json.loads(receipt_path.read_text())
            if receipt["digest"] != actual:
                raise ValueError("task ID reused with different content")
            if "success" in receipt:
                return receipt
            # A lost process never justifies blindly repeating a privileged
            # operation. Recover only a matching, committed helper receipt.
            success = self.recover(request)
            receipt = {"id": task["id"], "digest": actual, "success": success}
            atomic_json(receipt_path, receipt)
            return receipt
        atomic_json(receipt_path, {"id": task["id"], "digest": actual, "phase": "Started"})
        self.active = {"task": task, "path": receipt_path, "started": time.monotonic()}
        self.log = (self.state / (task["id"] + ".log")).open("ab")
        try:
            self.process = subprocess.Popen([str(HELPER)], stdin=subprocess.PIPE,
                                            stdout=self.log, stderr=subprocess.STDOUT,
                                            start_new_session=True)
            self.process.stdin.write(encoded)
            self.process.stdin.close()
        except (OSError, BrokenPipeError):
            # Child creation/write can have an ambiguous outcome. Keep Started
            # until the normal process/receipt recovery path resolves it.
            if self.process is None:
                result = {"id": task["id"], "digest": actual, "success": False}
                self.finish(receipt_path, result)
                self.log.close()
                return result
        return None

    @staticmethod
    def recover(request):
        current = HELPER_STATE / "current.json"
        uid = request["ownerUID"]
        if request["action"].startswith("reset"):
            return not current.exists() and (HELPER_STATE / ("retired-" + uid)).is_file()
        if not current.is_file():
            return False
        state = json.loads(current.read_text())
        if state.get("uid") != uid or state.get("phase") != "complete":
            return False
        if request["action"] == "apply-nvke":
            expected = hashlib.sha256(json.dumps(request["agent"], sort_keys=True).encode()).hexdigest()
            return state.get("mode") == "nvke" and state.get("digest") == expected
        return state.get("mode", "kubeadm") == "kubeadm"

    def poll_process(self):
        if self.process is None:
            return None
        if self.process.poll() is None:
            if time.monotonic() - self.active["started"] > 13 * 60:
                os.killpg(self.process.pid, signal.SIGTERM)
            return None
        task, path = self.active["task"], self.active["path"]
        result = {"id": task["id"], "digest": task["digest"], "success": self.process.returncode == 0}
        self.process, self.active = None, None
        self.log.close()
        atomic_json(path, result)
        return result

    def run(self):
        pending = None
        while not self.stopping:
            try:
                hardware = inventory(self.probe)
                if hardware["machine_id_hash"] != self.config["machineID"]:
                    raise ValueError("local machine identity changed")
                body = {"hardware": hardware, "nodeIP": self.config["nodeIP"]}
                if self.config.get("invitation"):
                    body["credential"] = self.config["credential"]
                    self.post("/v1/agent/enroll", body, self.config["invitation"])
                    del self.config["invitation"]
                    atomic_json(self.config_path, self.config)
                    del body["credential"]
                    logging.info("node Agent enrolled")
                pending = self.poll_process() or pending
                if pending:
                    body["result"] = pending
                response = self.post("/v1/agent/check-in", body, self.config["credential"])
                pending = None  # Only clear after acknowledged HTTP response.
                task = response.get("task")
                if task and self.process is None:
                    pending = self.execute(task)
                elif task and self.active and task["id"] == self.active["task"]["id"]:
                    if task["digest"] != self.active["task"]["digest"]:
                        raise ValueError("running task changed")
            except Exception as error:
                # HTTP exceptions can include URL data; never print config,
                # authorization headers, response bodies or helper payloads.
                logging.error("Agent exchange failed (%s); retrying", type(error).__name__)
            time.sleep(5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("/etc/vxnip-agent/config.json"))
    parser.add_argument("--state", type=Path, default=Path("/var/lib/vxnip-agent"))
    parser.add_argument("--probe", type=Path, default=Path("/usr/local/libexec/vxnip-agent-probe.py"))
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("install and run as a local root service")
    os.umask(0o077)
    args.state.mkdir(mode=0o700, parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    with (args.state / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        agent = Agent(args.config, args.state, args.probe)
        # Keep the process alive until its active helper completes on SIGTERM.
        def stop(_signal, _frame):
            agent.stopping = True
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        agent.run()
        if agent.process:
            agent.process.wait(timeout=13 * 60)
            agent.poll_process()


if __name__ == "__main__":
    main()
