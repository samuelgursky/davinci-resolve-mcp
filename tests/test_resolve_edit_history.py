"""Edit > History reading and the guarded undo, against a stand-in for osascript that plays
Resolve's menu as measured on Studio 19.1.3.7 (newest first, the current step checked,
undone steps kept above it)."""
import types
import unittest
from unittest import mock

from src.utils import resolve_edit_history as h

PID = {4242}


class FakeResolve:
    """A Resolve undo list: steps oldest first, and how many are done."""

    def __init__(self, steps, done=None, undo_enabled=True, modal=False):
        self.steps = list(steps)
        self.done = len(self.steps) if done is None else done
        self.undo_enabled = undo_enabled
        self.modal = modal
        self.scripts = []
        self.before_click = None  # a change made by hand between the check and the click

    def edit(self, name):
        self.steps = self.steps[:self.done] + [name]
        self.done = len(self.steps)

    def menu(self):
        lines = []
        newest_first = list(reversed(self.steps))
        current = len(self.steps) - self.done  # index in newest_first
        for index, name in enumerate(newest_first):
            lines.append(f"{name}\t{'✓' if index == current else 'missing value'}")
        lines.append(f"{h.ORIGINAL}\t{'✓' if self.done == 0 else ''}")
        lines.append("missing value\t")
        lines.append("Open History Window\t")
        return "\n".join(lines) + "\n"

    def __call__(self, script, *args):
        self.scripts.append((script, args))
        out = ""
        if script is h._READ:
            out = self.menu()
        elif script is h._UNDO:
            if self.before_click:
                self.before_click(self)
            if self.modal:
                out = "modal"
            else:
                current = self.steps[self.done - 1] if self.done else h.ORIGINAL
                if current != args[1]:
                    out = f"moved\t{current}"
                elif not self.undo_enabled:
                    out = "disabled"
                else:
                    self.done -= 1
                    out = "clicked"
        return types.SimpleNamespace(returncode=0, stdout=out, stderr="")


def reader():
    return PID


class ParseTests(unittest.TestCase):
    def test_measured_menu_is_read_newest_first_with_the_check_mark(self):
        text = ("Change Clip Color\tmissing value\nAppend film24.mov\t✓\nOriginal\tmissing value\n"
                "missing value\tmissing value\nOpen History Window\tmissing value\n")
        steps = h.parse(text)
        self.assertEqual([s["name"] for s in steps], ["Change Clip Color", "Append film24.mov", "Original"])
        self.assertEqual(h.done_steps(steps), ["Append film24.mov", "Original"])

    def test_no_checked_step_is_not_guessed(self):
        self.assertIsNone(h.done_steps(h.parse("A\t\nOriginal\t\n")))


class OneNewStepTests(unittest.TestCase):
    def test_exactly_one_new_step(self):
        self.assertIsNone(h.one_new_step(["A", "Original"], ["B", "A", "Original"]))

    def test_no_new_step(self):
        self.assertIn("no new step", h.one_new_step(["A", "Original"], ["A", "Original"]))

    def test_two_new_steps(self):
        self.assertIn("more than one", h.one_new_step(["A", "Original"], ["C", "B", "A", "Original"]))

    def test_repeated_names_two_new_steps_still_refused(self):
        since = ["Append x", "Append x", "Set t", "Original"]
        self.assertIn("more than one", h.one_new_step(since, ["Append x"] * 4 + ["Set t", "Original"]))

    def test_cut_off_lists_compare_the_overlap(self):
        self.assertIsNone(h.one_new_step(["E", "D", "C"], ["F", "E", "D"]))

    def test_one_step_of_overlap_without_the_bottom_is_too_little(self):
        self.assertIn("too few", h.one_new_step(["E"], ["F", "E"]))


class UndoTests(unittest.TestCase):
    def setUp(self):
        self.r = FakeResolve(["Add timeline", "Append film24.mov"])

    def since(self):
        got = h.read(reader, self.r)
        self.assertIsNone(got["error"])
        return got["done"]

    def test_undoes_the_callers_step_and_confirms(self):
        since = self.since()
        self.r.edit("Change Clip Color")
        out = h.undo_last(since, "Change Clip Color", reader, self.r, settle=0)
        self.assertTrue(out["undone"], out)
        self.assertTrue(out["verified"], out)
        self.assertEqual(out["step"], "Change Clip Color")
        self.assertEqual(self.r.done, 2)

    def test_a_change_by_hand_in_between_is_not_undone(self):
        since = self.since()
        self.r.edit("Change Clip Color")
        self.r.edit("Ripple Delete")  # the editor
        out = h.undo_last(since, None, reader, self.r, settle=0)
        self.assertFalse(out["undone"])
        self.assertEqual(out["code"], "UNDO_NOT_OURS")
        self.assertEqual(self.r.done, 4)
        self.assertFalse(any(s is h._UNDO for s, _ in self.r.scripts))

    def test_an_edit_that_made_no_step_is_not_undone(self):
        since = self.since()
        out = h.undo_last(since, None, reader, self.r, settle=0)
        self.assertEqual(out["code"], "UNDO_NOT_OURS")
        self.assertEqual(self.r.done, 2)

    def test_wrong_name_is_not_undone(self):
        since = self.since()
        self.r.edit("Append film24.mov")
        out = h.undo_last(since, "Change Clip Color", reader, self.r, settle=0)
        self.assertEqual(out["code"], "UNDO_NOT_OURS")
        self.assertEqual(self.r.done, 3)

    def test_a_step_made_between_check_and_click_stops_the_click(self):
        since = self.since()
        self.r.edit("Change Clip Color")
        self.r.before_click = lambda r: r.edit("Ripple Delete")
        out = h.undo_last(since, None, reader, self.r, settle=0)
        self.assertFalse(out["undone"])
        self.assertEqual(out["code"], "UNDO_NOT_SENT")
        self.assertIn("Ripple Delete", out["error"])
        self.assertEqual(self.r.done, 4)

    def test_modal_dialog_stops_the_click(self):
        since = self.since()
        self.r.edit("Change Clip Color")
        self.r.modal = True
        out = h.undo_last(since, None, reader, self.r, settle=0)
        self.assertEqual(out["code"], "UNDO_NOT_SENT")
        self.assertEqual(self.r.done, 3)

    def test_an_undo_that_does_not_show_is_reported_unconfirmed(self):
        since = self.since()
        self.r.edit("Change Clip Color")
        real = self.r.__call__

        def swallow(script, *args):
            if script is h._UNDO:
                return types.SimpleNamespace(returncode=0, stdout="clicked", stderr="")
            return real(script, *args)

        out = h.undo_last(since, None, reader, swallow, settle=0)
        self.assertTrue(out["undone"])
        self.assertFalse(out["verified"])
        self.assertEqual(out["code"], "UNDO_UNCONFIRMED")

    def test_names_reach_the_script_as_arguments_not_text(self):
        since = self.since()
        self.r.edit('Rename "x" & do shell script "rm -rf ~"')
        out = h.undo_last(since, None, reader, self.r, settle=0)
        self.assertTrue(out["verified"], out)
        for script, args in self.r.scripts:
            self.assertNotIn("rm -rf", script)

    def test_no_resolve_running(self):
        out = h.undo_last(["A"], None, lambda: set(), self.r, settle=0)
        self.assertEqual(out["code"], "HISTORY_UNREADABLE")


if __name__ == "__main__":
    unittest.main()
