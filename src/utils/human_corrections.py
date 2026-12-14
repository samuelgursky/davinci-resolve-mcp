"""Human corrections, and how they stay on top of everything automatic.

An editor corrects two things: single fields (`corrections.json`, mirrored into
`subjective_fields`) and whole transcripts (`transcript-corrections.json`,
mirrored into `transcript_corrections`). Analysis, backfills and repairs rewrite
the machine's values at any time; the functions here lay the human ones back on
top, last.

A shot correction belongs to a stretch of the clip, not to a shot number: a
re-analysis may number and cut shots differently. So the stretch is recorded
with the correction and used to find the shot again.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from src.utils import saved_paths

logger = logging.getLogger("resolve-mcp.human-corrections")

HUMAN_SOURCE = "human"
FIELD_FILE = "corrections.json"
TRANSCRIPT_FILE = "transcript-corrections.json"

#: Under `visual`: the machine value each human value replaced, so a report that
#: shows corrections can still be stored without them.
OVERLAY_KEY = "human_overlay"

Bounds = Tuple[float, float]


def _ma():
    from src.utils import media_analysis

    return media_analysis


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _read_object(path: str) -> Optional[Dict[str, Any]]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


# ── shots by time ────────────────────────────────────────────────────────────


def bounds_of(start: Any, end: Any) -> Optional[Bounds]:
    """(start, end) in seconds, or None unless both are real and in order."""
    if isinstance(start, bool) or isinstance(end, bool):
        return None
    if not isinstance(start, (int, float)) or not isinstance(end, (int, float)):
        return None
    # A NaN fails this comparison too.
    return (float(start), float(end)) if 0 <= start < end < float("inf") else None


def entry_bounds(entry: Any) -> Optional[Bounds]:
    if not isinstance(entry, dict):
        return None
    return bounds_of(entry.get("time_seconds_start"), entry.get("time_seconds_end"))


def best_match(wanted: Bounds, candidates: Sequence[Optional[Bounds]]) -> Optional[int]:
    """The candidate showing the same footage: at least half of either one is shared."""
    best: Optional[int] = None
    best_score = 0.0
    for position, bounds in enumerate(candidates):
        if bounds is None:
            continue
        shared = min(wanted[1], bounds[1]) - max(wanted[0], bounds[0])
        shorter = min(wanted[1] - wanted[0], bounds[1] - bounds[0])
        if shared <= 0 or shared < 0.5 * shorter:
            continue
        score = shared / (max(wanted[1], bounds[1]) - min(wanted[0], bounds[0]))
        if score > best_score:
            best, best_score = position, score
    return best


def _saved_time(entry: Dict[str, Any]) -> Optional[Bounds]:
    raw = entry.get("shot_time")
    return bounds_of(raw[0], raw[1]) if isinstance(raw, list) and len(raw) == 2 else None


def find_shot(shots: List[Any], entity: Any, entry: Dict[str, Any]) -> Optional[int]:
    """The position in `shots` a field correction belongs to, or None."""
    saved = _saved_time(entry)
    timed = [entry_bounds(s) for s in shots]
    if saved is not None and any(timed):
        return best_match(saved, timed)
    target = _ma()._find_shot_entry(shots, str(entity))
    return next((i for i, s in enumerate(shots) if s is target), None) if target is not None else None


# ── corrections.json ─────────────────────────────────────────────────────────


def current_fields(data: Any) -> List[Tuple[str, str, str, str, Dict[str, Any]]]:
    """(key, entity_type, entity, field_path, entry) for each human field, oldest first.

    Two shots a re-analysis joined into one can hold a correction each for the
    same field: the later one is applied last.
    """
    current = data.get("current") if isinstance(data, dict) else None
    out = []
    for key, entry in (current.items() if isinstance(current, dict) else ()):
        parts = str(key).split(":", 2)
        if isinstance(entry, dict) and entry.get("source") == HUMAN_SOURCE and len(parts) == 3 and parts[2]:
            out.append((str(key), parts[0], parts[1], parts[2], entry))
    return sorted(out, key=lambda item: str(item[4].get("timestamp") or ""))


def report_shots(report: Any) -> List[Any]:
    visual = report.get("visual") if isinstance(report, dict) else None
    shots = visual.get("shot_descriptions") if isinstance(visual, dict) else None
    return shots if isinstance(shots, list) else []


def pin_shot_times(clip_dir_path: Optional[str], shots: Iterable[Any]) -> None:
    """Record which stretch of the clip each shot correction means, where it is not yet known.

    `shots` must be the shots the corrections were made against, so this runs
    before a new analysis replaces them. Corrections saved by earlier versions
    name a shot number only.
    """
    path = os.path.join(clip_dir_path, FIELD_FILE) if clip_dir_path else ""
    data = _read_object(path) if path and os.path.isfile(path) else None
    if data is None:
        return
    shots = list(shots)
    pinned = False
    for _key, kind, entity, _field, entry in current_fields(data):
        if kind != "shot" or _saved_time(entry) is not None:
            continue
        position = find_shot(shots, entity, entry)
        bounds = entry_bounds(shots[position]) if position is not None else None
        if bounds is not None:
            entry["shot_time"] = list(bounds)
            pinned = True
    if pinned:
        try:
            _ma().write_json_atomically(path, data, indent=2, sort_keys=True, default=str)
        except OSError as exc:
            logger.warning("could not record shot times in %s: %s", path, exc)


def entry_key(data: Dict[str, Any], clip_dir_path: str, entity_type: str, entity: Any,
              field_path: str) -> Tuple[str, Optional[List[float]]]:
    """The key one field correction is kept under, and the shot's [start, end] if known.

    An entry already made for the same footage is found again whatever number
    the shot has now. One made for different footage under the same number is
    moved aside, so writing this one does not replace it.
    """
    key = f"{entity_type}:{entity}:{field_path}"
    if entity_type != "shot":
        return key, None
    shots = report_shots(_read_object(os.path.join(clip_dir_path, "analysis.json")))
    position = find_shot(shots, entity, {})
    bounds = entry_bounds(shots[position]) if position is not None else None
    if bounds is None:
        return key, None
    shown = [entry_bounds(s) for s in shots]
    for existing, kind, _entity, path, entry in reversed(current_fields(data)):
        saved = _saved_time(entry)
        if kind == "shot" and path == field_path and saved is not None and best_match(saved, shown) == position:
            return existing, list(bounds)
    other = data["current"].get(key)
    saved = _saved_time(other) if isinstance(other, dict) else None
    if saved is not None:
        data["current"][f"shot:@{saved[0]:g}-{saved[1]:g}:{field_path}"] = data["current"].pop(key)
    return key, list(bounds)


# ── overlay on a report, and taking it off again ─────────────────────────────


def lay_over(visual: Dict[str, Any], shot_position: Optional[int], field_path: str, value: Any) -> bool:
    """Put one human value into a visual block, keeping the machine value it covers."""
    ma = _ma()
    target = visual if shot_position is None else visual["shot_descriptions"][shot_position]
    parts = [p for p in field_path.split(".") if p]
    found, machine = ma._walk_get(target, parts)
    if not ma._walk_set(target, parts, value):
        return False
    covered = visual.setdefault(OVERLAY_KEY, {})
    key = f"{'clip' if shot_position is None else shot_position}:{field_path}"
    if key not in covered:
        covered[key] = {"machine": machine} if found else {"absent": True}
    return True


def machine_only(report: Dict[str, Any]) -> Dict[str, Any]:
    """The report as the machine wrote it: every laid-over human value taken off.

    Returns the report itself when it carries none.
    """
    visual = report.get("visual")
    if not isinstance(visual, dict) or OVERLAY_KEY not in visual:
        return report
    ma = _ma()
    visual = json.loads(json.dumps(visual, default=str))
    covered = visual.pop(OVERLAY_KEY)
    shots = visual.get("shot_descriptions") if isinstance(visual.get("shot_descriptions"), list) else []
    for key, was in (reversed(list(covered.items())) if isinstance(covered, dict) else ()):
        where, _, field_path = str(key).partition(":")
        target: Any = visual
        if where != "clip":
            target = shots[int(where)] if where.isdigit() and int(where) < len(shots) else None
        parts = [p for p in field_path.split(".") if p]
        if not isinstance(target, dict) or not parts or not isinstance(was, dict):
            continue
        if "machine" in was:
            ma._walk_set(target, parts, was["machine"])
            continue
        found, parent = ma._walk_get(target, parts[:-1])
        if found and isinstance(parent, dict):
            parent.pop(parts[-1], None)
    return {**report, "visual": visual}


# ── human rows when shots change ─────────────────────────────────────────────


def human_links(conn: sqlite3.Connection, shot_uuid: str) -> int:
    """Current human fields and human relationships that hang on one shot row."""
    return int(conn.execute(
        "SELECT (SELECT COUNT(*) FROM subjective_fields WHERE entity_type = 'shot' AND entity_uuid = ?1 "
        "        AND superseded_at IS NULL AND source = 'human')"
        "     + (SELECT COUNT(*) FROM shot_relationships WHERE (source_shot_uuid = ?1 OR target_shot_uuid = ?1) "
        "        AND superseded_at IS NULL AND source = 'human')", (shot_uuid,)).fetchone()[0])


def move_human_links(conn: sqlite3.Connection, old: str, new: str) -> None:
    """Hand a replaced shot's human fields and relationships to the shot that took its place."""
    now = _now()
    for row in conn.execute(
        "SELECT id, field_path FROM subjective_fields WHERE entity_type = 'shot' AND entity_uuid = ? "
        "AND superseded_at IS NULL AND source = 'human'", (old,)).fetchall():
        held = conn.execute(
            "SELECT id, source FROM subjective_fields WHERE entity_type = 'shot' AND entity_uuid = ? "
            "AND field_path = ? AND superseded_at IS NULL", (new, row["field_path"])).fetchall()
        if any(h["source"] == HUMAN_SOURCE for h in held):
            continue
        conn.executemany("UPDATE subjective_fields SET superseded_at = ? WHERE id = ?",
                         [(now, h["id"]) for h in held])
        conn.execute("UPDATE subjective_fields SET entity_uuid = ? WHERE id = ?", (new, row["id"]))
    for column, other in (("source_shot_uuid", "target_shot_uuid"), ("target_shot_uuid", "source_shot_uuid")):
        # A link between two shots that became one says nothing any more.
        conn.execute(
            f"UPDATE OR IGNORE shot_relationships SET {column} = ? "
            f"WHERE {column} = ? AND {other} != ? AND superseded_at IS NULL AND source = 'human'", (new, old, new))


# ── transcripts ──────────────────────────────────────────────────────────────


def current_transcript(conn: sqlite3.Connection, clip_uuid: str) -> Optional[List[Dict[str, Any]]]:
    """The editor's transcript for a clip, or None when there is none (an empty one is [])."""
    row = conn.execute(
        "SELECT segments_json FROM transcript_corrections WHERE clip_uuid = ? AND superseded_at IS NULL",
        (clip_uuid,)).fetchone()
    if row is None:
        return None
    return [s for s in json.loads(row["segments_json"]) if isinstance(s, dict)]


def record_transcript(conn: sqlite3.Connection, clip_uuid: str, segments: List[Dict[str, Any]],
                      *, author: Optional[str] = None, corrected_at: Optional[str] = None) -> None:
    """Make `segments` the clip's corrected transcript; earlier ones are kept as history."""
    clear_transcript(conn, clip_uuid)
    conn.execute(
        "INSERT INTO transcript_corrections (clip_uuid, segments_json, author, corrected_at) VALUES (?, ?, ?, ?)",
        (clip_uuid, json.dumps(segments, default=str), author, corrected_at or _now()))


def clear_transcript(conn: sqlite3.Connection, clip_uuid: str) -> None:
    """Go back to the machine transcript, at the editor's request."""
    conn.execute("UPDATE transcript_corrections SET superseded_at = ? WHERE clip_uuid = ? AND superseded_at IS NULL",
                 (_now(), clip_uuid))


def clip_folder(project_root: str, clip_dir: Any) -> Optional[str]:
    """The folder under this root's clips/ that a clip_dir (a name or a path) names."""
    name = os.path.basename(str(clip_dir or "").rstrip("/\\"))
    return saved_paths.clip_folder(project_root, name) if name else None


def import_transcript_file(conn: sqlite3.Connection, project_root: str, clip_uuid: str, clip_dir: Any) -> None:
    """Take in a correction file the database has not seen, or has an older copy of."""
    folder = clip_folder(project_root, clip_dir)
    path = os.path.join(folder, TRANSCRIPT_FILE) if folder else ""
    data = _read_object(path) if path and os.path.isfile(path) else None
    if data is None or not isinstance(data.get("segments"), list):
        return
    seen = conn.execute("SELECT MAX(corrected_at) FROM transcript_corrections WHERE clip_uuid = ?",
                        (clip_uuid,)).fetchone()[0]
    saved_at = str(data.get("updated_at") or "")
    if seen is None or saved_at > str(seen):
        record_transcript(conn, clip_uuid, [s for s in data["segments"] if isinstance(s, dict) and not s.get("deleted")],
                          corrected_at=saved_at or None)


def effective_transcript(conn: sqlite3.Connection, project_root: str, clip_uuid: str,
                         clip_dir: Any) -> Optional[List[Dict[str, Any]]]:
    """The editor's transcript from the database or its file, or None for the machine's."""
    import_transcript_file(conn, project_root, clip_uuid, clip_dir)
    return current_transcript(conn, clip_uuid)


def _time(item: Dict[str, Any], key: str) -> Optional[float]:
    value = item.get(f"{key}_seconds") if item.get(f"{key}_seconds") is not None else item.get(key)
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def write_transcript_rows(conn: sqlite3.Connection, clip_uuid: str, segments: List[Any]) -> Tuple[int, int]:
    """Replace a clip's transcript rows. Returns (segments, words) written.

    Segments may be report-shaped (start/end) or correction-shaped
    (start_seconds/end_seconds); words likewise.
    """
    from src.utils import strata

    conn.execute("DELETE FROM transcript_segments WHERE clip_uuid = ?", (clip_uuid,))
    conn.execute("DELETE FROM transcript_words WHERE clip_uuid = ?", (clip_uuid,))
    shaped: List[Dict[str, Any]] = []
    for index, seg in enumerate(s for s in segments if isinstance(s, dict)):
        start, end = _time(seg, "start"), _time(seg, "end")
        conn.execute(
            "INSERT INTO transcript_segments (clip_uuid, segment_index, start_seconds, end_seconds, text, speaker_id)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (clip_uuid, index, start, end, seg.get("text"), seg.get("speaker") or seg.get("speaker_id")))
        shaped.append({"start": start, "end": end, "words": [
            {"word": w.get("word", w.get("text")), "start": _time(w, "start"), "end": _time(w, "end"),
             **({"probability": w["probability"]} if "probability" in w else {})}
            for w in (seg.get("words") or []) if isinstance(w, dict)]})
    return len(shaped), strata.ingest_transcript_words(conn, clip_uuid, {"segments": shaped})
