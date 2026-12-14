"""The small editorial readers report what they measured, and nothing they did not.

Each of these either proposed removing live speech, called something unmeasured
a pass, or put a finding in the wrong place. Every case has a control: the
ordinary input that must keep reading the way it did.
"""
from __future__ import annotations

import math
import unittest
from unittest import mock

from src.utils import (broll_placement, cut_ir, film_cues, rule_of_six, shot_assembly,
                       silence_ripple, split_edits)


def cue(text, start, end):
    return {"text": text, "start": start, "end": end}


class CutProposalsNeverCoverDialogue(unittest.TestCase):
    def _kinds(self, cues):
        return [(c["kind"], c["span"]) for c in cut_ir.detect_cuts_pass1(cues)]

    def test_a_second_subtitle_track_talking_through_the_gap_is_not_a_pause(self):
        # Track 1 then track 2, as the transcript reader lists them.
        cues = [cue("first", 0, 20), cue("second", 400, 420), cue("the other speaker", 30, 390)]
        self.assertEqual([k for k in self._kinds(cues) if k[0] == "long_pause"], [])

    def test_a_long_cue_under_a_short_one_holds_the_gap(self):
        cues = [cue("a long line that runs on", 0, 300), cue("a short one", 10, 30), cue("next", 310, 330)]
        self.assertEqual(self._kinds(cues), [])

    def test_the_same_line_on_two_tracks_at_once_is_not_a_stammer(self):
        self.assertEqual(self._kinds([cue("hello there", 0, 24), cue("hello there", 0, 24)]), [])

    def test_a_filler_under_another_speakers_line_is_not_cut(self):
        self.assertEqual(self._kinds([cue("the real point", 0, 60), cue("um", 20, 30)]), [])

    def test_a_cue_with_no_times_holds_the_gap_it_sits_in(self):
        cues = [cue("first", 0, 20), cue("somewhere in here", None, None), cue("second", 400, 420)]
        self.assertEqual([k for k in self._kinds(cues) if k[0] == "long_pause"], [])

    def test_control_a_real_pause_is_found_whatever_the_cue_order(self):
        for cues in ([cue("a", 0, 20), cue("b", 200, 220)], [cue("b", 200, 220), cue("a", 0, 20)]):
            self.assertEqual(self._kinds(cues), [("long_pause", {"start": 20, "end": 200})])


def item(start, end):
    return {"timeline_start_frame": start, "timeline_end_frame": end}


class CheckerboardedSplitEdits(unittest.TestCase):
    def _join(self, audio):
        out = split_edits.classify_joins([item(0, 100), item(100, 200)], audio)
        return next(j for j in out["joins"] if j["picture_frame"] == 100)

    def test_outgoing_sound_running_on_under_an_exact_incoming_start_is_an_l_cut(self):
        join = self._join([item(0, 112), item(100, 200)])
        self.assertEqual((join["shape"], join["offset_frames"]), (split_edits.SHAPE_L, 12))

    def test_incoming_sound_starting_early_over_an_exact_outgoing_end_is_a_j_cut(self):
        join = self._join([item(0, 100), item(88, 200)])
        self.assertEqual((join["shape"], join["offset_frames"]), (split_edits.SHAPE_J, -12))

    def test_control_checkerboarded_straight_cuts_stay_straight(self):
        self.assertEqual(self._join([item(0, 100), item(100, 200)])["shape"], split_edits.SHAPE_STRAIGHT)


class RuleOfSixCoverage(unittest.TestCase):
    def test_too_few_shots_to_assess_is_not_a_pass(self):
        out = rule_of_six.audit(criterion_results={
            "rhythm": {"state": "PASS", "detail": "too few", "insufficient_data": True}})
        row = next(r for r in out["criteria"] if r["criterion"] == "rhythm")
        self.assertNotIn(row["state"], ("PASS", "FLAG"))
        self.assertEqual(out["coverage"]["assessed_criteria"], 0)

    def test_findings_sort_by_frame_number_not_by_its_text(self):
        rows = rule_of_six.sort_findings([
            {"scope": "moment", "criterion": "rhythm", "at": at} for at in (100000, 86400, "01:00:00:00", None)])
        self.assertEqual([r["at"] for r in rows][:2], [86400, 100000])

    def test_control_a_measured_pass_still_counts(self):
        out = rule_of_six.audit(criterion_results={"rhythm": {"state": "PASS", "detail": "ok"}})
        self.assertEqual(out["coverage"]["assessed_criteria"], 1)


def shot(name, start, end, **kw):
    return {"name": name, "start_seconds": start, "end_seconds": end, **kw}


class ShotAssembly(unittest.TestCase):
    def test_a_long_shot_keeps_the_cluster_open_past_a_short_one_inside_it(self):
        clusters = shot_assembly.cluster_shots([shot("wide", 0, 100), shot("insert", 10, 12), shot("tail", 105, 110)])
        self.assertEqual([c["shots"] for c in clusters], [["wide", "insert", "tail"]])
        self.assertEqual(shot_assembly.cluster_shots([shot("wide", 0, 100), shot("insert", 10, 12)])[0]["end_seconds"], 100)

    def test_a_rejected_flash_frame_neither_appears_in_nor_bridges_a_cluster(self):
        out = shot_assembly.plan_string_out([shot("a", 0, 10), shot("flash", 35, 35.1), shot("b", 60, 70)])
        self.assertEqual([c["shots"] for c in out["clusters"]], [["a"], ["b"]])

    def test_a_motion_reading_that_is_not_a_number_is_unmeasured(self):
        ranked = shot_assembly.rank_shots([shot("nan", 0, 5, motion_energy=math.nan), shot("still", 5, 9, motion_energy=0.1)])
        self.assertEqual([(s["shot"], s["motion_measured"]) for s in ranked["shots"]], [("still", True), ("nan", False)])

    def test_a_shot_without_times_is_rejected_not_a_crash(self):
        ranked = shot_assembly.rank_shots([shot("untimed", None, None), shot("ok", 0, 5)])
        self.assertEqual([s["shot"] for s in ranked["shots"]], ["ok"])
        self.assertEqual([r["shot"] for r in ranked["rejected"]], ["untimed"])

    def test_control_a_real_gap_still_splits(self):
        self.assertEqual(len(shot_assembly.cluster_shots([shot("a", 0, 10), shot("b", 60, 70)])), 2)


class ProtectedBeats(unittest.TestCase):
    def test_a_protected_beat_is_not_covered_through_one_that_overlaps_it(self):
        beats = [{"start_seconds": 0, "end_seconds": 10},
                 {"start_seconds": 4, "end_seconds": 6, "protected": True}]
        out = broll_placement.place(beats, [{"name": "c", "duration_seconds": 10}])
        for row in out["placements"]:
            self.assertFalse(row["start_seconds"] < 6 and row["end_seconds"] > 4, row)

    def test_control_a_protected_beat_elsewhere_changes_nothing(self):
        beats = [{"start_seconds": 0, "end_seconds": 4},
                 {"start_seconds": 4, "end_seconds": 6, "protected": True}]
        out = broll_placement.place(beats, [{"name": "c", "duration_seconds": 10}])
        self.assertEqual((out["placements"][0]["start_seconds"], out["placements"][0]["end_seconds"]), (0.15, 3.85))


ASTATS_MUTED_RIGHT = """
[Parsed_astats_0 @ 0x1] Channel: 1
[Parsed_astats_0 @ 0x1] RMS peak dB: -18.0
[Parsed_astats_0 @ 0x1] RMS through dB: -56.0
[Parsed_astats_0 @ 0x1] Channel: 2
[Parsed_astats_0 @ 0x1] RMS peak dB: -inf
[Parsed_astats_0 @ 0x1] RMS through dB: -inf
[Parsed_astats_0 @ 0x1] Overall
[Parsed_astats_0 @ 0x1] RMS peak dB: -18.0
[Parsed_astats_0 @ 0x1] RMS through dB: -inf
"""


class SilenceGate(unittest.TestCase):
    def test_a_muted_channel_does_not_read_as_digital_silence(self):
        levels = silence_ripple._parse_astats_levels(ASTATS_MUTED_RIGHT)
        self.assertEqual(levels, (-56.0, -18.0))
        self.assertEqual(silence_ripple._gate_from_levels(*levels).basis, "measured_dynamics")

    def test_a_gate_above_the_whole_programme_is_refused(self):
        for quiet in (-90.0, float("-inf")):
            gate = silence_ripple._gate_from_levels(quiet, -62.0)
            self.assertFalse(gate.usable, gate)
            self.assertTrue(gate.reason)

    def test_control_ordinary_levels_still_calibrate(self):
        gate = silence_ripple._gate_from_levels(-56.0, -18.0)
        self.assertTrue(gate.usable)
        self.assertTrue(-56.0 < gate.gate_db < -18.0)

    def test_streams_that_will_not_merge_are_resampled_not_dropped(self):
        calls = []

        def run(args, *a, **k):
            calls.append(args)
            return (1, "", "") if len(calls) == 1 else (0, "", "")

        with mock.patch("src.utils.media_analysis._run_command", side_effect=run), \
             mock.patch.object(silence_ripple, "audio_stream_count", return_value=2), \
             mock.patch.object(silence_ripple.os.path, "isfile", return_value=True), \
             mock.patch.object(silence_ripple, "ffmpeg_input", return_value=["-i", "x"]):
            silence_ripple.detect_silence_in_range("x", 0, 10, min_duration_sec=0.5)
            calls_detect = list(calls)
            calls.clear()
            silence_ripple.calibrate_silence_gate("x", 0, 10)
        for second in (calls_detect[1], calls[1]):
            graph = second[second.index("-filter_complex") + 1]
            self.assertIn("[0:a:1]", graph)
            self.assertIn("aresample", graph)

    def test_silence_at_a_clip_edge_leaves_no_stub(self):
        strip = silence_ripple.apply_silence_handles(
            [(0.0, 2.0), (8.0, 10.0)], pre_head_sec=0.1, post_tail_sec=0.2, range_start=0.0, range_end=10.0)
        self.assertEqual([(round(a, 3), round(b, 3)) for a, b in strip], [(0.0, 1.8), (8.1, 10.0)])

    def test_control_silence_between_words_keeps_both_guards(self):
        strip = silence_ripple.apply_silence_handles(
            [(3.0, 5.0)], pre_head_sec=0.1, post_tail_sec=0.2, range_start=0.0, range_end=10.0)
        self.assertEqual([(round(a, 3), round(b, 3)) for a, b in strip], [(3.1, 4.8)])


class CueClock(unittest.TestCase):
    def test_every_spelling_of_an_ntsc_rate_is_the_same_clock(self):
        for text in ("29.97", "29.970", 29.97, "29.97 df", "29.97 NDF", "29.97003"):
            self.assertEqual((film_cues._rate(text).numerator, film_cues._rate(text).denominator), (30000, 1001), text)

    def test_control_whole_and_rational_rates_are_untouched(self):
        self.assertEqual(film_cues._rate("25"), 25)
        self.assertEqual(film_cues._rate("24.0"), 24)
        self.assertEqual(str(film_cues._rate("24000/1001")), "24000/1001")


if __name__ == "__main__":
    unittest.main()
