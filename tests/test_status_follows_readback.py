"""The reported status, the operation log and the execution trace follow the readback.

A call whose readback disagrees was reported as `status: success` in the same
envelope that said `verification: failed`, and the log and the trace repeated it.
A readback that could not be made is a different thing: the call is not failed
for it, and nothing says it was verified.
"""

from __future__ import annotations

import ast
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src.utils import execution_trace as trace
from src.utils import operation_log, operation_result
from src.utils.execution_lifecycle import (
    CONFIRM_GATED_ACTIONS,
    DriftDetectionHook,
    LifecyclePipeline,
    ReadbackVerificationHook,
    RiskClassificationHook,
    ToolCallContext,
    classify_operation_risk,
    inspect_operation,
)
from src.utils.operation_result import build_operation_envelope, extract_verification, normalize_status


class StatusFollowsReadbackTest(unittest.TestCase):
    WRONG = (
        {"success": True, "readback": {"missing": ["clip"]}},
        {"success": True, "verified": False, "contradiction": True},
        {"success": True, "verification": {"status": "failed"}},
        {"success": True, "verification": {"verified": False, "contradiction": True}},
    )

    def test_a_wrong_readback_is_a_failure(self):
        for raw in self.WRONG:
            with self.subTest(raw=raw):
                self.assertEqual(normalize_status(raw), "failed")

    def test_a_bare_verified_false_is_not_a_success(self):
        self.assertEqual(normalize_status({"success": True, "verified": False}), "partial")

    def test_a_bulk_call_in_which_every_item_failed_is_a_failure(self):
        self.assertEqual(normalize_status({"succeeded": 0, "failed": 3}), "failed")

    def test_an_unreadable_result_is_neither_failed_nor_verified(self):
        for raw in (
            {"success": True},
            {"success": True, "verified": None},
            {"success": True, "verified": False, "verdict": "unverified"},
            {"success": True, "verification": {"verified": False, "contradiction": False}, "warning": "unreadable"},
        ):
            with self.subTest(raw=raw):
                self.assertEqual(normalize_status(raw), "success")
                self.assertEqual(extract_verification(raw)["status"], "unverified")

    def test_a_confirmed_result_stays_a_success(self):
        for raw in ({"success": True, "verified": True}, {"success": True, "readback": {"missing": []}},
                    {"succeeded": 2, "failed": 0}):
            with self.subTest(raw=raw):
                self.assertEqual(normalize_status(raw), "success")

    def test_no_envelope_says_success_next_to_a_failed_verification(self):
        for raw in (*self.WRONG, {"success": True, "verified": False}):
            env = build_operation_envelope("timeline", "x", {}, raw)["_operation"]
            with self.subTest(raw=raw):
                self.assertNotEqual(env["verification"]["status"], "passed")
                self.assertNotEqual(env["status"], "success")


class OperationLogTest(unittest.TestCase):
    RISK = {"level": "high", "recognised": True}

    def _record(self, raw, mode):
        result = build_operation_envelope("timeline", "ripple_insert", {}, raw, mode=mode)
        return operation_log.build_record(tool_name="timeline", action="ripple_insert", params={},
                                          result=result, risk=self.RISK)

    def test_a_wrong_readback_is_logged_as_failed_in_every_mode(self):
        for mode in ("dual", "pure", "legacy"):
            with self.subTest(mode=mode):
                self.assertEqual(self._record({"success": True, "readback": {"missing": [1]}}, mode)["status"],
                                 "failed")

    def test_a_tools_own_status_is_not_read_as_the_envelope(self):
        raw = {"success": True, "status": "Transcribed", "operation": "its own"}
        self.assertEqual(self._record(raw, "legacy")["status"], "success")

    def test_a_blocked_call_and_a_dry_run_read_the_same_in_every_mode(self):
        blocked = {"success": False, "status": "blocked_by_security_policy", "operation_id": "op_1",
                   "error": {"category": "destructive_blocked"}}
        for mode in ("dual", "pure", "legacy"):
            with self.subTest(mode=mode):
                record = self._record(blocked, mode)
                self.assertEqual((record["status"], record["operation_id"]), ("blocked", "op_1"))
                self.assertTrue(self._record({"success": True, "dry_run": True}, mode)["dry_run"])

    def _logged(self, path):
        ctx = ToolCallContext("timeline", "delete_track", {})
        pipeline = LifecyclePipeline()
        pipeline.run_before(ctx)
        result = build_operation_envelope("timeline", "delete_track", {}, {"success": True}, mode="dual")
        with mock.patch.object(operation_log, "operation_log_path", lambda: path):
            pipeline.run_after(ctx, result, 1)
        return result["_operation"]["lifecycle"]["operation_log"]["logged"]

    def test_logged_is_false_when_the_append_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIs(self._logged(tmp), False)  # a folder cannot be appended to
            self.assertIs(self._logged(os.path.join(tmp, "log.jsonl")), True)


class ExecutionTraceTest(unittest.TestCase):
    def setUp(self):
        trace.clear_executions()
        self.addCleanup(trace.clear_executions)
        patch = mock.patch.object(trace, "_persist_trace_event")
        patch.start()
        self.addCleanup(patch.stop)

    def _run(self, *verifications, **end):
        exec_id = trace.begin_execution("r")["execution_id"]
        for status in verifications:
            trace.record_step("timeline", "x", {}, {}, 1, status="success", verification={"status": status})
        return trace.end_execution(exec_id, **end)["status"]

    def test_a_run_with_a_failed_check_did_not_succeed(self):
        self.assertEqual(self._run("passed", "failed"), "failed")
        self.assertEqual(self._run("partial"), "partial")
        self.assertEqual(self._run(verification={"status": "failed"}), "failed")

    def test_a_caller_cannot_declare_a_failed_check_a_success(self):
        self.assertEqual(self._run("failed", status="success"), "failed")
        self.assertEqual(self._run("passed", status="abandoned"), "abandoned")

    def test_passed_and_unchecked_runs_still_succeed(self):
        self.assertEqual(self._run("passed"), "success")
        self.assertEqual(self._run("unverified"), "success")

    def test_a_single_call_is_finished_when_it_returns(self):
        out = trace.record_step("timeline", "x", {}, {}, 5, execution_id="exec_single", status="partial")
        self.assertEqual((out["status"], out["is_active"]), ("partial", False))
        self.assertIsNotNone(out["ended_at"])

    def test_calls_sharing_an_id_nobody_began_keep_the_worst_status(self):
        trace.record_step("timeline", "x", {}, {}, 5, execution_id="exec_shared", status="failed")
        out = trace.record_step("timeline", "y", {}, {}, 5, execution_id="exec_shared", status="success")
        self.assertEqual((out["status"], out["is_active"], len(out["steps"])), ("failed", False, 2))

    def test_a_begun_execution_stays_running_between_steps(self):
        exec_id = trace.begin_execution("r")["execution_id"]
        out = trace.record_step("timeline", "x", {}, {}, 5, execution_id=exec_id, status="success")
        self.assertEqual((out["status"], out["is_active"]), ("running", True))


class LifecycleReadbackHookTest(unittest.TestCase):
    def _hook(self, raw):
        return ReadbackVerificationHook().after_tool_call(ToolCallContext("timeline", "x"), raw, 1)

    def test_a_passed_status_is_verified(self):
        self.assertTrue(self._hook({"verification": {"status": "passed"}})["verified"])
        self.assertTrue(self._hook({"verification": {"verified": True}})["verified"])
        self.assertFalse(self._hook({"verification": {"status": "failed"}})["verified"])

    def _notice(self, raw):
        ctx = ToolCallContext("timeline", "bulk_set_item_properties")
        ctx.risk.destructive = True
        return ReadbackVerificationHook().after_tool_call(ctx, raw, 1).get("notice")

    def test_the_notice_agrees_with_the_answer(self):
        self.assertIsNone(self._notice({"success": True, "verified": True}))
        self.assertIn("without readback verification", self._notice({"success": True}))
        self.assertIn("No such call.", self._notice(
            {"success": True, "verified": None, "unverified": "No such call."}))
        rows = {"success": True, "results": [{"properties": {"Pan": {"success": True, "verified": True}}}]}
        self.assertNotIn("without readback", self._notice(rows))
        self.assertIn("part", self._notice(rows))

    def test_nothing_completed_when_the_answer_is_a_failure(self):
        for raw in ({"success": False}, {"error": {"message": "no"}}):
            self.assertIsNone(self._notice(raw))


class ConfirmationRequiredTest(unittest.TestCase):
    """`inspect_operation` says a confirm token is needed exactly where one is asked for."""

    def _asks(self, tool, action, **params):
        return inspect_operation(tool, action, params)["confirmation_required"]

    def test_a_high_risk_action_without_a_gate_says_so(self):
        for tool, action in (("timeline", "move_clips"), ("project_manager", "delete"),
                             ("render", "delete_all_jobs"), ("graph", "set_lut")):
            with self.subTest(action=f"{tool}.{action}"):
                self.assertIn(inspect_operation(tool, action)["risk"]["level"], ("high", "critical"))
                self.assertFalse(self._asks(tool, action))

    def test_gated_actions_say_so_whatever_their_risk(self):
        for tool, action in CONFIRM_GATED_ACTIONS:
            with self.subTest(action=f"{tool}.{action}"):
                self.assertTrue(self._asks(tool, action, execute=True))

    def test_gates_that_depend_on_the_params(self):
        self.assertTrue(self._asks("timeline", "delete_clips", ripple=True))
        self.assertFalse(self._asks("timeline", "delete_clips"))
        self.assertTrue(self._asks("resolve_control", "quit", discard_untitled=True))
        self.assertFalse(self._asks("resolve_control", "quit"))
        self.assertTrue(self._asks("script_plugin", "probe_dctl_lifecycle", install=True))
        self.assertFalse(self._asks("script_plugin", "probe_dctl_lifecycle"))
        self.assertTrue(self._asks("render", "quick_export", params={"EnableUpload": True}))
        self.assertFalse(self._asks("render", "quick_export"))
        self.assertFalse(self._asks("timeline_item_color", "propose_grade"))

    def test_the_table_is_the_servers_gates(self):
        import src.server as server

        installs = {("dctl", "install"), ("fuse_plugin", "install"), ("script_plugin", "install"),
                    ("script_plugin", "safe_install_extension")}
        self.assertEqual(set(CONFIRM_GATED_ACTIONS), set(server._TOKEN_GATED_DESTRUCTIVE_ACTIONS) | installs)


def _dispatched():
    from tests.test_write_enforcement_ratchet import _tools

    return {tool: actions for tool, (_decorated, actions) in _tools().items()}


class DriftTest(unittest.TestCase):
    def _drift(self, tool, action, params=None):
        hook = DriftDetectionHook(lambda: {"duration_frames": 200})
        ctx = ToolCallContext(tool, action, params or {}, pre_state={"duration_frames": 100})
        return (hook.after_tool_call(ctx, {"success": True}, 1) or {}).get("drift_detected", False)

    def test_actions_that_change_the_duration_are_not_drift(self):
        for tool, action in (("media_pool", "append_to_timeline"), ("timeline", "insert_title"),
                             ("timeline", "apply_cuts"), ("timeline_item", "set_speed"),
                             ("edit_engine", "execute_swap"), ("media_pool", "delete_clips")):
            with self.subTest(action=f"{tool}.{action}"):
                self.assertFalse(self._drift(tool, action))

    def test_other_changes_still_are(self):
        self.assertTrue(self._drift("timeline_item_color", "set_cdl"))
        self.assertTrue(self._drift("folder", "delete_clips"), "the pair counts, not the bare name")
        self.assertTrue(self._drift("timeline", "film_stems_return"), "a preview changes nothing")
        self.assertFalse(self._drift("timeline", "film_stems_return", {"preview": False}))

    def test_every_listed_action_exists_and_is_a_registered_write(self):
        from src.utils.destructive_hook import DESTRUCTIVE_ACTIONS_BY_TOOL

        dispatched = _dispatched()
        for tool, action in DriftDetectionHook._DURATION_ALTERING_ACTIONS:
            with self.subTest(action=f"{tool}.{action}"):
                self.assertIn(action, dispatched[tool])
                self.assertIn(action, DESTRUCTIVE_ACTIONS_BY_TOOL[tool])


#: Resolve calls that change a project. Switches of page, timeline or playhead are navigation.
_WRITES = ("Create", "Delete", "Import", "Append", "AddTrack", "AddRenderJob", "SetSetting", "SetProperty",
           "SetMetadata", "SetClipProperty", "AddMarker", "Relink", "Unlink", "ApplyGrade", "CopyGrades")


class ProbesThatWriteTest(unittest.TestCase):
    CASES = (("timeline", "subtitle_generation_probe", "allow_generate"),
             ("project_manager", "probe_project_settings", "try_write"),
             ("project_manager", "project_boundary_report", "try_write"))

    #: Reads whose branch holds a write that leaves nothing behind or cannot run.
    TEMPORARY_OR_UNREACHABLE = {
        "timeline_frame.capture": "a one-frame render job and a still, both deleted again",
        "script_plugin.extension_boundary_report": "calls the probes without install=true",
    }

    def test_a_probe_told_to_write_is_a_write(self):
        for tool, action, flag in self.CASES:
            with self.subTest(action=action):
                self.assertFalse(classify_operation_risk(tool, action, {}).destructive)
                self.assertFalse(classify_operation_risk(tool, action, {flag: "false"}).destructive)
                risk = classify_operation_risk(tool, action, {flag: True})
                self.assertTrue(risk.destructive)
                self.assertTrue(risk.recognised)

    def test_the_roundtrip_probe_is_a_write(self):
        self.assertTrue(classify_operation_risk("timeline", "probe_interchange_roundtrip", {}).destructive)

    def test_no_action_rated_a_read_reaches_a_resolve_write(self):
        """Follows each action's branch through the server's own functions."""
        source = Path(__file__).resolve().parents[1] / "src" / "server.py"
        tree = ast.parse(source.read_text(encoding="utf-8"))
        functions = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}

        def writes(nodes, seen):
            found = set()
            for node in (n for root in nodes for n in ast.walk(root)):
                if not isinstance(node, ast.Call):
                    continue
                if isinstance(node.func, ast.Attribute) and node.func.attr.startswith(_WRITES):
                    found.add(node.func.attr)
                name = getattr(node.func, "id", None)
                if name in functions and name not in seen:
                    seen.add(name)
                    found |= writes(functions[name].body, seen)
            return found

        offenders = {}
        for tool, actions in _dispatched().items():
            body = functions.get(tool) or functions.get(f"_{tool}_sync")
            for node in ast.walk(body) if body else ():
                if not (isinstance(node, ast.If) and isinstance(node.test, ast.Compare)
                        and getattr(node.test.left, "id", None) == "action"
                        and isinstance(node.test.ops[0], ast.Eq)):
                    continue
                action = node.test.comparators[0].value
                everything_on = {"install": True, **{flag: True for _t, a, flag in self.CASES if a == action}}
                if f"{tool}.{action}" in self.TEMPORARY_OR_UNREACHABLE:
                    continue
                if classify_operation_risk(tool, action, everything_on).destructive:
                    continue
                found = writes(node.body, set())
                if found:
                    offenders[f"{tool}.{action}"] = sorted(found)
        self.assertEqual(offenders, {})


if __name__ == "__main__":
    unittest.main()
