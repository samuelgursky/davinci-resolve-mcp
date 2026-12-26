"""Isolated unittest cases for embedded mono multicam audio recovery."""
import copy
import json
import unittest
from unittest.mock import Mock, patch

from src import server
from tests import test_multicam_recovery as fixture

EMBEDDED = {"media_track": "0", "flags": "0", "track_flags": "0", "track_type": "257", "channel_layout": "mono"}


def mono_mapping(**overrides):
    return {"embedded_audio_channels": 1, "linked_audio": {},
            "track_mapping": {"1": {"channel_idx": [1], "mute": False, "type": "mono"}}, **overrides}


def set_mapping(clip, mapping):
    clip.GetAudioMapping = lambda m=mapping: m if isinstance(m, str) else json.dumps(m)


class MulticamAudioRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.ctx = fixture.Recovery("test_preview_is_private_and_makes_no_changes")
        self.ctx.setUp()
        self.addCleanup(self.ctx.doCleanups)
        api = server.get_resolve()
        for name, value in (("MULTICAM_AUDIO_SOURCE", 1.0), ("MULTICAM_AUDIO_REFERENCE", 2.0)):
            p = patch.object(api, name, value, create=True)
            p.start()
            self.addCleanup(p.stop)
        for track in self.ctx.tracks:
            track["audio"] = [{**copy.deepcopy(seg), **EMBEDDED} for seg in track["segments"]]
        for clip in (self.ctx.a, self.ctx.b):
            clip.meta.update({"Type": "Video + Audio", "Audio Ch": "1", "Sample Rate": "48000"})
            set_mapping(clip, mono_mapping())
        self.ctx.mc.meta.update({"Audio Ch": "1", "Sample Rate": "48000"})
        set_mapping(self.ctx.mc, mono_mapping())
        self.orig_create = self.ctx.create
        self.ctx.mp.CreateMulticamClip = Mock(side_effect=self._create)

    def _create(self, sources, options):
        created = self.orig_create(sources, options)
        created[0].meta.update({"Audio Ch": "1", "Sample Rate": "48000"})
        set_mapping(created[0], mono_mapping())
        for row, src in zip(self.ctx.created, sources):
            for seg in row["audio"]:
                seg.update(source_id=src.key, media_start=0.0)
        return created

    def test_embedded_mono_preview_and_apply(self):
        inspected, preview = self.ctx.inspect(), self.ctx.call()
        self.assertTrue(inspected["success"] and not inspected["blockers"] and preview["dry_run"])
        self.assertEqual((inspected.get("audio_mode"), preview.get("audio_mode")), ("source", "source"))
        self.assertNotIn("/private/", json.dumps(preview))
        self.ctx.mp.CreateMulticamClip.assert_not_called()
        result = self.ctx.apply()
        self.assertTrue(result.get("success") and result.get("layout_verified"), result)
        self.assertEqual(self.ctx.mp.CreateMulticamClip.call_args.args[1]["multicamAudioMode"], 1.0)
        self.assertFalse(self.ctx.a.markers or self.ctx.b.markers)

    def test_unverified_mappings_refuse(self):
        track = lambda idx, mute=False, kind="mono": {"channel_idx": idx, "mute": mute, "type": kind}
        cases = (
            ("linked_audio", mono_mapping(linked_audio={"1": {"file_path": "/private/ext.wav"}})),
            ("muted", mono_mapping(track_mapping={"1": track([1], mute=True)})),
            ("missing_channel", mono_mapping(track_mapping={})),
            ("zero_embedded", mono_mapping(embedded_audio_channels=0)),
            ("empty_channel_idx", mono_mapping(track_mapping={"1": track([])})),
            ("remapped_channel", mono_mapping(track_mapping={"1": track([2])})),
            ("remapped_track", mono_mapping(track_mapping={"2": track([1])})),
            ("stereo", mono_mapping(track_mapping={"1": track([1, 2], kind="stereo")})),
            ("multi_track", mono_mapping(track_mapping={"1": track([1]), "2": track([1])})),
            ("bad_json", "{"),
        )
        for clip_name, clip in (("source", self.ctx.a), ("target", self.ctx.mc)):
            for label, mapping in cases:
                with self.subTest(clip=clip_name, case=label), patch.object(
                    clip, "GetAudioMapping", lambda m=mapping: m if isinstance(m, str) else json.dumps(m)
                ):
                    refused = self.ctx.call(dry_run=False)
                    self.assertIn("error", refused)
                    self.assertNotIn("/private/", json.dumps(refused))
        self.ctx.mp.CreateMulticamClip.assert_not_called()

    def test_audio_video_mismatch_and_trims_refuse(self):
        audio = self.ctx.tracks[0]["audio"][0]
        for key, value in (("start", 1), ("duration", 95), ("media_start", 36001.0),
                           ("media_path", "/private/other"), ("source_id", "b"),
                           ("untrimmed", False), ("frames", 95), ("fps", 25.0),
                           ("drop_frame", True), ("media_track", "1"), ("flags", "1"),
                           ("track_flags", "1"), ("track_type", "1"), ("channel_layout", "stereo-layout")):
            with self.subTest(audio_key=key), patch.dict(audio, {key: value}):
                self.assertIn("error", self.ctx.call())
        with self.subTest(case="missing_audio"), patch.dict(self.ctx.tracks[0], audio=[]):
            self.assertIn("error", self.ctx.call())
        for key, value in (("Sample Rate", "44100"), ("Audio Ch", "2"), ("Type", "Video")):
            with self.subTest(meta_key=key), patch.dict(self.ctx.a.meta, {key: value}):
                self.assertIn("error", self.ctx.call())
        self.ctx.mp.CreateMulticamClip.assert_not_called()

    def test_post_write_audio_drift_is_incomplete(self):
        def drifted(sources, options):
            created = self._create(sources, options)
            self.ctx.created[1]["audio"][0]["media_start"] = 1.0
            return created
        self.ctx.mp.CreateMulticamClip.side_effect = drifted
        result = self.ctx.apply()
        self.assertEqual(result["status"], "incomplete")
        self.assertFalse(result["success"] or self.ctx.a.markers or self.ctx.b.markers)


class RecorderTests(unittest.TestCase):
    """A separate recorder is either an extra angle or the same reference on every camera."""

    def setUp(self):
        self.ctx = fixture.Recovery("test_preview_is_private_and_makes_no_changes")
        self.ctx.setUp()
        self.addCleanup(self.ctx.doCleanups)
        self.wav = fixture.Clip("wav", "Recorder", "Audio")
        self.wav.meta.update({"Frames": "", "End TC": "00:00:04:00", "Audio Ch": "1", "Sample Rate": "48000"})
        self.wav.marks = {"audio": {}}
        self.ctx.pool.append(self.wav)
        self.ctx.options["source_ids"].append("wav")
        self.ctx.mc.meta.update({"Audio Ch": "1", "Sample Rate": "48000"})
        for clip in (self.wav, self.ctx.mc):
            set_mapping(clip, mono_mapping())
        self.lane = {**fixture.angle("wav", 3, 0)["segments"][0], **EMBEDDED}
        self.lane.update(media_start=0.0, source_id="wav")
        for angle in self.ctx.tracks:
            angle["audio"] = [dict(self.lane)]
        self.ctx.mp.CreateMulticamClip.side_effect = self.create

    def create(self, clips, options):
        self.assertEqual(clips, [self.ctx.a, self.ctx.b, self.wav])
        self.assertEqual([list(c.markers) for c in clips], [[54], [42], [54]])
        self.ctx.created = copy.deepcopy(self.ctx.tracks)
        for angle, clip in zip(self.ctx.created, clips):
            for segment in angle["segments"]:
                segment.update(media_start=0.0, source_id=clip.key)
        result = fixture.Clip("copy", options["name"], "Multicam", 108)
        result.meta.update({"Audio Ch": "1", "Sample Rate": "48000"})
        set_mapping(result, mono_mapping())
        self.ctx.pool.append(result)
        return [result]

    def test_output_metadata_changes_around_creation(self):
        other = fixture.Clip("other", "Other")
        self.ctx.pool.append(other)
        create = self.ctx.mp.CreateMulticamClip
        for stage in ("before", "original", "copy"):
            for key, value in (("Sample Rate", "44100"), ("Audio Ch", "2")):
                with self.subTest(stage=stage, key=key):
                    def during_name_check():
                        if self.ctx.a.markers and stage == "before":
                            self.ctx.mc.meta[key] = value
                        elif create.called and stage != "before":
                            clip = self.ctx.mc if stage == "original" else self.ctx.pool[-1]
                            clip.meta[key] = value
                        return other.name

                    create.reset_mock()
                    with patch.object(other, "GetName", during_name_check), patch.dict(self.ctx.mc.meta):
                        result = self.ctx.apply()
                    self.assertEqual(result["status"], "incomplete")
                    self.assertIn("output routing changed", result["error"])
                    self.assertFalse(result.get("layout_verified"))
                    self.assertFalse(self.ctx.a.markers or self.ctx.b.markers or self.wav.markers)
                    if stage == "before":
                        create.assert_not_called()
                        self.assertNotIn("clip_id", result)
                    else:
                        self.assertEqual(result["clip_id"], "copy")
                        self.assertIn("Inspect it before retrying.", result["error"])
                        self.ctx.pool.pop()

    def test_one_recorder_shared_by_all_angles(self):
        preview = self.ctx.call()
        self.assertEqual(preview["input_ids"], ["a", "b", "wav"])
        self.assertEqual(preview["audio_mode"], "reference")
        self.assertTrue(self.ctx.apply()["success"])
        self.assertEqual(self.ctx.mp.CreateMulticamClip.call_args.args[1]["multicamAudioMode"], 2)
        self.assertFalse(self.wav.markers)

    def test_standalone_recorder_as_last_angle(self):
        for angle in self.ctx.tracks:
            angle["audio"] = []
        self.ctx.tracks.append({**fixture.angle("wav", 3, 0), "segments": [], "audio": [self.lane]})
        result = self.ctx.apply()
        self.assertTrue(result["layout_verified"])
        self.assertEqual(result["audio_mode"], "source")
        self.assertEqual(self.ctx.mp.CreateMulticamClip.call_args.args[1]["multicamAudioMode"], 1)

    def test_refuse_ambiguous_or_unknown_recorder(self):
        for field, value in [("Sample Rate", "44100"), ("End TC", "00:00:04;00"), ("End TC", "00:00:04:01")]:
            with self.subTest(field=field), patch.dict(self.wav.meta, {field: value}):
                self.assertIn("error", self.ctx.call())
        with patch.dict(self.ctx.tracks[1]["audio"][0], start=1):
            self.assertIn("error", self.ctx.call())
        with patch.dict(self.wav.markers, {4: {"customData": "keep"}}):
            self.assertIn("error", self.ctx.call())
        self.ctx.mp.CreateMulticamClip.assert_not_called()

    def test_wrong_post_create_routing_cannot_pass(self):
        def wrong(*args):
            created = self.create(*args)
            set_mapping(created[0], mono_mapping(track_mapping={}))
            return created
        self.ctx.mp.CreateMulticamClip.side_effect = wrong
        self.assertEqual(self.ctx.apply()["status"], "incomplete")

    def test_recovery_refuses_an_unsafe_audio_constant_before_marking_sources(self):
        api = server.get_resolve()
        for unsafe in (3, 17):
            with self.subTest(unsafe=unsafe), patch.object(api, "MULTICAM_AUDIO_ALL", 17, create=True), \
                    patch.object(api, "MULTICAM_AUDIO_REFERENCE", unsafe):
                result = self.ctx.apply()
                self.assertIn("error", result)
                self.assertFalse(self.ctx.a.markers or self.ctx.b.markers or self.wav.markers)
                self.ctx.mp.CreateMulticamClip.assert_not_called()
