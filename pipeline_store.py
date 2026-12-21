"""PostgreSQL persistence for discovered hosts and runner job runs.

ocp-metal-ui owns these tables and their migrations (design sections 3 and
4). The runner never gets database credentials: it writes status and redacted
log files in the shared workspace, and the UI copies them here.

Every function takes an open connection (server.connect_database()), so the
caller controls the transaction and the advisory lock.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from psycopg.types.json import Jsonb

# --------------------------------------------------------------------------
# Migrations
# --------------------------------------------------------------------------

MIGRATION_1_BASELINE = []  # nodes and app_settings already exist; record only.

MIGRATION_2_DISCOVERED_HOSTS = [
    """
    CREATE TABLE IF NOT EXISTS discovered_hosts (
        node_uuid       TEXT PRIMARY KEY REFERENCES nodes(uuid) ON DELETE CASCADE,
        primary_id      TEXT NOT NULL,
        serial          TEXT,
        primary_mac     TEXT,
        boot_mac        TEXT,
        hostname        TEXT,
        bmc_address     TEXT,
        status          TEXT NOT NULL DEFAULT 'discovered'
                        CHECK (status IN ('discovered','assigned','installing','installed','conflict','retired')),
        schema_version  TEXT NOT NULL,
        discovery_mode  TEXT,
        report_id       TEXT,
        payload         JSONB NOT NULL,
        raw_payload     JSONB,
        first_seen_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
        last_seen_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS discovered_hosts_serial_idx ON discovered_hosts (serial)",
    "CREATE INDEX IF NOT EXISTS discovered_hosts_primary_mac_idx ON discovered_hosts (primary_mac)",
    "CREATE INDEX IF NOT EXISTS discovered_hosts_status_idx ON discovered_hosts (status)",
    "CREATE INDEX IF NOT EXISTS discovered_hosts_last_seen_idx ON discovered_hosts (last_seen_at DESC)",
    "CREATE INDEX IF NOT EXISTS discovered_hosts_payload_idx ON discovered_hosts USING GIN (payload jsonb_path_ops)",
]

MIGRATION_3_JOB_RUNS = [
    """
    CREATE TABLE IF NOT EXISTS job_runs (
        request_id    TEXT PRIMARY KEY,
        step_id       TEXT NOT NULL CHECK (step_id IN ('01','02','03','04','05')),
        job_id        TEXT NOT NULL,
        playbook      TEXT NOT NULL,
        status        TEXT NOT NULL CHECK (status IN
                        ('waiting','running','succeeded','failed','rejected','cancelled','interrupted')),
        requested_by  TEXT NOT NULL DEFAULT 'ui-admin',
        params_json   JSONB NOT NULL DEFAULT '{}'::jsonb,
        files_json    JSONB NOT NULL DEFAULT '{}'::jsonb,
        message       TEXT,
        code          TEXT,
        exit_code     INTEGER,
        requested_at  TIMESTAMPTZ,
        received_at   TIMESTAMPTZ,
        started_at    TIMESTAMPTZ,
        finished_at   TIMESTAMPTZ,
        heartbeat_at  TIMESTAMPTZ,
        log_path      TEXT,
        updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS job_runs_step_idx ON job_runs (step_id, requested_at DESC)",
    "CREATE INDEX IF NOT EXISTS job_runs_status_idx ON job_runs (status)",
    """
    CREATE TABLE IF NOT EXISTS job_run_logs (
        request_id  TEXT NOT NULL REFERENCES job_runs(request_id) ON DELETE CASCADE,
        seq         INTEGER NOT NULL,
        byte_offset BIGINT NOT NULL,
        content     TEXT NOT NULL,
        created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (request_id, seq)
    )
    """,
]

MIGRATIONS = [
    (1, "baseline", MIGRATION_1_BASELINE),
    (2, "discovered_hosts", MIGRATION_2_DISCOVERED_HOSTS),
    (3, "job_runs_and_job_run_logs", MIGRATION_3_JOB_RUNS),
]


def apply_migrations(connection):
    """Apply pending migrations. Idempotent: a second run changes nothing.

    The caller holds the UI advisory lock (server.connect_database()). Each
    migration runs inside the caller's transaction.
    """
    connection._connection.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version     INTEGER PRIMARY KEY,
            name        TEXT NOT NULL,
            applied_at  TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    applied = {
        row["version"]
        for row in connection._connection.execute("SELECT version FROM schema_migrations")
    }
    done = []
    for version, name, statements in MIGRATIONS:
        if version in applied:
            continue
        for statement in statements:
            connection._connection.execute(statement)
        connection._connection.execute(
            "INSERT INTO schema_migrations (version, name) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            (version, name),
        )
        done.append(version)
    return done


# --------------------------------------------------------------------------
# discovered_hosts
# --------------------------------------------------------------------------

DISCOVERED_HOST_STATUSES = (
    "discovered", "assigned", "installing", "installed", "conflict", "retired",
)


def _iso(value):
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return value


def _host_row(row, include_payload=True):
    result = dict(row)
    for key in ("first_seen_at", "last_seen_at", "updated_at"):
        result[key] = _iso(result.get(key))
    if not include_payload:
        result.pop("payload", None)
        result.pop("raw_payload", None)
    return result


def get_discovered_host(connection, node_uuid):
    row = connection._connection.execute(
        "SELECT * FROM discovered_hosts WHERE node_uuid = %s", (node_uuid,)
    ).fetchone()
    return _host_row(row) if row else None


def list_discovered_hosts(connection, status=None, limit=500):
    if status:
        rows = connection._connection.execute(
            "SELECT * FROM discovered_hosts WHERE status = %s ORDER BY last_seen_at DESC LIMIT %s",
            (status, limit),
        ).fetchall()
    else:
        rows = connection._connection.execute(
            "SELECT * FROM discovered_hosts ORDER BY last_seen_at DESC LIMIT %s", (limit,)
        ).fetchall()
    return [_host_row(row, include_payload=False) for row in rows]


def upsert_discovered_host(connection, report, raw_payload, schema_version, conflict=False):
    """Store the latest report for one host.

    Returns (created, duplicate). duplicate is True when report_id equals the
    stored report_id for this node; then nothing is changed.
    """
    identity = report.get("identity") or {}
    node_uuid = identity["node_uuid"]
    report_id = report.get("report_id")
    existing = connection._connection.execute(
        "SELECT report_id, status FROM discovered_hosts WHERE node_uuid = %s FOR UPDATE",
        (node_uuid,),
    ).fetchone()
    if existing and report_id and existing["report_id"] == report_id:
        return False, True
    bmc = (report.get("bmc") or {}).get("address")
    provenance = report.get("provenance") or {}
    values = (
        report.get("primary_id"),
        identity.get("serial"),
        identity.get("primary_mac"),
        identity.get("boot_mac"),
        identity.get("hostname"),
        bmc,
        schema_version,
        provenance.get("discovery_mode"),
        report_id,
        Jsonb(report),
        Jsonb(raw_payload),
    )
    if existing is None:
        connection._connection.execute(
            """
            INSERT INTO discovered_hosts
                (node_uuid, primary_id, serial, primary_mac, boot_mac, hostname, bmc_address,
                 status, schema_version, discovery_mode, report_id, payload, raw_payload)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (node_uuid, *values[:6], "conflict" if conflict else "discovered", *values[6:]),
        )
        return True, False
    # Keep operator-driven states (assigned, installing, ...) unless a serial
    # conflict is detected. A conflict always flags the row.
    connection._connection.execute(
        """
        UPDATE discovered_hosts SET
            primary_id = %s, serial = %s, primary_mac = %s, boot_mac = %s, hostname = %s,
            bmc_address = COALESCE(%s, bmc_address),
            status = CASE WHEN %s THEN 'conflict' ELSE status END,
            schema_version = %s, discovery_mode = %s, report_id = %s,
            payload = %s, raw_payload = %s,
            last_seen_at = now(), updated_at = now()
        WHERE node_uuid = %s
        """,
        (*values[:6], conflict, *values[6:], node_uuid),
    )
    return False, False


# --------------------------------------------------------------------------
# job_runs and job_run_logs
# --------------------------------------------------------------------------

JOB_ALLOWLIST = {
    "mirror-images-from-disk": ("01", "playbooks/mirror-imageset-to-edge.yaml"),
    "preconfigure-cluster": ("02", "playbooks/ocp-preinstall-config.yaml"),
    "install-cluster": ("03", "playbooks/ocp-cluster-install.yaml"),
    "postconfigure-cluster": ("04", "playbooks/ocp-postinstall-config.yaml"),
    "install-operators": ("05", "playbooks/ocp-operators.yaml"),
}
JOB_STATUSES = (
    "waiting", "running", "succeeded", "failed", "rejected", "cancelled", "interrupted",
)
REQUEST_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{7,63}$")
RUNNER_DIR = "ocp-install-runner"
REQUESTS_DIR = "ocp-install-requests"
LOG_CHUNK_BYTES = 64 * 1024
MAX_STATUS_BYTES = 64 * 1024
HEARTBEAT_STALE = timedelta(minutes=5)
_SECRET_KEY = r"[A-Za-z0-9_.-]*(?:pass|pwd|secret|token|credential|cred|key|auth|vault|private)[A-Za-z0-9_.-]*"
_REDACTIONS = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
     "[REDACTED PRIVATE KEY]"),
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]+"), r"\1 [REDACTED]"),
    (re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)[^/\s:@]+:[^/\s@]+@"), r"\1[REDACTED]@"),
    (re.compile(r'("' + _SECRET_KEY + r'"\s*:\s*")([^"]*)(")', re.I), r"\1[REDACTED]\3"),
    (re.compile(r"(?i)\b(" + _SECRET_KEY + r")(\s*[=:]\s*)(?!\[REDACTED\])(\"[^\"]*\"|'[^']*'|\S+)"),
     r"\1\2[REDACTED]"),
]


def redact(text):
    """Defensive redaction of log text (design 4.5). The runner redacts first."""
    if not text:
        return text
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


def job_retention():
    raw = os.environ.get("JOB_RUN_RETENTION", "").strip()
    try:
        value = int(raw) if raw else 30
    except ValueError:
        value = 30
    return max(1, value)


def _parse_time(value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _job_row(row):
    result = dict(row)
    for key in (
        "requested_at", "received_at", "started_at", "finished_at", "heartbeat_at", "updated_at",
    ):
        result[key] = _iso(result.get(key))
    return result


def _resolve_job(status):
    job_id = status.get("job_id")
    # A request without job_id is v1 and means install-cluster (step 03).
    if not isinstance(job_id, str) or job_id not in JOB_ALLOWLIST:
        if job_id in (None, ""):
            job_id = "install-cluster"
        else:
            return None
    step_id, playbook = JOB_ALLOWLIST[job_id]
    return job_id, step_id, playbook


def _files_hashes(files):
    """Keep only workspace-relative paths and sha256 values, never contents."""
    result = {}
    if isinstance(files, dict):
        for key, value in files.items():
            if isinstance(value, dict):
                result[str(key)] = {
                    "path": value.get("path") if isinstance(value.get("path"), str) else None,
                    "sha256": value.get("sha256") if isinstance(value.get("sha256"), str) else None,
                }
    return result


def record_job_status(connection, status, now=None):
    """Upsert one runner status document into job_runs. Returns request_id or None."""
    if not isinstance(status, dict):
        return None
    request_id = status.get("request_id")
    if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
        return None
    resolved = _resolve_job(status)
    if resolved is None:
        return None
    job_id, step_id, playbook = resolved
    state = status.get("state") or status.get("status")
    if state == "pending":
        state = "waiting"
    if state not in JOB_STATUSES:
        return None
    heartbeat = _parse_time(status.get("heartbeat_at"))
    now = now or datetime.now(timezone.utc)
    if state == "running" and heartbeat and now - heartbeat > HEARTBEAT_STALE:
        state = "interrupted"
    exit_code = status.get("exit_code")
    if not isinstance(exit_code, int) or isinstance(exit_code, bool):
        exit_code = None
    log_path = f"{RUNNER_DIR}/logs/{request_id}.redacted.log"
    connection._connection.execute(
        """
        INSERT INTO job_runs
            (request_id, step_id, job_id, playbook, status, requested_by, params_json, files_json,
             message, code, exit_code, requested_at, received_at, started_at, finished_at,
             heartbeat_at, log_path)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (request_id) DO UPDATE SET
            step_id = excluded.step_id,
            job_id = excluded.job_id,
            playbook = excluded.playbook,
            status = excluded.status,
            files_json = excluded.files_json,
            message = excluded.message,
            code = excluded.code,
            exit_code = excluded.exit_code,
            requested_at = COALESCE(excluded.requested_at, job_runs.requested_at),
            received_at = COALESCE(excluded.received_at, job_runs.received_at),
            started_at = COALESCE(excluded.started_at, job_runs.started_at),
            finished_at = COALESCE(excluded.finished_at, job_runs.finished_at),
            heartbeat_at = COALESCE(excluded.heartbeat_at, job_runs.heartbeat_at),
            log_path = excluded.log_path,
            updated_at = now()
        """,
        (
            request_id, step_id, job_id, playbook, state,
            status.get("requested_by") if isinstance(status.get("requested_by"), str) else "ui-admin",
            Jsonb(status.get("params") if isinstance(status.get("params"), dict) else {}),
            Jsonb(_files_hashes(status.get("files"))),
            redact(status.get("message")) if isinstance(status.get("message"), str) else None,
            status.get("code") if isinstance(status.get("code"), str) else None,
            exit_code,
            _parse_time(status.get("requested_at")),
            _parse_time(status.get("received_at")),
            _parse_time(status.get("started_at")),
            _parse_time(status.get("finished_at")),
            heartbeat,
            log_path,
        ),
    )
    return request_id


def split_log_chunks(data, start_offset=0, limit=LOG_CHUNK_BYTES):
    """Split bytes into chunks of at most limit bytes, on line boundaries."""
    chunks = []
    offset = start_offset
    position = 0
    while position < len(data):
        end = min(position + limit, len(data))
        if end < len(data):
            newline = data.rfind(b"\n", position, end)
            if newline >= position:
                end = newline + 1
        piece = data[position:end]
        chunks.append((offset, piece))
        offset += len(piece)
        position = end
    return chunks


def _redacted_log_path(workspace, request_id):
    return Path(workspace) / RUNNER_DIR / "logs" / f"{request_id}.redacted.log"


def ingest_redacted_log(connection, workspace, request_id, ingested_bytes):
    """Append new bytes of logs/<request_id>.redacted.log to job_run_logs.

    Reads only the redacted file, never the root-only raw log. ingested_bytes
    is how many file bytes are already stored (tracked in job_runs via the
    chunk offsets, see _stored_log_bytes). Returns the new ingested byte count.
    """
    if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
        return ingested_bytes
    path = _redacted_log_path(workspace, request_id)
    try:
        if path.is_symlink() or not path.is_file():
            return ingested_bytes
        data = path.read_bytes()
    except OSError:
        return ingested_bytes
    if len(data) < ingested_bytes:
        # File replaced or truncated: rebuild this run's chunks.
        connection._connection.execute(
            "DELETE FROM job_run_logs WHERE request_id = %s", (request_id,)
        )
        ingested_bytes = 0
    if len(data) == ingested_bytes:
        return ingested_bytes
    row = connection._connection.execute(
        "SELECT COALESCE(MAX(seq) + 1, 0) AS next_seq FROM job_run_logs WHERE request_id = %s",
        (request_id,),
    ).fetchone()
    seq = int(row["next_seq"])
    for offset, piece in split_log_chunks(data[ingested_bytes:], ingested_bytes):
        connection._connection.execute(
            """
            INSERT INTO job_run_logs (request_id, seq, byte_offset, content)
            VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING
            """,
            (request_id, seq, offset, redact(piece.decode("utf-8", errors="replace"))),
        )
        seq += 1
    return len(data)


def _read_json_file(path, limit=MAX_STATUS_BYTES):
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
            return None
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def sync_job_runs(connection, workspace, now=None):
    """Copy runner status files, pending requests, and redacted logs into PostgreSQL.

    Idempotent: unchanged files produce no new rows.
    """
    workspace = Path(workspace)
    seen = []
    status_dir = workspace / RUNNER_DIR / "status"
    if status_dir.is_dir() and not status_dir.is_symlink():
        for path in sorted(status_dir.glob("*.json")):
            status = _read_json_file(path)
            if isinstance(status, dict) and status.get("request_id") == path.stem:
                request_id = record_job_status(connection, status, now)
                if request_id:
                    seen.append(request_id)
    requests_dir = workspace / REQUESTS_DIR
    if requests_dir.is_dir() and not requests_dir.is_symlink():
        for path in sorted(requests_dir.glob("*.json")):
            request = _read_json_file(path, 16 * 1024)
            if not isinstance(request, dict) or request.get("request_id") != path.stem:
                continue
            exists = connection._connection.execute(
                "SELECT status FROM job_runs WHERE request_id = %s", (path.stem,)
            ).fetchone()
            if exists:
                continue
            record_job_status(connection, {**request, "state": "waiting"}, now)
    known = [
        row["request_id"]
        for row in connection._connection.execute("SELECT request_id FROM job_runs")
    ]
    for request_id in known:
        stored = _stored_log_bytes(connection, request_id)
        _set_stored_log_bytes(
            connection, request_id, ingest_redacted_log(connection, workspace, request_id, stored)
        )
    prune_job_runs(connection)
    return len(seen)


# How many bytes of each redacted log are stored, keyed by request_id. Kept in
# app_settings so a restart does not re-ingest, and so redaction (which can
# change text length) never shifts offsets.
_LOG_PROGRESS_KEY = "job_run_log_progress"


def _stored_log_bytes(connection, request_id):
    row = connection._connection.execute(
        "SELECT value_json FROM app_settings WHERE key = %s", (_LOG_PROGRESS_KEY,)
    ).fetchone()
    progress = json.loads(row["value_json"]) if row else {}
    value = progress.get(request_id, 0)
    return int(value) if isinstance(value, int) else 0


def _set_stored_log_bytes(connection, request_id, value):
    row = connection._connection.execute(
        "SELECT value_json FROM app_settings WHERE key = %s", (_LOG_PROGRESS_KEY,)
    ).fetchone()
    progress = json.loads(row["value_json"]) if row else {}
    if progress.get(request_id) == value:
        return
    progress[request_id] = value
    alive = {
        r["request_id"]
        for r in connection._connection.execute("SELECT request_id FROM job_runs")
    }
    progress = {k: v for k, v in progress.items() if k in alive}
    connection._connection.execute(
        """
        INSERT INTO app_settings (key, value_json) VALUES (%s, %s)
        ON CONFLICT (key) DO UPDATE SET value_json = excluded.value_json
        """,
        (_LOG_PROGRESS_KEY, json.dumps(progress, sort_keys=True)),
    )


def prune_job_runs(connection, keep=None):
    keep = keep or job_retention()
    connection._connection.execute(
        """
        DELETE FROM job_runs WHERE request_id IN (
            SELECT request_id FROM (
                SELECT request_id,
                       row_number() OVER (
                           PARTITION BY step_id
                           ORDER BY COALESCE(requested_at, updated_at) DESC, request_id DESC
                       ) AS rn
                FROM job_runs
                WHERE status NOT IN ('waiting', 'running')
            ) ranked WHERE rn > %s
        )
        """,
        (keep,),
    )


def list_job_runs(connection, step_id=None, limit=200):
    if step_id:
        rows = connection._connection.execute(
            """
            SELECT * FROM job_runs WHERE step_id = %s
            ORDER BY COALESCE(requested_at, updated_at) DESC, request_id DESC LIMIT %s
            """,
            (step_id, limit),
        ).fetchall()
    else:
        rows = connection._connection.execute(
            """
            SELECT * FROM job_runs
            ORDER BY COALESCE(requested_at, updated_at) DESC, request_id DESC LIMIT %s
            """,
            (limit,),
        ).fetchall()
    return [_job_row(row) for row in rows]


def get_job_run(connection, request_id):
    row = connection._connection.execute(
        "SELECT * FROM job_runs WHERE request_id = %s", (request_id,)
    ).fetchone()
    return _job_row(row) if row else None


def get_job_log(connection, request_id, after=-1):
    rows = connection._connection.execute(
        """
        SELECT seq, byte_offset, content, created_at FROM job_run_logs
        WHERE request_id = %s AND seq > %s ORDER BY seq
        """,
        (request_id, after),
    ).fetchall()
    return [
        {
            "seq": row["seq"],
            "byte_offset": row["byte_offset"],
            "content": row["content"],
            "created_at": _iso(row["created_at"]),
        }
        for row in rows
    ]
