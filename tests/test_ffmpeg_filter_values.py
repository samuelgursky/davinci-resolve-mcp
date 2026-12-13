"""Caller values reach an ffmpeg filter graph only as escaped text or checked numbers.

A filter graph is a small language (',' ';' '[' ']' end a filter, ':' splits
options), so a caller path or number pasted into one can add a filter of its
own. src/utils/ffmpeg_filter.py builds filters with every value escaped or
range-checked; the guard below fails when a new string-built filter appears.

ffmpeg only runs against tiny files the test writes into its own temp folder.
"""
from __future__ import annotations

import ast
import math
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src.utils import ffmpeg_filter, image_qc, silence_ripple

REPO = Path(__file__).resolve().parent.parent
HAVE_FFMPEG = shutil.which("ffmpeg") is not None
LUT_2 = "LUT_3D_SIZE 2\n0 0 0\n1 0 0\n0 1 0\n1 1 0\n0 0 1\n1 0 1\n0 1 1\n1 1 1\n"


def _graph_filters(graph: str) -> list:
    """Split a linear filter chain the way ffmpeg's graph parser does (quotes and backslashes)."""
    out, cur, i, quoted = [], "", 0, False
    while i < len(graph):
        c = graph[i]
        if c == "\\" and not quoted and i + 1 < len(graph):
            cur += graph[i + 1]
            i += 2
            continue
        if c == "'":
            quoted = not quoted
        elif c in ",;[]" and not quoted:
            out.append(cur)
            cur = ""
        else:
            cur += c
        i += 1
    out.append(cur)
    return out


class FilterBuilderTests(unittest.TestCase):
    def test_text_is_escaped_at_both_levels(self):
        built = ffmpeg_filter.filter("lut3d", file=ffmpeg_filter.Text("/a/b's,c:d;[e]"))
        self.assertEqual(built, "lut3d=file=/a/b\\\\\\'s\\,c\\\\:d\\;\\[e\\]")
        self.assertEqual(len(_graph_filters(built)), 1)

    def test_numbers_must_be_finite_and_in_range(self):
        self.assertEqual(ffmpeg_filter.filter("scale", 64, 36), "scale=64:36")
        for bad in (math.nan, math.inf, "5", None, True, [1]):
            with self.assertRaises(ValueError, msg=repr(bad)):
                ffmpeg_filter.filter("scale", bad, 1)
        with self.assertRaises(ValueError):
            ffmpeg_filter.number(5, field="w", lo=6)
        with self.assertRaises(ValueError):
            ffmpeg_filter.number(5.5, field="w", integer=True)
        with self.assertRaises(ValueError):
            ffmpeg_filter.filter("scale,movie", 1)
        with self.assertRaises(ValueError):
            ffmpeg_filter.filter("x", **{"a:b": 1})
        with self.assertRaises(ValueError):
            ffmpeg_filter.Text("a\0b")
        self.assertEqual(ffmpeg_filter.filter("afade", st=1e-7), "afade=st=0.0000001")


class ImageQcLutPathTests(unittest.TestCase):
    def _chain_for(self, lut_path: str) -> str:
        seen = {}

        def fake_run(args, **_kw):
            seen["vf"] = args[args.index("-vf") + 1]
            return subprocess.CompletedProcess(args, 1, b"", b"")

        with mock.patch.object(image_qc.subprocess, "run", side_effect=fake_run):
            image_qc._decode_frame("/media/src.png", 0.0, lut_path=lut_path)
        return seen["vf"]

    def test_a_lut_path_cannot_add_a_filter(self):
        hostile = "/luts/x',metadata=mode=print:file=/tmp/owned,null,lut3d='y.cube"
        filters = _graph_filters(self._chain_for(hostile))
        self.assertEqual([f.split("=", 1)[0] for f in filters], ["scale", "lut3d", "format"])

    @unittest.skipUnless(HAVE_FFMPEG and image_qc._np is not None, "ffmpeg and numpy needed")
    def test_control_a_lut_with_filter_characters_in_its_name_is_applied(self):
        tmp = tempfile.mkdtemp(prefix="ffmpeg_filter_")
        try:
            src = os.path.join(tmp, "src.png")
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=gray:s=32x18",
                            "-frames:v", "1", src], check=True, timeout=60)
            name = "o'dd,[x];y.cube" if os.name == "nt" else "o'dd,[x];y:z.cube"
            lut = os.path.join(tmp, name)
            with open(lut, "w", encoding="utf-8") as fh:
                fh.write(LUT_2)
            self.assertIsNotNone(image_qc._decode_frame(src, 0.0, lut_path=lut))
            self.assertIsNotNone(image_qc._decode_frame(src, 0.0))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class SilenceDetectArgsTests(unittest.TestCase):
    def test_threshold_and_duration_must_be_numbers(self):
        for kw in ({"threshold_db": "-40dB:d=1,anull"}, {"min_duration_sec": "1,anull"},
                   {"threshold_db": math.nan}, {"min_duration_sec": -1.0}):
            args = {"threshold_db": -40.0, "min_duration_sec": 0.3, **kw}
            with self.assertRaises(ValueError, msg=repr(kw)):
                silence_ripple.build_silencedetect_args("/m.wav", 0.0, 5.0, audio_streams=1, **args)

    def test_control_normal_values_build_the_same_filter_as_before(self):
        args = silence_ripple.build_silencedetect_args("/m.wav", 0.0, 5.0, threshold_db=-40.0,
                                                       min_duration_sec=0.3, audio_streams=1)
        self.assertEqual(args[args.index("-af") + 1], "silencedetect=noise=-40.0dB:d=0.3")


# ── guard ───────────────────────────────────────────────────────────────────

FILTER_FLAGS = {"-vf", "-af", "-filter_complex", "-lavfi", "-filter", "-filter:v", "-filter:a",
                "-filter_script", "-filter_complex_script"}

#: f-string filters that were audited: every interpolated value is an int/float
#: the code itself produced (a module constant, int()/float()-coerced, or a
#: range(...) index), never caller text. A new entry needs the same proof, or
#: should use src/utils/ffmpeg_filter.py instead.
AUDITED_FSTRING_FILTERS = {
    ("src/server.py", "scale='min({int(max_width)},iw)':-2:flags=lanczos"),
    ("src/utils/media_analysis.py",
     "scale={width}:{height}:force_original_aspect_ratio=decrease,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,format=rgb24"),
    ("src/utils/media_analysis.py",
     "split[scene][black];[scene]{_SCENE_SCORE_FILTER},nullsink;[black]{_BLACKDETECT_FILTER}"),
    ("src/utils/media_analysis.py",
     "asplit[loud][silence];[loud]{_LOUDNESS_FILTER},anullsink;[silence]{_SILENCEDETECT_FILTER}"),
    ("src/utils/mix_plan.py", "silencedetect=noise={SILENCE_NOISE_DB}dB:d={SILENCE_MIN_S}"),
    ("src/utils/prebalance.py", "scale={width}:{height}"),
    ("src/utils/silence_ripple.py", "{inputs}amerge=inputs={audio_streams},{audio_filter}"),
    ("src/utils/media_pool_ingest_live_probe.py", "color=c={color}:s=96x54"),
    ("src/utils/timeline_conform_live_probe.py", "sine=frequency={frequency}:sample_rate=48000:duration=4"),
    ("src/utils/timeline_conform_live_probe.py", "{source}=size=640x360:rate=24:duration=4"),
}


def _fstring_text(node: ast.JoinedStr) -> str:
    parts = []
    for v in node.values:
        if isinstance(v, ast.Constant):
            parts.append(str(v.value))
        else:
            parts.append("{" + ast.unparse(v.value) + "}")
    return "".join(parts)


#: f-strings in an ffmpeg-calling file that start like one of these are filters
#: even when they are assembled away from the argv.
FILTER_PREFIXES = ("scale=", "crop=", "pad=", "lut3d=", "lut=", "silencedetect=", "afade=", "select=", "drawtext=",
                   "subtitles=", "movie=", "amovie=", "color=", "sine=", "volume=", "split[", "asplit[", "eq=",
                   "concat=", "overlay=", "fps=", "trim=", "atrim=", "setpts=", "format=")


def _is_dynamic(value: ast.AST) -> bool:
    return isinstance(value, (ast.JoinedStr, ast.BinOp)) or (
        isinstance(value, ast.Call) and getattr(value.func, "attr", "") in {"format", "join"})


def _shown(value: ast.AST) -> str:
    return _fstring_text(value) if isinstance(value, ast.JoinedStr) else ast.unparse(value)


def _scan(source: str, rel: str) -> set:
    tree = ast.parse(source)
    found = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.List, ast.Tuple, ast.Call)):
            continue
        items = node.elts if isinstance(node, (ast.List, ast.Tuple)) else node.args
        consts = [i.value if isinstance(i, ast.Constant) else None for i in items]
        for i in range(len(items) - 1):
            is_filter_flag = consts[i] in FILTER_FLAGS
            # `-f lavfi -i <graph>`: the input is a filter graph too.
            is_lavfi_input = consts[i] == "-i" and i >= 2 and consts[i - 2:i] == ["-f", "lavfi"]
            if (is_filter_flag or is_lavfi_input) and _is_dynamic(items[i + 1]):
                found.add((rel, _shown(items[i + 1])))
    if "ffmpeg" in source:
        for node in ast.walk(tree):
            if isinstance(node, ast.JoinedStr) and _fstring_text(node).startswith(FILTER_PREFIXES):
                found.add((rel, _fstring_text(node)))
    return found


class StringBuiltFilterGuard(unittest.TestCase):
    def test_scanner_flags_each_shape(self):
        probe = (
            "import subprocess\n"
            "def f(t, w, c, p):\n"
            "    subprocess.run(['ffmpeg', '-af', f'silencedetect=noise={t}dB'])\n"
            "    subprocess.run(['ffmpeg', '-vf', 'scale=' + w])\n"
            "    subprocess.run(['ffmpeg', '-vf', 'scale={}'.format(w)])\n"
            "    subprocess.run(['ffmpeg', '-f', 'lavfi', '-i', f'color=c={c}'])\n"
            "    chain = f'lut3d={p}'\n"
            "    subprocess.run(['ffmpeg', '-af', 'ebur128=peak=true', '-vf', chain])\n"
        )
        self.assertEqual(len(_scan(probe, "probe.py")), 5)

    def test_no_new_string_built_filters_in_src(self):
        found = set()
        for path in sorted((REPO / "src").rglob("*.py")):
            found |= _scan(path.read_text(encoding="utf-8"), path.relative_to(REPO).as_posix())
        self.assertEqual(sorted(found - AUDITED_FSTRING_FILTERS), [],
                         "build ffmpeg filters with src/utils/ffmpeg_filter.py (escapes text, checks numbers)")


if __name__ == "__main__":
    unittest.main()
