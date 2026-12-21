"""Timeline versioning + version-on-mutate hook (C6).

Mechanics:

1. **archive_current_timeline** — duplicate the current working timeline, move the
   duplicate into the `Archive` bin (created on first use), record the row in
   `timeline_versions`. The *original* keeps its name; the *duplicate* gets a
   `_archived_v0N` suffix. (We don't rename the working timeline because Resolve
   loses playhead + UI state on rename, which is hostile to interactive work.)
2. **ensure_versioned_before_mutation** — called by the destructive-op hook in
   `src/server.py`. Idempotent within an `analysis_run_id`: if this run already
   archived the current timeline, no-op. Otherwise, archive it.
3. **list_timeline_versions** — version chain for a timeline name.
4. **rollback_to_version** — restore an archived version back to the working pool
   under the original name. Archives the current working state first (rollback
   itself is a versioned op).

The Resolve API surface used here is intentionally narrow:
`Project.GetCurrentTimeline`, `Project.SetCurrentTimeline`, `MediaPool.GetRootFolder`,
`MediaPool.AddSubFolder`, `MediaPool.SetCurrentFolder`, `MediaPool.MoveClips`,
`Timeline.DuplicateTimeline`, `Timeline.GetName`, `Timeline.GetUniqueId`,
`MediaPool.ExportTimeline` (for `.drt` retention export). All of these are
documented stable scripting calls.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
import tempfile
import time
import uuid

from collections import Counter
from src.utils.resolve_probe import has_method
from typing import Any, Dict, List, Optional, Tuple

from src.utils.frame_math import parse_frame_rate
from src.utils import actor_identity, timeline_brain_db, timeline_identity
from src.utils.timeline_archive_check import drt_problem, live_item_counts
from .output_paths import OutputPathRefused, export_through, write_atomically
from .project_cleanup import save_project_if_safe
from .resolve_writes import set_current_timeline, describe_switch_failure

logger = logging.getLogger("resolve-mcp.timeline-versioning")

ARCHIVE_BIN_NAME = "Archive"
ARCHIVED_SUFFIX_PATTERN = re.compile(r"^(?P<base>.+?)(?:_archived_v(?P<v>\d{2,}))?$")


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def new_analysis_run_id() -> str:
    """Generate a fresh analysis_run_id. Callers should pass one if they have it."""
    return f"run_{uuid.uuid4().hex[:12]}"


# ── Bin helpers ──────────────────────────────────────────────────────────────


def _find_subfolder_by_name(folder: Any, name: str) -> Optional[Any]:
    for sub in (folder.GetSubFolderList() or []):
        try:
            if sub.GetName() == name:
                return sub
        except Exception:
            continue
    return None


def _ensure_archive_bin(media_pool: Any) -> Any:
    """Return the Archive folder under the media pool root, creating if missing."""
    root = media_pool.GetRootFolder()
    if root is None:
        raise RuntimeError("Cannot resolve media pool root folder")
    existing = _find_subfolder_by_name(root, ARCHIVE_BIN_NAME)
    if existing is not None:
        return existing
    created = media_pool.AddSubFolder(root, ARCHIVE_BIN_NAME)
    if created is None:
        raise RuntimeError(f"Failed to create '{ARCHIVE_BIN_NAME}' bin")
    return created


def _archive_bin_path(media_pool: Any) -> str:
    """Human-readable path to the Archive bin (for the DB record)."""
    return f"Master/{ARCHIVE_BIN_NAME}"


# ── Timeline lookup ──────────────────────────────────────────────────────────


def _list_all_timelines(project: Any) -> List[Any]:
    count = project.GetTimelineCount()
    if count is None:
        return []
    out = []
    for i in range(1, int(count) + 1):
        tl = project.GetTimelineByIndex(i)
        if tl is not None:
            out.append(tl)
    return out


# ── Public API ───────────────────────────────────────────────────────────────


def archive_current_timeline(
    *,
    resolve: Any,
    project: Any,
    project_root: str,
    reason: Optional[str] = None,
    analysis_run_id: Optional[str] = None,
    timeline: Any = None,
    initiator: Optional[str] = None,
    auto_save: bool = False,
) -> Dict[str, Any]:
    """Duplicate the current timeline and move the duplicate to the Archive bin.

    `timeline` defaults to the current timeline. Returns a dict with the new
    version number and the archived timeline's name + DB row id.
    """
    tl = timeline if timeline is not None else project.GetCurrentTimeline()
    if tl is None:
        return {"success": False, "error": "No current timeline"}

    media_pool = project.GetMediaPool()
    if media_pool is None:
        return {"success": False, "error": "Cannot access media pool"}

    working_name = tl.GetName()
    conn = timeline_brain_db.connect(project_root)

    next_version = (timeline_brain_db.latest_version(conn, working_name) or 0) + 1
    # The brain DB is not the only writer of archive names: other sessions,
    # machines, or a crash between DuplicateTimeline and the version INSERT can
    # leave `<name>_archived_vNN` timelines the DB has never heard of. A name
    # collision makes DuplicateTimeline fail AND raises a blocking modal dialog
    # in the Resolve UI, so bump past every suffix that exists in the project.
    for existing_tl in _list_all_timelines(project):
        try:
            m = ARCHIVED_SUFFIX_PATTERN.match(existing_tl.GetName())
        except Exception:
            continue
        if m and m.group("base") == working_name and m.group("v"):
            next_version = max(next_version, int(m.group("v")) + 1)
    archived_name = f"{working_name}_archived_v{next_version:02d}"

    # Resolve duplication must happen on the live timeline; pin current folder
    # to Archive bin first so the duplicate lands there directly.
    # The caller's current bin is restored afterwards: the destructive action
    # that runs next may import media (timeline.film_stems_return does), and
    # ImportMedia lands in the CURRENT bin, i.e. the Archive bin if left there.
    try:
        prior_folder = media_pool.GetCurrentFolder()
    except Exception:
        prior_folder = None
    archive_bin = _ensure_archive_bin(media_pool)
    if not media_pool.SetCurrentFolder(archive_bin):
        return {"success": False, "error": "Failed to set Archive as current bin"}

    try:
        dup = tl.DuplicateTimeline(archived_name)
    finally:
        if prior_folder is not None:
            try:
                if not media_pool.SetCurrentFolder(prior_folder):
                    logger.warning("could not restore the current bin after archiving")
            except Exception as exc:
                logger.warning("could not restore the current bin after archiving: %s", exc)
    if dup is None:
        return {"success": False, "error": f"DuplicateTimeline('{archived_name}') failed"}

    # DuplicateTimeline drops the duplicate in the *current* folder (Archive),
    # but it also switches Resolve's current timeline to the duplicate. Restore
    # the working timeline as the active one so downstream mutation hits it.
    # A discarded False here sends every subsequent mutation into the ARCHIVE
    # copy while the caller believes it is editing the working timeline, so the
    # archive fails loudly instead.
    switched, switch_detail = set_current_timeline(project, tl)
    if not switched:
        return {"success": False,
                "error": describe_switch_failure(
                    switch_detail, "returning to the working timeline after archiving"),
                "archived_timeline_name": archived_name,
                "switch": switch_detail}

    # Timebase snapshot — timeline_clip_usage stores ABSOLUTE record frames
    # (GetStart() includes the start-timecode offset), so readers need the
    # timeline's fps and start frame to recover timeline-relative time.
    timeline_fps: Optional[float] = None
    timeline_start_frame: Optional[int] = None
    try:
        timeline_fps = parse_frame_rate(tl.GetSetting("timelineFrameRate"))
    except Exception:
        pass
    try:
        timeline_start_frame = int(tl.GetStartFrame())
    except Exception:
        pass

    timeline_id = timeline_identity.timeline_id(tl)
    with timeline_brain_db.transaction(project_root) as txn:
        # Another server may have taken this number since it was read. The copy
        # exists either way, so it is recorded under the next free one.
        next_version = max(next_version, (timeline_brain_db.latest_version(txn, working_name) or 0) + 1)
        cursor = txn.execute(
            """
            INSERT INTO timeline_versions(
                timeline_name, version, created_at, analysis_run_id,
                archived_timeline_name, archived_bin_path, reason, initiator, actor,
                fps, start_frame, timeline_id, archived_timeline_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                working_name,
                next_version,
                _now_iso(),
                analysis_run_id,
                archived_name,
                _archive_bin_path(media_pool),
                reason,
                initiator,
                actor_identity.actor_string(),
                timeline_fps,
                timeline_start_frame,
                timeline_id,
                timeline_identity.timeline_id(dup),
            ),
        )
        row_id = cursor.lastrowid

    # Structural snapshot — record every clip on the working timeline so a diff
    # between v04 and v05 answers "which clips changed?" not just "how did the
    # metric move?". This is the substrate the brain reads to learn what its
    # edits actually did.
    snapshot_count = 0
    try:
        snapshot_count = _snapshot_timeline_clip_usage(
            project_root=project_root,
            timeline=tl,
            timeline_name=working_name,
            timeline_version=next_version,
            analysis_run_id=analysis_run_id,
        )
    except Exception as exc:
        logger.warning(
            "structural snapshot failed for '%s' v%d (non-fatal): %s",
            working_name, next_version, exc,
        )

    # Thumbnail capture — visually identifies a version in the History view
    # without having to switch into Resolve. Cheap (Resolve's already
    # generating thumbnails), and the visual diff is the most-loved UX.
    thumbnail_path: Optional[str] = None
    try:
        thumbnail_path = _capture_version_thumbnail(
            project_root=project_root,
            timeline=tl,
            timeline_name=working_name,
            timeline_version=next_version,
            row_id=row_id,
        )
        if thumbnail_path:
            with timeline_brain_db.transaction(project_root) as txn:
                txn.execute(
                    "UPDATE timeline_versions SET thumbnail_path = ? WHERE id = ?",
                    (thumbnail_path, row_id),
                )
    except Exception as exc:
        logger.warning("thumbnail capture failed for v%d (non-fatal): %s", next_version, exc)

    saved = False
    if auto_save:
        try:
            result = save_project_if_safe(resolve.GetProjectManager())
            saved = result["saved"]
            if not saved:
                logger.warning("auto-save after archive did not save (non-fatal): %s", result["reason"])
        except Exception as exc:
            logger.warning("auto-save after archive failed (non-fatal): %s", exc)

    logger.info(
        "Archived timeline '%s' as '%s' (v%d, run=%s, snapshot=%d clips, saved=%s, reason=%s)",
        working_name, archived_name, next_version, analysis_run_id, snapshot_count, saved, reason,
    )

    return {
        "success": True,
        "timeline_name": working_name,
        "archived_timeline_name": archived_name,
        "version": next_version,
        "archive_bin": ARCHIVE_BIN_NAME,
        "row_id": row_id,
        "analysis_run_id": analysis_run_id,
        "snapshot_clip_count": snapshot_count,
        "project_saved": saved,
    }


# ── Structural snapshot ──────────────────────────────────────────────────────


def _resolve_media_pool_item_id(item: Any) -> Optional[str]:
    """Best-effort extraction of the media-pool source ID from a timeline item.

    Resolve exposes `GetMediaPoolItem()` on most timeline-item handles; fall
    back to GetUniqueId() if the source isn't reachable (e.g. compound clip).
    """
    try:
        mpi = item.GetMediaPoolItem()
        if has_method(mpi, "GetUniqueId"):
            source_id = mpi.GetUniqueId()
            if source_id:
                return str(source_id)
    except Exception:
        pass
    return timeline_identity.timeline_id(item)


def _source_frame(item: Any, method: str) -> Optional[int]:
    """One of Resolve's own source-frame readers, or None where it does not answer.

    GetLeftOffset is no stand-in: it counts a sound item in timeline frames, and
    two snapshots read differently would look like a slip.
    """
    if not has_method(item, method):
        return None
    try:
        return int(getattr(item, method)())
    except Exception:
        return None


def capture_timeline_clip_usage(timeline: Any) -> List[Dict[str, Any]]:
    """Walk every track/item on a LIVE timeline into structural-usage rows
    (no DB writes). Shared by the version snapshot writer and the cross-name
    live diff."""
    rows: List[Dict[str, Any]] = []
    for tt in ("video", "audio", "subtitle"):
        try:
            count = timeline.GetTrackCount(tt)
        except Exception:
            continue
        if not count:
            continue
        for ti in range(1, int(count) + 1):
            try:
                items = timeline.GetItemListInTrack(tt, ti) or []
            except Exception:
                continue
            for item in items:
                mpi_id = _resolve_media_pool_item_id(item)
                if not mpi_id:
                    continue
                try:
                    in_frame = int(item.GetStart())
                    out_frame = int(item.GetEnd())
                except Exception:
                    continue
                rows.append({
                    "media_pool_item_id": mpi_id,
                    "track_type": tt,
                    "track_index": ti,
                    "in_frame": in_frame,
                    "out_frame": out_frame,
                    "source_in": _source_frame(item, "GetSourceStartFrame"),
                    "source_out": _source_frame(item, "GetSourceEndFrame"),
                })
    return rows


def _snapshot_timeline_clip_usage(
    *,
    project_root: str,
    timeline: Any,
    timeline_name: str,
    timeline_version: int,
    analysis_run_id: Optional[str],
) -> int:
    """Walk every track/item on the timeline and INSERT a row per clip.

    Returns the number of rows written. Safe to call repeatedly for the same
    (timeline, version) — version is part of the row, not unique, so diffs
    between two versions are a SQL JOIN on media_pool_item_id.
    """
    observed_at = _now_iso()
    rows = [
        (
            usage["media_pool_item_id"], timeline_name, timeline_version,
            usage["track_type"], usage["track_index"],
            usage["in_frame"], usage["out_frame"], usage["source_in"], usage["source_out"],
            analysis_run_id, observed_at,
        )
        for usage in capture_timeline_clip_usage(timeline)
    ]

    if not rows:
        return 0

    with timeline_brain_db.transaction(project_root) as txn:
        txn.executemany(
            """
            INSERT INTO timeline_clip_usage(
                media_pool_item_id, timeline_name, timeline_version,
                track_type, track_index, in_frame, out_frame, source_in, source_out,
                analysis_run_id_at_placement, observed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
    return len(rows)


def diff_versions(
    *,
    project_root: str,
    timeline_name: str,
    from_version: int,
    to_version: int,
) -> Dict[str, Any]:
    """Compare two structural snapshots — which clips were added, removed, moved?

    Returns what `compare_usage_snapshots` does, or {success: False, error}
    when one of the versions does not exist.
    """
    conn = timeline_brain_db.connect(project_root)
    source_ids = {row["version"]: row["timeline_id"] for row in conn.execute(
        "SELECT version, timeline_id FROM timeline_versions WHERE timeline_name = ? AND version IN (?, ?)",
        (timeline_name, from_version, to_version))}
    for version in (from_version, to_version):
        if version not in source_ids:
            return {"success": False, "from_version": from_version, "to_version": to_version,
                    "error": f"No version v{version} for '{timeline_name}'"}

    def _snapshot(version: int) -> List[Dict[str, Any]]:
        rows = conn.execute(
            """
            SELECT media_pool_item_id, track_type, track_index, in_frame, out_frame, source_in, source_out
            FROM timeline_clip_usage
            WHERE timeline_name = ? AND timeline_version = ?
            ORDER BY track_type, track_index, in_frame
            """,
            (timeline_name, version),
        ).fetchall()
        return [dict(r) for r in rows]

    before = _snapshot(from_version)
    after = _snapshot(to_version)
    out = {
        "from_version": from_version,
        "to_version": to_version,
        **compare_usage_snapshots(before, after),
    }
    if None not in source_ids.values() and len(set(source_ids.values())) > 1:
        out["warning"] = (f"These versions were taken from two different timelines named '{timeline_name}', "
                          "so this is not the history of one timeline.")
    return out


def compare_usage_snapshots(
    before: List[Dict[str, Any]], after: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """added/removed/moved/trimmed/slipped between two structural-usage snapshots.

    Position key: (media id, track type, track index, in_frame). Same key in
    both snapshots = same placement; a differing out_frame on that same key is
    a *trim*. A placement that went away and a new one of the same media and
    track type are a *move*, paired one to one; any further use is only *added*.
    The same placement and length showing another part of the file is a *slip*.
    `source_map` is "unknown" when a row holds no source frames, as snapshots
    from before they were recorded do: a slip among those goes unseen.
    """
    def _key(row: Dict[str, Any]) -> Tuple[str, str, int, int]:
        return (row["media_pool_item_id"], row["track_type"], row["track_index"], row["in_frame"])

    before_by_key = {_key(r): r for r in before}
    after_by_key = {_key(r): r for r in after}
    before_keys = set(before_by_key)
    after_keys = set(after_by_key)

    added = [r for r in after if _key(r) not in before_keys]
    removed = [r for r in before if _key(r) not in after_keys]

    # Trimmed: same placement key in both, but the out_frame differs.
    trimmed: List[Dict[str, Any]] = []
    for key in before_keys & after_keys:
        if before_by_key[key]["out_frame"] != after_by_key[key]["out_frame"]:
            row = dict(after_by_key[key])
            row["out_frame_before"] = before_by_key[key]["out_frame"]
            trimmed.append(row)

    slipped: List[Dict[str, Any]] = []
    for row in after:
        old = before_by_key.get(_key(row))
        if old is None or old["out_frame"] != row["out_frame"]:
            continue
        sources = old.get("source_in"), row.get("source_in")
        if None not in sources and sources[0] != sources[1]:
            slipped.append({**row, "source_in_before": sources[0], "source_out_before": old.get("source_out")})
    known = all(row.get("source_in") is not None for row in (*before, *after))

    # Moved: one placement gone and one new for the same media, so it shows up
    # in both `added` and `removed` above.
    gone = Counter((r["media_pool_item_id"], r["track_type"]) for r in removed)
    moved: List[Dict[str, Any]] = []
    for r in added:
        source = (r["media_pool_item_id"], r["track_type"])
        if gone[source]:
            gone[source] -= 1
            moved.append(r)

    return {
        "added": added,
        "removed": removed,
        "moved": moved,
        "trimmed": trimmed,
        "slipped": slipped,
        "source_map": "known" if known else "unknown",
        "summary": {
            "added": len(added),
            "removed": len(removed),
            "moved": len(moved),
            "trimmed": len(trimmed),
            "slipped": len(slipped),
            "before_clip_count": len(before),
            "after_clip_count": len(after),
        },
    }


def diff_timelines(
    *,
    project: Any,
    from_timeline: str,
    to_timeline: str,
) -> Dict[str, Any]:
    """Structural diff between two LIVE timelines by name (read-only).

    Unlike diff_versions this needs no archived snapshots and works across
    timeline NAMES — built for edit-engine variants (tighten/selects produce
    new-name timelines that have no shared version chain with their source).
    For moved/trimmed to mean anything the timelines should share source
    clips; for unrelated timelines everything reports as added/removed.
    """
    entries = timeline_identity.list_timelines(project)
    from_tl = timeline_identity.find_by_name(entries, from_timeline)
    to_tl = timeline_identity.find_by_name(entries, to_timeline)
    if from_tl.problem or to_tl.problem:
        return {"success": False, "error": from_tl.problem or to_tl.problem}
    before = capture_timeline_clip_usage(from_tl.timeline)
    after = capture_timeline_clip_usage(to_tl.timeline)
    return {
        "success": True,
        "from_timeline": from_timeline,
        "to_timeline": to_timeline,
        **compare_usage_snapshots(before, after),
    }


def ensure_versioned_before_mutation(
    *,
    resolve: Any,
    project: Any,
    project_root: str,
    analysis_run_id: str,
    reason: Optional[str] = None,
    initiator: Optional[str] = None,
    auto_save: bool = False,
    archives_after: int = 0,
) -> Dict[str, Any]:
    """Idempotent guard called before any destructive timeline op.

    If this `analysis_run_id` has not yet archived the current timeline, archive
    it. If it has, no-op. Returns a dict with `archived: bool` and the version
    info if an archive happened. `archives_after` is the last version row that is
    too old to count (see `analysis_runs.archives_count_after`).
    """
    tl = project.GetCurrentTimeline()
    if tl is None:
        return {"archived": False, "skipped_reason": "no_current_timeline"}

    working_name = tl.GetName()
    # A current timeline that is itself an archive copy means an earlier
    # archive left Resolve on the copy (a failed switch-back). Archiving and
    # then editing it would put the edit on the archive while reporting a new
    # version, so say so instead.
    m = ARCHIVED_SUFFIX_PATTERN.match(working_name or "")
    if m and m.group("v"):
        return {
            "archived": False,
            "skipped_reason": "current_is_archive_copy",
            "error": (
                f"the current timeline '{working_name}' is an archive copy; switch to "
                f"the working timeline '{m.group('base')}' before editing"
            ),
        }
    conn = timeline_brain_db.connect(project_root)
    if timeline_brain_db.run_archived_for_run(
            conn, working_name, analysis_run_id,
            timeline_id=timeline_identity.timeline_id(tl), after_row=archives_after):
        return {"archived": False, "skipped_reason": "already_archived_for_run"}

    result = archive_current_timeline(
        resolve=resolve,
        project=project,
        project_root=project_root,
        reason=reason or f"version-on-mutate ({analysis_run_id})",
        analysis_run_id=analysis_run_id,
        timeline=tl,
        initiator=initiator,
        auto_save=auto_save,
    )
    # `archived` must follow the archive's own outcome. It used to be True
    # whatever happened, so a failed DuplicateTimeline let strict actions run
    # unarchived and reported a version that did not exist.
    archived = bool(result.get("success"))
    out = {**result, "archived": archived}
    if not archived:
        out["skipped_reason"] = "archive_failed"
    return out


def list_timeline_versions(
    *,
    project_root: str,
    timeline_name: str,
) -> List[Dict[str, Any]]:
    """Version chain for `timeline_name`, oldest first."""
    conn = timeline_brain_db.connect(project_root)
    rows = conn.execute(
        """
        SELECT id, timeline_name, version, created_at, analysis_run_id,
               archived_timeline_name, archived_bin_path, drt_export_path, reason,
               timeline_id, archived_timeline_id
        FROM timeline_versions
        WHERE timeline_name = ?
        ORDER BY version ASC
        """,
        (timeline_name,),
    ).fetchall()
    return [dict(r) for r in rows]


def rollback_to_version(
    *,
    resolve: Any,
    project: Any,
    project_root: str,
    timeline_name: str,
    version: int,
    analysis_run_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Restore `timeline_name` to an archived `version`.

    Steps:
    1. Look the version and its archive up, before anything is added to the
       chain: archiving first could itself create the version asked for.
    2. Archive the current working state (rollback is itself a versioned op).
    3. Duplicate the archived timeline (re-imported from its `.drt` if it was
       retention-collapsed) as `<timeline_name>_rolled_back_<HHMMSS>` to avoid
       collision. The caller can rename via `timeline.set_name` if desired.
    """
    conn = timeline_brain_db.connect(project_root)
    row = conn.execute(
        """
        SELECT id, archived_timeline_name, archived_timeline_id, drt_export_path
        FROM timeline_versions
        WHERE timeline_name = ? AND version = ?
        """,
        (timeline_name, version),
    ).fetchone()
    if row is None:
        return {"success": False, "error": f"No version v{version} for '{timeline_name}'"}

    media_pool = project.GetMediaPool()
    if media_pool is None:
        return {"success": False, "error": "Cannot access media pool"}

    entries = timeline_identity.list_timelines(project)
    found = timeline_identity.find_recorded(
        entries, row["archived_timeline_name"], row["archived_timeline_id"])
    drt_path = row["drt_export_path"]
    has_drt = bool(drt_path) and os.path.isfile(drt_path)
    if found.timeline is None and not has_drt:
        return {"success": False, "error": found.problem}

    run = analysis_run_id or new_analysis_run_id()
    archive_result = ensure_versioned_before_mutation(
        resolve=resolve,
        project=project,
        project_root=project_root,
        analysis_run_id=run,
        reason=f"pre-rollback to v{version:02d}",
    )

    taken = {entry.name for entry in entries}
    archived_tl = found.timeline
    if archived_tl is None:
        archived_tl = _import_drt(media_pool, drt_path, taken)
        if archived_tl is None:
            return {"success": False, "error": f"Failed to re-import {drt_path}",
                    "archive_of_previous": archive_result}
        with timeline_brain_db.transaction(project_root) as txn:
            txn.execute("UPDATE timeline_versions SET archived_timeline_id = ? WHERE id = ?",
                        (timeline_identity.timeline_id(archived_tl), row["id"]))

    base = restored_name = f"{timeline_name}_rolled_back_{time.strftime('%H%M%S', time.gmtime())}"
    number = 2
    while restored_name in taken:  # a name already in use stops Resolve on a dialog
        restored_name = f"{base}_{number}"
        number += 1
    restored = archived_tl.DuplicateTimeline(restored_name)
    if restored is None:
        return {"success": False, "error": f"DuplicateTimeline('{restored_name}') failed",
                "archive_of_previous": archive_result}

    switched, switch_detail = set_current_timeline(project, restored)

    return {
        "success": True,
        "current_timeline_switched": switched,
        "switch_error": (None if switched else describe_switch_failure(
            switch_detail, "opening the restored timeline")),
        "rolled_back_from_version": version,
        "restored_timeline_name": restored_name,
        "archive_of_previous": archive_result,
        "analysis_run_id": run,
    }


def _import_drt(media_pool: Any, drt_path: str, taken: Any) -> Optional[Any]:
    """Import a .drt. Resolve names the timeline after the file, so a name that
    is already in use is avoided by importing a copy of the file."""
    stem, extension = os.path.splitext(os.path.basename(drt_path))
    if stem not in taken:
        return media_pool.ImportTimelineFromFile(drt_path)
    with tempfile.TemporaryDirectory(
            prefix="resolve-mcp-import-", dir=os.path.dirname(drt_path), ignore_cleanup_errors=True) as folder:
        copy = os.path.join(folder, f"{stem}-{uuid.uuid4().hex[:8]}{extension}")
        shutil.copyfile(drt_path, copy)
        return media_pool.ImportTimelineFromFile(copy)


# ── Retention ─────────────────────────────────────────────────────────────────


def _rows_to_prune(project_root: str, timeline_name: str, keep_n: int) -> Tuple[int, int, List[Any]]:
    """(versions in the chain, versions kept, rows to collapse), newest first.

    Two timelines can share a name and so a chain. Each keeps its own newest
    `keep_n`, or the busier one would push out every archive of the other.
    """
    rows = timeline_brain_db.connect(project_root).execute(
        """
        SELECT id, version, archived_timeline_name, drt_export_path, timeline_id, archived_timeline_id
        FROM timeline_versions
        WHERE timeline_name = ?
        ORDER BY version DESC
        """,
        (timeline_name,),
    ).fetchall()
    shared = len({row["timeline_id"] for row in rows if row["timeline_id"]}) > 1
    seen: Counter = Counter()
    beyond = []
    for row in rows:
        source = row["timeline_id"] if shared else None
        seen[source] += 1
        if seen[source] > keep_n:
            beyond.append(row)
    return len(rows), len(rows) - len(beyond), [row for row in beyond if not row["drt_export_path"]]


def plan_prune(*, project_root: str, timeline_name: str, keep_n: int = 10) -> Dict[str, Any]:
    """What `prune_archived_versions` would collapse, without touching anything.

    The confirm-token preview reads this, so the versions a caller approves are
    the versions the prune selects (older than the newest `keep_n`, and not
    already collapsed to a .drt).
    """
    total, kept, rows = _rows_to_prune(project_root, timeline_name, max(1, int(keep_n)))
    to_prune = [
        {"version": row["version"], "archived_timeline_name": row["archived_timeline_name"]}
        for row in rows
    ]
    return {"total": total, "kept": kept, "to_prune": to_prune}


def prune_archived_versions(
    *,
    resolve: Any,
    project: Any,
    project_root: str,
    timeline_name: str,
    keep_n: int = 10,
) -> Dict[str, Any]:
    """Keep the most recent `keep_n` archived versions live in the Archive bin.

    Older versions are exported to `<project>/_soul/timeline_versions/<timeline>/`
    as `.drt` files and then removed from the bin. The DB row is preserved and
    its `drt_export_path` is populated, so rollback can re-import. An archive is
    deleted only when it is certain which timeline it is and its .drt opens with
    the same clips; any other is left in the bin and listed in `not_pruned`.
    """
    _total, kept, to_collapse = _rows_to_prune(project_root, timeline_name, max(1, int(keep_n)))
    if not to_collapse:
        return {"success": True, "pruned": 0, "kept": kept}

    media_pool = project.GetMediaPool()
    if media_pool is None:
        return {"success": False, "error": "Cannot access media pool"}

    export_dir = os.path.join(
        project_root, "_soul", "timeline_versions", _slugify(timeline_name)
    )
    os.makedirs(export_dir, exist_ok=True)

    pruned: List[Dict[str, Any]] = []
    not_pruned: List[Dict[str, Any]] = []
    entries = timeline_identity.list_timelines(project)
    for row in to_collapse:
        archived_name = row["archived_timeline_name"]
        found = timeline_identity.find_recorded(entries, archived_name, row["archived_timeline_id"])
        tl, problem, export_path = found.timeline, found.problem, None
        if tl is not None:
            export_path, problem = _export_archive(tl, archived_name, export_dir, row["id"])
        if problem:
            logger.warning("Archive '%s' was not pruned: %s", archived_name, problem)
            not_pruned.append({"version": row["version"], "archived_name": archived_name, "reason": problem})
            continue

        # Recorded before the delete: an interruption between the two then
        # leaves both copies, not an archive the chain has lost track of.
        with timeline_brain_db.transaction(project_root) as txn:
            txn.execute(
                "UPDATE timeline_versions SET drt_export_path = ? WHERE id = ?",
                (export_path, row["id"]),
            )

        # Now remove the timeline from the bin. DeleteTimelines is a MediaPool
        # method that takes a list; it used to be called on the Project, which
        # has no such method, so nothing was ever removed. Its bool is
        # unreliable, so the removal is read back.
        try:
            reported = bool(media_pool.DeleteTimelines([tl]))
        except Exception as exc:
            logger.warning("DeleteTimelines failed for '%s': %s", archived_name, exc)
            reported = False
        entries = timeline_identity.list_timelines(project)
        removed = timeline_identity.find_recorded(
            entries, archived_name, row["archived_timeline_id"]).timeline is None
        if reported != removed:
            logger.warning("DeleteTimelines reported %s for '%s' but the bin read back %s",
                           reported, archived_name, "removed" if removed else "still present")

        pruned.append({
            "version": row["version"],
            "archived_name": archived_name,
            "exported_to": export_path,
            "deleted_from_bin": bool(removed),
        })

    return {"success": True, "pruned": len(pruned), "kept": kept, "details": pruned,
            "not_pruned": not_pruned}


def _export_archive(
    tl: Any, archived_name: str, export_dir: str, row_id: int,
) -> Tuple[Optional[str], Optional[str]]:
    """Export an archive and check the file. Returns (path, None) or (None, why not)."""
    # The name is free text in Resolve; only its slug may be a file name.
    export_path = os.path.join(export_dir, f"{_slugify(archived_name)}.drt")
    if os.path.lexists(export_path):
        export_path = os.path.join(export_dir, f"{_slugify(archived_name)}-{row_id}.drt")
    # ExportType.DRT is integer 1 in the Resolve API; passing the int avoids
    # a runtime dependency on the constant lookup.
    EXPORT_DRT = 1
    try:
        if not export_through(export_path, lambda staged: tl.Export(staged, EXPORT_DRT)):
            return None, "Resolve wrote no .drt"
    except (OSError, OutputPathRefused) as exc:
        return None, f"the .drt could not be written: {exc}"
    problem = drt_problem(export_path, archived_name, live_item_counts(tl))
    if problem:
        # This call just wrote the file; left behind, it would block the next try.
        with contextlib.suppress(OSError):
            os.unlink(export_path)
        return None, problem
    return export_path, None


def _slugify(value: str) -> str:
    """A file or folder name for `value`. Never `..`, a hidden name or a path."""
    return re.sub(r"[^A-Za-z0-9._-]+", "_", value).lstrip("._").rstrip("_. ") or "timeline"


# ── Thumbnail capture ───────────────────────────────────────────────────────


def _capture_version_thumbnail(
    *,
    project_root: str,
    timeline: Any,
    timeline_name: str,
    timeline_version: int,
    row_id: int,
) -> Optional[str]:
    """Snapshot the current Color-page thumbnail to disk.

    Returns the file path, or None if Resolve can't produce a thumbnail (e.g.
    the playhead isn't on a clip, the Color page isn't active, or the
    underlying API call failed). Best-effort — never raises.
    """
    try:
        thumbnail_data = timeline.GetCurrentClipThumbnailImage()
    except Exception as exc:
        logger.debug("GetCurrentClipThumbnailImage raised: %s", exc)
        return None
    if not thumbnail_data:
        return None

    try:
        # Lazy import to avoid a circular module-load with server.py.
        from src.server import _thumbnail_data_to_png_bytes
        png_bytes = _thumbnail_data_to_png_bytes(thumbnail_data)
    except Exception as exc:
        logger.debug("thumbnail PNG conversion failed: %s", exc)
        return None

    out_dir = os.path.join(
        project_root, "_soul", "timeline_versions", _slugify(timeline_name),
    )
    os.makedirs(out_dir, exist_ok=True)
    out_path = os.path.join(out_dir, f"v{timeline_version:02d}.png")
    # Names that differ only outside [A-Za-z0-9._-] share a folder.
    if os.path.lexists(out_path):
        out_path = os.path.join(out_dir, f"v{timeline_version:02d}-{row_id}.png")
    try:
        with write_atomically(out_path, overwrite=False) as staging, open(staging, "wb") as fh:
            fh.write(png_bytes)
    except OSError as exc:
        logger.debug("thumbnail write failed: %s", exc)
        return None
    return out_path
