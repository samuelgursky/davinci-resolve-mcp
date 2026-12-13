"""`dry_run` has one meaning, whichever way the caller spells it.

The safety wrapper used to accept `dryRun` as well as `dry_run` while most
handlers read only `dry_run`. A `dryRun: true` call was therefore treated as a
preview by the wrapper (no safe-mode gate, no archive, no lock check) and then
executed for real by the handler. The spelling is now normalised once, before
any guard reads the params, and a dry run the action cannot honour is refused.

No Resolve required.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from src.utils import destructive_hook


class _HookState(unittest.TestCase):
    def setUp(self) -> None:
        self.saved = (
            destructive_hook._PROVIDER,
            destructive_hook._PREFERENCE_PROVIDER,
            destructive_hook._PENDING_CONFIRM_CHECK,
            destructive_hook._TIMELINE_LOCK_CHECK,
        )
        self.tmp = tempfile.TemporaryDirectory()
        audit = os.path.join(self.tmp.name, "audit.jsonl")
        prefs = {
            "destructive.safe_mode": False,
            "destructive.audit_log": True,
            "destructive.audit_log_path": audit,
        }
        destructive_hook.register_preference_provider(prefs.get)
        destructive_hook.register_project_root_provider(lambda: None)
        destructive_hook._PENDING_CONFIRM_CHECK = None
        destructive_hook._TIMELINE_LOCK_CHECK = None

    def tearDown(self) -> None:
        (
            destructive_hook._PROVIDER,
            destructive_hook._PREFERENCE_PROVIDER,
            destructive_hook._PENDING_CONFIRM_CHECK,
            destructive_hook._TIMELINE_LOCK_CHECK,
        ) = self.saved
        self.tmp.cleanup()

    @staticmethod
    def _counting_tool(tool: str, mutations: list):
        """A handler shaped like the real ones: it reads only `dry_run`."""

        @destructive_hook.destructive_op(tool)
        def handler(action: str, params=None):
            p = params or {}
            if p.get("dry_run") is True:
                return {"success": True, "dry_run": True}
            mutations.append((tool, action))
            return {"success": True}

        return handler


class EverySpellingIsAPreview(_HookState):
    def test_every_native_dry_run_action_mutates_nothing_under_either_spelling(self) -> None:
        mutations: list = []
        for tool, action in sorted(destructive_hook.NATIVE_DRY_RUN_ACTIONS):
            handler = self._counting_tool(tool, mutations)
            for spelling in ("dry_run", "dryRun"):
                for value in (True, "true", "1", 1):
                    with self.subTest(action=f"{tool}.{action}", spelling=spelling, value=value):
                        result = handler(action, {spelling: value})
                        self.assertTrue(result.get("dry_run"), result)
        self.assertEqual(mutations, [])

    def test_the_handler_sees_one_canonical_key(self) -> None:
        seen: list = []

        @destructive_hook.destructive_op("timeline")
        def handler(action: str, params=None):
            seen.append(dict(params or {}))
            return {"success": True, "dry_run": True}

        handler("apply_look_to_items", {"dryRun": "yes", "item_ids": ["a"]})
        self.assertEqual(seen, [{"dry_run": True, "item_ids": ["a"]}])


class AmbiguousRequestsAreRefused(_HookState):
    def test_conflicting_spellings_refuse_before_the_handler(self) -> None:
        mutations: list = []
        handler = self._counting_tool("timeline", mutations)
        for params in (
            {"dry_run": False, "dryRun": True},
            {"dry_run": True, "dryRun": "false"},
        ):
            with self.subTest(params=params):
                result = handler("apply_look_to_items", params)
                self.assertFalse(result["success"])
                self.assertEqual(result["error"]["code"], "DRY_RUN_INVALID")
                self.assertFalse(result["executed"])
        self.assertEqual(mutations, [])

    def test_agreeing_spellings_are_one_request(self) -> None:
        mutations: list = []
        handler = self._counting_tool("timeline", mutations)
        result = handler("apply_look_to_items", {"dry_run": True, "dryRun": "true"})
        self.assertTrue(result["dry_run"])
        self.assertEqual(mutations, [])

    def test_a_value_that_is_not_clearly_true_or_false_refuses(self) -> None:
        mutations: list = []
        handler = self._counting_tool("timeline", mutations)
        for value in ("maybe", "", 2, 0.5, [], {}):
            for spelling in ("dry_run", "dryRun"):
                with self.subTest(spelling=spelling, value=value):
                    result = handler("apply_look_to_items", {spelling: value})
                    self.assertEqual(result["error"]["code"], "DRY_RUN_INVALID", result)
        self.assertEqual(mutations, [])


class ADryRunNobodyHonoursIsRefused(_HookState):
    def test_unregistered_actions_refuse_a_dry_run_instead_of_running(self) -> None:
        """Lifecycle probes install files and checked exports write them; none
        of them reads dry_run, so a dry run would have been a real run."""
        calls: list = []
        for tool, action in (
            ("script_plugin", "probe_fuse_lifecycle"),
            ("script_plugin", "probe_dctl_lifecycle"),
            ("script_plugin", "probe_script_lifecycle"),
            ("timeline", "export_timeline_checked"),
            ("timeline", "get_current"),
        ):
            @destructive_hook.destructive_op(tool)
            def handler(action: str, params=None, _tool=tool):
                calls.append((_tool, action))
                return {"success": True}

            for spelling in ("dry_run", "dryRun"):
                with self.subTest(action=f"{tool}.{action}", spelling=spelling):
                    result = handler(action, {spelling: True, "install": True})
                    self.assertEqual(result["error"]["code"], "DRY_RUN_UNAVAILABLE", result)
                    self.assertFalse(result["executed"])
        self.assertEqual(calls, [])

    def test_an_unknown_action_still_gets_its_own_answer(self) -> None:
        calls: list = []

        @destructive_hook.destructive_op("timeline")
        def handler(action: str, params=None):
            calls.append(action)
            return {"success": False, "error": "Unknown timeline action"}

        handler("no_such_action", {"dry_run": True})
        self.assertEqual(calls, ["no_such_action"])


class AdvertisedDryRunsAreHonoured(unittest.TestCase):
    def test_every_action_documenting_dry_run_is_registered_as_honouring_it(self) -> None:
        """A tool docstring that lists `dry_run?` for an action the wrapper
        refuses (or, before, an action that ignored it) tells callers a preview
        exists where none does."""
        import ast
        import re

        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src", "server.py")
        with open(path, encoding="utf-8") as handle:
            tree = ast.parse(handle.read())
        advertised = set()
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            tools = [d.args[0].value for d in node.decorator_list
                     if isinstance(d, ast.Call) and getattr(d.func, "id", "") == "_destructive_op"]
            tool = tools[0] if tools else ("media_analysis" if node.name == "media_analysis" else None)
            if not tool:
                continue
            for line in (ast.get_docstring(node) or "").splitlines():
                match = re.match(r"\s*([a-z_0-9]+)\(([^)]*)\)", line)
                if match and re.search(r"\bdry_?[rR]un\b", match.group(2)):
                    advertised.add((tool, match.group(1)))
        self.assertTrue(advertised, "found no documented dry_run parameters; the pattern needs updating")
        unhonoured = sorted(f"{t}.{a}" for t, a in advertised - destructive_hook.NATIVE_DRY_RUN_ACTIONS)
        self.assertEqual(unhonoured, [], "documented dry_run with no native dry-run path")


class RealRunsStillRun(_HookState):
    def test_dry_run_false_with_a_confirm_token_reaches_the_handler(self) -> None:
        import src.server as server

        token = server._CONFIRM_TOKEN_STORE.issue(action="any", params={}, preview={})["confirm_token"]
        mutations: list = []
        handler = self._counting_tool("timeline_markers", mutations)
        for spelling in ("dry_run", "dryRun"):
            for value in (False, "false", "0", 0):
                with self.subTest(spelling=spelling, value=value):
                    result = handler("add", {spelling: value, "frame": 12, "confirm_token": token})
                    self.assertTrue(result["success"], result)
        self.assertEqual(len(mutations), 8)

    def test_a_call_without_dry_run_is_passed_through_unchanged(self) -> None:
        seen: list = []

        @destructive_hook.destructive_op("timeline")
        def handler(action: str, params=None):
            seen.append(params)
            return {"success": True}

        params = {"item_ids": ["a"]}
        handler("get_current", params)
        self.assertIs(seen[0], params)


class RealHandlers(_HookState):
    """The same rules, through the server's own tool functions."""

    def test_lifecycle_probes_with_a_dry_run_install_nothing(self) -> None:
        import src.server as server

        with mock.patch.object(server, "_probe_fuse_lifecycle") as fuse, \
                mock.patch.object(server, "_probe_dctl_lifecycle") as dctl, \
                mock.patch.object(server, "_probe_script_lifecycle") as script:
            for action in ("probe_fuse_lifecycle", "probe_dctl_lifecycle", "probe_script_lifecycle"):
                with self.subTest(action=action):
                    result = server.script_plugin(action, {"install": True, "dryRun": True})
                    self.assertEqual(result["error"]["code"], "DRY_RUN_UNAVAILABLE")
        fuse.assert_not_called()
        dctl.assert_not_called()
        script.assert_not_called()

    def test_organize_clips_dry_run_creates_no_bins(self) -> None:
        import src.server as server

        class Folder:
            def __init__(self, name):
                self.name, self.subs = name, []

            def GetName(self):
                return self.name

            def GetSubFolderList(self):
                return list(self.subs)

        class Clip:
            def GetUniqueId(self):
                return "clip-1"

            def GetName(self):
                return "clip"

        writes: list = []
        root = Folder("Master")

        class MediaPool:
            def GetRootFolder(self):
                return root

            def GetSelectedClips(self):
                return [Clip()]

            def AddSubFolder(self, parent, name):
                writes.append(("AddSubFolder", name))
                sub = Folder(name)
                parent.subs.append(sub)
                return sub

            def MoveClips(self, clips, target):
                writes.append(("MoveClips", target.GetName()))
                return True

        mp = MediaPool()
        result = server._organize_clips(mp, root, {
            "target_path": "Master/Selects/Day 1", "create_missing": True,
            "selected": True, "dry_run": True,
        })
        self.assertTrue(result["success"], result)
        self.assertEqual(writes, [])
        self.assertEqual(result["would_create_folders"], ["Master/Selects", "Master/Selects/Day 1"])

        # Control: without dry_run the bins are made and the clips moved.
        result = server._organize_clips(mp, root, {
            "target_path": "Master/Selects/Day 1", "create_missing": True, "selected": True,
        })
        self.assertTrue(result["success"], result)
        self.assertEqual(writes, [("AddSubFolder", "Selects"), ("AddSubFolder", "Day 1"),
                                  ("MoveClips", "Day 1")])

    def test_a_batch_job_dry_run_is_refused_not_started(self) -> None:
        """start_batch_job overwrote dry_run with False and created a real job
        while the wrapper had waved the call through as a preview."""
        import src.server as server

        with mock.patch.object(server, "create_media_analysis_batch_job") as create:
            result = server._media_analysis_sync("start_batch_job", {"dryRun": True, "target": {"type": "file", "path": "/x.mov"}})
        self.assertEqual(result["error"]["code"], "DRY_RUN_UNAVAILABLE", result)
        create.assert_not_called()


if __name__ == "__main__":
    unittest.main()
