"""ui_state reads Resolve's window through the accessibility tree, and only reads it."""
import subprocess
import unittest
from unittest import mock

from src.utils import resolve_ui_state as ui

RS, US = ui.RS, ui.US


def _answer(*records):
    return "".join(f"{kind}{US}{value}{RS}" for kind, value in records)


def _done(stdout="", code=0, stderr=""):
    return subprocess.CompletedProcess([], code, stdout, stderr)


def _read(stdout="", code=0, stderr="", pids=frozenset({4242})):
    run = mock.Mock(return_value=_done(stdout, code, stderr))
    return ui.read(lambda: set(pids), run, system="Darwin"), run


class TestScript(unittest.TestCase):
    def test_addresses_the_process_by_id_and_only_reads(self):
        text = ui.script(4242)
        self.assertIn("unix id is 4242", text)
        self.assertNotIn('application "DaVinci Resolve"', text)
        for verb in ("click", "key code", "keystroke", "perform", "set value", "set frontmost", "set focused"):
            self.assertNotIn(verb, text)

    def test_reads_the_modal_flag_and_lists_not_every_element(self):
        text = ui.script(1)
        self.assertIn('attribute "AXModal"', text)
        self.assertIn('attribute "AXFocusedUIElement"', text)
        # One element at a time took over 6 s on Project Settings; whole lists, under 1 s.
        self.assertNotIn("entire contents", text)
        self.assertIn("name of buttons of w", text)
        self.assertIn("groups of w", text)


class TestRead(unittest.TestCase):
    def test_no_dialog(self):
        out, _ = _read(_answer(("front", "false"), ("windows", "1"), ("focus", "AXGroup")))
        self.assertEqual(out["status"], "ok")
        self.assertFalse(out["dialog_open"])
        self.assertEqual(out["dialogs"], [])
        self.assertEqual((out["windows"], out["frontmost"], out["focus_role"]), (1, False, "AXGroup"))
        self.assertIn("No dialog", out["summary"])

    def test_a_modal_window_is_named_with_its_texts_and_buttons(self):
        out, _ = _read(_answer(("front", "true"), ("windows", "2"), ("focus", "AXTextField"),
                               ("modal", "New Timeline Properties"), ("text", "Start Timecode"),
                               ("text", "missing value"), ("text", "  "), ("button", "Cancel"),
                               ("button", "Create")))
        self.assertTrue(out["dialog_open"])
        dialog = out["dialogs"][0]
        self.assertEqual(dialog["title"], "New Timeline Properties")
        self.assertEqual(dialog["texts"], ["Start Timecode"])
        self.assertEqual(dialog["buttons"], ["Cancel", "Create"])
        self.assertIn("New Timeline Properties", out["summary"])
        self.assertIn("return None", out["summary"])
        self.assertIn("does not close it", out["summary"])

    def test_texts_are_capped_in_number_and_length(self):
        records = [("windows", "2"), ("modal", "x" * 500)] + [("text", f"t{i}") for i in range(ui.MAX_TEXTS + 5)]
        out, _ = _read(_answer(*records))
        dialog = out["dialogs"][0]
        self.assertEqual(len(dialog["texts"]), ui.MAX_TEXTS)
        self.assertTrue(dialog["truncated"])
        self.assertLessEqual(len(dialog["title"]), ui.MAX_CHARS)

    def test_line_breaks_inside_a_text_do_not_split_records(self):
        out, _ = _read(_answer(("windows", "2"), ("modal", "Warning"), ("text", "line one\nline two")))
        self.assertEqual(out["dialogs"][0]["texts"], ["line one line two"])

    def test_no_window_is_not_reported_as_no_dialog(self):
        out, _ = _read(_answer(("windows", "0")))
        self.assertFalse(out["dialog_open"])
        self.assertIn("no window", out["summary"])

    def test_texts_before_any_modal_are_ignored(self):
        out, _ = _read(_answer(("windows", "1"), ("text", "stray")))
        self.assertEqual(out["dialogs"], [])

    def test_missing_permission_is_said_so(self):
        out, _ = _read(code=1, stderr="System Events got an error: osascript is not allowed assistive access. (-1719)")
        self.assertEqual(out["status"], "unknown")
        self.assertIn("Accessibility permission", out["reason"])

    def test_other_failures_and_odd_answers_are_unknown(self):
        out, _ = _read(code=1, stderr="boom")
        self.assertEqual(out["status"], "unknown")
        out, _ = _read("garbage")
        self.assertEqual(out["status"], "unknown")

    def test_a_timeout_is_unknown(self):
        run = mock.Mock(side_effect=subprocess.TimeoutExpired("osascript", 6))
        out = ui.read(lambda: {1}, run, system="Darwin")
        self.assertEqual(out["status"], "unknown")
        self.assertIn("did not answer", out["reason"])

    def test_no_resolve_or_several_reads_nothing(self):
        for pids in (set(), {1, 2}, None):
            run = mock.Mock()
            out = ui.read(lambda: pids, run, system="Darwin")
            self.assertEqual(out["status"], "unknown")
            run.assert_not_called()

    def test_other_platforms_read_nothing(self):
        run = mock.Mock()
        for system in ("Windows", "Linux"):
            out = ui.read(lambda: {1}, run, system=system)
            self.assertEqual(out["status"], "unknown")
            self.assertIn("macOS", out["reason"])
        run.assert_not_called()


class TestAction(unittest.TestCase):
    def test_resolve_control_ui_state_needs_no_connection(self):
        from src.utils.mcp_import_stubs import install_mcp_stubs
        install_mcp_stubs(stdio_note="unused")
        import src.server as server
        from src.utils import execution_lifecycle
        self.assertTrue(execution_lifecycle.is_connection_free("resolve_control", "ui_state"))
        fake = {"status": "unknown", "reason": "stub", "source": ui.SOURCE, "age_seconds": None}
        with mock.patch.object(ui, "read", return_value=fake) as read, \
                mock.patch.object(server, "get_resolve", side_effect=AssertionError("connected")):
            out = server.resolve_control("ui_state")
        read.assert_called_once()
        self.assertEqual(out.get("status"), "unknown")


if __name__ == "__main__":
    unittest.main()
