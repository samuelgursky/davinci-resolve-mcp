"""What `davinci-resolve-cli` must refuse, stop at, or say it cannot tell.

Every test drives `cli.main` with a fake in place of the tool call or of Resolve.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import src.server as server
from src import cli
from src.utils import analysis_runs, destructive_hook, project_spec
from src.utils.tool_action_index import TOOL_ACTIONS


def _windows_pipe(data):
    """A piped stdin as Python opens it on Windows: text in the ANSI code page."""
    return io.TextIOWrapper(io.BytesIO(data), encoding="cp1252", errors="replace")


def _run(*argv, stdin=None):
    out = io.StringIO()
    patches = [contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO())]
    if stdin is not None:
        fake = _windows_pipe(stdin) if isinstance(stdin, bytes) else io.StringIO(stdin)
        patches.append(mock.patch("sys.stdin", fake))
    with contextlib.ExitStack() as stack:
        for patch in patches:
            stack.enter_context(patch)
        code = cli.main(list(argv))
    raw = out.getvalue().strip()
    return code, (json.loads(raw) if raw.startswith("{") else raw)


class _Calls:
    """Stands in for `_invoke_tool` and records what would have run."""

    def __init__(self, answers=None):
        self.made = []
        self.answers = answers or {}

    def __call__(self, spec, action, params, timeout=None):
        self.made.append((spec.name, action, dict(params)))
        answer = self.answers.get((spec.name, action), {"success": True})
        if callable(answer):
            answer = answer(params)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def names(self):
        return [f"{tool}.{action}" for tool, action, _ in self.made]


class _Case(unittest.TestCase):
    def run_cli(self, *argv, answers=None, stdin=None):
        calls = _Calls(answers)
        with mock.patch("src.cli._invoke_tool", side_effect=calls):
            code, payload = _run(*argv, "--json", stdin=stdin)
        return code, payload, calls

    def run_batch(self, steps, *flags, answers=None):
        return self.run_cli("batch", "--stdin", *flags, answers=answers, stdin=json.dumps(steps))


ARCHIVE = ("timeline_versioning", "archive_current")
ITEMS = {("timeline", "get_items_in_track"): {"items": [{"name": "a"}, {"name": "b"}]}}


class JsonInputEncodingTest(_Case):
    NAME = "R\u00e9union \u2014 \u6771\u4eac"
    PARAMS = {"frame": 0, "color": "Blue", "name": NAME}
    BOM = b"\xef\xbb\xbf"

    def _json(self, value):
        return json.dumps(value, ensure_ascii=False).encode("utf-8")

    def _sent_name(self, *argv, stdin=None):
        code, payload, calls = self.run_cli(*argv, stdin=stdin)
        self.assertEqual(code, cli.EXIT_OK, payload)
        return calls.made[-1][2]["name"]

    def test_batch_reads_stdin_as_utf8(self):
        steps = self._json([{"tool": "timeline_markers", "action": "add", "params": self.PARAMS}])
        for prefix in (b"", self.BOM):
            with self.subTest(bom=bool(prefix)):
                self.assertEqual(self._sent_name("batch", "--stdin", stdin=prefix + steps), self.NAME)

    def test_params_dash_reads_stdin_as_utf8(self):
        for prefix in (b"", self.BOM):
            with self.subTest(bom=bool(prefix)):
                name = self._sent_name("timeline_markers", "add", "--params", "-",
                                       stdin=prefix + self._json(self.PARAMS))
                self.assertEqual(name, self.NAME)

    def test_batch_file_may_start_with_a_bom(self):
        steps = self._json([{"tool": "timeline_markers", "action": "add", "params": self.PARAMS}])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "steps.json"
            path.write_bytes(self.BOM + steps)
            self.assertEqual(self._sent_name("batch", "--file", str(path)), self.NAME)

    def test_stdin_that_is_not_utf8_is_refused(self):
        steps = json.dumps([{"tool": "timeline_markers", "action": "add", "params": self.PARAMS}],
                           ensure_ascii=False)
        code, payload, calls = self.run_cli("batch", "--stdin", stdin=steps.encode("utf-16"))
        self.assertEqual(code, cli.EXIT_USAGE, payload)
        self.assertEqual(calls.made, [])


class SnapshotTest(_Case):
    FAILURES = (
        ({"success": False, "error": "DuplicateTimeline('A') failed"}, cli.EXIT_ERROR),
        ({"error": {"message": "x", "category": "not_connected"}}, cli.EXIT_NOT_CONNECTED),
        (TimeoutError("timed out"), cli.EXIT_TIMEOUT),
        (RuntimeError("gone"), cli.EXIT_ERROR),
    )

    def test_batch_runs_nothing_after_a_failed_snapshot(self):
        for answer, expected in self.FAILURES:
            for flags in (("--snapshot",), ("--snapshot", "--continue-on-error")):
                with self.subTest(answer=repr(answer), flags=flags):
                    code, payload, calls = self.run_batch(
                        [{"tool": "timeline", "action": "set_name", "params": {"name": "x"}}],
                        *flags, answers={ARCHIVE: answer})
                    self.assertEqual(calls.names(), ["timeline_versioning.archive_current"])
                    self.assertEqual(code, expected)
                    self.assertEqual(payload["error"]["executed"], 0)
                    self.assertIn("snapshot", payload["error"]["stopped"])

    def test_for_each_runs_nothing_after_a_failed_snapshot(self):
        for answer, expected in self.FAILURES:
            with self.subTest(answer=repr(answer)):
                code, payload, calls = self.run_cli(
                    "for-each", "reframe", "--snapshot", "--continue-on-error",
                    answers={**ITEMS, ARCHIVE: answer})
                self.assertNotIn("timeline_item_color.smart_reframe", calls.names())
                self.assertEqual(code, expected)
                self.assertIn("snapshot", payload["error"]["stopped"])

    def test_control_a_good_snapshot_is_followed_by_the_steps(self):
        code, payload, calls = self.run_batch([{"tool": "knowledge", "action": "topics"}], "--snapshot")
        self.assertEqual((code, calls.names()),
                         (0, ["timeline_versioning.archive_current", "knowledge.topics"]))
        self.assertEqual(payload["data"]["success_count"], 1)


class TargetSwitchTest(_Case):
    EDIT = {"tool": "timeline", "action": "set_name", "params": {"name": "x"}}
    FAIL = {"success": False, "error": "no"}

    def test_a_failed_project_switch_stops_the_run(self):
        for step in ({"tool": "project_manager", "action": "load", "params": {"name": "B"}},
                     {"tool": "project_manager", "action": "create", "params": {"name": "B"}},
                     {"tool": "project_manager_database", "action": "set_current", "params": {"db_info": {}}}):
            with self.subTest(step=step):
                code, payload, calls = self.run_batch(
                    [step, self.EDIT], "--continue-on-error",
                    answers={(step["tool"], step["action"]): self.FAIL})
                self.assertEqual(calls.names(), [f"{step['tool']}.{step['action']}"])
                self.assertEqual(code, cli.EXIT_ERROR)
                self.assertIn("project", payload["error"]["stopped"])

    def test_steps_after_a_failed_timeline_switch_wait_for_one_that_works(self):
        good = {"tool": "media_pool", "action": "create_timeline", "params": {"name": "B"}}
        code, payload, calls = self.run_batch(
            [{"tool": "timeline", "action": "set_current", "params": {"index": 9}},
             self.EDIT,
             {**self.EDIT, "params": {"name": "y", "timeline_id": "tl-2"}},
             good, self.EDIT],
            "--continue-on-error", answers={("timeline", "set_current"): self.FAIL})
        self.assertEqual(calls.names(), ["timeline.set_current", "timeline.set_name",
                                         "media_pool.create_timeline", "timeline.set_name"])
        self.assertEqual(calls.made[1][2]["timeline_id"], "tl-2")
        self.assertEqual([r["status"] for r in payload["error"]["results"]],
                         ["error", "skipped", "ok", "ok", "ok"])
        self.assertEqual(payload["error"]["executed"], 4)
        self.assertEqual(code, cli.EXIT_ERROR)

    def test_control_an_ordinary_failure_still_lets_the_rest_run(self):
        code, payload, calls = self.run_batch(
            [self.EDIT, {"tool": "knowledge", "action": "topics"}], "--continue-on-error",
            answers={("timeline", "set_name"): self.FAIL})
        self.assertEqual(calls.names(), ["timeline.set_name", "knowledge.topics"])
        self.assertEqual(payload["error"]["success_count"], 1)

    def test_every_action_that_moves_the_target_is_classified(self):
        # A new action named like a switch has to be listed as one, or here as not one.
        not_a_switch = {
            # Adds to the open project or only reads; what later steps act on stays.
            ("media_pool", "create_multicam_clip"), ("media_pool", "create_multicam_clips"),
            ("media_pool", "create_stereo_clip"), ("media_pool", "create_smart_bin"),
            ("media_pool", "import_media"), ("media_pool", "import_bounded_media"),
            ("media_pool", "import_folder"), ("media_pool", "safe_import_media"),
            ("media_pool", "safe_import_folder"), ("media_pool", "safe_import_sequence"),
            ("timeline", "create_compound_clip"), ("timeline", "create_fusion_clip"),
            ("timeline", "duplicate_clips"), ("timeline", "duplicate_range"),
            ("timeline", "import_into_timeline"),
            ("gallery", "create_still_album"), ("gallery", "create_power_grade_album"),
            # These add a project to the library; opening it takes a load.
            ("project_manager", "import_project"), ("project_manager", "safe_project_import"),
            ("project_manager", "restore"), ("project_manager", "safe_project_restore"),
            ("project_manager_cloud", "import_project"), ("project_manager_cloud", "restore"),
            # Creating a folder does not open it.
            ("project_manager_folders", "create"),
        }
        shape = re.compile(
            r"(safe_(project_)?)?(load|open|goto|set_current|create|import|restore|rollback|close|duplicate)(_|$)"
            r"|safe_set_current")
        found = {(tool, action) for tool, actions in TOOL_ACTIONS.items() for action in actions
                 if tool in {"project_manager", "project_manager_cloud", "project_manager_database",
                             "project_manager_folders", "media_pool", "timeline",
                             "timeline_versioning", "gallery"}
                 and shape.match(action)}
        self.assertEqual(found - set(cli._TARGET_SWITCHES) - not_a_switch, set())
        known = {(tool, action) for tool, actions in TOOL_ACTIONS.items() for action in actions}
        self.assertEqual(set(cli._TARGET_SWITCHES) - known, set())


class SpecApplyTest(unittest.TestCase):
    class _Executor:
        def __init__(self, project_ok):
            self.project_ok, self.writes = project_ok, []

        def live_state(self):
            return {"project": "Old", "projects": [], "settings": {}, "bins": [], "timelines": []}

        def ensure_project(self, name):
            return self.project_ok

        def ensure_bin(self, path):
            self.writes.append(path)
            return not path.endswith("Bad")

    SPEC = project_spec.spec_from_dict({"project": "New", "bins": ["Master/Bad", "Master/Good"]})

    def test_continue_on_error_never_edits_the_previous_project(self):
        executor = self._Executor(False)
        with self.assertRaises(project_spec.SpecError):
            project_spec.apply_spec(self.SPEC, executor, continue_on_error=True)
        self.assertEqual(executor.writes, [])

    def test_control_later_failures_still_accumulate(self):
        executor = self._Executor(True)
        result = project_spec.apply_spec(self.SPEC, executor, continue_on_error=True)
        self.assertEqual(executor.writes, ["Master/Bad", "Master/Good"])
        self.assertEqual(len(result["failures"]), 1)


class ConfirmFromCommandLineTest(unittest.TestCase):
    """A token printed by one run is spent by the next. Each run is its own process."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = tmp.name
        self.root = mock.MagicMock(name="resolve")
        self.pm = self.root.GetProjectManager.return_value
        self.proj = self.pm.GetCurrentProject.return_value
        self.proj.GetName.return_value = "Show"
        self.proj.GetUniqueId.return_value = "proj-a"
        self.pool = self.proj.GetMediaPool.return_value
        timeline = self.proj.GetCurrentTimeline.return_value
        timeline.GetUniqueId.return_value = "tl-1"
        timeline.GetName.return_value = "TL"
        other = mock.MagicMock(name="timeline 2")
        other.GetUniqueId.return_value = "tl-2"
        other.GetName.return_value = "TL 2"
        self.proj.GetTimelineCount.return_value = 2
        self.proj.GetTimelineByIndex.side_effect = lambda index: (timeline, other)[index - 1]

        def delete(timelines):
            self.proj.GetTimelineCount.return_value -= len(timelines)
            return True
        self.pool.DeleteTimelines.side_effect = delete
        self.required = True
        self.safe_mode = False

    def process(self, *argv, stdin=None):
        """One command in a process of its own: no token is held in memory from before."""
        analysis_runs._reset_for_test()
        server._CONFIRM_TOKENS.clear()
        with contextlib.ExitStack() as stack:
            for patch in (
                mock.patch.dict(os.environ, {"DAVINCI_RESOLVE_MCP_STATE_DIR": self.state}),
                mock.patch.object(server, "resolve", self.root),
                mock.patch.object(server, "get_resolve", return_value=self.root),
                mock.patch.object(server, "_check", return_value=(self.pm, self.proj, None)),
                mock.patch.object(server, "_confirm_token_required", side_effect=lambda: self.required),
                mock.patch.object(destructive_hook, "safe_mode_state",
                                  side_effect=lambda: (self.safe_mode, None)),
            ):
                stack.enter_context(patch)
            try:
                return _run(*argv, "--json", stdin=stdin)
            finally:
                server._CONFIRM_TOKENS.clear()

    DELETE = ("media_pool", "delete_timelines", "--timeline-ids", '["tl-1"]')

    def preview(self):
        code, payload = self.process(*self.DELETE)
        self.assertEqual(code, cli.EXIT_BLOCKED)
        self.pool.DeleteTimelines.assert_not_called()
        return payload

    def test_preview_then_confirm_in_a_second_process(self):
        token = self.preview()["error"]["confirm_token"]
        code, payload = self.process(*self.DELETE, "--confirm-token", token)
        self.assertEqual(code, cli.EXIT_OK, payload)
        self.pool.DeleteTimelines.assert_called_once()

    def test_the_suggested_command_is_the_whole_command(self):
        import shlex
        with mock.patch.object(cli.sys, "platform", "linux"):
            suggested = self.preview()["next_actions"][0]
        words = shlex.split(suggested)
        self.assertEqual(words[0], "davinci-resolve-cli")
        code, payload = self.process(*words[1:])
        self.assertEqual(code, cli.EXIT_OK, payload)
        self.pool.DeleteTimelines.assert_called_once()

    def test_a_token_works_once(self):
        token = self.preview()["error"]["confirm_token"]
        self.process(*self.DELETE, "--confirm-token", token)
        code, _ = self.process(*self.DELETE, "--confirm-token", token)
        self.assertEqual(code, cli.EXIT_BLOCKED)
        self.pool.DeleteTimelines.assert_called_once()

    def test_a_token_confirms_only_what_was_previewed(self):
        for change in (lambda: self.proj.GetUniqueId.configure_mock(return_value="proj-b"), None):
            token = self.preview()["error"]["confirm_token"]
            argv = self.DELETE
            if change:
                change()
            else:
                argv = ("media_pool", "delete_timelines", "--timeline-ids", '["tl-1", "tl-2"]')
            code, _ = self.process(*argv, "--confirm-token", token)
            self.assertEqual(code, cli.EXIT_BLOCKED)
            self.proj.GetUniqueId.return_value = "proj-a"
        self.pool.DeleteTimelines.assert_not_called()

    def test_an_expired_or_made_up_token_is_refused(self):
        token = self.preview()["error"]["confirm_token"]
        with mock.patch("src.utils.confirm_tokens.time.time", return_value=9e12):
            code, _ = self.process(*self.DELETE, "--confirm-token", token)
        self.assertEqual(code, cli.EXIT_BLOCKED)
        for made_up in ("../../x", "1234", ""):
            code, _ = self.process(*self.DELETE, f"--confirm-token={made_up}")
            self.assertEqual(code, cli.EXIT_BLOCKED, made_up)
        self.pool.DeleteTimelines.assert_not_called()

    def test_yes_does_not_confirm_a_gated_action(self):
        code, payload = self.process(*self.DELETE, "--yes")
        self.assertEqual(code, cli.EXIT_BLOCKED)
        self.assertIn("confirm_token", payload["error"])
        self.pool.DeleteTimelines.assert_not_called()

    def test_safe_mode_refuses_even_a_confirmed_action_and_keeps_the_token(self):
        token = self.preview()["error"]["confirm_token"]
        self.safe_mode = True
        code, payload = self.process(*self.DELETE, "--confirm-token", token)
        self.assertEqual(code, cli.EXIT_BLOCKED)
        self.assertEqual(payload["error"]["error"]["code"], "SAFE_MODE_BLOCKED")
        self.assertFalse([a for a in payload["next_actions"] if "--yes" in a])
        self.pool.DeleteTimelines.assert_not_called()
        self.safe_mode = False
        code, _ = self.process(*self.DELETE, "--confirm-token", token)
        self.assertEqual(code, cli.EXIT_OK)

    def test_control_with_the_operators_gate_off_no_token_is_needed(self):
        self.required = False
        code, _ = self.process(*self.DELETE)
        self.assertEqual(code, cli.EXIT_OK)
        self.pool.DeleteTimelines.assert_called_once()

    def test_a_batch_step_is_confirmed_by_its_own_token(self):
        step = {"tool": "media_pool", "action": "delete_timelines", "params": {"timeline_ids": ["tl-1"]}}
        code, payload = self.process("batch", "--stdin", stdin=json.dumps([step]))
        self.assertEqual(code, cli.EXIT_BLOCKED)
        self.pool.DeleteTimelines.assert_not_called()
        token = payload["error"]["results"][0]["error"]["confirm_token"]
        step["params"]["confirm_token"] = token
        code, _ = self.process("batch", "--stdin", stdin=json.dumps([step]))
        self.assertEqual(code, cli.EXIT_OK)
        self.pool.DeleteTimelines.assert_called_once()

    @unittest.skipIf(os.name == "nt", "POSIX file modes")
    def test_the_saved_token_is_private_and_not_stored_in_clear(self):
        token = self.preview()["error"]["confirm_token"]
        files = [p for p in Path(self.state).rglob("*") if p.is_file()]
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].stat().st_mode & 0o077, 0)
        self.assertNotIn(token, files[0].name + files[0].read_text(encoding="utf-8"))


class OptionTest(_Case):
    EDIT = ("timeline", "set_name", "--name", "x")

    def refused(self, *argv, answers=ITEMS, stdin=None):
        code, payload, calls = self.run_cli(*argv, answers=answers, stdin=stdin)
        self.assertEqual(code, cli.EXIT_USAGE, (argv, payload))
        self.assertEqual([n for n in calls.names() if n != "timeline.get_items_in_track"], [], argv)
        return payload

    def test_unknown_and_misplaced_options_on_an_action_run_nothing(self):
        for extra in (("--snapshot",), ("--continue-on-error",), ("--dryrun",), ("--dry-rnu",),
                      ("--trak-index", "2"), ("--yes=true",), ("--from-item", "1"),
                      ("--params", '{"trak_index": 2}'), ("--params", '{"snapshot": true}')):
            with self.subTest(extra=extra):
                self.refused(*self.EDIT, *extra)

    def test_an_option_never_swallows_the_next_option(self):
        for flag in ("--pick", "--fields", "--limit", "--timeout", "--params"):
            with self.subTest(flag=flag):
                self.refused(*self.EDIT, flag, "--dry-run")
        self.refused("timeline", "set_name", "--name", "--dry-run")

    def test_commands_refuse_options_they_do_not_have(self):
        for argv in (("tools", "--frob"), ("inspect", "--frob"), ("capabilities", "--frob"),
                     ("doctor", "--frob"), ("openapi", "--output", "x"), ("search", "a", "--frob"),
                     ("search", "a", "--limit", "x"), ("ai-status", "--interval", "x"),
                     ("batch", "--timeout", "x"), ("batch", "--file"),
                     ("for-each", "reframe", "--track-index", "x")):
            with self.subTest(argv=argv):
                self.refused(*argv, stdin="[]")

    def test_for_each_refuses_what_it_would_have_dropped(self):
        for extra in (("--fields", "a"), ("--limit", "2"), ("--pick", "a"), ("--if-not-exists",),
                      ("--item-index", "3"), ("--timeline-item-id", "u"), ("--yes",),
                      ("--params", '{"track_index": 4}'), ("--trak-type", "audio")):
            with self.subTest(extra=extra):
                self.refused("for-each", "reframe", *extra)

    def test_for_each_takes_only_actions_on_one_item(self):
        for target in (("timeline", "delete_track"), ("timeline_item_color", "bulk_match_to_hero"),
                       ("graph", "reset_all_grades"), ("media_pool", "create_timeline")):
            with self.subTest(target=target):
                self.refused("for-each", *target)

    def test_batch_refuses_what_it_would_have_dropped(self):
        step = {"tool": "timeline_item_color", "action": "smart_reframe"}
        for extra in ({"track_index": 2}, {"dry_run": True}, {"param": {}}, {"confirm_token": "t"},
                      {"params": {"trak_index": 2}}, {"params": {"snapshot": True}}):
            with self.subTest(extra=extra):
                self.refused("batch", "--stdin", stdin=json.dumps([{**step, **extra}]))

    def test_batch_yes_is_refused_because_it_would_confirm_every_step(self):
        payload = self.refused("batch", "--stdin", "--yes", stdin=json.dumps(
            [{"tool": "media_analysis", "action": "publish_clip_metadata"}]))
        self.assertIn("confirm", str(payload["error"]))

    def test_control_the_documented_batch_and_for_each_examples_still_run(self):
        code, _, calls = self.run_batch([
            {"tool": "media_pool", "action": "create_timeline", "params": {"name": "Reel_01"}},
            {"tool": "timeline_item_color", "action": "smart_reframe",
             "params": {"track_index": 1, "item_index": 0}, "comment": "first clip"},
        ], "--snapshot")
        self.assertEqual((code, len(calls.made)), (0, 3))
        code, payload, calls = self.run_cli(
            "for-each", "timeline_item_color", "smart_reframe", "--track-type", "video",
            "--track-index", "1", "--from-item", "0", "--to-item", "4", "--snapshot", "--dry-run",
            answers=ITEMS)
        self.assertEqual((code, payload["data"]["matched_count"]), (0, 2))
        self.assertEqual(calls.names(), ["timeline.get_items_in_track"])

    def test_control_parameters_the_docs_leave_out_still_reach_the_action(self):
        code, _, calls = self.run_cli("reframe", "--track-index", "2", "--timeline-item-id", "u-1")
        self.assertEqual(code, 0)
        self.assertEqual(calls.made[0][2], {"track_index": 2, "timeline_item_id": "u-1"})

    def test_for_each_accepts_every_action_that_resolves_one_item(self):
        # The exclusion list is checked against the handlers: an action that
        # never looks up a timeline item must be on it.
        class Reached(Exception):
            pass

        offenders = []
        registry = cli.build_registry()
        fake = mock.MagicMock()
        for tool in cli._ITEM_TOOLS:
            for name, spec in registry[tool].actions.items():
                if (tool, name) in cli._NOT_ITEM_ACTIONS:
                    continue
                params = {alt: "1" for p in spec.required for alt in cli._expand_alternatives(p)}
                with mock.patch.object(server, "_get_item", side_effect=Reached), \
                        mock.patch.object(server, "get_resolve", return_value=fake), \
                        mock.patch.object(destructive_hook, "is_destructive", return_value=False):
                    try:
                        getattr(server, tool)(name, params)
                    except Reached:
                        continue
                    except Exception:  # reported below: it did not reach the lookup either
                        pass
                offenders.append(f"{tool}.{name}")
        self.assertEqual(offenders, [])


class FlagValueTest(_Case):
    def params(self, *argv):
        code, payload, calls = self.run_cli(*argv)
        self.assertEqual(code, 0, payload)
        return calls.made[0][2]

    def test_names_ids_and_text_stay_exactly_as_typed(self):
        for typed in ("001", "12", "1.10", "true", "null", "[1]"):
            self.assertEqual(self.params("media_pool", "create_timeline", "--name", typed)["name"], typed)
            self.assertEqual(self.params("timeline", "set_name", f"--name={typed}")["name"], typed)
        self.assertEqual(self.params("reframe", "--timeline-item-id", "42")["timeline_item_id"], "42")

    def test_control_numbers_lists_and_flags_are_still_converted(self):
        params = self.params("timeline_item_markers", "add", "--frame-id", "12", "--duration", "1.5",
                             "--color", "Blue", "--track-index", "2")
        self.assertEqual(params, {"frame_id": 12, "duration": 1.5, "color": "Blue", "track_index": 2})
        self.assertEqual(self.params("media_pool", "delete_clips", "--clip-ids", '["a"]')["clip_ids"], ["a"])
        switch = self.params("project_manager", "safe_project_create", "--name", "x", "--allow-non-mcp-name",
                             "--require-temp-path", "false")
        self.assertEqual((switch["allow_non_mcp_name"], switch["require_temp_path"]), (True, False))

    def test_fields_selects_what_is_written_where_the_action_takes_fields(self):
        params = self.params("media_analysis", "publish_clip_metadata", "--fields", "Description,Keywords")
        self.assertEqual(params["fields"], ["Description", "Keywords"])


class HelpTest(unittest.TestCase):
    def test_help_anywhere_runs_nothing(self):
        commands = (
            (), ("doctor",), ("tools",), ("inspect",), ("capabilities",), ("openapi", "--out", "x.json"),
            ("search", "a"), ("status",), ("reframe", "--name"), ("timeline",), ("timeline", "set_name", "--name", "x"),
            ("timeline", "set_name", "--name"), ("batch", "--stdin"), ("batch", "--snapshot", "--file", "nope"),
            ("for-each", "reframe"), ("for-each", "timeline_item", "set_name", "--name", "x"),
            ("ai-status", "--watch"), ("api", "methods", "resolve"), ("--json",), ("--version",),
        )
        for word in ("-h", "--help"):
            for command in commands:
                for argv in ((*command, word), (*command, word, "--json"), (word, *command)):
                    with self.subTest(argv=argv), \
                            mock.patch.object(server, "get_resolve", side_effect=AssertionError("connected")), \
                            mock.patch.object(server, "_launch_resolve", side_effect=AssertionError("launched")), \
                            mock.patch("src.cli._invoke_tool", side_effect=AssertionError("ran")), \
                            mock.patch("src.cli._cmd_doctor", side_effect=AssertionError("ran")):
                        code, payload = _run(*argv)
                        self.assertEqual(code, cli.EXIT_OK, payload)
                        self.assertTrue(payload)
                        self.assertFalse(Path("x.json").exists())

    def test_describe_on_for_each_runs_nothing(self):
        calls = _Calls(ITEMS)
        with mock.patch("src.cli._invoke_tool", side_effect=calls):
            code, payload = _run("for-each", "reframe", "--describe", "--json")
        self.assertEqual((code, calls.made), (cli.EXIT_OK, []))
        self.assertEqual(payload["data"]["action"], "smart_reframe")

    def test_control_help_text_passed_as_a_value_is_not_a_help_request(self):
        calls = _Calls()
        with mock.patch("src.cli._invoke_tool", side_effect=calls):
            code, _ = _run("timeline", "set_name", "--name=--help", "--json")
        self.assertEqual((code, calls.made), (0, [("timeline", "set_name", {"name": "--help"})]))


class ExitCodeTest(_Case):
    EDIT = ("timeline", "set_name", "--name", "x")

    def test_exit_codes(self):
        pure = {"operation": "timeline.set_name", "execution_id": "e", "verification": {}}
        for answer, expected in (
            ({"success": True}, cli.EXIT_OK),
            ({"success": True, "finished": True}, cli.EXIT_OK),
            # Resolve has started a job and is still working: the call did what it does.
            ({"success": True, "finished": False}, cli.EXIT_OK),
            # Refused: nothing ran.
            ({"success": False, "confirm_token": "t", "error": {"category": "pending_user_decision"}}, cli.EXIT_BLOCKED),
            ({"error": {"code": "SAFE_MODE_BLOCKED", "category": "destructive_blocked"}}, cli.EXIT_BLOCKED),
            ({"error": {"code": "PROJECT_CHANGED", "category": "busy",
                        "state": {"stage": "confirm_token validation"}}}, cli.EXIT_BLOCKED),
            ({"success": True, "dry_run": True, "confirmation_required": True}, cli.EXIT_BLOCKED),
            ({"error": {"code": "DRY_RUN_UNAVAILABLE", "category": "dry_run_unavailable"}}, cli.EXIT_USAGE),
            ({"error": {"code": "X", "category": "invalid_input"}}, cli.EXIT_USAGE),
            # Failed.
            ({"success": False, "error": "boom"}, cli.EXIT_ERROR),
            (RuntimeError("boom"), cli.EXIT_ERROR),
            # Cannot tell.
            ({"success": None}, cli.EXIT_UNKNOWN),
            ({"error": {"code": "TIMELINE_CHANGED", "category": "busy", "state": {"stage": "append"}}}, cli.EXIT_UNKNOWN),
            ({"success": True, "finished": None, "warning": "its status could not be read"}, cli.EXIT_UNKNOWN),
            (TimeoutError("late"), cli.EXIT_TIMEOUT),
            ({"error": {"category": "timeout"}}, cli.EXIT_TIMEOUT),
            # The same answers when the operator asked for the bare envelope.
            ({**pure, "status": "success", "result": {"success": True}}, cli.EXIT_OK),
            ({**pure, "status": "failed", "result": {"success": False, "error": "no"}}, cli.EXIT_ERROR),
            ({**pure, "status": "blocked", "result": {"confirm_token": "t", "error": {"code": "C"}}}, cli.EXIT_BLOCKED),
        ):
            with self.subTest(answer=repr(answer)):
                code, payload, _ = self.run_cli(*self.EDIT, answers={("timeline", "set_name"): answer})
                self.assertEqual(code, expected)
                self.assertEqual(payload["status"], "ok" if expected == 0 else "error")

    def test_a_timeout_says_the_outcome_is_not_known(self):
        _, payload, _ = self.run_cli(*self.EDIT, answers={("timeline", "set_name"): TimeoutError("late")})
        self.assertIn("may have", payload["error"])

    def test_the_codes_are_documented(self):
        guide = (Path(cli.__file__).parent.parent / "docs" / "guides" / "cli-agent-guide.md").read_text(encoding="utf-8")
        for name, value in vars(cli).items():
            if name.startswith("EXIT_"):
                self.assertRegex(guide, rf"\| `{value}` \|", name)
                self.assertRegex(cli._root_help(), rf"(?m)^  {value} +\S", name)

    def test_an_unexpected_error_is_json_and_not_a_traceback(self):
        with mock.patch("src.cli._collect_live_handles", side_effect=RuntimeError("gone")):
            code, payload, _ = self.run_cli("capabilities")
        self.assertEqual(code, cli.EXIT_ERROR)
        self.assertIn("gone", str(payload["error"]))
        # A for-each step that fails validation.
        code, payload, _ = self.run_cli("for-each", "timeline_item", "set_name", answers=ITEMS)
        self.assertEqual(code, cli.EXIT_USAGE)
        self.assertIn("name", str(payload["error"]))

    def test_a_bad_pick_does_not_hide_an_edit_that_was_made(self):
        code, payload, _ = self.run_cli(*self.EDIT, "--pick", "nope.x",
                                        answers={("timeline", "set_name"): {"success": True, "id": 7}})
        self.assertEqual(code, cli.EXIT_OK)
        self.assertEqual(payload["data"], {"success": True, "id": 7})
        self.assertIn("--pick", payload["warnings"][0])

    def test_output_that_the_console_cannot_encode_is_escaped(self):
        raw = io.BytesIO()
        console = io.TextIOWrapper(raw, encoding="cp1252")
        with mock.patch("sys.stdout", console):
            code = cli._emit(cli._envelope(ok=True, data={"name": "日本"}), json_mode=True, exit_code=0)
            console.flush()
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(raw.getvalue().decode("cp1252"))["data"]["name"], "日本")


class DryRunTest(_Case):
    def test_commit_vision_previews_itself(self):
        code, _, calls = self.run_cli(
            "media_analysis", "commit_vision", "--clip-id", "c", "--visual", "{}", "--dry-run")
        self.assertEqual((code, calls.made[0][2]["dry_run"]), (0, True))

    def test_control_a_native_dry_run_still_reaches_the_action(self):
        _, _, calls = self.run_cli("media_pool", "organize_clips", "--clip-ids", '["a"]',
                                     "--target-path", "Master/A", "--dry-run")
        self.assertIs(calls.made[0][2]["dry_run"], True)
        code, _, calls = self.run_cli("timeline_markers", "add", "--frame", "1", "--dry-run")
        self.assertEqual((code, calls.made[0][2]["dry_run"]), (0, True))


class SignatureTest(unittest.TestCase):
    def test_every_documented_parameter_is_a_name(self):
        offenders = [
            f"{tool}.{name}: {param!r}"
            for tool, spec in cli.build_registry().items() for name, action in spec.actions.items()
            for p in action.required + action.optional for param in cli._expand_alternatives(p)
            if not param.isidentifier()
        ]
        self.assertEqual(offenders, [])

    def test_nested_objects_are_one_parameter(self):
        required, optional = cli._parse_action_params("source={scope, ...}, target={scope, ...}, include_flags?=True, a?/b?, c? d?")
        self.assertEqual(required, ("source", "target"))
        self.assertEqual(optional, ("include_flags", "a|b", "c", "d"))


class IfNotExistsTest(_Case):
    CREATE = ("media_pool", "create_timeline", "--name", "Reel", "--if-not-exists")

    def test_nothing_is_created_when_the_list_cannot_be_read(self):
        for answer in ({"error": {"category": "not_connected"}}, {"success": False, "error": "x"},
                       {"success": True}, RuntimeError("gone")):
            with self.subTest(answer=repr(answer)):
                code, _, calls = self.run_cli(*self.CREATE, answers={("timeline", "list"): answer})
                self.assertNotEqual(code, 0)
                self.assertEqual(calls.names(), ["timeline.list"])

    def test_refused_where_it_could_not_work(self):
        for argv in (("timeline", "set_name", "--name", "x"), ("gallery", "create_still_album")):
            code, _, calls = self.run_cli(*argv, "--if-not-exists")
            self.assertEqual((code, calls.made), (cli.EXIT_USAGE, []))

    def test_control_a_missing_name_is_created(self):
        code, _, calls = self.run_cli(*self.CREATE, answers={("timeline", "list"): {"timelines": [{"name": "A"}]}})
        self.assertEqual((code, calls.names()), (0, ["timeline.list", "media_pool.create_timeline"]))


class OpenApiOutTest(unittest.TestCase):
    def test_an_existing_file_that_is_not_an_export_is_left_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            clip = Path(tmp) / "A001.mov"
            clip.write_bytes(b"\x00\xffmedia")
            code, _ = _run("openapi", "--out", str(clip), "--json")
            self.assertEqual(code, cli.EXIT_USAGE)
            self.assertEqual(clip.read_bytes(), b"\x00\xffmedia")
            out = Path(tmp) / "openapi.json"
            for _again in range(2):  # control: an export can be refreshed
                code, _ = _run("openapi", f"--out={out}", "--json")
                self.assertEqual(code, cli.EXIT_OK)


class AiStatusTest(unittest.TestCase):
    def watch(self, *answers):
        answers = list(answers)

        class Project:
            def GetSmartReframeStatus(self):
                answer = answers.pop(0) if len(answers) > 1 else answers[0]
                if isinstance(answer, Exception):
                    raise answer
                return answer

        with mock.patch("src.cli._resolve_live_api_object", return_value=(Project(), None)), \
                mock.patch("src.cli.time.sleep"):
            return _run("ai-status", "--job", "reframe", "--watch", "--json")

    def test_a_status_that_stops_answering_is_not_the_end_of_the_job(self):
        for lost in (None, RuntimeError("gone")):
            code, payload = self.watch({"JobStatus": "Analyzing"}, lost)
            self.assertEqual(code, cli.EXIT_UNKNOWN, payload)

    def test_control_one_missed_answer_is_tolerated(self):
        code, _ = self.watch({"JobStatus": "Analyzing"}, None, {"JobStatus": "Complete"})
        self.assertEqual(code, cli.EXIT_OK)


class ApiMethodsTest(unittest.TestCase):
    def test_a_bridge_object_lists_resolves_methods_and_not_its_own(self):
        from src.utils.resolve_bridge_client import BridgeProxy

        transport = mock.MagicMock(method_cache={})
        transport.request.return_value = {"methods": ["GetName", "SaveProject"]}
        with mock.patch("src.cli._resolve_live_api_object", return_value=(BridgeProxy(transport, "h1"), None)):
            code, payload = _run("api", "methods", "project", "--json")
        self.assertEqual((code, payload["data"]["methods"]), (0, ["GetName", "SaveProject"]))


if __name__ == "__main__":
    unittest.main()
