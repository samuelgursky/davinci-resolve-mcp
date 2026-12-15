"""Archive copies are found by id, checked before they are deleted, and rolled back to as asked.

The version chain is what a person falls back on after a bad edit, so each way it
could delete, restore or skip the wrong timeline is pinned here against a fake
project that behaves as Resolve does: duplicating switches the current timeline,
names need not be unique, and a True from an export proves nothing.
"""
from __future__ import annotations

import ast
import itertools
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src.utils import actor_identity, analysis_runs, client_session, destructive_hook, timeline_brain_db
from src.utils import timeline_versioning as tv
from src.utils.timeline_archive_check import drt_problem
from tests._fake_drt import write_drt

ROOT = Path(__file__).resolve().parents[1]


class Clip:
    def __init__(self, media="m", start=0, end=10):
        self.media, self.start, self.end = media, start, end

    def GetMediaPoolItem(self):
        return mock.Mock(spec=["GetUniqueId"], GetUniqueId=lambda: self.media)

    def GetUniqueId(self):
        return f"item-{self.media}-{self.start}"

    def GetStart(self):
        return self.start

    def GetEnd(self):
        return self.end


class Timeline:
    ids = itertools.count(1)

    def __init__(self, project, name, clips=2, *, uid="auto"):
        self.project, self.name = project, name
        self.uid = f"tl-{next(self.ids)}" if uid == "auto" else uid
        self.clips = [Clip(start=i * 10, end=i * 10 + 10) for i in range(clips)]
        self.export = "good"

    def GetName(self):
        return self.name

    def GetUniqueId(self):
        return self.uid

    def GetTrackCount(self, kind):
        return 1 if kind == "video" else 0

    def GetItemListInTrack(self, kind, index):
        return list(self.clips) if kind == "video" else []

    def GetSetting(self, key):
        return "29.97 DF" if key == "timelineFrameRate" else None

    def GetStartFrame(self):
        return 0

    def DuplicateTimeline(self, name):
        if any(t.name == name for t in self.project.timelines):
            raise AssertionError(f"Resolve would stop on a dialog: {name!r} is taken")
        copy = Timeline(self.project, name, len(self.clips),
                        uid=None if self.project.no_ids else "auto")
        self.project.timelines.append(copy)
        self.project.current = copy
        return copy

    def Export(self, path, kind):
        if self.export == "none":
            return True
        if self.export == "empty":
            open(path, "wb").close()
            return True
        if self.export == "garbage":
            Path(path).write_bytes(b"not an archive")
            return True
        write_drt(path, self.name, [("video", len(self.clips) - (self.export == "short"))])
        return True


class Project:
    def __init__(self, *names, no_ids=False):
        self.no_ids = no_ids
        self.timelines = [Timeline(self, n, uid=None if no_ids else "auto") for n in names]
        self.current = self.timelines[0]
        self.deleted, self.imported = [], []
        archive = mock.Mock(spec=["GetName"], GetName=lambda: "Archive")
        root = mock.Mock(spec=["GetSubFolderList"], GetSubFolderList=lambda: [archive])
        self.pool = mock.Mock(spec=["GetRootFolder", "GetCurrentFolder", "SetCurrentFolder",
                                    "DeleteTimelines", "ImportTimelineFromFile"])
        self.pool.GetRootFolder.return_value = root
        self.pool.SetCurrentFolder.return_value = True
        self.pool.DeleteTimelines.side_effect = self._delete
        self.pool.ImportTimelineFromFile.side_effect = self._import

    def _delete(self, timelines):
        for tl in timelines:
            self.deleted.append(tl)
            self.timelines.remove(tl)
        return True

    def _import(self, path):
        self.imported.append(path)
        tl = Timeline(self, Path(path).stem)
        self.timelines.append(tl)
        return tl

    def add(self, name, clips=2, *, first=False, uid="auto"):
        tl = Timeline(self, name, clips, uid=None if self.no_ids else uid)
        self.timelines.insert(0 if first else len(self.timelines), tl)
        return tl

    def named(self, name):
        return [t for t in self.timelines if t.name == name]

    def GetMediaPool(self):
        return self.pool

    def GetCurrentTimeline(self):
        return self.current

    def SetCurrentTimeline(self, tl):
        self.current = tl
        return True

    def GetTimelineCount(self):
        return len(self.timelines)

    def GetTimelineByIndex(self, index):
        return self.timelines[index - 1]


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(timeline_brain_db.close_all)  # runs first: Windows keeps open files
        self.root = tmp.name
        analysis_runs._reset_for_test()
        self.addCleanup(analysis_runs._reset_for_test)
        instance = actor_identity.get_instance()
        self.addCleanup(actor_identity.set_instance, instance)
        self.project = Project("Edit")

    def archive(self, run=None, project=None):
        out = tv.archive_current_timeline(resolve=None, project=project or self.project,
                                          project_root=self.root, analysis_run_id=run)
        self.assertTrue(out["success"], out)
        return out

    def ensure(self, run, **kw):
        return tv.ensure_versioned_before_mutation(
            resolve=None, project=self.project, project_root=self.root, analysis_run_id=run, **kw)

    def prune(self, keep_n=1, name="Edit"):
        return tv.prune_archived_versions(resolve=None, project=self.project, project_root=self.root,
                                          timeline_name=name, keep_n=keep_n)

    def rollback(self, version, name="Edit"):
        return tv.rollback_to_version(resolve=None, project=self.project, project_root=self.root,
                                      timeline_name=name, version=version)

    def versions(self, name="Edit"):
        return tv.list_timeline_versions(project_root=self.root, timeline_name=name)


class PruneTest(Case):
    def test_an_export_that_cannot_be_trusted_keeps_the_archive(self):
        for kind in ("none", "empty", "garbage", "short"):
            with self.subTest(export=kind), mock.patch(
                    "src.utils.output_paths.EXPORT_APPEAR_SECONDS", 0.1):
                self.project = Project("Edit")
                self.archive()
                self.archive()
                oldest = self.versions()[-2]
                self.project.named(oldest["archived_timeline_name"])[0].export = kind
                out = self.prune()
                self.assertEqual(self.project.deleted, [], out)
                self.assertEqual(out["pruned"], 0, out)
                kept = [r for r in out["not_pruned"] if r["version"] == oldest["version"]]
                self.assertTrue(kept and kept[0]["reason"], out)
                self.assertIsNone(self.versions()[-2]["drt_export_path"])

    def test_a_kept_archive_prunes_once_the_export_is_good(self):
        self.archive()
        self.archive()
        old = self.project.named("Edit_archived_v01")[0]
        old.export = "short"
        self.assertEqual(self.prune()["pruned"], 0)
        old.export = "good"
        self.assertEqual(self.prune()["pruned"], 1)

    def test_a_timeline_that_only_shares_the_archive_name_is_not_deleted(self):
        self.archive()
        self.archive()
        real = self.project.named("Edit_archived_v01")[0]
        stranger = self.project.add("Edit_archived_v01", 7, first=True)
        out = self.prune()
        self.assertEqual(self.project.deleted, [real], out)
        self.assertIn(stranger, self.project.timelines)
        self.assertTrue(out["details"][0]["deleted_from_bin"], out)

    def test_a_recorded_archive_that_is_gone_does_not_fall_back_to_its_name(self):
        self.archive()
        self.archive()
        self.project.timelines.remove(self.project.named("Edit_archived_v01")[0])
        self.project.add("Edit_archived_v01", 7)
        out = self.prune()
        self.assertEqual((self.project.deleted, out["pruned"]), ([], 0), out)
        self.assertTrue(out["not_pruned"][0]["reason"])

    def test_without_ids_two_of_one_name_are_both_kept(self):
        self.project = Project("Edit", no_ids=True)
        self.archive()
        self.archive()
        self.project.add("Edit_archived_v01")
        out = self.prune()
        self.assertEqual((self.project.deleted, out["pruned"]), ([], 0), out)
        self.assertIn("2 timelines", out["not_pruned"][0]["reason"])

    def test_control_without_ids_a_unique_name_is_pruned(self):
        self.project = Project("Edit", no_ids=True)
        self.archive()
        self.archive()
        out = self.prune()
        self.assertEqual([t.name for t in self.project.deleted], ["Edit_archived_v01"], out)

    def test_each_of_two_same_named_timelines_keeps_its_own_newest(self):
        first = self.project.current
        self.archive()
        self.project.current = self.project.add("Edit")
        self.archive()
        self.archive()
        out = self.prune()
        self.assertEqual([t.name for t in self.project.deleted], ["Edit_archived_v02"], out)
        plan = tv.plan_prune(project_root=self.root, timeline_name="Edit", keep_n=1)
        self.assertEqual(plan["to_prune"], [])
        self.assertEqual(self.versions()[0]["timeline_id"], first.uid)

    def test_control_a_good_export_is_pruned_and_can_be_rolled_back_to(self):
        for _ in range(3):
            self.archive()
        plan = tv.plan_prune(project_root=self.root, timeline_name="Edit", keep_n=1)
        out = self.prune()
        self.assertEqual(sorted(t.name for t in self.project.deleted),
                         ["Edit_archived_v01", "Edit_archived_v02"])
        self.assertEqual([r["version"] for r in plan["to_prune"]],
                         [r["version"] for r in out["details"]])
        self.assertTrue(all(os.path.getsize(r["exported_to"]) for r in out["details"]))
        back = self.rollback(1)
        self.assertTrue(back["success"], back)
        self.assertEqual(len(self.project.imported), 1)
        # The copy just imported is now the archive, so it is not imported twice.
        self.assertTrue(self.rollback(1)["success"])
        self.assertEqual(len(self.project.imported), 1)


class ArchiveCheckTest(Case):
    def test_a_file_resolve_exported_is_accepted_and_its_nested_timelines_are_not_counted(self):
        real = ROOT / "resolve-advanced/test/fixtures/E127_resolve_nested_export.drt"
        self.assertIsNone(drt_problem(str(real), "E57_NESTED", {"video": 2, "audio": 1, "subtitle": 0}))
        self.assertIn("video", drt_problem(str(real), "E57_NESTED", {"video": 3, "audio": 1, "subtitle": 0}))
        self.assertIn("audio", drt_problem(str(real), "E57_NESTED", {"video": 2, "audio": 0, "subtitle": 0}))

    def test_every_track_type_counts_and_a_transition_is_not_a_clip(self):
        path = os.path.join(self.root, "a.drt")
        write_drt(path, "A & B", [("video", 2), ("video", 1), ("audio", 3), ("subtitle", 4)], transitions=1)
        for video, good in ((2, False), (3, True), (5, True), (6, False)):
            problem = drt_problem(path, "A & B", {"video": video, "audio": 3, "subtitle": 4})
            self.assertEqual(problem is None, good, (video, problem))
        self.assertIsNotNone(drt_problem(path, "A & B", {"video": 3, "audio": 3, "subtitle": 5}))
        self.assertIsNotNone(drt_problem(path, "A & B", None))

    def test_of_several_timelines_in_the_file_the_named_one_is_meant(self):
        path = os.path.join(self.root, "a.drt")
        counts = {"video": 2, "audio": 0, "subtitle": 0}
        write_drt(path, "x", [("video", 2)], pool_names=["Cut", "Inside"])
        self.assertIsNone(drt_problem(path, "Cut", counts))
        write_drt(path, "x", [("video", 2)], pool_names=["Cut", "Cut"])
        self.assertIsNotNone(drt_problem(path, "Cut", counts))


class RollbackTest(Case):
    def test_the_next_version_is_not_made_up_from_the_present(self):
        self.archive()
        before = list(self.project.timelines)
        out = self.rollback(2)
        self.assertFalse(out["success"], out)
        self.assertEqual(self.project.timelines, before)
        self.assertEqual(len(self.versions()), 1)

    def test_a_missing_archive_is_reported_before_anything_is_made(self):
        self.archive()
        self.project.timelines.remove(self.project.named("Edit_archived_v01")[0])
        self.assertFalse(self.rollback(1)["success"])
        self.assertEqual(len(self.versions()), 1)

    def test_the_archive_is_restored_and_not_its_namesake(self):
        self.archive()
        self.project.named("Edit")[0].clips.append(Clip(start=90))
        self.project.add("Edit_archived_v01", 7, first=True)
        out = self.rollback(1)
        self.assertTrue(out["success"], out)
        self.assertEqual(len(self.project.current.clips), 2)
        self.assertEqual(self.project.current.name, out["restored_timeline_name"])

    def test_a_collapsed_archive_is_imported_under_a_free_name(self):
        for _ in range(2):
            self.archive()
        self.assertEqual(self.prune()["pruned"], 1)
        stranger = self.project.add("Edit_archived_v01", 7)
        out = self.rollback(1)
        self.assertTrue(out["success"], out)
        self.assertNotEqual(Path(self.project.imported[0]).stem, "Edit_archived_v01")
        self.assertEqual(self.project.named("Edit_archived_v01"), [stranger])
        folder = Path(self.versions()[0]["drt_export_path"]).parent
        self.assertEqual([p.name for p in folder.iterdir()], ["Edit_archived_v01.drt"])

    def test_two_rollbacks_in_one_second_do_not_collide(self):
        self.archive()
        with mock.patch("src.utils.timeline_versioning.time.strftime", return_value="101010"):
            first, second = self.rollback(1), self.rollback(1)
        self.assertTrue(first["success"] and second["success"], (first, second))
        self.assertNotEqual(first["restored_timeline_name"], second["restored_timeline_name"])

    def test_control_rollback_archives_the_present_first(self):
        self.archive()
        out = self.rollback(1)
        self.assertTrue(out["success"], out)
        self.assertTrue(out["archive_of_previous"]["archived"])
        self.assertEqual(out["archive_of_previous"]["version"], 2)


class ArchiveOncePerRunTest(Case):
    def test_two_timelines_of_one_name_are_both_archived(self):
        self.assertTrue(self.ensure("run")["archived"])
        self.project.current = self.project.add("Edit", 5)
        self.assertTrue(self.ensure("run")["archived"])
        self.assertFalse(self.ensure("run")["archived"])

    def test_a_version_taken_by_another_server_gets_the_next_number(self):
        tl = self.project.current
        plain = tl.DuplicateTimeline

        def racing(name):
            with timeline_brain_db.transaction(self.root) as txn:
                txn.execute("INSERT INTO timeline_versions(timeline_name, version, created_at, "
                            "archived_timeline_name, archived_bin_path) VALUES "
                            "('Edit', 1, 'now', 'elsewhere', 'Master/Archive')")
            return plain(name)

        tl.DuplicateTimeline = racing
        out = self.ensure("run")
        self.assertEqual((out["archived"], out["version"]), (True, 2), out)

    def test_frame_rate_text_with_a_drop_frame_mark_is_recorded(self):
        row = self.archive()["row_id"]
        fps = timeline_brain_db.connect(self.root).execute(
            "SELECT fps FROM timeline_versions WHERE id = ?", (row,)).fetchone()["fps"]
        self.assertEqual(fps, 29.97)

    def test_an_item_without_an_id_is_not_recorded_as_the_text_none(self):
        clip = self.project.current.clips[0]
        clip.media = None
        usage = tv.capture_timeline_clip_usage(self.project.current)
        self.assertEqual(usage[0]["media_pool_item_id"], clip.GetUniqueId())


    def test_versions_of_two_timelines_with_one_name_are_diffed_with_a_warning(self):
        self.archive()
        self.archive()
        diff = dict(project_root=self.root, timeline_name="Edit", from_version=1)
        self.assertNotIn("warning", tv.diff_versions(to_version=2, **diff))
        self.project.current = self.project.add("Edit")
        self.archive()
        self.assertIn("two different timelines", tv.diff_versions(to_version=3, **diff)["warning"])


class DiffTest(Case):
    def row(self, media, start, track=1):
        return {"media_pool_item_id": media, "track_type": "video", "track_index": track,
                "in_frame": start, "out_frame": start + 10}

    def test_a_second_use_of_a_clip_is_added_not_moved(self):
        diff = tv.compare_usage_snapshots([self.row("a", 0)], [self.row("a", 0), self.row("a", 50)])
        self.assertEqual((diff["summary"]["added"], diff["summary"]["moved"]), (1, 0))

    def test_control_a_moved_clip_is_moved(self):
        diff = tv.compare_usage_snapshots([self.row("a", 0)], [self.row("a", 50), self.row("a", 90)])
        self.assertEqual((diff["summary"]["added"], diff["summary"]["moved"]), (2, 1))

    def slip(self, before, after, **changes):
        """One placement whose first source frame was `before` and is `after`; None is a row without it."""
        return tv.compare_usage_snapshots([{**self.row("a", 0), "source_in": before, "source_out": None}],
                                          [{**self.row("a", 0), "source_in": after, "source_out": None, **changes}])

    def test_a_clip_showing_another_part_of_its_file_is_slipped(self):
        diff = self.slip(100, 112)
        self.assertEqual((diff["summary"]["slipped"], diff["source_map"]), (1, "known"))
        self.assertEqual((diff["slipped"][0]["source_in"], diff["slipped"][0]["source_in_before"]), (112, 100))
        self.assertEqual((diff["added"], diff["removed"], diff["trimmed"]), ([], [], []))

    def test_control_an_untouched_clip_is_not_slipped(self):
        diff = self.slip(100, 100)
        self.assertEqual((diff["slipped"], diff["summary"]["slipped"], diff["source_map"]), ([], 0, "known"))

    def test_a_clip_with_another_length_is_trimmed_not_slipped(self):
        diff = self.slip(100, 112, out_frame=20)
        self.assertEqual((diff["summary"]["trimmed"], diff["summary"]["slipped"]), (1, 0))

    def test_a_snapshot_without_source_frames_says_it_cannot_tell(self):
        for before, after in ((None, 100), (100, None), (None, None)):
            diff = self.slip(before, after)
            self.assertEqual((diff["slipped"], diff["source_map"]), ([], "unknown"))
        self.assertEqual(tv.compare_usage_snapshots([self.row("a", 0)], [self.row("a", 0)])["source_map"], "unknown")

    def test_a_slip_between_two_archives_is_reported(self):
        clip = self.project.current.clips[0]
        clip.source = 100
        clip.GetSourceStartFrame = lambda: clip.source
        clip.GetSourceEndFrame = lambda: clip.source + 10
        self.archive()
        clip.source = 130
        self.archive()
        diff = tv.diff_versions(project_root=self.root, timeline_name="Edit", from_version=1, to_version=2)
        self.assertEqual([(row["source_in_before"], row["source_in"], row["source_out"]) for row in diff["slipped"]],
                         [(100, 130, 140)])

    def test_a_version_that_does_not_exist_is_an_error(self):
        self.archive()
        self.archive()
        good = tv.diff_versions(project_root=self.root, timeline_name="Edit", from_version=1, to_version=2)
        self.assertEqual(good["summary"]["before_clip_count"], 2)
        for name, to in (("Edit", 9), ("Nope", 2)):
            bad = tv.diff_versions(project_root=self.root, timeline_name=name, from_version=1, to_version=to)
            self.assertIs(bad.get("success"), False, bad)

    def test_live_diff_refuses_a_name_two_timelines_share(self):
        self.project.add("Other")
        self.assertTrue(tv.diff_timelines(project=self.project, from_timeline="Edit",
                                          to_timeline="Other")["success"])
        self.project.add("Other")
        out = tv.diff_timelines(project=self.project, from_timeline="Edit", to_timeline="Other")
        self.assertFalse(out["success"], out)


class RunTest(Case):
    def ensure_run(self):
        return analysis_runs.ensure_auto_run_for_destructive(project_root=self.root)

    def age(self, seconds=600):
        with analysis_runs._LOCK:
            for key in analysis_runs._LAST_DESTRUCTIVE_AT:
                analysis_runs._LAST_DESTRUCTIVE_AT[key] -= seconds

    def test_a_named_run_survives_its_first_edit_after_a_quiet_spell(self):
        self.ensure_run()
        self.age()
        named = analysis_runs.begin_run(project_root=self.root, label="tighten")["analysis_run_id"]
        self.assertEqual(self.ensure_run(), named)

    def test_control_a_named_run_still_closes_when_left_idle(self):
        named = analysis_runs.begin_run(project_root=self.root)["analysis_run_id"]
        self.assertEqual(self.ensure_run(), named)
        self.age()
        self.assertNotEqual(self.ensure_run(), named)

    def test_closing_a_run_that_was_never_opened_fails(self):
        timeline_brain_db.connect(self.root)
        self.assertFalse(analysis_runs.end_run(project_root=self.root, analysis_run_id="ghost")["success"])

    def test_a_failed_close_keeps_the_run_open(self):
        run = analysis_runs.begin_run(project_root=self.root)["analysis_run_id"]
        with mock.patch.object(timeline_brain_db, "transaction", side_effect=sqlite3.OperationalError("locked")), \
                self.assertRaises(sqlite3.OperationalError):
            analysis_runs.end_run(project_root=self.root)
        self.assertEqual(analysis_runs.current_run_id(self.root), run)
        self.assertTrue(analysis_runs.end_run(project_root=self.root)["success"])

    def test_network_clients_have_their_own_runs(self):
        actor_identity.set_instance("network-http")
        with mock.patch.object(client_session, "current_client_id", return_value="a"):
            run_a = analysis_runs.begin_run(project_root=self.root, initiator="a")["analysis_run_id"]
        with mock.patch.object(client_session, "current_client_id", return_value="b"):
            self.assertIsNone(analysis_runs.current_run_id(self.root))
            self.assertIsNone(analysis_runs.current_run_id())
            self.assertNotEqual(self.ensure_run(), run_a)
        with mock.patch.object(client_session, "current_client_id", return_value="a"):
            self.assertEqual(analysis_runs.current_run_id(self.root), run_a)
            self.assertEqual(analysis_runs.current_run_id(), run_a)
            self.assertEqual(analysis_runs.current_run_initiator(), "a")
        with mock.patch.object(client_session, "current_client_id", return_value="b"):
            analysis_runs.end_run(project_root=self.root, analysis_run_id=run_a)
        with mock.patch.object(client_session, "current_client_id", return_value="a"):
            self.assertIsNone(analysis_runs.current_run_id(self.root))

    def test_control_one_stdio_process_is_one_client(self):
        run = analysis_runs.begin_run(project_root=self.root)["analysis_run_id"]
        with mock.patch.object(client_session, "current_client_id", return_value="worker-thread"):
            self.assertEqual(analysis_runs.current_run_id(self.root), run)


class HookTest(Case):
    def setUp(self):
        super().setUp()
        self.calls = []
        self.prefs = {"destructive.audit_log": True,
                      "destructive.audit_log_path": os.path.join(self.root, "audit.jsonl")}
        for name in ("_PROVIDER", "_PENDING_CONFIRM_CHECK", "_PREFERENCE_PROVIDER", "_TIMELINE_LOCK_CHECK"):
            patch = mock.patch.object(destructive_hook, name, None)
            patch.start()
            self.addCleanup(patch.stop)
        destructive_hook.register_preference_provider(self.prefs.get)
        destructive_hook.register_project_root_provider(lambda: (None, self.project, self.root, "P"))

    def call(self, tool, action, params=None):
        @destructive_hook.destructive_op(tool)
        def fake(action, params=None):
            self.calls.append(action)
            return {"success": True}
        return fake(action, dict(params or {}))

    def audit(self):
        path = self.prefs["destructive.audit_log_path"]
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh]

    def test_a_run_id_given_again_much_later_archives_again(self):
        params = {"analysis_run_id": "mine", "track_type": "video"}
        self.assertTrue(self.call("timeline", "add_track", params)["_versioning"]["archived"])
        self.assertFalse(self.call("timeline", "add_track", params)["_versioning"]["archived"])
        with mock.patch.object(analysis_runs.time, "time", return_value=analysis_runs.time.time() + 3600):
            self.assertTrue(self.call("timeline", "delete_track", params)["_versioning"]["archived"])

    def test_a_reopened_run_archives_again(self):
        first = analysis_runs.begin_run(project_root=self.root, analysis_run_id="again")
        self.assertTrue(self.call("timeline", "add_track")["_versioning"]["archived"])
        self.assertFalse(self.call("timeline", "add_track")["_versioning"]["archived"])
        self.assertTrue(analysis_runs.end_run(project_root=self.root)["success"])
        analysis_runs.begin_run(project_root=self.root, analysis_run_id=first["analysis_run_id"])
        reopened = self.call("timeline", "add_track")["_versioning"]
        self.assertEqual((reopened["archived"], reopened["analysis_run_id"]), (True, "again"))
        self.assertIsNone(analysis_runs.get_run(self.root, "again")["ended_at"])

    def test_control_naming_the_open_run_again_is_one_run(self):
        analysis_runs.begin_run(project_root=self.root, analysis_run_id="one")
        self.call("timeline", "add_track")
        analysis_runs.begin_run(project_root=self.root, analysis_run_id="one")
        self.call("timeline", "add_track", {"analysis_run_id": "one"})
        self.assertEqual(len(self.versions()), 1)

    def test_a_notes_edit_meets_the_lock_and_the_audit_log(self):
        params = {"key": "Notes", "value": "x"}
        out = self.call("timeline_item", "set_property", params)
        self.assertEqual((out["success"], out["_versioning"]["archived"]), (True, False))
        self.assertEqual([r["status"] for r in self.audit()], ["allowed"])
        destructive_hook.register_timeline_lock_check(lambda *a, **k: {"success": False, "error": "locked"})
        self.assertFalse(self.call("timeline_item", "set_property", params)["success"])
        self.assertEqual(self.calls, ["set_property"])
        self.assertEqual(self.versions(), [])

    def test_project_level_audio_writes_archive_the_timeline(self):
        speech = {"speech_generation_settings": {"TextInput": "hi", "AddToTimeline": True}}
        for action, params in (("apply_fairlight_preset", {"preset_name": "Mix"}),
                               ("generate_speech", speech)):
            with self.subTest(action=action):
                before = len(self.versions())
                self.call("project_settings", action, {**params, "analysis_run_id": action})
                self.assertEqual(len(self.versions()), before + 1)
        self.call("project_settings", "generate_speech",
                  {"speech_generation_settings": {"TextInput": "hi"}, "analysis_run_id": "pool only"})
        self.assertEqual(len(self.versions()), 2)

    def test_a_preference_stored_as_the_text_false_does_not_save(self):
        self.prefs["timeline_versioning_auto_save_after_archive"] = "false"
        with mock.patch.object(tv, "ensure_versioned_before_mutation",
                               return_value={"archived": True}) as ensure:
            self.call("timeline", "add_track")
        self.assertIs(ensure.call_args.kwargs["auto_save"], False)

    def test_a_strict_refusal_does_not_offer_an_override_that_has_no_effect(self):
        destructive_hook.register_project_root_provider(lambda: None)
        refused = self.call("timeline", "delete_track", {"strict": False})
        self.assertEqual(self.calls, [])
        self.assertNotIn("strict=false", refused["error"])
        self.assertIn("strict=true", self.call("timeline", "add_track", {"strict": True})["error"])


class PinTest(unittest.TestCase):
    def test_project_level_audio_writes_take_a_timeline_pin(self):
        from src import server

        for action in ("insert_audio", "apply_fairlight_preset", "generate_speech"):
            self.assertTrue(server._pin_aware("project_settings", action), action)
        self.assertFalse(server._pin_aware("project_settings", "set_setting"))


class TimelineDeletionGuard(unittest.TestCase):
    """Every place that deletes a timeline, by how it knows which one. A new one fails here:
    take the handle from the call that made it, or from `timeline_identity`, never from a name."""

    REVIEWED = {
        ("src/server.py", "media_pool"),  # the caller names ids
        ("src/server.py", "_delete_timeline_checked"),  # one timeline the calling action made itself
        ("src/utils/subtitle_live.py", "_capture_installed_preset"),  # its own capture
        # the copy its own import returned, deleted when it does not compare
        ("src/utils/timeline_copy_edit.py", "edit_as_copy"),
        ("src/utils/timeline_copy_edit.py", "undo"),
        ("src/utils/timeline_versioning.py", "prune_archived_versions"),
    }

    def offenders(self, tree, rel):
        found = set()
        for fn in ast.walk(tree):
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for node in ast.walk(fn):
                    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                            and node.func.attr == "DeleteTimelines"):
                        found.add((rel, fn.name))
        return found

    def test_every_timeline_deletion_is_reviewed(self):
        found = set()
        for path in sorted((ROOT / "src").rglob("*.py")):
            text = path.read_text(encoding="utf-8")
            if "DeleteTimelines" in text:
                found |= self.offenders(ast.parse(text), path.relative_to(ROOT).as_posix())
        self.assertEqual(found, self.REVIEWED)

    def test_versioning_never_takes_the_first_timeline_of_a_name(self):
        text = (ROOT / "src/utils/timeline_versioning.py").read_text(encoding="utf-8")
        self.assertNotIn("_find_timeline_by_name", text)

    def test_the_guard_sees_a_new_offender(self):
        tree = ast.parse("def tidy(pool, tl):\n    pool.DeleteTimelines([tl])\n")
        self.assertEqual(self.offenders(tree, "src/new.py"), {("src/new.py", "tidy")})


if __name__ == "__main__":
    unittest.main()
