"""Subprocess helpers that are safe to call while the MCP stdio server is live.

The server owns the JSON-RPC stdin/stdout while serving over stdio. A child
process that inherits stdin can race-read bytes off the protocol stream and
corrupt it; ``capture_output`` only redirects stdout/stderr. These wrappers
default ``stdin`` to ``DEVNULL`` so subprocess hygiene is centralized rather
than re-applied at every call site.

``windows_pid_alive`` lives here too: the Windows replacement for the
``os.kill(pid, 0)`` liveness probe, which on Windows terminates the process.

``option_like_path_error`` is the Python twin of ``assertNotOption`` in
``resolve-advanced/server/spawn-guard.mjs``. A caller path that lands in a
positional argv slot and starts with ``-`` is read by the child as an option:
ffprobe given ``-report`` writes a log into its working directory (#350).
Check it wherever a caller path is the bare operand of a spawned program.
"""
import os
import subprocess
from typing import Any, Optional, Sequence

#: Error code shared with the advanced server's ``assertNotOption``.
OPTION_LIKE_PATH_REFUSED = "OPTION_LIKE_PATH_REFUSED"


def option_like_path_error(value: Any, label: str = "path") -> Optional[str]:
    """Why ``value`` cannot be a positional argv operand, or None when it can.

    A string starting with ``-`` is refused, not rewritten to ``./-...``, so a
    path gets the same answer from this server and the advanced one. An
    absolute path or a ``./`` prefix passes.
    """
    if isinstance(value, str) and value.startswith("-"):
        return (
            f"{label} '{value}' starts with '-', so the program would read it as "
            "an option. Pass it as an absolute path or prefix it with ./"
        )
    return None


def safe_run(*args: Any, **kwargs: Any) -> "subprocess.CompletedProcess":
    """subprocess.run with stdin defaulted to DEVNULL (override by passing stdin).

    If ``input`` is given, stdin is left alone — subprocess forbids passing both.
    With a ``timeout`` the program's children are ended as well as the program.
    """
    if "input" not in kwargs:
        kwargs.setdefault("stdin", subprocess.DEVNULL)
    if kwargs.get("timeout") is not None:
        from src.utils.bounded_work import run_tree  # local: keeps this module importable alone

        return run_tree(*args, **kwargs)
    return subprocess.run(*args, **kwargs)


def safe_popen(*args: Any, **kwargs: Any) -> "subprocess.Popen":
    """subprocess.Popen with stdin defaulted to DEVNULL (override by passing stdin)."""
    kwargs.setdefault("stdin", subprocess.DEVNULL)
    return subprocess.Popen(*args, **kwargs)


def launch_detached(command: Sequence[str]) -> "subprocess.Popen":
    """Start a program that must outlive this server, sharing nothing with it.

    For DaVinci Resolve: the user keeps working in it after the MCP client
    restarts and replaces this process. All three standard streams go to
    DEVNULL, and the child gets its own session (POSIX) or process group and
    no console (Windows).

    Over stdio, the server's stdin and stdout are the JSON-RPC stream, and the
    client usually holds the other end of its stderr pipe too. A long-lived
    child that inherits any of them stays tied to a pipe whose reader is gone
    once the client restarts (#432). Sharing the server's session also exposes
    it to signals meant for the server's process group. The dashboard and HTTP
    server launches already detach this way; Resolve's did not.
    """
    kwargs: dict = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)
            | getattr(subprocess, "DETACHED_PROCESS", 0x8)
        )
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen(list(command), **kwargs)


#: OpenProcess access rights and status codes used by `windows_pid_alive`.
_WIN_SYNCHRONIZE = 0x00100000
_WIN_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_WIN_WAIT_OBJECT_0 = 0x0
_WIN_WAIT_TIMEOUT = 0x102
_WIN_ERROR_ACCESS_DENIED = 5
_WIN_ERROR_INVALID_PARAMETER = 87


def windows_pid_alive(pid: int) -> Optional[bool]:
    """Whether `pid` is a running process on Windows, without touching it.

    The POSIX liveness probe, ``os.kill(pid, 0)``, must never run on Windows:
    there any signal other than CTRL_C_EVENT/CTRL_BREAK_EVENT goes through
    ``TerminateProcess``, so the "existence check" kills the process it asks
    about — including this one, when a record names our own pid.

    True: running (access-denied counts, since only a live process can refuse).
    False: no such process, or it has exited. None: could not be determined.
    """
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        access = _WIN_SYNCHRONIZE | _WIN_PROCESS_QUERY_LIMITED_INFORMATION
        handle = kernel32.OpenProcess(access, False, pid)
        if not handle:
            error = ctypes.get_last_error()
            if error == _WIN_ERROR_INVALID_PARAMETER:
                return False
            if error == _WIN_ERROR_ACCESS_DENIED:
                return True
            return None
        try:
            status = kernel32.WaitForSingleObject(handle, 0)
        finally:
            kernel32.CloseHandle(handle)
        if status == _WIN_WAIT_OBJECT_0:
            return False  # signalled == exited
        if status == _WIN_WAIT_TIMEOUT:
            return True
        return None
    except Exception:
        return None


def process_identity(pid: int) -> Optional[dict]:
    """``{"start", "command"}`` for a running process, or None.

    Recorded when this code starts a long-lived process, and compared before it
    ends one: pids are reused, and the start time is what tells a new process
    from the recorded one. The values are opaque strings, comparable only with
    what this function returned for the same process on the same machine. On
    Windows ``command`` is the executable's path, not its arguments.
    """
    if not isinstance(pid, int) or pid <= 0:
        return None
    if os.name == "nt":
        return _windows_process_identity(pid)
    stat_path = f"/proc/{pid}/stat"
    if os.path.isfile(stat_path):
        try:
            with open(stat_path, "rb") as fh:
                stat = fh.read().decode("utf-8", "replace")
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                raw_cmd = fh.read()
        except OSError:
            return None
        # Field 22 (starttime); the command name in field 2 may contain spaces.
        fields = stat[stat.rfind(")") + 2:].split()
        command = raw_cmd.replace(b"\0", b" ").decode("utf-8", "replace").strip()
        if len(fields) < 20 or not command:
            return None
        return {"start": fields[19], "command": command}
    try:
        out = safe_run(
            ["ps", "-ww", "-o", "lstart=", "-o", "command=", "-p", str(pid)],
            capture_output=True, timeout=5, check=False,
            # UTC, so a time-zone change between the two reads cannot alter lstart.
            env=dict(os.environ, LC_ALL="C", TZ="UTC0"),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    parts = out.stdout.decode("utf-8", "replace").strip().split(None, 5)
    if out.returncode != 0 or len(parts) < 6:
        return None
    return {"start": " ".join(parts[:5]), "command": parts[5]}


def _windows_process_identity(pid: int) -> Optional[dict]:
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(_WIN_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return None
        try:
            created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
            if not kernel32.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited),
                                            ctypes.byref(kernel), ctypes.byref(user)):
                return None
            size = wintypes.DWORD(32768)
            image = ctypes.create_unicode_buffer(size.value)
            if not kernel32.QueryFullProcessImageNameW(handle, 0, image, ctypes.byref(size)):
                return None
        finally:
            kernel32.CloseHandle(handle)
        start = (created.dwHighDateTime << 32) | created.dwLowDateTime
        return {"start": str(start), "command": image.value} if image.value else None
    except Exception:
        return None


def terminate_recorded_process(pid: Any, start: Any, command: Any) -> str:
    """End ``pid`` only if it is still the process recorded as ``(start, command)``.

    Returns ``"terminated"``, ``"not_ours"`` (another program has the pid now,
    the record lacks either value, or the live process cannot be read) or
    ``"gone"``. Signals that one process, never its group.
    """
    if not isinstance(pid, int) or pid <= 0 or not start or not command:
        return "not_ours"
    live = process_identity(pid)
    if live is None or live != {"start": start, "command": command}:
        return "not_ours"
    import signal

    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return "gone"
    except OSError:
        return "not_ours"
    return "terminated"
