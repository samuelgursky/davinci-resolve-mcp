"""Every `tool(action='...')` the server tells an agent to call exists.

`grade_loop`'s apply manifest pointed at `timeline_item_color(action='apply_lut')`,
the colour handoff prompt at `render(action='list_render_presets')`, and the
frame-capture help at `media_analysis(action='extract_frames')`. None of those
actions exists, so an agent following the text got "Unknown action". This
holds every such string in src/, docs/ and the agent skills to the
generated action index.
"""

from __future__ import annotations

import os
import re
import unittest

from src.utils.tool_action_index import TOOL_ACTIONS

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CALL = re.compile(r"\b([a-z_]+)\(action=['\"]([a-z_]+)['\"]")


def _references():
    for top, suffix in (("src", ".py"), ("docs", ".md"), (".agents/skills", ".md")):
      for dirpath, _dirs, files in os.walk(os.path.join(ROOT, top)):
        for name in files:
            if name.endswith(suffix):
                path = os.path.join(dirpath, name)
                with open(path, encoding="utf-8") as fh:
                    for lineno, line in enumerate(fh, 1):
                        for tool, action in _CALL.findall(line):
                            if tool in TOOL_ACTIONS:
                                yield os.path.relpath(path, ROOT), lineno, tool, action


class ActionReferencesResolve(unittest.TestCase):
    def test_scan_finds_references(self) -> None:
        self.assertGreater(len(list(_references())), 20)

    def test_every_referenced_action_exists(self) -> None:
        for path, lineno, tool, action in _references():
            with self.subTest(at=f"{path}:{lineno}", call=f"{tool}.{action}"):
                self.assertIn(action, TOOL_ACTIONS[tool])

    def test_grade_loop_manifest_names_set_lut(self) -> None:
        from src.utils import grade_loop
        manifest = grade_loop._apply_manifest({"lut_path": "/x.cube", "strength": 1.0}, True)
        self.assertIn("graph(action='set_lut'", manifest["apply_with"])
        self.assertIn("set_lut", TOOL_ACTIONS["graph"])


if __name__ == "__main__":
    unittest.main()
