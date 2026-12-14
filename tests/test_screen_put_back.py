"""The user's page, playhead and current timeline come back after a call that moved them.

Three rules: what the call moved goes back, also when a check ends the call early; what the
user moved in the meantime stays; and whatever is not back where it was is said in the answer.
"""

from __future__ import annotations

import ast
import inspect
import unittest
from pathlib import Path
from unittest import mock

import src.server as server
from src.utils import page_lock
from tests.test_page_restore import _Resolve
from tests.test_timeline_pinning import _Project, _Timeline


class _Clocked(_Timeline):
    """A timeline with a playhead, at 24 fps from 01:00:00:00."""

    def __init__(self, name="Edit", uid="uid-e", at="01:00:01:00"):
        super().__init__(name, uid)
        self.at, self.asked, self.refuse = at, [], ()

    def GetSetting(self, name=""):
        return "24" if name == "timelineFrameRate" else ""

    def GetStartFrame(self):
        return 86400

    def GetEndFrame(self):
        return 90000

    def GetCurrentTimecode(self):
        return self.at

    def SetCurrentTimecode(self, timecode):
        self.asked.append(timecode)
        if timecode in self.refuse:
            return False
        self.at = timecode
        return True


class PageTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(page_lock.time, "sleep")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_page_the_user_opened_meanwhile_stays(self):
        for guard in (page_lock.color_page_for_thumbnails, page_lock.edit_page_for_timeline_edits,
                      lambda r: page_lock.restoring_page(r, what="a test")):
            resolve = _Resolve(page="cut")
            with guard(resolve):
                resolve.page = "fusion"
            self.assertEqual(resolve.page, "fusion")

    def test_the_page_this_server_opened_is_undone(self):
        resolve = _Resolve(page="cut")
        with page_lock.restoring_page(resolve, what="a test", moved_to=("color",)):
            resolve.page = "color"
        self.assertEqual(resolve.page, "cut")

    def test_the_page_comes_back_when_the_block_stops_early(self):
        resolve = _Resolve(page="cut")

        def stopped():
            with page_lock.color_page_for_thumbnails(resolve):
                return "refused"
        self.assertEqual(stopped(), "refused")
        self.assertEqual(resolve.page, "cut")


class AnswerTest(unittest.TestCase):
    """The answer of the tool names what is not back where it was."""

    def setUp(self):
        self.edit, self.other = _Clocked(), _Clocked("Other", "uid-o")
        self.project = _Project([self.edit, self.other], current=self.edit)
        self.resolve = _Resolve(page="cut")
        for patcher in (
                mock.patch.object(page_lock.time, "sleep"),
                mock.patch.object(server, "_check", return_value=(object(), self.project, None)),
                mock.patch.object(server, "get_resolve", return_value=self.resolve),
                mock.patch.object(server, "_playback_refusal", return_value=None),
                mock.patch.object(server, "_playhead_thumbnail_settled",
                                  side_effect=lambda tl: (self.during() or {"width": 1}, None)),
                mock.patch.object(server, "_thumbnail_raw_rgb", return_value=(1, 1, b"\0\0\0"))):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.during = lambda: None

    def capture(self, **params):
        return server.timeline_frame("capture", {"quality": "thumbnail", **params})

    def notes(self, answer):
        if isinstance(answer, dict):
            return " ".join(answer.get("not_restored", []))
        if isinstance(answer, list):
            return " ".join(text for block in answer[1:] for text in block["warnings"])
        return ""

    def test_a_clean_capture_is_one_image_and_nothing_else(self):
        answer = self.capture(timecode="01:00:10:00")
        self.assertNotIsInstance(answer, (list, dict))
        self.assertEqual((self.edit.at, self.resolve.page), ("01:00:01:00", "cut"))

    def test_a_page_that_does_not_come_back_is_said(self):
        self.during = lambda: setattr(self.resolve, "refusals", 99)
        self.assertIn("'cut'", self.notes(self.capture()))

    def test_a_playhead_that_does_not_come_back_is_said(self):
        self.edit.refuse = ("01:00:01:00",)
        self.assertIn("01:00:01:00", self.notes(self.capture(timecode="01:00:10:00")))

    def test_a_playhead_the_user_moved_stays_and_is_said(self):
        self.during = lambda: setattr(self.edit, "at", "01:00:42:00")
        answer = self.capture(timecode="01:00:10:00")
        self.assertEqual(self.edit.at, "01:00:42:00")
        self.assertIn("01:00:42:00", self.notes(answer))

    def test_an_error_answer_says_it_too(self):
        self.edit.refuse = ("01:00:01:00",)
        with mock.patch.object(server, "_playhead_thumbnail_settled", return_value=(None, None)):
            answer = self.capture(timecode="01:00:10:00")
        self.assertEqual(answer["error"]["code"], "NO_THUMBNAIL")
        self.assertIn("01:00:01:00", self.notes(answer))

    def test_a_timeline_that_does_not_come_back_is_said_beside_the_image(self):
        real = self.project.SetCurrentTimeline
        self.project.SetCurrentTimeline = lambda tl: real(tl) if tl is self.other else True
        answer = self.capture(timeline_id="uid-o")
        self.assertIs(self.project.current, self.other)
        self.assertIn("Edit", self.notes(answer))

    def test_a_timeline_the_user_opened_meanwhile_stays(self):
        third = _Clocked("Third", "uid-t")
        self.project.timelines.append(third)
        self.during = lambda: setattr(self.project, "current", third)
        for selector in ({"timeline_id": "uid-o"}, {"timeline_name": "Other"}):
            self.project.current = self.edit
            self.capture(**selector)
            self.assertIs(self.project.current, third)

    def test_a_check_that_stops_the_call_early_puts_the_timeline_back(self):
        decision = mock.Mock(proceed=False, short_circuit_result={"error": {"message": "refused", "code": "X"}})
        pipeline = mock.Mock(run_before=mock.Mock(return_value=decision))
        with mock.patch.object(server._execution_lifecycle, "get_lifecycle_pipeline", return_value=pipeline):
            answer = server.timeline_item("get_name", {"timeline_id": "uid-o"})
        self.assertEqual(answer["error"]["code"], "X")
        self.assertIs(self.project.current, self.edit)

    def test_a_check_that_raises_puts_the_timeline_back(self):
        pipeline = mock.Mock(run_before=mock.Mock(side_effect=RuntimeError("hook")))
        with mock.patch.object(server._execution_lifecycle, "get_lifecycle_pipeline", return_value=pipeline):
            with self.assertRaises(RuntimeError):
                server.timeline_item("get_name", {"timeline_id": "uid-o"})
        self.assertIs(self.project.current, self.edit)


class SavedStateTest(unittest.TestCase):
    def test_a_playhead_that_cannot_be_read_back_is_not_listed_as_restored(self):
        timeline = _Clocked()
        timeline.GetCurrentTimecode = lambda: None
        project = _Project([timeline], current=timeline)
        resolve = _Resolve(page="edit")
        resolve.GetProjectManager = lambda: mock.Mock(GetCurrentProject=lambda: project)
        state = {"current_timeline_id": "uid-e", "current_timecode": "01:00:05:00"}
        with mock.patch.dict(server._RESOLVE_STATE_SNAPSHOTS, {"t": state}), \
                mock.patch.object(server, "get_resolve", return_value=resolve), \
                mock.patch.object(server, "_playback_refusal", return_value=None):
            restored = server._resolve_restore_state({"state_token": "t"})["restored"]
        self.assertNotIn("current_timecode", restored)
        self.assertIn("could not be read", restored["current_timecode_error"])


class OnePlaceTest(unittest.TestCase):
    """New code puts the page and the playhead back through the shared helpers."""

    def test_no_function_switches_the_page_back_by_hand(self):
        offenders = []
        root = Path(server.__file__).parent
        for path in [*root.glob("*.py"), *(root / "utils").glob("*.py"), *(root / "granular").glob("*.py")]:
            if path.name in ("page_lock.py", "probe_catalogue.py"):
                continue
            for fn in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if not isinstance(fn, ast.FunctionDef):
                    continue
                for block in ast.walk(fn):
                    if isinstance(block, ast.Try):
                        offenders += [f"{path.name}:{call.lineno} {call.func.attr}"
                                      for part in block.finalbody for call in ast.walk(part)
                                      if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                                      and call.func.attr in ("OpenPage", "SetCurrentTimecode", "SetCurrentTimeline")]
        self.assertEqual(sorted(set(offenders)), [])

    def test_a_result_of_the_playhead_restore_is_used(self):
        tree = ast.parse(inspect.getsource(server))
        ignored = [node.lineno for node in ast.walk(tree)
                   if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
                   and getattr(node.value.func, "id", "") == "_restore_playhead"]
        self.assertEqual(ignored, [])


if __name__ == "__main__":
    unittest.main()
