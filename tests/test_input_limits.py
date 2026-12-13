"""Input that is small but asks for an unreasonable amount of work is refused, quickly.

Each hostile case runs in its own process with a deadline, so a reader that hangs fails its own
test instead of the run. Nothing here talks to Resolve.
"""

import io
import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import tracemalloc
import unittest
import unittest.mock
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
HANG_SECONDS = float(os.environ.get("INPUT_LIMITS_HANG_SECONDS", "90"))

try:
    import numpy as np
except ImportError:  # pragma: no cover - optional dependency
    np = None

PRELUDE = """
import json, os, re, sys, tempfile, time, zipfile
sys.path.insert(0, {repo!r})
import tests  # redirects the log file and blocks a live Resolve
from unittest import mock
TMP = {tmp!r}
def measure(run):
    started = time.process_time()
    try:
        answer = run()
    except Exception as exc:
        answer = f"{{type(exc).__name__}}: {{exc}}"
    print("ANSWER" + json.dumps([str(answer)[:600], time.process_time() - started]))
def archive(name, entries):
    path = os.path.join(TMP, name)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as out:
        for entry, text in entries.items():
            out.writestr(entry, text)
    return path
"""


class Hostile(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp = directory.name

    def answer(self, code):
        """What `measure(...)` in `code` saw, run apart from this process."""
        try:
            done = subprocess.run(
                [sys.executable, "-c", PRELUDE.format(repo=str(REPO), tmp=self.tmp) + textwrap.dedent(code)],
                capture_output=True, timeout=HANG_SECONDS, cwd=str(REPO), stdin=subprocess.DEVNULL, check=False,
            )
        except subprocess.TimeoutExpired:
            self.fail(f"still running after {HANG_SECONDS:g} seconds")
        line = next((row for row in done.stdout.decode("utf-8").splitlines() if row.startswith("ANSWER")), None)
        self.assertIsNotNone(line, done.stderr.decode("utf-8", "replace")[-1500:])
        text, seconds = json.loads(line[len("ANSWER"):])
        # Processor time, not wall time: the machine may be busy with other tests.
        self.assertLess(seconds, 2.0, text)
        return text

    def refuses(self, code, pattern):
        self.assertRegex(self.answer(code), pattern)


class ArchiveLimits(Hostile):
    def test_an_entry_that_states_a_gigabyte_is_refused_unread(self):
        self.refuses("""
            from src import server
            path = archive("big.drp", {"SeqContainer1.xml": "<a></a>"})
            data = bytearray(open(path, "rb").read())
            at = data.index(b"PK\\x01\\x02")
            data[at + 24:at + 28] = (2 ** 30).to_bytes(4, "little")
            open(path, "wb").write(data)
            measure(lambda: server._import_from_drp(None, None, {"drpPath": path}))
        """, r"INPUT_TOO_LARGE.*|1073741824 bytes, and the limit is 536870912")

    def test_an_oversized_timeline_is_refused_before_resolve_sees_it(self):
        from src import server
        from src.utils import input_limits

        path = os.path.join(self.tmp, "t.drt")
        with zipfile.ZipFile(path, "w") as out:
            out.writestr("project.xml", "<a></a>")
            out.writestr("SeqContainer/1.xml", "x" * 5000)
        with unittest.mock.patch.object(input_limits, "MAX_DOCUMENT_BYTES", 1000):
            result = server._import_timeline_checked(None, None, {"path": path})
        self.assertIn("5000 bytes, and the limit is 1000", str(result))

    def test_the_whole_archive_has_one_budget(self):
        from src.utils import input_limits

        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as out:
            for index in range(4):
                out.writestr(f"{index}.xml", "x" * 1000)
        with unittest.mock.patch.object(input_limits, "MAX_ARCHIVE_BYTES", 2500):
            archive = input_limits.BoundedZipFile(data)
            archive.read("0.xml"), archive.read("1.xml")
            with self.assertRaisesRegex(input_limits.LimitError, "3000 bytes, and the limit is 2500"):
                archive.read("2.xml")
        with unittest.mock.patch.object(input_limits, "MAX_ARCHIVE_ENTRIES", 3):
            with self.assertRaisesRegex(input_limits.LimitError, "holds 4 files"):
                input_limits.BoundedZipFile(data)

    def test_xml_with_tags_that_never_close_is_refused(self):
        self.refuses("""
            from src import server
            path = archive("open.drp", {"SeqContainer1.xml": "<a></a>",
                "MediaPool/Master/MpFolder.xml": '<Sm2MpTimelineClip DbId="a">' * 200000})
            measure(lambda: server._import_from_drp(None, None, {"drpPath": path}))
        """, "Sm2MpTimelineClip> is never closed")

    def test_renaming_a_sequence_in_a_file_of_unnamed_ones_is_linear(self):
        self.refuses("""
            from src import server
            path = os.path.join(TMP, "many.xml")
            open(path, "w").write("<sequence>" * 200000)
            measure(lambda: server._rewrite_fcp7_sequence_name(path, "new"))
        """, r"\(None, False, None\)")

    def test_a_drx_of_unclosed_blocks_is_read_once(self):
        self.refuses("""
            from src import server
            path = os.path.join(TMP, "many.drx")
            open(path, "w").write("<pTrackVer>" * 200000)
            measure(lambda: server._drx_track_grade_state(path))
        """, "missing")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs named pipes")
    def test_a_named_pipe_is_refused_rather_than_waited_on(self):
        self.refuses("""
            from src import server
            from src.utils.film_stem_return import file_hash
            pipe = os.path.join(TMP, "pipe"); os.mkfifo(pipe)
            assert server._drx_track_grade_state(pipe) == "unreadable"
            measure(lambda: file_hash(pipe))
        """, "not a regular file")

    def test_control_the_largest_archives_we_have_read_in_full(self):
        from src.utils.input_limits import BoundedZipFile, check_xml

        fixtures = sorted((REPO / "resolve-advanced").glob("vendor/*/templates/*.drp"))
        fixtures += sorted((REPO / "resolve-advanced" / "test" / "fixtures").glob("*.drt"))
        self.assertGreater(len(fixtures), 3)
        for path in fixtures:
            with BoundedZipFile(path) as bounded, zipfile.ZipFile(path) as plain:
                for name in plain.namelist():
                    data = bounded.read(name)
                    self.assertEqual(data, plain.read(name), f"{path}: {name}")
                    if name.endswith(".xml"):
                        check_xml(data.decode("utf-8", "replace"), name)

    def test_control_ordinary_xml_is_complete_and_a_name_is_still_found(self):
        from src import server
        from src.utils.input_limits import check_xml

        check_xml('<?xml version="1.0"?><!DOCTYPE xmeml><!-- <never> --><a b="x > y"/><a><c/><![CDATA[<open>]]></a>')
        text = "<xmeml><sequence id='1'></sequence><sequence><rate/><name>Old</name><media><name>clip</name></media></sequence></xmeml>"
        start, end = server._fcp7_sequence_name_span(text)
        self.assertEqual(text[start:end], "Old")


class RegexLimits(Hostile):
    SLOW = "^(a+)+$"
    TEXT = "a" * 40 + "!"

    def test_a_pattern_that_never_finishes_is_stopped_wherever_one_is_accepted(self):
        self.refuses(f"""
            from src.utils import transcript_edit
            words = [{{"word": {'a' * 40!r}, "start_seconds": 0, "end_seconds": 1}}, {{"word": "b", "start_seconds": 1, "end_seconds": 2}}]
            measure(lambda: transcript_edit.search_words(words, {self.SLOW!r}, mode="regex"))
        """, "took longer than")
        self.refuses("""
            from src.utils import typed_api_search
            measure(lambda: typed_api_search.search(os.getcwd(), r"(\\w+\\s?)+$(?<!.)", source="shipped"))
        """, "took longer than")

    def test_the_command_line_stops_one_too(self):
        self.refuses(f"""
            import contextlib, io
            from src import cli
            class Item:
                pass
            setattr(Item, {'a' * 40 + '_'!r}, lambda self: None)
            out = io.StringIO()
            def run():
                with mock.patch.object(cli, "_resolve_live_api_object", return_value=(Item(), None)), contextlib.redirect_stdout(out):
                    cli.main(["api", "methods", "timeline", "--pattern", {self.SLOW!r}, "--json"])
                return out.getvalue()
            measure(run)
        """, "took longer than")

    def test_control_patterns_keep_their_meaning(self):
        from src.utils import transcript_edit
        from src.utils.caller_regex import CallerRegexError, find_spans

        self.assertEqual(find_spans(r"b+", ["abba", "x"]), [[(1, 3)], []])
        self.assertEqual(find_spans("B.a", ["abba"], first_only=True), [[(1, 4)]])
        for bad, message in (("(", "valid regular"), ("a" * 3000, "3000 characters"), (5, "must be a string")):
            with self.assertRaisesRegex(CallerRegexError, message):
                find_spans(bad, ["a"])
        tokens = "so the sunset  faded over the sun".split(" ")
        words = [{"word": t, "start_seconds": i, "end_seconds": i + 0.5} for i, t in enumerate(tokens)]
        # What the search has always done: every token a match overlaps.
        offsets, cursor = [], 0
        for index, token in enumerate(tokens):
            if token:
                offsets.append((cursor, cursor + len(token), index))
                cursor += len(token) + 1
        text = " ".join(t for t in tokens if t)
        for pattern in (r"sun\w*", r"the \w+", r"\s", r"t\b", r".*", r"e s", r"faded over|n$", r"(?=sun)", r"\b", "$"):
            expected = []
            for match in re.finditer(pattern, text):
                covered = [w for lo, hi, w in offsets if lo < match.end() and hi > match.start()]
                if covered:
                    expected.append((covered[0], covered[-1] + 0.5))
            hits = transcript_edit.search_words(words, pattern, mode="regex")
            self.assertEqual([(h["start_seconds"], h["end_seconds"]) for h in hits], expected, pattern)


class LoopLimits(Hostile):
    def test_a_timeline_that_never_gains_tracks_ends_with_an_error(self):
        self.refuses("""
            from src import server
            made, says = mock.Mock(), []
            made.GetTrackCount = lambda kind: 1  # not a mock: those remember every call
            made.AddTrack = lambda *args: says[-1]
            clip = mock.Mock(**{"GetUniqueId.return_value": "c", "GetName.return_value": "c"})
            root = mock.Mock(**{"GetClipList.return_value": [clip], "GetSubFolderList.return_value": []})
            pool = mock.Mock(**{"GetRootFolder.return_value": root, "CreateEmptyTimeline.return_value": made})
            proj = mock.Mock(**{"GetMediaPool.return_value": pool, "GetCurrentTimeline.return_value": made})
            pool.AppendToTimeline.return_value = []
            source = mock.Mock(**{"GetStartFrame.return_value": 0})
            def build(track, answer):
                says.append(answer)
                with mock.patch.object(server, "_set_current_timeline_checked", return_value=None):
                    return server._timeline_create_variant_from_ranges(proj, source, {"name": "v",
                        "ranges": [{"clip_id": "c", "start_frame": 0, "end_frame": 9, "record_frame": 0, "track_index": track}]})
            measure(lambda: [build(3, False), pool.AppendToTimeline.called, build(4000, True), build(1, True)])
        """, r"(?s)TRACK_CREATE_FAILED.*False, .*past the 32 tracks.*returned no items")

    def test_an_image_sequence_of_a_trillion_frames_is_refused(self):
        self.refuses("""
            from src import server
            measure(lambda: server._safe_import_sequence(None, {"FilePath": "/no/f_%03d.png", "StartIndex": 1, "EndIndex": 10 ** 12}))
        """, "the limit is 1000000")
        self.refuses("""
            from src import server
            measure(lambda: server._safe_import_sequence(None, {"FilePath": "/no/f_%99999999d.png"}))
        """, "must be printf-style")

    def test_oversized_lists_are_refused_before_any_work(self):
        from src import server
        from src.utils import grade_loop, strata_queries

        with tempfile.TemporaryDirectory() as folder:
            media = Path(folder, "a.mov")
            media.write_bytes(b"")
            clip = unittest.mock.Mock(**{"GetClipProperty.return_value": str(media)})
            frames = server._extract_clip_frames(clip, {"timestamps": [0] * 5000})
        self.assertIn("the limit is 500", str(frames))
        samples, error = server._timeline_contact_sheet_samples(None, {"frames": [1] * 5000, "max_samples": 5000})
        self.assertIsNone(samples)
        self.assertIn("limit of 200", str(error))
        self.assertEqual(len(server._timeline_contact_sheet_samples(None, {"frames": list(range(50)), "max_samples": 20})[0]), 20)
        for times in ([0] * 1000, [float("inf")], [float("nan")]):
            with self.assertRaises(grade_loop.GradeLoopError):
                grade_loop._normalise_times(times, None)
        self.assertEqual(grade_loop._normalise_times([0, 1.5], None), [0.0, 1.5])
        with unittest.mock.patch.object(strata_queries, "_resolve", return_value=("u", None)), \
                unittest.mock.patch.object(strata_queries.timeline_brain_db, "connect"):
            for window, at in ((1e5, 0.0), (float("nan"), 0.0), (0.3, float("nan"))):
                with self.subTest(window=window, at=at), \
                        unittest.mock.patch.object(strata_queries, "strata", side_effect=AssertionError):
                    self.assertFalse(strata_queries.cut_candidates("/p", "c", at, window_seconds=window, fps=24)["success"])
            self.assertIn("limit must be between", strata_queries.strata_query("/p", match_word="x", limit=-1)["error"])

    def test_a_long_word_in_a_setting_is_read_once(self):
        self.refuses("""
            from src.utils.fusion_group_settings import _shallow_fields
            measure(lambda: _shallow_fields("a" * 200000 + " ; Name = \\"x\\", Big = 2"))
        """, r"^\{'Name': 'x', 'Big': 2\}$")

    def test_finished_executions_are_forgotten(self):
        from src.utils import execution_trace

        with unittest.mock.patch.object(execution_trace, "_EXECUTIONS_BY_ID", {}), \
                unittest.mock.patch.object(execution_trace, "_RECENT_ORDER",
                                           type(execution_trace._RECENT_ORDER)(maxlen=execution_trace.MAX_RECENT_EXECUTIONS)):
            for index in range(execution_trace.MAX_RECENT_EXECUTIONS + 50):
                execution_trace.begin_execution(f"r{index}")
                execution_trace.end_execution()
            self.assertLessEqual(len(execution_trace._EXECUTIONS_BY_ID), execution_trace.MAX_RECENT_EXECUTIONS + 1)

    def test_nested_avid_sequences_that_multiply_are_refused(self):
        try:
            import aaf2
        except ImportError:
            self.skipTest("pyaaf2 is not installed")
        path = os.path.join(self.tmp, "fan.aaf")
        with aaf2.open(path, "w") as f:
            master = f.create.MasterMob("SRC")
            f.content.mobs.append(master)
            media = f.create.SourceClip(media_kind="picture")
            media.start, media.length = 0, 500
            master.create_picture_slot(24).segment.components.append(media)
            inner = master
            for level in range(8):
                comp = f.create.CompositionMob(f"L{level}")
                f.content.mobs.append(comp)
                slot = comp.create_picture_slot(24)
                for _ in range(10):
                    slot.segment.components.append(inner.create_source_clip(1, start=0, length=24))
                inner = comp
        self.refuses(f"""
            import contextlib, io
            sys.path.insert(0, os.path.join(os.getcwd(), "resolve-advanced", "server"))
            import aaf_probe
            aaf_probe._MAX_SEGMENTS = 3000
            def run():
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    return aaf_probe.main(["x", {path!r}]), err.getvalue()
            measure(run)
        """, r"^\(4, .*more than 3000 timeline segments")


@unittest.skipIf(np is None, "numpy is not installed")
class AudioLimits(Hostile):
    def peak_bytes(self, run):
        tracemalloc.start()
        try:
            out = run()
            return tracemalloc.get_traced_memory()[1], out
        finally:
            tracemalloc.stop()

    def test_analysis_memory_does_not_multiply_with_the_audio(self):
        from src.utils import strata_analyzers

        audio = np.random.default_rng(1).normal(size=180 * 16000).astype(np.float32)
        for compute in (strata_analyzers.compute_energy_curve, strata_analyzers.compute_beat_grid):
            peak, _ = self.peak_bytes(lambda: compute(audio))
            self.assertLess(peak, 100e6, compute.__name__)

    def test_control_the_curves_have_the_values_the_definitions_give(self):
        from src.utils import strata_analyzers

        rate = strata_analyzers.AUDIO_SAMPLE_RATE
        audio = np.random.default_rng(2).normal(size=60 * rate).astype(np.float32)
        audio[:: rate // 2] += 30  # 120 beats a minute
        frames = np.stack([audio[at:at + 640] for at in range(0, len(audio) - 639, 160)])
        rms = np.sqrt(np.mean(frames.astype(np.float64) ** 2, axis=1))
        np.testing.assert_allclose(strata_analyzers.compute_energy_curve(audio),
                                   np.clip(rms / np.percentile(rms, 95), 0, 4), rtol=1e-9)
        self.assertAlmostEqual(strata_analyzers.compute_beat_grid(audio)["tempo_bpm"], 120.0)
        words = [{"start_seconds": s} for s in (3.0, 0.5, 1.5, None, 2.5)]
        self.assertEqual(strata_analyzers.compute_speech_rate_curve(words, 3.0, rate_hz=1.0), [0.5, 1.0, 1.0])

    def test_wild_video_timestamps_do_not_size_the_motion_curve(self):
        from src.utils import strata_analyzers as sa

        def run(*times):
            text = "".join(f"frame:{i} pts:1 pts_time:{t}\nlavfi.signalstats.YDIF=1\n" for i, t in enumerate(times))
            done = unittest.mock.Mock(returncode=0, stdout=text.encode("utf-8"))
            clip = {"clip_uuid": "u", "clip_name": "c", "file_path": __file__, "duration_seconds": 1, "fps": 24}
            with unittest.mock.patch.object(sa, "_require", return_value=None), \
                    unittest.mock.patch.object(sa, "_clip_row", return_value=(clip, None)), \
                    unittest.mock.patch.object(sa, "safe_run", return_value=done), \
                    unittest.mock.patch.object(sa.timeline_brain_db, "transaction"), \
                    unittest.mock.patch.object(sa.strata, "write_curve") as write:
                result = sa.run_motion_energy("/p", "c")
            return result, (write.call_args.args[3] if write.called else None)

        self.assertIn("the limit for this analysis is 86400", run(0, 200000)[0].get("error", "no error"))
        result, curve = run(-5, 0, "nan", 1)  # a negative time belongs to the start, not the end
        self.assertEqual((result["frames_analyzed"], len(curve), curve[0]), (3, 10, 1.0))

    def test_sync_detection_bounds_its_own_parameters(self):
        from src.utils import sync_detection as sd

        self.assertIsNone(sd._coerce_int("inf"))
        self.assertIsNone(sd._coerce_float("nan"))
        probe = {"success": True, "duration_seconds": 90000.0, "audio_streams": [{}], "video_streams": []}
        with tempfile.NamedTemporaryFile() as media, \
                unittest.mock.patch.object(sd, "_probe_media", return_value=probe), \
                unittest.mock.patch.object(sd, "_decode_audio_window", return_value=(None, "stub")) as decode:
            def detect(**params):
                return sd.detect_sync_events_for_file({"file_path": media.name}, params, {})

            for params, message in (
                ({"sample_rate": 10 ** 9}, "sample_rate"),
                ({"windows": [{"start": 0, "duration": 1}] * 1000}, "number of windows"),
                ({"scan_full": True, "allow_long_windows": True}, "samples to scan"),
            ):
                self.assertIn(message, detect(**params).get("error", "no error"))
            decode.assert_not_called()
            self.assertTrue(detect()["success"])
            self.assertEqual(decode.call_count, 2)

    def test_the_premix_is_built_in_blocks_and_sounds_the_same(self):
        import shutil

        from src.utils import mix_plan

        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg is not installed")

        rate = mix_plan.SAMPLE_RATE
        stems = []
        for index, (frequency, seconds) in enumerate(((300, 45), (90, 60))):
            path = os.path.join(self.tmp, f"{index}.wav")
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            f"sine=f={frequency}:r={rate}:d={seconds}", "-ac", "2", path], check=True, timeout=60)
            stems.append(path)
        out = os.path.join(self.tmp, "premix.wav")
        peak, result = self.peak_bytes(lambda: mix_plan.render([stems[0]], music=[stems[1]], output_path=out))
        self.assertLess(peak, 60e6)
        self.assertEqual(sorted(os.listdir(self.tmp)), ["0.wav", "1.wav", "premix.wav"])

        def broken():
            yield np.zeros((10, 2))
            raise mix_plan.MixPlanError("a stem stopped")

        before = Path(out).read_bytes()
        with self.assertRaisesRegex(mix_plan.MixPlanError, "a stem stopped"):
            mix_plan._write_wav(out, broken())
        self.assertEqual(Path(out).read_bytes(), before)

        def decode(path):
            raw = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-f", "f32le", "-"],
                                 capture_output=True, check=True, timeout=60).stdout
            return np.frombuffer(raw, dtype=np.float32).astype(np.float64).reshape(-1, 2)

        def linear(db):
            return 10.0 ** (db / 20.0)

        mixed, voice, music = decode(out), decode(stems[0]), decode(stems[1])
        self.assertEqual(len(mixed), len(music))
        envelope = mix_plan.duck_envelope(
            len(music) + rate, result["ducking"]["windows"],
            duck_db=result["ducking"]["duck_db"], attack_s=result["ducking"]["attack_s"],
            release_s=result["ducking"]["release_s"],
        )[: len(music), None]
        expected = music * envelope * linear(result["music"]["stems"][0]["gain_db"])
        expected[: len(voice)] += voice * linear(result["dialogue"]["gain_db"])
        expected *= linear(result["program_normalize"]["trim_db"])
        self.assertLess(np.abs(expected - mixed).max(), 1e-6)

    def test_control_a_part_of_the_envelope_is_that_part_of_the_whole(self):
        from src.utils import mix_plan

        settings = {"duck_db": -12.0, "attack_s": 0.01, "release_s": 0.02}
        windows = [{"start": 0.005, "end": 0.03}, {"start": 0.04, "end": 0.05}]
        whole = mix_plan.duck_envelope(5000, windows, **settings)
        parts = [mix_plan.duck_envelope(5000, windows, offset=at, count=700, **settings) for at in range(0, 5000, 700)]
        np.testing.assert_allclose(np.concatenate(parts)[:5000], whole, atol=1e-12)

    def test_control_entity_groups_match_the_pairwise_definition(self):
        from src.utils import embeddings, entities

        rng = np.random.default_rng(3)
        centres = rng.normal(size=(6, 8))
        vectors = [list(map(float, centres[i % 6] + rng.normal(scale=0.2, size=8))) for i in range(1100)]
        groups = entities._cluster_vectors(vectors, 0.9)
        self.assertEqual(sorted(i for group in groups for i in group), list(range(1100)))
        self.assertEqual(len(groups[0]), max(len(g) for g in groups))
        members = groups[0][:40]
        best, similar = entities._representative(vectors, members)
        means = {i: sum(embeddings.cosine_similarity(vectors[i], vectors[j]) for j in members if j != i) for i in members}
        self.assertGreaterEqual(means[best], max(means.values()) - 1e-5)
        self.assertEqual(set(similar), set(members))


class Guard(unittest.TestCase):
    """Fails when a new reader or loop goes around the shared limits."""

    RULES = (
        ("an archive opened for reading; use BoundedZipFile from src/utils/input_limits.py",
         re.compile(r"\bZipFile\((?![^\n]*[\"']w[\"'])"),
         {"src/utils/title_library.py": "lists names only, from the installed Resolve",
          "src/utils/input_limits.py": "the shared reader"}),
        ("a regular expression compiled from a variable; use find_spans from src/utils/caller_regex.py",
         re.compile(r"\bre\.compile\((?:pattern|query|expression|regex|find|search)\b"),
         {"src/utils/caller_regex.py": "the shared matcher"}),
        ("a loop that waits for Resolve's track count; use ensure_tracks from src/utils/clip_info_tracks.py",
         re.compile(r"while[^\n]*GetTrackCount"), {}),
    )

    def test_readers_and_loops_use_the_shared_limits(self):
        files = sorted((REPO / "src").rglob("*.py"))
        self.assertGreater(len(files), 100)
        found = []
        for path in files:
            name = path.relative_to(REPO).as_posix()
            text = path.read_text(encoding="utf-8")
            found += [f"{name}: {what}" for what, pattern, allowed in self.RULES
                      if name not in allowed and pattern.search(text)]
        self.assertEqual(found, [])


if __name__ == "__main__":
    unittest.main()
