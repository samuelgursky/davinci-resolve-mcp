"""Settings that protect every later call can be weakened only by the operator.

`setup` already refused to switch safe mode, confirm tokens and the logs off.
Three ways round it stayed open: `resolve_control(set_mcp_update_policy)`
turned automatic updates on, a caller could move the audit and operation logs
to a file nobody reads, and `preferred_analysis_root` could name any folder, so
later analysis runs wrote there. One table of operator-only settings is now
checked by the two writers every path goes through, and the refusal says which
file, key and value to edit.
"""

from __future__ import annotations

import ast
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src.utils.mcp_import_stubs import install_mcp_stubs

install_mcp_stubs()

import src.server as server  # noqa: E402
from src.utils import operator_settings, update_check  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
OPERATOR_ONLY = "SECURITY_SETTING_OPERATOR_ONLY"


class _Sandbox(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.prefs = os.path.join(self.tmp.name, "prefs.json")
        self.state = os.path.join(self.tmp.name, "update-state.json")
        self.env = mock.patch.dict(os.environ, {
            "DAVINCI_RESOLVE_MCP_MEDIA_ANALYSIS_PREFS": self.prefs,
            update_check.ENV_STATE_PATH: self.state,
        })
        self.env.start()
        for key in ("RESOLVE_MCP_AUDIT_LOG_FILE", "RESOLVE_MCP_OPERATION_LOG_FILE",
                    update_check.ENV_MODE, "DAVINCI_RESOLVE_MCP_AUTO_UPDATE"):
            os.environ.pop(key, None)
        # A folder no output root or analysis root contains.
        self.elsewhere = os.path.join(os.path.expanduser("~"), "mcp-operator-only-probe-dir")
        self.assertFalse(operator_settings.analysis_root_allowed(self.elsewhere))

    def tearDown(self) -> None:
        self.env.stop()
        self.tmp.cleanup()

    def _disk(self):
        if not os.path.exists(self.prefs):
            return {}
        with open(self.prefs, encoding="utf-8") as fh:
            return json.load(fh)

    def _write(self, data) -> None:
        with open(self.prefs, "w", encoding="utf-8") as fh:
            json.dump(data, fh)

    def assertOperatorOnly(self, result) -> None:
        self.assertIsInstance(result.get("error"), dict, result)
        self.assertEqual(result["error"].get("code"), OPERATOR_ONLY, result)

    def _mode(self) -> str:
        return update_check.get_update_mode(server.project_dir, server._setup_update_env())


class UpdatePolicyTest(_Sandbox):
    def test_set_mcp_update_policy_cannot_switch_automatic_updates_on(self) -> None:
        result = server.resolve_control("set_mcp_update_policy", {"mode": "auto"})
        self.assertOperatorOnly(result)
        self.assertNotEqual(self._mode(), "auto")
        remediation = result["error"].get("remediation", "")
        self.assertIn(self.state, remediation)
        self.assertIn("install.py --update-policy auto", remediation)

    def test_other_update_modes_still_save(self) -> None:
        for mode in ("notify", "never", "prompt"):
            with self.subTest(mode=mode):
                result = server.resolve_control("set_mcp_update_policy", {"mode": mode})
                self.assertNotIn("error", result, result)
                self.assertEqual(self._mode(), mode)

    def test_the_writer_itself_refuses_auto_outside_the_operator(self) -> None:
        with self.assertRaises(operator_settings.OperatorOnlyChange):
            update_check.set_update_mode(server.project_dir, "automatic", env=server._setup_update_env())
        self.assertNotEqual(self._mode(), "auto")
        with operator_settings.operator_context():
            update_check.set_update_mode(server.project_dir, "auto", env=server._setup_update_env())
        self.assertEqual(self._mode(), "auto")
        # Already on: leaving it on is not a change, and switching it off is allowed.
        server.resolve_control("set_mcp_update_policy", {"mode": "prompt"})
        self.assertEqual(self._mode(), "prompt")


class LogPathsTest(_Sandbox):
    def test_a_tool_cannot_move_either_log(self) -> None:
        for key in ("audit_log_path", "operation_log_path"):
            target = os.path.join(self.tmp.name, f"{key}.jsonl")
            with self.subTest(key=key):
                self.assertOperatorOnly(server.setup("set_defaults", {"destructive": {key: target}}))
                self.assertOperatorOnly(server.setup("set_defaults", {key: target, "dry_run": True}))
        self.assertEqual(self._disk(), {})

    def test_a_tool_cannot_clear_a_log_path_the_operator_set(self) -> None:
        chosen = os.path.realpath(os.path.join(self.tmp.name, "central.jsonl"))
        self._write({"destructive": {"audit_log_path": chosen}})
        self.assertOperatorOnly(server.setup("clear_defaults", {"keys": ["destructive.audit_log_path"]}))
        reset = server.setup("clear_defaults", {"keys": "destructive"})
        self.assertNotIn("error", reset, reset)
        self.assertIn("destructive.audit_log_path", reset.get("kept", []))
        self.assertEqual(self._disk()["destructive"]["audit_log_path"], chosen)


class AnalysisRootTest(_Sandbox):
    def test_a_tool_cannot_point_analysis_at_any_folder(self) -> None:
        for params in ({"preferred_analysis_root": self.elsewhere},
                       {"media_analysis": {"analysis_root": self.elsewhere}},
                       {"defaults": {"preferredAnalysisRoot": self.elsewhere}}):
            with self.subTest(params=params):
                self.assertOperatorOnly(server.setup("set_defaults", params))
        self.assertNotIn("preferred_analysis_root", self._disk())

    def test_a_folder_inside_an_output_root_is_still_allowed(self) -> None:
        inside = os.path.join(tempfile.gettempdir(), "mcp-analysis-root-ok")
        result = server.setup("set_defaults", {"preferred_analysis_root": inside})
        self.assertNotIn("error", result, result)
        self.assertEqual(self._disk()["preferred_analysis_root"], os.path.realpath(inside))
        cleared = server.setup("clear_defaults", {"keys": ["preferred_analysis_root"]})
        self.assertNotIn("error", cleared, cleared)

    def test_an_operator_chosen_folder_survives_unrelated_saves(self) -> None:
        self._write({"preferred_analysis_root": self.elsewhere})
        result = server.setup("set_defaults", {"preferred_analysis_root": self.elsewhere,
                                               "report_format": "full"})
        self.assertNotIn("error", result, result)
        self.assertEqual(self._disk()["preferred_analysis_root"], self.elsewhere)


class RefusalNamesTheEditTest(_Sandbox):
    def test_refusal_gives_file_key_and_value(self) -> None:
        self._write({"destructive": {"safe_mode": True}})
        result = server.setup("set_defaults", {"safe_mode": False})
        self.assertOperatorOnly(result)
        remediation = result["error"]["remediation"]
        # The refusal names the resolved path; a Windows temp dir can be a short (8.3) name.
        self.assertIn(os.path.realpath(self.prefs), remediation)
        self.assertIn('{"destructive": {"safe_mode": false}}', remediation)


class SingleWriterTest(_Sandbox):
    def test_the_preferences_writer_refuses_every_weakening(self) -> None:
        self._write({"destructive": {"safe_mode": True, "require_confirm_token": True,
                                     "audit_log": True, "operation_log": True}})
        for change in ({"destructive": {"safe_mode": False}},
                       {"destructive": {"safe_mode": True, "require_confirm_token": "off"}},
                       {"destructive": {"safe_mode": True, "audit_log": False}},
                       {"destructive": {"safe_mode": True, "operation_log": 0}},
                       {"destructive": {"safe_mode": True, "audit_log_path": "/tmp/x.jsonl"}},
                       {"destructive": {"safe_mode": True}, "preferred_analysis_root": self.elsewhere}):
            with self.subTest(change=change):
                with self.assertRaises(operator_settings.OperatorOnlyChange):
                    server._write_media_analysis_preferences(change)
        self.assertTrue(self._disk()["destructive"]["safe_mode"])

    def test_the_operator_may_write_anything(self) -> None:
        self._write({"destructive": {"safe_mode": True}})
        with operator_settings.operator_context():
            server._write_media_analysis_preferences({"destructive": {"safe_mode": False}})
        self.assertFalse(self._disk()["destructive"]["safe_mode"])


class ControlPanelIsTheOperatorTest(_Sandbox):
    def test_panel_settings_route_can_lower_and_restore(self) -> None:
        from src import analysis_dashboard

        self._write({"destructive": {"safe_mode": True}})
        lowered = analysis_dashboard._setup_defaults("set_defaults", {
            "destructive": {"safe_mode": False}, "updates": {"mode": "auto"},
            "media_analysis": {"preferred_analysis_root": self.elsewhere}})
        self.assertTrue(lowered.get("success"), lowered)
        self.assertFalse(self._disk()["destructive"]["safe_mode"])
        self.assertEqual(self._mode(), "auto")
        # The same call through the MCP tool, outside the panel, is refused.
        self._write({"destructive": {"safe_mode": True}})
        self.assertOperatorOnly(server.setup("set_defaults", {"destructive": {"safe_mode": False}}))
        self.assertFalse(operator_settings.is_operator())


class HarmlessPreferencesStillSaveTest(_Sandbox):
    def test_ordinary_defaults_and_raising_protection_save(self) -> None:
        result = server.setup("set_defaults", {
            "report_format": "full", "timed_markers_default": "yes", "update_mode": "notify",
            "safe_mode": True, "require_confirm_token": True, "audit_log": True,
        })
        self.assertNotIn("error", result, result)
        disk = self._disk()
        self.assertEqual(disk["report_format"], "full")
        self.assertTrue(disk["destructive"]["safe_mode"])
        self.assertEqual(self._mode(), "notify")
        # Other writers (caps preset, governance, sampling default) share the
        # writer; a change that leaves the operator-only keys alone passes.
        server._write_media_analysis_preferences({**self._disk(), "analysis_caps_preset": "generous"})
        self.assertEqual(self._disk()["analysis_caps_preset"], "generous")
        self.assertTrue(self._disk()["destructive"]["safe_mode"])


class OperatorContextCallSitesTest(unittest.TestCase):
    """Only the installer and the panel's settings routes speak as the operator."""

    ALLOWED = {"install.py", "src/analysis_dashboard.py", "src/utils/operator_settings.py"}

    def test_operator_context_is_entered_only_by_the_operator_surfaces(self) -> None:
        users = set()
        for path in [REPO_ROOT / "install.py", *(REPO_ROOT / "src").rglob("*.py")]:
            text = path.read_text(encoding="utf-8")
            if "operator_context" in text:
                users.add(path.relative_to(REPO_ROOT).as_posix())
        self.assertEqual(users - self.ALLOWED, set())

    def test_only_the_writer_writes_the_preferences_file(self) -> None:
        tree = ast.parse((REPO_ROOT / "src" / "server.py").read_text(encoding="utf-8"))
        writers = set()
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.FunctionDef):
                continue
            src = ast.unparse(fn)
            if "_media_analysis_preferences_path()" in src and ("os.replace" in src or "json.dump(" in src or "_write_text_atomically(" in src):
                writers.add(fn.name)
        self.assertEqual(writers, {"_write_media_analysis_preferences"})

    def test_both_writers_run_the_operator_check(self) -> None:
        server_tree = ast.parse((REPO_ROOT / "src" / "server.py").read_text(encoding="utf-8"))
        update_tree = ast.parse((REPO_ROOT / "src" / "utils" / "update_check.py").read_text(encoding="utf-8"))
        for tree, name in ((server_tree, "_write_media_analysis_preferences"),
                           (update_tree, "set_update_mode")):
            fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == name)
            self.assertIn("operator_settings", ast.unparse(fn), name)


if __name__ == "__main__":
    unittest.main()
