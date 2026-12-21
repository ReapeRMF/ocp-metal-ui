"""Install button routes: /api/v1/ocp-install (GET, POST, DELETE).

Uses the same PostgreSQL setup as test_server.py (DATABASE_URL).
"""

import email.message
import hashlib
import http.client
import json
import ssl
import threading
import time
import unittest
from unittest.mock import patch

import server
import test_server
from test_server import NODE_UUID


class FakeTLSConnection:
    pass


# test_two_simultaneous_posts_write_one_request patches server.ssl.SSLSocket
# inside two threads, and the interleaved patch/restore can leave the fake in
# place afterwards. Keep the real class so a real TLS listener can be built.
REAL_SSL_SOCKET = ssl.SSLSocket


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

    GOOD_HEADERS = {"X-Requested-With": "ocp-metal-ui"}

    def tls_call(self, method, path="/api/v1/ocp-install", headers=None):
        """Call a handler method as if over HTTPS. The default headers are
        what the panel sends; pass headers={} to send none."""
        responses = []
        handler = object.__new__(server.ApiHandler)
        handler.connection = FakeTLSConnection()
        handler.path = path
        handler.headers = email.message.Message()
        for key, value in (self.GOOD_HEADERS if headers is None else headers).items():
            handler.headers[key] = value
        handler.send_json = lambda status, value: responses.append((status, value))
        with patch.object(server.ssl, "SSLSocket", FakeTLSConnection):
            getattr(handler, method)()
        self.assertEqual(len(responses), 1)
        return responses[0]

    def plain_http(self, method, path, headers):
        connection = http.client.HTTPConnection(*self.httpd.server_address)
        # plain_http checks the HTTPS rule, which runs after the admin token
        # check, so it sends the token like the panel does.
        headers = dict(headers, Authorization=f"Bearer {self.api_token}")
        connection.request(method, path, headers=headers)
        response = connection.getresponse()
        body = response.read()
        connection.close()
        return response.status, json.loads(body)

    def runner_status(self, request_id, state):
        status_dir = server.ANSIBLE_WORKING_DIR / "ocp-install-runner" / "status"
        status_dir.mkdir(parents=True, exist_ok=True)
        (status_dir / f"{request_id}.json").write_text(
            json.dumps({"request_id": request_id, "state": state, "log_path": None})
        )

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
        status, body = self.plain_http("POST", "/api/v1/ocp-install", self.GOOD_HEADERS)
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

    def test_cross_site_post_is_refused(self):
        self.enable()
        self.generate()
        # A bodyless cross-site form POST: no custom header, a cross-site fetch metadata value.
        status, body = self.tls_call("request_ocp_install", headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(status, 403, body)
        # No custom header at all, as a plain HTML form would send.
        status, body = self.tls_call("request_ocp_install", headers={})
        self.assertEqual(status, 403, body)
        self.assertIn("X-Requested-With", body["error"])
        # The right header does not rescue a request the browser marks as foreign.
        for site in ("cross-site", "same-site", "none", ""):
            headers = dict(self.GOOD_HEADERS, **{"Sec-Fetch-Site": site})
            status, body = self.tls_call("request_ocp_install", headers=headers)
            self.assertEqual(status, 403, (site, body))
        # A wrong header value is not enough either.
        status, body = self.tls_call("request_ocp_install", headers={"X-Requested-With": "XMLHttpRequest"})
        self.assertEqual(status, 403, body)
        self.assertFalse((server.ANSIBLE_WORKING_DIR / "ocp-install-requests").exists())
        # Same-origin with the header, and a missing Sec-Fetch-Site (curl), both work.
        headers = dict(self.GOOD_HEADERS, **{"Sec-Fetch-Site": "same-origin"})
        status, body = self.tls_call("request_ocp_install", headers=headers)
        self.assertEqual(status, 202, body)

    def test_delete_has_the_same_cross_site_and_https_rules(self):
        self.enable()
        self.generate()
        status, body = self.tls_call("request_ocp_install")
        self.assertEqual(status, 202, body)
        request_id = body["requestId"]
        path = server.ANSIBLE_WORKING_DIR / "ocp-install-requests" / f"{request_id}.json"
        url = f"/api/v1/ocp-install?requestId={request_id}"
        for headers in (
            {},
            {"Sec-Fetch-Site": "cross-site"},
            dict(self.GOOD_HEADERS, **{"Sec-Fetch-Site": "cross-site"}),
        ):
            status, body = self.tls_call("cancel_ocp_install", url, headers=headers)
            self.assertEqual(status, 403, (headers, body))
            self.assertTrue(path.exists())
        # Over plain HTTP (the real server socket), even with the header.
        status, body = self.plain_http("DELETE", url, self.GOOD_HEADERS)
        self.assertEqual(status, 426, body)
        self.assertTrue(path.exists())
        status, body = self.tls_call("cancel_ocp_install", url)
        self.assertEqual((status, body), (200, {"cancelled": True}))

    def test_withdraw_is_refused_once_the_runner_has_started(self):
        self.enable()
        self.generate()
        for state in ("running", "succeeded", "failed", "rejected"):
            status, body = self.tls_call("request_ocp_install")
            if status == 409:  # an earlier loop left a finished status; the id is new each time
                self.fail(body)
            self.assertEqual(status, 202, body)
            request_id = body["requestId"]
            path = server.ANSIBLE_WORKING_DIR / "ocp-install-requests" / f"{request_id}.json"
            self.runner_status(request_id, state)
            status, body = self.tls_call("cancel_ocp_install", f"/api/v1/ocp-install?requestId={request_id}")
            self.assertEqual(status, 409, (state, body))
            self.assertIn(state, body["error"])
            self.assertTrue(path.exists(), state)
            path.unlink()  # stand in for the runner moving it, so the next request is not "waiting"
            if state == "running":
                self.runner_status(request_id, "succeeded")

    def test_two_simultaneous_posts_write_one_request(self):
        self.enable()
        self.generate()
        real_busy = server.ocp_install.busy

        def slow_busy(*args, **kwargs):
            reason = real_busy(*args, **kwargs)
            time.sleep(0.3)  # widen the window between the check and the write
            return reason

        results = []
        barrier = threading.Barrier(2)

        def post():
            barrier.wait()
            results.append(self.tls_call("request_ocp_install"))

        with patch.object(server.ocp_install, "busy", slow_busy):
            threads = [threading.Thread(target=post) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
        self.assertEqual(sorted(status for status, _ in results), [202, 409], results)
        written = list((server.ANSIBLE_WORKING_DIR / "ocp-install-requests").glob("*.json"))
        self.assertEqual(len(written), 1)

    def test_nothing_generated_is_not_ready(self):
        self.enable()
        status, body = self.tls_call("request_ocp_install")
        self.assertEqual(status, 409)
        self.assertIn("Generate the Ansible files first", body["error"])


if __name__ == "__main__":
    unittest.main()


class OcpInstallAuthTests(unittest.TestCase):
    def setUp(self):
        # Undo a leaked FakeTLSConnection patch (see REAL_SSL_SOCKET) so the
        # server recognizes real TLS connections.
        patcher = patch.object(ssl, "SSLSocket", REAL_SSL_SOCKET)
        patcher.start()
        self.addCleanup(patcher.stop)
        test_server.ApiTests.setUp(self)

    tearDown = test_server.ApiTests.tearDown
    request = test_server.ApiTests.request
    report = test_server.ApiTests.report
    _vault_password = test_server.ApiTests._vault_password
    _post_inspection = test_server.ApiTests._post_inspection
    enable = OcpInstallApiTests.enable
    generate = OcpInstallApiTests.generate
    GOOD_HEADERS = OcpInstallApiTests.GOOD_HEADERS
    """The install routes sit behind the admin bearer token (PR #2).

    guard_request runs before the route, so a request without the token gets
    401 on every method. With the token, GET returns the panel state and,
    over HTTPS, POST and DELETE behave as they do for the panel.
    """

    def call(self, method, path="/api/v1/ocp-install", token=None, headers=None, tls=False):
        import ssl

        if tls:
            context = ssl.create_default_context()
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
            connection = http.client.HTTPSConnection(*self.https_address, context=context)
        else:
            connection = http.client.HTTPConnection(*self.httpd.server_address)
        sent = dict(self.GOOD_HEADERS if headers is None else headers)
        if token is not None:
            sent["Authorization"] = f"Bearer {token}"
        connection.request(method, path, headers=sent)
        response = connection.getresponse()
        body = response.read()
        connection.close()
        return response.status, json.loads(body)

    def start_https(self):
        import ssl
        import subprocess
        from pathlib import Path

        cert = Path(self.temp_dir.name) / "test.crt"
        key = Path(self.temp_dir.name) / "test.key"
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
             "-subj", "/CN=localhost", "-keyout", str(key), "-out", str(cert)],
            check=True, capture_output=True,
        )
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.ApiHandler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        saved = ssl.SSLSocket
        ssl.SSLSocket = REAL_SSL_SOCKET
        try:
            httpd.socket = context.wrap_socket(httpd.socket, server_side=True)
        finally:
            ssl.SSLSocket = saved
        thread = threading.Thread(target=httpd.serve_forever)
        thread.start()
        self.https_address = httpd.server_address

        def stop():
            httpd.shutdown()
            thread.join()
            httpd.server_close()

        self.addCleanup(stop)

    def test_install_routes_return_401_without_the_admin_token(self):
        self.enable()
        for method in ("GET", "POST", "DELETE"):
            path = "/api/v1/ocp-install" + ("?requestId=none" if method == "DELETE" else "")
            status, body = self.call(method, path)
            self.assertEqual(status, 401, (method, body))
            status, body = self.call(method, path, token="wrong-token")
            self.assertEqual(status, 401, (method, body))
        self.assertFalse((server.ANSIBLE_WORKING_DIR / "ocp-install-requests").exists())

    def test_install_get_returns_200_with_the_admin_token(self):
        self.enable()
        status, body = self.call("GET", token=self.api_token)
        self.assertEqual(status, 200, body)
        self.assertTrue(body["enabled"])
        self.assertEqual(body["status"], {"state": "none"})

    def test_install_post_and_delete_work_with_the_admin_token_over_https(self):
        self.enable()
        self.generate()
        self.start_https()
        # Without the token, HTTPS alone is not enough.
        status, body = self.call("POST", tls=True)
        self.assertEqual(status, 401, body)
        self.assertFalse((server.ANSIBLE_WORKING_DIR / "ocp-install-requests").exists())

        status, body = self.call("GET", token=self.api_token, tls=True)
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ready"], body)

        status, body = self.call("POST", token=self.api_token, tls=True)
        self.assertEqual(status, 202, body)
        request_id = body["requestId"]
        path = server.ANSIBLE_WORKING_DIR / "ocp-install-requests" / f"{request_id}.json"
        self.assertTrue(path.exists())

        url = f"/api/v1/ocp-install?requestId={request_id}"
        status, body = self.call("DELETE", url, tls=True)
        self.assertEqual(status, 401, body)
        self.assertTrue(path.exists())
        status, body = self.call("DELETE", url, token=self.api_token, tls=True)
        self.assertEqual((status, body), (200, {"cancelled": True}))
        self.assertFalse(path.exists())

    def test_install_post_with_the_token_still_needs_the_csrf_header(self):
        self.enable()
        self.generate()
        self.start_https()
        status, body = self.call("POST", token=self.api_token, headers={}, tls=True)
        self.assertEqual(status, 403, body)
        self.assertFalse((server.ANSIBLE_WORKING_DIR / "ocp-install-requests").exists())
