"""The analysis store's readers and side records: nothing stale, dropped or made up."""
import json
import math
import os
import sqlite3
import sys
import time
import unittest
from unittest import mock

from src.utils import (analysis_caps, analysis_memory, analysis_store, brain_edits, entities, media_analysis as ma,
                       media_analysis_jobs as jobs, media_pool_changes, strata, strata_analyzers, strata_faces,
                       strata_queries, strata_story, timeline_brain_db)
from tests._analysis_folder import analysis_folder
from tests.test_analysis_store import make_report
from tests.test_strata import make_report_with_words

CAPS = {"tools": {"ffmpeg": {"available": True}, "ffprobe": {"available": True}},
        "transcription": {"available": True, "backends": ["fake"]}}


class Base(unittest.TestCase):
    def setUp(self):
        folder = analysis_folder()
        self.base = folder.__enter__()
        self.addCleanup(folder.__exit__, None, None, None)
        self.root = os.path.join(self.base, "project-aaaaaaaaaa")
        os.makedirs(self.root)

    def write(self, *parts, payload):
        path = os.path.join(self.root, *parts)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(payload if isinstance(payload, str) else json.dumps(payload))
        return path

    def report(self, report=None, name="clip-a", root=None):
        path = os.path.join(root or self.root, "clips", name, "analysis.json")
        return self.write(path, payload=report or make_report())


class SearchIndex(Base):
    def rows(self, sql):
        conn = sqlite3.connect(os.path.join(self.root, ma.ANALYSIS_INDEX_FILENAME))
        try:
            return conn.execute(sql).fetchall()
        finally:
            conn.close()

    def build(self):
        result = ma.build_analysis_index(self.root)
        self.assertTrue(result["success"], result)
        self.assertEqual(result["failed_report_count"], 0, result["failed_reports"])

    def found(self, text):
        return [row["summary"] for row in ma.query_analysis_index(self.root, text, result_types=["transcript"])["results"]]

    def test_a_corrected_transcript_keeps_its_times(self):
        self.report()
        self.write("clips", "clip-a", "transcript-corrections.json", payload={
            "segments": [{"start_seconds": 1.5, "end_seconds": 3.0, "text": "hello Ana"}]})
        self.build()
        self.assertEqual(self.rows("SELECT start_seconds, end_seconds, text FROM transcript_segments"),
                         [(1.5, 3.0, "hello Ana")])

    def test_a_deleted_transcript_stays_deleted(self):
        report = make_report()
        report["transcription"]["text"] = "hello there general kenobi"
        self.report(report)
        self.write("clips", "clip-a", "transcript-corrections.json", payload={
            "segments": [{"start_seconds": 0, "end_seconds": 1, "text": "hello", "deleted": True}]})
        self.build()
        self.assertEqual(self.found("kenobi"), [])

    def test_position_zero_is_a_position(self):
        report = make_report()
        report["clip"]["timeline_occurrences"] = [{"start": 0, "end": 48,
                                                   "item_index": 0, "track_index": 1}]
        self.report(report)
        self.build()
        self.assertEqual(self.rows("SELECT start_frame, end_frame, item_index, track_index FROM timeline_occurrences"),
                         [(0, 48, 0, 1)])

    def test_words_outside_ascii_are_found(self):
        report = make_report()
        report["transcription"]["segments"] = [{"start": 0, "end": 1, "text": "über die Brücke"},
                                               {"start": 1, "end": 2, "text": "100 percent"}]
        self.report(report)
        self.build()
        self.assertEqual(self.found("Brücke"), ["über die Brücke"])
        self.assertEqual(self.found("%"), [])
        self.assertEqual(self.found("percent"), ["100 percent"])

    def test_two_projects_reports_of_one_clip_are_both_indexed(self):
        own = self.report()
        linked = self.report(root=os.path.join(self.base, "other-bbbbbbbbbb"))
        with mock.patch.object(ma, "_iter_analysis_report_files", return_value=[own, linked]):
            self.build()
        self.assertEqual(self.rows("SELECT COUNT(*) FROM clips"), [(2,)])

    def test_a_damaged_index_or_report_is_an_answer_not_a_crash(self):
        self.write(ma.ANALYSIS_INDEX_FILENAME, payload="not a database " * 100)
        self.assertEqual(ma.analysis_index_status(self.root)["status"], "index_unreadable")
        self.assertEqual(ma.query_analysis_index(self.root, "x")["status"], "index_unreadable")
        self.write("clips", "clip-a", "analysis.json", payload="{ cut")
        self.assertFalse(ma.load_report(self.root, clip_dir="clip-a")["success"])


class Summaries(Base):
    def test_every_report_is_named(self):
        self.report()
        row = ma.summarize_reports(self.root)["provenance"]["source_reports"][0]
        self.assertEqual(row["clip_name"], "Sample Clip.mp4")
        self.assertEqual(row["clip_id"], "11111111-2222-3333-4444-555555555555")

    def test_reading_does_not_create_a_database(self):
        self.report()
        ma.summarize_reports(self.root)
        ma.build_analysis_index(self.root)
        self.assertFalse(os.path.exists(timeline_brain_db.db_path_for_project(self.root)))

    def test_a_written_briefing_survives_the_next_analysis(self):
        manifest = {"project_name": "P", "clips": []}
        self.assertTrue(analysis_memory.regenerate_bin_summary_from_manifest(self.root, manifest)["success"])
        token = entities.prepare_bin_briefing(self.root).get("briefing_token")
        for text in ("Two clips of a gate.", "Three clips of a gate."):
            self.assertTrue(entities.commit_bin_summary(self.root, briefing=text, briefing_token=token)["success"])
            for _ in range(2):
                analysis_memory.regenerate_bin_summary_from_manifest(self.root, manifest)
            with open(analysis_memory.bin_summary_path(self.root), encoding="utf-8") as handle:
                kept = handle.read()
            self.assertEqual(kept.count("# Bin briefing"), 1)
            self.assertEqual(kept.count("# Bin summary —"), 1)
            self.assertIn(text, kept)
        self.assertNotIn("Two clips", kept)

    def test_clips_without_an_id_are_still_named(self):
        manifest = {"clips": [{"success": True, "record": {"file_path": "/m/a.mov"}},
                              {"success": False, "record": {"file_path": "/m/b.mov"}}]}
        ma._annotate_partial_success(manifest)
        self.assertTrue(manifest["partial_success"])
        self.assertEqual(manifest["failed_clip_ids"], ["/m/b.mov"])


class OneRun(Base):
    """A run over generated files, with the media tools answered by the test."""

    VIDEO = {"index": 0, "codec_type": "video", "r_frame_rate": "24/1"}
    AUDIO = {"index": 1, "codec_type": "audio"}

    def analyze(self, transcribe, streams, names=("a.mov",)):
        media = os.path.join(self.base, "media")
        os.makedirs(media, exist_ok=True)
        records = []
        for name in names:
            with open(os.path.join(media, name), "wb") as handle:
                handle.write(b"x")
            records.append({"file_path": os.path.join(media, name), "clip_name": name})
        params = {"analysis_root": self.root, "depth": "quick", "vision": {"enabled": False},
                  "transcription": {"enabled": True}, "force_refresh": True}
        plan = ma.build_plan(project_name="P", project_id="1", records=records, target={"type": "clip"},
                             params=params, capabilities=CAPS)
        technical = {"success": True, "summary": ma._ffprobe_summary(
            {"streams": streams, "format": {"duration": "2.0"}})}
        with mock.patch.object(ma, "_ffprobe", return_value=technical), \
                mock.patch.object(ma, "_transcribe", side_effect=transcribe) as called:
            return ma.execute_plan(plan, params=params, capabilities=CAPS), called.call_count

    def test_a_clip_without_sound_is_not_a_failed_transcription(self):
        manifest, called = self.analyze(lambda *a: {"success": False, "status": "failed"}, [self.VIDEO])
        self.assertTrue(manifest["success"], manifest)
        self.assertEqual(called, 0)

    def test_one_clips_transcriber_does_not_end_the_run(self):
        answers = [RuntimeError("model broke"), {"success": True, "segments": [], "text": ""}]
        manifest, called = self.analyze(answers, [self.VIDEO, self.AUDIO], names=("a.mov", "b.mov"))
        self.assertEqual((called, len(manifest["clips"])), (2, 2))
        self.assertIn("model broke", json.dumps(manifest["clips"][0]))
        self.assertTrue(manifest["clips"][1]["success"], manifest)

    def test_a_clip_the_database_refused_is_named(self):
        with mock.patch.object(analysis_store, "ingest_report", side_effect=sqlite3.OperationalError("disk full")):
            manifest, _ = self.analyze([{"success": True, "segments": [], "text": ""}], [self.VIDEO, self.AUDIO])
        self.assertEqual(manifest["db_ingest_failed_clips"], ["a.mov"])


class RelinkedClips(Base):
    def flags(self):
        with open(os.path.join(self.base, ma.ANALYSIS_REGISTRY_FILENAME), encoding="utf-8") as handle:
            return {os.path.basename(os.path.dirname(os.path.dirname(os.path.dirname(e["analysis_json"])))):
                    bool(e.get("superseded_by_relink")) for e in json.load(handle)["entries"]}

    def test_only_this_projects_clip_is_marked_until_it_is_analyzed_again(self):
        other = os.path.join(self.base, "other-bbbbbbbbbb")
        self.report()
        self.report(root=other)
        ma.update_analysis_registry(self.root)
        ma.update_analysis_registry(other)
        marked = ma.mark_registry_stale_for_clip(project_root=self.root, clip_id=make_report()["clip"]["clip_id"])
        self.assertEqual(marked["matched"], 1)
        self.assertEqual(self.flags(), {"project-aaaaaaaaaa": True, "other-bbbbbbbbbb": False})
        ma.update_analysis_registry(self.root)
        self.assertTrue(self.flags()["project-aaaaaaaaaa"])
        self.report(make_report(analyzed_at="2999-01-01T00:00:00Z"))
        ma.update_analysis_registry(self.root)
        self.assertFalse(self.flags()["project-aaaaaaaaaa"])


class MeasuredMedia(unittest.TestCase):
    def test_cover_art_is_not_video(self):
        audio = {"codec_type": "audio", "index": 0}
        art = {"codec_type": "video", "index": 1, "r_frame_rate": "90000/1", "disposition": {"attached_pic": 1}}
        picture = {"codec_type": "video", "index": 1, "r_frame_rate": "24/1", "disposition": {"attached_pic": 0}}
        self.assertEqual(ma._ffprobe_summary({"streams": [audio, art]})["video"], [])
        self.assertEqual(len(ma._ffprobe_summary({"streams": [audio, picture]})["video"]), 1)

    def test_very_small_silence_times_keep_their_pairs(self):
        text = ("silence_start: 8.33333e-05\nsilence_end: 2.5 | silence_duration: 2.49992\n"
                "silence_start: 7\nsilence_end: 9 | silence_duration: 2\n")
        self.assertEqual([(round(r["start"], 3), r["end"]) for r in ma._parse_silencedetect(text)], [(0.0, 2.5), (7.0, 9.0)])

    def test_a_frame_grab_that_hangs_is_killed_with_its_children(self):
        with mock.patch.object(ma, "_run_command_bytes", return_value=(124, b"", "timed out")) as run:
            self.assertIsNone(ma._raw_frame(os.path.abspath(__file__), 0.0))
        self.assertEqual(run.call_args.kwargs["timeout"], 180)

    def test_bytes_come_back_unchanged(self):
        code, out, _ = ma._run_command_bytes(
            [sys.executable, "-c", "import sys; sys.stdout.buffer.write(bytes([0, 255, 13, 10]))"], timeout=60)
        self.assertEqual((code, out), (0, bytes([0, 255, 13, 10])))

    def test_windows_programs_come_from_path_only(self):
        folder = os.path.abspath(os.path.join(os.sep, "tools"))
        exe = os.path.join(folder, "ffmpeg.exe")
        with mock.patch.dict(os.environ, {"PATH": os.pathsep.join([".", folder])}), \
                mock.patch.object(ma.os.path, "isfile", side_effect=lambda path: path in (exe, os.path.join(".", "ffmpeg.exe"))):
            with mock.patch.object(ma.os, "name", "nt"):
                self.assertEqual(ma._program("ffmpeg"), exe)
                self.assertEqual(ma._program("unknown"), "unknown")
            with mock.patch.object(ma.os, "name", "posix"):
                self.assertEqual(ma._program("ffmpeg"), "ffmpeg")

    def test_whisper_never_returns_the_previous_transcript(self):
        with analysis_folder() as root:
            media = os.path.join(root, "a.mov")
            with open(media, "wb") as handle:
                handle.write(b"x")
            artifacts = {"analysis_json": os.path.join(root, "clip", "analysis.json")}
            outputs = [{"text": "first", "segments": [{"start": 0, "end": 1, "text": "first"}]}, None]

            def run(cmd, timeout=None, env=None):
                answer = outputs.pop(0)
                if answer:
                    with open(os.path.join(cmd[cmd.index("--output_dir") + 1], "a.json"), "w", encoding="utf-8") as out:
                        json.dump(answer, out)
                return 0, "", ""

            with mock.patch.object(ma.shutil, "which", return_value="whisper"), \
                    mock.patch.object(ma, "_run_command", side_effect=run), \
                    mock.patch.object(ma, "_write_transcript_artifacts"):
                self.assertTrue(ma._transcribe_with_whisper_cli(media, artifacts, {})["success"])
                second = ma._transcribe_with_whisper_cli(media, artifacts, {})
        self.assertFalse(second["success"])
        self.assertIn("no JSON", second["error"])

    def test_whisper_cpp_is_not_offered_while_it_cannot_run(self):
        with mock.patch.object(ma.shutil, "which", side_effect=lambda name: "/x" if name == "whisper-cli" else None), \
                mock.patch.object(ma.importlib.util, "find_spec", return_value=None):
            caps = ma.detect_capabilities(env={})
        self.assertNotIn("whisper_cpp", caps["transcription"]["backends"])
        self.assertFalse(caps["transcription"]["available"])
        self.assertTrue(caps["tools"]["whisper_cpp"]["available"])

    def test_a_number_that_is_not_one_is_ignored(self):
        self.assertIsNone(ma._coerce_optional_float("inf"))
        self.assertIsNone(ma._coerce_optional_float(float("nan")))
        self.assertEqual(ma._coerce_optional_float("2.5"), 2.5)


class MarkerPlan(unittest.TestCase):
    def plan(self, **notes):
        return ma._build_clip_marker_plan(
            {"fps": 24}, {"summary": {"format": {"duration_seconds": 20.0}, "video": [{"frame_rate": 24}]}},
            {"cut_analysis": {"shot_ranges": [{"index": 1, "start": 0.0, "end": 20.0}]}}, {}, {},
            {"clip_summary": "A gate.", "editing_notes": notes}, options={})

    def test_the_marker_says_what_the_note_said(self):
        plan = self.plan(best_moments=["00:00:04 she laughs"], qc_flags=[{"time_seconds": 6, "note": "focus lost"}])
        text = {m["type"]: m["visual_description"] for m in plan["markers"]}
        self.assertIn("she laughs", text["best_moment"])
        self.assertIn("focus lost", text["qc_warning"])
        self.assertIn("A gate.", text["qc_warning"])

    def test_no_marker_lies_after_the_end(self):
        plan = self.plan(best_moments=["00:05:00 late"], qc_flags=["framed 2:39:1"])
        self.assertEqual([m["type"] for m in plan["markers"]], ["shot"])
        self.assertEqual(plan["untimed_notes"][0]["reason"], "time_after_clip_end")


class OneRunsBudget(Base):
    def test_clips_of_one_run_share_the_days_budget(self):
        checked = []

        def check(**params):
            checked.append(params["estimated_vision_tokens"])
            return {"success": False, "status": "caps_exhausted"} if params["estimated_vision_tokens"] > 3500 else None

        frame = os.path.join(self.root, "f.jpg")
        with open(frame, "wb") as handle:
            handle.write(b"x")
        per_frame = ma.AVG_VISION_TOKENS_PER_FRAME
        options = {"vision": {}}
        motion = {"analysis_keyframes": [{"index": 1, "time_seconds": 0.0, "frame_path": frame}]}
        with mock.patch.object(ma, "_check_caps_pre_call", side_effect=check):
            runs = [ma.build_host_chat_paths_payload({"clip_id": str(i)}, motion, options, {"clip_dir": self.root})
                    for i in range(5)]
        allowed = 3500 // per_frame
        self.assertEqual([r["success"] for r in runs], [i < allowed for i in range(5)], checked)


    def test_a_budget_only_ever_fills(self):
        for tokens in (500, -400):
            analysis_caps.record_usage(project_root=self.root, scope=analysis_caps.SCOPE_DAY, scope_key=None,
                                       vision_tokens=tokens)
        used = analysis_caps.get_current_usage(project_root=self.root, scope=analysis_caps.SCOPE_DAY)
        self.assertEqual(used["vision_tokens"], 500)

    def test_yesterday_is_not_today(self):
        analysis_caps.record_usage(project_root=self.root, scope=analysis_caps.SCOPE_DAY, scope_key=None,
                                   vision_tokens=500)
        with timeline_brain_db.transaction(self.root) as conn:
            conn.execute("UPDATE analysis_token_usage SET day_bucket = '2001-01-01'")
        used = analysis_caps.get_current_usage(project_root=self.root, scope=analysis_caps.SCOPE_DAY)
        self.assertEqual(used["vision_tokens"], 0)

    def test_a_negative_limit_is_ignored_and_zero_is_a_limit(self):
        standard = analysis_caps.resolve_caps("standard")
        self.assertEqual(analysis_caps.resolve_caps("standard", {"frames_per_clip": -1}), standard)
        self.assertEqual(analysis_caps.resolve_caps("standard", {"frames_per_clip": 0}).frames_per_clip, 0)

    def test_a_trimmed_answer_is_still_an_object(self):
        answer = {"success": True, "record": {"clip_id": "c"}, **{f"k{i}": {"deep": ["x" * 90] * 4} for i in range(40)}}
        trimmed = analysis_caps.trim_response_payload(answer, 1500)
        self.assertIsInstance(trimmed, dict)
        self.assertEqual((trimmed["success"], trimmed["record"]), (True, {"clip_id": "c"}))


class SavedReportReuse(unittest.TestCase):
    def issues(self, before, now):
        def signature(asked):
            return {"layers": {"vision": {"enabled": True}}, **asked}

        return ma._report_cache_state({"analysis_signature": signature(before)}, signature(now))[0]

    def test_an_answer_that_repeats_its_token_is_an_answer(self):
        answer = {"clip_summary": "A gate.", "vision_token": "abc"}
        self.assertIn("vision", ma._layers_present_in_report({"visual": answer}))
        self.assertNotIn("vision", ma._layers_present_in_report(
            {"visual": {**answer, "status": "pending_host_analysis"}}))

    def test_a_report_made_with_less_is_not_reused(self):
        high, low = {"source_trust": "high"}, {"source_trust": "low"}
        self.assertEqual(self.issues(low, high), ["source_trust_raised"])
        self.assertEqual(self.issues(high, low), [])
        self.assertEqual(self.issues({"analysis_summary_style": "a"}, {"analysis_summary_style": "b"}),
                         ["analysis_summary_style_changed"])
        self.assertEqual(self.issues({"depth": "standard"}, {"depth": "deep"}), ["analysis_depth_lower_than_requested"])
        self.assertEqual(self.issues({}, {"source_trust": "high", "analysis_summary_style": "a", "depth": "deep"}), [])


class SideRecords(Base):
    def test_an_edit_is_recorded_whatever_the_direction_says(self):
        for word in ("tighter", {"to": 3}):
            logged = brain_edits.log_brain_edit(
                project_root=self.root, analysis_run_id="r", edit_type="timeline.delete_clips",
                target_metric="duration_seconds", metric_direction=word, params={"ids": [1]})
            self.assertTrue(logged["success"], logged)
        rows = timeline_brain_db.connect(self.root).execute("SELECT metric_direction, params_json FROM brain_edits").fetchall()
        self.assertEqual([r["metric_direction"] for r in rows], [None, None])
        self.assertEqual(json.loads(rows[0]["params_json"]), {"ids": [1], "unrecognized_direction": "tighter"})

    def test_a_media_pool_change_is_recorded_whatever_the_name_is(self):
        for name in ({"a": 1}, ["x"], "plain"):
            logged = media_pool_changes.log_media_pool_change(
                project_root=self.root, analysis_run_id=None, action="rename", params={"clip_id": "c", "name": name})
            self.assertTrue(logged["success"])
        rows = timeline_brain_db.connect(self.root).execute("SELECT target_name FROM media_pool_changes").fetchall()
        self.assertEqual([r[0] for r in rows], ['{"a": 1}', '["x"]', "plain"])

    def test_drop_frame_rates_and_unreadable_timelines(self):
        class Timeline:
            def GetSetting(self, _):
                return "29.97 DF"

            def GetStartFrame(self):
                return 0

            def GetEndFrame(self):
                return 2997

            def GetTrackCount(self, _):
                raise RuntimeError("gone")

        self.assertAlmostEqual(brain_edits.capture_metric("duration_seconds", Timeline()), 100.0)
        self.assertIsNone(brain_edits.capture_metric("gap_count", Timeline()))


class BatchJobs(Base):
    def setUp(self):
        super().setUp()
        media = os.path.join(self.base, "media")
        os.makedirs(media)
        records = []
        for name in ("a.mov", "b.mov"):
            path = os.path.join(media, name)
            with open(path, "wb") as handle:
                handle.write(b"x")
            records.append({"clip_id": name, "clip_name": name, "file_path": path})
        created = jobs.create_batch_job(
            project_name="P", project_id="1", records=records, target={"type": "clip"}, capabilities=CAPS,
            params={"analysis_root": self.root, "transcription": {"enabled": False}, "vision": {"enabled": False}})
        self.assertTrue(created["success"], created)
        self.job, self.job_root = created["job"]["job_id"], created["plan"]["output_root"]["project_root"]

    def run_slice(self, answer):
        with mock.patch.object(jobs, "execute_plan", side_effect=answer) as executed, \
                mock.patch.object(jobs, "build_analysis_index", return_value={"success": True}):
            result = jobs.run_batch_job_slice(self.job_root, self.job, max_clips=5, capabilities=CAPS)
        return result, executed.call_count

    def test_a_job_canceled_while_a_clip_runs_stays_canceled(self):
        def cancel(*_args, **_params):
            jobs.cancel_batch_job(self.job_root, self.job)
            return {"success": True, "clips": [{"success": True}]}

        result, ran = self.run_slice(cancel)
        self.assertEqual(ran, 1)
        self.assertEqual(jobs._job_status_value(self.job_root, self.job), "canceled")
        self.assertEqual(result["processed_count"], 0)  # the clip waits for a resume

    def test_a_job_nobody_canceled_completes(self):
        _result, ran = self.run_slice(lambda *a, **k: {"success": True, "clips": [{"success": True}]})
        self.assertEqual(ran, 2)
        self.assertEqual(jobs._job_status_value(self.job_root, self.job), "completed")

    def test_a_question_is_not_a_finished_clip(self):
        result, _ = self.run_slice(lambda *a, **k: {
            "success": True, "status": "confirmation_required", "note": "pass confirm_deep=true"})
        self.assertIn("confirm_deep=true", result["processed"][0]["error"])


class Strata(Base):
    def setUp(self):
        super().setUp()
        self.clip = analysis_store.ingest_report(self.root, make_report_with_words(), clip_dir="clip-a")["clip_uuid"]
        self.conn = timeline_brain_db.connect(self.root)

    def beats(self, *spans):
        return strata_story.commit_story_beats(self.root, self.clip, [
            {"start_seconds": a, "end_seconds": b, "beat_type": "topic", "label": f"{a}", "summary": "s"}
            for a, b in spans])

    def curve(self, values, start=0.0, source="prosody_v1", created="2026"):
        with timeline_brain_db.transaction(self.root) as conn:
            conn.execute(
                "INSERT INTO curves (clip_uuid, track, start_seconds, sample_rate, values_blob, source, "
                "analyzer_version, created_at) VALUES (?, 'pitch', ?, 1.0, ?, ?, '1', ?)",
                (self.clip, start, strata.pack_curve(values), source, created))

    def test_a_persons_curve_comes_first(self):
        self.curve([1.0], source="human", created="2025")
        self.curve([2.0], created="2026")
        self.assertEqual(strata.read_curve(self.conn, self.clip, "pitch")["source"], "human")
        self.assertEqual(strata.read_curve(self.conn, self.clip, "pitch", source="prosody_v1")["values"], [2.0])

    def test_a_word_already_being_said_is_in_the_window(self):
        words = strata.read_words(self.conn, self.clip)
        first = words[0]
        middle = (first["start_seconds"] + first["end_seconds"]) / 2
        self.assertIn(first, strata.read_words(self.conn, self.clip, start_seconds=middle))
        self.assertNotIn(first, strata.read_words(self.conn, self.clip, start_seconds=first["end_seconds"]))

    def test_curve_values_are_json_and_whole(self):
        self.curve([1.0, float("nan"), 3.0], start=5.0)
        result = strata_queries.strata_query(self.root, clip_ref=self.clip, include_curve_values=True)
        entry = result["curves"]["pitch"]
        self.assertEqual((entry["values"], entry["start_seconds"]), ([1.0, None, 3.0], 5.0))
        json.dumps(entry, allow_nan=False)

    def test_bad_times_are_refused_and_never_replace_a_good_set(self):
        self.assertTrue(self.beats((0.0, 4.0), (4.0, 9.0))["success"])
        for span in ((float("nan"), 4.0), (0.0, float("inf")), (-1.0, 2.0), (False, True)):
            with self.subTest(span):
                self.assertFalse(self.beats((0.0, 9.0), span)["success"])
                self.assertEqual(len(strata_story.list_story_beats(self.root, self.clip)["beats"]), 2)
        self.assertTrue(self.beats((0.0, 9.0))["success"])
        self.assertEqual(len(strata_story.list_story_beats(self.root, self.clip)["beats"]), 1)

    def test_the_silence_between_two_lines_is_in_the_digest(self):
        with timeline_brain_db.transaction(self.root) as conn:
            rows = conn.execute("SELECT id, end_seconds FROM transcript_segments ORDER BY segment_index").fetchall()
            conn.execute("UPDATE transcript_segments SET end_seconds = end_seconds - 1 WHERE id = ?", (rows[0]["id"],))
            at = rows[0]["end_seconds"] - 0.5
            strata.replace_track_events(conn, self.clip, "pause", [{"time_seconds": at, "duration_seconds": 0.5}],
                                        source="prosody_v1", analyzer_version="1")
        segments = strata_story.plan_story_beats(self.root, self.clip)["digest"]["segments"]
        self.assertEqual([p["at"] for p in segments[0]["pauses"]], [at])
        self.assertNotIn("pauses", segments[1])

    def test_no_analyzer_is_not_success(self):
        with mock.patch.object(strata_analyzers, "capabilities", return_value={"analyzers": {}}):
            self.assertFalse(strata_analyzers.run_analyzers(self.root, "nobody")["success"])

    def test_a_line_neither_take_has_is_not_found(self):
        words = [{"word": "gate"}]
        self.assertEqual(strata_queries._best_text_window(words, "one two three"), [])
        self.assertEqual(strata_queries._best_text_window(words, "the gate"), words)

    def test_a_video_is_closed_whatever_happens(self):
        capture = mock.Mock()
        capture.isOpened.return_value = True
        capture.get.return_value = float("nan")
        cv2 = mock.Mock(CAP_PROP_FPS=5)
        cv2.VideoCapture.return_value = capture
        model = mock.Mock()
        model.solutions.face_mesh.FaceMesh.side_effect = AttributeError("no solutions")
        with mock.patch.object(strata_faces, "_cv2", cv2), mock.patch.object(strata_faces, "_mp", model), \
                mock.patch.object(strata_faces, "local_media_input", side_effect=lambda path: path):
            with self.assertRaises(AttributeError):
                strata_faces.extract_landmark_frames("a.mov")
        capture.release.assert_called_once()


if __name__ == "__main__":
    unittest.main()
