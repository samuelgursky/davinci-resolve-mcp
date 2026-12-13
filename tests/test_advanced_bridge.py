"""Control-panel → advanced-server bridge (read-only): guards + payload shapes."""
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src.analysis_dashboard import (
    _advanced_capabilities_payload,
    _advanced_lineage_payload,
    _advanced_root,
    _dashboard_doc,
    _run_advanced_bridge,
    DOC_SOURCES,
)

HAVE_NODE = shutil.which("node") is not None


class LineageGuards(unittest.TestCase):
    def test_write_ops_refused(self):
        # The bridge is a read-only allowlist — ingest/QC mutations stay with MCP tools.
        for op in ("ingest_xml", "ingest_live", "rollback_plan", "qc", "write"):
            result = _advanced_lineage_payload(op, {"db": "/tmp/x.db"})
            self.assertFalse(result["success"], op)
            self.assertIn("unknown lineage op", result["error"])

    def test_db_required(self):
        result = _advanced_lineage_payload("list", {})
        self.assertFalse(result["success"])
        self.assertIn("required", result["error"])

    def test_missing_db_is_refused_not_created(self):
        # openStore would CREATE an empty sqlite file — the panel must never do that.
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "lineage.db")
            result = _advanced_lineage_payload("list", {"db": path}, [folder])
            self.assertFalse(result["success"])
            self.assertIn("not found", result["error"])
            self.assertEqual(os.listdir(folder), [])


class LineageBrowsingOnlyReads(unittest.TestCase):
    """The Node library opens its database for writing and creates missing tables."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name, "analysis")
        self.outside = Path(tmp.name, "elsewhere")
        self.root.mkdir()
        self.outside.mkdir()

    def _store(self, folder, *, wal=True):
        path = folder / ("my reel #1.db" if os.name == "nt" else "my reel #1?.db")  # Windows allows no "?"
        db = sqlite3.connect(path)
        if wal:
            db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE snapshots (snapshot_id TEXT PRIMARY KEY, reel TEXT, label TEXT, created_at TEXT,"
                   " cut_count INTEGER)")
        db.execute("CREATE TABLE cuts (snapshot_id TEXT, cut_index INTEGER)")
        db.execute("INSERT INTO snapshots VALUES ('s1', 'R1', 'first', '2026', 3)")
        db.commit()
        db.close()
        return path

    def _browse(self, path, op="list"):
        """Run one browse with a bridge that writes to whatever file it is given."""
        seen = {}

        def bridge(surface, got_op, args, timeout=30.0):
            db = sqlite3.connect(args["lineageDb"])
            seen["rows"] = db.execute("SELECT label FROM snapshots").fetchall()
            db.execute("CREATE TABLE qc_verdicts (x)")
            db.commit()
            db.close()
            seen["path"] = args["lineageDb"]
            return {"success": True, "result": {}}

        with mock.patch("src.analysis_dashboard._run_advanced_bridge", side_effect=bridge):
            return _advanced_lineage_payload(op, {"db": str(path)}, [str(self.root)]), seen

    def test_the_file_and_its_folder_are_left_as_they_were(self):
        for wal in (True, False):
            with self.subTest(wal=wal):
                path = self._store(self.root, wal=wal)
                before = path.read_bytes()
                result, seen = self._browse(path)
                self.assertTrue(result["success"], result)
                self.assertEqual(seen["rows"], [("first",)])
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual([p.name for p in self.root.iterdir()], [path.name])
                self.assertFalse(os.path.exists(seen["path"]))
                path.unlink()

    def test_rows_still_in_the_write_ahead_log_are_shown(self):
        path = self._store(self.root)
        writer = sqlite3.connect(path)
        self.addCleanup(writer.close)
        writer.execute("INSERT INTO snapshots VALUES ('s2', 'R1', 'second', '2026', 3)")
        writer.commit()
        result, seen = self._browse(path)
        self.assertTrue(result["success"], result)
        self.assertEqual(sorted(seen["rows"]), [("first",), ("second",)])

    def test_other_files_are_refused_unchanged(self):
        empty = self.root / "empty.db"
        empty.write_bytes(b"")
        text = self.root / "notes.txt"
        text.write_text("not a database, but long enough to have a header" * 4, encoding="utf-8")
        other = self.root / "project.db"
        db = sqlite3.connect(other)
        db.execute("CREATE TABLE Sm2Timeline (id TEXT)")
        db.commit()
        db.close()
        for path in (empty, text, other):
            with self.subTest(path=path.name):
                before = path.read_bytes()
                result, seen = self._browse(path)
                self.assertFalse(result["success"])
                self.assertEqual(seen, {})
                self.assertEqual(path.read_bytes(), before)

    def test_only_known_folders_are_opened(self):
        path = self._store(self.outside)
        result, seen = self._browse(path)
        self.assertFalse(result["success"])
        self.assertIn("inside the analysis folder", result["error"])
        self.assertEqual(seen, {})
        result, _ = self._browse(self.root / ".." / "elsewhere" / path.name)
        self.assertFalse(result["success"])
        if os.name != "nt":
            link = self.root / "link.db"
            link.symlink_to(path)
            result, seen = self._browse(link)
            self.assertFalse(result["success"])
            self.assertEqual(seen, {})

    def test_the_person_starting_the_panel_can_add_a_folder(self):
        path = self._store(self.outside)
        with mock.patch.dict(os.environ, {"DAVINCI_PANEL_LINEAGE_DIRS": str(self.outside)}):
            result, _ = self._browse(path)
        self.assertTrue(result["success"], result)


class BridgeRuntime(unittest.TestCase):
    def test_missing_node_is_graceful(self):
        with mock.patch("shutil.which", return_value=None):
            result = _run_advanced_bridge("capabilities", "get")
        self.assertFalse(result["success"])
        self.assertIn("Node.js not found", result["error"])
        self.assertIn("hint", result)

    def test_unknown_surface_from_bridge(self):
        if not HAVE_NODE:
            self.skipTest("node not on PATH")
        result = _run_advanced_bridge("nope", "x")
        self.assertFalse(result["success"])
        self.assertIn("unknown surface", result["error"])

    @unittest.skipUnless(HAVE_NODE, "node not on PATH")
    def test_capabilities_end_to_end(self):
        payload = _advanced_capabilities_payload()
        self.assertTrue(payload["success"], payload)
        result = payload["result"]
        self.assertIn("core", result)
        for dep in ("ffmpeg", "sharp", "better-sqlite3"):
            self.assertIn(dep, result["optional"])
        self.assertEqual(payload["root"], _advanced_root())


class DocsRegistry(unittest.TestCase):
    def test_advanced_server_doc_registered_and_loads(self):
        self.assertIn("advanced-server", DOC_SOURCES)
        payload = _dashboard_doc("advanced-server")
        self.assertTrue(payload["success"], payload)
        self.assertIn("davinci-resolve-advanced-mcp", payload["content"])


if __name__ == "__main__":
    unittest.main()
