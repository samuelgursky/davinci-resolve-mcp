"""Safe mode, the audit log and timeline locks hold on every way the server starts.

The safety layer is wired up by `src/server.py` at import: it registers the
preference reader that safe mode and the audit-log path come from, the timeline
lock check and the project-root provider. A server started without that import
runs every tool with safe mode silently off. The old granular launcher
`src/resolve_mcp_server.py` was exactly that, so it no longer starts a server;
`src/server.py --full` serves the same tools with the layer in place.

The subprocess tests start the real entry points offline and speak MCP to them.
Only calls the gate refuses are sent, so no tool body runs and nothing reaches
for Resolve.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import src.server as server
import src.granular.graph as graph
import src.granular.media_pool as granular_media_pool
import src.granular.resolve_211 as resolve_211
import src.granular.timeline as granular_timeline
import src.granular.timeline_item as granular_timeline_item
from src.utils import destructive_hook as dh
from src.utils.execution_lifecycle import RiskLevel

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "src" / "server.py"
RETIRED = ROOT / "src" / "resolve_mcp_server.py"
PREFS_ENV = "DAVINCI_RESOLVE_MCP_MEDIA_ANALYSIS_PREFS"


class _StdioClient:
    """A minimal MCP client over a child's stdin/stdout, with a read timeout."""

    def __init__(self, args, env, stderr_path):
        self._stderr = open(stderr_path, "w", encoding="utf-8")
        self.proc = subprocess.Popen(
            [sys.executable, str(SERVER), *args],
            cwd=str(ROOT), env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._stderr,
            text=True, encoding="utf-8",
        )
        self._lines: "queue.Queue[str]" = queue.Queue()
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        for line in self.proc.stdout:
            self._lines.put(line)

    def send(self, message):
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()

    def response(self, request_id, timeout=120.0):
        while True:
            try:
                line = self._lines.get(timeout=timeout)
            except queue.Empty:
                raise AssertionError(f"no response to request {request_id} within {timeout}s")
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if message.get("id") == request_id:
                return message

    def call(self, tool, arguments):
        self.send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2024-11-05", "capabilities": {},
            "clientInfo": {"name": "safety-entry-test", "version": "0"}}})
        self.response(1)
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.send({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                   "params": {"name": tool, "arguments": arguments}})
        return self.response(2)

    def close(self):
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self._stderr.close()


def _result_text(response):
    result = response.get("result") or {}
    parts = [c.get("text", "") for c in result.get("content") or [] if isinstance(c, dict)]
    structured = result.get("structuredContent")
    if structured is not None:
        parts.append(json.dumps(structured))
    return "\n".join(parts)


class EntryPointsStartWithSafeMode(unittest.TestCase):
    """Each entry point, started for real with safe mode on, refuses a HIGH write."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.audit = os.path.join(self.dir, "security-audit.jsonl")
        prefs = os.path.join(self.dir, "prefs.json")
        with open(prefs, "w", encoding="utf-8") as handle:
            json.dump({"destructive": {"safe_mode": True, "audit_log_path": self.audit}}, handle)
        self.env = dict(os.environ)
        self.env[PREFS_ENV] = prefs
        self.env["DAVINCI_RESOLVE_MCP_UPDATE_CHECK"] = "0"
        # The audit path must come from the preference, through the provider.
        self.env.pop("RESOLVE_MCP_AUDIT_LOG_FILE", None)

    def _start(self, *args):
        client = _StdioClient(list(args), self.env, os.path.join(self.dir, "stderr.log"))
        self.addCleanup(client.close)
        return client

    def _audit_rows(self):
        if not os.path.exists(self.audit):
            return []
        with open(self.audit, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def test_full_server_blocks_a_granular_grade_overwrite(self):
        response = self._start("--full").call(
            "graph_apply_grade_from_drx", {"drx_path": os.path.join(self.dir, "none.drx")})
        self.assertIn("SAFE_MODE_BLOCKED", _result_text(response), response)
        rows = [r for r in self._audit_rows() if r["action"] == "graph_apply_grade_from_drx"]
        self.assertEqual([(r["tool"], r["status"], r["reason"]) for r in rows],
                         [("granular", "blocked", "safe_mode")])

    def test_full_server_blocks_a_hooked_timeline_delete(self):
        response = self._start("--full").call("delete_timelines_by_id", {"timeline_ids": ["tl-1"]})
        self.assertIn("SAFE_MODE_BLOCKED", _result_text(response), response)
        rows = [r for r in self._audit_rows() if r["action"] == "delete_timelines_by_id"]
        self.assertEqual([(r["status"], r["reason"]) for r in rows], [("blocked", "safe_mode")])

    def test_compound_server_blocks_the_same_overwrite(self):
        response = self._start().call("graph", {
            "action": "apply_grade_from_drx",
            "params": {"drx_path": os.path.join(self.dir, "none.drx")}})
        self.assertIn("SAFE_MODE_BLOCKED", _result_text(response), response)
        rows = [r for r in self._audit_rows() if r["action"] == "apply_grade_from_drx"]
        self.assertEqual([(r["tool"], r["status"]) for r in rows], [("graph", "blocked")])


class RetiredGranularLauncher(unittest.TestCase):
    def test_starts_no_server_and_names_the_replacement(self):
        # -I -S: no site-packages and no PYTHONPATH, so it must need no dependency.
        proc = subprocess.run(
            [sys.executable, "-I", "-S", str(RETIRED)],
            cwd=str(ROOT), stdin=subprocess.DEVNULL, capture_output=True,
            text=True, encoding="utf-8", timeout=60,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("server.py --full", proc.stderr)
        # An MCP client reads stdout as protocol: nothing may be written there.
        self.assertEqual(proc.stdout, "")


class FullServerRegistersTheSafetyLayer(unittest.TestCase):
    """What `--full` relies on: importing src.server installs every provider."""

    def test_no_provider_is_missing(self):
        self.assertEqual(dh.missing_safety_providers(), [])
        self.assertIs(dh._PREFERENCE_PROVIDER, server._destructive_preference_provider)
        self.assertIs(dh._TIMELINE_LOCK_CHECK, server._timeline_lock_check)

    def test_a_missing_provider_refuses_to_start(self):
        with mock.patch.object(dh, "_PREFERENCE_PROVIDER", None):
            with self.assertRaises(RuntimeError) as caught:
                dh.require_safety_providers()
        self.assertIn("preference", str(caught.exception))

    def test_entry_points_check_before_serving(self):
        for path in (SERVER, ROOT / "src" / "cli.py"):
            with self.subTest(path=path.name):
                self.assertIn("require_safety_providers()", path.read_text(encoding="utf-8"))


class UnreadablePreferencesMeanSafeModeOn(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.prefs = os.path.join(self.dir, "prefs.json")
        for patcher in (mock.patch.object(dh, "_PREFERENCE_PROVIDER",
                                          server._destructive_preference_provider),
                        mock.patch.dict(os.environ, {PREFS_ENV: self.prefs})):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _write(self, text):
        with open(self.prefs, "w", encoding="utf-8") as handle:
            handle.write(text)

    def test_corrupt_file_turns_safe_mode_on_and_says_why(self):
        self._write('{"destructive": {"safe_mode": false')
        self.assertTrue(dh._safe_mode_enabled())
        block = dh._security_block_response(operation_id="op_x", tool_name="granular",
                                            action="ti_delete_version", risk_level="high")
        self.assertIn("could not be read", block["error"]["message"])
        self.assertIn("prefs.json", block["error"]["message"])
        self.assertIn("could not be read", block["security"]["safe_mode_reason"])

    def test_directory_in_place_of_the_file_turns_safe_mode_on(self):
        os.mkdir(self.prefs)
        self.assertTrue(dh._safe_mode_enabled())

    def test_json_that_is_not_an_object_turns_safe_mode_on(self):
        for text in ("[]", "null", '"off"', "0"):
            with self.subTest(text=text):
                self._write(text)
                self.assertTrue(dh._safe_mode_enabled())

    def test_a_granular_high_write_is_refused_with_the_reason(self):
        self._write("not json")
        audit = os.path.join(self.dir, "audit.jsonl")
        never = mock.Mock(side_effect=AssertionError("reached Resolve"))
        with mock.patch.object(dh, "_audit_log_path", lambda: audit), \
             mock.patch.object(granular_timeline_item, "_get_timeline_item", never), \
             mock.patch.object(granular_timeline_item, "get_current_project", never):
            result = granular_timeline_item.ti_delete_version(version_name="V1")
        self.assertEqual(result["status"], "blocked_by_security_policy")
        self.assertIn("could not be read", result["error"]["message"])

    # Controls: a missing file is not an unreadable one, and a readable file is obeyed.
    def test_missing_file_keeps_the_default(self):
        self.assertFalse(dh._safe_mode_enabled())

    def test_readable_file_with_safe_mode_off_stays_off(self):
        self._write(json.dumps({"destructive": {"safe_mode": False}}))
        self.assertFalse(dh._safe_mode_enabled())
        self._write(json.dumps({"destructive": {"safe_mode": True}}))
        self.assertTrue(dh._safe_mode_enabled())
        block = dh._security_block_response(operation_id="op_x", tool_name="granular",
                                            action="ti_delete_version", risk_level="high")
        self.assertNotIn("safe_mode_reason", block["security"])

    def test_other_preferences_fall_back_to_their_defaults(self):
        self._write("not json")
        self.assertTrue(dh._audit_enabled())


class GranularTwinsOfGatedCompoundActions(unittest.TestCase):
    """A granular tool must not be a way round a gate its compound twin is behind."""

    TOOLS = (
        (graph, "graph_apply_grade_from_drx", RiskLevel.HIGH.value),
        (graph, "graph_apply_arri_cdl_lut", RiskLevel.MEDIUM.value),
        (granular_timeline, "timeline_create_compound_clip", RiskLevel.HIGH.value),
        (granular_timeline, "timeline_create_fusion_clip", RiskLevel.HIGH.value),
        (granular_timeline, "timeline_convert_to_stereo", RiskLevel.HIGH.value),
        (granular_timeline_item, "ti_update_sidecar", RiskLevel.HIGH.value),
    )

    def test_each_carries_the_hook_at_its_twins_rating(self):
        for module, name, level in self.TOOLS:
            with self.subTest(tool=name):
                fn = getattr(module, name)
                self.assertTrue(hasattr(fn, "__granular_destructive__"), f"{name} is not hooked")
                self.assertEqual(fn.__granular_destructive__[1], level)

    def test_safe_mode_refuses_the_grade_overwrite_before_resolve(self):
        never = mock.Mock(side_effect=AssertionError("reached Resolve"))
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(dh, "_audit_log_path", lambda: os.path.join(tmp, "a.jsonl")), \
             mock.patch.object(dh, "_safe_mode_enabled", lambda: True), \
             mock.patch.object(graph, "_get_timeline_item", never):
            result = graph.graph_apply_grade_from_drx(drx_path="/x.drx")
        self.assertEqual(result["status"], "blocked_by_security_policy")

    def test_safe_mode_off_still_runs_it(self):
        node_graph = mock.Mock()
        node_graph.ApplyGradeFromDRX.return_value = True
        item = mock.Mock()
        item.GetNodeGraph.return_value = node_graph
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(dh, "_audit_log_path", lambda: os.path.join(tmp, "a.jsonl")), \
             mock.patch.object(dh, "_safe_mode_enabled", lambda: False), \
             mock.patch.object(dh, "_TIMELINE_LOCK_CHECK", None), \
             mock.patch.object(server, "_confirm_token_required", lambda: False), \
             mock.patch.object(server, "_refuse_empty_track_grade", return_value=None), \
             mock.patch.object(server, "_get_item", return_value=(mock.Mock(), item, None)):
            result = graph.graph_apply_grade_from_drx(drx_path="/x.drx", grade_mode=1)
        self.assertTrue(result["success"])
        node_graph.ApplyGradeFromDRX.assert_called_once_with("/x.drx", 1)


class GranularTimelineLocks(unittest.TestCase):
    """Granular timeline writes outside the timeline modules meet the lock too."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.seen = []

        def check(tool, action, params, timeline_ids=None):
            self.seen.append((action, timeline_ids))
            return {"success": False, "error": {"code": "TIMELINE_LOCKED"}}

        for patcher in (mock.patch.object(dh, "_TIMELINE_LOCK_CHECK", check),
                        mock.patch.object(dh, "_safe_mode_enabled", lambda: False),
                        mock.patch.object(dh, "_audit_log_path",
                                          lambda: os.path.join(tmp.name, "a.jsonl"))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_deleting_timelines_by_id_checks_those_ids(self):
        result = granular_media_pool.delete_timelines_by_id(timeline_ids=["tl-1", "tl-2"])
        self.assertEqual(result["error"]["code"], "TIMELINE_LOCKED")
        self.assertEqual(self.seen, [("delete_timelines_by_id", ["tl-1", "tl-2"])])

    def test_native_timeline_writes_check_the_current_timeline(self):
        result = resolve_211.set_timeline_output_blanking(options={"Top": 0})
        self.assertEqual(result["error"]["code"], "TIMELINE_LOCKED")
        self.assertEqual(self.seen, [("set_timeline_output_blanking", None)])

    #: Named after timelines, but they change project settings, not a timeline.
    NOT_TIMELINE_WRITES = frozenset({"set_timeline_format_tool"})

    def test_every_hooked_timeline_write_elsewhere_is_lock_checked(self):
        import importlib
        missing = []
        for path in sorted((ROOT / "src" / "granular").glob("*.py")):
            module = importlib.import_module(f"src.granular.{path.stem}")
            if module.__name__ in dh.GRANULAR_TIMELINE_MODULES:
                continue
            for name, fn in vars(module).items():
                if (getattr(fn, "__module__", None) == module.__name__
                        and hasattr(fn, "__granular_destructive__") and "timeline" in name
                        and name not in dh.GRANULAR_TIMELINE_WRITES_ELSEWHERE
                        and name not in dh.GRANULAR_TIMELINE_TARGETS_FROM_PARAMS
                        and name not in self.NOT_TIMELINE_WRITES):
                    missing.append(name)
        self.assertEqual(missing, [])

    # Controls: a media-pool write and a LUT file removal are not timeline writes.
    def test_media_pool_clip_delete_is_not_lock_checked(self):
        with mock.patch.object(granular_media_pool, "_get_mp",
                               return_value=(None, None, {"error": "no project"})):
            result = granular_media_pool.delete_media_pool_clips(clip_ids=["c1"])
        self.assertEqual(result["error"], "no project")
        self.assertEqual(self.seen, [])

    def test_lut_file_removal_is_not_lock_checked(self):
        with mock.patch.object(graph.lut_files, "remove_lut", return_value={"success": True}):
            result = graph.remove_lut_file(name="warm.cube")
        self.assertTrue(result["success"])
        self.assertEqual(self.seen, [])


if __name__ == "__main__":
    unittest.main()
