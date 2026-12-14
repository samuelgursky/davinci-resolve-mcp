"""Work with a time limit that leaves nothing behind when the limit is reached.

A Python thread cannot be ended. So a job that runs in one gets a ticket: when its
time is up the ticket is revoked, the programs the job started are ended with their
children, and its results are refused when it tries to write them later. Otherwise a
job reported as timed out would finish on its own time and replace the result of the
next one.
"""
from __future__ import annotations

import os
import signal
import subprocess
import threading
from contextlib import contextmanager
from typing import Any, Iterator, List, Optional

#: How long to wait for the pipes after a tree kill. Whatever escaped the kill still
#: holds them, so the read has to have an end of its own.
DRAIN_SECONDS = 5
_current = threading.local()


class WorkAbandoned(Exception):
    """The job's time ran out, so it may no longer start programs or write results."""

    def __init__(self) -> None:
        super().__init__("the job was given up because its time ran out; its result was not written")


class Ticket:
    """The right of one job to write its results, until it is revoked."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._valid = True
        self._children: List["subprocess.Popen"] = []

    def revoke(self) -> None:
        """End the job's programs and refuse its results. Waits for a write in progress."""
        with self._lock:
            self._valid = False
            for child in self._children:
                if child.returncode is None:  # not yet reaped, so the id is still its own
                    kill_process_tree(child.pid)

    @contextmanager
    def valid(self) -> Iterator[None]:
        with self._lock:
            if not self._valid:
                raise WorkAbandoned()
            yield


@contextmanager
def holding(ticket: Ticket) -> Iterator[None]:
    """Make ``ticket`` the one of the work this thread does in the block."""
    _current.ticket = ticket
    try:
        yield
    finally:
        _current.ticket = None


@contextmanager
def writing_results() -> Iterator[None]:
    """Around the write of a job's results: raises WorkAbandoned once its time ran out."""
    ticket: Optional[Ticket] = getattr(_current, "ticket", None)
    if ticket is None:
        yield
        return
    with ticket.valid():
        yield


@contextmanager
def started_child(*args: Any, stdin: Any = subprocess.DEVNULL, **kwargs: Any) -> Iterator["subprocess.Popen"]:
    """``subprocess.Popen`` at the head of a process group of its own, known to the job's ticket."""
    if os.name == "nt":
        kwargs["creationflags"] = kwargs.get("creationflags", 0) | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    ticket: Optional[Ticket] = getattr(_current, "ticket", None)
    if ticket is None:
        yield subprocess.Popen(*args, stdin=stdin, **kwargs)
        return
    with ticket.valid():
        child = subprocess.Popen(*args, stdin=stdin, **kwargs)
        ticket._children.append(child)
    try:
        yield child
    finally:
        with ticket._lock:
            ticket._children.remove(child)


def kill_process_tree(pid: int) -> None:
    """Best-effort: terminate pid and its descendants, not just the direct child.

    Popen.kill() reaches only the immediate child. On Windows a bare-name PATH
    lookup can resolve to a wrapper — a Chocolatey/npm shim, a pip console
    script — that runs the real work as a grandchild, which a single-PID kill
    leaves untouched. Measured: `ffmpeg` on PATH was a 392KB shim, and a 5s
    timeout against an ~82s real ffmpeg pass had no effect at all, because the
    surviving grandchild still held the stdout/stderr handles it had inherited
    and the follow-up read blocked until it finished on its own.

    Failure here is never fatal. The caller is already on its error path, so this
    must not raise: `taskkill` can be absent from PATH and `killpg` can return
    EPERM, which is why the whole branch catches OSError rather than only
    ProcessLookupError.
    """
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                check=False,
            )
        else:
            os.killpg(pid, signal.SIGKILL)
    except OSError:
        pass


def run_tree(*args: Any, timeout: float, input: Any = None, capture_output: bool = False,
             check: bool = False, **kwargs: Any) -> "subprocess.CompletedProcess":
    """``subprocess.run``, but reaching the limit ends the program's children too.

    subprocess.run kills only the program itself. Its children go on working, and on
    Windows it then waits without a limit for the output pipes they still hold.
    """
    if input is not None:
        kwargs["stdin"] = subprocess.PIPE
    if capture_output:
        kwargs["stdout"] = kwargs["stderr"] = subprocess.PIPE
    with started_child(*args, **kwargs) as child:
        try:
            stdout, stderr = child.communicate(input, timeout=timeout)
        except BaseException as exc:
            kill_process_tree(child.pid)
            if isinstance(exc, subprocess.TimeoutExpired):
                try:
                    exc.output, exc.stderr = child.communicate(timeout=DRAIN_SECONDS)
                except subprocess.TimeoutExpired:
                    pass
            raise
    done = subprocess.CompletedProcess(child.args, child.returncode, stdout, stderr)
    if check:
        done.check_returncode()
    return done
