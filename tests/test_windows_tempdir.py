"""The suite's temp-dir cleanup retries Windows' transient delete failures.

See `tests/windows_tempdir.py` for why. These tests drive the retry wrapper with
a fake rmtree, so they run on every platform.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from tests import windows_tempdir  # noqa: E402


class _WinError(OSError):
    def __init__(self, winerror: int):
        super().__init__(f"[WinError {winerror}] simulated")
        self.winerror = winerror


class _FlakyRmtree:
    """Fails `failures` times with `error`, then succeeds."""

    def __init__(self, failures: int, error: BaseException):
        self.failures = failures
        self.error = error
        self.calls = 0

    def __call__(self, name, *args, **kwargs):
        self.calls += 1
        if self.calls <= self.failures:
            raise self.error


class RetryingRmtreeTests(unittest.TestCase):
    def _wrap(self, fake):
        return windows_tempdir.retrying(fake, deadline_seconds=1.0, first_delay=0.001)

    def test_directory_not_empty_is_retried_until_it_clears(self):
        fake = _FlakyRmtree(failures=2, error=_WinError(145))
        self._wrap(fake)("some-dir")
        self.assertEqual(fake.calls, 3)

    def test_access_denied_and_sharing_violation_are_retried(self):
        for code in (5, 32):
            with self.subTest(winerror=code):
                fake = _FlakyRmtree(failures=1, error=_WinError(code))
                self._wrap(fake)("some-dir")
                self.assertEqual(fake.calls, 2)

    def test_a_failure_that_never_clears_raises_the_original_error(self):
        error = _WinError(145)
        fake = _FlakyRmtree(failures=10_000, error=error)
        wrapped = windows_tempdir.retrying(fake, deadline_seconds=0.05, first_delay=0.001)
        with self.assertRaises(OSError) as caught:
            wrapped("some-dir")
        self.assertIs(caught.exception, error)
        self.assertGreater(fake.calls, 1)

    def test_other_errors_are_not_retried(self):
        fake = _FlakyRmtree(failures=1, error=FileNotFoundError("gone"))
        with self.assertRaises(FileNotFoundError):
            self._wrap(fake)("some-dir")
        self.assertEqual(fake.calls, 1)

    def test_arguments_pass_through(self):
        seen = {}

        def fake(name, *args, **kwargs):
            seen.update(name=name, args=args, kwargs=kwargs)

        self._wrap(fake)("some-dir", True, repeated=False)
        self.assertEqual(seen, {"name": "some-dir", "args": (True,), "kwargs": {"repeated": False}})


@unittest.skipUnless(sys.platform == "win32", "the wrapper is installed on Windows only")
class InstalledOnWindowsTests(unittest.TestCase):
    def test_temporary_directory_cleanup_is_wrapped(self):
        self.assertTrue(getattr(tempfile.TemporaryDirectory._rmtree, windows_tempdir.MARKER, False))


if __name__ == "__main__":
    unittest.main()
