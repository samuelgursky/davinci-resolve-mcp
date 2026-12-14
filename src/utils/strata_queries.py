"""Perception-strata queries — editorial questions as cross-track joins.

The strata store (events/curves/words/beats) is the vocabulary; these are
the sentences: take_diff (compare deliveries of the same line),
cut_candidates (rank joint frames with reasons), strata_query (windowed
cross-track fetch, timeline-projectable).

The line these never cross: measure, compare, flag, aim — never decide.
take_diff reports deltas, not a winner; cut_candidates ranks frames with
evidence, the editor picks.
"""

from __future__ import annotations

import difflib
import math
import statistics
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.utils import strata, timeline_brain_db

_WORD_STRIP = ".,!?;:\"'()[]—–-…"


def _norm_word(word: str) -> str:
    return word.strip().strip(_WORD_STRIP).lower()


def _resolve(project_root: str, clip_ref: Any) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    _conn, clip, err = strata.resolve_clip(project_root, clip_ref)
    return (clip["clip_uuid"] if clip else None), err


def _finite(values: Sequence[float]) -> List[float]:
    return [v for v in values if isinstance(v, (int, float)) and not math.isnan(v)]


def _curve_slice(curve: Optional[Dict[str, Any]], start: float, end: float) -> List[float]:
    if not curve or not curve.get("values"):
        return []
    rate = float(curve["sample_rate"])
    offset = float(curve.get("start_seconds") or 0.0)
    lo = max(0, int((start - offset) * rate))
    hi = min(len(curve["values"]), int((end - offset) * rate) + 1)
    return curve["values"][lo:hi] if hi > lo else []


def _delivery_metrics(
    conn,
    clip_uuid: str,
    words: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Prosodic profile of one take's aligned words. Measures; no judgment."""
    timed = [w for w in words if isinstance(w.get("start_seconds"), (int, float))]
    if not timed:
        return {"word_count": len(words), "timed": False}
    start = float(timed[0]["start_seconds"])
    last = timed[-1]
    end = float(last.get("end_seconds") or last["start_seconds"])
    duration = max(end - start, 1e-6)

    pauses = strata.read_events(conn, clip_uuid, "pause", start_seconds=start, end_seconds=end)
    hesitations = strata.read_events(conn, clip_uuid, "hesitation", start_seconds=start, end_seconds=end)

    metrics: Dict[str, Any] = {
        "timed": True,
        "start_seconds": start,
        "end_seconds": end,
        "duration_seconds": round(duration, 3),
        "word_count": len(words),
        "words_per_second": round(len(timed) / duration, 3),
        "pause_count": len(pauses),
        "pause_total_seconds": round(sum(float(p.get("duration_seconds") or 0.0) for p in pauses), 3),
        "longest_pause_seconds": round(max((float(p.get("duration_seconds") or 0.0) for p in pauses), default=0.0), 3),
        "hesitation_count": len(hesitations),
    }

    pitch_raw = _curve_slice(strata.read_curve(conn, clip_uuid, "pitch"), start, end)
    pitch = _finite(pitch_raw)
    if len(pitch) >= 4:
        metrics["pitch"] = {
            "mean_hz": round(statistics.fmean(pitch), 1),
            "stdev_hz": round(statistics.pstdev(pitch), 1),
            "range_hz": round(max(pitch) - min(pitch), 1),
            "voiced_ratio": round(len(pitch) / max(1, len(pitch_raw)), 3),
        }
    energy = _finite(_curve_slice(strata.read_curve(conn, clip_uuid, "vocal_energy"), start, end))
    if len(energy) >= 4:
        metrics["energy"] = {
            "mean": round(statistics.fmean(energy), 4),
            "stdev": round(statistics.pstdev(energy), 4),
            "peak": round(max(energy), 4),
        }
    return metrics


def take_diff(
    project_root: str,
    clip_a: Any,
    clip_b: Any,
    *,
    text: Optional[str] = None,
) -> Dict[str, Any]:
    """Compare two deliveries of the same (or similar) line, with evidence.

    Aligns the takes on transcript words (difflib on normalized tokens; when
    `text` is given, each take is first narrowed to its best window matching
    that line). Returns per-take delivery metrics + deltas. It never says
    which take is better — that is the editor's call.
    """
    uuid_a, err = _resolve(project_root, clip_a)
    if err:
        return err
    uuid_b, err = _resolve(project_root, clip_b)
    if err:
        return err
    conn = timeline_brain_db.connect(project_root)
    words_a = strata.read_words(conn, uuid_a)
    words_b = strata.read_words(conn, uuid_b)
    if not words_a or not words_b:
        return {
            "success": False,
            "error": "both takes need transcript_words rows (run transcription / backfill_words first)",
            "words_a": len(words_a),
            "words_b": len(words_b),
        }

    if text:
        words_a = _best_text_window(words_a, text)
        words_b = _best_text_window(words_b, text)
        if not words_a or not words_b:
            return {"success": False, "error": f"line not found in one of the takes: {text!r}"}

    tokens_a = [_norm_word(w["word"]) for w in words_a]
    tokens_b = [_norm_word(w["word"]) for w in words_b]
    matcher = difflib.SequenceMatcher(a=tokens_a, b=tokens_b, autojunk=False)
    blocks = [b for b in matcher.get_matching_blocks() if b.size > 0]
    aligned_a = [words_a[b.a + i] for b in blocks for i in range(b.size)]
    aligned_b = [words_b[b.b + i] for b in blocks for i in range(b.size)]
    ratio = matcher.ratio()

    metrics_a = _delivery_metrics(conn, uuid_a, aligned_a)
    metrics_b = _delivery_metrics(conn, uuid_b, aligned_b)

    deltas: Dict[str, Any] = {}
    for key in ("duration_seconds", "words_per_second", "pause_count", "pause_total_seconds", "longest_pause_seconds", "hesitation_count"):
        va, vb = metrics_a.get(key), metrics_b.get(key)
        if isinstance(va, (int, float)) and isinstance(vb, (int, float)):
            deltas[key] = round(vb - va, 3)
    if isinstance(metrics_a.get("pitch"), dict) and isinstance(metrics_b.get("pitch"), dict):
        deltas["pitch_mean_hz"] = round(metrics_b["pitch"]["mean_hz"] - metrics_a["pitch"]["mean_hz"], 1)
        deltas["pitch_range_hz"] = round(metrics_b["pitch"]["range_hz"] - metrics_a["pitch"]["range_hz"], 1)
    if isinstance(metrics_a.get("energy"), dict) and isinstance(metrics_b.get("energy"), dict):
        deltas["energy_mean"] = round(metrics_b["energy"]["mean"] - metrics_a["energy"]["mean"], 4)

    return {
        "success": True,
        "alignment": {
            "ratio": round(ratio, 3),
            "aligned_word_count": len(aligned_a),
            "note": "metrics cover the span from the first aligned word to the last, with whatever lies between",
        },
        "take_a": {"clip_uuid": uuid_a, "text": " ".join(w["word"] for w in aligned_a), **{"metrics": metrics_a}},
        "take_b": {"clip_uuid": uuid_b, "text": " ".join(w["word"] for w in aligned_b), **{"metrics": metrics_b}},
        "deltas_b_minus_a": deltas,
        "judgment": "none — measure/compare only; the pick is the editor's",
    }


# ── strata_query — windowed cross-track fetch + word find + timeline scope ──

# Ordering hints only — the tracks actually fetched are whatever exists in the
# DB for the clip (the vocabulary is open: analyzers and humans may add tracks
# freely, and every recorded track must be reachable through the query layer).
_EVENT_TRACK_ORDER = ("pause", "breath", "hesitation", "beat", "downbeat", "blink", "gesture_boundary")
_CURVE_TRACK_ORDER = ("pitch", "vocal_energy", "speech_rate", "loudness", "motion_energy",
                      "gaze_x", "gaze_y", "expression_mouth_open", "expression_brow_raise")


def _present_tracks(conn, clip_uuid: str, table: str, order_hint: Sequence[str]) -> List[str]:
    present = {
        row["track"]
        for row in conn.execute(
            f"SELECT DISTINCT track FROM {table} WHERE clip_uuid = ?", (clip_uuid,)
        ).fetchall()
    }
    ordered = [t for t in order_hint if t in present]
    ordered.extend(sorted(present.difference(order_hint)))
    return ordered


def _clip_bundle(
    conn,
    clip_uuid: str,
    start: Optional[float],
    end: Optional[float],
    *,
    include_curve_values: bool = False,
    cache: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Everything the strata know about one clip window, joined.

    ``cache`` (keyed by clip_uuid) memoizes the window-independent reads —
    the clips row, present-track lists, and full curve blobs — so callers
    building many bundles for the same clip (word-find hits cluster by clip)
    unpack each curve once. Windowed reads stay per call.
    """
    memo = cache.setdefault(clip_uuid, {}) if cache is not None else {}
    bundle: Dict[str, Any] = {"clip_uuid": clip_uuid}
    if "row" not in memo:
        memo["row"] = conn.execute(
            "SELECT clip_name, duration_seconds, fps FROM clips WHERE clip_uuid = ?", (clip_uuid,)
        ).fetchone()
    row = memo["row"]
    if row:
        bundle["clip_name"] = row["clip_name"]
        bundle["fps"] = row["fps"]

    bundle["words"] = strata.read_words(conn, clip_uuid, start_seconds=start, end_seconds=end)

    if "event_tracks" not in memo:
        memo["event_tracks"] = _present_tracks(conn, clip_uuid, "events", _EVENT_TRACK_ORDER)
    events: Dict[str, List[Dict[str, Any]]] = {}
    for track in memo["event_tracks"]:
        hits = strata.read_events(conn, clip_uuid, track, start_seconds=start, end_seconds=end)
        if hits:
            events[track] = hits
    bundle["events"] = events

    if "curve_tracks" not in memo:
        memo["curve_tracks"] = _present_tracks(conn, clip_uuid, "curves", _CURVE_TRACK_ORDER)
    loaded_curves = memo.setdefault("curves_by_track", {})
    curves: Dict[str, Any] = {}
    for track in memo["curve_tracks"]:
        if track not in loaded_curves:
            loaded_curves[track] = strata.read_curve(conn, clip_uuid, track)
        curve = loaded_curves[track]
        if curve is None:
            continue
        offset = float(curve.get("start_seconds") or 0.0)
        rate = float(curve["sample_rate"])
        lo = max(offset, start) if start is not None else offset
        hi = end if end is not None else offset + len(curve["values"]) / rate
        window = _finite(_curve_slice(curve, lo, hi))
        entry: Dict[str, Any] = {"sample_rate": curve["sample_rate"], "source": curve["source"]}
        if window:
            entry["window_stats"] = {
                "min": round(min(window), 4),
                "max": round(max(window), 4),
                "mean": round(sum(window) / len(window), 4),
            }
        if include_curve_values:
            # NaN marks "nothing measured here" and is not JSON.
            entry["values"] = [v if math.isfinite(v) else None for v in _curve_slice(curve, lo, hi)]
            entry["start_seconds"] = offset + int((lo - offset) * rate) / rate
        curves[track] = entry
    bundle["curves"] = curves

    beat_sql = "SELECT * FROM story_beats WHERE clip_uuid = ? AND superseded_at IS NULL"
    args: List[Any] = [clip_uuid]
    if start is not None:
        beat_sql += " AND end_seconds > ?"
        args.append(start)
    if end is not None:
        beat_sql += " AND start_seconds < ?"
        args.append(end)
    bundle["story_beats"] = [
        {
            "beat_uuid": r["beat_uuid"],
            "start_seconds": r["start_seconds"],
            "end_seconds": r["end_seconds"],
            "beat_type": r["beat_type"],
            "label": r["label"],
            "summary": r["summary"],
        }
        for r in conn.execute(beat_sql + " ORDER BY start_seconds", args).fetchall()
    ]
    return bundle


# Each word hit gathers a bundle of every track around it.
MAX_WORD_HITS = 1000


def strata_query(
    project_root: str,
    *,
    clip_ref: Any = None,
    start_seconds: Optional[float] = None,
    end_seconds: Optional[float] = None,
    match_word: Optional[str] = None,
    context_seconds: float = 2.0,
    include_curve_values: bool = False,
    limit: int = 20,
) -> Dict[str, Any]:
    """The strata as one queryable surface.

    Modes:
    - clip window: clip_ref (+ start/end) → the full cross-track bundle.
    - word find:   match_word (project-wide or within clip_ref) → each hit
      with a ±context_seconds bundle around it — "find the moment", joined.
    """
    conn = timeline_brain_db.connect(project_root)

    if match_word:
        if not 1 <= limit <= MAX_WORD_HITS:  # SQLite reads a negative LIMIT as no limit at all
            return {"success": False, "error": f"limit must be between 1 and {MAX_WORD_HITS}, got {limit}"}
        escaped = match_word.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")
        sql = (
            "SELECT w.clip_uuid, w.word, w.start_seconds, w.end_seconds, c.clip_name "
            "FROM transcript_words w JOIN clips c ON c.clip_uuid = w.clip_uuid "
            "WHERE w.word LIKE ? ESCAPE '\\'"
        )
        args: List[Any] = [f"%{escaped}%"]
        if clip_ref is not None:
            uuid_, err = _resolve(project_root, clip_ref)
            if err:
                return err
            sql += " AND w.clip_uuid = ?"
            args.append(uuid_)
        sql += " ORDER BY w.clip_uuid, w.start_seconds LIMIT ?"
        args.append(int(limit))
        hits = []
        bundle_cache: Dict[str, Dict[str, Any]] = {}
        for row in conn.execute(sql, args).fetchall():
            t = row["start_seconds"]
            hit: Dict[str, Any] = {
                "clip_uuid": row["clip_uuid"],
                "clip_name": row["clip_name"],
                "word": row["word"],
                "time_seconds": t,
            }
            if isinstance(t, (int, float)):
                hit["context"] = _clip_bundle(
                    conn,
                    row["clip_uuid"],
                    max(0.0, t - context_seconds),
                    t + context_seconds,
                    include_curve_values=include_curve_values,
                    cache=bundle_cache,
                )
            hits.append(hit)
        return {"success": True, "mode": "word_find", "match": match_word, "hits": hits}

    if clip_ref is None:
        return {"success": False, "error": "strata_query needs clip_id and/or match_word"}
    uuid_, err = _resolve(project_root, clip_ref)
    if err:
        return err
    return {
        "success": True,
        "mode": "clip_window",
        "start_seconds": start_seconds,
        "end_seconds": end_seconds,
        **_clip_bundle(conn, uuid_, start_seconds, end_seconds, include_curve_values=include_curve_values),
    }


def timeline_strata(
    project_root: str,
    timeline_name: str,
    *,
    timeline_version: Optional[int] = None,
    record_start_frame: Optional[int] = None,
    record_end_frame: Optional[int] = None,
    fps: Optional[float] = None,
    include_curve_values: bool = False,
) -> Dict[str, Any]:
    """Project clip strata through a timeline's recorded placements.

    Reads timeline_clip_usage (snapshotted at archive time), resolves each
    placed media-pool item back to its analyzed clip, and returns per-
    placement strata bundles. Placement rows carry RECORD in/out frames but
    not the source offset, so bundles are whole-clip; exact source↔record
    frame mapping needs the live timeline item and is labeled as such.

    Frame convention: in_frame/out_frame are ABSOLUTE record frames as
    snapshotted from item.GetStart()/GetEnd() — they include the timeline
    start-timecode offset (e.g. 86400 for a 01:00:00:00 start at 24fps).
    record_start_frame/record_end_frame filters are compared in that same
    absolute space. Snapshots taken at schema v14+ also store the timeline's
    fps and start frame, which are used to add timeline-relative frames and
    seconds per placement; older snapshots omit those derived fields unless
    the caller supplies fps.
    """
    from src.utils import analysis_store

    conn = timeline_brain_db.connect(project_root)
    if timeline_version is None:
        row = conn.execute(
            "SELECT MAX(timeline_version) AS v FROM timeline_clip_usage WHERE timeline_name = ?",
            (timeline_name,),
        ).fetchone()
        if row is None or row["v"] is None:
            return {
                "success": False,
                "error": f"no clip-usage snapshots recorded for timeline {timeline_name!r}",
            }
        timeline_version = int(row["v"])

    meta = conn.execute(
        "SELECT fps, start_frame FROM timeline_versions WHERE timeline_name = ? AND version = ?",
        (timeline_name, timeline_version),
    ).fetchone()
    stored_fps = float(meta["fps"]) if meta and meta["fps"] else None
    start_frame = int(meta["start_frame"]) if meta and meta["start_frame"] is not None else None
    fps_source = "caller" if fps is not None else ("snapshot" if stored_fps else None)
    if fps is None:
        fps = stored_fps
    if fps is not None and (not isinstance(fps, (int, float)) or not math.isfinite(fps) or fps <= 0):
        return {"success": False, "error": f"fps must be a positive number, got {fps!r}"}
    fps = float(fps) if fps is not None else None

    sql = (
        "SELECT * FROM timeline_clip_usage WHERE timeline_name = ? AND timeline_version = ?"
    )
    args: List[Any] = [timeline_name, timeline_version]
    if record_start_frame is not None:
        sql += " AND out_frame > ?"
        args.append(int(record_start_frame))
    if record_end_frame is not None:
        sql += " AND in_frame < ?"
        args.append(int(record_end_frame))
    sql += " ORDER BY track_type, track_index, in_frame"

    placements = []
    unresolved = []
    # A source clip reused across many cuts resolves and bundles once: the
    # whole-clip bundle (start=end=None) is identical for every placement.
    resolve_memo: Dict[str, Optional[str]] = {}
    bundle_memo: Dict[str, Dict[str, Any]] = {}
    for row in conn.execute(sql, args).fetchall():
        media_id = row["media_pool_item_id"]
        if media_id not in resolve_memo:
            resolve_memo[media_id] = analysis_store.resolve_clip_uuid(conn, media_id)
        clip_uuid = resolve_memo[media_id]
        placement = {
            "media_pool_item_id": media_id,
            "track_type": row["track_type"],
            "track_index": row["track_index"],
            "record_in_frame": row["in_frame"],
            "record_out_frame": row["out_frame"],
        }
        if start_frame is not None:
            placement["timeline_in_frame"] = row["in_frame"] - start_frame
            placement["timeline_out_frame"] = row["out_frame"] - start_frame
            if fps:
                placement["record_in_seconds"] = round((row["in_frame"] - start_frame) / fps, 3)
                placement["record_out_seconds"] = round((row["out_frame"] - start_frame) / fps, 3)
        if clip_uuid:
            if clip_uuid not in bundle_memo:
                bundle_memo[clip_uuid] = _clip_bundle(
                    conn, clip_uuid, None, None, include_curve_values=include_curve_values
                )
            placement["strata"] = bundle_memo[clip_uuid]
        else:
            unresolved.append(media_id)
        placements.append(placement)

    return {
        "success": True,
        "timeline_name": timeline_name,
        "timeline_version": timeline_version,
        "fps": fps,
        "fps_source": fps_source,
        "timeline_start_frame": start_frame,
        "placements": placements,
        "unresolved_media_ids": sorted(set(unresolved)),
        "note": (
            "record_in/out_frame are absolute snapshot frames (start-timecode-inclusive); "
            "record_start/end_frame filters use that same space. Bundles are whole-clip "
            "(clip time); usage snapshots record placement, not source offset — frame-exact "
            "source↔record mapping needs the live item"
            + (
                ""
                if start_frame is not None
                else "; this snapshot predates the v14 timebase columns, so timeline-relative "
                "frames/seconds are unavailable (re-archive to record them)"
            )
        ),
    }


# ── cut_candidates — the joint solver ────────────────────────────────────────
#
# Frame-level cut-point grammar, scored from whatever tracks exist:
#   cut on the blink · cut inside movement, not at its poles · don't cut
#   mid-word · don't bisect a breath · pauses are doors · land on the beat.
# Each feature contributes points AND a human-readable reason; missing
# tracks are reported, never silently treated as "no signal".

_CUT_WEIGHTS = {
    "mid_word": -3.0,
    "word_gap": 1.0,
    "in_pause": 2.0,
    "on_blink": 2.0,
    "bisects_breath": -1.5,
    "clears_breath": 0.75,
    "on_beat": 1.0,
    "in_motion_max": 0.75,
    "dead_still": -0.5,
}

_BLINK_TOLERANCE_FRAMES = 1.5
_BEAT_TOLERANCE_SECONDS = 0.05
_BREATH_CLEAR_SECONDS = 0.3
# Each frame is scored against every track. The default window is 17 frames.
MAX_CANDIDATE_FRAMES = 5000


def cut_candidates(
    project_root: str,
    clip_ref: Any,
    time_seconds: float,
    *,
    window_seconds: float = 0.35,
    fps: Optional[float] = None,
    limit: int = 7,
) -> Dict[str, Any]:
    """Rank candidate cut frames around an intended joint, with reasons.

    Scores every frame in ±window_seconds on the cut-point grammar using the
    clip's available strata. Returns ranked candidates; the top row is a
    recommendation to *look at*, not a decision — aim, never decide.
    """
    uuid_, err = _resolve(project_root, clip_ref)
    if err:
        return err
    conn = timeline_brain_db.connect(project_root)
    if fps is None:
        row = conn.execute("SELECT fps, duration_seconds FROM clips WHERE clip_uuid = ?", (uuid_,)).fetchone()
        fps = float(row["fps"]) if row and row["fps"] else 24.0
    if not isinstance(fps, (int, float)) or not math.isfinite(fps) or fps <= 0:
        return {"success": False, "error": f"fps must be a positive number, got {fps!r}"}
    fps = float(fps)
    frame_dur = 1.0 / fps
    frames = 2 * window_seconds * fps
    if not math.isfinite(time_seconds) or not frames <= MAX_CANDIDATE_FRAMES:
        return {
            "success": False,
            "error": (
                f"window_seconds {window_seconds} at {fps} fps is {frames:.0f} frames to score; "
                f"the limit is {MAX_CANDIDATE_FRAMES}. Both times must be finite numbers."
            ),
        }

    lo = max(0.0, time_seconds - window_seconds)
    hi = time_seconds + window_seconds
    fetch_lo, fetch_hi = lo - 2.0, hi + 2.0

    words = strata.read_words(conn, uuid_, start_seconds=fetch_lo, end_seconds=fetch_hi)
    pauses = strata.read_events(conn, uuid_, "pause", start_seconds=fetch_lo, end_seconds=fetch_hi)
    breaths = strata.read_events(conn, uuid_, "breath", start_seconds=fetch_lo, end_seconds=fetch_hi)
    blinks = strata.read_events(conn, uuid_, "blink", start_seconds=fetch_lo, end_seconds=fetch_hi)
    beats = strata.read_events(conn, uuid_, "beat", start_seconds=fetch_lo, end_seconds=fetch_hi)
    motion = strata.read_curve(conn, uuid_, "motion_energy")

    tracks_used = []
    tracks_missing = []
    for name, present in (
        ("transcript_words", bool(words)),
        ("pause", bool(pauses)),
        ("breath", bool(breaths)),
        ("blink", bool(blinks)),
        ("beat", bool(beats)),
        ("motion_energy", motion is not None),
    ):
        (tracks_used if present else tracks_missing).append(name)

    def score_frame(t: float) -> Tuple[float, List[str]]:
        score = 0.0
        reasons: List[str] = []

        if words:
            inside = next(
                (
                    w for w in words
                    if isinstance(w.get("start_seconds"), (int, float))
                    and isinstance(w.get("end_seconds"), (int, float))
                    and w["start_seconds"] <= t < w["end_seconds"]
                ),
                None,
            )
            if inside:
                score += _CUT_WEIGHTS["mid_word"]
                reasons.append(f"mid-word — bisects “{inside['word']}”")
            else:
                score += _CUT_WEIGHTS["word_gap"]
                reasons.append("between words")

        for pause in pauses:
            start = float(pause["time_seconds"])
            dur = float(pause.get("duration_seconds") or 0.0)
            if start <= t < start + dur:
                score += _CUT_WEIGHTS["in_pause"]
                reasons.append(f"inside a {dur:.2f}s pause")
                break

        for blink in blinks:
            if abs(t - float(blink["time_seconds"])) <= _BLINK_TOLERANCE_FRAMES * frame_dur:
                score += _CUT_WEIGHTS["on_blink"]
                reasons.append("lands on a blink")
                break

        for breath in breaths:
            b_start = float(breath["time_seconds"])
            b_end = b_start + float(breath.get("duration_seconds") or 0.25)
            if b_start <= t < b_end:
                score += _CUT_WEIGHTS["bisects_breath"]
                reasons.append("bisects a breath")
                break
            if 0.0 <= t - b_end <= _BREATH_CLEAR_SECONDS:
                score += _CUT_WEIGHTS["clears_breath"]
                reasons.append("clears the inhale")
                break

        for beat in beats:
            if abs(t - float(beat["time_seconds"])) <= _BEAT_TOLERANCE_SECONDS:
                score += _CUT_WEIGHTS["on_beat"]
                reasons.append("on the musical beat")
                break

        if motion is not None:
            v = strata.curve_value_at(motion, t)
            if v is not None:
                if v >= 0.2:
                    bonus = _CUT_WEIGHTS["in_motion_max"] * min(v, 1.0)
                    score += bonus
                    reasons.append(f"inside movement (energy {v:.2f})")
                elif v < 0.05:
                    score += _CUT_WEIGHTS["dead_still"]
                    reasons.append("dead stillness")

        return score, reasons

    candidates = []
    n_frames = int(round((hi - lo) / frame_dur)) + 1
    for i in range(n_frames):
        t = lo + i * frame_dur
        score, reasons = score_frame(t)
        candidates.append(
            {
                "time_seconds": round(t, 4),
                "frame_offset": int(round((t - time_seconds) * fps)),
                "score": round(score, 3),
                "reasons": reasons,
            }
        )
    candidates.sort(key=lambda c: (-c["score"], abs(c["frame_offset"])))

    return {
        "success": True,
        "clip_uuid": uuid_,
        "requested_time_seconds": time_seconds,
        "fps": fps,
        "window_seconds": window_seconds,
        "candidates": candidates[: max(1, limit)],
        "tracks_used": tracks_used,
        "tracks_missing": tracks_missing,
        "note": "ranked evidence, not a decision — the editor picks the frame",
    }


def _best_text_window(words: List[Dict[str, Any]], text: str) -> List[Dict[str, Any]]:
    """Narrow a take's words to the window best matching `text`."""
    target = [_norm_word(t) for t in text.split() if _norm_word(t)]
    if not target:
        return words
    tokens = [_norm_word(w["word"]) for w in words]
    n = len(target)
    if len(tokens) <= n:
        found = difflib.SequenceMatcher(a=target, b=tokens, autojunk=False).ratio() >= 0.4
        return words if found else []
    best_start, best_score = 0, -1.0
    # Slide a window of the target length (± slack) and score similarity.
    for start in range(0, len(tokens) - 1):
        window = tokens[start:start + n + max(2, n // 3)]
        score = difflib.SequenceMatcher(a=target, b=window, autojunk=False).ratio()
        if score > best_score:
            best_score, best_start = score, start
    if best_score < 0.4:
        return []
    end = min(len(words), best_start + n + max(2, n // 3))
    return words[best_start:end]
