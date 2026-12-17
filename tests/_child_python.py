"""A second Python interpreter for tests, and the process id it really runs under.

On Windows a venv's python.exe is a launcher that starts the base interpreter as
its own child. `Popen.pid` is then the launcher's id, not the interpreter's, and
killing the launcher leaves the interpreter running. So the child reports its own
id first, and `stop` ends the whole tree.
"""

import os
import subprocess
import sys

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
    """Kill the child and, on Windows, the interpreter a venv launcher started."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(child.pid)],
                       stdin=subprocess.DEVNULL, capture_output=True, check=False)
    child.kill()
