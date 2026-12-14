"""DB-canonical clip-analysis store (C1 / Phase A of the analysis program).

The per-project SQLite DB (timeline_brain.sqlite, schema v9+) is the source of
truth for clip analysis. analysis.json on disk is a derived export written in
lockstep after every ingest. Shape is hybrid:

- ``analysis_reports.report_json`` — the canonical full payload per clip.
- Normalized tables for what downstream phases query: ``clips`` (identity +
  headline columns), ``clip_aliases`` (any stable id → clip_uuid), ``shots``,
  ``subjective_fields``/``field_changelog`` (per-field provenance),
  ``transcript_segments``, ``frames``, ``qc_observations``.

Export contract: export = report blob + current *human* subjective fields
overlaid. Machine values are already inside the blob because the blob is
rewritten on every ingest; human rows always win and survive re-analysis.

Reader contract: readers go DB-first and fall back to analysis.json when the
clip has no rows (reports written before v9, or job-linked report dirs that
live under another project root).

This module must not import media_analysis at module level (media_analysis
calls into here from the analysis write path) — helpers are imported lazily.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from typing import Any, Dict, List, Optional, Tuple

from src.utils import human_corrections, timeline_brain_db

logger = logging.getLogger("resolve-mcp.analysis-store")

# Source label for machine-derived subjective rows written at ingest time.
MACHINE_SOURCE = "vision_v0.2"
HUMAN_SOURCE = "human"

# Clip-level subjective groups inside report["visual"] that get flattened into
# subjective_fields rows. Structural/computed visual keys stay blob-only.
_SUBJECTIVE_CLIP_GROUPS = (
    "clip_summary",
    "clip_summary_oneliner",
    "editorial_classification",
    "content",
    "shot_and_style",
    "slate",
    "editing_notes",
)

# Shot keys that are structural (identity/geometry), not subjective fields.
_SHOT_STRUCTURAL_KEYS = {
    "shot_index",
    "shot_uuid",
    "time_seconds_start",
    "time_seconds_end",
    "frame_indices_used",
    "frame_indices",
    "qc_flags",
}


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _dumps(value: Any) -> str:
    return json.dumps(value, sort_keys=True, default=str)


def _ma():
    """Lazy import of media_analysis helpers (avoids a circular import)."""
    from src.utils import media_analysis

    return media_analysis


#: Kept shot rows are parked at (this - rowid) while a re-ingest re-indexes
#: them. Far below any index a report can carry, so a parked row never
#: collides with an incoming one.
_PARKED_SHOT_INDEX_BASE = -(2 ** 40)

_FREE_SHOT_INDEX = ("UPDATE shots SET shot_index = (SELECT MAX(0, MAX(shot_index)) + 1 FROM shots WHERE clip_uuid = ?) "
                    "WHERE shot_uuid = ?")


def _shot_index(entry: Dict[str, Any], position: int) -> int:
    """The entry's shot_index, or its 1-based position when absent or unreadable.

    Falling back to 0 for every unindexed entry collapsed them onto one row.
    """
    raw = entry.get("shot_index")
    if raw is not None and not isinstance(raw, bool):
        try:
            return int(raw)
        except (TypeError, ValueError):
            pass
    return position + 1


def shot_uuid_for(clip_uuid: str, start: Any, end: Any) -> str:
    """Stable shot id: clip + time region rounded to the nearest second.

    Survives small boundary jitter on re-analysis so corrections and timeline
    references keep pointing at the same shot.
    """
    try:
        start_r = int(round(float(start)))
    except (TypeError, ValueError):
        start_r = -1
    try:
        end_r = int(round(float(end)))
    except (TypeError, ValueError):
        end_r = -1
    return _ma().short_hash(f"shot:{clip_uuid}:{start_r}:{end_r}", 12)


def _millis(value: Any) -> int:
    try:
        return int(round(float(value) * 1000))
    except (TypeError, ValueError):
        return -1


def shot_uuids_for_entries(clip_uuid: str, entries: List[Any],
                           stored: Optional[Dict[str, Any]] = None) -> Tuple[List[Optional[str]], int]:
    """One uuid per entry (None for non-dicts), plus the number of collisions.

    `shot_uuid_for` rounds to whole seconds, so two distinct shots inside one
    second share a uuid and the second write replaced the first. The first
    entry keeps the rounded uuid (existing shots keep their ids); a later
    entry with different bounds that rounds to a taken uuid gets one derived
    from millisecond bounds instead. Entries with identical bounds still share
    a uuid: they are the same shot.

    `stored` is the clip's existing shot rows by uuid. An entry with the exact
    bounds of one keeps that row's uuid, whatever the order of the entries.
    """
    uuids: List[Optional[str]] = []
    taken: Dict[str, Tuple[int, int]] = {}
    collisions = 0
    known = {(_millis(row["time_seconds_start"]), _millis(row["time_seconds_end"])): str(uuid_)
             for uuid_, row in (stored or {}).items()}
    for entry in entries:
        if isinstance(entry, dict):
            bounds = (_millis(entry.get("time_seconds_start")), _millis(entry.get("time_seconds_end")))
            if -1 not in bounds and bounds in known:
                taken[known[bounds]] = bounds
    for entry in entries:
        if not isinstance(entry, dict):
            uuids.append(None)
            continue
        start, end = entry.get("time_seconds_start"), entry.get("time_seconds_end")
        base = shot_uuid_for(clip_uuid, start, end)
        bounds = (_millis(start), _millis(end))
        if bounds in known and taken.get(known[bounds]) == bounds:
            collisions += known[bounds] != base
            uuids.append(known[bounds])
            continue
        owner = taken.get(base)
        if owner is None or owner == bounds:
            taken.setdefault(base, bounds)
            uuids.append(base)
            continue
        collisions += 1
        uuid_ = _ma().short_hash(f"shot-ms:{clip_uuid}:{bounds[0]}:{bounds[1]}", 12)
        taken.setdefault(uuid_, bounds)
        uuids.append(uuid_)
    return uuids, collisions


def _flatten_fields(value: Any, prefix: str, out: Dict[str, Any]) -> None:
    """Flatten nested dicts to dot-path leaves; lists/scalars are leaves."""
    if isinstance(value, dict):
        for key, child in value.items():
            child_prefix = f"{prefix}.{key}" if prefix else str(key)
            _flatten_fields(child, child_prefix, out)
    else:
        if prefix:
            out[prefix] = value


def clip_subjective_fields(visual: Dict[str, Any]) -> Dict[str, Any]:
    """Flatten the clip-level subjective groups of a visual block."""
    out: Dict[str, Any] = {}
    if not isinstance(visual, dict):
        return out
    for group in _SUBJECTIVE_CLIP_GROUPS:
        if group in visual:
            _flatten_fields(visual.get(group), group, out)
    return out


def shot_subjective_fields(shot_entry: Dict[str, Any]) -> Dict[str, Any]:
    """Flatten a shot entry's subjective fields (everything non-structural)."""
    out: Dict[str, Any] = {}
    if not isinstance(shot_entry, dict):
        return out
    for key, value in shot_entry.items():
        if key in _SHOT_STRUCTURAL_KEYS:
            continue
        _flatten_fields(value, str(key), out)
    return out


# ── identity ──────────────────────────────────────────────────────────────────


def clip_identity(report: Dict[str, Any], *, clip_dir: Optional[str] = None) -> Tuple[str, List[Tuple[str, str]]]:
    """Return (clip_uuid, [(alias, kind), ...]) for a report.

    clip_uuid is the canonical rename-stable hash (normalized file_path basis);
    aliases cover legacy hashes, clip_id, media_id, raw/normalized file path,
    and the report folder's name + embedded hash.
    """
    ma = _ma()
    record = report.get("clip") if isinstance(report.get("clip"), dict) else {}
    hashes = ma.stable_clip_match_hashes(record)
    aliases: List[Tuple[str, str]] = []
    folder_hash = None
    folder_name = os.path.basename(str(clip_dir).rstrip("/\\")) if clip_dir else None
    if folder_name:
        folder_hash = ma.clip_directory_hash(folder_name)
    clip_uuid = hashes[0] if hashes else (folder_hash or ma.short_hash(folder_name or "clip", 12))
    for h in hashes:
        aliases.append((h, "hash"))
    if folder_hash:
        aliases.append((folder_hash, "hash"))
    if folder_name:
        aliases.append((folder_name, "clip_dir"))
    for key, kind in (("clip_id", "clip_id"), ("media_id", "media_id")):
        value = record.get(key)
        if value:
            aliases.append((str(value), kind))
    file_path = record.get("file_path")
    if file_path:
        aliases.append((ma.normalize_path(file_path), "file_path"))
        aliases.append((str(file_path), "file_path"))
    deduped: List[Tuple[str, str]] = []
    seen = set()
    for alias, kind in aliases:
        if alias and alias not in seen:
            seen.add(alias)
            deduped.append((alias, kind))
    return clip_uuid, deduped


def clip_candidates(conn: sqlite3.Connection, ref: Any) -> List[str]:
    """Every clip a reference (uuid, hash, clip_id, path, folder) may mean.

    The most exact reading that matches anything decides. A clip id can belong
    to several clips: a relinked clip keeps its id and gets a new file.
    """
    if not ref:
        return []
    candidate = str(ref)
    if conn.execute("SELECT 1 FROM clips WHERE clip_uuid = ?", (candidate,)).fetchone():
        return [candidate]
    # Folder names carry the hash as a suffix; absolute paths reduce to basename.
    base = os.path.basename(candidate.rstrip("/\\"))
    for probe in dict.fromkeys((candidate, base, _ma().clip_directory_hash(base) or "")):
        rows = conn.execute(
            "SELECT clip_uuid FROM clip_aliases WHERE alias = ? ORDER BY clip_uuid", (probe,)).fetchall() if probe else []
        if rows:
            return [str(row["clip_uuid"]) for row in rows]
    return []


def resolve_clip_uuid(conn: sqlite3.Connection, ref: Any) -> Optional[str]:
    """Resolve any clip reference (uuid, hash, clip_id, path, folder) to clip_uuid.

    None when nothing matches and when several clips do: see clip_not_found.
    """
    found = clip_candidates(conn, ref)
    return found[0] if len(found) == 1 else None


def clip_not_found(conn: sqlite3.Connection, ref: Any, otherwise: str) -> Dict[str, Any]:
    """The refusal for a reference resolve_clip_uuid returned None for.

    `otherwise` is the caller's own text for a reference that matches nothing.
    """
    found = clip_candidates(conn, ref)
    if len(found) < 2:
        return {"success": False, "error": otherwise}
    clips = []
    for clip_uuid in found:
        row = conn.execute("SELECT clip_dir, clip_name, file_path FROM clips WHERE clip_uuid = ?", (clip_uuid,)).fetchone()
        clips.append({"clip_uuid": clip_uuid, **(dict(row) if row else {})})
    return {
        "success": False,
        "code": "AMBIGUOUS_CLIP",
        "error": f"{str(ref)!r} names {len(found)} analyzed clips, so none was chosen. "
                 "Pass the clip_uuid or clip_dir of the one you mean.",
        "clips": clips,
    }


def resolve_clip_uuid_ingesting(
    project_root: str, conn: sqlite3.Connection, clip_ref: Any
) -> Optional[str]:
    """resolve_clip_uuid plus the pre-v9 fallback: when the DB has no rows
    for the ref, walk clips/*/analysis.json for a matching report and ingest
    it. Shared by deep_vision and the strata layers so a clip that resolves
    for one resolves for all."""
    found = clip_candidates(conn, clip_ref)
    if found:
        return found[0] if len(found) == 1 else None
    ma = _ma()
    clips_root = os.path.join(project_root, "clips")
    candidate = str(clip_ref or "").strip()
    if not candidate or not os.path.isdir(clips_root):
        return None
    wanted = {candidate, ma.normalize_path(candidate)}
    matches: List[Tuple[str, Dict[str, Any]]] = []
    for entry in sorted(os.listdir(clips_root)):
        report_path = os.path.join(clips_root, entry, "analysis.json")
        if not os.path.isfile(report_path):
            continue
        try:
            with open(report_path, "r", encoding="utf-8") as handle:
                report = json.load(handle)
        except (OSError, json.JSONDecodeError):
            continue
        clip_block = report.get("clip") if isinstance(report, dict) else None
        if not isinstance(clip_block, dict):
            clip_block = {}
        file_path = clip_block.get("file_path")
        if wanted & {
            entry,
            str(clip_block.get("clip_id") or ""),
            str(clip_block.get("media_id") or ""),
            ma.normalize_path(file_path) if file_path else "",
        }:
            matches.append((entry, report))
    for entry, report in matches:
        ingest_report(project_root, report, clip_dir=os.path.join(clips_root, entry))
    return resolve_clip_uuid(conn, clip_ref) or (
        resolve_clip_uuid(conn, ma.normalize_path(candidate)) if matches else None)


# ── ingest ────────────────────────────────────────────────────────────────────


def _duration_seconds(report: Dict[str, Any]) -> Optional[float]:
    for path in (
        ("clip_analysis_markers", "duration_seconds"),
        ("cut_analysis", "duration_seconds"),
    ):
        node: Any = report
        for key in path:
            node = node.get(key) if isinstance(node, dict) else None
        if isinstance(node, (int, float)):
            return float(node)
    technical = report.get("technical") if isinstance(report.get("technical"), dict) else {}
    fmt = technical.get("format") if isinstance(technical.get("format"), dict) else {}
    if isinstance(fmt.get("duration_seconds"), (int, float)):
        return float(fmt["duration_seconds"])
    return None


def _current_subjective(conn: sqlite3.Connection, entity_type: str, entity_uuid: str) -> Dict[str, sqlite3.Row]:
    rows = conn.execute(
        """
        SELECT * FROM subjective_fields
        WHERE entity_type = ? AND entity_uuid = ? AND superseded_at IS NULL
        """,
        (entity_type, entity_uuid),
    ).fetchall()
    return {str(r["field_path"]): r for r in rows}


def _write_subjective(
    conn: sqlite3.Connection,
    entity_type: str,
    entity_uuid: str,
    fields: Dict[str, Any],
    *,
    source: str,
    author: str,
    confidence: Optional[str] = None,
    reason: Optional[str] = None,
    overwrite_human: bool = False,
) -> Dict[str, int]:
    """Upsert current values for an entity. Machine writes never replace a
    current human row unless overwrite_human is set (explicit revert path)."""
    now = _now()
    current = _current_subjective(conn, entity_type, entity_uuid)
    written = 0
    skipped_human = 0
    for field_path, value in fields.items():
        value_json = _dumps(value)
        existing = current.get(field_path)
        if existing is not None:
            # Identical value → keep the existing row and its provenance. A
            # different source re-deriving the same value must not re-attribute
            # it (a deep pass would otherwise claim every unchanged field).
            # An editor agreeing with the machine is a correction like any other.
            confirms = source == HUMAN_SOURCE and str(existing["source"]) != HUMAN_SOURCE
            if str(existing["value_json"]) == value_json and not confirms:
                continue
            if (
                str(existing["source"]) == HUMAN_SOURCE
                and source != HUMAN_SOURCE
                and not overwrite_human
            ):
                skipped_human += 1
                continue
            conn.execute(
                "UPDATE subjective_fields SET superseded_at = ? WHERE id = ?",
                (now, existing["id"]),
            )
        conn.execute(
            """
            INSERT INTO subjective_fields
                (entity_type, entity_uuid, field_path, value_json, confidence,
                 source, author, timestamp)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (entity_type, entity_uuid, field_path, value_json, confidence, source, author, now),
        )
        conn.execute(
            """
            INSERT INTO field_changelog
                (entity_type, entity_uuid, field_path, previous_value_json,
                 new_value_json, previous_source, new_source, previous_author,
                 new_author, change_reason, timestamp)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entity_type,
                entity_uuid,
                field_path,
                existing["value_json"] if existing is not None else None,
                value_json,
                existing["source"] if existing is not None else None,
                source,
                existing["author"] if existing is not None else None,
                author,
                reason,
                now,
            ),
        )
        written += 1
    return {"written": written, "skipped_human": skipped_human}


def _fps_number(value: Any) -> Optional[float]:
    """Resolve reports rates as numbers or text ("23.976", "29.97 DF", "30000/1001")."""
    if isinstance(value, bool):
        return None
    text = str(value or "").strip().split(" ")[0]
    number = _ma()._fraction_to_float(text)
    return number if number and 0 < number < 100000 else None


def ingest_report(
    project_root: str,
    report: Dict[str, Any],
    *,
    clip_dir: Optional[str] = None,
    author: str = "system",
    source: str = MACHINE_SOURCE,
) -> Dict[str, Any]:
    """Write one analysis report into the DB (rows + canonical blob).

    Idempotent: re-ingesting the same report leaves identical state. Human
    subjective rows are never replaced by machine values, an editor's transcript
    is written over the machine's, and the stored report holds machine values only.
    """
    if not isinstance(report, dict):
        return {"success": False, "error": "report must be a dict"}
    shown = report
    report = human_corrections.machine_only(report)
    clip_uuid, aliases = clip_identity(report, clip_dir=clip_dir)
    record = report.get("clip") if isinstance(report.get("clip"), dict) else {}
    visual = report.get("visual") if isinstance(report.get("visual"), dict) else {}
    shot_entries = visual.get("shot_descriptions") if isinstance(visual.get("shot_descriptions"), list) else []
    motion = report.get("motion") if isinstance(report.get("motion"), dict) else {}
    cut_analysis = report.get("cut_analysis") if isinstance(report.get("cut_analysis"), dict) else {}
    transcription = report.get("transcription") if isinstance(report.get("transcription"), dict) else {}
    signature = report.get("analysis_signature") if isinstance(report.get("analysis_signature"), dict) else {}
    profile = report.get("analysis_profile") if isinstance(report.get("analysis_profile"), dict) else {}
    now = _now()

    with timeline_brain_db.transaction(project_root) as conn:
        existing = conn.execute(
            "SELECT created_at FROM clips WHERE clip_uuid = ?", (clip_uuid,)
        ).fetchone()
        created_at = str(existing["created_at"]) if existing else now
        # True upsert — never INSERT OR REPLACE: REPLACE deletes the existing
        # row first, and with PRAGMA foreign_keys=ON that cascade-deletes every
        # child table (events/curves/transcript_words/story_beats included),
        # wiping strata rows — human annotations among them — on every
        # re-ingest. The v13 strata tables are NOT rebuilt by ingest, so the
        # clips row must be updated in place.
        conn.execute(
            """
            INSERT INTO clips
                (clip_uuid, clip_dir, resolve_clip_id, media_id, clip_name,
                 file_path, bin_path, duration_seconds, fps, resolution,
                 media_type, summary, overall_motion_level, cut_count,
                 shot_count, analysis_version, depth, signature_hash,
                 analyzed_at, vision_status, vision_committed_at,
                 created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(clip_uuid) DO UPDATE SET
                clip_dir=excluded.clip_dir,
                resolve_clip_id=excluded.resolve_clip_id,
                media_id=excluded.media_id,
                clip_name=excluded.clip_name,
                file_path=excluded.file_path,
                bin_path=excluded.bin_path,
                duration_seconds=excluded.duration_seconds,
                fps=excluded.fps,
                resolution=excluded.resolution,
                media_type=excluded.media_type,
                summary=excluded.summary,
                overall_motion_level=excluded.overall_motion_level,
                cut_count=excluded.cut_count,
                shot_count=excluded.shot_count,
                analysis_version=excluded.analysis_version,
                depth=excluded.depth,
                signature_hash=excluded.signature_hash,
                analyzed_at=excluded.analyzed_at,
                vision_status=excluded.vision_status,
                vision_committed_at=excluded.vision_committed_at,
                updated_at=excluded.updated_at
            """,
            (
                clip_uuid,
                os.path.basename(str(clip_dir).rstrip("/\\")) if clip_dir else None,
                record.get("clip_id"),
                record.get("media_id"),
                record.get("clip_name"),
                record.get("file_path"),
                record.get("bin_path"),
                _duration_seconds(report),
                _fps_number(record.get("fps")),
                record.get("resolution"),
                record.get("media_type"),
                report.get("summary"),
                motion.get("overall_motion_level"),
                cut_analysis.get("cut_count") if isinstance(cut_analysis.get("cut_count"), int) else None,
                len(shot_entries),
                report.get("analysis_version"),
                profile.get("depth"),
                signature.get("signature_hash"),
                report.get("analyzed_at"),
                report.get("vision_status"),
                report.get("vision_committed_at"),
                created_at,
                now,
            ),
        )
        for alias, kind in aliases:
            conn.execute(
                "INSERT OR IGNORE INTO clip_aliases (alias, clip_uuid, kind) VALUES (?, ?, ?)",
                (alias, clip_uuid, kind),
            )
        conn.execute(
            """
            INSERT OR REPLACE INTO analysis_reports
                (clip_uuid, report_json, signature_hash, analyzed_at, written_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (clip_uuid, _dumps(report), signature.get("signature_hash"), report.get("analyzed_at"), now),
        )

        # Shots: update in place, never delete-and-rebuild. shot_relationships
        # cascades from shots on both ends, so the old DELETE-then-REPLACE wiped
        # every relationship — confirmed and human ones included — on each
        # commit_vision, deep-vision pass or re-analysis. Now only shots that
        # are not in this report are deleted (their relationships go with
        # them); every other shot row is updated and keeps its relationships.
        prior_shots = {
            str(r["shot_uuid"]): r
            for r in conn.execute("SELECT * FROM shots WHERE clip_uuid = ?", (clip_uuid,)).fetchall()
        }
        # Last chance to note which footage each saved shot correction means.
        human_corrections.pin_shot_times(
            human_corrections.clip_folder(project_root, clip_dir), [dict(r) for r in prior_shots.values()])
        entry_uuids, shot_uuid_collisions = shot_uuids_for_entries(clip_uuid, shot_entries, prior_shots)
        shot_plan: List[Tuple[Dict[str, Any], str, int]] = [
            (entry, str(entry_uuids[position]), _shot_index(entry, position))
            for position, entry in enumerate(shot_entries)
            if isinstance(entry, dict)
        ]
        # A report with no shot list (vision still pending, failed, or never
        # run) says nothing about shots: leave the stored ones alone rather than
        # retiring them all and cascading their relationships away.
        shots_untouched = not shot_plan
        incoming_uuids = {s_uuid for _, s_uuid, _ in shot_plan}
        relationships_lost = 0
        # Shots this report no longer lists but an editor corrected or linked.
        replaced_human = [
            u for u in prior_shots
            if not shots_untouched and u not in incoming_uuids and human_corrections.human_links(conn, u)
        ]

        def _retire_shot(shot_uuid: str) -> None:
            nonlocal relationships_lost
            relationships_lost += int(conn.execute(
                "SELECT COUNT(*) FROM shot_relationships "
                "WHERE (source_shot_uuid = ? OR target_shot_uuid = ?) AND superseded_at IS NULL",
                (shot_uuid, shot_uuid),
            ).fetchone()[0])
            conn.execute("DELETE FROM shots WHERE shot_uuid = ?", (shot_uuid,))

        if not shots_untouched:
            for u in prior_shots:
                if u not in incoming_uuids and u not in replaced_human:
                    _retire_shot(u)
            # Kept shots may change shot_index. Park every remaining row far
            # below any real index (rowid keeps them distinct) so the
            # UNIQUE(clip_uuid, shot_index) constraint cannot trip mid-update.
            conn.execute(
                "UPDATE shots SET shot_index = ? - rowid WHERE clip_uuid = ?",
                (_PARKED_SHOT_INDEX_BASE, clip_uuid),
            )
        frame_to_shot: Dict[int, str] = {}
        subj_written = 0
        subj_skipped_human = 0
        for entry, s_uuid, shot_index in shot_plan:
            start = entry.get("time_seconds_start")
            end = entry.get("time_seconds_end")
            prior = prior_shots.get(s_uuid)
            # Two entries sharing a shot_index: the later one wins, as the old
            # INSERT OR REPLACE did. Only a different shot is removed, and one an
            # editor worked on gets a free index instead.
            for row in conn.execute(
                "SELECT shot_uuid FROM shots WHERE clip_uuid = ? AND shot_index = ? AND shot_uuid != ?",
                (clip_uuid, shot_index, s_uuid),
            ).fetchall():
                if human_corrections.human_links(conn, str(row["shot_uuid"])):
                    conn.execute(_FREE_SHOT_INDEX, (clip_uuid, str(row["shot_uuid"])))
                else:
                    _retire_shot(str(row["shot_uuid"]))
            frame_indices = entry.get("frame_indices_used") or entry.get("frame_indices") or []
            if not isinstance(frame_indices, list):
                frame_indices = []
            extra = {
                k: v
                for k, v in entry.items()
                if k not in _SHOT_STRUCTURAL_KEYS and k != "description"
            }
            conn.execute(
                """
                INSERT INTO shots
                    (shot_uuid, clip_uuid, shot_index, time_seconds_start,
                     time_seconds_end, description, qc_flags_json,
                     frame_indices_json, extra_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(shot_uuid) DO UPDATE SET
                    clip_uuid=excluded.clip_uuid,
                    shot_index=excluded.shot_index,
                    time_seconds_start=excluded.time_seconds_start,
                    time_seconds_end=excluded.time_seconds_end,
                    description=excluded.description,
                    qc_flags_json=excluded.qc_flags_json,
                    frame_indices_json=excluded.frame_indices_json,
                    extra_json=excluded.extra_json,
                    updated_at=excluded.updated_at
                """,
                (
                    s_uuid,
                    clip_uuid,
                    shot_index,
                    start if isinstance(start, (int, float)) else None,
                    end if isinstance(end, (int, float)) else None,
                    entry.get("description"),
                    _dumps(entry.get("qc_flags") or []),
                    _dumps(frame_indices),
                    _dumps(extra) if extra else None,
                    str(prior["created_at"]) if prior else now,
                    now,
                ),
            )
            for raw in frame_indices:
                try:
                    frame_to_shot[int(raw)] = s_uuid
                except (TypeError, ValueError):
                    continue
            stats = _write_subjective(
                conn, "shot", s_uuid, shot_subjective_fields(entry),
                source=source, author=author,
            )
            subj_written += stats["written"]
            subj_skipped_human += stats["skipped_human"]

        # The editor's work moves to the shot that now shows the same footage. A
        # shot whose footage no new shot covers was left out of the answer, not
        # replaced, so it stays.
        shots_kept_for_human = 0
        for u in replaced_human:
            before = human_corrections.entry_bounds(dict(prior_shots[u]))
            found = human_corrections.best_match(
                before, [human_corrections.entry_bounds(entry) for entry, _, _ in shot_plan]) if before else None
            if found is not None:
                human_corrections.move_human_links(conn, u, shot_plan[found][1])
                _retire_shot(u)
                continue
            shots_kept_for_human += 1
            conn.execute(_FREE_SHOT_INDEX, (clip_uuid, u))

        if shots_untouched and prior_shots:
            conn.execute("UPDATE clips SET shot_count = ? WHERE clip_uuid = ?",
                         (len(prior_shots), clip_uuid))
        final_uuids = {
            str(r["shot_uuid"])
            for r in conn.execute("SELECT shot_uuid FROM shots WHERE clip_uuid = ?", (clip_uuid,))
        }
        shots_kept = len(final_uuids & set(prior_shots))
        shots_added = len(final_uuids - set(prior_shots))

        stats = _write_subjective(
            conn, "clip", clip_uuid, clip_subjective_fields(visual),
            source=source, author=author,
        )
        subj_written += stats["written"]
        subj_skipped_human += stats["skipped_human"]

        # Transcript: the editor's, when there is one, instead of the machine's.
        corrected = human_corrections.effective_transcript(conn, project_root, clip_uuid, clip_dir)
        if corrected is not None:
            words_written = human_corrections.write_transcript_rows(conn, clip_uuid, corrected)[1]
        else:
            conn.execute("DELETE FROM transcript_segments WHERE clip_uuid = ?", (clip_uuid,))
            segments = transcription.get("segments") if isinstance(transcription.get("segments"), list) else []
            for idx, seg in enumerate(segments):
                if not isinstance(seg, dict):
                    continue
                conn.execute(
                    """
                    INSERT OR REPLACE INTO transcript_segments
                        (clip_uuid, segment_index, start_seconds, end_seconds, text, speaker_id)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        clip_uuid,
                        idx,
                        seg.get("start") if isinstance(seg.get("start"), (int, float)) else None,
                        seg.get("end") if isinstance(seg.get("end"), (int, float)) else None,
                        seg.get("text"),
                        seg.get("speaker") or seg.get("speaker_id"),
                    ),
                )

            # Word-level timestamps (v13): promote segments[*].words to rows so
            # word-boundary queries never have to parse the report blob.
            from src.utils import strata as _strata

            words_written = _strata.ingest_transcript_words(conn, clip_uuid, transcription)

        # Sampled frames. Shot mapping uses frame_indices_used when present,
        # with a time-containment fallback (some commit paths don't record
        # which frame indices fed which shot).
        shot_intervals: List[Tuple[float, float, str]] = []
        for entry, uuid_ in zip(shot_entries, entry_uuids):
            if not isinstance(entry, dict):
                continue
            s, e = entry.get("time_seconds_start"), entry.get("time_seconds_end")
            if isinstance(s, (int, float)) and isinstance(e, (int, float)):
                shot_intervals.append((float(s), float(e), str(uuid_)))

        def _shot_for_time(t: Any) -> Optional[str]:
            if not isinstance(t, (int, float)):
                return None
            for s, e, uuid_ in shot_intervals:
                if s <= float(t) < e:
                    return uuid_
            return None

        conn.execute("DELETE FROM frames WHERE clip_uuid = ?", (clip_uuid,))
        keyframes = motion.get("analysis_keyframes") if isinstance(motion.get("analysis_keyframes"), list) else []
        for kf in keyframes:
            if not isinstance(kf, dict):
                continue
            try:
                frame_index = int(kf.get("index"))
            except (TypeError, ValueError):
                continue
            conn.execute(
                """
                INSERT OR REPLACE INTO frames
                    (clip_uuid, shot_uuid, frame_index, time_seconds, frame_path,
                     selection_reason, motion_peak)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clip_uuid,
                    frame_to_shot.get(frame_index) or _shot_for_time(kf.get("time_seconds")),
                    frame_index,
                    kf.get("time_seconds") if isinstance(kf.get("time_seconds"), (int, float)) else None,
                    kf.get("frame_path") or kf.get("path"),
                    kf.get("selection_reason"),
                    1 if kf.get("motion_peak") else 0,
                ),
            )

        # QC observations: machine rows rebuild; human-resolved rows persist.
        conn.execute(
            "DELETE FROM qc_observations WHERE clip_uuid = ? AND resolved = 0 AND source != ?",
            (clip_uuid, HUMAN_SOURCE),
        )
        resolved_keys = {
            (str(r["observation_type"]), str(r["message"]))
            for r in conn.execute(
                "SELECT observation_type, message FROM qc_observations WHERE clip_uuid = ? AND resolved = 1",
                (clip_uuid,),
            ).fetchall()
        }
        qc = visual.get("qc") if isinstance(visual.get("qc"), dict) else {}

        def _insert_qc(obs_type: str, severity: str, message: Any, related: Any = None, confidence: Any = None) -> None:
            msg = str(message or "").strip()
            if not msg or (obs_type, msg) in resolved_keys:
                return
            conn.execute(
                """
                INSERT INTO qc_observations
                    (clip_uuid, observation_type, severity, message,
                     related_shot_indices_json, confidence, source, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clip_uuid,
                    obs_type,
                    severity,
                    msg,
                    _dumps(related) if related else None,
                    str(confidence) if confidence else None,
                    source,
                    now,
                ),
            )

        for warning in qc.get("warnings") or []:
            _insert_qc("warning", "warn", warning)
        for obs in qc.get("continuity_observations") or []:
            if isinstance(obs, dict):
                _insert_qc(
                    str(obs.get("kind") or "continuity"),
                    "info",
                    obs.get("observation"),
                    related=obs.get("shot_indices"),
                    confidence=obs.get("confidence"),
                )
        for gap in qc.get("coverage_gaps") or []:
            _insert_qc("coverage_gap", "info", gap)

        # A report written before covered values were recorded may show a human
        # value as if it were the machine's: clear_human_field has to know.
        mixed = human_corrections.OVERLAY_KEY not in (shown.get("visual") or {}) and any(
            _blob_value(report, row) == (True, _loads(row["value_json"]))
            for row in _human_rows(conn, clip_uuid))
        conn.execute("UPDATE analysis_reports SET machine_only = ? WHERE clip_uuid = ?", (0 if mixed else 1, clip_uuid))

    corrections_imported = _ingest_corrections_sidecar(project_root, clip_dir, clip_uuid)
    return {
        "success": True,
        "clip_uuid": clip_uuid,
        "shot_count": len(shot_entries),
        "shots_kept": shots_kept,
        "shots_added": shots_added,
        "shots_retired": len(set(prior_shots) - final_uuids),
        "relationships_lost": relationships_lost,
        "shots_kept_for_human": shots_kept_for_human,
        "transcript_corrected": corrected is not None,
        "corrections_imported": corrections_imported,
        "shots_untouched": shots_untouched,
        "shot_uuid_collisions": shot_uuid_collisions,
        "subjective_fields_written": subj_written,
        "subjective_fields_preserved_human": subj_skipped_human,
        "transcript_words_written": words_written,
    }


# ── export / readers ─────────────────────────────────────────────────────────


def _loads(text: Any) -> Any:
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None


def _human_rows(conn: sqlite3.Connection, clip_uuid: str) -> List[sqlite3.Row]:
    """Current human fields of a clip and its shots, with the shot's index and bounds."""
    return conn.execute(
        """
        SELECT f.entity_type, f.entity_uuid, f.field_path, f.value_json, s.shot_index
        FROM subjective_fields f LEFT JOIN shots s ON f.entity_type = 'shot' AND s.shot_uuid = f.entity_uuid
        WHERE f.superseded_at IS NULL AND f.source = ?
          AND ((f.entity_type = 'clip' AND f.entity_uuid = ?) OR s.clip_uuid = ?)
        """,
        (HUMAN_SOURCE, clip_uuid, clip_uuid),
    ).fetchall()


def _blob_shot(report: Dict[str, Any], shot_index: Any) -> Optional[int]:
    """The position of a stored shot in a report's shot list."""
    for position, entry in enumerate(human_corrections.report_shots(report)):
        if isinstance(entry, dict) and _shot_index(entry, position) == shot_index:
            return position
    return None


def _blob_target(report: Dict[str, Any], row: Any) -> Optional[Dict[str, Any]]:
    visual = report.get("visual")
    if not isinstance(visual, dict) or str(row["entity_type"]) == "clip":
        return visual if isinstance(visual, dict) else None
    position = _blob_shot(report, row["shot_index"])
    return visual["shot_descriptions"][position] if position is not None else None


def _blob_value(report: Dict[str, Any], row: Any) -> Tuple[bool, Any]:
    """(found, value) a report holds for one corrected field."""
    return _ma()._walk_get(_blob_target(report, row), [p for p in str(row["field_path"]).split(".") if p])


def _overlay_human_fields(conn: sqlite3.Connection, clip_uuid: str, report: Dict[str, Any]) -> int:
    """Apply current human subjective rows onto a report dict. Returns count."""
    visual = report.get("visual")
    if not isinstance(visual, dict):
        return 0
    applied = 0
    for row in _human_rows(conn, clip_uuid):
        position = None
        if str(row["entity_type"]) != "clip":
            position = _blob_shot(report, row["shot_index"])
            if position is None:
                continue
        applied += human_corrections.lay_over(visual, position, str(row["field_path"]), _loads(row["value_json"]))
    return applied


# Every key a writer stamps when it changes a report. The newest of them is the
# report's revision: analysis sets analyzed_at, a vision commit sets
# vision_committed_at, deep vision and the pending sweep set theirs.
REVISION_KEYS = ("analyzed_at", "vision_committed_at", "deep_shots_committed_at", "vision_expired_at")


def report_revision(report: Any) -> Optional[float]:
    """The newest change timestamp a report carries, as epoch seconds (None if none)."""
    if not isinstance(report, dict):
        return None
    stamps = [_ma()._timestamp_from_analyzed_at(report.get(key)) for key in REVISION_KEYS]
    stamps = [s for s in stamps if s is not None]
    return max(stamps) if stamps else None


def _sidecar_path(project_root: str, clip_dir: Any) -> Optional[str]:
    if not clip_dir:
        return None
    name = os.path.basename(str(clip_dir).rstrip("/\\"))
    return os.path.join(project_root, "clips", name, "analysis.json") if name else None


def _iso(epoch: Optional[float]) -> Optional[str]:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch)) if epoch is not None else None


def _newer_sidecar(project_root: str, clip_dir: Any, db_report: Dict[str, Any]) -> Optional[Tuple[Dict[str, Any], Dict[str, Any]]]:
    """The clip's analysis.json if it is strictly newer than the DB row, with a divergence note.

    The DB is written first and the sidecar second, and a failed DB write is
    reported but not fatal, so a sidecar newer than its row means the row is
    stale. Equal or older sidecars (the normal case) leave the DB in charge.
    """
    path = _sidecar_path(project_root, clip_dir)
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as handle:
            sidecar = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(sidecar, dict):
        return None
    db_rev, side_rev = report_revision(db_report), report_revision(sidecar)
    if side_rev is None or (db_rev is not None and side_rev <= db_rev):
        return None
    return sidecar, {
        "served": "sidecar",
        "reason": "analysis.json is newer than the database row, so a database write after "
                  "the last analysis or vision commit probably failed. Run "
                  "media_analysis(action='db_ingest') to bring the database up to date.",
        "database_revision": _iso(db_rev),
        "sidecar_revision": _iso(side_rev),
        "sidecar_path": path,
    }


def export_report(project_root: str, clip_ref: Any) -> Optional[Dict[str, Any]]:
    """Return the canonical report (blob + human overlay) or None if absent.

    If the clip's analysis.json is newer than its DB row, the sidecar is served
    instead (still with the human overlay) and `_store_divergence` says so.
    """
    try:
        conn = timeline_brain_db.connect(project_root)
        clip_uuid = resolve_clip_uuid(conn, clip_ref)
        if not clip_uuid:
            return None
        row = conn.execute(
            "SELECT r.report_json, c.clip_dir FROM analysis_reports r "
            "LEFT JOIN clips c ON c.clip_uuid = r.clip_uuid WHERE r.clip_uuid = ?",
            (clip_uuid,),
        ).fetchone()
        if not row:
            return None
        report = json.loads(row["report_json"])
        if not isinstance(report, dict):
            return None
        newer = _newer_sidecar(project_root, row["clip_dir"], report)
        if newer is not None:
            report, divergence = newer
            report["_store_divergence"] = divergence
        _overlay_human_fields(conn, clip_uuid, report)
        return report
    except (sqlite3.Error, ValueError, OSError) as exc:
        logger.debug("export_report fell back to JSON for %r: %s", clip_ref, exc)
        return None


def load_db_report(
    project_root: str,
    *,
    clip_dir: Optional[str] = None,
    clip_id: Optional[str] = None,
    clip_uuid: Optional[str] = None,
    file_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """DB-first reader used by panel/MCP readers. None means: fall back to JSON."""
    for ref in (clip_uuid, clip_id, clip_dir, file_path):
        if not ref:
            continue
        report = export_report(project_root, ref)
        if report is not None:
            return report
    return None


def export_report_file(project_root: str, clip_ref: Any, path: str) -> Optional[str]:
    """Write the derived analysis.json export for a clip. Returns the path."""
    report = export_report(project_root, clip_ref)
    if report is None:
        return None
    _ma()._write_json(path, report)
    return path


def human_shot_fields(conn: sqlite3.Connection, shot_uuid: Any) -> Dict[str, Any]:
    """Current human corrections for one shot: {field_path: value}."""
    out: Dict[str, Any] = {}
    for row in conn.execute(
        "SELECT field_path, value_json FROM subjective_fields WHERE entity_type = 'shot' "
        "AND entity_uuid = ? AND superseded_at IS NULL AND source = 'human'",
        (str(shot_uuid),),
    ).fetchall():
        try:
            out[str(row["field_path"])] = json.loads(row["value_json"])
        except (TypeError, ValueError):
            continue
    return out


def effective_shot_fields(conn: sqlite3.Connection, shot_row: Dict[str, Any],
                          groups: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """A shot's machine field groups with current human corrections laid on top.

    `groups` is the shot's extra_json (deep-vision groups such as `editorial`).
    A human row at `editorial.select_potential` replaces that value; one at
    `description` replaces the shot description. Returns (fields, human), where
    `fields` holds the groups plus `description`, and `human` is what was applied.
    Planners read through this so an editor's correction changes the next plan.
    """
    human = human_shot_fields(conn, shot_row.get("shot_uuid"))
    fields: Dict[str, Any] = json.loads(json.dumps(groups or {}, default=str))
    fields["description"] = shot_row.get("description")
    for path, value in human.items():
        parts = [p for p in path.split(".") if p]
        if not parts:
            continue
        node = fields
        for part in parts[:-1]:
            if not isinstance(node.get(part), dict):
                node[part] = {}
            node = node[part]
        node[parts[-1]] = value
    return fields, human


def replace_transcript(project_root: str, clip_refs: List[Any], segments: List[Dict[str, Any]],
                       *, source: str, clear_correction: bool = False) -> Dict[str, Any]:
    """Rewrite a clip's transcript_segments and transcript_words in one transaction.

    The rows the tighten planners read. Segments may be report-shaped
    (start/end) or panel-shaped (start_seconds/end_seconds); words likewise.
    Existing words are replaced, so deleting a segment removes its words too.
    `source="human"` stores an editor's transcript, which every later analysis,
    backfill and repair leaves in place. A machine transcript does not replace
    it unless `clear_correction` says the editor asked to go back.
    """
    with timeline_brain_db.transaction(project_root) as conn:
        clip_uuid = next((u for u in (resolve_clip_uuid(conn, ref) for ref in clip_refs if ref) if u), None)
        if not clip_uuid:
            return clip_not_found(conn, next((r for r in clip_refs if r), None), f"clip not found in DB: {clip_refs!r}")
        segments = [s for s in segments if isinstance(s, dict)]
        if source == HUMAN_SOURCE:
            human_corrections.record_transcript(conn, clip_uuid, segments)
        elif clear_correction:
            human_corrections.clear_transcript(conn, clip_uuid)
        corrected = human_corrections.current_transcript(conn, clip_uuid)
        segments_written, words_written = human_corrections.write_transcript_rows(
            conn, clip_uuid, segments if corrected is None else corrected)
    return {"success": True, "clip_uuid": clip_uuid, "source": source,
            "segments_written": segments_written, "words_written": words_written,
            **({"correction_kept": True} if corrected is not None and source != HUMAN_SOURCE else {})}


def store_divergence(project_root: str) -> List[Dict[str, Any]]:
    """Clips whose analysis.json is newer than their DB row (a DB write failed)."""
    out: List[Dict[str, Any]] = []
    if not os.path.isfile(timeline_brain_db.db_path_for_project(project_root)):
        return out  # nothing stored yet, and connecting would create it
    try:
        conn = timeline_brain_db.connect(project_root)
        rows = conn.execute(
            "SELECT r.clip_uuid, r.report_json, c.clip_dir, c.clip_name FROM analysis_reports r "
            "LEFT JOIN clips c ON c.clip_uuid = r.clip_uuid"
        ).fetchall()
    except (sqlite3.Error, OSError) as exc:
        logger.debug("store_divergence could not read the DB under %s: %s", project_root, exc)
        return out
    for row in rows:
        try:
            report = json.loads(row["report_json"])
        except (TypeError, ValueError):
            continue
        newer = _newer_sidecar(project_root, row["clip_dir"], report if isinstance(report, dict) else {})
        if newer is not None:
            out.append({"clip_uuid": row["clip_uuid"], "clip_dir": row["clip_dir"],
                        "clip_name": row["clip_name"], **newer[1]})
    return out


def list_clip_rows(project_root: str) -> List[Dict[str, Any]]:
    """Headline clip rows for list endpoints (no blobs)."""
    conn = timeline_brain_db.connect(project_root)
    rows = conn.execute("SELECT * FROM clips ORDER BY clip_name COLLATE NOCASE").fetchall()
    return [dict(r) for r in rows]


def db_status(project_root: str) -> Dict[str, Any]:
    """Counts + schema version for the analysis store of a project."""
    try:
        conn = timeline_brain_db.connect(project_root)
        version = timeline_brain_db._read_schema_version(conn)
        counts = {}
        for table in (
            "clips",
            "analysis_reports",
            "shots",
            "subjective_fields",
            "transcript_segments",
            "frames",
            "qc_observations",
        ):
            counts[table] = int(conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"])
        human = conn.execute(
            "SELECT COUNT(*) AS n FROM subjective_fields WHERE source = ? AND superseded_at IS NULL",
            (HUMAN_SOURCE,),
        ).fetchone()
        return {
            "success": True,
            "project_root": project_root,
            "db_path": timeline_brain_db.db_path_for_project(project_root),
            "schema_version": version,
            "canonical": version >= 9,
            "counts": counts,
            "current_human_fields": int(human["n"]),
        }
    except (sqlite3.Error, OSError) as exc:
        return {"success": False, "error": f"{type(exc).__name__}: {exc}"}


# ── corrections (row level) ──────────────────────────────────────────────────


def record_human_correction(
    project_root: str,
    *,
    clip_ref: Any,
    entity_type: str,
    entity_uuid: Any,
    field_path: str,
    value: Any,
    author: str = "unknown",
    reason: Optional[str] = None,
    confidence: Optional[str] = None,
) -> Dict[str, Any]:
    """Row-level human correction: supersede current value, append changelog.

    `entity_uuid` accepts a shot_uuid OR a shot_index (resolved against the
    clip's shots), matching the sidecar contract.
    """
    with timeline_brain_db.transaction(project_root) as conn:
        clip_uuid = resolve_clip_uuid(conn, clip_ref)
        if not clip_uuid:
            return clip_not_found(conn, clip_ref, f"clip not found in DB: {clip_ref}")
        target_uuid = clip_uuid
        if entity_type == "shot":
            candidate = str(entity_uuid)
            row = conn.execute(
                "SELECT shot_uuid FROM shots WHERE clip_uuid = ? AND shot_uuid = ?",
                (clip_uuid, candidate),
            ).fetchone()
            if row is None:
                try:
                    row = conn.execute(
                        "SELECT shot_uuid FROM shots WHERE clip_uuid = ? AND shot_index = ?",
                        (clip_uuid, int(candidate)),
                    ).fetchone()
                except (TypeError, ValueError):
                    row = None
            if row is None:
                return {"success": False, "error": f"shot not found in DB: {entity_uuid}"}
            target_uuid = str(row["shot_uuid"])
        stats = _write_subjective(
            conn,
            entity_type,
            target_uuid,
            {field_path: value},
            source=HUMAN_SOURCE,
            author=author,
            confidence=confidence,
            reason=reason,
            overwrite_human=True,
        )
    return {
        "success": True,
        "clip_uuid": clip_uuid,
        "entity_type": entity_type,
        "entity_uuid": target_uuid,
        "field_path": field_path,
        "written": stats["written"],
    }


def clear_human_field(
    project_root: str,
    *,
    clip_ref: Any,
    entity_type: str,
    entity_uuid: Any,
    field_path: str,
    author: str = "unknown",
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    """Revert a field to machine-derived: supersede the current human row.

    The machine's value comes back as the current row, so planners and searches
    that read rows see it again too.
    """
    now = _now()
    with timeline_brain_db.transaction(project_root) as conn:
        clip_uuid = resolve_clip_uuid(conn, clip_ref)
        if not clip_uuid:
            return clip_not_found(conn, clip_ref, f"clip not found in DB: {clip_ref}")
        target_uuid = clip_uuid
        if entity_type == "shot":
            candidate = str(entity_uuid)
            row = conn.execute(
                "SELECT shot_uuid FROM shots WHERE clip_uuid = ? AND shot_uuid = ?",
                (clip_uuid, candidate),
            ).fetchone()
            if row is None:
                try:
                    row = conn.execute(
                        "SELECT shot_uuid FROM shots WHERE clip_uuid = ? AND shot_index = ?",
                        (clip_uuid, int(candidate)),
                    ).fetchone()
                except (TypeError, ValueError):
                    row = None
            if row is None:
                return {"success": False, "error": f"shot not found in DB: {entity_uuid}"}
            target_uuid = str(row["shot_uuid"])
        existing = conn.execute(
            """
            SELECT * FROM subjective_fields
            WHERE entity_type = ? AND entity_uuid = ? AND field_path = ?
              AND superseded_at IS NULL AND source = ?
            """,
            (entity_type, target_uuid, field_path, HUMAN_SOURCE),
        ).fetchone()
        if existing is None:
            return {"success": True, "cleared": 0, "note": "no current human row"}
        conn.execute(
            "UPDATE subjective_fields SET superseded_at = ? WHERE id = ?",
            (now, existing["id"]),
        )
        conn.execute(
            """
            INSERT INTO field_changelog
                (entity_type, entity_uuid, field_path, previous_value_json,
                 new_value_json, previous_source, new_source, previous_author,
                 new_author, change_reason, timestamp)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entity_type,
                target_uuid,
                field_path,
                existing["value_json"],
                _dumps(None),
                existing["source"],
                "machine_revert",
                existing["author"],
                author,
                reason or "reverted to machine-derived",
                now,
            ),
        )
        known = _restore_machine_value(conn, clip_uuid, existing)
    return {"success": True, "cleared": 1, "clip_uuid": clip_uuid, "entity_uuid": target_uuid,
            **({} if known else {"note": "The machine's own value for this field is not on record; "
                                         "analyze the clip's vision again to get one."})}


def _restore_machine_value(conn: sqlite3.Connection, clip_uuid: str, human: sqlite3.Row) -> bool:
    """Make the machine's value for a cleared field current again. False when it is unknown."""
    stored = conn.execute("SELECT report_json, machine_only FROM analysis_reports WHERE clip_uuid = ?",
                          (clip_uuid,)).fetchone()
    report = _loads(stored["report_json"]) if stored else None
    if not isinstance(report, dict):
        return False
    shot = conn.execute("SELECT shot_index FROM shots WHERE shot_uuid = ?", (human["entity_uuid"],)).fetchone()
    row = {"entity_type": human["entity_type"], "field_path": human["field_path"],
           "shot_index": shot["shot_index"] if shot else None}
    last = conn.execute(
        "SELECT value_json, source, author, confidence FROM subjective_fields WHERE entity_type = ? "
        "AND entity_uuid = ? AND field_path = ? AND source != ? ORDER BY id DESC LIMIT 1",
        (human["entity_type"], human["entity_uuid"], human["field_path"], HUMAN_SOURCE)).fetchone()
    found, value = _blob_value(report, row)
    if found and not stored["machine_only"] and value == _loads(human["value_json"]):
        # An older report: this is the editor's value, saved over the machine's.
        target = _blob_target(report, row)
        parts = [p for p in str(human["field_path"]).split(".") if p]
        if last is not None:
            value = _loads(last["value_json"])
            _ma()._walk_set(target, parts, value)
        else:
            found = False
            _ma()._walk_get(target, parts[:-1])[1].pop(parts[-1], None)
        conn.execute("UPDATE analysis_reports SET report_json = ? WHERE clip_uuid = ?", (_dumps(report), clip_uuid))
    if not found:
        return False
    conn.execute(
        "INSERT INTO subjective_fields (entity_type, entity_uuid, field_path, value_json, confidence, source, "
        "author, timestamp) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (human["entity_type"], human["entity_uuid"], human["field_path"], _dumps(value),
         last["confidence"] if last else None, last["source"] if last else MACHINE_SOURCE,
         last["author"] if last else "system", _now()))
    return True


def _ingest_corrections_sidecar(project_root: str, clip_dir: Any, clip_uuid: str) -> int:
    """Import human rows the database lacks, or holds an older copy of, from corrections.json."""
    folder = human_corrections.clip_folder(project_root, clip_dir)
    path = os.path.join(folder, human_corrections.FIELD_FILE) if folder else ""
    if not path or not os.path.isfile(path):
        return 0
    fields = human_corrections.current_fields(human_corrections._read_object(path))
    conn = timeline_brain_db.connect(project_root)
    shots = [dict(r) for r in conn.execute(
        "SELECT * FROM shots WHERE clip_uuid = ? ORDER BY shot_index", (clip_uuid,)).fetchall()]
    imported = 0
    for _key, entity_type, entity, field_path, entry in fields:
        target = clip_uuid
        if entity_type == "shot":
            position = human_corrections.find_shot(shots, entity, entry)
            if position is None:
                continue
            target = str(shots[position]["shot_uuid"])
        elif entity_type != "clip":
            continue
        held = conn.execute(
            "SELECT timestamp FROM subjective_fields WHERE entity_type = ? AND entity_uuid = ? AND field_path = ? "
            "AND source = ? AND superseded_at IS NULL", (entity_type, target, field_path, HUMAN_SOURCE)).fetchone()
        if held is not None and str(entry.get("timestamp") or "") <= str(held["timestamp"]):
            continue
        result = record_human_correction(
            project_root,
            clip_ref=clip_uuid,
            entity_type=entity_type,
            entity_uuid=target,
            field_path=field_path,
            value=entry.get("value"),
            author=str(entry.get("author") or "unknown"),
            reason="imported from corrections.json",
            confidence=entry.get("confidence"),
        )
        if result.get("success") and result.get("written"):
            imported += 1
    return imported


def _newer_stored_report(project_root: str, clip_dir: str, report: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The stored report for this folder's clip, when it is a later revision than the file."""
    row = timeline_brain_db.connect(project_root).execute(
        "SELECT report_json FROM analysis_reports WHERE clip_uuid = ?",
        (clip_identity(report, clip_dir=clip_dir)[0],)).fetchone()
    stored = _loads(row["report_json"]) if row else None
    in_store, in_file = report_revision(stored), report_revision(report)
    return stored if in_store is not None and (in_file is None or in_file < in_store) else None


def ingest_project(project_root: str) -> Dict[str, Any]:
    """Walk clips/ and ingest every analysis.json + corrections.json sidecar.

    The migration entry point for projects analyzed before v9. Idempotent. A
    file older than its database row does not replace it (`kept_newer`); the
    clip's corrections are still taken in.
    """
    ma = _ma()
    root = ma.normalize_path(project_root)
    clips_root = os.path.join(root, "clips")
    ingested: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []
    kept_newer: List[str] = []
    corrections_imported = 0
    if os.path.isdir(clips_root):
        for entry in sorted(os.listdir(clips_root)):
            clip_dir_path = os.path.join(clips_root, entry)
            report_path = os.path.join(clip_dir_path, "analysis.json")
            if not os.path.isfile(report_path):
                continue
            try:
                with open(report_path, "r", encoding="utf-8") as handle:
                    report = json.load(handle)
            except (OSError, json.JSONDecodeError) as exc:
                errors.append({"clip_dir": entry, "error": f"{type(exc).__name__}: {exc}"})
                continue
            try:
                stored = _newer_stored_report(root, clip_dir_path, report) if isinstance(report, dict) else None
                if stored is not None:
                    kept_newer.append(entry)
                    report = stored
                result = ingest_report(root, report, clip_dir=clip_dir_path)
            except (sqlite3.Error, ValueError) as exc:
                errors.append({"clip_dir": entry, "error": f"{type(exc).__name__}: {exc}"})
                continue
            if result.get("success"):
                corrections_imported += int(result.get("corrections_imported") or 0)
                ingested.append({"clip_dir": entry, "clip_uuid": result["clip_uuid"]})
            else:
                errors.append({"clip_dir": entry, "error": result.get("error")})
    return {
        "success": not errors,
        "project_root": root,
        "ingested_count": len(ingested),
        "ingested": ingested,
        "corrections_imported": corrections_imported,
        "kept_newer": kept_newer,
        "errors": errors,
        "status": db_status(root),
    }
