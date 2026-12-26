"""ui_state reads Resolve's window through the accessibility tree, and only reads it."""
import json
import subprocess
import sys
import unittest
from pathlib import Path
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
        self.assertIn("close_dialog can do that", out["summary"])

    def test_only_a_dialog_on_the_list_is_said_to_be_closable(self):
        for title in ("Dialog", "Keyboard Customization", "project settings", ""):
            out, _ = _read(_answer(("front", "false"), ("windows", "2"), ("modal", title), ("button", "Cancel")))
            self.assertIn("does not close it", out["summary"], title)
        out, _ = _read(_answer(("front", "false"), ("windows", "3"), ("modal", "Preferences"), ("modal", "Dialog")))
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
        for system in ("Linux", "FreeBSD"):
            out = ui.read(lambda: {1}, run, system=system)
            self.assertEqual(out["status"], "unknown")
            self.assertIn("macOS", out["reason"])
        run.assert_not_called()


def _win_payload(frontmost=False, windows=1, focus_role=None, dialogs=None):
    return json.dumps({
        "frontmost": frontmost,
        "windows": windows,
        "focus_role": focus_role,
        "dialogs": [] if dialogs is None else dialogs,
    })


def _win_dialog(title="Dialog", texts=(), buttons=(), truncated=False):
    return {"title": title, "texts": list(texts), "buttons": list(buttons), "truncated": truncated}


def _win_read(stdout="", code=0, stderr="", pids=frozenset({4242})):
    run = mock.Mock(return_value=_done(stdout, code, stderr))
    reader = (lambda: None) if pids is None else (lambda: set(pids))
    return ui.read(reader, run, system="Windows"), run


class TestWindowsRead(unittest.TestCase):
    def test_clear_result_uses_windows_source_and_string_pid(self):
        out, run = _win_read(_win_payload(frontmost=False, windows=1, focus_role="Group"))
        run.assert_called_once_with("4242")
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["source"], ui.WINDOWS_SOURCE)
        self.assertEqual(out["pid"], 4242)
        self.assertEqual(out["age_seconds"], 0.0)
        self.assertEqual((out["frontmost"], out["windows"], out["focus_role"]), (False, 1, None))
        self.assertFalse(out["dialog_open"])
        self.assertEqual(out["dialogs"], [])
        self.assertIn("No dialog", out["summary"])

    def test_positive_dialog_result_is_reported_read_only(self):
        dialog = _win_dialog("Project Settings", ["Frame Rate", "  "], ["Cancel", "Save"])
        out, run = _win_read(_win_payload(frontmost=True, windows=2, focus_role="Edit", dialogs=[dialog]))
        run.assert_called_once_with("4242")
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["source"], ui.WINDOWS_SOURCE)
        self.assertTrue(out["dialog_open"])
        self.assertEqual((out["frontmost"], out["windows"], out["focus_role"]), (True, 2, "Edit"))
        self.assertEqual(out["dialogs"], [_win_dialog("Project Settings", ["Frame Rate"], ["Cancel", "Save"])])
        self.assertIn("Project Settings", out["summary"])
        self.assertIn("Cancel, Save", out["summary"])
        self.assertIn("return None", out["summary"])
        self.assertIn("does not close it", out["summary"])

    def test_reason_reply_is_unknown(self):
        reason = "No visible Resolve window."
        out, _ = _win_read(json.dumps({"reason": reason}))
        self.assertEqual(out["status"], "unknown")
        self.assertEqual(out["source"], ui.WINDOWS_SOURCE)
        self.assertIsNone(out["age_seconds"])
        self.assertEqual(out["reason"], reason)

    def test_no_resolve_or_multiple_pids_reads_nothing(self):
        for pids in (set(), {1, 2}, None):
            with self.subTest(pids=pids):
                out, run = _win_read(_win_payload(), pids=pids)
                self.assertEqual(out["status"], "unknown")
                self.assertEqual(out["source"], ui.WINDOWS_SOURCE)
                run.assert_not_called()

    def test_timeout_and_os_error_fail_closed(self):
        timeout_run = mock.Mock(side_effect=subprocess.TimeoutExpired("worker", ui.TIMEOUT_SECONDS))
        out = ui.read(lambda: {4242}, timeout_run, system="Windows")
        self.assertEqual(out["status"], "unknown")
        self.assertEqual(out["source"], ui.WINDOWS_SOURCE)
        self.assertIn("did not answer", out["reason"])

        os_error_run = mock.Mock(side_effect=OSError("SECRET_OS_ERROR"))
        out = ui.read(lambda: {4242}, os_error_run, system="Windows")
        self.assertEqual(out["status"], "unknown")
        self.assertEqual(out["source"], ui.WINDOWS_SOURCE)
        self.assertNotIn("secret", repr(out).lower())

    def test_nonzero_exit_fails_closed_without_leaking_output(self):
        out, _ = _win_read(
            stdout=_win_payload(windows=2, dialogs=[_win_dialog("SecretDialog", ["SecretText"], ["SecretBtn"])]),
            code=1,
            stderr="SECRET_STDERR_DETAIL",
        )
        self.assertEqual(out["status"], "unknown")
        self.assertEqual(out["source"], ui.WINDOWS_SOURCE)
        self.assertNotIn("secret", repr(out).lower())

    def test_malformed_replies_fail_closed_without_leaking_data(self):
        secret_dialog = _win_dialog("SecretTitle", ["SecretBody"], ["SecretBtn"])
        cases = {
            "non_json": "SECRET_RAW_PAYLOAD",
            "json_list": json.dumps(["SecretItem"]),
            "missing_windows": json.dumps({"frontmost": True, "focus_role": None, "dialogs": [secret_dialog]}),
            "zero_windows": _win_payload(windows=0, dialogs=[secret_dialog]),
            "bool_windows": _win_payload(windows=True, dialogs=[secret_dialog]),
            "oversized_windows": _win_payload(windows=5000),
            "oversized_dialogs": _win_payload(windows=20, dialogs=[secret_dialog] * 15),
            "foreign_focus_name": _win_payload(frontmost=True, focus_role="SecretText"),
            "mixed_failure": json.dumps({"reason": "SecretReason", "windows": 1}),
            "negative_windows": _win_payload(windows=-1, dialogs=[secret_dialog]),
            "dialogs_not_list": _win_payload(windows=2, dialogs="SecretDialog"),
            "dialog_not_dict": _win_payload(windows=2, dialogs=["SecretDialog"]),
            "texts_not_list": _win_payload(windows=2, dialogs=[{"title": "SecretTitle", "texts": "SecretBody", "buttons": [], "truncated": False}]),
            "buttons_not_list": _win_payload(windows=2, dialogs=[{"title": "SecretTitle", "texts": [], "buttons": "SecretBtn", "truncated": False}]),
            "non_string_title": _win_payload(windows=2, dialogs=[{"title": 123, "texts": ["SecretBody"], "buttons": [], "truncated": False}]),
            "non_string_text": _win_payload(windows=2, dialogs=[{"title": "SecretTitle", "texts": [42], "buttons": [], "truncated": False}]),
            "non_string_button": _win_payload(windows=2, dialogs=[{"title": "SecretTitle", "texts": [], "buttons": [None], "truncated": False}]),
            "bad_frontmost": _win_payload(frontmost="SecretFront", windows=2, dialogs=[secret_dialog]),
            "bad_focus_role": _win_payload(focus_role=["SecretRole"], windows=2, dialogs=[secret_dialog]),
            "missing_truncated": _win_payload(windows=2, dialogs=[{"title": "SecretTitle", "texts": ["SecretBody"], "buttons": []}]),
            "bad_truncated": _win_payload(windows=2, dialogs=[{"title": "SecretTitle", "texts": ["SecretBody"], "buttons": [], "truncated": "Secret"}]),
            "non_string_reason": json.dumps({"reason": {"secret": "SecretReason"}}),
            "empty_reason": json.dumps({"reason": ""}),
        }
        for label, stdout in cases.items():
            with self.subTest(case=label):
                out, _ = _win_read(stdout)
                self.assertEqual(out["status"], "unknown")
                self.assertEqual(out["source"], ui.WINDOWS_SOURCE)
                self.assertIsNone(out["age_seconds"])
                self.assertNotIn("secret", repr(out).lower())

    def test_whitespace_and_unicode_are_normalized(self):
        dialog = _win_dialog(
            title="  Café\tTimeline\r\n日本語  ",
            texts=["line\u00a0one\n  two", "\t\n"],
            buttons=["  OK\u2003Now  "],
        )
        out, _ = _win_read(_win_payload(windows=2, dialogs=[dialog]))
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["dialogs"], [_win_dialog("Café Timeline 日本語", ["line one two"], ["OK Now"])])

    def test_count_caps_truncate_after_dropping_blanks(self):
        texts = ["  "] * 5 + [f"t{i}" for i in range(ui.MAX_TEXTS)]
        buttons = ["\t"] * 3 + [f"b{i}" for i in range(ui.MAX_BUTTONS)]
        out, _ = _win_read(_win_payload(windows=2, dialogs=[_win_dialog("Fit", texts, buttons)]))
        self.assertFalse(out["dialogs"][0]["truncated"])

        texts.append("extra-text")
        buttons.append("extra-button")
        out, _ = _win_read(_win_payload(windows=2, dialogs=[_win_dialog("Over", texts, buttons)]))
        dialog = out["dialogs"][0]
        self.assertEqual(len(dialog["texts"]), ui.MAX_TEXTS)
        self.assertEqual(len(dialog["buttons"]), ui.MAX_BUTTONS)
        self.assertTrue(dialog["truncated"])

    def test_length_caps_truncate_and_mark_truncated(self):
        over = "é" * (ui.MAX_CHARS + 5)
        padded_exact = "  " + ("a " * (ui.MAX_CHARS // 2)).strip() + "  "
        out, _ = _win_read(_win_payload(windows=2, dialogs=[_win_dialog(padded_exact, [padded_exact], [padded_exact])]))
        self.assertFalse(out["dialogs"][0]["truncated"])

        for field in ("title", "texts", "buttons"):
            with self.subTest(field=field):
                dialog = _win_dialog("OK", ["ok"], ["OK"])
                dialog[field] = over if field == "title" else [over]
                out, _ = _win_read(_win_payload(windows=2, dialogs=[dialog]))
                got = out["dialogs"][0]
                value = got["title"] if field == "title" else got[field][0]
                self.assertEqual(len(value), ui.MAX_CHARS)
                self.assertTrue(value.endswith("…"))
                self.assertTrue(got["truncated"])

    def test_default_windows_runner_is_isolated_and_read_only(self):
        with mock.patch("src.utils.proc.safe_run", return_value=_done(_win_payload())) as safe_run:
            out = ui.read(lambda: {4242}, system="Windows")
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["source"], ui.WINDOWS_SOURCE)
        args, kwargs = safe_run.call_args
        cmd = args[0]
        self.assertEqual(cmd[:4], [sys.executable, "-I", "-B", "-S"])
        self.assertEqual(Path(cmd[4]).name, "resolve_ui_state_windows.py")
        self.assertEqual(cmd[5], "4242")
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["timeout"], ui.TIMEOUT_SECONDS)
        self.assertTrue(kwargs["capture_output"])
        self.assertTrue(kwargs["text"])

        worker_src = Path(ui.__file__).with_name("resolve_ui_state_windows.py").read_text(encoding="utf-8")
        for forbidden in (
            "SendInput", "PostMessage", "SendMessage", "keybd_event",
            "mouse_event", "SetForegroundWindow", "SetFocus", "DestroyWindow", "EndDialog",
        ):
            self.assertNotIn(forbidden, worker_src)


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
