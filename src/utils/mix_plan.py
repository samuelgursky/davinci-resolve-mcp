"""A rough mix that reports what it actually achieved, not what it intended.

The pieces for this have been here for a while: `media_analysis` measures EBU R128
loudness and detects silence, `delivery_targets` holds the standards, and the advanced
server's `loudness_qc` grades a finished file against a target. What was missing is the
step between measuring and grading — deciding the gains.

`plan()` derives the dialogue-normalisation gain, the music-bed level relative to it,
and the ducking windows the dialogue itself implies. `render()` mixes them
sample-accurately and then **measures the result**, so what comes back is the achieved
integrated loudness, true peak, and range — not the arithmetic that was supposed to
produce them. A plan that hits its target on paper and clips on true peak is a failed
plan, and only measuring the render can tell you which one you have.

## Measuring an isolated dialogue stem is already dialogue-gated

`ffmpeg`'s `ebur128` measures full program. That is why `delivery_targets` refuses to
assert a dialogue-gated integrated figure against a whole-mix measurement. Here the
dialogue stem is measured *alone*, which is the closest thing to a gated measurement
there is — so a dialogue-gated standard applies to the stem, and the module says so
rather than silently reusing a full-program number.

## Two things can be at the target, and they are not the same thing

Anchoring dialogue at the target is right for a dialogue-gated standard. For a
full-programme standard like R128 it is wrong the moment a bed is added: dialogue sits at
target, the music sits on top, and the programme lands above it. Anchoring the programme
is right there, and wrong for dialogue-gated.

So the mix is built dialogue-anchored, and for a non-dialogue-gated standard a single
**measured** programme trim is then applied to everything equally — preserving the
dialogue-to-bed relationship — and the result is measured again. `program_trim_db` and
both measurements are reported. This is a declared step with its own number, not a quiet
correction: `program_normalize=false` turns it off, and it never runs on a dialogue-gated
standard.

## Nothing else is silently fixed

If the mix overshoots true peak, that is reported with its remedy. Pulling the whole mix
down to fix it would move the integrated loudness off the target it just hit, and
reporting the pre-trim number would then be a lie. The caller decides which constraint
gives.

## Everything lands in scratch

Premixes are derived audio and go to an explicit output path or a temp directory —
never beside the source stems.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import threading
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import delivery_targets, loudness_parse
from .local_media import MediaInputRefused, ffmpeg_input, ffprobe_input
from .output_paths import write_atomically
from .proc import option_like_path_error, safe_popen, safe_run

try:
    import numpy as _np
except ImportError:  # pragma: no cover - guarded by capabilities()
    _np = None  # type: ignore

#: Every entry point that touches an array calls `_require()` first, so the mixing
#: arithmetic treats `_np` as present. See tests/test_optional_dependency_guards.py.
_OPTIONAL_DEPENDENCY_CONTRACT = (
    "numpy: every mixing entry point calls _require() first; internals assume it is present"
)

SAMPLE_RATE = 48000
CHANNELS = 2
#: Ten seconds. What is in memory at once, per stem.
BLOCK_FRAMES = 10 * SAMPLE_RATE
#: A 24-bit stereo WAV cannot hold more than 4.1 hours.
MAX_MIX_SECONDS = 4 * 3600
#: One pass over the stems. Four hours of audio takes a few minutes; past this, ffmpeg is stuck.
MAX_PASS_SECONDS = 1800
_TOO_LONG = f"the stems run longer than {MAX_MIX_SECONDS} seconds, which is the limit for one premix"

#: How far under dialogue a music bed sits by default, in LU. Named rather than buried:
#: it is the single number most likely to be argued with, and a caller who disagrees
#: should be able to find and change it.
DEFAULT_BED_OFFSET_LU = -12.0

#: Ducking shape. Attack is short enough that the bed is already down under the first
#: syllable; release is long enough that it does not pump between words.
DEFAULT_DUCK_DB = -6.0
DEFAULT_ATTACK_S = 0.15
DEFAULT_RELEASE_S = 0.40
#: Gaps shorter than this between speech regions are bridged rather than ducked out of
#: and back into — a bed that lifts for half a second between sentences is a distraction.
DEFAULT_HOLD_S = 0.35

#: Silence detection on the dialogue stem. -40 dB is below room tone on a normalised
#: stem but above the noise floor of a clean recording.
SILENCE_NOISE_DB = -40.0
SILENCE_MIN_S = 0.30

DEFAULT_STANDARD = "web"


class MixPlanError(Exception):
    """Bad inputs or a missing tool. A mix that misses its target is a result."""


def _require() -> None:
    if _np is None:
        raise MixPlanError("numpy is required for mixing (pip install numpy)")
    if not shutil.which("ffmpeg"):
        raise MixPlanError("ffmpeg is required for loudness measurement and rendering")


# ── measurement ──────────────────────────────────────────────────────────────

# Parsing lives in `loudness_parse`, imported by both this module and the analysis
# engine. Two copies of the same three regexes were carried here so this module stayed
# importable without the engine; that argument covers the ENGINE, not the parsing rule,
# and a rule that has to be right in two places is one that eventually is not.
parse_loudness = loudness_parse.parse_loudness


def _run(args: Sequence[str]) -> Tuple[int, bytes, str]:
    process = safe_run(
        list(args), stdin=subprocess.DEVNULL, capture_output=True, check=False, timeout=600
    )
    return process.returncode, process.stdout, process.stderr.decode("utf-8", "replace")


def _stem(build: Any, path: str) -> List[str]:
    """Input arguments for one stem, refused in this module's own error type."""
    try:
        return build(path, "stem path")
    except MediaInputRefused as exc:
        raise MixPlanError(str(exc)) from exc


def _require_finished(code: int, path: str) -> None:
    """ffmpeg stopped part way still reports, on the part it read; that is not a measurement."""
    if code != 0:
        raise MixPlanError(f"could not measure {os.path.basename(path)}: ffmpeg failed (exit {code})")


def measure(path: str) -> Dict[str, Any]:
    """Integrated LUFS, loudness range, and true peak for one file."""
    _require()
    if not os.path.isfile(path):
        raise MixPlanError(f"file not found: {path}")
    code, _, stderr = _run(
        ["ffmpeg", "-nostdin", "-v", "info", "-nostats", *_stem(ffmpeg_input, path),
         "-filter_complex", "ebur128=peak=true", "-f", "null", "-"]
    )
    _require_finished(code, path)
    parsed = parse_loudness(stderr)
    if parsed["integrated_lufs"] is None:
        raise MixPlanError(
            f"could not measure loudness of {os.path.basename(path)} "
            "(ffmpeg produced no ebur128 summary)"
        )
    return {"path": path, **parsed}


def _speech_regions(path: str, duration: float) -> List[Dict[str, float]]:
    """Regions where the dialogue stem is NOT silent — the complement of silencedetect."""
    code, _, stderr = _run(
        ["ffmpeg", "-nostdin", "-v", "info", "-nostats", *_stem(ffmpeg_input, path), "-af",
         f"silencedetect=noise={SILENCE_NOISE_DB}dB:d={SILENCE_MIN_S}", "-f", "null", "-"]
    )
    _require_finished(code, path)
    starts = [float(value) for value in re.findall(r"silence_start:\s*(-?[0-9.]+(?:[eE][-+]?[0-9]+)?)", stderr)]
    ends = [float(value) for value in re.findall(r"silence_end:\s*([0-9.]+(?:[eE][-+]?[0-9]+)?)", stderr)]

    silences: List[Tuple[float, float]] = []
    for index, start in enumerate(starts):
        end = ends[index] if index < len(ends) else duration
        silences.append((max(0.0, start), min(duration, end)))

    regions: List[Dict[str, float]] = []
    cursor = 0.0
    for start, end in silences:
        if start > cursor:
            regions.append({"start": round(cursor, 3), "end": round(start, 3)})
        cursor = max(cursor, end)
    if cursor < duration:
        regions.append({"start": round(cursor, 3), "end": round(duration, 3)})
    return [region for region in regions if region["end"] > region["start"]]


def _merge_regions(regions: Sequence[Dict[str, float]], hold: float) -> List[Dict[str, float]]:
    """Bridge gaps shorter than `hold` so the bed does not pump between sentences."""
    merged: List[Dict[str, float]] = []
    for region in sorted(regions, key=lambda item: item["start"]):
        if merged and region["start"] - merged[-1]["end"] <= hold:
            merged[-1]["end"] = max(merged[-1]["end"], region["end"])
        else:
            merged.append(dict(region))
    return [{"start": round(r["start"], 3), "end": round(r["end"], 3)} for r in merged]


def probe_duration(path: str) -> float:
    """Duration in seconds via ffprobe, or 0.0 when it cannot be read."""
    if not shutil.which("ffprobe"):
        raise MixPlanError("ffprobe is required to read stem durations")
    code, stdout, _ = _run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", *_stem(ffprobe_input, path)]
    )
    try:
        return float(stdout.decode("utf-8", "replace").strip())
    except (TypeError, ValueError):
        return 0.0


# ── planning ─────────────────────────────────────────────────────────────────


def _standard(name: Any) -> Any:
    key = delivery_targets.normalize_loudness_standard(name or DEFAULT_STANDARD)
    if key is None:
        raise MixPlanError(
            f"unknown loudness standard '{name}'. Known: "
            f"{', '.join(sorted(delivery_targets.LOUDNESS_STANDARDS))}"
        )
    return delivery_targets.LOUDNESS_STANDARDS[key]


def plan(
    dialogue: Sequence[str],
    *,
    music: Optional[Sequence[str]] = None,
    sfx: Optional[Sequence[str]] = None,
    standard: str = DEFAULT_STANDARD,
    target_lufs: Optional[float] = None,
    bed_offset_lu: float = DEFAULT_BED_OFFSET_LU,
    duck_db: float = DEFAULT_DUCK_DB,
    attack_s: float = DEFAULT_ATTACK_S,
    release_s: float = DEFAULT_RELEASE_S,
    hold_s: float = DEFAULT_HOLD_S,
) -> Dict[str, Any]:
    """Measure the stems and derive the gains. Renders nothing."""
    _require()
    dialogue_paths = [str(path) for path in (dialogue or [])]
    music_paths = [str(path) for path in (music or [])]
    sfx_paths = [str(path) for path in (sfx or [])]
    if not dialogue_paths:
        raise MixPlanError("supply at least one dialogue stem — the mix is anchored to it")
    for path in dialogue_paths + music_paths + sfx_paths:
        if not os.path.isfile(path):
            raise MixPlanError(f"file not found: {path}")

    spec = _standard(standard)
    target = float(target_lufs) if target_lufs is not None else float(spec.integrated)

    dialogue_measurements = [measure(path) for path in dialogue_paths]
    music_measurements = [measure(path) for path in music_paths]
    sfx_measurements = [measure(path) for path in sfx_paths]

    # The anchor is the loudest dialogue stem: normalising to the quietest would push
    # the others past the target, and normalising to an average leaves both wrong.
    anchor = max(dialogue_measurements, key=lambda item: item["integrated_lufs"])
    dialogue_gain_db = round(target - float(anchor["integrated_lufs"]), 2)

    bed_target = target + float(bed_offset_lu)
    music_gains = [
        {
            "path": item["path"],
            "measured_lufs": item["integrated_lufs"],
            "gain_db": round(bed_target - float(item["integrated_lufs"]), 2),
        }
        for item in music_measurements
    ]
    # Effects sit with dialogue rather than under it — they are events, not a bed.
    sfx_gains = [
        {
            "path": item["path"],
            "measured_lufs": item["integrated_lufs"],
            "gain_db": round(target - float(item["integrated_lufs"]), 2),
        }
        for item in sfx_measurements
    ]

    duration = max(probe_duration(path) for path in dialogue_paths + music_paths + sfx_paths)
    if not duration <= MAX_MIX_SECONDS:
        raise MixPlanError(_TOO_LONG)
    speech: List[Dict[str, float]] = []
    for path in dialogue_paths:
        speech.extend(_speech_regions(path, probe_duration(path)))
    duck_windows = _merge_regions(speech, hold_s)

    ducked_seconds = sum(window["end"] - window["start"] for window in duck_windows)
    return {
        "dry_run": True,
        "standard": {
            "id": spec.id,
            "label": spec.label,
            "integrated_lufs": spec.integrated,
            "tolerance_lu": spec.tolerance_lu,
            "true_peak_max_dbtp": spec.true_peak_max_dbtp,
            "dialogue_gated": bool(getattr(spec, "dialogue_gated", False)),
            "source": spec.source,
        },
        "target_lufs": target,
        "dialogue": {
            "stems": dialogue_measurements,
            "anchor_path": anchor["path"],
            "anchor_measured_lufs": anchor["integrated_lufs"],
            "gain_db": dialogue_gain_db,
            "note": (
                "Measured on the isolated dialogue stem, which is the closest thing to a "
                "dialogue-gated measurement available here."
            ),
        },
        "music": {
            "stems": music_gains,
            "bed_offset_lu": float(bed_offset_lu),
            "bed_target_lufs": round(bed_target, 2),
        },
        "sfx": {"stems": sfx_gains},
        "ducking": {
            "duck_db": float(duck_db),
            "attack_s": float(attack_s),
            "release_s": float(release_s),
            "hold_s": float(hold_s),
            "windows": duck_windows,
            "window_count": len(duck_windows),
            "ducked_seconds": round(ducked_seconds, 2),
            "ducked_fraction": round(ducked_seconds / duration, 4) if duration else 0.0,
            "note": (
                "Derived from silence detection on the dialogue stem, so the bed follows "
                "the words rather than a hand-placed envelope."
            ),
        },
        "duration_seconds": round(duration, 3),
        "renders": False,
        "next": (
            "Re-run with dry_run=false to render the premix and report the achieved "
            "loudness. Nothing is written until then."
        ),
    }


# ── rendering ────────────────────────────────────────────────────────────────


class _Pipe:
    """One running ffmpeg. Its stderr goes to a file, so it cannot fill a pipe and stall."""

    def __init__(self, args: Sequence[str], *, writes: bool = False) -> None:
        self._log = tempfile.TemporaryFile()
        self.process = safe_popen(
            list(args), stderr=self._log,
            stdin=subprocess.PIPE if writes else subprocess.DEVNULL,
            stdout=subprocess.DEVNULL if writes else subprocess.PIPE,
        )
        self._deadline = threading.Timer(MAX_PASS_SECONDS, self.process.kill)
        self._deadline.daemon = True
        self._deadline.start()

    def finish(self) -> Tuple[int, str]:
        """Wait for the process; its exit code and the end of its log."""
        code = self.process.wait()
        self._log.seek(0)
        return code, self._log.read()[-300:].decode("utf-8", "replace")

    def close(self) -> None:
        self._deadline.cancel()
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait()
        for stream in (self.process.stdin, self.process.stdout, self._log):
            if stream:
                try:
                    stream.close()
                except OSError:
                    pass


class _Stem(_Pipe):
    """A stem decoded to float32 interleaved stereo at SAMPLE_RATE, one block at a time."""

    def __init__(self, path: str) -> None:
        super().__init__(
            ["ffmpeg", "-nostdin", "-v", "error", *_stem(ffmpeg_input, path), "-map", "0:a:0",
             "-ac", str(CHANNELS), "-ar", str(SAMPLE_RATE),
             "-f", "f32le", "-acodec", "pcm_f32le", "pipe:1"]
        )
        self.name = os.path.basename(path)
        self.frames = 0

    def read(self) -> "Any":
        """The next block, shape (n, CHANNELS); n is 0 at the end."""
        raw = self.process.stdout.read(BLOCK_FRAMES * CHANNELS * 4)
        if not raw:
            code, log = self.finish()
            if code != 0 or not self.frames:
                raise MixPlanError(f"could not decode audio from {self.name}: {log}")
        samples = _np.frombuffer(raw[: len(raw) // (CHANNELS * 4) * (CHANNELS * 4)], dtype=_np.float32)
        self.frames += samples.size // CHANNELS
        return samples.astype(_np.float64).reshape(-1, CHANNELS)


def _mixed_blocks(stems: Sequence[Tuple[str, float, bool]], envelope_at: "Any", peaks: Dict[str, Any]) -> "Any":
    """Yield the mix a block at a time. A feature reel held whole takes gigabytes per stem.

    `stems` is (path, linear gain, ducked). `peaks` collects the peak and the clipped samples.
    """
    running: List[_Stem] = []
    try:
        for path, _, _ in stems:
            running.append(_Stem(path))
        offset = 0
        live = [(stem, gain, ducked) for stem, (_, gain, ducked) in zip(running, stems)]
        while live:
            mix = _np.zeros((BLOCK_FRAMES, CHANNELS), dtype=_np.float64)
            envelope = None
            longest = 0
            still = []
            for stem, gain, ducked in live:
                block = stem.read()
                size = block.shape[0]
                if not size:
                    continue
                still.append((stem, gain, ducked))
                if ducked:
                    if envelope is None:
                        envelope = envelope_at(offset, BLOCK_FRAMES)
                    block = block * envelope[:size, None]
                mix[:size] += block * gain
                longest = max(longest, size)
            live = still
            if longest:
                mix = mix[:longest]
                loud = _np.abs(mix)
                peaks["peak"] = max(peaks["peak"], float(loud.max()))
                peaks["clipped"] += int((loud > 1.0).sum())
                offset += longest
                if offset > MAX_MIX_SECONDS * SAMPLE_RATE:
                    raise MixPlanError(_TOO_LONG)
                yield mix
    finally:
        for stem in running:
            stem.close()


def duck_envelope(
    length: int,
    windows: Sequence[Dict[str, float]],
    *,
    duck_db: float,
    attack_s: float,
    release_s: float,
    offset: int = 0,
    count: Optional[int] = None,
) -> "Any":
    """A gain envelope that is 1.0 outside the windows and `duck_db` inside them.

    `length` is the whole programme in samples. `offset` and `count` ask for one part of it.

    Ramps are linear in gain across the attack and release, placed so the bed is already
    down at the window's start rather than beginning to move there.
    """
    _require()
    count = length - offset if count is None else count
    envelope = _np.ones(count, dtype=_np.float64)
    floor = float(10.0 ** (float(duck_db) / 20.0))
    attack = max(1, int(round(float(attack_s) * SAMPLE_RATE)))
    release = max(1, int(round(float(release_s) * SAMPLE_RATE)))

    for window in windows:
        start = int(round(float(window["start"]) * SAMPLE_RATE))
        end = int(round(float(window["end"]) * SAMPLE_RATE))
        start, end = max(0, start), min(length, end)
        if end <= start:
            continue
        for at, to, gain_from, gain_to in (
            (max(0, start - attack), start, 1.0, floor),
            (start, end, floor, floor),
            (end, min(length, end + release), floor, 1.0),
        ):
            lo, hi = max(at, offset), min(to, offset + count)
            if hi <= lo:
                continue
            step = (gain_to - gain_from) / max(1, to - at - 1)
            ramp = gain_from + step * _np.arange(lo - at, hi - at)
            part = envelope[lo - offset:hi - offset]
            _np.minimum(part, ramp, out=part)
    return envelope


def _write_wav(path: str, blocks: "Any") -> str:
    refused = option_like_path_error(path, "output_path")
    if refused:
        raise MixPlanError(refused)
    # Beside the destination, then moved over it: the destination may be one of the stems still
    # being read, and a failure halfway must not leave half a premix in its place.
    with write_atomically(os.path.abspath(path)) as partial:
        writer = _Pipe(
            ["ffmpeg", "-v", "error", "-y", "-f", "f32le", "-ar", str(SAMPLE_RATE),
             "-ac", str(CHANNELS), "-i", "pipe:0", "-c:a", "pcm_s24le", partial],
            writes=True,
        )
        try:
            try:
                for block in blocks:
                    writer.process.stdin.write(_np.clip(block, -1.0, 1.0).astype(_np.float32).tobytes())
                writer.process.stdin.close()
            except BrokenPipeError:
                pass  # ffmpeg stopped early; its exit code and log say why
            code, log = writer.finish()
            if code != 0:
                raise MixPlanError(f"could not write premix: {log}")
        finally:
            writer.close()
    return path


def render(
    dialogue: Sequence[str],
    *,
    music: Optional[Sequence[str]] = None,
    sfx: Optional[Sequence[str]] = None,
    output_path: Optional[str] = None,
    standard: str = DEFAULT_STANDARD,
    target_lufs: Optional[float] = None,
    bed_offset_lu: float = DEFAULT_BED_OFFSET_LU,
    duck_db: float = DEFAULT_DUCK_DB,
    attack_s: float = DEFAULT_ATTACK_S,
    release_s: float = DEFAULT_RELEASE_S,
    hold_s: float = DEFAULT_HOLD_S,
    program_normalize: Optional[bool] = None,
) -> Dict[str, Any]:
    """Render the planned premix and report the loudness it actually achieved."""
    plan_result = plan(
        dialogue, music=music, sfx=sfx, standard=standard, target_lufs=target_lufs,
        bed_offset_lu=bed_offset_lu, duck_db=duck_db, attack_s=attack_s,
        release_s=release_s, hold_s=hold_s,
    )

    target = plan_result["target_lufs"]
    stems = [
        (item["path"], 10.0 ** (gain_db / 20.0), ducked)
        for group, ducked in (("dialogue", False), ("sfx", False), ("music", True))
        for item in plan_result[group]["stems"]
        for gain_db in [plan_result["dialogue"]["gain_db"] if group == "dialogue" else item["gain_db"]]
    ]
    # A second more than the longest stem, so no release ramp is squeezed against the end.
    length = int((plan_result["duration_seconds"] + 1.0) * SAMPLE_RATE)

    def envelope_at(offset: int, count: int) -> "Any":
        return duck_envelope(
            length, plan_result["ducking"]["windows"],
            duck_db=duck_db, attack_s=attack_s, release_s=release_s, offset=offset, count=count,
        )

    def write(trim_db: float) -> Dict[str, Any]:
        peaks = {"peak": 0.0, "clipped": 0}
        trim = 10.0 ** (trim_db / 20.0)
        _write_wav(destination, _mixed_blocks([(p, g * trim, d) for p, g, d in stems], envelope_at, peaks))
        return peaks

    destination = output_path or os.path.join(
        tempfile.mkdtemp(prefix="mix_plan_"), "premix.wav"
    )
    peaks = write(0.0)
    achieved = measure(destination)

    spec = plan_result["standard"]
    # Dialogue-anchored mixing puts dialogue at target; adding a bed puts the PROGRAMME
    # above it. For a full-programme standard that is a miss, so trim once — measured,
    # applied to everything equally so the dialogue-to-bed relationship survives — and
    # measure again. Never on a dialogue-gated standard, where dialogue is the thing
    # being graded.
    normalize = (
        (not spec["dialogue_gated"]) if program_normalize is None else bool(program_normalize)
    )
    dialogue_anchored = dict(achieved)
    program_trim_db = 0.0
    if normalize and not spec["dialogue_gated"] and achieved["integrated_lufs"] is not None:
        program_trim_db = round(target - float(achieved["integrated_lufs"]), 2)
        if abs(program_trim_db) >= 0.1:
            peaks = write(program_trim_db)
            achieved = measure(destination)
        else:
            program_trim_db = 0.0

    peak_before_clip, clipped_samples = peaks["peak"], peaks["clipped"]
    flags = _flags(achieved, target, spec, clipped_samples, peak_before_clip)
    return {
        **plan_result,
        "dry_run": False,
        "renders": True,
        "premix_path": destination,
        "program_normalize": {
            "applied": bool(program_trim_db),
            "trim_db": program_trim_db,
            "reason": (
                "dialogue-gated standard: dialogue stays the anchor, the programme is not trimmed"
                if spec["dialogue_gated"] else
                "full-programme standard: the whole mix was trimmed equally so the "
                "programme hits the target and the dialogue-to-bed relationship survives"
                if program_trim_db else
                "no trim needed" if normalize else "disabled by program_normalize=false"
            ),
            "dialogue_anchored_lufs": dialogue_anchored["integrated_lufs"],
        },
        "achieved": {
            "integrated_lufs": achieved["integrated_lufs"],
            "true_peak_dbtp": achieved["true_peak_dbtp"],
            "loudness_range_lu": achieved["loudness_range_lu"],
            "delta_from_target_lu": (
                round(float(achieved["integrated_lufs"]) - target, 2)
                if achieved["integrated_lufs"] is not None else None
            ),
            "peak_before_clip": round(peak_before_clip, 4),
            "clipped_samples": clipped_samples,
        },
        "flags": flags,
        "on_target": not flags,
        "next": (
            "Measured on the rendered premix, not derived from the plan. "
            + ("Nothing to correct." if not flags else "Read the remedies before delivering.")
        ),
    }


def _flags(
    achieved: Dict[str, Any],
    target: float,
    spec: Dict[str, Any],
    clipped_samples: int,
    peak_before_clip: float,
) -> List[Dict[str, str]]:
    """Every flag carries a remedy. Nothing here is corrected automatically."""
    flags: List[Dict[str, str]] = []

    def flag(flag_id: str, detail: str, remedy: str) -> None:
        flags.append({"id": flag_id, "detail": detail, "remedy": remedy})

    integrated = achieved.get("integrated_lufs")
    tolerance = float(spec.get("tolerance_lu") or 0.0)
    if integrated is None:
        flag("unmeasurable", "the rendered premix produced no ebur128 summary",
             "check the stems carry audio; do not deliver on the plan's arithmetic alone")
    elif abs(float(integrated) - target) > tolerance:
        flag(
            "loudness_off_target",
            f"achieved {integrated} LUFS against a target of {target} "
            f"+/-{tolerance} LU",
            "a stem shorter than the programme drags the integrated figure; check stem "
            "lengths, or set target_lufs deliberately",
        )

    peak_max = spec.get("true_peak_max_dbtp")
    true_peak = achieved.get("true_peak_dbtp")
    if peak_max is not None and true_peak is not None and float(true_peak) > float(peak_max):
        flag(
            "true_peak_over",
            f"true peak {true_peak} dBTP exceeds {peak_max} dBTP for {spec.get('id')}",
            "lower the bed or the effects rather than the whole mix — trimming the mix "
            "moves the integrated loudness off the target it just hit",
        )
    if clipped_samples:
        flag(
            "clipped",
            f"{clipped_samples} samples exceeded full scale before the write "
            f"(peak {round(peak_before_clip, 3)})",
            "reduce the loudest stem's gain; the premix was written clipped, not "
            "silently normalised",
        )
    return flags


def capabilities() -> Dict[str, Any]:
    return {
        "numpy_available": _np is not None,
        "ffmpeg_available": shutil.which("ffmpeg") is not None,
        "ffprobe_available": shutil.which("ffprobe") is not None,
        "sample_rate": SAMPLE_RATE,
        "channels": CHANNELS,
        "standards": sorted(delivery_targets.LOUDNESS_STANDARDS),
        "defaults": {
            "standard": DEFAULT_STANDARD,
            "bed_offset_lu": DEFAULT_BED_OFFSET_LU,
            "duck_db": DEFAULT_DUCK_DB,
            "attack_s": DEFAULT_ATTACK_S,
            "release_s": DEFAULT_RELEASE_S,
            "hold_s": DEFAULT_HOLD_S,
        },
        "note": (
            "Rough mix only: gain staging, a music bed, and dialogue-following ducking, "
            "measured after rendering. It does not EQ, compress, de-ess, or limit, and "
            "it never corrects a flagged result automatically."
        ),
    }
