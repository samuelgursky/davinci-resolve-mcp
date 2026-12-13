"""AnalyzeForSlate gets a resolve.MARKER_* constant, on every path (issue #445)."""

from __future__ import annotations

import contextlib
import unittest
from types import SimpleNamespace
from unittest import mock

from src import server
from src.granular import folder as granular_folder
from src.granular import media_pool_item as granular_clip


class _Target:
    """Accepts only numbers, as Studio 21.2.1.7 was reported to."""

    def __init__(self, answer=True):
        self.answer = answer
        self.received = []

    def GetUniqueId(self):
        return "clip-1"

    def AnalyzeForSlate(self, color):
        self.received.append(color)
        return self.answer if isinstance(color, float) else False


class _Resolve:
    MARKER_BLUE = 1.0
    MARKER_CREAM = 16.0

    def __init__(self, extras=None):
        if extras is not None:
            self.GetExtrasPackages = lambda: extras


RESOLVE = _Resolve()


def _paths():
    """(name, call(target, resolve, color)) for the four ways in."""
    def compound(tool, params):
        def call(target, resolve, color):
            with mock.patch.object(server, "_get_mp", return_value=(None, None, mock.Mock(
                    GetCurrentFolder=lambda: target), None)), \
                    mock.patch.object(server, "_find_clip", return_value=target), \
                    mock.patch.object(server, "get_resolve", return_value=resolve), \
                    mock.patch.object(server, "_ai_ledger_timed",
                                      lambda *a, **k: contextlib.nullcontext(SimpleNamespace(success=None))):
                return getattr(server, tool)("analyze_for_slate", {**params, "marker_color": color})
        return call

    def granular(module, fn, finder, found, *args):
        def call(target, resolve, color):
            with mock.patch.object(module, "_get_mp", return_value=(None, mock.Mock(), None)), \
                    mock.patch.object(module, finder, return_value=found(target)), \
                    mock.patch.object(module, "get_resolve", return_value=resolve):
                return getattr(module, fn)(*args, marker_color=color)
        return call

    return [
        ("main folder", compound("folder", {})),
        ("main clip", compound("media_pool_item", {"clip_id": "clip-1"})),
        ("granular folder", granular(granular_folder, "folder_analyze_for_slate",
                                     "_resolve_folder", lambda t: (t, None))),
        ("granular clip", granular(granular_clip, "analyze_clip_for_slate",
                                   "_find_clip_by_id", lambda t: t, "clip-1")),
    ]


class SlateAnalysisTest(unittest.TestCase):
    def test_the_constant_is_sent_not_the_name(self):
        for name, call in _paths():
            with self.subTest(path=name):
                target = _Target()
                result = call(target, RESOLVE, "Blue")
                self.assertTrue(result["success"], result)
                self.assertNotIn("error", result)
                self.assertTrue(call(target, RESOLVE, "Cream")["success"])
                self.assertEqual(target.received, [1.0, 16.0])

    def test_without_constants_the_name_is_sent_and_a_false_is_explained(self):
        # A missing name reads None, or a callable through some bridge handles.
        for resolve in (SimpleNamespace(), SimpleNamespace(MARKER_BLUE=None),
                        SimpleNamespace(MARKER_BLUE=lambda: None), None):
            for name, call in _paths():
                with self.subTest(path=name):
                    target = _Target()
                    result = call(target, resolve, "Blue")
                    self.assertEqual(target.received, ["Blue"])
                    self.assertFalse(result["success"])
                    self.assertIn("no resolve.MARKER_BLUE constant", result["error"])

    def test_a_false_names_the_extras_and_lists_them(self):
        extras = [{"name": "AI Slate ID", "status": "notInstalled"}]
        for name, call in _paths():
            with self.subTest(path=name):
                result = call(_Target(answer=False), _Resolve(extras), "Blue")
                self.assertFalse(result["success"])
                self.assertIn("AI IntelliSearch - Faster", result["error"])
                self.assertEqual(result["extras_packages"], extras)

    def test_resolves_own_reason_wins(self):
        for name, call in _paths():
            with self.subTest(path=name):
                result = call(_Target(answer="Required package is not installed."), RESOLVE, "Blue")
                self.assertFalse(result["success"])
                self.assertEqual(result["error"], "Required package is not installed.")

    def test_an_unknown_colour_never_reaches_resolve(self):
        for name, call in _paths():
            with self.subTest(path=name):
                target = _Target()
                self.assertIn("error", call(target, RESOLVE, "Neon"))
                self.assertEqual(target.received, [])


if __name__ == "__main__":
    unittest.main()
