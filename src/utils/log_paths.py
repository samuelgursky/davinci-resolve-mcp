"""Where the security audit log and the operation log may live, and how they open.

Both logs append a JSON line that carries caller-supplied params verbatim. If
an MCP caller could point either log at any file, it could append a line such
as ``{"note": "$(cmd)"}`` to a shell startup file, and the next shell would run
``cmd`` (GHSA-3rvw-8897-xq63). So a log path that comes through the MCP surface
or the preferences file must:

- sit under the server's own ``logs/`` directory or the system temp directory;
- end in ``.jsonl`` or ``.log``;
- not be a symlink (the append opens with ``O_NOFOLLOW``), nor a second name for
  a file elsewhere (a hard link).

An operator can still send a log anywhere with an environment variable
(``RESOLVE_MCP_AUDIT_LOG_FILE`` / ``RESOLVE_MCP_OPERATION_LOG_FILE``), because
the environment is set by whoever launches the server, not by the caller.
"""

from __future__ import annotations

import contextlib
import errno
import os
import stat
import tempfile
from pathlib import Path
from typing import List, Optional

_REPO_ROOT = Path(__file__).resolve().parents[2]
LOG_SUFFIXES = (".jsonl", ".log")


def server_log_dir() -> str:
    return os.path.realpath(str(_REPO_ROOT / "logs"))


def allowed_log_roots() -> List[str]:
    roots = [server_log_dir(), os.path.realpath(tempfile.gettempdir())]
    for extra in ("/tmp", "/private/tmp"):
        if os.path.isdir(extra):
            roots.append(os.path.realpath(extra))
    seen: List[str] = []
    for root in roots:
        if root not in seen:
            seen.append(root)
    return seen


def normalize(path: str) -> str:
    return os.path.realpath(os.path.abspath(os.path.expanduser(str(path))))


def log_path_problem(path: object) -> Optional[str]:
    """Why ``path`` may not be used as a caller-configured log, or None if it may."""
    if not isinstance(path, str) or not path.strip():
        return "log path must be a non-empty string"
    if "\0" in path:
        return "log path must not contain a NUL byte"
    raw = os.path.abspath(os.path.expanduser(path))
    if os.path.islink(raw):
        return "log path must not be a symlink"
    target = normalize(path)
    if not target.lower().endswith(LOG_SUFFIXES):
        return "log path must end in .jsonl or .log"
    if os.path.isdir(target):
        return "log path must be a file, not a directory"
    for root in allowed_log_roots():
        try:
            if os.path.commonpath([target, root]) == root and target != root:
                return None
        except ValueError:
            continue
    return (
        "log path must be under the server's logs directory "
        f"({server_log_dir()}) or the system temp directory"
    )


def append_line(path: str, line: str, *, shared: bool = False) -> None:
    """Append text to a log without following a symlink at the final component.

    New files are created owner-read/write only, and another user's file is
    refused: in a shared temp folder it would show them the log. `shared` is for
    notes in a project folder, which colleagues may read and have started.
    Anything but a plain file raises OSError: a named pipe would block the
    server until somebody read it.
    """
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    if shared and not os.path.lexists(path):
        from src.utils.output_paths import write_atomically

        with contextlib.suppress(FileExistsError), write_atomically(path, overwrite=False):
            pass
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    if not no_follow and os.path.islink(path):  # Windows has no such flag
        raise OSError(errno.ELOOP, "a symbolic link", path)
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | no_follow | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(errno.EINVAL, "not a plain file", path)
        if not no_follow and os.path.islink(path):  # put there while it was being opened
            raise OSError(errno.ELOOP, "a symbolic link", path)
        if not shared and hasattr(os, "getuid") and info.st_uid != os.getuid():
            raise OSError(errno.EPERM, "the file belongs to another user", path)
        if not shared and info.st_nlink > 1:
            # The same file has a name somewhere else, perhaps outside the log folders.
            raise OSError(errno.EPERM, "the file has more than one name (a hard link)", path)
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, "a", encoding="utf-8") as handle:
        handle.write(line)
