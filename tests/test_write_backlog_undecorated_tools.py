"""Tools that write carry the hook, and the version chain's own writers are gated.

Nine tools that write had no `@_destructive_op`, so safe mode, the dry-run
refusal and the audit log never saw their writes. Among them was
`timeline_versioning.prune`, which deletes the archive copies every recovery
path looks for first, and `project_manager_folders.delete`, which removes a
Project Manager folder with the projects in it. The ratchet's name pattern did
not match `prune` or `rollback` either, so neither was even on the backlog.

`prune` also never removed anything: it called `DeleteTimelines` on the Project,
which has no such method (it is a MediaPool method), so the bin copy stayed
while the database said it had been collapsed.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import unittest
from unittest import mock

from src.utils import destructive_hook, timeline_brain_db, timeline_versioning
from src.utils.execution_lifecycle import classify_operation_risk
from tests import test_write_enforcement_ratchet as ratchet
from tests._fake_drt import write_drt


class RatchetPatternTest(unittest.TestCase):
    def test_widened_verbs_are_write_style(self) -> None:
        for name in ("prune_things", "rollback", "unlink_proxy", "expand_buses", "patch_db"):
            with self.subTest(name=name):
                self.assertTrue(ratchet.WRITE_STYLE.match(name))

    def test_an_unregistered_prune_action_fails_the_ratchet(self) -> None:
        """Mutation check: a fake unrated `prune_things` write is reported as new."""
        case = ratchet.WriteEnforcementRatchetTest()
        case.tools = dict(ratchet._tools())
        decorated, actions = case.tools["timeline_versioning"]
        case.tools["timeline_versioning"] = (decorated, set(actions) | {"prune_things"})
        case.registry = destructive_hook.DESTRUCTIVE_ACTIONS_BY_TOOL
        self.assertIn("timeline_versioning.prune_things",
                      case._unrated() - ratchet.UNRATED_WRITE_BACKLOG)


class RatingsTest(unittest.TestCase):
    def test_prune_and_folder_delete_are_high(self) -> None:
        for tool, action in (("timeline_versioning", "prune"), ("project_manager_folders", "delete")):
            with self.subTest(action=f"{tool}.{action}"):
                risk = classify_operation_risk(tool, action, {})
                self.assertTrue(risk.recognised)
                self.assertEqual(risk.level.value, "high")
                self.assertIn(action, destructive_hook.DESTRUCTIVE_ACTIONS_BY_TOOL[tool])

    def test_version_chain_writers_never_archive_the_working_timeline(self) -> None:
        for action in ("archive_current", "rollback", "prune"):
            self.assertIn(("timeline_versioning", action),
                          destructive_hook.NON_MUTATING_TIMELINE_ACTIONS)


class _GateBase(unittest.TestCase):
    def setUp(self) -> None:
        self.saved = (destructive_hook._PROVIDER, destructive_hook._PREFERENCE_PROVIDER,
                      destructive_hook._PENDING_CONFIRM_CHECK)
        self.tmp = tempfile.TemporaryDirectory()
        self.audit = os.path.join(self.tmp.name, "audit.jsonl")
        self._prefs(safe_mode=False)
        destructive_hook.register_project_root_provider(lambda: None)

    def tearDown(self) -> None:
        (destructive_hook._PROVIDER, destructive_hook._PREFERENCE_PROVIDER,
         destructive_hook._PENDING_CONFIRM_CHECK) = self.saved
        timeline_brain_db.close_all()  # Windows cannot delete an open SQLite file
        self.tmp.cleanup()

    def _prefs(self, *, safe_mode: bool) -> None:
        values = {
            "destructive.safe_mode": safe_mode,
            "destructive.audit_log": True,
            "destructive.audit_log_path": self.audit,
        }
        destructive_hook.register_preference_provider(values.get)

    def _audit_rows(self):
        if not os.path.exists(self.audit):
            return []
        with open(self.audit, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]


class PruneGateTest(_GateBase):
    def _call(self, params, *, token_required=True):
        from src import server
        ctx = (mock.Mock(), mock.Mock(), self.tmp.name, "Show")
        prune = mock.Mock(return_value={"success": True, "pruned": 2})
        plan = mock.Mock(return_value={"total": 5, "kept": 3, "to_prune": [
            {"version": 1, "archived_timeline_name": "Cut_archived_v01"},
            {"version": 2, "archived_timeline_name": "Cut_archived_v02"}]})
        with mock.patch.object(server, "get_resolve", return_value=mock.Mock()), \
                mock.patch.object(server, "_destructive_versioning_provider", return_value=ctx), \
                mock.patch.object(server, "_confirm_token_required", return_value=token_required), \
                mock.patch.object(server._timeline_versioning, "prune_archived_versions", prune), \
                mock.patch.object(server._timeline_versioning, "plan_prune", plan):
            result = server.timeline_versioning("prune", params)
        return result, prune

    def test_safe_mode_blocks_prune_with_an_audit_row(self) -> None:
        self._prefs(safe_mode=True)
        result, prune = self._call({"timeline_name": "Cut", "keep_n": 3})
        prune.assert_not_called()
        self.assertFalse(result.get("success"), result)
        rows = self._audit_rows()
        self.assertTrue(any(r.get("action") == "prune" and r.get("status") == "blocked"
                            for r in rows), rows)

    def test_first_call_returns_a_token_and_prunes_nothing(self) -> None:
        result, prune = self._call({"timeline_name": "Cut", "keep_n": 3})
        prune.assert_not_called()
        self.assertIn("confirm_token", json.dumps(result), result)
        self.assertIn("Cut_archived_v01", json.dumps(result))

    def test_gate_off_prunes_and_is_audited(self) -> None:
        result, prune = self._call({"timeline_name": "Cut", "keep_n": 3}, token_required=False)
        prune.assert_called_once()
        self.assertTrue(result.get("success"), result)
        self.assertTrue(any(r.get("action") == "prune" and r.get("status") == "allowed"
                            for r in self._audit_rows()))


class FolderDeleteGateTest(_GateBase):
    def test_safe_mode_blocks_folder_delete(self) -> None:
        from src import server
        self._prefs(safe_mode=True)
        pm = mock.Mock()
        resolve = mock.Mock()
        resolve.GetProjectManager.return_value = pm
        with mock.patch.object(server, "get_resolve", return_value=resolve):
            result = server.project_manager_folders("delete", {"name": "Client"})
        pm.DeleteFolder.assert_not_called()
        self.assertFalse(result.get("success"), result)

    def test_read_actions_pass_through_unannotated(self) -> None:
        """Control: decorating the tool changes nothing for a read."""
        from src import server
        self._prefs(safe_mode=True)
        pm = mock.Mock()
        pm.GetCurrentFolder.return_value = "Root"
        resolve = mock.Mock()
        resolve.GetProjectManager.return_value = pm
        with mock.patch.object(server, "get_resolve", return_value=resolve):
            result = server.project_manager_folders("get_current", {})
        self.assertNotIn("_security", result)
        self.assertEqual(self._audit_rows(), [])


class _Timeline:
    def __init__(self, name):
        self.name = name

    def GetName(self):
        return self.name

    def GetTrackCount(self, kind):
        return 0

    def Export(self, path, kind):
        write_drt(path, self.name)
        return True


class _Project:
    """A project whose MediaPool really removes timelines; the Project has no
    DeleteTimelines, as in Resolve."""

    def __init__(self, names):
        self.timelines = [_Timeline(n) for n in names]
        pool = mock.Mock(spec=["DeleteTimelines"])
        pool.DeleteTimelines.side_effect = self._delete
        self.pool = pool

    def _delete(self, tls):
        for tl in tls:
            self.timelines.remove(tl)
        return True

    def GetMediaPool(self):
        return self.pool

    def GetTimelineCount(self):
        return len(self.timelines)

    def GetTimelineByIndex(self, i):
        return self.timelines[i - 1]


class PruneRemovesFromTheBinTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        timeline_brain_db.connect(self.root)
        with timeline_brain_db.transaction(self.root) as txn:
            for v in range(1, 5):
                txn.execute(
                    "INSERT INTO timeline_versions (timeline_name, version, created_at, "
                    "archived_timeline_name, archived_bin_path) VALUES (?, ?, ?, ?, ?)",
                    ("Cut", v, "2026-12-08T00:00:00Z", f"Cut_archived_v{v:02d}", "Archive"),
                )

    def tearDown(self) -> None:
        timeline_brain_db.close_all() if hasattr(timeline_brain_db, "close_all") else None
        self.tmp.cleanup()

    def test_plan_lists_the_versions_prune_will_take(self) -> None:
        plan = timeline_versioning.plan_prune(project_root=self.root, timeline_name="Cut", keep_n=2)
        self.assertEqual([r["version"] for r in plan["to_prune"]], [2, 1])

    def test_prune_deletes_through_the_media_pool_and_reads_it_back(self) -> None:
        project = _Project([f"Cut_archived_v{v:02d}" for v in range(1, 5)] + ["Cut"])
        out = timeline_versioning.prune_archived_versions(
            resolve=None, project=project, project_root=self.root, timeline_name="Cut", keep_n=2)
        self.assertEqual(out["pruned"], 2, out)
        self.assertTrue(all(d["deleted_from_bin"] for d in out["details"]), out)
        names = [t.GetName() for t in project.timelines]
        self.assertNotIn("Cut_archived_v01", names)
        self.assertIn("Cut_archived_v04", names)
        self.assertTrue(all(re.search(r"\.drt$", d["exported_to"]) for d in out["details"]))


if __name__ == "__main__":
    unittest.main()
