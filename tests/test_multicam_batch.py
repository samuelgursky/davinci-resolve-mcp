"""media_pool.create_multicam_clips: many native multicams in one call (#444)."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

import src.server as server
from src.utils import destructive_hook
from src.utils.execution_lifecycle import classify_operation_risk


def _clip(clip_id, name, kind="Video + Audio"):
    return SimpleNamespace(GetUniqueId=lambda: clip_id, GetName=lambda: name,
                           GetClipProperty=lambda key: kind if key == "Type" else None)


class _Pool:
    MULTICAM_ANGLE_SYNC_TIMECODE = 2.0

    def __init__(self):
        self.clips = [_clip(f"id-{n}", f"{n}.mp4") for n in "abcd"]
        self.walks, self.calls, self.answer = 0, [], None
        self.root = SimpleNamespace(GetClipList=self._list, GetSubFolderList=lambda: [])

    def _list(self):
        self.walks += 1
        return list(self.clips)

    def GetRootFolder(self):
        return self.root

    def CreateMulticamClip(self, clips, options):
        self.calls.append(([c.GetUniqueId() for c in clips], options))
        if self.answer:
            return self.answer(options["name"])
        clip = _clip(f"mc-{len(self.calls)}", options["name"], "Multicam")
        self.clips.append(clip)
        return [clip]


ONE = {"name": "199A-1", "clip_ids": ["id-a", "id-b"]}
TWO = {"name": "199A-2", "clip_ids": ["id-c", "id-d"]}


class CreateMulticamClipsTest(unittest.TestCase):
    def setUp(self):
        self.pool = _Pool()

    def call(self, multicams, **params):
        with mock.patch.object(server, "_get_mp", return_value=(None, mock.Mock(), self.pool, None)), \
                mock.patch.object(server, "get_resolve", return_value=self.pool):
            return server.media_pool("create_multicam_clips", {"multicams": multicams, **params})

    def test_creates_each_and_the_same_call_again_creates_nothing(self):
        result = self.call([ONE, TWO])
        self.assertTrue(result["success"], result)
        self.assertEqual(result["counts"], {"created": 2, "exists": 0, "failed": 0})
        self.assertEqual([ids for ids, _ in self.pool.calls], [["id-a", "id-b"], ["id-c", "id-d"]])
        self.assertEqual(result["results"][0]["created"], [{"id": "mc-1", "name": "199A-1"}])
        self.assertNotIn("warning", result["results"][0])
        self.assertEqual(self.pool.walks, 1)
        again = self.call([ONE, TWO])
        self.assertTrue(again["success"])
        self.assertEqual(again["counts"], {"created": 0, "exists": 2, "failed": 0})
        self.assertEqual(again["results"][0]["existing_clip_ids"], ["mc-1"])
        self.assertIn("Only the name was compared", again["results"][0]["note"])
        self.assertEqual(len(self.pool.calls), 2)

    def test_an_entrys_options_win_over_the_shared_ones(self):
        self.call([{**ONE, "options": {"splitAtGaps": True}}, TWO],
                  options={"splitAtGaps": False, "angleSyncMode": "MULTICAM_ANGLE_SYNC_TIMECODE"})
        self.assertEqual([options for _, options in self.pool.calls], [
            {"splitAtGaps": True, "angleSyncMode": 2.0, "name": "199A-1"},
            {"splitAtGaps": False, "angleSyncMode": 2.0, "name": "199A-2"}])

    def test_bad_entries_fail_alone(self):
        ids = ["id-a", "id-b"]
        bad = {
            "needs an object": "text",
            "Unknown field": {**ONE, "name": "u", "clips": []},
            "name must be": {"clip_ids": ids},
            "at least two": {"name": "one", "clip_ids": ["id-a"]},
            "must not contain duplicates": {"name": "dup", "clip_ids": ["id-a", "id-a"]},
            "not found: gone": {"name": "missing", "clip_ids": ["id-a", "gone"]},
            "Unknown multicam option": {"name": "opt", "clip_ids": ids, "options": {"nope": 1}},
            "options must be": {"name": "opt2", "clip_ids": ids, "options": []},
            "not inside options": {"name": "opt3", "clip_ids": ids, "options": {"name": "x"}},
        }
        result = self.call([*bad.values(), TWO])
        self.assertFalse(result["success"])
        self.assertEqual(result["counts"], {"created": 1, "exists": 0, "failed": len(bad)})
        for expected, row in zip(bad, result["results"]):
            self.assertIn(expected, row["error"])
            self.assertEqual(row["status"], "failed")
        self.assertEqual([ids for ids, _ in self.pool.calls], [["id-c", "id-d"]])

    def test_two_entries_with_one_name_are_both_refused(self):
        result = self.call([ONE, {**TWO, "name": " 199A-1 "}])
        self.assertEqual(result["counts"]["failed"], 2)
        self.assertEqual(self.pool.calls, [])

    def test_a_name_held_by_another_or_unreadable_type_is_refused(self):
        def unreadable(_key):
            raise RuntimeError("no")
        for clip in (_clip("t", "199A-1", "Timeline"), _clip("t", "199A-1", None),
                     SimpleNamespace(GetUniqueId=lambda: "t", GetName=lambda: "199A-1", GetClipProperty=unreadable)):
            self.pool = _Pool()
            self.pool.clips.append(clip)
            row = self.call([ONE])["results"][0]
            self.assertIn("already has a clip with this name", row["error"])
            self.assertEqual(self.pool.calls, [])

    def test_a_refusal_or_a_raise_does_not_stop_the_rest(self):
        good = _clip("mc", "199A-2", "Multicam")

        def lost():
            raise RuntimeError("bridge lost")
        for answer in (lambda: [], lambda: None, lambda: True, lambda: [None], lost):
            self.pool = _Pool()
            self.pool.answer = lambda name, answer=answer: answer() if name == "199A-1" else [good]
            result = self.call([ONE, TWO])
            self.assertEqual([row["status"] for row in result["results"]], ["failed", "created"])
            self.assertFalse(result["success"])
            if answer is not lost:
                self.assertEqual(result["results"][0]["error"], "Resolve did not create the multicam clip")
        self.assertIn("bridge lost", result["results"][0]["error"])

    def test_another_name_from_resolve_is_reported(self):
        self.pool.answer = lambda name: [_clip("mc", name + " 1", "Multicam")]
        row = self.call([ONE])["results"][0]
        self.assertEqual(row["status"], "created")
        self.assertIn("another name", row["warning"])

    def test_dry_run_creates_nothing(self):
        self.pool.clips.append(_clip("old", "199A-2", "Multicam"))
        for name in ("dry_run", "dryRun"):
            result = self.call([ONE, TWO], **{name: True})
            self.assertEqual(result["counts"], {"would_create": 1, "exists": 1, "failed": 0})
            self.assertTrue(result["dry_run"])
        self.assertEqual(self.pool.calls, [])

    def test_all_channels_checks_effective_options_for_each_row(self):
        self.pool.MULTICAM_AUDIO_ALL = 3.0
        self.pool.clips.append(_clip("wav", "Recorder", "Audio"))
        row = {"name": "With recorder", "clip_ids": ["id-a", "id-b", "wav"]}
        shared = {"multicamAudioMode": "MULTICAM_AUDIO_ALL"}
        result = self.call([row, ONE], options=shared)
        self.assertEqual([r["status"] for r in result["results"]], ["failed", "created"])
        self.assertIn("All Channels", result["results"][0]["error"])
        self.assertEqual(len(self.pool.calls), 1)
        self.assertEqual(self.pool.calls[0][0], ONE["clip_ids"])
        for dry in (True, False):
            result = self.call([{**row, "options": {"multicamAudioMode": 3}}], dry_run=dry)
            self.assertIn("All Channels", result["results"][0]["error"])
            self.assertEqual(len(self.pool.calls), 1)
        allowed = self.call([{**row, "options": {"multicamAudioMode": 2}}], options=shared)
        self.assertTrue(allowed["success"])
        self.assertEqual(self.pool.calls[-1][1]["multicamAudioMode"], 2)

    def test_named_all_channels_override_survives_a_disappearing_constant(self):
        self.pool.clips[1] = _clip("id-b", "Recorder", "Audio")
        row = {**ONE, "options": {"multicamAudioMode": "MULTICAM_AUDIO_ALL"}}
        binding = mock.PropertyMock(side_effect=[17, None])
        with mock.patch.object(_Pool, "MULTICAM_AUDIO_ALL", binding, create=True):
            result = self.call([row], options={"multicamAudioMode": 1})
        self.assertEqual(self.pool.calls, [])
        self.assertIn("All Channels", result["results"][0]["error"])

    def test_observed_all_channels_value_is_guarded_across_rows_in_both_orders(self):
        one = {**ONE, "options": {"multicamAudioMode": "MULTICAM_AUDIO_ALL"}}
        two = {**TWO, "options": {"multicamAudioMode": 17}}
        cases = (
            ("named_first", [one, two], [17, None]),
            ("numeric_first", [two, one], [None, 17]),
        )
        for label, rows, side_effect in cases:
            for dry_run in (True, False):
                with self.subTest(order=label, dry_run=dry_run):
                    self.pool = _Pool()
                    self.pool.clips[1] = _clip("id-b", "b.wav", "Audio")
                    self.pool.clips[3] = _clip("id-d", "d.wav", "Audio")
                    binding = mock.PropertyMock(side_effect=side_effect)
                    with mock.patch.object(_Pool, "MULTICAM_AUDIO_ALL", binding, create=True):
                        result = self.call(rows, dry_run=dry_run)
                    self.assertFalse(result["success"])
                    self.assertEqual(self.pool.calls, [])
                    self.assertEqual([r["status"] for r in result["results"]], ["failed", "failed"])
                    for row in result["results"]:
                        self.assertIn("All Channels", row["error"])

    def test_retroactive_all_channels_guard_rechecks_video_inputs_at_apply(self):
        self.pool.clips = [_clip(f"id-{n}", f"{n}.mp4", "Video") for n in "abcd"]
        last = self.pool.clips[3]

        def first_create(name):
            last.GetClipProperty = mock.Mock(return_value="Audio")
            return [_clip("new", name, "Multicam")]

        self.pool.answer = first_create
        rows = [
            {"name": "199A-0", "clip_ids": ["id-a", "id-c"]},
            {**TWO, "options": {"multicamAudioMode": 17}},
            {**ONE, "options": {"multicamAudioMode": "MULTICAM_AUDIO_ALL"}},
        ]
        binding = mock.PropertyMock(side_effect=[None, 17])
        with mock.patch.object(_Pool, "MULTICAM_AUDIO_ALL", binding, create=True):
            result = self.call(rows)
        self.assertEqual([r["status"] for r in result["results"]], ["created", "failed", "created"])
        self.assertEqual([ids for ids, _ in self.pool.calls], [["id-a", "id-c"], ["id-a", "id-b"]])
        self.assertIn("All Channels", result["results"][1]["error"])

    def test_unavailable_all_lookup_does_not_abort_an_unrelated_row(self):
        self.pool.MULTICAM_AUDIO_SOURCE = 1
        for mode in (1, "MULTICAM_AUDIO_SOURCE", "MULTICAM_AUDIO_ALL"):
            with self.subTest(mode=mode):
                self.pool.calls.clear()
                self.pool.clips = [_clip(f"id-{n}", f"{n}.mp4") for n in "abcd"]
                self.pool.clips[1] = _clip("id-b", "b.wav", "Audio")
                rows = [{**ONE, "options": {"multicamAudioMode": mode}}, TWO]
                binding = mock.PropertyMock(side_effect=RuntimeError("not available"))
                with mock.patch.object(_Pool, "MULTICAM_AUDIO_ALL", binding, create=True):
                    result = self.call(rows)
                self.assertEqual(result["results"][1]["status"], "created")
                if mode == "MULTICAM_AUDIO_ALL":
                    self.assertIn("Constant unavailable", result["results"][0]["error"])
                    self.assertEqual([c[0] for c in self.pool.calls], [TWO["clip_ids"]])
                else:
                    self.assertEqual(result["counts"]["created"], 2)

    def test_later_all_channels_row_rechecks_clip_types_after_the_first_create(self):
        for changed in ("Audio", None, RuntimeError("type unavailable")):
            with self.subTest(changed=changed):
                self.pool = _Pool()
                self.pool.MULTICAM_AUDIO_ALL = 17.0
                last = self.pool.clips[3]

                def first_create(name):
                    last.GetClipProperty = mock.Mock(side_effect=[changed])
                    return [_clip("new", name, "Multicam")]

                self.pool.answer = first_create
                result = self.call([ONE, TWO], options={"multicamAudioMode": "MULTICAM_AUDIO_ALL"})
                self.assertEqual(len(self.pool.calls), 1)
                self.assertEqual([r["status"] for r in result["results"]], ["created", "failed"])
                message = result["results"][1]["error"]
                self.assertIn("All Channels", message)
                self.assertIn("Input 2", message)
                self.assertNotIn("type unavailable", message)

    def test_all_channels_preview_and_source_override_only_read_types_when_needed(self):
        self.pool.clips[1].GetClipProperty = mock.Mock(return_value="Video")
        self.pool.clips[2].GetClipProperty = mock.Mock(return_value="Audio")
        rows = [ONE, {**TWO, "options": {"multicamAudioMode": 1}}]
        result = self.call(rows, options={"multicamAudioMode": 3}, dry_run=True)
        self.assertTrue(result["success"])
        self.assertEqual(self.pool.calls, [])
        self.pool.clips[1].GetClipProperty.assert_called_once_with("Type")
        self.pool.clips[2].GetClipProperty.assert_not_called()

    def test_bad_arguments_and_an_older_resolve(self):
        for bad in (None, [], {}, "x"):
            self.assertEqual(self.call(bad)["error"]["category"], "invalid_input")
        for bad in ([], "x", {"name": "shared"}):
            self.assertEqual(self.call([ONE], options=bad)["error"]["category"], "invalid_input")
        self.pool.CreateMulticamClip = None
        self.assertIn("error", self.call([ONE], dry_run=True))

    def test_it_is_a_registered_rated_write_with_a_dry_run(self):
        self.assertTrue(destructive_hook.is_destructive("media_pool", "create_multicam_clips"))
        risk = classify_operation_risk("media_pool", "create_multicam_clips", {}).to_dict()
        self.assertTrue(risk["recognised"] and risk["destructive"])


if __name__ == "__main__":
    unittest.main()
