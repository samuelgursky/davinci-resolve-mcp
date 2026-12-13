"""Tests for the long-Resolve-operation busy gate (long_resolve_op in src/utils/resolve_gate.py)."""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

from src.utils import resolve_gate


class _RecordIsolation(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        lock = os.path.join(tmp.name, "gate.lock")
        self.record = lock + ".json"
        env = mock.patch.dict(os.environ, {"RESOLVE_MCP_GATE_LOCK": lock})
        env.start()
        self.addCleanup(env.stop)

    def _write(self, **long_op):
        with open(self.record, "w", encoding="utf-8") as handle:
            json.dump({"long_op": long_op}, handle)


class LongResolveOpTest(_RecordIsolation):
    def test_free_when_nothing_registered(self):
        self.assertIsNone(resolve_gate.current_long_op())
        self.assertIsNone(resolve_gate.wait_until_free(timeout_seconds=0))

    def test_registration_visible_and_cleared(self):
        with resolve_gate.long_resolve_op("timeline.export"):
            op = resolve_gate.current_long_op()
            self.assertEqual(op["label"], "timeline.export")
            self.assertTrue(op["same_process"])
            self.assertGreaterEqual(op["age_seconds"], 0)
        self.assertIsNone(resolve_gate.current_long_op())

    def test_owner_thread_is_not_gated_by_its_own_op(self):
        with resolve_gate.long_resolve_op("timeline.export"):
            self.assertIsNone(resolve_gate.wait_until_free(timeout_seconds=0))

    def test_other_thread_gets_busy_info_after_timeout(self):
        release = threading.Event()
        registered = threading.Event()

        def hold():
            with resolve_gate.long_resolve_op("timeline_ai.detect_scene_cuts"):
                registered.set()
                release.wait(timeout=10)

        worker = threading.Thread(target=hold, daemon=True)
        worker.start()
        self.assertTrue(registered.wait(timeout=5))
        try:
            op = resolve_gate.wait_until_free(timeout_seconds=0)
            self.assertIsNotNone(op)
            self.assertEqual(op["label"], "timeline_ai.detect_scene_cuts")
        finally:
            release.set()
            worker.join(timeout=5)
        self.assertIsNone(resolve_gate.wait_until_free(timeout_seconds=2))

    def test_wait_returns_none_once_op_finishes_within_timeout(self):
        release = threading.Event()
        registered = threading.Event()

        def hold():
            with resolve_gate.long_resolve_op("timeline.export"):
                registered.set()
                release.wait(timeout=10)

        worker = threading.Thread(target=hold, daemon=True)
        worker.start()
        self.assertTrue(registered.wait(timeout=5))
        threading.Timer(0.4, release.set).start()
        self.assertIsNone(resolve_gate.wait_until_free(timeout_seconds=5))
        worker.join(timeout=5)

    def test_another_live_process_is_seen(self):
        self._write(label="their.op", pid=os.getppid(), call="x", started_at=time.time())
        self.assertEqual(resolve_gate.current_long_op()["label"], "their.op")
        self.assertIs(resolve_gate.current_long_op()["same_process"], False)

    def test_dead_pid_record_is_ignored(self):
        self._write(label="crashed.op", pid=2 ** 22 + 12345, call="x", started_at=time.time())
        self.assertIsNone(resolve_gate.current_long_op())

    def test_stale_record_is_ignored(self):
        self._write(label="leaked.op", pid=os.getppid(), call="x",
                    started_at=time.time() - resolve_gate.MAX_OP_AGE_SECONDS - 10)
        self.assertIsNone(resolve_gate.current_long_op())

    def test_a_leftover_entry_with_our_pid_is_ignored_and_replaced(self):
        self._write(label="earlier.process", pid=os.getpid(), call="x", started_at=time.time())
        self.assertIsNone(resolve_gate.current_long_op())
        with resolve_gate.long_resolve_op("timeline.export"):
            with open(self.record, encoding="utf-8") as handle:
                self.assertEqual(json.load(handle)["long_op"]["label"], "timeline.export")

    def test_corrupt_record_is_ignored_and_repaired(self):
        with open(self.record, "w", encoding="utf-8") as handle:
            handle.write('{"trunc' * 200)
        self.assertIsNone(resolve_gate.current_long_op())
        with resolve_gate.hold("timeline.get_current"):
            with open(self.record, encoding="utf-8") as handle:
                self.assertEqual(json.load(handle)["label"], "timeline.get_current")


class CheckBusyGateTest(_RecordIsolation):
    def test_check_returns_structured_busy_error_from_other_thread_op(self):
        import src.server as compound

        release = threading.Event()
        registered = threading.Event()

        def hold():
            with resolve_gate.long_resolve_op("timeline.export"):
                registered.set()
                release.wait(timeout=10)

        worker = threading.Thread(target=hold, daemon=True)
        worker.start()
        self.assertTrue(registered.wait(timeout=5))
        try:
            with mock.patch.object(resolve_gate, "DEFAULT_WAIT_SECONDS", 0):
                pm, proj, err = compound._check()
        finally:
            release.set()
            worker.join(timeout=5)

        self.assertIsNone(pm)
        self.assertIsNone(proj)
        envelope = err["error"] if isinstance(err.get("error"), dict) else err
        self.assertEqual(envelope.get("code"), "RESOLVE_BUSY")
        self.assertEqual(envelope.get("state", {}).get("busy_with"), "timeline.export")


if __name__ == "__main__":
    unittest.main()
