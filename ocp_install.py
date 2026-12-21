"""Install button support: write a request for the edge host runner.

The UI never runs the OpenShift install. When OCP_INSTALL_ENABLED=1 (off
by default), the Install button writes one request file in the workspace
after re-checking the files the UI generated. A root runner on the edge
host (build-the-builder payload/edge/ocp-install-runner) checks it again,
runs the host install play, and writes a status file and a log that this
module reads back.

The request holds only an id, a timestamp, three workspace-relative
paths, and their sha256 hashes. It never holds a password or any file
content. Standard library only.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import stat
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

REQUESTS_DIR = "ocp-install-requests"
RUNNER_DIR = "ocp-install-runner"
# Same rule the runner applies to every path part.
PATH_PART = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$")
REQUEST_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{7,63}$")
FILE_KEYS = ("install_config", "agent_config", "inventory")
MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_STATUS_BYTES = 64 * 1024
LOG_TAIL_BYTES = 64 * 1024
# A request the runner has not picked up after this long is reported as
# "the runner did not answer", which is what an off runner looks like.
RUNNER_SILENT_SECONDS = 60
ACTIVE_STATES = {"running"}
# Any status the runner wrote means it has taken the request.
STARTED_STATES = {"running", "succeeded", "failed", "rejected"}


# Runner reasons that mean "the shared edge password is not unlocked on
# the host". The UI shows the unlock command for these.
UNLOCK_CODES = {"locked", "unlock-expired", "unlock-unsafe", "unlock-unusable"}
UNLOCK_COMMAND = "sudo /usr/local/sbin/ocp-install-runner unlock"


class InstallRequestError(ValueError):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


def enabled(environ=None) -> bool:
    environ = os.environ if environ is None else environ
    return environ.get("OCP_INSTALL_ENABLED", "0") == "1"


def utc_stamp(now=None) -> str:
    when = datetime.fromtimestamp(time.time() if now is None else now, timezone.utc)
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def relative_path(workspace: Path, path: Path) -> str:
    """Workspace-relative form of path, checked against the runner's rules."""
    workspace = Path(workspace).resolve()
    try:
        rel = Path(path).resolve().relative_to(workspace)
    except ValueError:
        raise InstallRequestError(f"{path} is outside the Ansible workspace.", 400) from None
    return check_relative("/".join(rel.parts), str(path))


def check_relative(rel: str, label: str = "") -> str:
    """Lexical check of a workspace-relative path (no resolving)."""
    label = label or rel
    parts = rel.split("/") if isinstance(rel, str) and rel else []
    if not parts or len(parts) > 8:
        raise InstallRequestError(f"{label} is not a file inside the workspace.", 400)
    for part in parts:
        if part in (".", "..") or not PATH_PART.fullmatch(part):
            raise InstallRequestError(
                f"{label} has a folder or file name the install runner refuses ({part}). "
                "Use only letters, digits, dot, dash, and underscore.",
                400,
            )
    return rel


def _open_inside(workspace: Path, rel: str):
    """Open workspace/rel without following any symlink on the way."""
    fds = []
    try:
        current = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY)
        fds.append(current)
        parts = rel.split("/")
        for part in parts[:-1]:
            current = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current)
            fds.append(current)
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=current)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise InstallRequestError(f"{rel} is a symbolic link.") from None
        if error.errno == errno.ENOTDIR:
            raise InstallRequestError(f"{rel} is not inside a plain folder.") from None
        raise InstallRequestError(f"{rel} is missing. Generate the Ansible files again.") from None
    finally:
        for item in fds:
            os.close(item)
    return fd


def hash_file(workspace: Path, rel: str) -> str:
    fd = _open_inside(Path(workspace).resolve(), rel)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise InstallRequestError(f"{rel} is not a regular file.")
        if st.st_nlink != 1:
            raise InstallRequestError(f"{rel} has more than one hard link.")
        digest = hashlib.sha256()
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_FILE_BYTES:
                raise InstallRequestError(f"{rel} is larger than {MAX_FILE_BYTES} bytes.")
            digest.update(chunk)
        return digest.hexdigest()
    finally:
        os.close(fd)


def record(workspace: Path, install_config: Path, agent_config: Path, inventory: Path) -> dict:
    """The files the UI just generated and checked, with their hashes."""
    files = {}
    for key, path in zip(FILE_KEYS, (install_config, agent_config, inventory)):
        rel = relative_path(workspace, path)
        files[key] = {"path": rel, "sha256": hash_file(workspace, rel)}
    return {"files": files}


def verify(workspace: Path, recorded) -> dict:
    """Re-hash the recorded files. Any change since they were generated
    means the user must generate (and review) them again."""
    if not isinstance(recorded, dict) or not isinstance(recorded.get("files"), dict):
        raise InstallRequestError(
            "No generated install files are recorded. Generate the Ansible files first."
        )
    files = {}
    for key in FILE_KEYS:
        entry = recorded["files"].get(key)
        if not isinstance(entry, dict):
            raise InstallRequestError("The recorded install files are incomplete. Generate them again.")
        rel = entry.get("path", "")
        try:
            check_relative(rel)
        except InstallRequestError:
            raise InstallRequestError("The recorded install files are not valid. Generate them again.") from None
        digest = hash_file(workspace, rel)
        if digest != entry.get("sha256"):
            raise InstallRequestError(
                f"{rel} changed after it was generated. Generate the Ansible files again and review them."
            )
        files[key] = {"path": rel, "sha256": digest}
    return files


def _requests_dir(workspace: Path, create: bool) -> int | None:
    workspace_fd = os.open(Path(workspace).resolve(), os.O_RDONLY | os.O_DIRECTORY)
    try:
        if create:
            try:
                os.mkdir(REQUESTS_DIR, 0o750, dir_fd=workspace_fd)
            except FileExistsError:
                pass
        try:
            return os.open(REQUESTS_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=workspace_fd)
        except FileNotFoundError:
            return None
        except OSError:
            raise InstallRequestError(f"{REQUESTS_DIR} in the workspace is not a plain folder.") from None
    finally:
        os.close(workspace_fd)


def pending_requests(workspace: Path) -> list:
    fd = _requests_dir(workspace, create=False)
    if fd is None:
        return []
    try:
        return sorted(
            name[:-5] for name in os.listdir(fd)
            if name.endswith(".json") and not name.startswith(".")
        )
    finally:
        os.close(fd)


def write_request(workspace: Path, files: dict, now=None) -> dict:
    """Write <id>.json atomically: a temp file in the same folder, then a
    rename, so the runner never sees a half-written request."""
    request_id = str(uuid.uuid4())
    body = {
        "request_id": request_id,
        "requested_at": utc_stamp(now),
        "files": {key: {"path": files[key]["path"], "sha256": files[key]["sha256"]} for key in FILE_KEYS},
    }
    data = (json.dumps(body, indent=2, sort_keys=True) + "\n").encode("utf-8")
    dir_fd = _requests_dir(workspace, create=True)
    temporary = f".{request_id}.{uuid.uuid4().hex}.tmp"
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o640, dir_fd=dir_fd)
        try:
            os.write(fd, data)
            os.fchmod(fd, 0o640)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.rename(temporary, f"{request_id}.json", src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except OSError:
        try:
            os.unlink(temporary, dir_fd=dir_fd)
        except OSError:
            pass
        raise
    finally:
        os.close(dir_fd)
    return body


def _read_small(workspace: Path, rel: str, limit: int, tail: bool = False):
    try:
        fd = _open_inside(Path(workspace).resolve(), rel)
    except InstallRequestError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        if tail and st.st_size > limit:
            os.lseek(fd, st.st_size - limit, os.SEEK_SET)
        data = os.read(fd, limit)
        return data.decode("utf-8", errors="replace")
    finally:
        os.close(fd)


def read_status(workspace: Path, request_id, now=None) -> dict:
    """What the UI shows for one request."""
    if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
        return {"state": "none"}
    text = _read_small(workspace, f"{RUNNER_DIR}/status/{request_id}.json", MAX_STATUS_BYTES)
    if text is not None:
        try:
            status = json.loads(text)
        except ValueError:
            status = None
        if isinstance(status, dict) and status.get("request_id") == request_id:
            result = {
                key: status.get(key)
                for key in ("state", "message", "code", "exit_code", "requested_at", "received_at",
                            "started_at", "finished_at", "updated_at")
            }
            result["requestId"] = request_id
            if result.get("code") in UNLOCK_CODES:
                result["unlockCommand"] = UNLOCK_COMMAND
            log_rel = f"{RUNNER_DIR}/logs/{request_id}.log"
            # The runner always writes this exact path. Anything else is ignored.
            if status.get("log_path") == log_rel:
                result["logTail"] = _read_small(workspace, log_rel, LOG_TAIL_BYTES, tail=True) or ""
                result["logPath"] = log_rel
            return result
    if request_id in pending_requests(workspace):
        age = _pending_age(workspace, request_id, now)
        waited = int(age) if age is not None else 0
        result = {"requestId": request_id, "state": "waiting", "waitingSeconds": max(waited, 0)}
        if waited >= RUNNER_SILENT_SECONDS:
            result["state"] = "runner-silent"
            result["message"] = (
                "The edge host runner has not picked up this request. It is off unless root "
                "enabled it: OCP_INSTALL_ENABLED=1 in /etc/sysconfig/ocp-install-runner and "
                "systemctl enable --now ocp-install-runner.path. The request stays queued; "
                "the runner rejects it once it is older than 15 minutes."
            )
        return result
    return {"requestId": request_id, "state": "unknown",
            "message": "No request or status was found for this install."}


# The runner rejects a request older than this (OCP_INSTALL_REQUEST_MAX_AGE).
REQUEST_MAX_AGE = 900


def _pending_age(workspace: Path, request_id: str, now=None):
    fd = _requests_dir(workspace, create=False)
    if fd is None:
        return None
    try:
        mtime = os.stat(f"{request_id}.json", dir_fd=fd, follow_symlinks=False).st_mtime
    except OSError:
        return None
    finally:
        os.close(fd)
    return (time.time() if now is None else now) - mtime


def cancel_request(workspace: Path, request_id) -> bool:
    """Withdraw a request the runner has not picked up. The UI owns the
    file, so it may remove it. A request the runner already started is
    not stopped by this; its status says running."""
    if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
        raise InstallRequestError("Unknown install request.", 400)
    fd = _requests_dir(workspace, create=False)
    if fd is None:
        return False
    try:
        os.unlink(f"{request_id}.json", dir_fd=fd)
        return True
    except FileNotFoundError:
        return False
    finally:
        os.close(fd)


def busy(workspace: Path, last_request_id, now=None) -> str:
    """A reason the button must not write another request, or ''."""
    for request_id in pending_requests(workspace):
        age = _pending_age(workspace, request_id, now)
        if age is not None and age < REQUEST_MAX_AGE:
            return f"Install request {request_id} is still waiting for the edge host runner."
    status = read_status(workspace, last_request_id)
    if status.get("state") in ACTIVE_STATES:
        return "An install is running. Wait for it to finish."
    return ""
