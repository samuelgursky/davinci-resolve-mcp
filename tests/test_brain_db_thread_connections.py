"""The timeline-brain database gives each thread its own connection.

One cached connection per project root was shared by every thread, so a
second thread's ``transaction()`` ran ``BEGIN IMMEDIATE`` on a connection
already inside the first thread's transaction ("cannot start a transaction
within a transaction"), or its writes landed inside the other thread's
transaction and rolled back with it.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import threading
import unittest

from src.utils import timeline_brain_db

THREADS = 8
WRITES = 200


class ThreadConnectionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="brain_threads_")
        self.root = os.path.join(self.tmp, "project")
        os.makedirs(self.root)
        conn = timeline_brain_db.connect(self.root)
        conn.execute("CREATE TABLE IF NOT EXISTS t_rows (thread INTEGER, n INTEGER)")

    def tearDown(self) -> None:
        timeline_brain_db.close_all()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_threads(self, target) -> list:
        errors: list = []
        start = threading.Barrier(THREADS)

        def wrap(i):
            try:
                start.wait()
                target(i)
            except Exception as exc:  # collected and asserted on below
                errors.append(f"thread {i}: {type(exc).__name__}: {exc}")

        threads = [threading.Thread(target=wrap, args=(i,)) for i in range(THREADS)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        return errors

    def test_concurrent_transactions_all_land(self):
        def writer(i):
            for n in range(WRITES):
                with timeline_brain_db.transaction(self.root) as conn:
                    conn.execute("INSERT INTO t_rows VALUES (?, ?)", (i, n))

        errors = self._run_threads(writer)
        self.assertEqual(errors[:3], [])
        count = timeline_brain_db.connect(self.root).execute(
            "SELECT COUNT(*) FROM t_rows").fetchone()[0]
        self.assertEqual(count, THREADS * WRITES)

    def test_one_threads_rollback_leaves_the_others_rows(self):
        class Boom(Exception):
            pass

        def writer(i):
            for n in range(WRITES // 4):
                try:
                    with timeline_brain_db.transaction(self.root) as conn:
                        conn.execute("INSERT INTO t_rows VALUES (?, ?)", (i, n))
                        if i == 0:
                            raise Boom()
                except Boom:
                    pass

        errors = self._run_threads(writer)
        self.assertEqual(errors[:3], [])
        conn = timeline_brain_db.connect(self.root)
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM t_rows WHERE thread = 0").fetchone()[0], 0)
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM t_rows WHERE thread != 0").fetchone()[0],
            (THREADS - 1) * (WRITES // 4))

    def test_each_thread_gets_its_own_connection_and_the_same_thread_reuses_it(self):
        main = timeline_brain_db.connect(self.root)
        self.assertIs(timeline_brain_db.connect(self.root), main)
        seen = {}

        def grab():
            seen["other"] = timeline_brain_db.connect(self.root)

        t = threading.Thread(target=grab)
        t.start()
        t.join()
        self.assertIsNot(seen["other"], main)

    def test_close_all_closes_every_threads_connection(self):
        seen = {}

        def grab():
            seen["other"] = timeline_brain_db.connect(self.root)

        t = threading.Thread(target=grab)
        t.start()
        t.join()
        timeline_brain_db.close_all()
        with self.assertRaises(Exception):
            seen["other"].execute("SELECT 1")

    def test_a_dead_threads_connection_is_closed_when_another_opens(self):
        seen = {}

        def grab():
            seen["dead"] = timeline_brain_db.connect(self.root)

        t = threading.Thread(target=grab)
        t.start()
        t.join()

        def grab2():
            seen["new"] = timeline_brain_db.connect(self.root)

        t2 = threading.Thread(target=grab2)
        t2.start()
        t2.join()
        with self.assertRaises(Exception):
            seen["dead"].execute("SELECT 1")

    def test_busy_timeout_is_set_on_every_threads_connection(self):
        seen = {}

        def grab():
            conn = timeline_brain_db.connect(self.root)
            seen["timeout"] = conn.execute("PRAGMA busy_timeout").fetchone()[0]

        t = threading.Thread(target=grab)
        t.start()
        t.join()
        self.assertEqual(seen["timeout"], timeline_brain_db.BUSY_TIMEOUT_MS)


if __name__ == "__main__":
    unittest.main()
