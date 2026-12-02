"""The live page-restore harness must exercise the route it is named for.

`tests/live_frame_capture_page_restore_validation.py` was written when
quality='frame' meant the single-frame render. On 2026-10-21 'frame' became the
ExportCurrentFrameAsStill route and the render moved to 'render', and the
harness kept passing 'frame', so its page-restore and render-settings checks
stopped touching the code they were written for. Nothing failed offline; only a
live run showed it.

This checks the harness's route by the server's own alias table, so a future
rename fails here rather than in a live session.
"""

import ast
import importlib.util
import unittest
from pathlib import Path

import src.server as s

HARNESS = Path(__file__).resolve().parent / "live_frame_capture_page_restore_validation.py"


def _load_harness():
    spec = importlib.util.spec_from_file_location("_live_capture_harness", HARNESS)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # top level is constants and defs only
    return module


def _capture_quality_args(tree):
    """The 'quality' value node of every timeline_frame('capture', {...}) call."""
    found = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "timeline_frame" and len(node.args) >= 2):
            continue
        action, params = node.args[0], node.args[1]
        if not (isinstance(action, ast.Constant) and action.value == "capture"
                and isinstance(params, ast.Dict)):
            continue
        for key, value in zip(params.keys, params.values):
            if isinstance(key, ast.Constant) and key.value == "quality":
                found.append(value)
    return found


class LiveCaptureHarnessRouteTest(unittest.TestCase):
    def test_capture_quality_is_the_render_route(self):
        harness = _load_harness()
        self.assertEqual(
            s._PLAYHEAD_QUALITY_ALIASES.get(harness.CAPTURE_QUALITY), "render",
            "CAPTURE_QUALITY must select _playhead_frame_render, the route that "
            "switches pages and render settings",
        )

    def test_page_restore_captures_use_capture_quality(self):
        tree = ast.parse(HARNESS.read_text(encoding="utf-8"))
        values = _capture_quality_args(tree)
        named = [v for v in values if isinstance(v, ast.Name) and v.id == "CAPTURE_QUALITY"]
        literals = [v.value for v in values if isinstance(v, ast.Constant)]
        # Steps A, 1 and 4 go through the render route by name.
        self.assertGreaterEqual(len(named), 3, [ast.dump(v) for v in values])
        # The only literal route is step 5's deliberate default-route pass.
        self.assertEqual(literals, ["frame"])
        self.assertEqual(s._PLAYHEAD_QUALITY_ALIASES.get("frame"), "frame")


if __name__ == "__main__":
    unittest.main()
