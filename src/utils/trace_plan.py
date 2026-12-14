"""Rules for landing a color_trace plan on live clips (timeline_item_color.apply_trace_plan)."""

from __future__ import annotations

import math
from typing import Any, Dict, Iterable, List, Optional, Tuple


def finite(value: Any) -> Optional[float]:
    """A real number, or None. NaN compares false with everything, so it would pass a `<` gate."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return value


def limits(p: Dict[str, Any]) -> Tuple[float, int, Optional[str]]:
    """(min_confidence, start_tolerance, problem) from the caller's params."""
    try:
        confidence = float(p.get("min_confidence", 0.8))
        tolerance = int(p.get("start_tolerance", 0))
    except (TypeError, ValueError, OverflowError):
        return 0.8, 0, "min_confidence must be a number from 0 to 1 and start_tolerance a whole number of frames"
    if not 0 <= confidence <= 1:
        return 0.8, 0, "min_confidence must be a number from 0 to 1"
    if tolerance < 0:
        return 0.8, 0, "start_tolerance must be 0 or more frames"
    return confidence, tolerance, None


def candidate_rows(candidates: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [{k: c[k] for k in ("track_index", "item_index", "id", "duration")} for c in candidates]


def drop_shared_targets(rows: List[Dict[str, Any]]) -> None:
    """Skip every entry whose live clip another entry also resolved to: neither is known to be right."""
    by_place: Dict[Any, List[Dict[str, Any]]] = {}
    for row in rows:
        if row["status"] == "apply":
            by_place.setdefault((row["live"]["track_index"], row["live"]["item_index"]), []).append(row)
    for shared in by_place.values():
        if len(shared) > 1:
            for row in shared:
                row["status"], row["reason"] = "skip", "duplicate_live_target"


def bound_rows(to_apply: Iterable[Dict[str, Any]]) -> Iterable[Dict[str, Any]]:
    """Target rows for confirm_targets.frozen, from values already read off the timeline."""
    for row in to_apply:
        live = row["live"]
        yield {"role": "target", "kind": "timeline_item", "id": live.get("id"), "name": row["target"].get("name"),
               "track": f"video:{live.get('track_index')}", "start": live.get("start"),
               "duration": live.get("duration")}
