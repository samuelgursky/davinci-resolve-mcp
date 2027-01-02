"""Is the file on disk really what this render job was asked for?

Three questions, each answered `passed`, `failed` or `unknown`:

- `written_by_this_start`: did the file change after this job was started
  (src/utils/render_start.py keeps what was there before)?
- `frame_count`: does it hold the frames the job covers?
- `decodes`: does ffmpeg decode it at the start, the middle and the end?

The verdict is `contradicted` when an answer is no, `verified` when every
answer is yes, and `unverified` otherwise. A check that could not run (no
ffmpeg, a format it cannot read, a render started elsewhere) is `unknown`, and
is neither a pass nor proof of a bad render.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from typing import Any, Dict, List, Optional, Tuple

from src.utils.local_media import MediaInputRefused, ffmpeg_input, ffprobe_input
from src.utils.proc import safe_run
from src.utils.render_start import all_starts, file_signature, job_output_path

PASSED, FAILED, UNKNOWN = "passed", "failed", "unknown"

#: For the whole decode check, however many points it looks at.
DECODE_BUDGET_SECONDS = 30.0
_MAX_FRAMES = 500000
# Files numbered one per frame.
_STILLS = frozenset(".dpx .cin .exr .tif .tiff .png .jpg .jpeg .jp2 .j2c .j2k .bmp .tga .sgi".split())
# What every ffmpeg reads, so a refusal is the file's fault. .webp is not here:
# ffmpeg builds without the animated demuxer cannot open a good one.
_READABLE = frozenset(
    ".mov .mp4 .m4v .mxf .mkv .avi .mpg .ts .gif .wav .aif .aiff .mp3 .m4a .aac .flac "
    ".dpx .exr .tif .tiff .png .jpg .jpeg .bmp .tga".split())
_NOT_SUPPORTED = re.compile(r"decoder .*not found|unknown codec|not currently supported|unsupported|"
                            r"not (?:yet )?implemented|no decoder", re.I)
_DIGITS = re.compile(r"^(.*?)(\d+)$")


def _answer(status: str, detail: str, **extra: Any) -> Dict[str, Any]:
    return {"status": status, "detail": detail, **extra}


def is_readable_type(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in _READABLE


# ── Image sequences ─────────────────────────────────────────────────────────


def image_sequence(path: str) -> Optional[Dict[int, str]]:
    """{frame number: file} of the sequence a job writes, None when it is not one.

    OutputFilename names the first frame only (measured on Studio 19.1.3.7), or
    the plain name the frame numbers are added to.
    """
    folder, name = os.path.split(path)
    stem, ext = os.path.splitext(name)
    if ext.lower() not in _STILLS:
        return None
    numbered = _DIGITS.match(stem)
    if numbered and not os.path.isfile(path):
        # A missing T.1.png must not turn T.11.png into the first frame.
        return {}
    prefix = numbered.group(1) if numbered else stem
    first = int(numbered.group(2)) if numbered else 0
    pattern = re.compile(re.escape(prefix) + r"(\d+)" + re.escape(ext) + "$", re.I)
    found: Dict[int, str] = {}
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                match = pattern.match(entry.name)
                if match and int(match.group(1)) >= first and entry.is_file():
                    found[int(match.group(1))] = entry.path
                    if len(found) > _MAX_FRAMES:
                        break
    except OSError:
        return {}
    if numbered:
        # The name Resolve supplied wins over other padding of the same number.
        found[first] = path
    elif not found and os.path.isfile(path):
        found[0] = path
    return found


# ── Written by this start? ──────────────────────────────────────────────────


def _written(job: Dict[str, Any], path: str, frames: Optional[List[str]]) -> Dict[str, Any]:
    starts = all_starts()
    mine = starts.get(str(job.get("JobId"))) or []
    if not mine:
        return _answer(UNKNOWN, "This server has no record of starting the job (it was started in Resolve, by "
                                "another program or before this version), so an older file of the same name "
                                "cannot be ruled out. Compare the file's modified time with the render.")
    start = mine[-1]
    for other, entries in starts.items():
        if other != job.get("JobId") and any(
                e.get("path") == path and (e.get("at") or 0) >= (start.get("at") or 0) for e in entries):
            return _answer(UNKNOWN, f"Job {other} writes to the same path and was started no earlier, "
                                    "so the file may be from either job.")
    newest = start.get("newest")
    newest_usable = start.get("scanned") and (newest is None or newest <= (start.get("at") or 0) * 1e9 + 6e10)
    try:
        if frames is not None:
            if not newest_usable:
                return _answer(UNKNOWN, "The output folder could not be read when the job was started.")
            old = [f for f in frames if newest is not None and (file_signature(f) or [0])[0] <= newest]
            if old:
                if any(_changed_since(s, path) for s in mine[:-1]):
                    return _answer(UNKNOWN, "The frames are from an earlier start of this job.")
                return _answer(FAILED, f"{len(old)} of {len(frames)} frame file(s) were already there when the job "
                                       f"was started, first {os.path.basename(old[0])}.")
            return _answer(PASSED, f"All {len(frames)} frame file(s) were written after the job was started.")
        now = file_signature(path)
        if start.get("path") == path and "file" in start:
            if now != start["file"]:
                return _answer(PASSED, "The file was written after the job was started.")
            if any(_changed_since(s, path) for s in mine[:-1]):
                return _answer(UNKNOWN, "The file is from an earlier start of this job.")
            return _answer(FAILED, "The file was already there when the job was started and has not changed since: "
                                   "it is an older file, not this render.")
        if newest_usable and (newest is None or (now and now[0] > newest)):
            return _answer(PASSED, "The file is newer than everything in the folder when the job was started.")
    except OSError as exc:
        return _answer(UNKNOWN, f"The file's date could not be read: {exc.strerror or exc}")
    return _answer(UNKNOWN, "The output path changed after the job was started, so the file cannot be tied to it.")


def _changed_since(start: Dict[str, Any], path: str) -> bool:
    return start.get("path") == path and "file" in start and file_signature(path) != start["file"]


# ── Frames ──────────────────────────────────────────────────────────────────


def _rate(value: Any) -> Optional[float]:
    try:
        top, _, bottom = str(value).partition("/")
        rate = float(top) / float(bottom or 1)
        return rate if rate > 0 else None
    except (ValueError, ZeroDivisionError):
        return None


def _number(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _probe(path: str) -> Tuple[Optional[Dict[str, Any]], Optional[str], bool]:
    """(facts, problem, the file itself is at fault)."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None, "not checked: ffprobe is not installed", False
    try:
        source = ffprobe_input(path)
    except MediaInputRefused as exc:
        return None, str(exc), False
    try:
        done = safe_run(
            [ffprobe, "-v", "error", "-show_entries",
             "format=duration:stream=index,codec_type,nb_frames,duration,avg_frame_rate,r_frame_rate"
             ":stream_disposition=attached_pic", "-of", "json", *source],
            capture_output=True, encoding="utf-8", errors="replace", timeout=20, stdin=subprocess.DEVNULL)
        payload = json.loads(done.stdout or "{}")
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        return None, f"not checked: ffprobe gave no answer ({type(exc).__name__})", False
    if done.returncode != 0:
        message = (done.stderr or "ffprobe failed").strip()[-300:]
        return None, message, is_readable_type(path) and not _NOT_SUPPORTED.search(message)
    streams = payload.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"
                  and not (s.get("disposition") or {}).get("attached_pic")), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    stream = video or audio
    if stream is None:
        return None, "the file holds no picture and no sound", is_readable_type(path)
    duration = _number(stream.get("duration")) or _number((payload.get("format") or {}).get("duration"))
    facts: Dict[str, Any] = {"kind": "video" if video else "audio", "index": stream.get("index"), "duration": duration}
    if video:
        facts["fps"] = _rate(video.get("avg_frame_rate")) or _rate(video.get("r_frame_rate"))
        counted = _number(video.get("nb_frames"))
        facts["counted"] = bool(counted)
        facts["frames"] = int(counted) if counted else (
            round(duration * facts["fps"]) if duration and facts["fps"] else None)
    return facts, None, False


class Expected:
    """What the job should hold: the caller's word, else the job's mark range."""

    def __init__(self, frames: Optional[int], seconds: Optional[float], mark_frames: Optional[int],
                 fps: Optional[float], timeline_fps: Optional[float]):
        self.stated = frames is not None or seconds is not None
        self.fps = fps
        self.timeline_fps = timeline_fps or fps
        self._frames, self._seconds, self._marks = frames, seconds, mark_frames

    def seconds(self) -> Optional[float]:
        if self._seconds is not None:
            return self._seconds
        if self._frames is not None:
            return self._frames / self.fps if self.fps else None
        return self._marks / self.timeline_fps if self._marks and self.timeline_fps else None

    def frames(self, output_fps: Optional[float]) -> Tuple[Optional[int], bool]:
        """(frames, exact). Marks are timeline frames, which a render at another rate resamples."""
        if self._frames is not None:
            return self._frames, True
        rate = output_fps or self.fps
        if self._seconds is None and self._marks and (
                not rate or not self.timeline_fps or abs(rate - self.timeline_fps) < 0.02):
            return self._marks, True
        seconds = self.seconds()
        return (round(seconds * rate), False) if seconds and rate else (None, False)


def _frame_count(facts: Dict[str, Any], expected: Expected, individual_clips: bool) -> Dict[str, Any]:
    if individual_clips:
        return _answer(UNKNOWN, "The job renders individual clips, so one file does not hold its whole range.")
    if facts["kind"] == "audio":
        want, have = expected.seconds(), facts["duration"]
        if not want or not have:
            return _answer(UNKNOWN, "The length of this audio file could not be compared with the job.")
        # Audio codecs pad a file by up to a few thousand samples.
        close = abs(have - want) <= 0.1 + 1 / (expected.fps or 24)
        return _answer(PASSED if close else FAILED, f"Audio of {have:.2f}s, expected {want:.2f}s.")
    want, exact = expected.frames(facts["fps"])
    have = facts["frames"]
    if want is None or have is None:
        return _answer(UNKNOWN, "The expected or the actual number of frames is not known.")
    off = abs(have - want)
    extra = {"frames": have, "expected_frames": want}
    if off == 0 or (off == 1 and not (exact and facts["counted"])):
        return _answer(PASSED, f"{have} frame(s), as expected.", **extra)
    if off == 1 and not expected.stated:
        return _answer(UNKNOWN, f"{have} frame(s), one off the {want} of the job's range. Pass expected_frames "
                                "to settle which is right.", **extra)
    return _answer(FAILED, f"{have} frame(s), expected {want}.", **extra)


# ── Decoding ────────────────────────────────────────────────────────────────


def _decode(path: str, stream: str, seek: Optional[float], deadline: float) -> Tuple[str, str]:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return UNKNOWN, "not checked: the time limit was reached"
    kind = "-frames:a" if ":a" in stream else "-frames:v"
    try:
        # framemd5 prints one line per decoded frame, so silence is a failure too.
        done = safe_run(
            [shutil.which("ffmpeg") or "ffmpeg", "-nostdin", "-v", "error", *(["-ss", f"{seek:.6f}"] if seek else []),
             *ffmpeg_input(path), "-map", stream, kind, "1", "-f", "framemd5", "-"],
            capture_output=True, encoding="utf-8", errors="replace", timeout=remaining, stdin=subprocess.DEVNULL)
    except MediaInputRefused as exc:
        return UNKNOWN, str(exc)
    except subprocess.TimeoutExpired:
        return UNKNOWN, "not checked: the time limit was reached"
    except OSError as exc:
        return UNKNOWN, f"not checked: ffmpeg did not run ({exc.strerror or exc})"
    message = (done.stderr or "").strip()[-300:]
    decoded = any(line and not line.startswith("#") for line in (done.stdout or "").splitlines())
    if decoded and done.returncode == 0:
        return (UNKNOWN, f"decoded, but ffmpeg reported: {message}") if message else (PASSED, "")
    if _NOT_SUPPORTED.search(message) or not is_readable_type(path):
        return UNKNOWN, f"not checked: this ffmpeg cannot decode the format. {message}".strip()
    return FAILED, message or "no frame came out"


def _decodes(points: List[Tuple[str, str, Optional[float]]], stream: str) -> Dict[str, Any]:
    """`points` is [(label, file, seconds into it)]."""
    if not shutil.which("ffmpeg"):
        return _answer(UNKNOWN, "not checked: ffmpeg is not installed")
    deadline = time.monotonic() + DECODE_BUDGET_SECONDS
    results = [(label, *_decode(path, stream, seek, deadline)) for label, path, seek in points]
    for status in (FAILED, UNKNOWN):
        hit = next((r for r in results if r[1] == status), None)
        if hit:
            return _answer(status, f"At the {hit[0]}: {hit[2]}")
    return _answer(PASSED, "Decoded at the " + ", ".join(r[0] for r in results) + ".")


def _points(path: str, facts: Dict[str, Any]) -> List[Tuple[str, str, Optional[float]]]:
    duration, fps, frames = facts["duration"], facts.get("fps"), facts.get("frames")
    if facts["kind"] == "video" and fps and frames:
        if frames == 1:
            return [("start", path, None)]
        # Half a frame early, so rounding cannot skip past the frame. A length
        # that was not counted may be one frame too long.
        last = frames - (1 if facts["counted"] else 2)
        return [("start", path, None), ("middle", path, max(0.0, (frames // 2 - 0.5) / fps)),
                ("end", path, max(0.0, (last - 0.5) / fps))]
    if duration:
        return [("start", path, None), ("middle", path, duration / 2), ("end", path, max(0.0, duration - 0.25))]
    return [("start", path, None)]


def decode_problem(path: str) -> Optional[str]:
    """Why a finished media file is certainly broken, or None (good, or not checkable)."""
    facts, problem, at_fault = _probe(path)
    if facts is None:
        return problem if at_fault else None
    answer = _decodes(_points(path, facts), f"0:{facts['index']}" if facts["kind"] == "video" else "0:a:0")
    return answer["detail"] if answer["status"] == FAILED else None


# ── The whole ───────────────────────────────────────────────────────────────


def check_output(job: Dict[str, Any], completed: bool, expected: Expected) -> Dict[str, Any]:
    """{verdict, checks} for a job's output. Reads files only; makes no Resolve call."""
    path = job_output_path(job)
    if not completed or not path:
        why = "Resolve does not report the job as complete." if path else "The job names no output file."
        return {"verdict": "unverified", "checks": {"output_file": _answer(UNKNOWN, why)}}
    sequence = image_sequence(path)
    if not (sequence if sequence is not None else os.path.exists(path)):
        gone = not os.path.isdir(os.path.dirname(path))
        checks = {"output_file": _answer(
            UNKNOWN if gone else FAILED,
            "The output folder cannot be seen from this machine." if gone
            else "The job is complete but its output file does not exist.")}
    elif os.path.isdir(path):
        checks = {"output_file": _answer(UNKNOWN, "The output is a folder (a package), which is not checked here.")}
    elif sequence is not None:
        checks = _check_sequence(job, path, sequence, expected)
    else:
        checks = _check_file(job, path, expected)
    states = {check["status"] for check in checks.values()}
    verdict = "contradicted" if FAILED in states else "unverified" if UNKNOWN in states else "verified"
    return {"verdict": verdict, "checks": checks}


def _individual(job: Dict[str, Any]) -> bool:
    return "individual" in str(job.get("RenderMode") or "").lower()


def _check_sequence(job: Dict[str, Any], path: str, sequence: Dict[int, str], expected: Expected) -> Dict[str, Any]:
    numbers = sorted(sequence)
    want, _ = expected.frames(None)
    if want and not _individual(job):
        first = numbers[0]
        # A job can name the first image itself or just the sequence prefix.
        # In the latter case an extra tail image must not mask a missing start.
        if os.path.normcase(sequence[first]) != os.path.normcase(path):
            mark_in = job.get("MarkIn")
            if isinstance(mark_in, str) and re.fullmatch(r"[0-9]{1,18}", mark_in.strip()):
                mark_in = int(mark_in)
            if isinstance(mark_in, float) and mark_in.is_integer():
                mark_in = int(mark_in)
            if type(mark_in) is not int or mark_in not in sequence:
                return {"frame_count": _answer(
                    UNKNOWN, "Cannot infer the first image from MarkIn. Use sequence_mode=full "
                    "with sequence_start_frame to check the intended range.", expected_frames=want)}
            first = mark_in
        numbers = [n for n in numbers if first <= n < first + want]
        missing = want - len(numbers)
        count = _answer(FAILED if missing else PASSED,
                        f"{missing} of {want} frame file(s) from number {first} are missing." if missing
                        else f"{want} frame file(s), as expected.", frames=len(numbers), expected_frames=want)
    else:
        count = _answer(UNKNOWN, f"{len(numbers)} frame file(s); the expected number is not known.",
                        frames=len(numbers))
    files = [sequence[n] for n in numbers]
    if not files:
        return {"frame_count": count}
    points = list(dict.fromkeys([0, len(files) // 2, len(files) - 1]))
    labels = {0: "start", len(files) - 1: "end"}
    return {"written_by_this_start": _written(job, path, files), "frame_count": count,
            "decodes": _decodes([(labels.get(i, "middle"), files[i], None) for i in points], "0:v:0")}


def _check_file(job: Dict[str, Any], path: str, expected: Expected) -> Dict[str, Any]:
    checks = {"written_by_this_start": _written(job, path, None)}
    facts, problem, at_fault = _probe(path)
    if facts is None:
        checks["frame_count"] = _answer(UNKNOWN, "The file could not be read.")
        checks["decodes"] = _answer(FAILED if at_fault else UNKNOWN, str(problem))
        return checks
    checks["frame_count"] = _frame_count(facts, expected, _individual(job))
    checks["decodes"] = _decodes(_points(path, facts),
                                 f"0:{facts['index']}" if facts["kind"] == "video" else "0:a:0")
    if facts["kind"] == "audio" and job.get("IsExportVideo") is True:
        checks["picture"] = _answer(UNKNOWN, "The job says it exports video and the file holds sound only. That is "
                                             "right for an audio-only preset; otherwise the preset dropped the picture.")
    return checks
