import hashlib
import http.client
import json
import os
import tempfile
import ssl
import threading
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

import discovery_schema

# The real class, captured before any other test module patches ssl.SSLSocket.
REAL_SSL_SOCKET = ssl.SSLSocket
import pipeline_store
import server


PEM_BEGIN_OPENSSH = "-----BEGIN " + "OPENSSH PRIVATE KEY-----"
PEM_END_OPENSSH = "-----END " + "OPENSSH PRIVATE KEY-----"
PEM_BEGIN_RSA = "-----BEGIN " + "RSA PRIVATE KEY-----"
PEM_END_RSA = "-----END " + "RSA PRIVATE KEY-----"
NODE_UUID = "8a4f91c2-38d1-4bda-912c-bbfa47821001"
REPORT_ID = "0b6f1d1e-5a52-4a57-9d7e-3f2c1b0a9e88"
SYSTEM_UUID = "4c4c4544-0037-3010-8051-b4c04f4d3332"


def v1_report(**overrides):
    report = {
        "schema_version": "1.0",
        "report_id": REPORT_ID,
        "primary_id": "abc1234",
        "collected_at": "2026-12-21T20:00:00Z",
        "identity": {
            "serial": "ABC1234",
            "uuid": SYSTEM_UUID,
            "hostname": None,
            "primary_mac": "52:54:00-fa:19:bc".replace("-", ":"),
            "boot_mac": "52:54:00:fa:19:bc",
            "node_uuid": SYSTEM_UUID,
        },
        "system": {"manufacturer": "Example", "product": "Example Server", "boot_mode": "UEFI"},
        "cpu": {"count": 32, "model": "Example CPU"},
        "memory": {"total_mb": 65536},
        "disks": [{"device": "/dev/sda", "size_bytes": 500107862016, "rotational": False}],
        "nics": [{"name": "eno1", "mac": "52:54:00:fa:19:bc", "state": "up"}],
        "provenance": {
            "collector_version": "1",
            "discovery_mode": "ipa-pxe",
            "source": "hw-discovery-element",
            "producer": "ocp-airgap",
        },
    }
    report.update(overrides)
    return report


def legacy_ipa_report():
    return {
        "primary_id": "abc1234",
        "mac": "52-54-00-fa-19-bc",
        "current_ip": "192.0.2.50",
        "timestamp": "2026-12-21T15:00:00-05:00",
        "wipe_mode": "none",
        "chain_mode": "no",
        "cpu_count": "32",
        "memory": "31Gi",
        "cpu_microcode": "0x1",
        "system": {
            "serial": "ABC1234",
            "product": "Example Server",
            "uuid": SYSTEM_UUID,
            "boot_mode": "UEFI",
        },
        "boot_mac": "52-54-00-fa-19-bc",
        "nics_detailed": [
            {"name": "eno1", "mac": "52-54-00-FA-19-BC", "state": "up", "is_boot_interface": True}
        ],
        "disks_detailed": [
            {
                "device": "/dev/sda",
                "model": "Example SSD",
                "serial": "DISK1",
                "size_gib": 465.76,
                "rotational": False,
                "sector_size": "512",
            }
        ],
        "lldp_neighbors": {},
        "source": "hw-discovery-element",
    }


def legacy_inband_report():
    return {
        "primary_id": "inband01",
        "serial_number": "INBAND01",
        "manufacturer": "Example",
        "cpu_count": 8,
        "ram_total_mb": 16384,
        "os_architecture": "x86_64",
        "management_ip": "192.0.2.60",
        "management_mac": "52:54:00:00:00:60",
        "discovery_method": "inband",
    }


def legacy_btb_report():
    return {
        "primary_id": "btb01",
        "mac": "52:54:00:00:00:70",
        "current_ip": "192.0.2.70",
        "timestamp": "2026-12-21T20:00:00Z",
        "source": "hw-discovery",
        "cpu_count": 16,
        "ram_total_mb": 32768,
        "system": {"manufacturer": "Example", "product": "BTB", "serial": "BTB01", "uuid": ""},
        "cpu": {"lscpu": [{"field": "CPU(s):", "data": "16"}, {"field": "Model name:", "data": "X"}]},
        "disks": {
            "blockdevices": [
                {"path": "/dev/sda", "type": "disk", "size": 1000000000, "rota": False,
                 "children": [{"path": "/dev/sda1", "type": "part"}]},
                {"path": "/dev/loop0", "type": "loop", "size": 10},
            ]
        },
        "nics": [
            {"ifname": "lo", "address": "00:00:00:00:00:00"},
            {"ifname": "eno1", "address": "52:54:00:00:00:70", "operstate": "UP",
             "addr_info": [{"family": "inet", "local": "192.0.2.70"}]},
        ],
    }


class SchemaTests(unittest.TestCase):
    def test_vendored_schema_matches_recorded_sha256(self):
        self.assertTrue(discovery_schema.verify_schema_hash())
        recorded = discovery_schema.SCHEMA_HASH_FILE.read_text().split()[0]
        self.assertEqual(
            recorded, hashlib.sha256(discovery_schema.SCHEMA_FILE.read_bytes()).hexdigest()
        )
        schema = discovery_schema.load_schema()
        self.assertEqual(schema["$schema"], "https://json-schema.org/draft/2020-12/schema")
        self.assertEqual(schema["properties"]["schema_version"], {"const": "1.0"})

    def test_valid_report_passes_both_validators(self):
        self.assertEqual(discovery_schema.validate_stdlib(v1_report()), [])
        if discovery_schema.jsonschema_available():
            self.assertEqual(discovery_schema.validate_jsonschema(v1_report()), [])

    def test_invalid_reports_fail_both_validators(self):
        bad_mac = v1_report()
        bad_mac["identity"]["primary_mac"] = "52-54-00-fa-19-bc"
        missing_identity = v1_report()
        del missing_identity["identity"]
        wrong_version = v1_report(schema_version="2.0")
        bad_uuid = v1_report()
        bad_uuid["identity"]["node_uuid"] = "nope"
        bad_time = v1_report(collected_at="yesterday")
        bad_enum = v1_report()
        bad_enum["provenance"]["discovery_mode"] = "pxe"
        for report in (bad_mac, missing_identity, wrong_version, bad_uuid, bad_time, bad_enum):
            with self.subTest(report=report.get("schema_version")):
                self.assertTrue(discovery_schema.validate_stdlib(report))
                if discovery_schema.jsonschema_available():
                    self.assertTrue(discovery_schema.validate_jsonschema(report))

    def test_legacy_reports_normalize_to_valid_1_0(self):
        for raw in (legacy_ipa_report(), legacy_inband_report(), legacy_btb_report()):
            normalized = discovery_schema.normalize_legacy(raw)
            self.assertEqual(discovery_schema.validate_report(normalized), [], raw["primary_id"])
        ipa = discovery_schema.normalize_legacy(legacy_ipa_report())
        self.assertEqual(ipa["identity"]["primary_mac"], "52:54:00:fa:19:bc")
        self.assertEqual(ipa["identity"]["node_uuid"], SYSTEM_UUID)
        self.assertEqual(ipa["cpu"]["count"], 32)
        self.assertEqual(ipa["memory"]["total_mb"], 31 * 1024)
        self.assertEqual(ipa["disks"][0]["size_bytes"], int(465.76 * 1024 ** 3))
        self.assertEqual(ipa["collected_at"], "2026-12-21T20:00:00Z")
        self.assertEqual(ipa["provenance"]["normalized_from"], "legacy")
        self.assertIn("disks_detailed", ipa)
        btb = discovery_schema.normalize_legacy(legacy_btb_report())
        self.assertEqual([d["device"] for d in btb["disks"]], ["/dev/sda"])
        self.assertEqual(btb["nics"][1]["ipv4"], "192.0.2.70")
        self.assertEqual(
            btb["identity"]["node_uuid"],
            str(uuid.uuid5(uuid.NAMESPACE_URL, "urn:hw-discovery:BTB01")),
        )
        inband = discovery_schema.normalize_legacy(legacy_inband_report())
        self.assertEqual(inband["provenance"]["discovery_mode"], "inband")
        self.assertEqual(inband["bmc"]["address"], "192.0.2.60")

    def test_placeholder_serial_becomes_null(self):
        raw = legacy_ipa_report()
        raw["system"]["serial"] = "To Be Filled By O.E.M."
        self.assertIsNone(discovery_schema.normalize_legacy(raw)["identity"]["serial"])


class PipelineApiTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.original_database_url = server.DATABASE_URL
        self.original_ansible_working_dir = server.ANSIBLE_WORKING_DIR
        if not os.environ.get("DATABASE_URL"):
            raise RuntimeError("DATABASE_URL is required to run the backend tests.")
        server.DATABASE_URL = os.environ["DATABASE_URL"]
        server.ANSIBLE_WORKING_DIR = Path(self.temp_dir.name) / "ansible"
        server.ANSIBLE_WORKING_DIR.mkdir()
        server.initialize_database()
        with server.connect_database() as connection:
            connection.execute(
                "TRUNCATE TABLE nodes, app_settings, job_runs, discovered_hosts CASCADE"
            )
            connection.execute("DELETE FROM schema_migrations WHERE version > 0")
        server.initialize_database()
        self.start_server()

    def start_server(self):
        self.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.ApiHandler)
        self.thread = threading.Thread(target=self.httpd.serve_forever)
        self.thread.start()

    def stop_server(self):
        self.httpd.shutdown()
        self.thread.join()
        self.httpd.server_close()

    def tearDown(self):
        self.stop_server()
        server.DATABASE_URL = self.original_database_url
        server.ANSIBLE_WORKING_DIR = self.original_ansible_working_dir
        self.temp_dir.cleanup()

    def request(self, method, path, payload=None, headers=None, raw=None):
        connection = http.client.HTTPConnection(*self.httpd.server_address)
        body = raw if raw is not None else (json.dumps(payload) if payload is not None else None)
        sent = {"Content-Type": "application/json"} if body is not None else {}
        sent.update(headers or {})
        connection.request(method, path, body=body, headers=sent)
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response.status, json.loads(data) if data else None

    def rows(self, sql, params=()):
        with server.connect_database() as connection:
            return connection._connection.execute(sql, params).fetchall()

    # migrations -------------------------------------------------------
    def test_migrations_are_recorded_and_idempotent(self):
        versions = [r["version"] for r in self.rows("SELECT version FROM schema_migrations ORDER BY version")]
        self.assertEqual(versions, [1, 2, 3])
        before = self.rows("SELECT version, applied_at FROM schema_migrations ORDER BY version")
        server.initialize_database()
        server.initialize_database()
        self.assertEqual(
            before, self.rows("SELECT version, applied_at FROM schema_migrations ORDER BY version")
        )
        tables = {
            r["table_name"]
            for r in self.rows(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
            )
        }
        self.assertTrue(
            {"nodes", "app_settings", "schema_migrations", "discovered_hosts", "job_runs", "job_run_logs"}
            <= tables
        )
        indexes = {
            r["indexname"] for r in self.rows("SELECT indexname FROM pg_indexes WHERE schemaname = 'public'")
        }
        self.assertTrue(
            {
                "discovered_hosts_serial_idx",
                "discovered_hosts_primary_mac_idx",
                "discovered_hosts_status_idx",
                "discovered_hosts_last_seen_idx",
                "discovered_hosts_payload_idx",
                "job_runs_step_idx",
                "job_runs_status_idx",
            }
            <= indexes
        )

    def test_existing_tables_are_unchanged(self):
        columns = {
            (r["table_name"], r["column_name"], r["data_type"])
            for r in self.rows(
                "SELECT table_name, column_name, data_type FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name IN ('nodes', 'app_settings')"
            )
        }
        self.assertIn(("nodes", "inventory_json", "text"), columns)
        self.assertIn(("nodes", "is_placeholder", "integer"), columns)
        self.assertIn(("app_settings", "value_json", "text"), columns)

    # intake -----------------------------------------------------------
    def test_schema_1_0_report_is_stored(self):
        status, body = self.request("POST", "/api/v1/inspections", v1_report())
        self.assertEqual(status, 202, body)
        self.assertEqual(body["node_uuid"], SYSTEM_UUID)
        self.assertTrue(body["created"])
        host = self.rows("SELECT * FROM discovered_hosts")[0]
        self.assertEqual(host["schema_version"], "1.0")
        self.assertEqual(host["report_id"], REPORT_ID)
        self.assertEqual(host["serial"], "ABC1234")
        self.assertEqual(host["primary_mac"], "52:54:00:fa:19:bc")
        self.assertEqual(host["status"], "discovered")
        self.assertEqual(host["raw_payload"]["report_id"], REPORT_ID)
        node = self.rows("SELECT * FROM nodes WHERE uuid = %s", (SYSTEM_UUID,))[0]
        inventory = json.loads(node["inventory_json"])
        self.assertEqual(inventory["disks"][0]["name"], "/dev/sda")
        self.assertEqual(inventory["interfaces"][0]["mac_address"], "52:54:00:fa:19:bc")
        self.assertEqual(node["serial_number"], "ABC1234")

    def test_legacy_reports_are_normalized_and_stored(self):
        for raw in (legacy_ipa_report(), legacy_inband_report(), legacy_btb_report()):
            status, body = self.request("POST", "/api/v1/inspections", raw)
            self.assertEqual(status, 202, body)
        hosts = self.rows("SELECT primary_id, schema_version, payload FROM discovered_hosts ORDER BY primary_id")
        self.assertEqual([h["primary_id"] for h in hosts], ["abc1234", "btb01", "inband01"])
        self.assertTrue(all(h["schema_version"] == "legacy" for h in hosts))
        self.assertEqual(hosts[0]["payload"]["identity"]["primary_mac"], "52:54:00:fa:19:bc")

    def test_existing_envelope_still_works_and_is_mirrored(self):
        envelope = {
            "uuid": NODE_UUID,
            "bmc_address": "192.0.2.21",
            "inventory": {
                "system_vendor": {"serial_number": "NODE-SERIAL-01"},
                "interfaces": [{"name": "eno1", "mac_address": "52:54:00:fa:19:bc", "state": "up"}],
            },
        }
        status, body = self.request("POST", "/api/v1/inspections", envelope)
        self.assertEqual(status, 202)
        self.assertEqual(body["uuid"], NODE_UUID)
        self.assertEqual(body["status"], "stored")
        node = self.rows("SELECT * FROM nodes WHERE uuid = %s", (NODE_UUID,))[0]
        self.assertEqual(json.loads(node["inventory_json"]), envelope["inventory"])
        host = self.rows("SELECT * FROM discovered_hosts WHERE node_uuid = %s", (NODE_UUID,))[0]
        self.assertEqual(host["serial"], "NODE-SERIAL-01")
        self.assertEqual(host["bmc_address"], "192.0.2.21")
        status, body = self.request(
            "POST", "/api/v1/inspections", {"uuid": "not-a-uuid", "inventory": {}}
        )
        self.assertEqual(status, 400)
        self.assertIn("valid node UUID", body["error"])

    def test_duplicate_report_id_is_idempotent(self):
        self.assertEqual(self.request("POST", "/api/v1/inspections", v1_report())[0], 202)
        before = self.rows("SELECT last_seen_at, updated_at FROM discovered_hosts")
        status, body = self.request("POST", "/api/v1/inspections", v1_report())
        self.assertEqual(status, 200, body)
        self.assertEqual(body["status"], "duplicate")
        self.assertEqual(before, self.rows("SELECT last_seen_at, updated_at FROM discovered_hosts"))
        newer = v1_report(report_id="1b6f1d1e-5a52-4a57-9d7e-3f2c1b0a9e89")
        self.assertEqual(self.request("POST", "/api/v1/inspections", newer)[0], 202)
        status, _ = self.request(
            "POST", "/api/v1/inspections", v1_report(), headers={"Idempotency-Key": REPORT_ID}
        )
        self.assertEqual(status, 202)

    def test_invalid_payloads_return_400(self):
        bad = v1_report()
        bad["identity"]["primary_mac"] = "52-54-00-fa-19-bc"
        status, body = self.request("POST", "/api/v1/inspections", bad)
        self.assertEqual(status, 400)
        self.assertTrue(body["errors"])
        status, body = self.request("POST", "/api/v1/inspections", v1_report(schema_version="2.0"))
        self.assertEqual(status, 400)
        status, _ = self.request("POST", "/api/v1/inspections", raw=b"[1, 2]")
        self.assertEqual(status, 400)
        status, _ = self.request("POST", "/api/v1/inspections", raw=b"{not json")
        self.assertEqual(status, 400)
        status, _ = self.request(
            "POST", f"/api/v1/inspections/{NODE_UUID}", v1_report()
        )
        self.assertEqual(status, 400)
        status, _ = self.request(
            "POST", f"/api/v1/inspections/{SYSTEM_UUID}", v1_report()
        )
        self.assertEqual(status, 202)
        self.assertEqual(self.rows("SELECT count(*) AS n FROM discovered_hosts")[0]["n"], 1)

    def test_minor_version_1_x_is_accepted(self):
        status, body = self.request("POST", "/api/v1/inspections", v1_report(schema_version="1.1"))
        self.assertEqual(status, 202, body)
        self.assertEqual(self.rows("SELECT schema_version FROM discovered_hosts")[0]["schema_version"], "1.1")

    def test_oversized_report_returns_413(self):
        import socket

        size = 2 * 1024 * 1024 + 10
        with socket.create_connection(self.httpd.server_address, timeout=10) as sock:
            sock.sendall(
                b"POST /api/v1/inspections HTTP/1.1\r\nHost: localhost\r\n"
                b"Content-Type: application/json\r\nContent-Length: "
                + str(size).encode()
                + b"\r\n\r\n"
            )
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
        self.assertIn(b" 413 ", data.split(b"\r\n", 1)[0])

    def test_serial_conflict_flags_host(self):
        self.request("POST", "/api/v1/inspections", v1_report())
        changed = v1_report(report_id="2b6f1d1e-5a52-4a57-9d7e-3f2c1b0a9e89")
        changed["identity"] = dict(changed["identity"], serial="OTHER99")
        status, body = self.request("POST", "/api/v1/inspections", changed)
        self.assertEqual(status, 202)
        self.assertTrue(body["conflict"])
        self.assertEqual(self.rows("SELECT status FROM discovered_hosts")[0]["status"], "conflict")

    def test_discovered_hosts_read_endpoints(self):
        self.request("POST", "/api/v1/inspections", v1_report())
        status, body = self.request("GET", "/api/v1/discovery/hosts")
        self.assertEqual(status, 200)
        self.assertEqual(len(body["hosts"]), 1)
        self.assertNotIn("payload", body["hosts"][0])
        status, body = self.request("GET", f"/api/v1/discovery/hosts/{SYSTEM_UUID}")
        self.assertEqual(status, 200)
        self.assertEqual(body["payload"]["primary_id"], "abc1234")
        status, _ = self.request("GET", f"/api/v1/discovery/hosts/{NODE_UUID}")
        self.assertEqual(status, 404)
        status, body = self.request("GET", "/api/v1/discovery/hosts?status=installed")
        self.assertEqual(body["hosts"], [])

    def test_deleting_a_node_removes_its_discovered_host(self):
        self.request("POST", "/api/v1/inspections", v1_report())
        status, _ = self.request("DELETE", f"/api/v1/nodes/{SYSTEM_UUID}")
        self.assertEqual(status, 200)
        self.assertEqual(self.rows("SELECT count(*) AS n FROM discovered_hosts")[0]["n"], 0)

    # intake token -----------------------------------------------------
    def test_intake_token_requires_https_then_token(self):
        import ssl
        import subprocess

        token_file = Path(self.temp_dir.name) / "intake-token"
        token_file.write_text("example-intake-token\n")
        cert = Path(self.temp_dir.name) / "cert.pem"
        key = Path(self.temp_dir.name) / "key.pem"
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
             "-subj", "/CN=localhost", "-keyout", str(key), "-out", str(cert)],
            check=True, capture_output=True,
        )
        # Another test module patches ssl.SSLSocket from two threads at once and
        # can leave the fake class in place; restore the real one for this test.
        ssl_patch = patch.object(server.ssl, "SSLSocket", REAL_SSL_SOCKET)
        ssl_patch.start()
        self.addCleanup(ssl_patch.stop)
        with patch.object(server, "DISCOVERY_INTAKE_TOKEN_FILE", str(token_file)):
            # Loopback HTTP with the token is allowed by default (design 2.5).
            status, _ = self.request(
                "POST", "/api/v1/inspections", v1_report(),
                headers={"Authorization": "Bearer example-intake-token"},
            )
            self.assertEqual(status, 202)
            status, _ = self.request(
                "POST", "/api/v1/inspections", v1_report(report_id=None),
                headers={"Authorization": "Bearer wrong"},
            )
            self.assertEqual(status, 401)
            # Loopback HTTP is refused when the operator turns the exception off.
            with patch.object(server, "DISCOVERY_INTAKE_ALLOW_LOOPBACK_HTTP", False):
                status, _ = self.request(
                    "POST", "/api/v1/inspections", v1_report(),
                    headers={"Authorization": "Bearer example-intake-token"},
                )
                self.assertEqual(status, 426)
            # Non-loopback plain HTTP is always refused when a token is configured.
            with patch.object(server.ApiHandler, "loopback_intake_allowed", lambda self: False):
                status, _ = self.request(
                    "POST", "/api/v1/inspections", v1_report(),
                    headers={"Authorization": "Bearer example-intake-token"},
                )
                self.assertEqual(status, 426)
            self.stop_server()
            self.start_server()
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.sslsocket_class = REAL_SSL_SOCKET
            context.load_cert_chain(cert, key)
            self.httpd.socket = context.wrap_socket(self.httpd.socket, server_side=True)

            def tls_post(headers):
                client = ssl._create_unverified_context()
                client.sslsocket_class = REAL_SSL_SOCKET
                conn = http.client.HTTPSConnection(*self.httpd.server_address, context=client)
                conn.request(
                    "POST", "/api/v1/inspections", body=json.dumps(v1_report()),
                    headers={"Content-Type": "application/json", **headers},
                )
                response = conn.getresponse()
                response.read()
                conn.close()
                return response.status

            self.assertEqual(tls_post({}), 401)
            self.assertEqual(tls_post({"Authorization": "Bearer wrong"}), 401)
            # 200: the same report_id was already stored by the loopback HTTP post.
            self.assertEqual(tls_post({"Authorization": "Bearer example-intake-token"}), 200)
            # Unreadable token file fails closed.
            with patch.object(server, "DISCOVERY_INTAKE_TOKEN_FILE", str(token_file) + ".missing"):
                self.assertEqual(tls_post({"Authorization": "Bearer example-intake-token"}), 401)

    def test_intake_open_when_token_unset(self):
        with patch.object(server, "DISCOVERY_INTAKE_TOKEN_FILE", ""):
            status, _ = self.request(
                "POST", "/api/v1/inspections", v1_report(), headers={"Authorization": "Bearer whatever"}
            )
        self.assertEqual(status, 202)

    # jobs -------------------------------------------------------------
    def write_status(self, request_id, **fields):
        status_dir = server.ANSIBLE_WORKING_DIR / "ocp-install-runner" / "status"
        status_dir.mkdir(parents=True, exist_ok=True)
        doc = {"schema_version": 1, "request_id": request_id, "state": "succeeded"}
        doc.update(fields)
        (status_dir / f"{request_id}.json").write_text(json.dumps(doc))

    def test_job_runs_sync_list_and_redacted_log(self):
        self.write_status(
            "req-0000-0001",
            state="failed",
            exit_code=2,
            message="failed with password=hunter2",
            requested_at="2026-12-21T20:00:00Z",
            files={"install_config": {"path": "ocp/install-config.yaml", "sha256": "ab"}},
        )
        self.write_status(
            "req-0000-0002", job_id="postconfigure-cluster", requested_at="2026-12-21T21:00:00Z"
        )
        logs = server.ANSIBLE_WORKING_DIR / "ocp-install-runner" / "logs"
        logs.mkdir(parents=True)
        (logs / "req-0000-0001.redacted.log").write_text(
            "TASK start\ntoken=abc123\nAuthorization: Bearer zzz\nhttps://u:p@example.invalid/x\n"
        )
        (logs / "req-0000-0001.log").write_text("raw password=should-not-be-read\n")
        status, body = self.request("GET", "/api/v1/jobs")
        self.assertEqual(status, 200)
        jobs = {j["request_id"]: j for j in body["jobs"]}
        self.assertEqual(jobs["req-0000-0001"]["step_id"], "03")
        self.assertEqual(jobs["req-0000-0001"]["job_id"], "install-cluster")
        self.assertEqual(jobs["req-0000-0001"]["exit_code"], 2)
        self.assertNotIn("hunter2", jobs["req-0000-0001"]["message"])
        self.assertEqual(jobs["req-0000-0002"]["step_id"], "04")
        self.assertEqual(body["jobs"][0]["request_id"], "req-0000-0002")
        status, body = self.request("GET", "/api/v1/jobs?step=04")
        self.assertEqual([j["request_id"] for j in body["jobs"]], ["req-0000-0002"])
        status, job = self.request("GET", "/api/v1/jobs/req-0000-0001")
        self.assertEqual(job["status"], "failed")
        status, log = self.request("GET", "/api/v1/jobs/req-0000-0001/log")
        text = "".join(c["content"] for c in log["chunks"])
        self.assertIn("TASK start", text)
        for secret in ("abc123", "zzz", "u:p@", "should-not-be-read"):
            self.assertNotIn(secret, text)
        # Listing again does not duplicate chunks.
        self.request("GET", "/api/v1/jobs")
        _, again = self.request("GET", "/api/v1/jobs/req-0000-0001/log")
        self.assertEqual(len(again["chunks"]), len(log["chunks"]))
        # Appended output becomes a new chunk after the previous seq.
        with open(logs / "req-0000-0001.redacted.log", "a") as handle:
            handle.write("done\n")
        last = log["chunks"][-1]["seq"]
        _, tail = self.request("GET", f"/api/v1/jobs/req-0000-0001/log?after={last}")
        self.assertEqual("".join(c["content"] for c in tail["chunks"]), "done\n")
        status, _ = self.request("GET", "/api/v1/jobs/req-9999-none")
        self.assertEqual(status, 404)

    def test_log_chunks_split_on_lines_within_limit(self):
        data = b"".join(b"line %d\n" % i for i in range(20000))
        chunks = pipeline_store.split_log_chunks(data)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(piece) <= 64 * 1024 and piece.endswith(b"\n") for _, piece in chunks))
        self.assertEqual(b"".join(piece for _, piece in chunks), data)
        offsets = [offset for offset, _ in chunks]
        self.assertEqual(offsets[1], len(chunks[0][1]))

    def test_pending_request_is_recorded_as_waiting(self):
        requests = server.ANSIBLE_WORKING_DIR / "ocp-install-requests"
        requests.mkdir()
        (requests / "req-0000-0003.json").write_text(
            json.dumps({"request_id": "req-0000-0003", "requested_at": "2026-12-21T20:00:00Z", "files": {}})
        )
        _, body = self.request("GET", "/api/v1/jobs")
        self.assertEqual(body["jobs"][0]["status"], "waiting")



    def test_redaction_is_linear_on_long_runs(self):
        import time

        n = 128 * 1024
        samples = [
            "aB3" * (n // 3),
            "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVphYmNkZWZnaGlqa2xtbm9wcXJzdHV2d3h5ejAxMjM0NTY3ODkrLw==" * (n // 84),
            'password="' + "a" * n,
            ("-----BEGIN " + "RSA PRIVATE KEY-----") + "\n" + "abcd" * (n // 4),
            "://" * (n // 3),
        ]
        for sample in samples:
            start = time.perf_counter()
            pipeline_store.redact(sample)
            self.assertLess(time.perf_counter() - start, 0.5)

    def test_redaction_edge_cases(self):
        self.assertEqual(
            pipeline_store.redact("password: |\n  hunter2\nnext: 1\n"),
            "password: [REDACTED]\nnext: 1\n",
        )
        self.assertNotIn("defGHI", pipeline_store.redact('{"password": "abc\\"defGHI"}'))
        self.assertEqual(pipeline_store.redact("https://u:p@w0rd@h.example/x"), "https://[REDACTED]@h.example/x")
        self.assertEqual(pipeline_store.redact("ansible --password value"), "ansible --password [REDACTED]")

    def test_pem_key_spanning_chunk_boundary_is_redacted(self):
        rid = "req-pem0-0001"
        self.write_status(rid, state="succeeded")
        logs = server.ANSIBLE_WORKING_DIR / "ocp-install-runner" / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        filler = "".join(f"filler line {i:05d} " + "x" * 40 + "\n" for i in range(1400))
        filler = filler[: 64 * 1024 - 20]
        filler = filler[: filler.rfind("\n") + 1]
        filler += "y" * (64 * 1024 - 10 - len(filler.encode())) + "\n"
        body = "\n".join("SECRETBODYLINE%02dabcdef" % i for i in range(8))
        text = filler + "" + PEM_BEGIN_OPENSSH + "\n" + body + "\n" + PEM_END_OPENSSH + "\nafter\n"
        (logs / f"{rid}.redacted.log").write_text(text)
        self.request("GET", "/api/v1/jobs")
        _, log = self.request("GET", f"/api/v1/jobs/{rid}/log")
        joined = "".join(c["content"] for c in log["chunks"])
        self.assertNotIn("SECRETBODYLINE", joined)
        self.assertIn("[REDACTED PRIVATE KEY]", joined)
        self.assertIn("after", joined)
        self.assertGreater(len(log["chunks"]), 1)

    def test_open_pem_block_is_held_until_closed_across_syncs(self):
        rid = "req-pem0-0002"
        self.write_status(rid, state="running", started_at="2099-01-01T00:00:00Z")
        logs = server.ANSIBLE_WORKING_DIR / "ocp-install-runner" / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        path = logs / f"{rid}.redacted.log"
        path.write_text("start\n" + PEM_BEGIN_RSA + "\nOPENBODYONE\n")
        self.request("GET", "/api/v1/jobs")
        with open(path, "a") as handle:
            handle.write("OPENBODYTWO\n" + PEM_END_RSA + "\nend\n")
        self.request("GET", "/api/v1/jobs")
        _, log = self.request("GET", f"/api/v1/jobs/{rid}/log")
        joined = "".join(c["content"] for c in log["chunks"])
        self.assertNotIn("OPENBODY", joined)
        self.assertIn("end", joined)

    def test_malformed_json_intake_returns_400(self):
        cases = {
            "nan": b'{"primary_id": "a", "x": NaN}',
            "infinity": b'{"primary_id": "a", "x": Infinity}',
            "nul": b'{"uuid": "8a4f91c2-38d1-4bda-912c-bbfa47821001", "inventory": {}, "hostname": "a\\u0000b"}',
            "deep": b"[" * 200000 + b"]" * 200000,
            "surrogate": b'{"uuid": "8a4f91c2-38d1-4bda-912c-bbfa47821001", "inventory": {"a": "\\ud800"}}',
        }
        for name, raw in cases.items():
            with self.subTest(name=name):
                status, body = self.request("POST", "/api/v1/inspections", raw=raw)
                self.assertEqual(status, 400, body)
                self.assertNotIn("codec", body["error"])

    def test_bad_status_file_does_not_break_jobs(self):
        self.write_status("req-good-0001", state="succeeded")
        status_dir = server.ANSIBLE_WORKING_DIR / "ocp-install-runner" / "status"
        (status_dir / "req-nul0-0001.json").write_text(
            '{"request_id": "req-nul0-0001", "state": "failed", "message": "bad\\u0000message"}'
        )
        (status_dir / "req-bad0-00001.json").write_text("{not json")
        for path in ("/api/v1/jobs", "/api/v1/jobs/req-good-0001", "/api/v1/jobs/req-good-0001/log"):
            status, body = self.request("GET", path)
            self.assertEqual(status, 200, (path, body))
        _, body = self.request("GET", "/api/v1/jobs/req-nul0-0001")
        self.assertEqual(body["message"], "badmessage")

    def test_withdrawn_pending_request_becomes_cancelled(self):
        requests = server.ANSIBLE_WORKING_DIR / "ocp-install-requests"
        requests.mkdir(exist_ok=True)
        path = requests / "req-0000-0009.json"
        path.write_text(json.dumps({"request_id": "req-0000-0009", "files": {}}))
        _, body = self.request("GET", "/api/v1/jobs")
        self.assertEqual(body["jobs"][0]["status"], "waiting")
        path.unlink()
        _, body = self.request("GET", "/api/v1/jobs")
        self.assertEqual(body["jobs"][0]["status"], "cancelled")

    def test_running_without_heartbeat_falls_back_to_started_at(self):
        self.write_status("req-old0-00001", state="running", started_at="2020-01-01T00:00:00Z")
        _, body = self.request("GET", "/api/v1/jobs/req-old0-00001")
        self.assertEqual(body["status"], "interrupted")

    def test_validator_parity_for_integral_floats_and_trailing_newline(self):
        report = v1_report()
        report["cpu"]["count"] = 32.0
        self.assertTrue(discovery_schema.validate_stdlib(report))
        if discovery_schema.jsonschema_available():
            self.assertTrue(discovery_schema.validate_jsonschema(report))
        report = v1_report(primary_id="abc1234\n")
        self.assertTrue(discovery_schema.validate_stdlib(report))
        if discovery_schema.jsonschema_available():
            self.assertTrue(discovery_schema.validate_jsonschema(report))

    def _parallel_jobs_get(self, threads, path="/api/v1/jobs"):
        import threading as th

        barrier = th.Barrier(threads)
        results = []

        def poll():
            barrier.wait()
            results.append(self.request("GET", path)[0])

        workers = [th.Thread(target=poll) for _ in range(threads)]
        for w in workers:
            w.start()
        for w in workers:
            w.join(60)
        return results

    def test_parallel_jobs_polls_never_duplicate_log_chunks(self):
        for threads in (2, 4, 8):
            with self.subTest(threads=threads):
                rid = "req-race-%04d" % threads
                self.write_status(rid, state="running", started_at="2099-01-01T00:00:00Z")
                logs = server.ANSIBLE_WORKING_DIR / "ocp-install-runner" / "logs"
                logs.mkdir(parents=True, exist_ok=True)
                lines = ["race %04d line %05d\n" % (threads, i) for i in range(6000)]
                (logs / f"{rid}.redacted.log").write_text("".join(lines))
                results = self._parallel_jobs_get(threads)
                self.assertEqual(results, [200] * threads)
                _, log = self.request("GET", f"/api/v1/jobs/{rid}/log")
                stored = "".join(c["content"] for c in log["chunks"]).splitlines()
                self.assertEqual(len(stored), len(lines))
                self.assertEqual(stored, [line.rstrip("\n") for line in lines])
                seqs = [c["seq"] for c in log["chunks"]]
                self.assertEqual(seqs, list(range(len(seqs))))

    def test_parallel_polls_while_log_grows_store_each_line_once(self):
        import threading as th

        rid = "req-grow-0001"
        self.write_status(rid, state="running", started_at="2099-01-01T00:00:00Z")
        logs = server.ANSIBLE_WORKING_DIR / "ocp-install-runner" / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        path = logs / f"{rid}.redacted.log"
        path.write_text("")
        stop = th.Event()
        errors = []

        def poller():
            while not stop.is_set():
                try:
                    if self.request("GET", "/api/v1/jobs")[0] != 200:
                        errors.append("status")
                except Exception as error:  # noqa: BLE001
                    errors.append(repr(error))

        pollers = [th.Thread(target=poller) for _ in range(3)]
        for p in pollers:
            p.start()
        expected = []
        for i in range(40):
            line = "grow line %03d\n" % i
            with open(path, "a") as handle:
                handle.write(line)
            expected.append(line.rstrip("\n"))
        stop.set()
        for p in pollers:
            p.join(60)
        self.request("GET", "/api/v1/jobs")
        _, log = self.request("GET", f"/api/v1/jobs/{rid}/log")
        stored = "".join(c["content"] for c in log["chunks"]).splitlines()
        self.assertEqual(errors, [])
        self.assertEqual(stored, expected)


if __name__ == "__main__":
    unittest.main()
