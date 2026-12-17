"""Bringing Resolve forward and sending it a key reach the one running Resolve, by process id."""
import subprocess
import unittest
from unittest import mock

from src.utils import resolve_focus


def _done(stdout="", code=0, stderr=""):
    return subprocess.CompletedProcess([], code, stdout, stderr)


class TestTargetPid(unittest.TestCase):
    def test_one_resolve_is_the_target(self):
        self.assertEqual(resolve_focus.target_pid(lambda: {4242}), (4242, None))

    def test_none_several_or_unknown_give_no_target(self):
        for pids in (set(), {1, 2}, None):
            pid, why = resolve_focus.target_pid(lambda: pids)
            self.assertIsNone(pid)
            self.assertTrue(why)


class TestActivate(unittest.TestCase):
    def test_activation_names_the_process_not_the_application(self):
        run = mock.Mock(return_value=_done())
        out = resolve_focus.activate(lambda: {4242}, run)
        self.assertTrue(out["activated"])
        script = run.call_args.args[0]
        self.assertIn("unix id is 4242", script)
        self.assertNotIn('application "DaVinci Resolve"', script)

    def test_two_resolves_activate_neither(self):
        run = mock.Mock()
        out = resolve_focus.activate(lambda: {1, 2}, run)
        self.assertFalse(out["activated"])
        run.assert_not_called()

    def test_a_failed_osascript_is_said_so(self):
        out = resolve_focus.activate(lambda: {7}, mock.Mock(return_value=_done(code=1, stderr="not allowed")))
        self.assertFalse(out["activated"])
        self.assertEqual(out["error"], "not allowed")


class TestGoToMarkIn(unittest.TestCase):
    def test_the_key_is_sent_only_from_a_script_that_checks_focus_first(self):
        script = resolve_focus.key_script(4242)
        self.assertLess(script.index("frontmost of p is false"), script.index("key code 34"))
        self.assertIn("unix id is 4242", script)

    def test_the_same_script_checks_the_focused_control_and_a_modal_before_the_key(self):
        script = resolve_focus.key_script(4242)
        key = script.index("key code 34")
        self.assertLess(script.index('"AXFocusedUIElement"'), key)
        self.assertLess(script.index('"AXModal"'), key)
        for role in resolve_focus.TEXT_ROLES:
            self.assertIn(f'"{role}"', script[:key])
        # An unreadable focused control refuses; it does not fall through to the key.
        self.assertIn(f'return "{resolve_focus.FOCUS_UNKNOWN}"', script[:key])

    def test_a_modal_whose_title_cannot_be_read_still_refuses(self):
        script = resolve_focus.key_script(4242)
        modal_return = script.index(f'return "{resolve_focus.MODAL}"')
        # The title read is guarded on its own, inside the branch that returns.
        self.assertLess(script.index("if m then"), script.index("name of w"))
        self.assertLess(script.index("name of w"), modal_return)
        self.assertLess(modal_return, script.index("key code 34"))

    def test_not_sent_when_focus_is_in_a_text_entry(self):
        out = resolve_focus.go_to_mark_in(lambda: {4242}, mock.Mock(return_value=_done("text_focus\tAXTextField\n")))
        self.assertFalse(out["sent"])
        self.assertEqual(out["focus_role"], "AXTextField")
        self.assertIn("text entry", out["error"])

    def test_not_sent_when_a_dialog_has_focus(self):
        out = resolve_focus.go_to_mark_in(
            lambda: {4242}, mock.Mock(return_value=_done("modal\tNew Timeline Properties\n")))
        self.assertFalse(out["sent"])
        self.assertEqual(out["modal_window"], "New Timeline Properties")
        self.assertIn("dialog", out["error"])

    def test_not_sent_when_focus_cannot_be_read(self):
        out = resolve_focus.go_to_mark_in(lambda: {4242}, mock.Mock(return_value=_done("focus_unknown\n")))
        self.assertFalse(out["sent"])
        self.assertIn("could not be read", out["error"])

    def test_sent_when_resolve_is_in_front(self):
        out = resolve_focus.go_to_mark_in(lambda: {4242}, mock.Mock(return_value=_done("sent\n")))
        self.assertTrue(out["sent"])
        self.assertIsNone(out["error"])

    def test_not_sent_when_another_app_is_in_front(self):
        out = resolve_focus.go_to_mark_in(lambda: {4242}, mock.Mock(return_value=_done("not_front\n")))
        self.assertFalse(out["sent"])
        self.assertIn("not in front", out["error"])

    def test_not_sent_with_two_resolves(self):
        run = mock.Mock()
        out = resolve_focus.go_to_mark_in(lambda: {1, 2}, run)
        self.assertFalse(out["sent"])
        run.assert_not_called()

    def test_an_unexpected_answer_is_not_taken_as_sent(self):
        out = resolve_focus.go_to_mark_in(lambda: {4242}, mock.Mock(return_value=_done("")))
        self.assertFalse(out["sent"])


class TestServerUsesIt(unittest.TestCase):
    def test_on_macos_the_server_never_addresses_resolve_by_name(self):
        from src import server

        calls = []

        def fake_run(argv, **kw):
            calls.append(argv)
            return _done("sent\n")

        with mock.patch.object(server.sys, "platform", "darwin"), \
                mock.patch.object(resolve_focus.resolve_runtime, "running_pids", return_value={4242}), \
                mock.patch.object(resolve_focus.subprocess, "run", side_effect=fake_run):
            self.assertTrue(server._activate_resolve_window()["activated"])
            self.assertTrue(server._send_resolve_keystroke_go_to_mark_in()["sent"])
        self.assertEqual(len(calls), 2)
        for argv in calls:
            self.assertNotIn('application "DaVinci Resolve"', argv[-1])
            self.assertIn("unix id is 4242", argv[-1])


if __name__ == "__main__":
    unittest.main()
