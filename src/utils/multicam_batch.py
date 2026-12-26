"""Create many native multicam clips in one call (issue #444).

Every entry is checked before anything is created, and after that each one stands alone.
An entry whose name already belongs to a multicam clip is left as it is, so the same call
can be sent again after a disconnect. Scripting cannot list a multicam's angles, so that
match is by name only, and the result says so.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from src.utils.clip_data import index_pool
from src.utils.resolve211_multicam import creation_refusal, normalize_options

FIELDS = {"name", "clip_ids", "options"}
MATCHED_BY_NAME = (
    "A multicam clip with this name is already in the Media Pool. Only the name was "
    "compared: scripting cannot list which clips a multicam holds."
)


def _entry_error(entry: Any) -> Optional[str]:
    if not isinstance(entry, dict):
        return "Each multicam needs an object with name and clip_ids"
    unknown = sorted(str(key) for key in set(entry) - FIELDS)
    if unknown:
        return f"Unknown field(s): {', '.join(unknown)}. Use name, clip_ids and options"
    if not isinstance(entry.get("name"), str) or not entry["name"].strip():
        return "name must be a non-empty string"
    ids = entry.get("clip_ids")
    if not isinstance(ids, list) or len(ids) < 2 or any(not isinstance(i, str) or not i for i in ids):
        return "clip_ids must be a list of at least two media pool clip ids"
    if len(set(ids)) != len(ids):
        return "clip_ids must not contain duplicates"
    options = entry.get("options")
    if options is not None and not isinstance(options, dict):
        return "options must be an object"
    if "name" in (options or {}):
        return "Give the name as name, not inside options"
    return None


def _clip_type(clip: Any) -> str:
    try:
        return str(clip.GetClipProperty("Type") or "").strip()
    except Exception:
        return ""


def _match_existing(row: Dict[str, Any], same_name: List[Any]) -> None:
    """A clip of another type blocks the name: a re-run could not tell it from ours."""
    types = [_clip_type(clip) for clip in same_name]
    found = [clip.GetUniqueId() for clip, kind in zip(same_name, types) if kind.casefold() == "multicam"]
    if found:
        row.update(status="exists", existing_clip_ids=found, note=MATCHED_BY_NAME)
    else:
        row["error"] = (f"The Media Pool already has a clip with this name (type: {types[0] or 'not reported'}). "
                        "Use another name")


def plan(resolve: Any, root: Any, multicams: List[Any], shared: Dict[str, Any]) -> List[Dict[str, Any]]:
    """One row per entry: an `error`, a match that `exists`, or what to create."""
    by_id, by_name = index_pool(root)
    rows: List[Dict[str, Any]] = []
    names: Dict[str, int] = {}
    for index, entry in enumerate(multicams):
        row: Dict[str, Any] = {"index": index, "name": entry.get("name") if isinstance(entry, dict) else None}
        rows.append(row)
        error = _entry_error(entry)
        if error:
            row["error"] = error
            continue
        row["name"] = entry["name"].strip()
        row["clip_ids"] = list(entry["clip_ids"])
        names[row["name"]] = names.get(row["name"], 0) + 1
    all_modes = {3}
    for row, entry in zip(rows, multicams):
        if "error" in row:
            continue
        if names[row["name"]] > 1:
            row["error"] = f"{names[row['name']]} entries have this name; each multicam needs its own"
            continue
        raw_options = {**shared, **(entry.get("options") or {}), "name": row["name"]}
        options, error = normalize_options(resolve, raw_options, all_modes=all_modes)
        if error:
            row["error"] = error
            continue
        if row["name"] in by_name:
            _match_existing(row, by_name[row["name"]])
            continue
        missing = [clip_id for clip_id in row["clip_ids"] if clip_id not in by_id]
        if missing:
            row["error"] = f"Clip(s) not found: {', '.join(missing)}"
            continue
        row["_clips"] = [by_id[clip_id] for clip_id in row["clip_ids"]]
        row["_options"] = options

    # A later row can reveal that an earlier numeric mode also means ALL.
    for row in rows:
        if "_options" not in row or row["_options"].get("multicamAudioMode") not in all_modes:
            continue
        refusal = creation_refusal(row["_clips"])
        if refusal:
            row["error"] = refusal
            del row["_clips"], row["_options"]
        else:
            row["_all_channels"] = True
    return rows


def _create(mp: Any, row: Dict[str, Any]) -> None:
    # A previous row may have taken time. Check the live inputs again before writing.
    if row.get("_all_channels"):
        refusal = creation_refusal(row["_clips"])
        if refusal:
            row["error"] = refusal
            return
    try:
        created = mp.CreateMulticamClip(row["_clips"], row["_options"])
        if not isinstance(created, (list, tuple)) or not created or any(not clip for clip in created):
            row["error"] = "Resolve did not create the multicam clip"
            return
        row["created"] = [{"id": clip.GetUniqueId(), "name": clip.GetName()} for clip in created]
    except Exception as exc:
        row["error"] = (f"{type(exc).__name__}: {exc}. It may have been created all the same; "
                        "send the call again and it is matched by name")
        return
    row["status"] = "created"
    if all(clip["name"] != row["name"] for clip in row["created"]):
        row["warning"] = ("Resolve gave the clip another name. Sending this entry again would create "
                          "it a second time, unless the clip is renamed first")


def apply(mp: Any, rows: List[Dict[str, Any]], *, dry_run: bool = False) -> Dict[str, Any]:
    counts = {"would_create" if dry_run else "created": 0, "exists": 0, "failed": 0}
    for row in rows:
        if "_clips" in row:
            if dry_run:
                row["status"] = "would_create"
            else:
                _create(mp, row)
        if "error" in row:
            row["status"] = "failed"
        counts[row["status"]] += 1
    results = [{k: v for k, v in row.items() if not k.startswith("_")} for row in rows]
    out = {"success": counts["failed"] == 0, "counts": counts, "results": results}
    if dry_run:
        out["dry_run"] = True
    return out
