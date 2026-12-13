"""Copy, check, then delete: the one sequence behind every move and replacement.

Resolve has no call that moves a clip, slips its source range or re-homes a
marker. All of them are "make a copy, delete the original", and Resolve reports
a copy that went wrong with a bare False, a None, or a True that did not take.
So the original goes only when the copy was found on its track and every check
matched. A check that could not be made is `unknown`, and unknown keeps the
original exactly as a failure does.

The caller makes the copies and the checks, wraps each in a `Replacement` and
hands the batch to `settle`, which is the only place that deletes originals.
"""

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

OK = "ok"
FAILED = "failed"
UNKNOWN = "unknown"

#: "The call is missing, raised, or answered nothing usable."
UNREAD = object()


def check(name: str, state: str, **detail) -> Dict[str, Any]:
    return {"check": name, "state": state, **detail}


def compare(name: str, expected: Any, got: Any) -> Dict[str, Any]:
    if expected is None or got is None or got is UNREAD:
        return check(name, UNKNOWN, expected=expected, got=None if got is UNREAD else got)
    return check(name, OK if expected == got else FAILED, expected=expected, got=got)


def unmet(checks: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [row for row in checks if row["state"] != OK]


def describe_unmet(rows: Sequence[Dict[str, Any]]) -> str:
    return ", ".join(
        f"{row['check']} ({'could not be checked' if row['state'] == UNKNOWN else 'did not match'})"
        for row in rows
    )


@dataclass
class Replacement:
    """One edit: the originals it would delete and the copies that stand in for them."""

    originals: List[Any]
    copies: List[Any] = field(default_factory=list)
    checks: List[Dict[str, Any]] = field(default_factory=list)
    #: Rows for things the copy step may have left that no handle reaches.
    unaddressable: List[Dict[str, Any]] = field(default_factory=list)
    #: The copy is the finished edit: when its original cannot be deleted, both stay.
    keep_copies: bool = False


def _take_out_copies(replacement, *, remove, gone, describe) -> Dict[str, Any]:
    left = []
    removed: Optional[bool] = None
    if replacement.copies:
        removed = bool(remove(replacement.copies))
        if not removed:
            left = [describe(copy) for copy in replacement.copies if gone(copy) is not True]
            removed = not left
    left.extend(replacement.unaddressable)
    return {"copy_removed": removed, "left_on_timeline": left}


def settle(
    replacements: Sequence[Replacement],
    *,
    delete: Callable[[List[Any]], bool],
    remove: Callable[[List[Any]], bool],
    gone: Callable[[Any], Optional[bool]],
    describe: Callable[[Any], Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Delete the originals whose copies passed, take the other copies out.

    `delete` gets every original that may go, in one call. `gone` answers for a
    single object: True only when a completed readback did not find it, None when
    it cannot tell. Returns one outcome per replacement, in order: `deleted`,
    `stage` (where it stopped), `failed_checks`, `copy_removed`, `left_on_timeline`.
    """
    outcomes: List[Dict[str, Any]] = [{} for _ in replacements]
    passed = []
    for index, replacement in enumerate(replacements):
        rows = unmet(replacement.checks)
        if rows or not replacement.copies or not replacement.checks:
            outcomes[index] = {
                "deleted": False, "stage": "check" if replacement.copies else "copy",
                "failed_checks": rows,
                **_take_out_copies(replacement, remove=remove, gone=gone, describe=describe),
            }
        else:
            passed.append(index)
    if not passed:
        return outcomes
    if delete([item for index in passed for item in replacements[index].originals]):
        for index in passed:
            outcomes[index] = {"deleted": True, "stage": "done", "failed_checks": [],
                               "copy_removed": None, "left_on_timeline": []}
        return outcomes
    for index in passed:
        replacement = replacements[index]
        states = [gone(original) for original in replacement.originals]
        if all(state is True for state in states):
            outcomes[index] = {"deleted": True, "stage": "done", "failed_checks": [],
                               "copy_removed": None, "left_on_timeline": []}
        elif replacement.keep_copies:
            outcomes[index] = {"deleted": False, "stage": "delete", "failed_checks": [],
                               "copy_removed": False, "left_on_timeline": []}
        elif all(state is False for state in states):
            outcomes[index] = {
                "deleted": False, "stage": "delete", "failed_checks": [],
                **_take_out_copies(replacement, remove=remove, gone=gone, describe=describe),
            }
        else:
            # Some originals are gone or cannot be accounted for, so a copy may
            # be the only one left.
            outcomes[index] = {
                "deleted": False, "stage": "delete", "failed_checks": [], "copy_removed": False,
                "originals_not_found": states.count(True), "originals_unknown": states.count(None),
                "left_on_timeline": [describe(copy) for copy in replacement.copies],
            }
    return outcomes


def describe_outcome(outcome: Dict[str, Any]) -> str:
    """One plain sentence for a replacement whose original was not deleted."""
    if outcome["stage"] == "copy":
        text = "the copy could not be placed"
    elif outcome["stage"] == "check":
        text = "the copy did not match the original: " + describe_unmet(outcome["failed_checks"])
    else:
        text = "Resolve did not delete the original"
    if outcome.get("originals_not_found") or outcome.get("originals_unknown"):
        return text + "; not every original is still there, so the copies were kept"
    if outcome["left_on_timeline"]:
        return text + "; the original is kept, and the copy could not be removed either"
    return text + "; the original is kept" + (" and the copy was removed" if outcome["copy_removed"] else "")


# ── Reading Resolve objects ──────────────────────────────────────────────────


def read(obj: Any, name: str, *args: Any) -> Any:
    """`obj.name(*args)`, or UNREAD. `hasattr` is always true on Resolve objects."""
    method = getattr(obj, name, None)
    if not callable(method):
        return UNREAD
    try:
        return method(*args)
    except Exception:
        return UNREAD


def read_int(obj: Any, name: str, *args: Any) -> Optional[int]:
    value = read(obj, name, *args)
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


def did(obj: Any, name: str, *args: Any) -> bool:
    """Whether a setter answered that it worked."""
    value = read(obj, name, *args)
    return value is not UNREAD and bool(value)


def item_id(obj: Any) -> Optional[str]:
    value = read(obj, "GetUniqueId")
    return None if value in (None, "", UNREAD) else str(value)


def new_item(before: Sequence[Any], after: Sequence[Any],
             returned_id: Optional[str] = None) -> Tuple[Any, Optional[str]]:
    """(the item an append added to a track, None) or (None, why not).

    `before` and `after` are the track's item lists. The ids in `before` are read
    only when the answer depends on them, so a normal append costs no extra walk.
    """
    found = None
    if returned_id:
        found = next((item for item in after if item_id(item) == returned_id), None)
        if found is None:
            return None, "the item Resolve returned is not on the target track"
        if len(after) > len(before):
            return found, None
    known = [item_id(item) for item in before]
    if found is not None:
        if returned_id in known or None in known:
            return None, "Resolve returned a clip that was already on the track"
        return found, None
    rows = [(item, item_id(item)) for item in after]
    fresh = [item for item, uid in rows if uid and uid not in known]
    unreadable = None in known or any(uid is None for _, uid in rows)
    if len(fresh) == 1 and not unreadable:
        return fresh[0], None
    if unreadable and len(after) > len(before):
        return None, "a clip was added to the track but its id cannot be read"
    return None, f"{len(fresh)} new clips were found on the track, expected one"


def batch_from_ids(by_id: Dict[str, Any], ids: Any, name: str, verb: str) -> Tuple[List[Any], Optional[str]]:
    """(objects in the order asked for, why not). One id that matches nothing refuses them all."""
    if not isinstance(ids, (list, tuple)) or not ids:
        return [], f"{name} must be a non-empty list of unique IDs; nothing was {verb}"
    wanted = list(dict.fromkeys(str(uid) for uid in ids))
    missing = [uid for uid in wanted if uid not in by_id]
    if missing:
        return [], f"Not found: {', '.join(missing)}. Nothing was {verb}"
    return [by_id[uid] for uid in wanted], None


# ── Checks on a copied timeline item ─────────────────────────────────────────


def placement_checks(item: Any, summary: Dict[str, Any], *, start: int, duration: int,
                     source_start: Optional[int], media_pool_item_id: Optional[str]) -> List[Dict[str, Any]]:
    """Where a copy landed and what it plays. `summary` is read after all copying."""
    source = compare("source", source_start, summary.get("source_start"))
    if source["state"] == FAILED and read_int(item, "GetLeftOffset") == source_start:
        # GetSourceStartFrame reads one frame off on some items; GetLeftOffset
        # returned the frame that was sent for the same ones (api_truth).
        source = check("source", OK)
    return [
        compare("position", start, summary.get("start")),
        compare("duration", duration, summary.get("duration")),
        source,
        compare("media", media_pool_item_id, summary.get("media_pool_item_id")),
    ]


def _same_value(left: Any, right: Any) -> bool:
    try:
        return abs(float(left) - float(right)) < 1e-4
    except (TypeError, ValueError):
        return left == right


def read_properties(item: Any, keys: Iterable[str]) -> Dict[str, Any]:
    """The item's values for `keys`; a key it has no value for is left out."""
    every = read(item, "GetProperty")
    if isinstance(every, dict):
        return {key: every[key] for key in keys if every.get(key) is not None}
    values = {key: read(item, "GetProperty", key) for key in keys}
    return {key: value for key, value in values.items() if value is not None and value is not UNREAD}


def property_check(source: Any, copy: Any, keys: Sequence[str]) -> Dict[str, Any]:
    wanted = read_properties(source, keys)
    if not wanted:
        if read(source, "GetProperty") is UNREAD:
            return check("properties", UNKNOWN)
        return check("properties", OK)
    got = read_properties(copy, keys)
    mismatches = {key: {"expected": value, "got": got.get(key)}
                  for key, value in wanted.items()
                  if key not in got or not _same_value(value, got[key])}
    if mismatches:
        return check("properties", FAILED, mismatches=mismatches)
    return check("properties", OK)


def grade_check(copied: Dict[str, Any]) -> Dict[str, Any]:
    """`copied` is a CopyGrades result carrying both node counts."""
    nodes = {"source_nodes": copied.get("source_nodes"), "copy_nodes": copied.get("target_nodes")}
    if not copied.get("success"):
        return check("grades", FAILED, reason="CopyGrades was refused", **nodes)
    if None in nodes.values():
        return check("grades", UNKNOWN, reason="a node graph could not be read", **nodes)
    return check("grades", OK if nodes["source_nodes"] == nodes["copy_nodes"] else FAILED, **nodes)


def marker_rows(markers: Any) -> Optional[Dict[int, Tuple]]:
    """GetMarkers() in comparable form, or None when it cannot be read."""
    if markers is None:
        return {}
    if not isinstance(markers, dict):
        return None
    rows = {}
    for frame, data in markers.items():
        if not isinstance(data, dict):
            return None
        try:
            rows[int(round(float(frame)))] = (
                data.get("color"), data.get("name") or "", data.get("note") or "",
                int(float(data.get("duration") or 1)),
                str(data.get("customData") or data.get("custom_data") or ""),
            )
        except (TypeError, ValueError):
            return None
    return rows


def marker_check(source: Any, copy: Any) -> Dict[str, Any]:
    wanted = marker_rows(read(source, "GetMarkers"))
    if wanted is None:
        return check("markers", UNKNOWN)
    if not wanted:
        return check("markers", OK)
    got = marker_rows(read(copy, "GetMarkers"))
    if got is None:
        return check("markers", UNKNOWN)
    missing = sorted(frame for frame, row in wanted.items() if got.get(frame) != row)
    return check("markers", FAILED, frames=missing) if missing else check("markers", OK)


def _takes(item: Any) -> Optional[List[Tuple]]:
    count = read_int(item, "GetTakesCount")
    if count is None:
        return None
    rows = []
    for index in range(1, count + 1):
        take = read(item, "GetTakeByIndex", index)
        media = take.get("mediaPoolItem") if isinstance(take, dict) else None
        uid = item_id(media)
        if not uid:
            return None
        rows.append((uid, take.get("startFrame"), take.get("endFrame"), media))
    return rows


def take_extents(start: Optional[int], end: Optional[int]) -> Tuple[Tuple[int, ...], Optional[str]]:
    """AddTake's optional frames. A caller's 0 and 0 mean the whole clip; Resolve wants them left out for that."""
    if (start is None and end is None) or (start == 0 and end == 0):
        return (), None
    if start is None or end is None:
        return (), "start_frame and end_frame go together; leave both out to add the whole clip"
    return (start, end), None


def copy_takes(source: Any, copy: Any) -> Dict[str, Any]:
    """Rebuild a take selector on `copy` and read it back.

    The scripting README says AddTake "initializes a take selector for the
    timeline item if needed". Whether that makes the clip's own range take 1 is
    not recorded, so the list is read back: one extra leading take is removed,
    anything else that differs is a failure.
    """
    takes = _takes(source)
    if takes is None:
        return {"success": False, "state": UNKNOWN, "copied": 0,
                "error": "the source clip's takes could not be read"}
    if not takes:
        return {"success": True, "state": OK, "copied": 0}
    copied, failed = 0, []
    for index, (_uid, start, end, media) in enumerate(takes, start=1):
        if did(copy, "AddTake", media, start, end):
            copied += 1
        else:
            failed.append({"index": index, "error": "AddTake was refused"})
    out: Dict[str, Any] = {"copied": copied, "failed": failed}

    def rows(item):
        found = _takes(item)
        return None if found is None else [row[:3] for row in found]

    wanted = [row[:3] for row in takes]
    selected = read_int(source, "GetSelectedTakeIndex")
    got = rows(copy)
    if got is not None and len(got) == len(wanted) + 1 and got[1:] == wanted:
        if not did(copy, "SelectTakeByIndex", (selected or 1) + 1):
            failed.append({"error": "SelectTakeByIndex was refused"})
        elif not did(copy, "DeleteTakeByIndex", 1):
            failed.append({"index": 1, "error": "the take Resolve added by itself could not be removed"})
        got = rows(copy)
    if got == wanted and selected and read_int(copy, "GetSelectedTakeIndex") != selected:
        if not did(copy, "SelectTakeByIndex", selected):
            failed.append({"error": "SelectTakeByIndex was refused"})
    if got is None or selected is None:
        state = UNKNOWN
    elif failed or got != wanted or (selected and read_int(copy, "GetSelectedTakeIndex") != selected):
        state = FAILED
    else:
        state = OK
    return {**out, "success": state == OK, "state": state,
            "takes": len(wanted), "takes_on_copy": None if got is None else len(got)}


def state_checks(source: Any, copy: Any, copied: Dict[str, Any],
                 property_keys: Sequence[str]) -> List[Dict[str, Any]]:
    """Compare what was carried over. `copied` is the per-group copy result.

    Groups are compared by reading both clips wherever Resolve can be read,
    because a setter's own answer is wrong in both directions: some keys reject
    their own default, and some writes answer True and are dropped.
    """
    rows = []
    if property_keys:
        rows.append(property_check(source, copy, property_keys))
    if "grades" in copied:
        rows.append(grade_check(copied["grades"]))
    if "takes" in copied:
        rows.append(check("takes", copied["takes"].get("state", UNKNOWN)))
    if "markers" in copied:
        rows.append(marker_check(source, copy))
    if "flags" in copied:
        wanted = read(source, "GetFlagList")
        if wanted is UNREAD:
            rows.append(check("flags", UNKNOWN))
        elif wanted:
            got = read(copy, "GetFlagList")
            rows.append(compare("flags", sorted(map(str, wanted)),
                                sorted(map(str, got or [])) if got is not UNREAD else UNREAD))
    if "enabled" in copied:
        wanted, got = read(source, "GetClipEnabled"), read(copy, "GetClipEnabled")
        rows.append(compare("enabled", None if wanted in (None, UNREAD) else bool(wanted),
                            got if got in (None, UNREAD) else bool(got)))
    if "fusion" in copied:
        wanted = read_int(source, "GetFusionCompCount")
        if wanted != 0:
            row = compare("fusion", wanted, read_int(copy, "GetFusionCompCount"))
            rows.append(row if copied["fusion"].get("success") or row["state"] != OK
                        else check("fusion", FAILED))
    for group in ("clip_color", "voice_isolation", "keyframes"):
        result = copied.get(group)
        if result and not result.get("success") and not result.get("not_exposed"):
            rows.append(check(group, FAILED, reason=result.get("error")))
    return rows
