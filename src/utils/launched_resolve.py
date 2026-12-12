"""Start Resolve from a live script, and later stop that one and no other.

`Quit()` and a kill by name both reach whatever Resolve is running, including one the
user opened by hand. This records the process ids that appeared after our launch, and
refuses to quit or kill when any other Resolve is running.

Used by scripts/ and tests/live_*.py. Not an MCP tool.
"""

from __future__ import annotations

import os
import signal
import subprocess
import time
from typing import Any, Callable, Optional, Set

from src.utils import resolve_runtime as rr


class NotOurResolve(RuntimeError):
    """The running Resolve was not started by this script, or that cannot be told."""


def resolve_pids() -> Optional[Set[int]]:
    """Process ids of every running Resolve, or None when the process list cannot be read."""
    rows = rr._resolve_rows()
    if rows is None:
        return None
    return {int(row["pid"]) for row in rows}


class LaunchedResolve:
    def __init__(self, pids: Set[int]) -> None:
        self.pids = pids

    @classmethod
    def start(cls, headless: bool, *, timeout: float = 60.0) -> "LaunchedResolve":
        """Launch Resolve and record its process id. Refuses if one is already running."""
        before = resolve_pids()
        if before is None:
            raise NotOurResolve("the process list cannot be read, so a running Resolve cannot be ruled out")
        if before:
            raise NotOurResolve(f"Resolve is already running (pid {sorted(before)}). Quit it first")
        command = rr.launch_command(headless=headless)
        if command is None:
            raise NotOurResolve("no DaVinci Resolve install was found")
        subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        # The GUI starts through `open`, so its process id is only visible in the process list.
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            found = resolve_pids()
            if found:
                return cls(found)
            time.sleep(0.5)
        raise NotOurResolve(f"Resolve did not appear within {timeout:.0f}s of launching it")

    def running(self) -> Set[int]:
        """Ours that are still running. Raises when another Resolve is running, or it cannot be told."""
        now = resolve_pids()
        if now is None:
            raise NotOurResolve("the process list cannot be read")
        others = now - self.pids
        if others:
            raise NotOurResolve(f"a Resolve this script did not start is running (pid {sorted(others)})")
        return now

    def stop(self, quit_call: Optional[Callable[[], Any]] = None, *, wait: float = 30.0, force: bool = False) -> str:
        """Returns `clean`, `forced` or `still running`.

        `quit_call` asks Resolve to quit. With `force`, our process is killed if it is
        still there after `wait` seconds.
        """
        if not self.running():
            return "clean"
        if quit_call is not None:
            quit_call()
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if not self.running():
                return "clean"
            time.sleep(1.0)
        if not force:
            return "still running"
        for pid in self.running():
            try:
                os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
            except ProcessLookupError:
                pass
        time.sleep(2.0)
        return "still running" if self.running() else "forced"
