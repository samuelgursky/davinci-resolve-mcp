"""A second Python interpreter for tests, and the process id it really runs under.

On Windows a venv's python.exe is a launcher that starts the base interpreter as
its own child. `Popen.pid` is then the launcher's id, not the interpreter's, and
killing the launcher leaves the interpreter running. So the child reports its own
id first, and `stop` ends that process too.
"""

import os
import signal
import subprocess
import sys
import time

_REPORT_PID = "import os as _child_os\nprint(_child_os.getpid(), flush=True)\n"


def start(code: str, **kwargs) -> subprocess.Popen:
    """Run `code` in a new interpreter; the result's `own_pid` is the id it runs under."""
    kwargs.setdefault("stdout", subprocess.PIPE)
    kwargs.setdefault("text", True)
    child = subprocess.Popen([sys.executable, "-c", _REPORT_PID + code], **kwargs)
    line = child.stdout.readline().strip()
    try:
        child.own_pid = int(line)
    except ValueError:
        stop(child)
        raise AssertionError(f"the child printed no process id: {line!r}")
    return child


def stop(child: subprocess.Popen) -> None:
    """Kill the child and, behind a launcher, the interpreter it started.

    Without a launcher the two ids are the same and this is `child.kill()`. On
    Windows `os.kill` with SIGTERM is TerminateProcess.
    """
    own = getattr(child, "own_pid", None)
    behind_launcher = bool(own) and own != child.pid
    if behind_launcher:
        try:
            os.kill(own, signal.SIGTERM)
        except OSError:
            pass
    child.kill()
    child.wait(30)
    if behind_launcher:
        # Ending a process is not instant: wait until it no longer counts as running,
        # since tests then check what a dead server left behind.
        from src.utils.resolve_gate import _pid_alive

        deadline = time.monotonic() + 30
        while _pid_alive(own) and time.monotonic() < deadline:
            time.sleep(0.05)
