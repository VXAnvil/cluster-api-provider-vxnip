#!/usr/bin/env python3
"""Verify local receipts, crash recovery and privileged action restrictions."""
import base64
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("agent", Path(__file__).with_name("vxnip-node-agent.py"))
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)


class NodeAgentTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.executor = object.__new__(agent.Agent)
        self.executor.state = self.root
        self.executor.config = {"machineID":"a" * 64}
        self.executor.process = None
        self.request = {"action":"reset-nvke", "machineID":"a" * 64,
                        "ownerUID":"12345678-1234-1234-1234-123456789abc"}

    def task(self, request=None):
        request = request or self.request
        data = json.dumps(request, separators=(",", ":")).encode()
        digest = hashlib.sha256(data).hexdigest()
        return {"id":"vxnip-task-" + digest[:48], "digest":digest, "request":request,
                "payload":base64.b64encode(data).decode()}

    def test_lost_ack_does_not_execute_again(self):
        task = self.task()
        receipt = {"id":task["id"], "digest":task["digest"], "success":True}
        agent.atomic_json(self.root / (task["id"] + ".json"), receipt)
        with patch.object(agent.subprocess, "Popen", side_effect=AssertionError("replayed helper")):
            self.assertEqual(self.executor.execute(task), receipt)

    def test_unknown_interruption_is_failed_without_replay(self):
        task = self.task()
        agent.atomic_json(self.root / (task["id"] + ".json"), {"id":task["id"], "digest":task["digest"], "phase":"Started"})
        with patch.object(agent, "HELPER_STATE", self.root / "helper"), patch.object(agent.subprocess, "Popen", side_effect=AssertionError("replayed helper")):
            self.assertFalse(self.executor.execute(task)["success"])

    def test_committed_reset_recovers_after_process_loss(self):
        task = self.task()
        agent.atomic_json(self.root / (task["id"] + ".json"), {"id":task["id"], "digest":task["digest"], "phase":"Started"})
        (self.root / ("retired-" + self.request["ownerUID"])).touch()
        with patch.object(agent, "HELPER_STATE", self.root):
            self.assertTrue(self.executor.execute(task)["success"])

    def test_rejects_arbitrary_commands_wrong_host_and_tampered_payload(self):
        for request in [dict(self.request, action="sh"), dict(self.request, machineID="b" * 64)]:
            with self.assertRaises(ValueError):
                self.executor.execute(self.task(request))
        task = self.task()
        task["request"]["action"] = "apply"
        with self.assertRaises(ValueError):
            self.executor.execute(task)

    def test_credentials_written_with_private_permissions(self):
        path = self.root / "config.json"
        agent.atomic_json(path, {"credential":"secret"})
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
