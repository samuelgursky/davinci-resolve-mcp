"""Analysis calls that would replace or delete saved analysis are refused.

build_index writes only its own index file, and never over a file that is not
an index it built, above all the analysis database. Session-only runs are
covered in tests/test_session_analysis_root.py.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock

from src.utils import media_analysis as ma


def _tree(root):
    found = {}
    for base, _, files in os.walk(root):
        for name in files:
            path = os.path.join(base, name)
            with open(path, "rb") as handle:
                found[os.path.relpath(path, root)] = handle.read()
    return found


class BuildIndexPathTests(unittest.TestCase):
    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="index-path-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        registry = mock.patch.object(ma, "update_analysis_registry", return_value={"success": True})
        registry.start()
        self.addCleanup(registry.stop)
        os.makedirs(os.path.join(self.root, "_soul"))
        self.db = os.path.join(self.root, "_soul", "timeline_brain.sqlite")
        conn = sqlite3.connect(self.db)
        conn.execute("create table human_corrections(t)")
        conn.execute("insert into human_corrections values('keep me')")
        conn.commit()
        conn.close()

    def test_index_path_on_the_database_is_refused(self):
        before = _tree(self.root)
        result = ma.build_analysis_index(self.root, index_path=self.db)
        self.assertFalse(result["success"])
        self.assertIn("index_path", result["error"])
        self.assertEqual(_tree(self.root), before)

    def test_any_other_index_path_is_refused(self):
        result = ma.build_analysis_index(self.root, index_path=os.path.join(self.root, "other.sqlite"))
        self.assertFalse(result["success"])
        self.assertFalse(os.path.exists(os.path.join(self.root, "other.sqlite")))

    def test_control_default_and_explicit_default_path_build(self):
        default = os.path.join(self.root, ma.ANALYSIS_INDEX_FILENAME)
        for index_path in (None, default):
            result = ma.build_analysis_index(self.root, index_path=index_path)
            self.assertTrue(result["success"], result)
            self.assertTrue(os.path.isfile(default))

    def _occupy_index_name(self, content_from):
        default = os.path.join(self.root, ma.ANALYSIS_INDEX_FILENAME)
        shutil.copyfile(content_from, default)
        for suffix in ("-wal", "-shm"):
            with open(default + suffix, "wb") as handle:
                handle.write(b"side file of a database that is not ours")
        return default

    def test_a_database_under_the_index_name_is_not_replaced(self):
        self._occupy_index_name(self.db)
        before = _tree(self.root)
        result = ma.build_analysis_index(self.root)
        self.assertFalse(result["success"], result)
        self.assertEqual(result["status"], "index_file_not_ours")
        self.assertEqual(_tree(self.root), before)

    def test_a_non_database_file_under_the_index_name_is_not_replaced(self):
        other = os.path.join(self.root, "notes.txt")
        with open(other, "w", encoding="utf-8") as handle:
            handle.write("not an index")
        self._occupy_index_name(other)
        before = _tree(self.root)
        result = ma.build_analysis_index(self.root)
        self.assertFalse(result["success"], result)
        self.assertEqual(_tree(self.root), before)

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_a_symlink_to_the_database_under_the_index_name_is_not_replaced(self):
        os.symlink(self.db, os.path.join(self.root, ma.ANALYSIS_INDEX_FILENAME))
        before = _tree(self.root)
        result = ma.build_analysis_index(self.root)
        self.assertFalse(result["success"], result)
        self.assertEqual(_tree(self.root), before)

    def test_control_an_index_this_code_built_is_rebuilt(self):
        first = ma.build_analysis_index(self.root)
        self.assertTrue(first["success"], first)
        second = ma.build_analysis_index(self.root)
        self.assertTrue(second["success"], second)
        conn = sqlite3.connect(self.db)
        try:
            self.assertEqual(conn.execute("select t from human_corrections").fetchall(), [("keep me",)])
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
