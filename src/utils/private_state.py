"""Per-user private state files (tokens, pidfiles) — never in a shared tempdir.

Two callers keep secrets on disk: the control-panel launcher (its bearer token
+ pid) and the networked MCP transport (its bearer token + URL). Both used to
land in world-readable locations (``~/Documents/...`` and ``tempfile.gettempdir()``).
This module gives them one home under the user's HOME with 0700/0600 modes.

``DAVINCI_RESOLVE_MCP_STATE_DIR`` overrides the directory (tests, sandboxes).
"""
from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, Optional

logger = logging.getLogger("resolve-mcp.private-state")


def token_fingerprint(token: Optional[str]) -> Optional[str]:
    """A short, non-secret fingerprint of a launch token, safe to log or compare."""
    if not token:
        return None
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()[:16]


def private_state_dir() -> str:
    override = os.environ.get("DAVINCI_RESOLVE_MCP_STATE_DIR")
    path = override or os.path.join(os.path.expanduser("~"), ".davinci-resolve-mcp")
    try:
        os.makedirs(path, mode=0o700, exist_ok=True)
        if sys.platform != "win32":
            os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def _restrict_windows_acl(path: str) -> None:
    """Strip inherited ACEs and grant only the current user. Best-effort, logged."""
    user = os.environ.get("USERNAME")
    problem = "USERNAME is not set"
    if user:
        # Qualified: a bare name can resolve to another account of the same name.
        domain = os.environ.get("USERDOMAIN")
        account = f"{domain}\\{user}" if domain else user
        try:
            done = subprocess.run(
                ["icacls", path, "/inheritance:r", "/grant:r", f"{account}:F"],
                stdin=subprocess.DEVNULL,
                capture_output=True, timeout=5, check=False,
            )
            if done.returncode == 0:
                return
            problem = f"icacls exited with {done.returncode}"
        except (OSError, subprocess.TimeoutExpired) as exc:
            problem = f"icacls: {type(exc).__name__}"
    logger.warning(
        "could not restrict %s to the current user (%s); it keeps the permissions of its folder",
        path, problem)


def shared_temp_path(name: str) -> str:
    """Where this user's servers meet on a file of this name in the temp folder.

    Lock files are private, so where the temp folder belongs to everybody (Linux)
    each user needs their own: one user's file would lock the others out. On macOS
    and Windows the folder is already per user.
    """
    folder = tempfile.gettempdir()
    try:
        if hasattr(os, "getuid") and os.stat(folder).st_uid != os.getuid():
            stem, ext = os.path.splitext(name)
            name = f"{stem}_{os.getuid()}{ext}"
    except OSError:
        pass
    return os.path.join(folder, name)


def open_private(path: str, flags: int) -> int:
    """``os.open`` that creates ``path`` as 0600 and refuses a symlink in its place.

    For files with a fixed name that are written in place: locks and logs. The
    mode has no meaning on Windows, where the file takes its folder's permissions.
    """
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    if not no_follow and os.path.islink(path):  # Windows has no such flag
        raise OSError(errno.ELOOP, "a symbolic link", path)
    return os.open(path, flags | os.O_CREAT | no_follow, 0o600)


def _replace(source: str, path: str) -> None:
    for attempt in range(5):
        try:
            os.replace(source, path)
            return
        except PermissionError:
            # Windows refuses while another process is reading the old file.
            if sys.platform != "win32" or attempt == 4:
                raise
            time.sleep(0.05)


def write_private_file(path: str, text: str) -> None:
    """Write ``text`` to ``path`` readable only by the current user (0600).

    The text goes into a new file that is private before it has any content, and
    that file then takes the place of ``path``. So a wider mode on an earlier
    file never survives, and a link left at ``path`` is replaced, not followed.
    """
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, exist_ok=True)
    # mkstemp opens with O_EXCL and O_NOFOLLOW, mode 0600.
    fd, temp = tempfile.mkstemp(prefix=".private-", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            if sys.platform == "win32":
                _restrict_windows_acl(temp)
            fh.write(text)
        _replace(temp, path)
    except BaseException:
        try:
            os.remove(temp)
        except OSError:
            pass
        raise


def open_private_log(path: str):
    """Open a log for appending, readable only by the current user.

    An existing file keeps its content and loses any wider mode.
    """
    fd = open_private(path, os.O_WRONLY | os.O_APPEND)
    handle = os.fdopen(fd, "a", encoding="utf-8")
    if sys.platform != "win32":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    return handle


def write_private_json(path: str, payload: Dict[str, Any]) -> None:
    write_private_file(path, json.dumps(payload, indent=2))
