import unittest
from unittest import mock

from src import server
from src.server import (
    _audio_capabilities,
    _audio_mapping_report,
    _audio_track_probe,
    _probe_audio_item,
    _safe_auto_sync_audio,
    _safe_set_audio_properties,
    _subtitle_generation_probe,
    _transcription_capabilities,
    _voice_isolation_capabilities,
)


class MediaPoolItemStub:
    def __init__(self, name="audio.mov", item_id="mpi-1"):
        self.name = name
        self.item_id = item_id

    def GetName(self):
        return self.name

    def GetUniqueId(self):
        return self.item_id

    def GetClipProperty(self, key=""):
        return {"File Path": f"/tmp/{self.name}", "Type": "Video + Audio", "Duration": "00:00:02:00"}

    def GetMediaId(self):
        return "media-1"

    def GetAudioMapping(self):
        return {"tracks": 1, "channels": 2}

    def TranscribeAudio(self):
        return True

    def ClearTranscription(self):
        return True


class TimelineItemStub:
    def __init__(self, media_pool_item=None):
        self.media_pool_item = media_pool_item or MediaPoolItemStub()
        self.props = {
            "Volume": 0,
            "Pan": 0,
            "AudioSyncOffsetIsManual": False,
            "AudioSyncOffset": 0,
        }

    def GetName(self):
        return "Audio Item"

    def GetUniqueId(self):
        return "item-1"

    def GetStart(self):
        return 0

    def GetEnd(self):
        return 48

    def GetDuration(self):
        return 48

    def GetLeftOffset(self):
        return 0

    def GetTrackTypeAndIndex(self):
        return ["audio", 1]

    def GetMediaPoolItem(self):
        return self.media_pool_item

    def GetProperty(self, key=""):
        if not key:
            return dict(self.props)
        return self.props.get(key)

    def SetProperty(self, key, value):
        self.props[key] = value
        return True

    def GetSourceAudioChannelMapping(self):
        return {"source": "stereo"}

    def GetVoiceIsolationState(self):
        return {"isEnabled": False, "amount": 0}

    def SetVoiceIsolationState(self, state):
        return True


class TimelineStub:
    def __init__(self):
        self.item = TimelineItemStub()
        self.subtitle_calls = []

    def GetTrackCount(self, track_type):
        return 1 if track_type in {"audio", "video"} else 0

    def GetItemListInTrack(self, track_type, track_index):
        return [self.item] if track_type in {"audio", "video"} and track_index == 1 else []

    def GetTrackSubType(self, track_type, track_index):
        return "stereo"

    def GetTrackName(self, track_type, track_index):
        return "A1"

    def GetIsTrackEnabled(self, track_type, track_index):
        return True

    def GetIsTrackLocked(self, track_type, track_index):
        return False

    def GetVoiceIsolationState(self, track_index):
        return {"isEnabled": False, "amount": 0}

    def SetVoiceIsolationState(self, track_index, state):
        return True

    def CreateSubtitlesFromAudio(self, settings):
        self.subtitle_calls.append(settings)
        return True


class FolderStub:
    def GetName(self):
        return "Master"

    def TranscribeAudio(self):
        return True

    def ClearTranscription(self):
        return True


class MediaPoolStub:
    def __init__(self, clip=None):
        self.clip = clip or MediaPoolItemStub()

    def GetRootFolder(self):
        return self

    def GetClipList(self):
        return [self.clip]

    def GetSubFolderList(self):
        return []

    def GetCurrentFolder(self):
        return FolderStub()

    def GetSelectedClips(self):
        return [self.clip]

    def AutoSyncAudio(self, clips, settings):
        return True


class AudioFairlightProbeTest(unittest.TestCase):
    def test_capabilities_include_voice_and_transcription(self):
        caps = _audio_capabilities()

        self.assertIn("track_state", caps["supported"])
        self.assertIn("transcription_subtitles", caps["partially_supported"])

    def test_audio_track_and_item_probe(self):
        timeline = TimelineStub()

        self.assertTrue(_audio_track_probe(timeline, {"track_index": 1})["available"])
        self.assertEqual(_probe_audio_item(timeline, {})["audio_properties"]["Volume"], 0)

    def test_safe_set_audio_properties_restores(self):
        timeline = TimelineStub()
        result = _safe_set_audio_properties(timeline, {"properties": {"Volume": -3}, "restore": True})

        self.assertTrue(result["success"])
        self.assertEqual(timeline.item.props["Volume"], 0)

    def test_voice_isolation_capabilities(self):
        result = _voice_isolation_capabilities(TimelineStub(), {})

        self.assertTrue(result["timeline_track"]["get_available"])
        self.assertTrue(result["item"]["get_available"])

    def test_audio_mapping_report(self):
        timeline = TimelineStub()
        pool = MediaPoolStub(timeline.item.media_pool_item)
        result = _audio_mapping_report(pool, timeline, {})

        self.assertEqual(len(result["timeline_items"]), 2)
        self.assertEqual(len(result["media_pool_items"]), 1)

    def test_auto_sync_dry_run_and_transcription_caps(self):
        pool = MediaPoolStub()
        sync = _safe_auto_sync_audio(pool, {"selected": True})
        transcription = _transcription_capabilities(pool, {"selected": True})

        self.assertTrue(sync["success"])
        self.assertTrue(sync["would_auto_sync"])
        self.assertTrue(transcription["clip_methods"][0]["transcribe_audio"])

    def test_subtitle_generation_probe_is_dry_run_by_default(self):
        timeline = TimelineStub()
        result = _subtitle_generation_probe(timeline, {"settings": {"language": "en"}})

        self.assertTrue(result["success"])
        self.assertFalse(timeline.subtitle_calls)

    def test_volume_write_failure_carries_known_limitation(self):
        # Resolve rejects the Volume write (returns False) — the caller should
        # get the ledger entry and the bake / preset workaround, not a bare
        # {"write": false}.
        timeline = TimelineStub()
        timeline.item.SetProperty = lambda key, value: key != "Volume"

        result = _safe_set_audio_properties(
            timeline, {"properties": {"Volume": -6}, "restore": False}
        )

        self.assertFalse(result["success"])
        lim = result.get("known_limitation")
        self.assertIsNotNone(lim)
        self.assertEqual(lim["keys"], ["Volume"])
        self.assertEqual(lim["reason"], "no_api_write_path")
        self.assertTrue(lim["workarounds"])
        self.assertIn("Fairlight audio levels", lim["ledger"]["symbol"])

    def test_pan_is_refused_before_anything_is_written(self):
        # 'Pan' is the video transform: SetProperty accepts it and moves the
        # picture, so neither audio action may pass it on, alone or combined.
        def safe(item, props, **extra):
            timeline = TimelineStub()
            timeline.item = item
            return _safe_set_audio_properties(timeline, {"properties": props, **extra})

        def set_audio(item, props):
            with mock.patch.object(server, "_get_tl", return_value=(None, None, None)), \
                 mock.patch.object(server, "_get_item", return_value=(TimelineStub(), item, None)):
                return server.timeline_item("set_audio", dict(props))

        calls = {
            "safe": safe,
            "safe, no restore": lambda i, pr: safe(i, pr, restore=False),
            "safe, dry run": lambda i, pr: safe(i, pr, dry_run=True),
            "set_audio": set_audio,
        }
        for name, call in calls.items():
            for props in ({"Pan": 0.5}, {"Volume": -3, "AudioSyncOffset": 5, "Pan": 0.5}):
                with self.subTest(name, props=props):
                    item = TimelineItemStub()
                    item.SetProperty = mock.Mock(return_value=True)
                    result = call(item, props)
                    item.SetProperty.assert_not_called()
                    self.assertEqual(result["error"]["code"], "AUDIO_PAN_UNSUPPORTED")
                    self.assertEqual(result["known_limitation"]["keys"], ["Pan"])

    def test_set_audio_still_writes_the_sync_offset(self):
        item = TimelineItemStub()
        item.SetProperty = mock.Mock(side_effect=item.SetProperty)
        with mock.patch.object(server, "_get_item", return_value=(TimelineStub(), item, None)):
            result = server.timeline_item("set_audio", {"AudioSyncOffset": 5})
        item.SetProperty.assert_called_once_with("AudioSyncOffset", 5)
        self.assertTrue(result["success"])

    def test_audio_sync_offset_write_is_not_flagged(self):
        # AudioSyncOffset genuinely works — no false alarm.
        timeline = TimelineStub()
        result = _safe_set_audio_properties(
            timeline, {"properties": {"AudioSyncOffset": 5}, "restore": False}
        )

        self.assertTrue(result["success"])
        self.assertNotIn("known_limitation", result)

    def test_an_honoured_volume_write_is_not_contradicted(self):
        # Volume returned False when measured on 21.0.0. If a build honours it,
        # the response must not claim the write is impossible.
        timeline = TimelineStub()
        result = _safe_set_audio_properties(
            timeline, {"properties": {"Volume": -6}, "restore": False}
        )

        self.assertTrue(result["success"])
        self.assertNotIn("known_limitation", result)

    def test_preset_workaround_names_its_version_floor(self):
        # The Fairlight preset methods are absent on 19.x (confirmed live on
        # 19.1.3); pointing an older build at them without saying so misleads.
        timeline = TimelineStub()
        timeline.item.SetProperty = lambda key, value: False
        lim = _safe_set_audio_properties(
            timeline, {"properties": {"Volume": -6}, "restore": False}
        )["known_limitation"]

        preset = [w for w in lim["workarounds"] if "apply_fairlight_preset" in w]
        self.assertEqual(len(preset), 1)
        self.assertIn("20.2.2", preset[0])


if __name__ == "__main__":
    unittest.main()
