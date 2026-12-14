"""Start TC and metadata for many pool clips in one call (issue #444).

The caller gives one entry per clip, by name or id, from a source outside Resolve such
as a lab report. Everything is matched and checked first. If a clip that is in use would
get a new Start TC the whole call asks once, before anything is written. After that each
clip stands alone, and one that already has its values is skipped, so the same call can
be sent again after a disconnect.
"""

from __future__ import annotations

import math
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

from src.utils import start_tc_guard

_TIMECODE = re.compile(r"\d{2}:[0-5]\d:[0-5]\d[:;.,]\d{2,3}")


def _same_tc(a: Any, b: Any) -> bool:
    return re.sub(r"[;.,]", ":", str(a or "").strip()) == re.sub(r"[;.,]", ":", str(b or "").strip())


def _frame_error(clip: Any, tc: str) -> Optional[str]:
    """Resolve takes a frame number the rate does not have and rolls it over: 01:00:00:30
    on a 24 fps clip became 01:00:01:06 (measured on 19.1.3.7). Refuse it instead."""
    try:
        fps = float(clip.GetClipProperty("FPS"))
    except (TypeError, ValueError):
        return None
    if fps > 0 and int(re.split(r"[:;.,]", tc.strip())[-1]) >= math.ceil(fps):
        return f"start_tc {tc!r} has a frame number that {fps:g} fps does not have"
    return None


def index_pool(folder: Any) -> Tuple[Dict[str, Any], Dict[str, List[Any]]]:
    by_id: Dict[str, Any] = {}
    by_name: Dict[str, List[Any]] = {}
    stack = [folder]
    while stack:
        current = stack.pop()
        for clip in current.GetClipList() or []:
            by_id[str(clip.GetUniqueId())] = clip
            by_name.setdefault(str(clip.GetName()), []).append(clip)
        stack.extend(current.GetSubFolderList() or [])
    return by_id, by_name


def _first(entry: Dict[str, Any], *names: str) -> Any:
    return next((entry[n] for n in names if entry.get(n) is not None), None)


def _entry_error(entry: Any) -> Optional[str]:
    if not isinstance(entry, dict):
        return "Each clip needs an object with start_tc and/or metadata"
    unknown = sorted(set(entry) - {"start_tc", "tc", "metadata", "meta"})
    if unknown:
        return f"Unknown field(s): {', '.join(map(str, unknown))}. Use start_tc and metadata"
    tc, metadata = _first(entry, "start_tc", "tc"), _first(entry, "metadata", "meta")
    if not tc and not metadata:
        return "Nothing to write: give start_tc and/or metadata"
    if tc and not (isinstance(tc, str) and _TIMECODE.fullmatch(tc.strip())):
        return f"start_tc {tc!r} is not a timecode like 01:00:00:00"
    if metadata is not None and not isinstance(metadata, dict):
        return "metadata must be an object"
    if any(start_tc_guard.is_start_tc(key) for key in metadata or {}):
        return "Give Start TC as start_tc, not inside metadata"
    return None


def plan(folder: Any, clips: Dict[str, Any]) -> List[Dict[str, Any]]:
    """One row per entry: either an `error`, or the clip and only what would change."""
    by_id, by_name = index_pool(folder)
    rows, claimed = [], {}
    for key, entry in clips.items():
        row: Dict[str, Any] = {"clip": key}
        rows.append(row)
        row["error"] = _entry_error(entry)
        if row["error"]:
            continue
        matches = [by_id[key]] if key in by_id else by_name.get(key, [])
        if len(matches) != 1:
            row["error"] = "Clip not found"
            if matches:
                row["error"] = f"{len(matches)} clips have this name; use the clip id"
                row["clip_ids"] = [m.GetUniqueId() for m in matches]
            continue
        clip = matches[0]
        row["clip_id"] = clip_id = clip.GetUniqueId()
        if clip_id in claimed:
            row["error"] = f"The same clip is also given as {claimed[clip_id]!r}"
            continue
        tc = _first(entry, "start_tc", "tc")
        row["error"] = _frame_error(clip, tc) if tc else None
        if row["error"]:
            continue
        claimed[clip_id] = key
        del row["error"]
        row["_clip"] = clip
        current_tc = start_tc_guard.current_start_tc(clip) if tc else None
        if tc and not _same_tc(current_tc, tc):
            row["_tc"] = {"before": current_tc, "new": tc.strip()}
        wanted = _first(entry, "metadata", "meta") or {}
        if wanted:
            try:
                current = clip.GetMetadata("") or {}
            except Exception:
                current = {}
            row["_metadata"] = {k: v for k, v in wanted.items() if str(current.get(k, "")) != str(v)}
    return rows


def rows_in_use(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The rows that would change the Start TC of a clip that is, or may be, in use."""
    return [row for row in rows
            if row.get("_tc") and start_tc_guard.needs_confirmation(row["_clip"], row["_tc"]["new"])]


def describe_uses(project: Any, used: List[Dict[str, Any]]) -> None:
    """Say on each row where its clip is used. All of them share one walk of the timelines."""
    found = start_tc_guard.find_uses_of_clips(project, [row["clip_id"] for row in used]) if used else {}
    for row in used:
        usage, uses = start_tc_guard.usage_count(row["_clip"]), found[row["clip_id"]]
        row["_use"] = {"in_use": None if usage is None else True, "usage": usage, "used_in": uses}
        notes = start_tc_guard.use_notes(usage, uses)
        if notes:
            row["_use"]["notes"] = notes


def confirmation_preview(operation: str, rows: List[Dict[str, Any]], used: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {
        "operation": operation,
        "warning": start_tc_guard.WARNING,
        "clips_in_use": [{"clip": row["clip"], "clip_id": row["clip_id"], "current": row["_tc"]["before"],
                          "new": row["_tc"]["new"], **row["_use"]} for row in used],
        "clips_total": len(rows),
        "clips_with_errors": sum(1 for row in rows if "error" in row),
        "note": "Nothing has been written yet, for any clip.",
    }


def _write(row: Dict[str, Any], verify: Callable[[Any, Dict[str, Any]], Optional[Dict[str, Any]]]) -> None:
    clip, problems = row["_clip"], []
    tc, metadata = row.get("_tc"), row.get("_metadata")
    if tc:
        accepted = bool(clip.SetClipProperty(start_tc_guard.START_TC_KEY, tc["new"]))
        after = start_tc_guard.current_start_tc(clip)
        row["start_tc"] = {"before": tc["before"], "after": after}
        if not _same_tc(after, tc["new"]):
            problems.append(f"Start TC was {'accepted' if accepted else 'refused'} but reads {after!r}")
    if metadata:
        if not clip.SetMetadata(metadata):
            # One field Resolve does not know makes it refuse them all, so find it.
            refused = sorted(key for key, value in metadata.items() if not clip.SetMetadata(key, value))
            if refused:
                problems.append(f"Resolve refused these metadata fields: {', '.join(refused)}")
        else:
            failed = verify(clip, metadata)
            if failed:
                problems.append(failed["error"])
        current = clip.GetMetadata("") or {}
        row["metadata_keys"] = sorted(metadata)
        differs = {k: current.get(k) for k, v in metadata.items() if str(current.get(k, "")) != str(v)}
        if differs:
            # Resolve may store a value in its own form, so this is shown, not failed.
            row["reads_back_as"] = differs
    if problems:
        row["error"] = "; ".join(problems)


def apply(rows: List[Dict[str, Any]], verify, *, dry_run: bool = False) -> Dict[str, Any]:
    counts = {"written": 0, "unchanged": 0, "failed": 0}
    for row in rows:
        if "error" not in row:
            if not row.get("_tc") and not row.get("_metadata"):
                row["status"] = "unchanged"
            elif dry_run:
                row["status"] = "would_write"
                if row.get("_tc"):
                    row["start_tc"] = dict(row["_tc"])
                    row.update(row.get("_use") or {})
                if row.get("_metadata"):
                    row["metadata_keys"] = sorted(row["_metadata"])
            else:
                try:
                    _write(row, verify)
                except Exception as exc:
                    row["error"] = f"{type(exc).__name__}: {exc}"
                row["status"] = "written"
        if "error" in row:
            row["status"] = "failed"
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    results = [{k: v for k, v in row.items() if not k.startswith("_")} for row in rows]
    out = {"success": counts["failed"] == 0, "counts": counts, "results": results}
    if dry_run:
        out["dry_run"] = True
    return out
