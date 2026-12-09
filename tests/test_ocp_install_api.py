"""Install button routes: /api/v1/ocp-install (GET, POST, DELETE).

Uses the same PostgreSQL setup as test_server.py (DATABASE_URL).
"""

import hashlib
import json
import unittest
from unittest.mock import patch

import server
import test_server
from test_server import NODE_UUID


class FakeTLSConnection:
    pass


class OcpInstallApiTests(unittest.TestCase):
    setUp = test_server.ApiTests.setUp
    tearDown = test_server.ApiTests.tearDown
    request = test_server.ApiTests.request
    report = test_server.ApiTests.report
    _vault_password = test_server.ApiTests._vault_password
    _post_inspection = test_server.ApiTests._post_inspection

    def enable(self, value=True):
        patcher = patch.object(server, "OCP_INSTALL_ENABLED", value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tls_call(self, method, path="/api/v1/ocp-install"):
        responses = []
        handler = object.__new__(server.ApiHandler)
        handler.connection = FakeTLSConnection()
        handler.path = path
        handler.send_json = lambda status, value: responses.append((status, value))
        with patch.object(server.ssl, "SSLSocket", FakeTLSConnection):
            getattr(handler, method)()
        self.assertEqual(len(responses), 1)
        return responses[0]

    def generate(self):
        destination = str(server.ANSIBLE_WORKING_DIR)
        self._vault_password()
        server.save_pull_secret(destination, '{"auths":{"example.com":{"auth":"dGVzdA=="}}}')
        server.generate_cluster_ssh_key(destination, replace=False)
        self._post_inspection(
            NODE_UUID, "NODE-SERIAL-01", [("eno5", "52:54:00:11:00:05")], [("/dev/nvme0n1", "NVME-C1")]
        )
        status, body, _ = self.request(
            "POST",
            "/api/v1/ansible-files",
            {
                "outputDirectory": destination,
                "preferences": {
                    NODE_UUID: {
                        "ansibleHost": "control-01",
                        "role": "master",
                        "rendezvous": True,
                        "ipv4LastOctet": "11",
                        "rootDisk": "NVME-C1",
                        "netType": "single",
                        "singleNic": "eno5",
                        "singleVlanEnabled": False,
                    }
                },
                "blueprint": {
                    "clusterName": "ocp-baremetal",
                    "baseDomain": "ocp.internal",
                    "controlPlaneTopology": "SingleNode",
                    "machineNetworkCidr": "192.0.2.0/24",
                    "networkGateway": "192.0.2.1",
                },
            },
        )
        self.assertEqual(status, 200, body)
        return json.loads(body)

    def test_off_by_default_hides_and_refuses(self):
        self.assertFalse(server.ocp_install.enabled({}))
        self.enable(False)
        status, body, _ = self.request("GET", "/api/v1/config")
        self.assertFalse(json.loads(body)["ocpInstallEnabled"])
        status, body, _ = self.request("GET", "/api/v1/ocp-install")
        self.assertEqual((status, json.loads(body)), (200, {"enabled": False}))
        status, body = self.tls_call("request_ocp_install")
        self.assertEqual(status, 403)
        status, body, _ = self.request("POST", "/api/v1/ocp-install", {})
        self.assertEqual(status, 403)
        self.assertFalse((server.ANSIBLE_WORKING_DIR / "ocp-install-requests").exists())

    def test_install_request_flow(self):
        self.enable()
        generated = self.generate()
        self.assertTrue(generated["ocpInstallReady"])
        status, body, _ = self.request("GET", "/api/v1/config")
        self.assertTrue(json.loads(body)["ocpInstallEnabled"])
        status, body, _ = self.request("GET", "/api/v1/ocp-install")
        state = json.loads(body)
        self.assertTrue(state["ready"], state)
        self.assertEqual(state["status"], {"state": "none"})

        # Plain HTTP is refused, like the install-secret routes.
        status, body, _ = self.request("POST", "/api/v1/ocp-install", {})
        self.assertEqual(status, 426)

        status, body = self.tls_call("request_ocp_install")
        self.assertEqual(status, 202, body)
        request_id = body["requestId"]
        path = server.ANSIBLE_WORKING_DIR / "ocp-install-requests" / f"{request_id}.json"
        on_disk = json.loads(path.read_text())
        self.assertEqual(set(on_disk), {"request_id", "requested_at", "files"})
        install_file = server.ANSIBLE_WORKING_DIR / "cluster-install" / "install-config.yaml"
        self.assertEqual(
            on_disk["files"]["install_config"],
            {
                "path": "cluster-install/install-config.yaml",
                "sha256": hashlib.sha256(install_file.read_bytes()).hexdigest(),
            },
        )
        self.assertEqual(on_disk["files"]["inventory"]["path"], "ocp-metal-ui/inventory.yml")
        self.assertNotIn("dGVzdA==", path.read_text())
        self.assertEqual(body["status"]["state"], "waiting")

        # One at a time.
        status, body = self.tls_call("request_ocp_install")
        self.assertEqual(status, 409)
        self.assertIn("still waiting", body["error"])

        status, body, _ = self.request("GET", "/api/v1/ocp-install")
        state = json.loads(body)
        self.assertEqual(state["status"]["requestId"], request_id)
        self.assertEqual(state["status"]["state"], "waiting")
        self.assertTrue(state["busy"])

        status, body = self.tls_call("cancel_ocp_install", f"/api/v1/ocp-install?requestId={request_id}")
        self.assertEqual((status, body), (200, {"cancelled": True}))
        self.assertFalse(path.exists())

        # A file changed after it was generated cannot be installed.
        (server.ANSIBLE_WORKING_DIR / "cluster-install" / "agent-config.yaml").write_text("changed\n")
        status, body = self.tls_call("request_ocp_install")
        self.assertEqual(status, 409)
        self.assertIn("changed after it was generated", body["error"])
        status, body, _ = self.request("GET", "/api/v1/ocp-install")
        self.assertFalse(json.loads(body)["ready"])

    def test_nothing_generated_is_not_ready(self):
        self.enable()
        status, body = self.tls_call("request_ocp_install")
        self.assertEqual(status, 409)
        self.assertIn("Generate the Ansible files first", body["error"])


if __name__ == "__main__":
    unittest.main()
