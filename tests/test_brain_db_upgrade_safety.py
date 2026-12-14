"""Opening the analysis database: upgrades, replaced files and broken transactions."""
import os
import shutil
import sqlite3
import subprocess
import sys
import textwrap
import unittest
from unittest import mock

from src.utils import timeline_brain_db as db
from tests._analysis_folder import analysis_folder

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INSERT = ("INSERT INTO timeline_versions (timeline_name, version, created_at, archived_timeline_name, "
          "archived_bin_path) VALUES (?, 1, 't', 'a', 'b')")


def names(conn):
    return [r[0] for r in conn.execute("SELECT timeline_name FROM timeline_versions ORDER BY id")]


class UpgradeTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(db._MIGRATIONS)
        patcher.start()
        self.addCleanup(patcher.stop)

    def old_database(self, root, version=15):
        with mock.patch.object(db, "SCHEMA_VERSION", version):
            conn = db.connect(root)
            conn.execute(INSERT, ("kept",))
            conn.execute("INSERT INTO clips (clip_uuid, clip_name, created_at, updated_at) VALUES ('c', 'A', 't', 't')")
            conn.execute("INSERT INTO analysis_reports (clip_uuid, report_json, written_at) VALUES ('c', '{}', 't')")
            db.close_all()

    def future(self, body):
        target = max(db._MIGRATIONS) + 1
        db.register_migration(target)(body)
        return mock.patch.object(db, "SCHEMA_VERSION", target)

    def test_an_older_database_moves_forward_with_its_rows(self):
        with analysis_folder() as root:
            self.old_database(root)
            conn = db.connect(root)
            self.assertEqual(db._read_schema_version(conn), db.SCHEMA_VERSION)
            self.assertEqual(names(conn), ["kept"])
            self.assertEqual(conn.execute("SELECT report_json FROM analysis_reports").fetchone()[0], "{}")
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertLessEqual({"transcript_corrections", "vision_requests"}, tables)

    def test_no_other_writer_gets_in_during_an_upgrade(self):
        seen = []

        def body(conn):
            conn.executescript("CREATE TABLE one (a); CREATE TABLE two (a);")
            other = sqlite3.connect(db._cache_key(self.root), timeout=0, isolation_level=None)
            try:
                other.execute("BEGIN IMMEDIATE")
                seen.append("entered")
                other.execute("ROLLBACK")
            except sqlite3.OperationalError:
                seen.append("locked")
            finally:
                other.close()

        with analysis_folder() as self.root:
            self.old_database(self.root)
            with self.future(body):
                conn = db.connect(self.root)
                self.assertEqual(seen, ["locked"])
                conn.execute("SELECT * FROM two")

    def test_a_failed_upgrade_leaves_the_old_database_whole(self):
        def body(conn):
            conn.executescript("CREATE TABLE half_done (a);")
            raise RuntimeError("stopped")

        with analysis_folder() as root:
            self.old_database(root)
            with self.future(body), self.assertRaises(RuntimeError):
                db.connect(root)
            conn = db.connect(root)
            self.assertEqual(names(conn), ["kept"])
            self.assertIsNone(conn.execute("SELECT 1 FROM sqlite_master WHERE name='half_done'").fetchone())

    def test_two_servers_starting_together_upgrade_once(self):
        script = textwrap.dedent("""
            import os, sys, time
            sys.path.insert(0, sys.argv[1])
            from src.utils import timeline_brain_db as db
            root, mine, other = sys.argv[2:5]
            def body(conn):
                conn.execute("ALTER TABLE clips ADD COLUMN added TEXT")
                time.sleep(0.3)
                conn.execute("UPDATE clips SET added = COALESCE(added, '') || 'x'")
            target = max(db._MIGRATIONS) + 1
            db.register_migration(target)(body)
            db.SCHEMA_VERSION = target
            open(mine, "w", encoding="utf-8").close()
            deadline = time.time() + 60
            while not os.path.exists(other) and time.time() < deadline:
                time.sleep(0.005)
            db.connect(root)
            db.close_all()
        """)
        with analysis_folder() as root:
            self.old_database(root)
            flags = [os.path.join(root, n) for n in ("a", "b")]
            runs = [subprocess.Popen([sys.executable, "-c", script, REPO, root, *pair],
                                     stderr=subprocess.PIPE, text=True, encoding="utf-8")
                    for pair in (flags, flags[::-1])]
            for run in runs:
                _, err = run.communicate(timeout=120)
                self.assertEqual(run.returncode, 0, err)
            conn = sqlite3.connect(db._cache_key(root))
            try:
                self.assertEqual(conn.execute("SELECT added FROM clips").fetchall(), [("x",)])
            finally:
                conn.close()


class ReplacedFileTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "Windows refuses to replace an open database")
    def test_a_replaced_database_is_opened_again(self):
        with analysis_folder() as root, analysis_folder() as other:
            db.connect(other).execute(INSERT, ("restored",))
            db.close(other)
            db.connect(root).execute(INSERT, ("old",))
            shutil.rmtree(os.path.join(root, db.SOUL_DIRNAME))
            shutil.copytree(os.path.join(other, db.SOUL_DIRNAME), os.path.join(root, db.SOUL_DIRNAME))
            self.assertEqual(names(db.connect(root)), ["restored"])

    @unittest.skipIf(os.name == "nt", "Windows refuses to delete an open database")
    def test_a_deleted_database_is_created_again_with_its_tables(self):
        with analysis_folder() as root:
            db.connect(root).execute(INSERT, ("old",))
            shutil.rmtree(os.path.join(root, db.SOUL_DIRNAME))
            self.assertEqual(names(db.connect(root)), [])
            self.assertTrue(os.path.exists(db._cache_key(root)))

    def test_an_unchanged_database_keeps_its_connection(self):
        with analysis_folder() as root:
            self.assertIs(db.connect(root), db.connect(root))


class BrokenTransactionTests(unittest.TestCase):
    def test_an_interrupt_leaves_no_open_transaction(self):
        with analysis_folder() as root:
            with self.assertRaises(KeyboardInterrupt):
                with db.transaction(root) as conn:
                    conn.execute(INSERT, ("half",))
                    raise KeyboardInterrupt
            self.assertFalse(db.connect(root).in_transaction)
            with db.transaction(root) as conn:
                conn.execute(INSERT, ("next",))
            self.assertEqual(names(db.connect(root)), ["next"])

    def test_a_failed_commit_leaves_no_open_transaction(self):
        with analysis_folder() as root:
            conn = db.connect(root)
            with self.assertRaises(sqlite3.IntegrityError):
                with db.transaction(root):
                    conn.execute("PRAGMA defer_foreign_keys=ON")
                    conn.execute("INSERT INTO analysis_reports (clip_uuid, report_json, written_at) "
                                 "VALUES ('missing', '{}', 't')")
            self.assertFalse(conn.in_transaction)


if __name__ == "__main__":
    unittest.main()
