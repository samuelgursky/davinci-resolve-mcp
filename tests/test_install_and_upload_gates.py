"""Plugin installs and Quick Export uploads pass safe mode and a confirm token.

A Fuse or a Resolve-page script is code that Resolve later runs, and a Quick
Export with EnableUpload sends the timeline to an internet service. Both were
rated MEDIUM, so safe mode let them through and no confirm token was asked
for. The lifecycle probes were worse: with install=true they replaced an
existing file of the same name (overwrite defaulted to true) and then deleted
it during cleanup. Each case below failed before the fix.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest import mock

from src.utils.mcp_import_stubs import install_mcp_stubs

install_mcp_stubs()

import src.server as server  # noqa: E402
from src.utils import destructive_hook  # noqa: E402
from src.utils.execution_lifecycle import classify_operation_risk  # noqa: E402

FUSE_SOURCE = "-- @mcp-fuse\n-- probe\n"


class _Sandbox(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.prefs = os.path.join(self.root, "prefs.json")
        env = mock.patch.dict(os.environ, {"DAVINCI_RESOLVE_MCP_MEDIA_ANALYSIS_PREFS": self.prefs})
        env.start()
        self.addCleanup(env.stop)
        fake_paths = {
            "fusion_dir": os.path.join(self.root, "Fusion"),
            "fuses_dir": os.path.join(self.root, "Fuses"),
            "scripts_root": os.path.join(self.root, "Scripts"),
            "scripts_categories": ("Edit", "Color", "Deliver", "Comp", "Tool", "Utility", "Views"),
            "dctl_dir": os.path.join(self.root, "LUT"),
            "aces_idt_dir": os.path.join(self.root, "ACES", "IDT"),
            "aces_odt_dir": os.path.join(self.root, "ACES", "ODT"),
        }
        paths = mock.patch("src.server.get_resolve_plugin_paths", return_value=fake_paths)
        paths.start()
        self.addCleanup(paths.stop)
        self.addCleanup(self.tmp.cleanup)
        self._set_prefs(safe_mode=False)

    def _set_prefs(self, *, safe_mode: bool, tokens: bool = True) -> None:
        with open(self.prefs, "w", encoding="utf-8") as fh:
            json.dump({"destructive": {"safe_mode": safe_mode, "require_confirm_token": tokens,
                                       "audit_log": False, "operation_log": False}}, fh)

    def _fuse(self, name: str) -> str:
        return os.path.join(self.root, "Fuses", f"{name}.fuse")

    def _read(self, path: str) -> str:
        with open(path, encoding="utf-8") as fh:
            return fh.read()

    def assertNeedsToken(self, result) -> str:
        self.assertEqual(result.get("status"), "confirmation_required", result)
        return result["confirm_token"]

    def assertSafeModeBlocked(self, result) -> None:
        self.assertFalse(result.get("success"), result)
        self.assertTrue((result.get("security") or {}).get("blocked"), result)


class RatingsTest(unittest.TestCase):
    def test_installs_and_upload_are_high(self) -> None:
        for tool, action, params in (
            ("fuse_plugin", "install", {}),
            ("dctl", "install", {}),
            ("script_plugin", "install", {}),
            ("script_plugin", "safe_install_extension", {}),
            ("script_plugin", "probe_fuse_lifecycle", {"install": True}),
            ("script_plugin", "probe_dctl_lifecycle", {"install": "true"}),
            ("script_plugin", "probe_script_lifecycle", {"install": 1}),
            ("render", "quick_export", {"preset": "YouTube", "params": {"EnableUpload": True}}),
        ):
            with self.subTest(tool=tool, action=action):
                self.assertEqual(classify_operation_risk(tool, action, params).level.value, "high")
                self.assertTrue(destructive_hook.is_destructive(tool, action, params))

    def test_reads_and_plain_renders_keep_their_rating(self) -> None:
        self.assertEqual(classify_operation_risk(
            "script_plugin", "probe_fuse_lifecycle", {}).level.value, "low")
        self.assertEqual(classify_operation_risk(
            "render", "quick_export", {"preset": "H.264", "params": {"EnableUpload": False}}).level.value,
            "medium")
        self.assertEqual(classify_operation_risk("render", "safe_quick_export", {}).level.value, "medium")


class InstallTokenTest(_Sandbox):
    def test_every_install_needs_a_token_and_writes_nothing_without_one(self) -> None:
        calls = (
            (server.fuse_plugin, "install", {"name": "GateFuse", "source": FUSE_SOURCE}),
            (server.dctl, "install", {"name": "GateDctl", "source": "// @mcp-dctl\n", "category": "lut"}),
            (server.script_plugin, "install", {"name": "GateScript", "source": "print(1)",
                                               "category": "Utility", "language": "py"}),
            (server.script_plugin, "safe_install_extension", {
                "extension_type": "fuse", "name": "_mcp_gate", "source": FUSE_SOURCE}),
        )
        def files():
            return {os.path.join(d, f) for d, _, names in os.walk(self.root) for f in names}

        for tool, action, params in calls:
            with self.subTest(action=f"{tool.__name__}.{action}"):
                before = files()
                token = self.assertNeedsToken(tool(action, dict(params)))
                self.assertEqual(files(), before)
                done = tool(action, {**params, "confirm_token": token})
                self.assertTrue(done.get("success"), done)
                self.assertTrue(os.path.isfile(done["path"]), done)

    def test_a_token_for_one_source_does_not_install_another(self) -> None:
        token = self.assertNeedsToken(server.fuse_plugin("install", {"name": "Swap", "source": FUSE_SOURCE}))
        swapped = server.fuse_plugin("install", {"name": "Swap", "source": "-- other\n", "confirm_token": token})
        self.assertFalse(swapped.get("success"), swapped)
        self.assertFalse(os.path.exists(self._fuse("Swap")))

    def test_the_operator_can_switch_tokens_off(self) -> None:
        self._set_prefs(safe_mode=False, tokens=False)
        done = server.fuse_plugin("install", {"name": "NoToken", "source": FUSE_SOURCE})
        self.assertTrue(done.get("success"), done)

    def test_a_dry_run_safe_install_still_previews_without_a_token(self) -> None:
        result = server.script_plugin("safe_install_extension", {
            "extension_type": "fuse", "name": "_mcp_dry", "source": FUSE_SOURCE, "dry_run": True})
        self.assertTrue(result.get("would_install"), result)


class InstallSafeModeTest(_Sandbox):
    def test_safe_mode_blocks_installs_and_probe_installs(self) -> None:
        self._set_prefs(safe_mode=True)
        for tool, action, params in (
            (server.fuse_plugin, "install", {"name": "Blocked", "source": FUSE_SOURCE}),
            (server.script_plugin, "safe_install_extension", {
                "extension_type": "fuse", "name": "_mcp_blocked", "source": FUSE_SOURCE}),
            (server.script_plugin, "probe_fuse_lifecycle", {"install": True}),
        ):
            with self.subTest(action=action):
                self.assertSafeModeBlocked(tool(action, params))
        self.assertFalse(os.path.isdir(os.path.join(self.root, "Fuses")))

    def test_a_probe_without_install_still_runs_in_safe_mode(self) -> None:
        self._set_prefs(safe_mode=True)
        result = server.script_plugin("probe_fuse_lifecycle", {})
        self.assertNotIn("install", result)
        self.assertTrue(result.get("validation"), result)

    def test_an_override_plus_a_token_runs_the_whole_probe(self) -> None:
        self._set_prefs(safe_mode=True)
        params = {"install": True, "allow_risky_operation": True}
        token = self.assertNeedsToken(server.script_plugin("probe_fuse_lifecycle", dict(params)))
        result = server.script_plugin("probe_fuse_lifecycle", {**params, "confirm_token": token})
        self.assertTrue(result["install"].get("success"), result)
        self.assertTrue(result["remove"].get("success"), result)
        self.assertFalse(os.path.exists(self._fuse("_mcp_fuse_lifecycle_probe")))


class ProbeKeepsExistingFilesTest(_Sandbox):
    def _confirmed(self, action: str, params):
        token = self.assertNeedsToken(server.script_plugin(action, dict(params)))
        return server.script_plugin(action, {**params, "confirm_token": token})

    def test_a_probe_never_replaces_then_deletes_an_existing_file(self) -> None:
        os.makedirs(os.path.join(self.root, "Fuses"))
        mine = self._fuse("_mcp_fuse_lifecycle_probe")
        with open(mine, "w", encoding="utf-8") as fh:
            fh.write("-- @mcp-fuse\n-- the user's own work\n")
        result = self._confirmed("probe_fuse_lifecycle", {"install": True})
        self.assertFalse(result["install"].get("success"), result)
        self.assertIsNone(result.get("remove"), result)
        self.assertEqual(self._read(mine), "-- @mcp-fuse\n-- the user's own work\n")

    def test_overwrite_true_replaces_but_cleanup_keeps_a_file_it_did_not_create(self) -> None:
        os.makedirs(os.path.join(self.root, "Fuses"))
        mine = self._fuse("_mcp_fuse_lifecycle_probe")
        with open(mine, "w", encoding="utf-8") as fh:
            fh.write("-- @mcp-fuse\n-- older\n")
        result = self._confirmed("probe_fuse_lifecycle", {"install": True, "overwrite": True})
        self.assertTrue(result["install"].get("success"), result)
        self.assertIsNone(result.get("remove"), result)
        self.assertTrue(os.path.exists(mine))

    def test_a_probe_removes_the_file_it_created(self) -> None:
        for action, params in (("probe_fuse_lifecycle", {"install": True}),
                               ("probe_dctl_lifecycle", {"install": True}),
                               ("probe_script_lifecycle", {"install": True, "language": "lua"})):
            with self.subTest(action=action):
                result = self._confirmed(action, params)
                self.assertTrue(result["install"].get("success"), result)
                self.assertTrue(result["remove"].get("success"), result)
                self.assertFalse(os.path.exists(result["install"]["path"]))


class _FakeProject:
    def __init__(self) -> None:
        self.calls = []

    def RenderWithQuickExport(self, preset, params=None):
        self.calls.append((preset, params))
        folder = (params or {}).get("TargetDir")
        if folder:
            with open(os.path.join(folder, "export.dat"), "wb") as handle:
                handle.write(b"exported")
        return {"status": "ok"}

    def GetQuickExportRenderPresets(self):
        return ["YouTube", "H.264"]


class CompoundQuickExportTest(_Sandbox):
    def _render(self, params):
        proj = self.proj
        with mock.patch.object(server, "_check", return_value=(mock.Mock(), proj, None)):
            return server.render("quick_export", params)

    def setUp(self) -> None:
        super().setUp()
        self.proj = _FakeProject()

    def test_upload_needs_a_token_naming_preset_and_destination(self) -> None:
        params = {"preset": "YouTube", "params": {"EnableUpload": True, "TargetDir": self.root}}
        first = self._render(dict(params))
        token = self.assertNeedsToken(first)
        self.assertEqual(self.proj.calls, [])
        preview = first["preview"]
        self.assertEqual(preview["preset"], "YouTube")
        self.assertIn("YouTube", preview["upload_destination"])
        self.assertEqual(preview["target_dir"], self.root)
        done = self._render({**params, "confirm_token": token})
        self.assertEqual(self.proj.calls, [("YouTube", {"EnableUpload": True, "TargetDir": self.root})], done)

    def test_a_token_for_one_preset_does_not_upload_to_another(self) -> None:
        token = self.assertNeedsToken(self._render({"preset": "YouTube", "params": {"EnableUpload": True}}))
        other = self._render({"preset": "Vimeo", "params": {"EnableUpload": True}, "confirm_token": token})
        self.assertFalse(other.get("success"), other)
        self.assertEqual(self.proj.calls, [])

    def test_safe_mode_blocks_an_upload(self) -> None:
        self._set_prefs(safe_mode=True)
        self.assertSafeModeBlocked(self._render({"preset": "YouTube", "params": {"EnableUpload": True}}))
        self.assertEqual(self.proj.calls, [])

    def test_a_local_quick_export_needs_no_token(self) -> None:
        self._set_prefs(safe_mode=True)
        out = self._render({"preset": "H.264", "params": {"TargetDir": self.root}})
        self.assertEqual(self.proj.calls, [("H.264", {"TargetDir": self.root})], out)


class GranularQuickExportTest(_Sandbox):
    def setUp(self) -> None:
        super().setUp()
        from src.granular import project as granular_project

        self.module = granular_project
        self.proj = _FakeProject()
        resolve = mock.Mock()
        resolve.GetProjectManager.return_value.GetCurrentProject.return_value = self.proj
        patcher = mock.patch.object(granular_project, "get_resolve", return_value=resolve)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_upload_needs_a_token_and_safe_mode_blocks_it(self) -> None:
        tool = self.module.render_with_quick_export
        first = tool(preset_name="YouTube", enable_upload=True)
        token = self.assertNeedsToken(first)
        self.assertEqual(self.proj.calls, [])
        self.assertIn("YouTube", first["preview"]["upload_destination"])
        done = tool(preset_name="YouTube", enable_upload=True, confirm_token=token)
        self.assertTrue(done.get("success"), done)
        self.assertEqual(self.proj.calls, [("YouTube", {"EnableUpload": True})])

        self._set_prefs(safe_mode=True)
        blocked = tool(preset_name="YouTube", enable_upload=True)
        self.assertSafeModeBlocked(blocked)
        self.assertEqual(len(self.proj.calls), 1)

    def test_a_local_quick_export_runs_in_safe_mode(self) -> None:
        self._set_prefs(safe_mode=True)
        done = self.module.render_with_quick_export(preset_name="H.264", target_dir=self.root)
        self.assertTrue(done.get("success"), done)
        self.assertEqual(self.proj.calls, [("H.264", {"TargetDir": self.root})])


if __name__ == "__main__":
    unittest.main()
