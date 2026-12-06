"""`scripts/measure_tool_surface.py` reports what the servers put in front of a model.

The numbers themselves are not asserted: they change with every docstring edit.
What is asserted is that the script measures the real tool list, adds up, and
can read an advertised action list in either form a server emits it.
"""

import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from scripts import measure_tool_surface as surface  # noqa: E402


class MeasureToolSurfaceTest(unittest.TestCase):

    def test_it_measures_what_a_client_is_sent(self):
        # Against an independent serialization of the same tool list: the bytes
        # reported for a tool are the bytes of its tools/list entry.
        import asyncio
        import json

        import src.server as server

        listed = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
        rows = {row["tool"]: row for row in surface.compound_tools()}
        self.assertEqual(sorted(rows), sorted(listed))
        for name in ("timeline", "gallery", "knowledge"):
            with self.subTest(tool=name):
                tool = listed[name]
                self.assertEqual(rows[name]["description"], len(tool.description.encode("utf-8")))
                entry = tool.model_dump(mode="json", exclude_none=True, by_alias=True)
                self.assertEqual(rows[name]["bytes"],
                                 len(json.dumps(entry, separators=(",", ":"), ensure_ascii=False).encode("utf-8")))

    def test_an_advertised_action_list_is_read_in_both_shapes(self):
        plain = {"properties": {"action": {"type": "string"}}}
        enum = {"properties": {"action": {"type": "string", "enum": ["a", "b", "c"]}}}
        union = {"properties": {"action": {"anyOf": [{"type": "string", "enum": ["a", "b"]}, {"type": "string"}]}}}
        self.assertIsNone(surface._advertised_actions(plain))
        self.assertEqual(surface._advertised_actions(enum), 3)
        self.assertEqual(surface._advertised_actions(union), 2)
        self.assertIsNone(surface._advertised_actions({}))

    def test_edit_sites_cover_the_tools_that_dispatch_on_action(self):
        sites = surface.action_edit_sites()
        self.assertIn("timeline", sites)
        self.assertGreaterEqual(sites["timeline"]["actions"], 50)
        # color_group is small enough to count by hand: each of its actions is
        # named in its dispatch, its unknown-action list and its docstring.
        self.assertEqual(sites["color_group"]["median_sites"], 3)
        # A table-driven tool names each action once, in its table.
        self.assertEqual(sites["project_manager_folders"],
                         {"actions": 7, "median_sites": 1, "max_sites": 1, "table": True})

    def test_membership_dispatch_is_counted(self):
        import ast

        node = ast.parse('def t(action):\n    if action in ("a", "b"):\n        pass\n    elif action == "c":\n        pass\n')
        self.assertEqual(surface._action_names(node), {"a", "b", "c"})

    def test_a_server_that_does_not_answer_is_a_failure_not_a_skip(self):
        import subprocess
        from unittest import mock

        fake_modules = mock.patch.object(surface.Path, "is_dir", return_value=True)
        with mock.patch.object(surface, "find_node", return_value="/x/node"), fake_modules, \
                mock.patch.object(surface.subprocess, "run",
                                  return_value=mock.Mock(stdout="", stderr="boom\nfatal: no", returncode=1)):
            self.assertEqual(surface.advanced_tools(), {"failed": "no tools/list answer (exit 1): fatal: no"})
        with mock.patch.object(surface, "find_node", return_value="/x/node"), fake_modules, \
                mock.patch.object(surface.subprocess, "run",
                                  side_effect=subprocess.TimeoutExpired("node", 120)):
            self.assertIn("failed", surface.advanced_tools())
        with mock.patch.object(surface, "find_node", return_value=None):
            self.assertEqual(surface.advanced_tools(), {"skipped": "needs Node >= 20.9"})

    def test_the_table_totals_its_rows(self):
        rows = [{"tool": "a", "bytes": 100, "description": 60, "schema": 30, "actions": None},
                {"tool": "b", "bytes": 300, "description": 200, "schema": 90, "actions": 4}]
        text = surface._table("T", rows)
        self.assertIn("TOTAL (2 tools)", text)
        self.assertIn("400", text)
        self.assertIn("about 100 tokens", text)


if __name__ == "__main__":
    unittest.main()
