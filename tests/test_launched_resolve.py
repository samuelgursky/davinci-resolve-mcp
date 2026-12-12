"""A live script may only stop the Resolve it started. No Resolve is touched here."""

import unittest
from unittest import mock

from src.utils import launched_resolve as lr


def rows(*pids):
    return [{"pid": p, "comm": "/Applications/Resolve", "args": None} for p in pids]


class World:
    """A fake process table that a fake kill can change."""

    def __init__(self, *pids):
        self.pids = set(pids)
        self.killed = []

    def kill(self, pid, _sig):
        self.killed.append(pid)
        self.pids.discard(pid)


class LaunchedResolveTests(unittest.TestCase):
    def setUp(self):
        self.world = World()
        for patch in (
            mock.patch.object(lr.rr, "_resolve_rows", side_effect=lambda: None if self.world.pids is None else rows(*self.world.pids)),
            mock.patch.object(lr.os, "kill", side_effect=self.world.kill),
            mock.patch.object(lr.time, "sleep"),
            mock.patch.object(lr.rr, "launch_command", return_value=["resolve"]),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        popen = mock.patch.object(lr.subprocess, "Popen", side_effect=lambda *a, **k: self.world.pids.add(42))
        self.popen = popen.start()
        self.addCleanup(popen.stop)

    def test_start_records_our_process(self):
        self.assertEqual(lr.LaunchedResolve.start(True).pids, {42})

    def test_start_refuses_when_resolve_is_already_running(self):
        self.world.pids = {7}
        with self.assertRaises(lr.NotOurResolve):
            lr.LaunchedResolve.start(True)
        self.popen.assert_not_called()

    def test_start_refuses_when_the_process_list_is_unreadable(self):
        self.world.pids = None
        with self.assertRaises(lr.NotOurResolve):
            lr.LaunchedResolve.start(True)
        self.popen.assert_not_called()

    def test_clean_quit(self):
        ours = lr.LaunchedResolve.start(True)
        self.assertEqual(ours.stop(self.world.pids.clear), "clean")
        self.assertEqual(self.world.killed, [])

    def test_force_kills_only_our_process(self):
        ours = lr.LaunchedResolve.start(True)
        self.assertEqual(ours.stop(lambda: None, wait=0, force=True), "forced")
        self.assertEqual(self.world.killed, [42])

    def test_without_force_nothing_is_killed(self):
        ours = lr.LaunchedResolve.start(True)
        self.assertEqual(ours.stop(lambda: None, wait=0), "still running")
        self.assertEqual(self.world.killed, [])

    def test_the_users_resolve_is_neither_quit_nor_killed(self):
        ours = lr.LaunchedResolve.start(True)
        self.world.pids = {7}   # ours has died; the user opened their own
        quit_call = mock.Mock()
        with self.assertRaises(lr.NotOurResolve):
            ours.stop(quit_call, wait=0, force=True)
        quit_call.assert_not_called()
        self.assertEqual(self.world.killed, [])


if __name__ == "__main__":
    unittest.main()
