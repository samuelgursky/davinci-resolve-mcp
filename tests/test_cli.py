"""Tests for the command-line surface over the compound tools (src/cli.py).

Contributed with the CLI in PR #419 as pytest functions; they are unittest
methods here so the release gate, which runs unittest discovery, runs them.
"""

from __future__ import annotations

import io
import json
import contextlib
import ast
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src import cli
from src.utils.tool_action_index import TOOL_ACTIONS


def _run_cli(*argv: str) -> tuple[int, dict]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cli.main(list(argv))
    raw = buf.getvalue().strip()
    return code, json.loads(raw) if raw else {}


class CliTest(unittest.TestCase):

    def tmp_path(self) -> Path:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return Path(directory.name)

    def test_registry_covers_all_tool_actions(self):
        reg = cli.build_registry()
        for tool_name, actions in TOOL_ACTIONS.items():
            assert tool_name in reg, f"Missing tool {tool_name} in CLI registry"
            for action_name in actions:
                assert action_name in reg[tool_name].actions, (
                    f"Missing action {tool_name}.{action_name} in CLI registry"
                )


    def test_tools_list_json(self):
        code, payload = _run_cli("tools", "--json")
        assert code == cli.EXIT_OK
        assert payload["status"] == "ok"
        names = {item["tool"] for item in payload["data"]["tools"]}
        assert "timeline_item_color" in names
        assert "knowledge" in names


    def test_describe_smart_reframe_has_no_ellipsis_placeholder(self):
        code, payload = _run_cli("timeline_item_color", "smart_reframe", "--describe")
        assert code == cli.EXIT_OK
        assert payload["status"] == "ok"
        assert payload["data"]["required_params"] == []
        assert payload["data"]["example"] == "davinci-resolve-cli timeline_item_color smart_reframe"


    def test_describe_alternative_params_expanded(self):
        code, payload = _run_cli("media_analysis", "analyze_file", "--describe")
        assert code == cli.EXIT_OK
        props = payload["data"]["input_schema"]["properties"]
        assert "path" in props
        assert "file_path" in props


    def test_openapi_generation(self):
        tmp_path = self.tmp_path()
        out_file = tmp_path / "openapi.json"
        code, payload = _run_cli("openapi", "--out", str(out_file))
        assert code == cli.EXIT_OK
        assert out_file.exists()
        spec = json.loads(out_file.read_text(encoding="utf-8"))
        assert spec["openapi"] == "3.1.0"
        assert "/tools/timeline_item_color/smart_reframe" in spec["paths"]
        assert "CliResponse" in spec["components"]["schemas"]
        assert payload["data"]["paths_count"] == len(spec["paths"])


    def test_missing_required_param_returns_usage_exit_code(self):
        code, payload = _run_cli("media_analysis", "analyze_file", "--json")
        assert code == cli.EXIT_USAGE
        assert payload["status"] == "error"
        assert "Missing required parameter" in payload["error"]
        assert payload["next_actions"]


    def test_unknown_tool_and_action_return_usage_exit_code(self):
        code1, p1 = _run_cli("nonexistent_tool", "ping", "--json")
        assert code1 == cli.EXIT_USAGE
        assert p1["status"] == "error"

        code2, p2 = _run_cli("knowledge", "nonexistent_action", "--json")
        assert code2 == cli.EXIT_USAGE
        assert p2["status"] == "error"


    def test_dry_run_previews_without_mutating(self):
        code, payload = _run_cli(
            "timeline_item_color", "smart_reframe", "--dry-run", "--track-index", "1", "--json"
        )
        assert code == cli.EXIT_OK
        assert payload["dry_run"] is True
        assert payload["data"]["validated"] is True
        assert payload["data"]["would_call"]["params"]["track_index"] == 1


    def test_alias_resolution_with_dry_run(self):
        code, payload = _run_cli("reframe", "--dry-run", "--item-index", "0", "--json")
        assert code == cli.EXIT_OK
        assert payload["tool"] == "timeline_item_color"
        assert payload["action"] == "smart_reframe"
        assert payload["data"]["would_call"]["params"]["item_index"] == 0


    def test_live_read_only_tool_knowledge_topics(self):
        code, payload = _run_cli("knowledge", "topics", "--json")
        assert code == cli.EXIT_OK
        assert payload["status"] == "ok"
        assert payload["data"]["success"] is True
        assert payload["data"]["count"] > 0


    def test_semantic_exit_code_classification(self):
        assert cli._classify_exit_code({"success": True}) == cli.EXIT_OK
        assert cli._classify_exit_code({"success": False, "category": "not_connected"}) == cli.EXIT_NOT_CONNECTED
        assert cli._classify_exit_code({"success": False, "category": "not_found"}) == cli.EXIT_NOT_FOUND
        assert cli._classify_exit_code({"success": False, "confirm_token": "abc"}) == cli.EXIT_BLOCKED
        assert cli._classify_exit_code({"success": False, "category": "validation"}) == cli.EXIT_USAGE
        assert cli._classify_exit_code({"error": {"category": "not_connected", "code": "SCRIPTING_UNAVAILABLE"}}) == cli.EXIT_NOT_CONNECTED
        assert cli._classify_exit_code({"success": False, "error": "boom"}) == cli.EXIT_ERROR


    def test_flag_coercion_and_params_json(self):
        meta, params = cli._parse_action_flags(
            ["--params", '{"a": 10, "b": "x"}', "--b", "override", "--flag", "--num", "3", "--timeout", "12.5", "--yes", "--dry-run"]
        )
        assert meta["yes"] is True
        assert meta["dry_run"] is True
        assert meta["timeout"] == 12.5
        assert params == {"a": 10, "b": "override", "flag": True, "num": 3}


    def test_openapi_help_returns_usage_instead_of_dumping_spec(self):
        code, payload = _run_cli("openapi", "--help", "--json")
        assert code == cli.EXIT_OK
        assert "openapi" in payload["data"]["help"]


    def test_suggest_next_actions_contextual(self):
        assert cli._suggest_next_actions("timeline", "list", cli.EXIT_NOT_CONNECTED, {}) == [
            "davinci-resolve-cli status --json"
        ]
        assert cli._suggest_next_actions(
            "timeline_item_color", "bulk_match_to_hero", cli.EXIT_BLOCKED, {"confirm_token": "tok123"}
        ) == ["davinci-resolve-cli timeline_item_color bulk_match_to_hero --confirm-token tok123"]


    def test_timeout_validation_and_enforcement(self):
        with self.assertRaisesRegex(ValueError, "greater than 0"):
            cli._parse_action_flags(["--timeout", "0"])


    def test_fields_limit_offset_on_live_knowledge_topics(self):
        code, payload = _run_cli(
            "knowledge", "topics", "--fields", "topic,category", "--limit", "2", "--offset", "1", "--json"
        )
        assert code == cli.EXIT_OK
        assert payload["pagination"]["limit"] == 2
        assert payload["pagination"]["offset"] == 1
        assert payload["pagination"]["count"] == 2
        assert payload["pagination"]["has_more"] is True
        assert payload["pagination"]["next_offset"] == 3
        topics = payload["data"]["topics"]
        assert len(topics) == 2
        assert set(topics[0].keys()) == {"topic", "category"}


    def test_pick_extracts_nested_value_and_errors_cleanly(self):
        code, payload = _run_cli("knowledge", "topics", "--pick", "topics.0.topic", "--json")
        assert code == cli.EXIT_OK
        assert isinstance(payload["data"], str)

        code_err, payload_err = _run_cli("knowledge", "topics", "--pick", "topics.9999.topic", "--json")
        assert code_err == cli.EXIT_USAGE
        assert "--pick error" in payload_err["error"]


    def test_batch_dry_run_and_live_execution(self):
        tmp_path = self.tmp_path()
        batch_file = tmp_path / "ops.json"
        batch_file.write_text(
            json.dumps([
                {"tool": "knowledge", "action": "topics"},
                {"tool": "knowledge", "action": "search", "params": {"query": "reframe"}},
            ]),
            encoding="utf-8",
        )
        code_dry, p_dry = _run_cli("batch", "--file", str(batch_file), "--dry-run", "--snapshot", "--json")
        assert code_dry == cli.EXIT_OK
        assert p_dry["dry_run"] is True
        assert p_dry["data"]["total"] == 2
        assert p_dry["data"]["snapshot_planned"] is True

        code_live, p_live = _run_cli("batch", "--file", str(batch_file), "--json")
        assert code_live == cli.EXIT_OK
        assert p_live["data"]["success_count"] == 2
        assert p_live["data"]["failure_count"] == 0


    def test_batch_ndjson_partial_failure_with_continue_on_error(self):
        tmp_path = self.tmp_path()
        ndjson_file = tmp_path / "ops.ndjson"
        ndjson_file.write_text(
            '{"tool": "knowledge", "action": "topics"}\n'
            '{"tool": "knowledge", "action": "get", "params": {"topic": "__nonexistent_topic__"}}\n'
            '{"tool": "setup", "action": "schema"}\n',
            encoding="utf-8",
        )
        code, payload = _run_cli("batch", "--file", str(ndjson_file), "--continue-on-error", "--json")
        assert code != cli.EXIT_OK
        report = payload["error"]
        assert report["executed"] == 3
        assert report["success_count"] == 2
        assert report["failure_count"] == 1


    def test_batch_snapshot_and_if_not_exists_with_mocks(self):
        tmp_path = self.tmp_path()
        batch_file = tmp_path / "snap.json"
        batch_file.write_text(json.dumps([{"tool": "knowledge", "action": "topics"}]), encoding="utf-8")

        with mock.patch("src.cli._invoke_tool", return_value={"success": True, "archived": "v1"}) as m_inv:
            code, payload = _run_cli("batch", "--file", str(batch_file), "--snapshot", "--json")
        assert code == cli.EXIT_OK
        assert payload["data"]["snapshot"] == {"success": True, "archived": "v1"}
        assert m_inv.call_count == 2  # archive_current + topics

        with mock.patch(
            "src.cli._invoke_tool",
            return_value={"success": True, "timelines": [{"name": "Reel_01"}]},
        ) as m_inv2:
            code_idemp, p_idemp = _run_cli(
                "media_pool", "create_timeline", "--name", "Reel_01", "--if-not-exists", "--json"
            )
        assert code_idemp == cli.EXIT_OK
        assert p_idemp["data"]["already_exists"] is True
        assert p_idemp["data"]["skipped"] is True
        assert m_inv2.call_count == 1  # only timeline.list, did not call create_timeline


    def test_describe_includes_conventions_when_present(self):
        code, payload = _run_cli("timeline_item_color", "smart_reframe", "--describe")
        assert code == cli.EXIT_OK
        convs = payload["data"].get("conventions") or []
        assert any("0-BASED" in c or "1-based" in c for c in convs)


    def test_search_finds_actions_and_docs(self):
        code, payload = _run_cli("search", "reframe", "--json")
        assert code == cli.EXIT_OK
        results = payload["data"]["results"]
        assert any(r.get("action") == "smart_reframe" for r in results)


    def test_doctor_reports_environment(self):
        code, payload = _run_cli("doctor", "--json")
        assert code == cli.EXIT_OK
        assert "python" in payload["data"]
        assert "binaries" in payload["data"]


    def test_capabilities_reports_offline_and_api_surface(self):
        code, payload = _run_cli("capabilities", "--json")
        assert code == cli.EXIT_OK
        data = payload["data"]
        assert "api_surface" in data
        assert data["api_surface"]["methods"] >= 410
        assert "SmartReframe" in data["features"]


    def test_inspect_with_mocked_resolve_session(self):
        def _fake_invoke(spec, action, params, timeout=None):
            if spec.name == "project_manager" and action == "get_current":
                return {"success": True, "name": "DemoProj"}
            if spec.name == "resolve_control" and action == "get_page":
                return {"success": True, "page": "edit"}
            if spec.name == "timeline" and action == "get_current":
                return {"success": True, "name": "Main_Cut"}
            if spec.name == "timeline" and action == "get_track_count":
                return {"success": True, "count": 2}
            return {"success": True}

        with mock.patch("src.cli._invoke_tool", side_effect=_fake_invoke):
            code, payload = _run_cli("inspect", "--json")
        assert code == cli.EXIT_OK
        assert payload["data"]["page"] == "edit"
        assert payload["data"]["project"]["name"] == "DemoProj"
        assert payload["data"]["tracks"] == {"video": 2, "audio": 2, "subtitle": 2}


    def test_for_each_dry_run_and_snapshot_execution(self):
        def _fake_invoke(spec, action, params, timeout=None):
            if spec.name == "timeline" and action == "get_items_in_track":
                return {"success": True, "items": [{"name": "c1"}, {"name": "c2"}, {"name": "c3"}]}
            if spec.name == "timeline_versioning" and action == "archive_current":
                return {"success": True, "version": "snap1"}
            if spec.name == "timeline_item_color" and action == "smart_reframe":
                return {"success": True, "item_index": params["item_index"]}
            return {"success": True}

        with mock.patch("src.cli._invoke_tool", side_effect=_fake_invoke):
            code_dry, p_dry = _run_cli(
                "for-each", "reframe", "--track-type", "video", "--track-index", "1",
                "--from-item", "1", "--to-item", "2", "--snapshot", "--dry-run", "--json",
            )
        assert code_dry == cli.EXIT_OK
        assert p_dry["data"]["matched_count"] == 2
        assert [s["params"]["item_index"] for s in p_dry["data"]["steps"]] == [1, 2]

        with mock.patch("src.cli._invoke_tool", side_effect=_fake_invoke):
            code_live, p_live = _run_cli(
                "for-each", "timeline_item_color", "smart_reframe",
                "--track-type", "video", "--track-index", "1", "--snapshot", "--json",
            )
        assert code_live == cli.EXIT_OK
        assert p_live["data"]["success_count"] == 3
        assert p_live["data"]["snapshot"] == {"success": True, "version": "snap1"}


    def test_capabilities_live_probing_uses_has_method(self):
        class _FakeProject:
            def GetSmartReframeStatus(self):
                return {"InProgress": False}

        def _fake_invoke(spec, action, params, timeout=None):
            if spec.name == "resolve_control" and action == "api_surface":
                return {"methods": 410, "stub_source": "shipped"}
            if spec.name == "resolve_control" and action == "get_version":
                return {"success": True, "version": [21, 2, 1, 7, ""]}
            if spec.name == "resolve_control" and action == "is_studio":
                return {"success": True, "is_studio": True}
            return {"success": True}

        with (
            mock.patch("src.cli._invoke_tool", side_effect=_fake_invoke),
            mock.patch("src.cli._collect_live_handles", return_value={"project": _FakeProject()}),
        ):
            code, payload = _run_cli("capabilities", "--json")
        assert code == cli.EXIT_OK
        feats = payload["data"]["features"]
        assert feats["GetSmartReframeStatus"]["status"] == "available"
        assert feats["GetSmartReframeStatus"]["probe"] == "live"
        assert feats["UpdateRenderPreset"]["status"] == "unavailable"
        assert feats["UpdateRenderPreset"]["probe"] == "live"


    def test_ai_status_live_watch_and_legacy_version_guard(self):
        class _LegacyProject:
            pass

        with mock.patch("src.cli._resolve_live_api_object", return_value=(_LegacyProject(), None)):
            code_leg, p_leg = _run_cli("ai-status", "--json")
        assert code_leg == cli.EXIT_USAGE
        assert p_leg["error"]["code"] == "UNSUPPORTED_RESOLVE_VERSION"

        calls = {"n": 0}

        class _ModernProject:
            def GetSmartReframeStatus(self):
                calls["n"] += 1
                return {"InProgress": calls["n"] < 2, "Progress": 50 if calls["n"] < 2 else 100}

            def GetTranscribeAudioStatus(self):
                return {"InProgress": False}

        with mock.patch("src.cli._resolve_live_api_object", return_value=(_ModernProject(), None)):
            code_watch, p_watch = _run_cli(
                "ai-status", "--job", "reframe", "--watch", "--interval", "0.1", "--timeout", "2", "--json"
            )
            assert code_watch == cli.EXIT_OK
            assert p_watch["data"]["in_progress"] is False
            assert p_watch["data"]["statuses"]["reframe"]["Progress"] == 100

        class _StuckProject:
            def GetSmartReframeStatus(self):
                return {"InProgress": True}

        with mock.patch("src.cli._resolve_live_api_object", return_value=(_StuckProject(), None)):
            code_to, p_to = _run_cli(
                "ai-status", "--job", "reframe", "--watch", "--interval", "0.1", "--timeout", "0.15", "--json"
            )
        assert code_to == cli.EXIT_TIMEOUT
        assert p_to["error"]["code"] == "TIMEOUT"


PROJECT_ROOT = Path(__file__).resolve().parent.parent


class NoRawApiCallTest(unittest.TestCase):
    """The CLI offers tool actions and nothing that goes around them.

    A generic "call this Resolve method with these arguments" skips safe mode,
    the confirmation gates, the audit log and output-path confinement, and
    cannot be risk-rated. The CLI as first contributed had one (`api call`).
    """

    class _FakeTimelineItem:
        called = False

        def SmartReframe(self):
            type(self).called = True
            return True

    def test_api_call_is_refused_and_calls_nothing(self):
        fake = self._FakeTimelineItem()
        with mock.patch("src.cli._resolve_live_api_object", return_value=(fake, None)) as resolved:
            for extra in ([], ["--yes"], ["--dry-run"], ["--args", "[1]"]):
                code, payload = _run_cli("api", "call", "timeline_item", "SmartReframe", *extra, "--json")
                self.assertEqual(code, cli.EXIT_USAGE, extra)
                self.assertEqual(payload["error"]["code"], "RAW_API_CALL_NOT_OFFERED", extra)
        resolved.assert_not_called()
        self.assertFalse(self._FakeTimelineItem.called)

    def test_api_methods_lists_and_does_not_call(self):
        fake = self._FakeTimelineItem()
        with mock.patch("src.cli._resolve_live_api_object", return_value=(fake, None)):
            code, payload = _run_cli("api", "methods", "timeline_item", "--pattern", "Smart", "--json")
        self.assertEqual(code, cli.EXIT_OK)
        self.assertEqual(payload["data"]["methods"], ["SmartReframe"])
        self.assertFalse(self._FakeTimelineItem.called)

    def test_api_methods_refuses_what_it_does_not_understand(self):
        for argv in (["api", "methods"], ["api", "methods", "nonsense"], ["api", "frobnicate", "resolve"],
                     ["api", "methods", "resolve", "--args", "[1]"], ["api", "methods", "resolve", "--pattern", "("]):
            code, _ = _run_cli(*argv, "--json")
            self.assertEqual(code, cli.EXIT_USAGE, argv)

    def test_no_method_chosen_at_run_time_is_called_with_arguments(self):
        # The shape of a passthrough: getattr(obj, name)(...arguments...), or a
        # name bound from getattr and then called with arguments. The status
        # readers call getattr(project, name)() with a name from a fixed table
        # and no arguments, which is the one form allowed.
        tree = ast.parse((PROJECT_ROOT / "src" / "cli.py").read_text(encoding="utf-8"))
        bound = set()
        for node in ast.walk(tree):
            if (isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)
                    and isinstance(node.value.func, ast.Name) and node.value.func.id == "getattr"):
                bound.update(target.id for target in node.targets if isinstance(target, ast.Name))
        offenders = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            direct = (isinstance(node.func, ast.Call) and isinstance(node.func.func, ast.Name)
                      and node.func.func.id == "getattr")
            through_name = isinstance(node.func, ast.Name) and node.func.id in bound
            if (direct or through_name) and (node.args or node.keywords):
                offenders.append(node.lineno)
        self.assertEqual(offenders, [], "src/cli.py calls a run-time-chosen method with arguments")

    def test_the_guard_above_sees_the_shape_it_exists_for(self):
        # The contributed form, verbatim in shape.
        tree = ast.parse("fn = getattr(target_obj, method_name)\nresult = fn(*call_args)\n")
        bound = {t.id for n in ast.walk(tree) if isinstance(n, ast.Assign) for t in n.targets}
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
                 and isinstance(n.func, ast.Name) and n.func.id in bound and n.args]
        self.assertEqual(len(calls), 1)


class EntryPointTest(unittest.TestCase):

    def test_missing_dependencies_are_reported_as_json_and_not_as_a_traceback(self):
        with mock.patch("src.cli.build_registry", side_effect=ModuleNotFoundError("No module named 'anyio'")):
            code, payload = _run_cli("tools", "--json")
        self.assertEqual(code, cli.EXIT_ERROR)
        self.assertEqual(payload["error"]["code"], "DEPENDENCIES_MISSING")
        self.assertIn("setup", payload["error"]["message"])

    def test_the_cli_entry_point_only_forwards_to_the_launcher(self):
        # It must not pick a Python or an install of its own: the first version
        # looked for a venv beside the package and fell back to python3, which
        # in an npm install has none of the server's dependencies.
        source = (PROJECT_ROOT / "bin" / "davinci-resolve-cli.mjs").read_text(encoding="utf-8")
        self.assertIn('"davinci-resolve-mcp.mjs"', source)
        self.assertIn('[launcher, "cli", ...process.argv.slice(2)]', source)
        for word in ("python", "venv", "PYTHONPATH"):
            self.assertNotIn(word, source, f"the CLI entry point mentions {word}")

    @unittest.skipUnless(__import__("shutil").which("node"), "needs Node")
    def test_through_the_launcher_it_runs_from_the_managed_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ)
            env["DAVINCI_RESOLVE_MCP_INSTALL_ROOT"] = str(Path(tmp) / "managed")
            for entry in (["bin/davinci-resolve-cli.mjs"], ["bin/davinci-resolve-mcp.mjs", "cli"]):
                proc = subprocess.run(["node", str(PROJECT_ROOT / entry[0]), *entry[1:], "--version", "--json"],
                                      capture_output=True, text=True, encoding="utf-8", env=env,
                                      stdin=subprocess.DEVNULL, timeout=300, check=False)
                self.assertEqual(proc.returncode, 0, proc.stderr[-400:])
                # stdout is the caller's JSON and nothing else.
                payload = json.loads(proc.stdout)
                self.assertEqual(payload["status"], "ok")
                self.assertIn("version", payload["data"])
            self.assertTrue((Path(tmp) / "managed" / "src" / "cli.py").is_file())


if __name__ == "__main__":
    unittest.main()
