"""Resolve #447. Exercise both compound actions without a real Resolve session."""
import copy
import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src import server
from src.utils import destructive_hook, multicam_recovery as recovery
from src.utils.execution_lifecycle import classify_operation_risk


class Clip:
    def __init__(self, key, name, kind="Video", frames=96):
        self.key, self.name = key, name
        self.meta = {"Type": kind, "Frames": str(frames), "Start TC": "00:00:00:00", "FPS": 24.0,
                     "Online Status": "Online", "File Path": "/private/" + key, "Audio Ch": "0"}
        self.markers = {}
        self.marks = {"video": {}}

    def GetUniqueId(self):
        return self.key

    def GetName(self):
        return self.name

    def GetClipProperty(self, key=None):
        return self.meta if key is None else self.meta.get(key)

    def GetAudioMapping(self):
        if self.meta["Type"] == "Multicam":
            return {"embedded_audio_channels": 2, "linked_audio": {},
                    "track_mapping": {"1": {"channel_idx": [1, 2], "mute": False, "type": "adaptive_2"}}}
        return {"embedded_audio_channels": 0, "linked_audio": {}, "track_mapping": {}}

    def GetMarkers(self):
        return self.markers.copy()

    def GetMarkInOut(self):
        return self.marks

    def AddMarker(self, frame, color, name, note, duration, tag):
        self.markers[frame] = dict(color=color, name=name, note=note, duration=duration, customData=tag)
        return True

    def DeleteMarkerByCustomData(self, tag):
        self.markers = {k: v for k, v in self.markers.items() if v["customData"] != tag}
        return True


def angle(key, index, offset):
    return {"name": key, "index": index, "timeline_fps": 24.0, "timeline_drop": False, "audio": [],
            "segments": [{"source_id": None, "media_path": "/private/" + key,
                          "start": offset, "duration": 96, "fps": 24.0, "frames": 96, "drop_frame": False,
                          "untrimmed": True, "media_start": 36000.0}]}


class Recovery(unittest.TestCase):
    def setUp(self):
        self.a, self.b = Clip("a", "A"), Clip("b", "B")
        self.mc = Clip("mc", "Pair", "Multicam", 108)
        self.pool = [self.b, self.mc, self.a]
        self.tracks = [angle("a", 1, 0), angle("b", 2, 12)]
        self.bin = SimpleNamespace(GetName=lambda: "Bin", GetUniqueId=lambda: "folder",
                                   GetSubFolderList=lambda: [], GetClipList=lambda: self.pool)
        self.mp = SimpleNamespace(GetRootFolder=lambda: self.bin, GetCurrentFolder=lambda: self.bin,
                                  CreateMulticamClip=Mock(side_effect=self.create))
        self.project = SimpleNamespace(GetUniqueId=lambda: "project", GetName=lambda: "Lab",
                                       GetMediaPool=lambda: self.mp, GetCurrentTimeline=lambda: None,
                                       IsRenderingInProgress=lambda: False)
        self.pm = SimpleNamespace(GetCurrentProject=lambda: self.project)
        api = SimpleNamespace(MULTICAM_ANGLE_SYNC_MARKER=4, MULTICAM_ANGLE_NAME_FILE=4, MULTICAM_DETECT_NONE=5,
                              MULTICAM_AUDIO_SOURCE=1.0, MULTICAM_AUDIO_REFERENCE=2.0)
        self.options = {"clip_id": "mc", "source_ids": ["a", "b"]}
        self.snapshot = Mock(side_effect=lambda pm, p, key, base: copy.deepcopy(
            self.tracks if key == "mc" else self.created))
        for mocker in (
            patch.object(server, "_get_mp", return_value=(self.pm, self.project, self.mp, None)),
            patch.object(server, "get_resolve", return_value=api),
            patch.object(server, "_playback_refusal", return_value=None),
            patch.object(server, "_confirm_token_required", return_value=True),
            patch.object(recovery, "snapshot", self.snapshot),
        ):
            mocker.start()
            self.addCleanup(mocker.stop)
        self.addCleanup(server._CONFIRM_TOKENS.clear)

    def create(self, sources, options):
        self.at_creation = [list(c.markers) for c in sources]
        created = Clip("copy", options["name"], "Multicam", int(self.mc.meta["Frames"]))
        self.pool.append(created)
        self.created = copy.deepcopy(self.tracks)
        for row, c in zip(self.created, sources):
            row["segments"][0].update(source_id=c.key, media_start=0.0)
        return [created]

    def inspect(self):
        return server.media_pool_item("multicam_inspect", {"clip_id": "mc"})

    def call(self, **kw):
        return server.media_pool("rebuild_multicam", {**self.options, **kw})

    def token(self):
        gate = self.call(dry_run=False)
        self.assertEqual(gate.get("status"), "confirmation_required", gate)
        self.assertNotIn("/private/", json.dumps(gate))
        return gate["confirm_token"]

    def apply(self):
        return self.call(dry_run=False, confirm_token=self.token())

    def test_preview_is_private_and_makes_no_changes(self):
        result = self.inspect()
        self.assertTrue(result["success"])
        self.assertNotIn("/private/", json.dumps(result))
        self.assertIsNone(result["sync_mode"])
        self.assertEqual([r["segments"][0]["status"] for r in result["angles"]], ["detached"] * 2)
        self.assertTrue(self.call()["dry_run"])
        self.assertIn("error", self.call(source_ids=None))
        self.assertIn("error", self.call(source_ids=["b", "a"]))
        self.token()
        self.mp.CreateMulticamClip.assert_not_called()
        self.assertFalse(self.a.markers or self.b.markers)

    def test_inspection_and_rebuild_export_counts(self):
        self.inspect()
        self.assertEqual(self.snapshot.call_count, 1)
        self.snapshot.reset_mock()
        self.assertTrue(self.call(dry_run=True)["success"])
        self.assertTrue(self.apply()["success"])
        # Preview, confirmation request, recheck the original, then verify the copy.
        self.assertEqual([call.args[2] for call in self.snapshot.call_args_list], ["mc", "mc", "mc", "copy"])

    def test_blocked_inspection_identifies_the_verified_layout(self):
        self.tracks[0]["timeline_fps"] = None
        result = self.inspect()
        self.assertTrue(result["blockers"])
        self.assertIn("21.2.2.9", result["evidence"])
        self.assertIn("Windows", result["evidence"])

    def test_dry_run_and_confirmation_spelling(self):
        for key in ("dry_run", "dryRun"):
            for value in (False, "false", "0", 0):
                self.assertEqual(self.call(**{key: value})["status"], "confirmation_required")
            # The server drops null params. Omitted dry_run must remain a preview.
            for value in (True, "true", "1", 1, None):
                self.assertTrue(self.call(**{key: value})["dry_run"])
            for value in ("", [], "unknown"):
                self.assertIn("error", self.call(**{key: value}))
        self.mp.CreateMulticamClip.assert_not_called()

    def test_verified_rebuild_preserves_sources_and_sync(self):
        result = self.apply()
        self.assertTrue(result.get("layout_verified"), result)
        self.assertEqual(self.at_creation, [[54], [42]])
        sources, opts = self.mp.CreateMulticamClip.call_args.args
        self.assertEqual(sources, [self.a, self.b])
        self.assertEqual(opts["angleSyncMode"], 4)
        self.assertTrue(opts["useFullClipExtents"])
        self.assertFalse(opts["createBinForSourceClips"])
        self.assertFalse(self.a.markers or self.b.markers)
        self.assertIn(self.mc, self.pool)
        self.assertIn("error", self.call())
        self.assertEqual(self.mp.CreateMulticamClip.call_count, 1)

    def test_linked_but_outside_and_partial_overlap(self):
        for row in self.tracks:
            row["segments"][0]["source_id"] = row["name"]
        first, second = [r["segments"][0] for r in self.tracks]
        first["media_start"] = 0.0
        self.assertEqual([r["segments"][0]["status"] for r in self.inspect()["angles"]],
                         ["range_matches", "outside_source_range"])
        self.assertTrue(self.call(source_ids=None)["dry_run"])
        second["media_start"] = 1.0
        self.assertIn("error", self.call())
        second["media_start"] = 0.0
        self.assertIn("error", self.call())

    def test_ineligible_layouts_refuse_before_writes(self):
        for key, value in (("media_start", None), ("duration", 50), ("frames", None),
                           ("untrimmed", False), ("start", 97), ("media_path", "/unknown"),
                           ("source_id", "missing"), ("source_id", "b")):
            with self.subTest(key=key), patch.dict(self.tracks[0]["segments"][0], {key: value}):
                self.assertIn("error", self.call(dry_run=False))
        for key, value in (("FPS", 25), ("Online Status", "Offline"), ("Audio Ch", "2"),
                           ("Type", "Video + Audio"), ("Start TC", "bogus")):
            with self.subTest(key=key), patch.dict(self.a.meta, {key: value}):
                self.assertIn("error", self.call())
        with patch.dict(self.tracks[0], timeline_fps=None):
            self.assertIn("error", self.call())
        with patch.dict(self.tracks[1], segments=[]):
            self.assertIn("error", self.call())
        other = Clip("duplicate", "Other")
        other.meta["File Path"] = self.a.meta["File Path"]
        self.pool.append(other)
        self.assertIn("error", self.call())
        self.mp.CreateMulticamClip.assert_not_called()

    def test_confirmation_rechecks_state(self):
        token = self.token()
        self.tracks[0]["segments"][0]["media_start"] = 600.0
        refused = self.call(dry_run=False, confirm_token=token)
        self.assertIn("error", refused)
        for params in ({"dry_run": "maybe"}, {"dry_run": False, "confirm_token": "bad"},
                       {"dry_run": False, "dryRun": True}, {"name": "Pair"}):
            self.assertIn("error", self.call(**params))
        self.mp.CreateMulticamClip.assert_not_called()

    def test_existing_marks_and_active_jobs_block(self):
        token = self.token()
        with patch.dict(self.a.markers, {4: {"customData": "other"}}):
            self.assertIn("error", self.call(dry_run=False, confirm_token=token))
            self.assertIn(4, self.a.markers)
        with patch.dict(self.a.marks, video={"in": 4}):
            self.assertIn("error", self.call())
        self.project.IsRenderingInProgress = lambda: True
        self.assertIn("error", self.apply())
        self.mp.CreateMulticamClip.assert_not_called()

    def test_partial_marker_failure_cleans_only_our_markers(self):
        def failed(*args):
            self.a.markers[9] = {"customData": "editor"}
            raise RuntimeError("mid-call failure")
        self.b.AddMarker = failed
        result = self.apply()
        self.assertFalse(result["success"])
        self.assertNotIn("marker_cleanup_failed", result)
        self.assertIn("stopped responding", result["error"])
        self.assertEqual(self.a.markers, {9: {"customData": "editor"}})
        self.assertFalse(self.b.markers)
        self.mp.CreateMulticamClip.assert_not_called()

    def test_create_failure_does_not_retry(self):
        self.mp.CreateMulticamClip.side_effect = RuntimeError("disconnected")
        self.assertFalse(self.apply()["success"])
        self.assertEqual(self.mp.CreateMulticamClip.call_count, 1)
        self.assertFalse(self.a.markers or self.b.markers)

    def test_cleanup_preserves_moved_edited_or_duplicated_sync_markers(self):
        self.a.DeleteMarkerByCustomData = Mock(wraps=self.a.DeleteMarkerByCustomData)
        for change in ("move", "duplicate", "color", "name", "note", "duration"):
            with self.subTest(change=change):
                def edit(*args):
                    result = self.create(*args)
                    marker = self.a.markers[54]
                    if change == "move":
                        self.a.markers[12] = self.a.markers.pop(54)
                    elif change == "duplicate":
                        self.a.markers[12] = marker.copy()
                    else:
                        marker[change] = 5 if change == "duration" else "editor"
                    self.edited = copy.deepcopy(self.a.markers)
                    return result

                self.mp.CreateMulticamClip.side_effect = edit
                result = self.apply()
                self.pool.pop()
                self.assertEqual(result["status"], "incomplete")
                self.assertEqual(result["marker_cleanup_failed"], [{"source_id": "a", "frame": 54}])
                self.assertEqual(self.a.markers, self.edited)
                self.a.DeleteMarkerByCustomData.assert_not_called()
                self.assertFalse(self.b.markers)
                self.a.markers.clear()

    def test_marker_cleanup_needs_the_same_source_and_complete_marker(self):
        for changed in ("source", "unreadable", "incomplete"):
            with self.subTest(changed=changed):
                def create(*args):
                    result = self.create(*args)
                    if changed == "incomplete":
                        self.a.markers[54]["note"] = "keep"
                        self.a.GetMarkers = lambda: {54: {"customData": self.a.markers[54]["customData"]}}
                    else:
                        self.a.key = "another" if changed == "source" else None
                    return result

                self.mp.CreateMulticamClip.side_effect = create
                with (patch.object(self.a, "key", "a"), patch.object(self.a, "GetMarkers", self.a.GetMarkers),
                      patch.object(self.a, "DeleteMarkerByCustomData", wraps=self.a.DeleteMarkerByCustomData) as delete):
                    result = self.apply()
                    self.pool.pop()
                    delete.assert_not_called()
                    self.assertEqual(result["status"], "incomplete")
                    self.assertEqual(result["marker_cleanup_failed"], [{"source_id": "a", "frame": 54}])
                    self.assertIn(54, self.a.markers)
                    self.assertFalse(self.b.markers)
                self.a.markers.clear()

    def test_silent_copy_with_different_reported_audio_metadata_is_not_verified(self):
        for field, value in (("Audio Ch", "8"), ("Sample Rate", "44100"), ("Audio Ch", None)):
            with self.subTest(field=field, value=value):
                def drift(*args):
                    copy = self.create(*args)
                    if value is None:
                        del copy[0].meta[field]
                    else:
                        copy[0].meta[field] = value
                    return copy

                self.mp.CreateMulticamClip.side_effect = drift
                result = self.apply()
                self.pool.pop()
                self.assertEqual(result["status"], "incomplete")
                self.assertEqual(result["clip_id"], "copy")
                self.assertFalse(result.get("layout_verified"))
                self.assertFalse(self.a.markers or self.b.markers)

    def test_unreadable_multicam_properties_block_before_markers(self):
        original = self.mc.GetClipProperty
        self.mc.GetClipProperty = lambda key=None: {} if key is None else original(key)
        self.a.AddMarker = Mock(wraps=self.a.AddMarker)
        self.assertIn("error", self.call())
        self.a.AddMarker.assert_not_called()
        self.mp.CreateMulticamClip.assert_not_called()

    def test_cleanup_skips_a_marker_if_another_tag_is_unreadable(self):
        def create(*args):
            result = self.create(*args)
            self.a.markers[12] = {"note": "editor"}
            return result

        self.a.DeleteMarkerByCustomData = Mock(wraps=self.a.DeleteMarkerByCustomData)
        self.mp.CreateMulticamClip.side_effect = create
        result = self.apply()
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["marker_cleanup_failed"], [{"source_id": "a", "frame": 54}])
        self.a.DeleteMarkerByCustomData.assert_not_called()
        self.assertFalse(self.b.markers)

    def test_unchanged_full_marker_readback_can_be_removed(self):
        def add(frame, color, name, note, duration, tag):
            self.a.markers[float(frame)] = dict(color=color, name=name, note=note,
                                                duration=float(duration), customData=tag)
            return True

        self.a.AddMarker = add
        self.assertTrue(self.apply()["success"])
        self.assertFalse(self.a.markers or self.b.markers)

    def test_marker_edit_before_creation_blocks_sync_and_preserves_edit(self):
        add = self.b.AddMarker

        def edit(*args):
            self.a.markers[54]["note"] = "keep"
            return add(*args)

        self.b.AddMarker = edit
        result = self.apply()
        self.mp.CreateMulticamClip.assert_not_called()
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(self.a.markers[54]["note"], "keep")
        self.assertFalse(self.b.markers)

    def test_final_name_scan_cannot_hide_late_changes(self):
        prior = Clip("prior", "Prior")
        self.pool.append(prior)
        for change in ("copy_clock", "copy_output", "copy_channels", "original_rate",
                       "original", "source", "marker", "bounds", "folder"):
            with self.subTest(change=change):
                def during_names():
                    if self.mp.CreateMulticamClip.called:
                        if change == "copy_clock":
                            self.pool[-1].meta["Start TC"] = "05:00:00:00"
                        elif change == "copy_output":
                            self.pool[-1].GetAudioMapping = lambda: {}
                        elif change == "copy_channels":
                            self.pool[-1].meta["Audio Ch"] = "8"
                        elif change == "original_rate":
                            self.mc.meta["Sample Rate"] = "44100"
                        elif change == "original":
                            self.mc.meta["Frames"] = "99"
                        elif change == "source":
                            self.a.meta["File Path"] = "/private/replacement"
                        elif change == "marker":
                            self.a.markers[5] = {"customData": "editor"}
                        elif change == "bounds":
                            self.a.marks["video"] = {"in": 5}
                        else:
                            self.mp.GetCurrentFolder = lambda: SimpleNamespace(GetUniqueId=lambda: "other")
                    return prior.name

                self.mp.CreateMulticamClip.reset_mock()
                with (patch.object(prior, "GetName", during_names), patch.dict(self.mc.meta),
                      patch.dict(self.a.meta), patch.object(self.a, "markers", {}), patch.dict(self.a.marks),
                      patch.object(self.mp, "GetCurrentFolder", self.mp.GetCurrentFolder)):
                    result = self.apply()
                self.pool.pop()
                self.assertEqual(result["status"], "incomplete")
                self.assertEqual(result["clip_id"], "copy")
                self.assertNotIn("layout_verified", result)
                self.assertNotIn("/private/", json.dumps(result))

    def test_failed_cleanup_reports_copy_and_does_not_claim_success(self):
        self.a.DeleteMarkerByCustomData = lambda tag: False
        result = self.apply()
        self.assertFalse(result["success"])
        self.assertEqual(result["marker_cleanup_failed"], [{"source_id": "a", "frame": 54}])
        self.assertEqual(result["clip_id"], "copy")
        self.assertFalse(self.b.markers)

    def test_native_success_with_lost_offset_is_incomplete(self):
        def misaligned(*args):
            result = self.create(*args)
            self.created[1]["segments"][0]["start"] = 0
            return result
        self.mp.CreateMulticamClip.side_effect = misaligned
        result = self.apply()
        self.assertEqual(result["status"], "incomplete")
        self.assertFalse(result["success"])
        self.assertEqual(result["clip_id"], "copy")
        self.assertFalse(self.a.markers or self.b.markers)

    def test_missing_cleanup_support_and_stale_bin_block(self):
        with patch.object(self.b, "DeleteMarkerByCustomData", None):
            self.assertIn("error", self.call())
        self.bin.GetIsFolderStale = lambda: True
        self.assertIn("error", self.call())
        self.mp.CreateMulticamClip.assert_not_called()

    def test_temporary_marker_read_failure_can_recover_without_repeating_a_write(self):
        read = self.a.GetMarkers
        failed = []

        def intermittent():
            if self.mp.CreateMulticamClip.called and not failed:
                failed.append(True)
                raise RuntimeError("temporary read error")
            return read()

        self.a.GetMarkers = intermittent
        self.a.DeleteMarkerByCustomData = Mock(wraps=self.a.DeleteMarkerByCustomData)
        result = self.apply()
        self.assertTrue(result["success"])
        self.assertEqual(failed, [True])
        self.assertFalse(self.a.markers or self.b.markers)
        self.a.DeleteMarkerByCustomData.assert_called_once()
        self.mp.CreateMulticamClip.assert_called_once()

    def test_unreadable_markers_after_create_stop_without_an_unguarded_delete(self):
        read = self.a.GetMarkers
        self.a.GetMarkers = lambda: None if self.mp.CreateMulticamClip.called else read()
        self.a.DeleteMarkerByCustomData = Mock(wraps=self.a.DeleteMarkerByCustomData)
        result = self.apply()
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["marker_cleanup_failed"], [{"source_id": "a", "frame": 54}])
        self.assertTrue(self.a.markers)
        self.assertFalse(self.b.markers)
        self.a.DeleteMarkerByCustomData.assert_not_called()

    def test_lost_marker_tag_is_reported_not_deleted(self):
        def lost(frame, *_):
            self.a.markers[frame] = {"customData": ""}
            return True
        self.a.AddMarker = lost
        result = self.apply()
        self.assertFalse(result["success"])
        self.assertEqual(result["marker_cleanup_failed"], [{"source_id": "a", "frame": 54}])
        self.assertIn("could not be verified", result["error"])
        self.assertIn(54, self.a.markers)
        self.assertFalse(self.b.markers)
        self.mp.CreateMulticamClip.assert_not_called()

    def test_relink_during_marker_writes_refuses_and_cleans_up(self):
        add = self.b.AddMarker
        def changed(*args):
            self.a.meta["File Path"] = "/private/relinked"
            return add(*args)
        self.b.AddMarker = changed
        result = self.apply()
        self.assertFalse(result["success"])
        self.assertFalse(self.a.markers or self.b.markers)
        self.mp.CreateMulticamClip.assert_not_called()

    def test_relink_during_inspection_is_not_adopted_as_the_verified_path(self):
        read = self.b.GetClipProperty

        def relink_first(key=None):
            if key is None:
                self.a.meta["File Path"] = "/private/replacement"
            return read(key)

        self.b.GetClipProperty = relink_first
        self.a.AddMarker = Mock(wraps=self.a.AddMarker)
        with patch.object(server, "_confirm_token_required", return_value=False):
            result = self.call(dry_run=False)
        self.a.AddMarker.assert_not_called()
        self.mp.CreateMulticamClip.assert_not_called()
        self.assertNotIn("/private/", json.dumps(result))

    def test_relink_of_the_next_source_stops_before_adding_its_marker(self):
        add = self.a.AddMarker

        def relink(*args):
            self.b.meta["File Path"] = "/private/replacement"
            return add(*args)

        self.a.AddMarker = relink
        self.b.AddMarker = Mock(wraps=self.b.AddMarker)
        result = self.apply()
        self.assertFalse(result["success"])
        self.b.AddMarker.assert_not_called()
        self.mp.CreateMulticamClip.assert_not_called()
        self.assertFalse(self.a.markers or self.b.markers)

    def test_marker_added_during_source_checks_survives(self):
        bounds = self.b.GetMarkInOut
        editor = {"customData": "editor"}

        def add_during_read():
            if self.a.markers and not self.b.markers:
                self.b.markers[42] = editor
            return bounds()

        self.b.GetMarkInOut = add_during_read
        self.b.AddMarker = Mock(wraps=self.b.AddMarker)
        result = self.apply()
        self.b.AddMarker.assert_not_called()
        self.assertEqual(self.b.markers, {42: editor})
        self.assertFalse(self.a.markers)
        self.assertFalse(result["success"])
        self.mp.CreateMulticamClip.assert_not_called()

    def test_render_starting_during_marker_setup_blocks_creation(self):
        add = self.b.AddMarker

        def start_render(*args):
            self.project.IsRenderingInProgress = lambda: True
            return add(*args)

        self.b.AddMarker = start_render
        result = self.apply()
        self.assertFalse(result["success"])
        self.mp.CreateMulticamClip.assert_not_called()
        self.assertFalse(self.a.markers or self.b.markers)

    def test_moving_a_source_to_another_bin_cannot_be_called_verified(self):
        other = SimpleNamespace(GetUniqueId=lambda: "other", GetClipList=lambda: [],
                                GetSubFolderList=lambda: [])
        self.bin.GetSubFolderList = lambda: [other]

        def move(*args):
            result = self.create(*args)
            self.pool.remove(self.a)
            other.GetClipList = lambda: [self.a]
            return result

        self.mp.CreateMulticamClip.side_effect = move
        result = self.apply()
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["clip_id"], "copy")
        self.assertFalse(self.a.markers or self.b.markers)

    def test_extra_clip_during_creation_cannot_be_called_verified(self):
        def unexpected(*args):
            result = self.create(*args)
            self.pool.append(Clip("extra", "Another copy", "Multicam", 108))
            return result

        self.mp.CreateMulticamClip.side_effect = unexpected
        result = self.apply()
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["clip_id"], "copy")
        self.assertIn("extra", [clip.key for clip in self.pool])

    def test_unrelated_clip_disappearing_while_creating_the_copy_is_reported(self):
        prior = Clip("prior", "Prior recording")
        self.pool.append(prior)

        def unexpected(*args):
            result = self.create(*args)
            self.pool.remove(prior)
            return result

        self.mp.CreateMulticamClip.side_effect = unexpected
        result = self.apply()
        self.assertFalse(result["success"])
        self.assertEqual(result["clip_id"], "copy")

    def test_new_name_collision_during_markers_cancels_before_create(self):
        add = self.b.AddMarker
        def collision(*args):
            self.pool.append(Clip("other", "PAIR (Rebuilt)"))
            return add(*args)
        self.b.AddMarker = collision
        result = self.apply()
        self.assertFalse(result["success"])
        self.assertFalse(self.a.markers or self.b.markers)
        self.mp.CreateMulticamClip.assert_not_called()

    def test_concurrent_creation_must_not_report_a_unique_result(self):
        def collision(*args):
            self.pool.append(Clip("other", "Pair (rebuilt)"))
            return self.create(*args)
        self.mp.CreateMulticamClip.side_effect = collision
        result = self.apply()
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["clip_id"], "copy")

    def test_changed_destination_after_creation(self):
        def switch(*args):
            result = self.create(*args)
            self.bin.GetUniqueId = lambda: "other"
            return result
        self.mp.CreateMulticamClip.side_effect = switch
        self.assertEqual(self.apply()["status"], "incomplete")
        self.assertFalse(self.a.markers or self.b.markers)

    def test_source_timecode_outside_one_day_or_wrapping_midnight_is_not_assumed(self):
        for tc in ("24:00:00:00", "23:59:59:20"):
            self.a.meta["Start TC"] = tc
            self.assertIn("error", self.call())
        self.a.meta["Start TC"] = "00:00:00:00"
        self.tracks[0]["segments"][0]["media_start"] = 86399.0
        self.assertIn("error", self.call())

    def test_native_errors_never_echo_the_private_snapshot_path(self):
        self.a.AddMarker = Mock(side_effect=ValueError("/private/sensitive"))
        result = self.apply()
        self.assertFalse(result["success"])
        self.assertNotIn("/private/", json.dumps(result))
        self.snapshot.side_effect = ValueError("/private/sensitive")
        self.assertNotIn("/private/", json.dumps(self.inspect()))

    def test_unexpected_snapshot_errors_are_logged_only_on_the_server(self):
        for action, run in (("multicam_inspect", self.inspect), ("rebuild_multicam", self.call)):
            with self.subTest(action=action):
                problem = TypeError("unexpected reply at /private/example.drp")
                self.snapshot.side_effect = problem
                with self.assertLogs(server.logger, level="ERROR") as logs:
                    result = run()
                self.assertTrue(any(action in r.getMessage() and r.exc_info and r.exc_info[1] is problem
                                    for r in logs.records))
                self.assertIn("Multicam snapshot unavailable", json.dumps(result))
                self.assertNotIn("/private/", json.dumps(result))

    def test_errors_inside_a_rebuild_are_logged_only_on_the_server(self):
        def broken_create(*_):
            raise problem

        def broken_verify(pm, project, key, base):
            if key == "copy":
                raise problem
            return copy.deepcopy(self.tracks)

        for step, target, broken in (("create", self.mp.CreateMulticamClip, broken_create),
                                     ("verify", self.snapshot, broken_verify)):
            with self.subTest(step=step):
                problem = TypeError("unexpected reply at /private/example.drp")
                original, target.side_effect = target.side_effect, broken
                try:
                    with self.assertLogs(recovery.logger, level="ERROR") as logs:
                        result = self.apply()
                finally:
                    target.side_effect = original
                self.assertEqual(result["status"], "incomplete")
                self.assertTrue(any(r.exc_info and r.exc_info[1] is problem for r in logs.records))
                self.assertNotIn("/private/", json.dumps(result))

    def test_an_authored_refusal_during_a_rebuild_is_not_logged_as_an_error(self):
        self.b.AddMarker = lambda *_: False
        with self.assertNoLogs(recovery.logger, level="ERROR"):
            result = self.apply()
        self.assertEqual(result["error"], "Resolve refused a temporary sync marker.")

    def _empty_bin(self):
        return SimpleNamespace(GetUniqueId=lambda: "new", GetClipList=lambda: [], GetSubFolderList=lambda: [])

    def test_a_bin_added_during_creation_cannot_be_called_verified(self):
        def unexpected(*args):
            self.bin.GetSubFolderList = lambda: [self._empty_bin()]
            return self.create(*args)

        self.mp.CreateMulticamClip.side_effect = unexpected
        result = self.apply()
        self.assertEqual(result["status"], "incomplete")
        self.assertIn("changed beyond the expected new copy", result["error"])

    def test_a_clip_added_while_marking_stops_before_creation(self):
        add = self.b.AddMarker

        def unexpected(*args):
            self.pool.append(Clip("extra", "Unrelated"))
            return add(*args)

        self.b.AddMarker = unexpected
        result = self.apply()
        self.assertIn("The Media Pool changed", result["error"])
        self.mp.CreateMulticamClip.assert_not_called()
        self.assertFalse(self.a.markers or self.b.markers)

    def test_a_pool_change_during_the_export_stops_the_preview(self):
        def unexpected(pm, project, key, base):
            self.pool.append(Clip("extra", "Unrelated"))
            return copy.deepcopy(self.tracks)

        self.snapshot.side_effect = unexpected
        self.assertIn("changed during inspection", json.dumps(self.call(dry_run=True)))

    def test_one_source_with_two_exported_paths_is_a_blocker(self):
        # The file is relinked between the reads of two segments of one source.
        self.tracks[1]["segments"][0].update(source_id="a", media_path="/private/other")
        self.tracks[0]["segments"][0]["source_id"] = "a"
        paths = iter(["/private/a", "/private/other"])
        read = self.a.GetClipProperty
        self.a.GetClipProperty = lambda key=None: (
            {**read(), "File Path": next(paths, "/private/other")} if key is None else read(key))
        self.assertIn("One source refers to different files in the export.", self.inspect()["blockers"])

    def test_unavailable_temporary_folder_does_not_expose_paths(self):
        with patch.object(server, "_resolve_safe_dir", side_effect=OSError("/private/folder")):
            with self.assertLogs(server.logger, level="ERROR") as logs:
                result = self.inspect()
        self.snapshot.assert_not_called()
        self.assertTrue(any(r.exc_info and r.exc_info[0] is OSError for r in logs.records))
        self.assertIn("Multicam snapshot unavailable", json.dumps(result))
        self.assertNotIn("/private/", json.dumps(result))

    def test_hundreds_of_offsets_and_lengths(self):
        for duration in (72, 96, 127, 313):
            for gap in range(0, duration - 2):
                self.tracks[0]["segments"][0].update(duration=duration, frames=duration)
                self.a.meta["Frames"] = str(duration)
                self.tracks[1]["segments"][0]["start"] = gap
                self.mc.meta["Frames"] = str(max(duration, gap + 96))
                plan = recovery.prepare(self.pm, self.project, "mc", ".", "Copy", ["a", "b"])
                first, second = [a["segments"][0]["marker_frame"] for a in plan.preview["angles"]]
                self.assertEqual(first - second, gap)
                self.assertTrue(0 < first < duration - 1 and 0 < second < 95)

    def test_removed_original_is_not_verified(self):
        def vanished(*args):
            new = self.create(*args)
            self.pool.remove(self.mc)
            return new
        self.mp.CreateMulticamClip.side_effect = vanished
        self.assertEqual(self.apply()["status"], "incomplete")

    def test_silent_target_with_changed_mapping_or_drop_flag_refuses(self):
        with patch.object(self.mc, "GetAudioMapping", return_value={"linked_audio": {"1": {}}}):
            self.assertIn("error", self.call())
        with patch.dict(self.tracks[0], timeline_drop=True):
            self.assertIn("error", self.call())
        with patch.dict(self.tracks[0]["segments"][0], media_start=0, drop_frame=True):
            self.assertIn("error", self.call())

    def test_audio_mapping_runtime_error_preserves_inspection_and_blocks_rebuild(self):
        detail = "mapping failed at /private/audio-map"
        for label, clip, expected_channels in (("camera", self.a, [None, 0]), ("target", self.mc, [0, 0])):
            with self.subTest(target=label):
                with (
                    patch.object(clip, "GetAudioMapping", side_effect=RuntimeError(detail)) as read,
                    patch.object(Clip, "AddMarker") as add,
                    patch.object(Clip, "DeleteMarkerByCustomData") as remove,
                    self.assertLogs(recovery.__name__, level="ERROR") as logs,
                ):
                    inspected = self.inspect()
                    read.assert_called_once_with()
                    self.assertIn(detail, "\n".join(logs.output))
                    self.assertTrue(inspected.get("success"), inspected)
                    self.assertEqual([r["segments"][0]["status"] for r in inspected["angles"]], ["detached"] * 2)
                    self.assertEqual([r["segments"][0]["channels"] for r in inspected["angles"]], expected_channels)
                    self.assertIn("audio mapping", " ".join(inspected["blockers"]))
                    self.assertIsNone(inspected["audio_mode"])
                    rebuilt = self.call(dry_run=False)
                    self.assertIn("error", rebuilt)
                    self.assertNotIn("confirm_token", rebuilt)
                    responses = json.dumps([inspected, rebuilt])
                    self.assertNotIn("mapping failed", responses)
                    self.assertNotIn("/private/", responses)
                    add.assert_not_called()
                    remove.assert_not_called()
                self.mp.CreateMulticamClip.assert_not_called()

    def test_inspect_binds_the_output_mapping_it_verified(self):
        output = self.mc.GetAudioMapping()
        with patch.object(self.mc, "GetAudioMapping", side_effect=[output, {}]) as read:
            plan = recovery.inspect(self.pm, self.project, "mc", None)
        self.assertEqual(plan.preview["audio_mode"], "silent")
        self.assertEqual(plan.binding["output"], output)
        read.assert_called_once_with()

    def test_risk_registration(self):
        write = ("media_pool", "rebuild_multicam")
        self.assertFalse(destructive_hook.is_destructive(*write, {}))
        self.assertTrue(destructive_hook.is_destructive(*write, {"dry_run": False}))
        self.assertIn(write, destructive_hook.NATIVE_DRY_RUN_ACTIONS)
        self.assertTrue(classify_operation_risk(*write, {}).to_dict()["recognised"])
        self.assertFalse(destructive_hook.is_destructive("media_pool_item", "multicam_inspect"))
        self.assertTrue(classify_operation_risk("media_pool_item", "multicam_inspect", {}).to_dict()["recognised"])
