"""Marker moves and replacements, and the check that a marker selector names something."""

from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from src.utils import replace_item


def empty_selector_error(value: Any, name: str, *, hint: str = "") -> Optional[str]:
    """Why `value` may not be used to pick markers, or None.

    Resolve matches an empty custom data against markers that carry none, and an
    empty color has been read as "every marker". Neither is a choice.
    """
    if value is not None and str(value).strip():
        return None
    return f"{name} is empty, so it does not say which markers are meant; nothing was changed" + hint


COLOR_HINT = ". Pass a marker color, or 'All' for every marker"


def find_by_custom_data(target: Any, custom_data: str) -> Optional[Tuple[int, Dict[str, Any]]]:
    """Return a unique match only. Several frames can carry identical custom data."""
    markers = replace_item.read(target, "GetMarkers")
    found = None
    for frame, data in (markers.items() if isinstance(markers, dict) else ()):
        if isinstance(data, dict) and (data.get("customData") or data.get("custom_data")) == custom_data:
            if found is not None:
                return None
            found = int(frame), data
    return found


def move_markers(source: Any, target: Any, pairs: Sequence[Tuple[int, int, bool]],
                 expected: Optional[Dict[int, Tuple]] = None) -> List[Dict[str, Any]]:
    """Delete each source marker whose copy is on the target and reads back equal.

    `pairs` is (source frame, target frame, the target accepted the copy). The
    source and target may be one object. `expected` maps source frames to the
    marker wanted on the target when that is not the source's own. Returns
    `replace_item.settle` outcomes.
    """
    wanted = expected or replace_item.marker_rows(replace_item.read(source, "GetMarkers")) or {}
    arrived = replace_item.marker_rows(replace_item.read(target, "GetMarkers"))
    replacements = []
    for source_frame, target_frame, accepted in pairs:
        if not accepted:
            row = replace_item.check("marker", replace_item.FAILED, reason="AddMarker was refused")
        elif arrived is None or source_frame not in wanted:
            row = replace_item.check("marker", replace_item.UNKNOWN)
        else:
            row = replace_item.compare("marker", wanted[source_frame], arrived.get(target_frame))
        replacements.append(replace_item.Replacement(
            originals=[(source, source_frame)],
            copies=[(target, target_frame)] if accepted else [], checks=[row]))

    def gone(marker):
        return _all_gone([marker])

    def delete(markers):
        answers = [replace_item.did(owner, "DeleteMarkerAtFrame", frame) for owner, frame in markers]
        return all(answers) and _all_gone(markers) is True

    return replace_item.settle(
        replacements, delete=delete, remove=delete, gone=gone,
        describe=lambda marker: {"frame": marker[1], "on": replace_item.read(marker[0], "GetName")})


def _all_gone(markers) -> Optional[bool]:
    """Whether none of (owner, frame) is there any more; one readback per owner."""
    owners = {id(owner): owner for owner, _ in markers}
    rows = {key: replace_item.marker_rows(replace_item.read(owner, "GetMarkers"))
            for key, owner in owners.items()}
    if None in rows.values():
        return None
    return all(frame not in rows[id(owner)] for owner, frame in markers)


def replace_by_custom_data(target: Any, marker: Dict[str, Any],
                           add: Callable[[Any, Dict[str, Any]], Dict[str, Any]]) -> Dict[str, Any]:
    """Put `marker` in place of the one that carries the same custom data.

    Two markers cannot share a frame. When the new one goes elsewhere it is added
    first and the old one deleted after; on the same frame the old one has to go
    first, and is put back if the new one is refused. `add` is the AddMarker wrapper.
    """
    found = find_by_custom_data(target, marker["custom_data"])
    if found is None:
        return {"success": False,
                "reason": "GetMarkers did not return exactly one marker with this custom data. Nothing was changed."}
    frame, data = found
    old = {"frame": frame, "color": data.get("color", "Blue"), "name": data.get("name", ""),
           "note": data.get("note", ""), "duration": data.get("duration", 1),
           "custom_data": marker["custom_data"]}
    if frame != int(marker["frame"]):
        result = add(target, marker)
        if not result.get("success"):
            return {"success": False, "old_marker_restored": True, "add_result": result,
                    "reason": "The new marker could not be added. The old one was never removed."}
        new_frame = int(marker["frame"])
        outcome, = move_markers(target, target, [(frame, new_frame, True)],
                                {frame: replace_item.marker_rows({new_frame: marker})[new_frame]})
        if outcome["deleted"]:
            return result
        return {"success": False, "reason": replace_item.describe_outcome(outcome),
                "left_on_clip": outcome["left_on_timeline"]}
    if not replace_item.did(target, "DeleteMarkerAtFrame", frame):
        return {"success": False, "reason": "Resolve did not delete the existing marker; nothing was changed"}
    result = add(target, marker)
    if result.get("success"):
        return result
    restored = bool(add(target, old).get("success"))
    return {"success": False, "old_marker_restored": restored, "add_result": result,
            "reason": "The new marker could not be added. " + (
                "The old one was put back." if restored else
                "The old one was deleted and could not be put back; old_marker holds it."),
            **({} if restored else {"old_marker": old})}
