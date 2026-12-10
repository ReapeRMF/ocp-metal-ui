"""ocp_install.py: the Install button's request file and status reads.

No database is needed. The request format must match what the edge host
runner (build-the-builder payload/edge/ocp-install-runner) accepts.
"""

import hashlib
import json
import os
import re
import stat
import tempfile
import time
import unittest
from pathlib import Path

import ocp_install

RUNNER_KEYS = {"request_id", "requested_at", "files"}
RUNNER_FILE_KEYS = {"install_config", "agent_config", "inventory"}
PASSWORD_LIKE = re.compile(r"pass|pwd|secret|token|credential|cred|key|auth|vault|private", re.I)


class OcpInstallTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.ws = Path(self.temp.name) / "ansible"
        (self.ws / "cluster-install").mkdir(parents=True)
        (self.ws / "ocp-metal-ui").mkdir()
        self.install = self.ws / "cluster-install" / "install-config.yaml"
        self.agent = self.ws / "cluster-install" / "agent-config.yaml"
        self.inventory = self.ws / "ocp-metal-ui" / "inventory.yml"
        self.install.write_text("apiVersion: v1\npullSecret: '{\"auths\":{}}'\n")
        self.agent.write_text("apiVersion: v1beta1\nkind: AgentConfig\n")
        self.inventory.write_text("all: {}\n")

    def tearDown(self):
        self.temp.cleanup()

    def recorded(self):
        return ocp_install.record(self.ws, self.install, self.agent, self.inventory)

    def test_flag_is_off_by_default(self):
        self.assertFalse(ocp_install.enabled({}))
        self.assertFalse(ocp_install.enabled({"OCP_INSTALL_ENABLED": "true"}))
        self.assertTrue(ocp_install.enabled({"OCP_INSTALL_ENABLED": "1"}))

    def test_record_hashes_workspace_relative_paths(self):
        files = self.recorded()["files"]
        self.assertEqual(files["install_config"]["path"], "cluster-install/install-config.yaml")
        self.assertEqual(files["inventory"]["path"], "ocp-metal-ui/inventory.yml")
        self.assertEqual(
            files["agent_config"]["sha256"], hashlib.sha256(self.agent.read_bytes()).hexdigest()
        )

    def test_request_matches_the_runner_schema_and_has_no_secrets(self):
        files = ocp_install.verify(self.ws, self.recorded())
        body = ocp_install.write_request(self.ws, files)
        path = self.ws / "ocp-install-requests" / f"{body['request_id']}.json"
        on_disk = json.loads(path.read_text())
        self.assertEqual(on_disk, body)
        self.assertEqual(set(on_disk), RUNNER_KEYS)
        self.assertEqual(set(on_disk["files"]), RUNNER_FILE_KEYS)
        for entry in on_disk["files"].values():
            self.assertEqual(set(entry), {"path", "sha256"})
        self.assertRegex(on_disk["request_id"], r"^[A-Za-z0-9][A-Za-z0-9-]{7,63}$")
        self.assertRegex(on_disk["requested_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        text = path.read_text()
        self.assertNotIn("pullSecret", text)
        self.assertNotIn("auths", text)

        def keys(obj):
            if isinstance(obj, dict):
                for key, value in obj.items():
                    yield key
                    yield from keys(value)

        self.assertFalse([k for k in keys(on_disk) if PASSWORD_LIKE.search(k)])
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)
        # Atomic write: no temp file is left behind.
        self.assertEqual(sorted(p.name for p in path.parent.iterdir()), [path.name])

    def test_verify_refuses_a_changed_file(self):
        recorded = self.recorded()
        self.agent.write_text("changed\n")
        with self.assertRaisesRegex(ocp_install.InstallRequestError, "changed after it was generated"):
            ocp_install.verify(self.ws, recorded)

    def test_verify_refuses_nothing_recorded(self):
        with self.assertRaisesRegex(ocp_install.InstallRequestError, "Generate the Ansible files first"):
            ocp_install.verify(self.ws, None)

    def test_verify_refuses_a_symlinked_file(self):
        recorded = self.recorded()
        outside = Path(self.temp.name) / "outside.yaml"
        outside.write_bytes(self.install.read_bytes())
        self.install.unlink()
        self.install.symlink_to(outside)
        with self.assertRaisesRegex(ocp_install.InstallRequestError, "symbolic link"):
            ocp_install.verify(self.ws, recorded)

    def test_verify_refuses_a_symlinked_folder(self):
        recorded = self.recorded()
        outside = Path(self.temp.name) / "outside"
        (self.ws / "cluster-install").rename(outside)
        (self.ws / "cluster-install").symlink_to(outside)
        with self.assertRaises(ocp_install.InstallRequestError):
            ocp_install.verify(self.ws, recorded)

    def test_verify_refuses_a_tampered_record(self):
        recorded = self.recorded()
        recorded["files"]["inventory"]["path"] = "../etc/inventory.yml"
        with self.assertRaises(ocp_install.InstallRequestError):
            ocp_install.verify(self.ws, recorded)

    def test_record_refuses_names_the_runner_would_reject(self):
        odd = self.ws / "my files"
        odd.mkdir()
        (odd / "inventory.yml").write_text("all: {}\n")
        with self.assertRaisesRegex(ocp_install.InstallRequestError, "refuses"):
            ocp_install.record(self.ws, self.install, self.agent, odd / "inventory.yml")

    def test_record_refuses_outside_the_workspace(self):
        outside = Path(self.temp.name) / "inventory.yml"
        outside.write_text("all: {}\n")
        with self.assertRaisesRegex(ocp_install.InstallRequestError, "outside"):
            ocp_install.record(self.ws, self.install, self.agent, outside)

    def test_requests_dir_symlink_is_refused(self):
        target = Path(self.temp.name) / "elsewhere"
        target.mkdir()
        (self.ws / "ocp-install-requests").symlink_to(target)
        files = ocp_install.verify(self.ws, self.recorded())
        with self.assertRaises(ocp_install.InstallRequestError):
            ocp_install.write_request(self.ws, files)
        self.assertEqual(list(target.iterdir()), [])

    def test_waiting_then_runner_silent_then_status_and_log(self):
        files = ocp_install.verify(self.ws, self.recorded())
        body = ocp_install.write_request(self.ws, files)
        rid = body["request_id"]
        self.assertEqual(ocp_install.read_status(self.ws, rid)["state"], "waiting")
        self.assertIn("still waiting", ocp_install.busy(self.ws, rid))
        later = time.time() + 120
        silent = ocp_install.read_status(self.ws, rid, now=later)
        self.assertEqual(silent["state"], "runner-silent")
        self.assertIn("/etc/sysconfig/ocp-install-runner", silent["message"])
        # A stale request no longer blocks a new one.
        self.assertEqual(ocp_install.busy(self.ws, rid, now=time.time() + 1000), "")
        # The runner picks it up.
        runner = self.ws / "ocp-install-runner"
        (runner / "status").mkdir(parents=True)
        (runner / "logs").mkdir()
        (self.ws / "ocp-install-requests" / f"{rid}.json").unlink()
        (runner / "logs" / f"{rid}.log").write_text("x" * 70000 + "\nPLAY RECAP\n")
        (runner / "status" / f"{rid}.json").write_text(json.dumps({
            "schema_version": 1, "request_id": rid, "state": "running", "message": "running",
            "exit_code": None, "log_path": f"ocp-install-runner/logs/{rid}.log",
        }))
        status = ocp_install.read_status(self.ws, rid)
        self.assertEqual(status["state"], "running")
        self.assertTrue(status["logTail"].endswith("PLAY RECAP\n"))
        self.assertLessEqual(len(status["logTail"]), ocp_install.LOG_TAIL_BYTES)
        self.assertIn("running", ocp_install.busy(self.ws, rid))

    def test_status_with_unexpected_log_path_does_not_read_it(self):
        rid = "a1b2c3d4-0000-4000-8000-000000000001"
        runner = self.ws / "ocp-install-runner" / "status"
        runner.mkdir(parents=True)
        (runner / f"{rid}.json").write_text(json.dumps({
            "request_id": rid, "state": "failed", "log_path": "cluster-install/install-config.yaml",
        }))
        status = ocp_install.read_status(self.ws, rid)
        self.assertEqual(status["state"], "failed")
        self.assertNotIn("logTail", status)

    def test_locked_rejection_carries_the_unlock_instruction(self):
        rid = "a1b2c3d4-0000-4000-8000-000000000002"
        status_dir = self.ws / "ocp-install-runner" / "status"
        status_dir.mkdir(parents=True)
        for code in ("locked", "unlock-expired", "unlock-unsafe", "unlock-unusable"):
            (status_dir / f"{rid}.json").write_text(json.dumps({
                "request_id": rid, "state": "rejected", "code": code,
                "message": "Run 'sudo /usr/local/sbin/ocp-install-runner unlock' on the edge host first.",
                "log_path": None,
            }))
            status = ocp_install.read_status(self.ws, rid)
            self.assertEqual(status["state"], "rejected")
            self.assertEqual(status["code"], code)
            self.assertEqual(status["unlockCommand"], "sudo /usr/local/sbin/ocp-install-runner unlock")
        # Other rejections show their message but no unlock hint.
        (status_dir / f"{rid}.json").write_text(json.dumps({
            "request_id": rid, "state": "rejected", "code": "other", "message": "bad hash", "log_path": None,
        }))
        self.assertNotIn("unlockCommand", ocp_install.read_status(self.ws, rid))
        (status_dir / f"{rid}.json").write_text(json.dumps({
            "request_id": rid, "state": "rejected", "message": "bad hash", "log_path": None,
        }))
        self.assertNotIn("unlockCommand", ocp_install.read_status(self.ws, rid))

    def test_bad_request_id_reads_nothing(self):
        self.assertEqual(ocp_install.read_status(self.ws, "../../etc/passwd"), {"state": "none"})
        with self.assertRaises(ocp_install.InstallRequestError):
            ocp_install.cancel_request(self.ws, "../x")

    def test_cancel_removes_only_a_pending_request(self):
        files = ocp_install.verify(self.ws, self.recorded())
        rid = ocp_install.write_request(self.ws, files)["request_id"]
        self.assertTrue(ocp_install.cancel_request(self.ws, rid))
        self.assertFalse(ocp_install.cancel_request(self.ws, rid))
        self.assertEqual(ocp_install.read_status(self.ws, rid)["state"], "unknown")


if __name__ == "__main__":
    unittest.main()
