"""PostgreSQL persistence for discovered hosts and runner job runs.

ocp-metal-ui owns these tables and their migrations (design sections 3 and
4). The runner never gets database credentials: it writes status and redacted
log files in the shared workspace, and the UI copies them here.

Every function takes an open connection (server.connect_database()), so the
caller controls the transaction and the advisory lock.
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from psycopg.types.json import Jsonb

LOG = logging.getLogger("ocp_metal_ui.pipeline")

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
# Defensive redaction (design 4.5). The runner redacts first; this is a second
# pass. Every pattern below is linear: no leading "[...]*" before the keyword
# (the \b anchors the start), and quoted values use unrolled loops so an
# unterminated quote cannot backtrack quadratically. Redaction runs line by
# line, with a cap on the length of one line segment.
MAX_REDACT_LINE = 64 * 1024
_SECRET_WORD = r"(?:pass|pwd|secret|token|credential|cred|key|auth|vault|private)"
_SECRET_KEY = r"[A-Za-z0-9_.-]*" + _SECRET_WORD + r"[A-Za-z0-9_.-]*"
_KEYWORD = re.compile(_SECRET_WORD, re.I)
_PEM_BEGIN = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
_PEM_END = re.compile(r"-----END [A-Z0-9 ]*PRIVATE KEY-----")
_DQ = r'"(?:[^"\\]|\\.)*"'  # JSON/double-quoted string with escapes
_SQ = r"'(?:[^'\\]|\\.)*'"
_LINE_REDACTIONS = [
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]+"), r"\1 [REDACTED]"),
    # basic auth in URLs; the password may itself contain "@", so stop at the
    # last "@" before the path, query, or whitespace.
    (re.compile(r'("' + _SECRET_KEY + r'"\s*:\s*)' + _DQ, re.I), r'\1"[REDACTED]"'),
    # "--password value" / "--token value" (space separated flag)
    (re.compile(r"(?i)(--?" + _SECRET_KEY + r")(\s+)(?!\[REDACTED\])(?!--?)(\S+)"),
     r"\1\2[REDACTED]"),
    (re.compile(
        r"(?i)\b(" + _SECRET_KEY + r")(\s*[=:]\s*)(?!\[REDACTED\])(" + _DQ + r"|" + _SQ + r"|\S+)"
     ),
     r"\1\2[REDACTED]"),
]
_BLOCK_SCALAR = re.compile(
    r"(?i)^\s*(?:-\s+)?[\"']?" + _SECRET_KEY + r"[\"']?\s*:\s*[|>][+-]?\d*\s*(?:#.*)?$"
)


def _redact_url_credentials(line):
    """Mask user:password@ in URLs with a linear scan.

    The password may itself contain "@", so the credentials end at the last
    "@" before the next "/", whitespace, "?" or "#".
    """
    out = []
    pos = 0
    while True:
        marker = line.find("://", pos)
        if marker < 0:
            out.append(line[pos:])
            return "".join(out)
        start = marker + 3
        end = start
        while end < len(line) and line[end] not in "/\t\r\n ?#":
            end += 1
        authority = line[start:end]
        at = authority.rfind("@")
        out.append(line[pos:start])
        if at > 0 and ":" in authority[:at]:
            out.append("[REDACTED]" + authority[at:])
        else:
            out.append(authority)
        pos = end


def _redact_segment(line):
    if not (_KEYWORD.search(line) or "://" in line or "earer" in line.lower()):
        return line
    if "://" in line:
        line = _redact_url_credentials(line)
    for pattern, replacement in _LINE_REDACTIONS:
        line = pattern.sub(replacement, line)
    return line


def _indent(line):
    return len(line) - len(line.lstrip(" \t"))


def redact_lines(text, state=None):
    """Redact text line by line. Returns (redacted_text, state).

    state carries multi-line context between calls (chunks or syncs):
    {"pem": bool, "block_indent": int|None}. Inside an open PEM private key
    block every line is dropped until the END line. Lines indented under a
    YAML block scalar whose key looks secret are dropped too.
    """
    state = dict(state or {})
    pem = bool(state.get("pem"))
    block_indent = state.get("block_indent")
    out = []
    for raw_line in text.splitlines(keepends=True):
        ending = ""
        line = raw_line
        if line.endswith("\n"):
            ending = "\n"
            line = line[:-1]
            if line.endswith("\r"):
                line = line[:-1]
                ending = "\r\n"
        if pem:
            if _PEM_END.search(line):
                pem = False
            continue
        begin = _PEM_BEGIN.search(line)
        if begin:
            out.append(line[: begin.start()] + "[REDACTED PRIVATE KEY]" + ending)
            if not _PEM_END.search(line, begin.end()):
                pem = True
            continue
        if block_indent is not None:
            if not line.strip():
                out.append(ending)
                continue
            if _indent(line) > block_indent:
                continue
            block_indent = None
        pieces = []
        for start in range(0, max(len(line), 1), MAX_REDACT_LINE):
            pieces.append(_redact_segment(line[start : start + MAX_REDACT_LINE]))
        redacted = "".join(pieces)
        if _BLOCK_SCALAR.match(line):
            block_indent = _indent(line)
        out.append(redacted + ending)
    return "".join(out), {"pem": pem, "block_indent": block_indent}


def redact(text):
    """Defensive redaction of a standalone string (design 4.5)."""
    if not text:
        return text
    return redact_lines(text)[0]


def strip_nul(value):
    """Remove NUL characters from every string in a JSON-like value."""
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, list):
        return [strip_nul(item) for item in value]
    if isinstance(value, dict):
        return {
            (k.replace("\x00", "") if isinstance(k, str) else k): strip_nul(v)
            for k, v in value.items()
        }
    return value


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
    # Today's runner writes no heartbeat_at yet, so fall back to started_at.
    last_alive = heartbeat or _parse_time(status.get("started_at"))
    if state == "running" and last_alive and now - last_alive > HEARTBEAT_STALE:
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


# At most this many new log bytes are read and redacted per run per sync, so
# one huge log cannot stall a request. The next sync continues.
MAX_LOG_INGEST_BYTES = 4 * 1024 * 1024
FINISHED_STATUSES = ("succeeded", "failed", "rejected", "cancelled", "interrupted")


def _redact_log_bytes(data, state):
    """Decode and redact new log bytes, holding back an unfinished last line.

    Returns (redacted_text, consumed_bytes, new_state). While a PEM block is
    open, its body lines are dropped, so a key that crosses a chunk or sync
    boundary is never stored in clear.
    """
    state = dict(state or {})
    last_newline = data.rfind(b"\n")
    if last_newline < 0:
        if len(data) < MAX_REDACT_LINE and not state.get("final"):
            return "", 0, state
        complete = data  # one very long line: process it in capped segments
    else:
        complete = data[: last_newline + 1]
    text = complete.decode("utf-8", errors="replace").replace("\x00", "")
    redacted, new_state = redact_lines(text, state)
    new_state["final"] = False
    return redacted, len(complete), new_state


def split_text_chunks(text, start_offset, limit=LOG_CHUNK_BYTES):
    """Split redacted text into chunks of at most limit UTF-8 bytes."""
    chunks = []
    offset = start_offset
    current = []
    size = 0
    for line in text.splitlines(keepends=True):
        encoded = line.encode("utf-8")
        while len(encoded) > limit:
            if current:
                piece = "".join(current)
                chunks.append((offset, piece))
                offset += size
                current, size = [], 0
            cut = limit
            while cut > 0 and (encoded[cut] & 0xC0) == 0x80:
                cut -= 1
            chunks.append((offset, encoded[:cut].decode("utf-8")))
            offset += cut
            encoded = encoded[cut:]
        if size + len(encoded) > limit and current:
            chunks.append((offset, "".join(current)))
            offset += size
            current, size = [], 0
        current.append(encoded.decode("utf-8"))
        size += len(encoded)
    if current:
        chunks.append((offset, "".join(current)))
    return chunks


def _read_json_file(path, limit=MAX_STATUS_BYTES):
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
            return None
        return strip_nul(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, RecursionError):
        return None


def prepare_job_sync(workspace):
    """Read runner status files and pending requests from disk (no DB access).

    Returns a snapshot dict. Malformed files are skipped.
    """
    workspace = Path(workspace)
    snapshot = {"statuses": [], "requests": [], "requests_dir_readable": True, "pending_ids": set()}
    status_dir = workspace / RUNNER_DIR / "status"
    if status_dir.is_dir() and not status_dir.is_symlink():
        try:
            paths = sorted(status_dir.glob("*.json"))
        except OSError:
            paths = []
        for path in paths:
            status = _read_json_file(path)
            if isinstance(status, dict) and status.get("request_id") == path.stem:
                snapshot["statuses"].append(status)
            elif path.is_file():
                LOG.warning("Skipping malformed runner status file %s", path.name)
    requests_dir = workspace / REQUESTS_DIR
    if requests_dir.is_dir():
        if requests_dir.is_symlink():
            snapshot["requests_dir_readable"] = False
        else:
            try:
                paths = sorted(requests_dir.glob("*.json"))
            except OSError:
                paths = []
                snapshot["requests_dir_readable"] = False
            for path in paths:
                snapshot["pending_ids"].add(path.stem)
                request = _read_json_file(path, 16 * 1024)
                if isinstance(request, dict) and request.get("request_id") == path.stem:
                    snapshot["requests"].append(request)
    return snapshot


def prepare_log_updates(workspace, progress, statuses):
    """Read and redact new redacted-log bytes (no DB access).

    progress maps request_id -> {"bytes": int, "offset": int, "state": {...}}.
    """
    workspace = Path(workspace)
    updates = {}
    for request_id, status in statuses.items():
        if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
            continue
        entry = progress.get(request_id) or {}
        prepared_from = int(entry.get("bytes", 0) or 0)
        start = prepared_from
        path = _redacted_log_path(workspace, request_id)
        try:
            if path.is_symlink() or not path.is_file():
                continue
            size = path.stat().st_size
            reset = size < start
            if reset:
                start = 0
            if size == start and not (status in FINISHED_STATUSES and (entry.get("state") or {}).get("pending_tail")):
                continue
            with open(path, "rb") as handle:
                handle.seek(start)
                data = handle.read(MAX_LOG_INGEST_BYTES)
        except OSError as error:
            LOG.warning("Skipping unreadable redacted log for %s: %s", request_id, error.__class__.__name__)
            continue
        state = {} if reset else dict(entry.get("state") or {})
        final = status in FINISHED_STATUSES and start + len(data) >= size
        text = data
        if final and data and not data.endswith(b"\n"):
            text = data + b"\n"
        redacted, consumed, new_state = _redact_log_bytes(text, state)
        if final and consumed == len(text) and text is not data:
            consumed = len(data)
        if consumed == 0 and not reset:
            continue
        updates[request_id] = {
            # Stored "bytes" this update was prepared from. apply re-checks it
            # under the DB lock so concurrent polls never store bytes twice.
            "prepared_from": prepared_from,
            "reset": reset,
            "chunks_text": redacted,
            "bytes": start + consumed,
            "offset": 0 if reset else int(entry.get("offset", 0) or 0),
            "state": new_state,
        }
    return updates


def load_log_progress(connection):
    row = connection._connection.execute(
        "SELECT value_json FROM app_settings WHERE key = %s", (_LOG_PROGRESS_KEY,)
    ).fetchone()
    progress = json.loads(row["value_json"]) if row else {}
    result = {}
    for key, value in progress.items():
        if isinstance(value, int):
            result[key] = {"bytes": value, "offset": 0, "state": {}}
        elif isinstance(value, dict):
            result[key] = value
    return result


def job_statuses(connection):
    return {
        row["request_id"]: row["status"]
        for row in connection._connection.execute("SELECT request_id, status FROM job_runs")
    }


def apply_job_sync(connection, snapshot, updates, now=None):
    """Write a prepared snapshot and redacted log updates into PostgreSQL."""
    for status in snapshot["statuses"]:
        try:
            with connection._connection.transaction():
                record_job_status(connection, status, now)
        except Exception as error:  # one bad file must not break the jobs API
            LOG.warning(
                "Skipping runner status for %s: %s",
                status.get("request_id"), error.__class__.__name__,
            )
    status_ids = {s.get("request_id") for s in snapshot["statuses"]}
    for request in snapshot["requests"]:
        if request.get("request_id") in status_ids:
            continue
        try:
            with connection._connection.transaction():
                exists = connection._connection.execute(
                    "SELECT status FROM job_runs WHERE request_id = %s", (request["request_id"],)
                ).fetchone()
                if not exists:
                    record_job_status(connection, {**request, "state": "waiting"}, now)
                elif exists["status"] == "cancelled":
                    # The request file is back (re-queued with the same id).
                    record_job_status(connection, {**request, "state": "waiting"}, now)
        except Exception as error:
            LOG.warning(
                "Skipping pending request %s: %s",
                request.get("request_id"), error.__class__.__name__,
            )
    if snapshot["requests_dir_readable"]:
        # A waiting request whose file is gone, with no runner status, was
        # withdrawn (design 4.4: DELETE of a queued request).
        waiting = [
            row["request_id"]
            for row in connection._connection.execute(
                "SELECT request_id FROM job_runs WHERE status = 'waiting'"
            )
        ]
        for request_id in waiting:
            if request_id in snapshot["pending_ids"] or request_id in status_ids:
                continue
            connection._connection.execute(
                "UPDATE job_runs SET status = 'cancelled', updated_at = now() WHERE request_id = %s",
                (request_id,),
            )
    for request_id, update in updates.items():
        try:
            with connection._connection.transaction():
                _store_log_update(connection, request_id, update)
        except Exception as error:
            LOG.warning("Skipping log update for %s: %s", request_id, error.__class__.__name__)
    prune_job_runs(connection)


def _store_log_update(connection, request_id, update):
    if not connection._connection.execute(
        "SELECT 1 FROM job_runs WHERE request_id = %s", (request_id,)
    ).fetchone():
        return
    progress = load_log_progress(connection)
    stored = int((progress.get(request_id) or {}).get("bytes", 0) or 0)
    if "prepared_from" in update and stored != update["prepared_from"]:
        # Another request already ingested these bytes (or reset this log).
        return
    if update["reset"]:
        connection._connection.execute(
            "DELETE FROM job_run_logs WHERE request_id = %s", (request_id,)
        )
    row = connection._connection.execute(
        "SELECT COALESCE(MAX(seq) + 1, 0) AS next_seq FROM job_run_logs WHERE request_id = %s",
        (request_id,),
    ).fetchone()
    seq = int(row["next_seq"])
    offset = update["offset"]
    for _, piece in split_text_chunks(update["chunks_text"], offset):
        connection._connection.execute(
            """
            INSERT INTO job_run_logs (request_id, seq, byte_offset, content)
            VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING
            """,
            (request_id, seq, offset, piece),
        )
        offset += len(piece.encode("utf-8"))
        seq += 1
    progress = load_log_progress(connection)
    progress[request_id] = {"bytes": update["bytes"], "offset": offset, "state": update["state"]}
    alive = set(job_statuses(connection))
    progress = {k: v for k, v in progress.items() if k in alive}
    connection._connection.execute(
        """
        INSERT INTO app_settings (key, value_json) VALUES (%s, %s)
        ON CONFLICT (key) DO UPDATE SET value_json = excluded.value_json
        """,
        (_LOG_PROGRESS_KEY, json.dumps(progress, sort_keys=True)),
    )


def sync_job_runs(connection, workspace, now=None):
    """Copy runner files into PostgreSQL. Reads disk while the caller's lock is held.

    server.py uses the split prepare/apply functions so disk reads and
    redaction happen outside the global advisory lock. This wrapper stays for
    callers that already hold a connection.
    """
    snapshot = prepare_job_sync(workspace)
    snapshot["workspace"] = str(workspace)
    progress = load_log_progress(connection)
    statuses = job_statuses(connection)
    for status in snapshot["statuses"]:
        statuses.setdefault(status.get("request_id"), status.get("state"))
    updates = prepare_log_updates(workspace, progress, statuses)
    apply_job_sync(connection, snapshot, updates, now)
    return len(snapshot["statuses"])


# How far each redacted log has been ingested, keyed by request_id:
# {"bytes": file bytes consumed, "offset": redacted bytes stored, "state": ...}.
_LOG_PROGRESS_KEY = "job_run_log_progress"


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
