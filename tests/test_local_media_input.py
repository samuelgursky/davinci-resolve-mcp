"""Caller paths reach ffmpeg, ffprobe and the other decoders only as local files.

ffmpeg's ``-i`` takes far more than file names: URLs, ``concat:``, ``data:``,
``pipe:`` and devices, and a playlist file can name any of those in turn. These
tests pin the shared check in ``src/utils/local_media.py``, drive every function
that decodes a caller path, and fail when a new call skips the check.
"""
import ast
import http.server
import importlib.util
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from src import server
from src.utils import (
    beat_detection,
    deep_vision,
    embeddings,
    image_qc,
    media_analysis,
    mix_plan,
    prebalance,
    silence_ripple,
    sound_density,
    strata_analyzers,
    strata_faces,
    sync_detection,
)

REPO = Path(__file__).resolve().parents[1]
HAVE_NUMPY = importlib.util.find_spec("numpy") is not None
HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))

REFUSED_NAMES = [
    "http://127.0.0.1:9/a.mov",
    "https://127.0.0.1:9/a.mov",
    "concat:/etc/hosts|/etc/passwd",
    "data:audio/wav;base64,AAAA",
    "file:///etc/hosts",
    "pipe:0",
    "-f",
    "-report",
    "",
    os.devnull,
    os.path.join(os.sep, "no", "such", "file.mov"),
]

PLAYLISTS = {
    "a.mov": b"#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\nhttp://127.0.0.1:9/a.ts\n#EXT-X-ENDLIST\n",
    "b.wav": b"ffconcat version 1.0\nfile '/etc/hosts'\n",
    "c.mp4": b"<?xml version='1.0'?>\n<MPD profiles='urn:mpeg:dash:profile:full:2011'></MPD>\n",
    "d.mxf": b"v=0\r\no=- 0 0 IN IP4 127.0.0.1\r\nc=IN IP4 127.0.0.1\r\nm=audio 5004 RTP/AVP 0\r\n",
    "e.mxf": b"<CompositionPlaylist xmlns='x'></CompositionPlaylist>",
    # ffmpeg skips a leading ID3 tag before it decides what a file is.
    "f.mp3": b"ID3\x04\x00\x00\x00\x00\x00\x20" + b"\0" * 32 + b"#EXTM3U\n#EXTINF:1,\na.ts\n",
    # An AviSynth script is a program that an ffmpeg built with it would run.
    "g.avs": b"Version()\n",
}


def _drive(path, scratch):
    """Every function that decodes a caller path, as (name, thunk)."""
    artifacts = {"analysis_json": os.path.join(scratch, "analysis.json"),
                 "transcript_json": os.path.join(scratch, "t.json")}
    out = os.path.join(scratch, "out.jpg")

    class Clip:
        def GetClipProperty(self, _key):
            return path

    clip_row = {"clip_uuid": "u", "file_path": path, "clip_name": "n", "duration_seconds": 1.0}
    clip_patch = mock.patch.object(strata_analyzers, "_clip_row", return_value=(clip_row, None))

    def motion():
        with clip_patch:
            return strata_analyzers.run_motion_energy(scratch, "u")

    return [
        ("sound_density.measure_track_levels", lambda: sound_density.measure_track_levels({"a": path})),
        ("prebalance.measure_frame_levels", lambda: prebalance.measure_frame_levels(path)),
        ("image_qc._decode_frame", lambda: image_qc._decode_frame(path, 0.0)),
        ("image_qc._probe_color_transfer", lambda: image_qc._probe_color_transfer(path)),
        ("mix_plan.measure", lambda: mix_plan.measure(path)),
        ("mix_plan.probe_duration", lambda: mix_plan.probe_duration(path)),
        ("mix_plan._speech_regions", lambda: mix_plan._speech_regions(path, 1.0)),
        ("mix_plan._decode", lambda: mix_plan._decode(path)),
        ("sync_detection._probe_media", lambda: sync_detection._probe_media(path, "ffprobe", 5)),
        ("sync_detection._decode_audio_window", lambda: sync_detection._decode_audio_window(
            path, {"start": 0.0, "duration": 1.0}, ffmpeg_path="ffmpeg",
            audio_stream_index=0, sample_rate=8000, timeout=5)),
        ("embeddings._extract_audio_window", lambda: embeddings._extract_audio_window(path, 0.0, 1.0)),
        ("strata_analyzers.decode_audio", lambda: strata_analyzers.decode_audio(path)),
        ("strata_analyzers.run_motion_energy", motion),
        ("silence_ripple.audio_stream_count", lambda: silence_ripple.audio_stream_count(path)),
        ("silence_ripple.detect_silence_in_range", lambda: silence_ripple.detect_silence_in_range(
            path, 0.0, 1.0, min_duration_sec=0.1)),
        ("silence_ripple.calibrate_silence_gate", lambda: silence_ripple.calibrate_silence_gate(
            path, 0.0, 1.0, audio_streams=1)),
        ("media_analysis._ffprobe", lambda: media_analysis._ffprobe(path)),
        ("media_analysis._ffmpeg_stderr_filter", lambda: media_analysis._ffmpeg_stderr_filter(path, video_filter="idet")),
        ("media_analysis._raw_frame", lambda: media_analysis._raw_frame(path, 0.0)),
        ("media_analysis._export_analysis_frame", lambda: media_analysis._export_analysis_frame(path, 0.0, out)),
        ("media_analysis._transcribe_with_whisper_cli",
         lambda: media_analysis._transcribe_with_whisper_cli(path, artifacts, {})),
        ("deep_vision._extract_frame", lambda: deep_vision._extract_frame(path, 0.0, out)),
        ("server._extract_clip_frames", lambda: server._extract_clip_frames(Clip(), {"timestamps": [0]})),
        ("server._ffprobe_media_summary", lambda: server._ffprobe_media_summary(path)),
        ("server._probe_media_file", lambda: server._probe_media_file(path)),
        ("server._ffmpeg_scale_to_bytes", lambda: server._ffmpeg_scale_to_bytes(path, 64, "png")),
    ]


class _Scratch(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = os.path.realpath(tmp.name)

    def write(self, name, data=b"\0\1\2\3media"):
        path = os.path.join(self.dir, name)
        with open(path, "wb") as handle:
            handle.write(data)
        return path


class NoDecoderIsStartedForARefusedPathTest(_Scratch):
    """No ffmpeg needed: a spawn is recorded, never performed."""

    def _spawns(self, path):
        spawned = []

        def record(args, *_a, **_k):
            spawned.append(args)
            raise OSError("spawn recorded")

        offenders = []
        with mock.patch("shutil.which", side_effect=lambda name, *a, **k: name), \
                mock.patch.object(subprocess, "run", side_effect=record), \
                mock.patch.object(subprocess, "Popen", side_effect=record):
            for name, call in _drive(path, self.dir):
                del spawned[:]
                try:
                    call()
                except Exception:  # noqa: BLE001 - how each one reports is not the point
                    pass
                if spawned:
                    offenders.append((name, spawned[0]))
        return offenders

    def test_urls_protocols_options_and_devices(self):
        for path in REFUSED_NAMES:
            with self.subTest(path=path):
                self.assertEqual([], self._spawns(path))

    def test_files_that_point_at_other_files(self):
        for name, data in PLAYLISTS.items():
            with self.subTest(name=name):
                self.assertEqual([], self._spawns(self.write(name, data)))

    @unittest.skipUnless(HAVE_NUMPY, "several decoders stop earlier without numpy")
    def test_control_a_real_file_is_decoded_by_every_function(self):
        reached = {name for name, _ in self._spawns(self.write("shot 01.mov"))}
        every = {name for name, _ in _drive("x", self.dir)}
        self.assertEqual(every, reached)

    def test_opencv_and_librosa_get_the_same_check(self):
        cv2 = mock.Mock()
        librosa = mock.Mock()
        with mock.patch.object(strata_faces, "_cv2", cv2), mock.patch.object(strata_faces, "_mp", mock.Mock()), \
                mock.patch.object(beat_detection, "librosa_available", return_value=True), \
                mock.patch.dict("sys.modules", {"librosa": librosa}):
            for path in REFUSED_NAMES:
                with self.subTest(path=path):
                    with self.assertRaises(RuntimeError):
                        strata_faces.extract_landmark_frames(path)
                    self.assertFalse(beat_detection.detect_beats(path)["success"])
        cv2.VideoCapture.assert_not_called()
        librosa.load.assert_not_called()

    def test_mlx_whisper_gets_the_same_check(self):
        mlx = mock.Mock()
        with mock.patch.dict("sys.modules", {"mlx_whisper": mlx}):
            for path in REFUSED_NAMES:
                with self.subTest(path=path):
                    self.assertFalse(media_analysis._transcribe_with_mlx_whisper(path, {}, {})["success"])
        mlx.transcribe.assert_not_called()


class LocalMediaInputTest(_Scratch):
    def setUp(self):
        super().setUp()
        from src.utils import local_media

        self.lm = local_media

    def test_refusals_name_the_reason(self):
        cases = {
            "http://127.0.0.1:9/a.mov": "not a local file",
            "concat:a|b": "not a local file",
            "-f": "starts with '-'",
            self.dir: "not a regular file",
            os.path.join(self.dir, "gone.mov"): "not found",
            "a\0b": "not found",
            None: "is required",
            self.write("a.mov", PLAYLISTS["a.mov"]): "playlist",
        }
        for path, reason in cases.items():
            with self.subTest(path=path):
                with self.assertRaises(self.lm.MediaInputRefused) as caught:
                    self.lm.local_media_input(path, "reference_media")
                self.assertIn(reason, str(caught.exception))
                self.assertIn("reference_media", str(caught.exception))

    def test_dash_refusal_keeps_its_own_code(self):
        with self.assertRaises(self.lm.MediaInputRefused) as caught:
            self.lm.local_media_input("-report")
        self.assertEqual("OPTION_LIKE_PATH_REFUSED", caught.exception.code)

    def test_a_relative_path_is_made_absolute(self):
        self.write("a.mov")
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.dir)
        self.assertEqual(os.path.join(os.getcwd(), "a.mov"), self.lm.local_media_input("a.mov"))

    @unittest.skipIf(os.name == "nt", "these names are not legal on Windows")
    def test_control_legal_posix_names(self):
        for name in ("a b.mov", "reel:1.mov", "http:x.mov", "concat:a|b.mov", "-f", "-report.mov", "100%.mov"):
            with self.subTest(name=name):
                path = self.write(name)
                self.assertEqual(path, self.lm.local_media_input(path))

    def test_control_links_to_files_pass_and_links_to_devices_do_not(self):
        target = self.write("a.mov")
        link, device = os.path.join(self.dir, "link.mov"), os.path.join(self.dir, "dev.mov")
        try:
            os.symlink(target, link)
            os.symlink(os.devnull, device)
        except OSError:
            self.skipTest("symlinks unavailable")
        self.assertEqual(link, self.lm.local_media_input(link))
        with self.assertRaises(self.lm.MediaInputRefused):
            self.lm.local_media_input(device)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "no named pipes here")
    def test_a_named_pipe_is_refused_without_blocking(self):
        path = os.path.join(self.dir, "pipe.mov")
        os.mkfifo(path)
        with self.assertRaises(self.lm.MediaInputRefused):
            self.lm.local_media_input(path)

    def test_control_text_inside_real_media_is_not_a_playlist(self):
        self.lm.local_media_input(self.write("a.mov", b"\0\0\0\x14ftypqt  #EXTM3U\n<MPD c=IN IP4"))
        self.lm.local_media_input(self.write("empty.mov", b""))


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
class RealFfmpegTest(_Scratch):
    def setUp(self):
        super().setUp()
        self.hits = hits = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path)
                self.send_error(404)

            def log_message(self, *_args):
                pass

        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        self.url = f"http://127.0.0.1:{httpd.server_address[1]}"

    def make(self, name, seconds=1):
        path = os.path.join(self.dir, name)
        plain = os.path.join(self.dir, "plain.mov")
        subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=64x48:r=10",
             "-f", "lavfi", "-i", "sine=r=8000", "-t", str(seconds), "-c:v", "mjpeg", "-c:a", "pcm_s16le", plain],
            check=True, stdin=subprocess.DEVNULL)
        os.replace(plain, path)
        return path

    def test_a_url_is_never_fetched(self):
        for name, call in _drive(self.url + "/a.mov", self.dir):
            try:
                call()
            except Exception:  # noqa: BLE001 - how each one reports is not the point
                pass
            self.assertEqual([], self.hits, name)

    def test_the_protocol_list_holds_when_a_playlist_gets_past_the_check(self):
        from src.utils import local_media

        playlist = self.write("a.m3u8", (
            "#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\n%s/seg.ts\n#EXT-X-ENDLIST\n" % self.url).encode())
        with mock.patch.object(local_media, "_reference_reason", return_value=None):
            argv = ["ffprobe", "-v", "error", *local_media.ffprobe_input(playlist)]
        done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
        self.assertNotEqual(0, done.returncode)
        self.assertEqual([], self.hits)

    def test_control_odd_names_still_decode(self):
        names = ["take 1 (final).mov", "100%03d.mov", "naïve.mov"]
        if os.name != "nt":
            names += ["reel:1.mov", "http:x.mov", "-f.mov"]
        for name in names:
            with self.subTest(name=name):
                path = self.make(name)
                self.assertTrue(media_analysis._ffprobe(path)["success"])
                self.assertIsNotNone(media_analysis._raw_frame(path, 0.0))
                levels = sound_density.measure_track_levels({"a": path}, duration_seconds=0.5)
                self.assertTrue(levels.get("success") or "numpy" in levels.get("error", ""), levels)

    def test_control_a_still_whose_name_looks_like_a_frame_pattern(self):
        """`shot%03d.png` on disk is that one file, not a sequence."""
        path = self.write("shot%03d.png")
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "color=red:s=32x32",
                        "-frames:v", "1", "-f", "image2pipe", "-c:v", "png", "pipe:1"],
                       check=True, stdin=subprocess.DEVNULL, stdout=open_for(self, path))
        self.assertIsNotNone(media_analysis._raw_frame(path, 0.0))
        self.assertTrue(media_analysis._ffprobe(path)["success"])


def open_for(case, path):
    handle = open(path, "wb")
    case.addCleanup(handle.close)
    return handle


# ── guard: every ffmpeg/ffprobe call in src/ ─────────────────────────────────

_PROBE_FLAGS = {"-show_streams", "-show_format", "-show_entries", "-show_frames", "-show_packets"}

#: Calls that open media without an argv list. The function that makes one must
#: use local_media_input.
_OTHER_DECODERS = ("VideoCapture", "librosa.load", "mlx_whisper.transcribe")


def _strings(node):
    return [e.value if isinstance(e, ast.Constant) else None for e in node.elts]


def _names(node):
    return {getattr(n, "id", getattr(n, "attr", None)) for n in ast.walk(node) if isinstance(n, (ast.Name, ast.Attribute))}


def _offences(tree):
    """(line, why) for each ffmpeg/ffprobe/decoder call that bypasses the check."""
    functions = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    for scope in functions or [tree]:
        names = _names(scope)
        lists = [n for n in ast.walk(scope) if isinstance(n, (ast.List, ast.Tuple))]
        for node in lists:
            items = _strings(node)
            for index, item in enumerate(items):
                if item != "-i":
                    continue
                own_pipe = items[index + 1:index + 2] == ["pipe:0"]
                own_source = index >= 2 and items[index - 2:index] == ["-f", "lavfi"]
                if not (own_pipe or own_source):
                    yield node.lineno, "'-i' without ffmpeg_input()"
            if _PROBE_FLAGS & set(items) and not (
                    "ffprobe_input" in names and isinstance(node.elts[-1], ast.Starred)):
                yield node.lineno, "ffprobe without ffprobe_input()"
        if "ffmpeg_input" in names and not any("-nostdin" in _strings(node) for node in lists):
            yield scope.body[0].lineno, "ffmpeg without -nostdin"
        opened = {ast.unparse(n.func) for n in ast.walk(scope) if isinstance(n, ast.Call)}
        for decoder in _OTHER_DECODERS:
            if any(name.endswith(decoder) for name in opened) and "local_media_input" not in names:
                yield scope.body[0].lineno, f"{decoder} without local_media_input()"


class EveryMediaCallUsesTheCheckTest(unittest.TestCase):
    def test_no_call_bypasses_it(self):
        offenders = []
        guarded = 0
        for path in sorted((REPO / "src").rglob("*.py")):
            if path.name == "local_media.py":
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            offenders += [f"{path.relative_to(REPO)}:{line} {why}" for line, why in _offences(tree)]
            guarded += sum(
                1 for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)
                and _names(node) & {"ffmpeg_input", "ffprobe_input", "local_media_input"})
        self.assertEqual([], offenders)
        self.assertGreaterEqual(guarded, 24, "the scan stopped finding the calls it guards")

    def test_the_scan_sees_each_kind_of_offence(self):
        bad = [
            "run(['ffmpeg', '-nostdin', '-i', path])",
            "args.extend(['-i', path])",
            "run([exe, '-show_streams', path])",
            "def f(p):\n ffprobe_input(p)\n run([exe, '-show_streams', p])",
            "run(['ffmpeg', *ffmpeg_input(path)])",
            "cv2.VideoCapture(path)",
            "librosa.load(path)",
        ]
        for code in bad:
            with self.subTest(code=code):
                self.assertTrue(list(_offences(ast.parse(code + "\n"))))
        good = [
            "run(['ffmpeg', '-nostdin', *ffmpeg_input(path)])",
            "run([exe, '-show_streams', *local_media.ffprobe_input(path)])",
            "run(['ffmpeg', '-f', 'lavfi', '-i', 'sine'])",
            "run(['ffmpeg', '-i', 'pipe:0'])",
            "cv2.VideoCapture(local_media_input(path))",
        ]
        for code in good:
            with self.subTest(code=code):
                self.assertEqual([], list(_offences(ast.parse(code))))


if __name__ == "__main__":
    unittest.main()
