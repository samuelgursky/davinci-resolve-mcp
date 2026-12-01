"""Retry Windows' transient failures when a test's temp dir is removed.

On Windows, deleting a file another process still has open does not remove it:
the file is marked *delete pending* and stays in its directory until the last
handle closes. Antivirus and the search indexer open freshly written files to
scan them, so a `TemporaryDirectory` cleanup that runs moments after a test
writes there can find its files "deleted" yet the directory still not empty
(WinError 145), or a file still in use (WinError 32 / 5).

Measured on this suite: `os.listdir` on the directory that failed to delete
returned `[]`, and no other thread was alive in the test process, so nothing
in the suite was holding the files. The failures moved between tests from run
to run (the motion-blur confirm test, media-analysis planning, edit-engine,
frame capture, trace-log rotation), which is what an outside scanner looks
like, and none reproduced when the file ran alone.

CPython's own test suite handles this the same way (`test.support.os_helper`
waits and retries). Here the retry wraps `TemporaryDirectory._rmtree` only, so
code under test keeps the real `shutil.rmtree` behaviour, and a failure that
does not clear within the deadline still raises the original error.

Installed from `tests/__init__.py`, which both pytest and `python -m unittest`
import, the same way the offline guard is.
"""

from __future__ import annotations

import functools
import sys
import tempfile
import time

#: WinError codes for a file another process still has open: access denied,
#: sharing violation, directory not empty (a delete-pending file inside).
TRANSIENT_WINERRORS = frozenset({5, 32, 145})

#: Attribute set on the installed wrapper, so `install()` is idempotent.
MARKER = "_retries_windows_transient_errors"


def _is_transient(exc: BaseException) -> bool:
    return isinstance(exc, OSError) and getattr(exc, "winerror", None) in TRANSIENT_WINERRORS


def retrying(rmtree, *, deadline_seconds: float = 2.0, first_delay: float = 0.01):
    """Wrap an rmtree-shaped callable to retry transient Windows errors.

    Backs off from `first_delay`, doubling, until `deadline_seconds` have
    passed; then re-raises the last error unchanged.
    """

    @functools.wraps(rmtree)
    def wrapper(name, *args, **kwargs):
        deadline = time.monotonic() + deadline_seconds
        delay = first_delay
        while True:
            try:
                return rmtree(name, *args, **kwargs)
            except OSError as exc:
                if not _is_transient(exc) or time.monotonic() >= deadline:
                    raise
            time.sleep(delay)
            delay = min(delay * 2, 0.25)

    setattr(wrapper, MARKER, True)
    return wrapper


def install() -> bool:
    """Wrap `TemporaryDirectory._rmtree` on Windows. Returns True if installed now."""
    if sys.platform != "win32":
        return False
    current = tempfile.TemporaryDirectory.__dict__["_rmtree"]
    original = current.__func__ if isinstance(current, classmethod) else current
    if getattr(original, MARKER, False):
        return False
    tempfile.TemporaryDirectory._rmtree = classmethod(retrying(original))
    return True
