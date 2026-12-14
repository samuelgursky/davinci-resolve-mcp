"""Did a list of ids resolve completely? Acting on the part that did looks like success."""

from typing import Any, Iterable, List


def missing_ids(wanted: Iterable[Any], found: Iterable[Any]) -> List[str]:
    """The ids in `wanted` that belong to none of the Resolve objects in `found`."""
    have = {obj.GetUniqueId() for obj in found}
    return [str(uid) for uid in dict.fromkeys(wanted) if uid not in have]


def not_found_text(missing: List[str], what: str) -> str:
    return f"{what} not found: {', '.join(missing)}. Nothing was changed; pass only ids that still exist."
