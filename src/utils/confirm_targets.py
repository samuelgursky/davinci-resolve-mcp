"""What a confirm token was issued for: the exact objects and files a change would touch.

Many actions find their target by position ("item 0 on V1") or by the current Media
Pool selection, so the same params can name another clip a minute later. The preview
therefore freezes what the params resolved to, the token is bound to it, and the
confirming call resolves again and is refused when the two differ.

A target is compared by its unique id and the facts in `_COMPARED`. Names are kept for
the message only: renaming a clip does not make it another clip. An object whose id
cannot be read is unknown, never "the same one", so it cannot be confirmed.
"""

from __future__ import annotations

import hashlib
import os
import stat
from typing import Any, Callable, Dict, Iterable, List, Optional

KIND = "confirm_targets"
_COMPARED = ("role", "kind", "id", "track", "start", "duration", "file_path", "contents")
#: Rows echoed in a preview. The binding always covers every row.
MAX_SHOWN = 50
#: Grades, LUTs and scripts are far smaller; a larger file is bound by size and time.
_MAX_HASHED_BYTES = 64 << 20


def _read(fn: Callable[[], Any]) -> Any:
    try:
        value = fn()
    except Exception:
        return None
    return value if isinstance(value, (str, int, float)) and not isinstance(value, bool) else None


def object_id(obj: Any) -> Optional[str]:
    """The object's unique id, or None when it has none that can be read."""
    value = _read(lambda: obj.GetUniqueId())
    return None if value is None or str(value).strip() in ("", "None") else str(value)


def ref(obj: Any) -> Optional[Dict[str, str]]:
    """{"name", "id"} of a project or timeline, or None when its id cannot be read."""
    uid = object_id(obj)
    return None if uid is None else {"name": str(_read(lambda: obj.GetName()) or "?"), "id": uid}


def _track(item: Any) -> Optional[str]:
    try:
        kind, index = item.GetTrackTypeAndIndex()
        return f"{str(kind).lower()}:{int(index)}"
    except Exception:
        return None


def timeline_item(item: Any, *, role: str = "target") -> Dict[str, Any]:
    return {
        "role": role, "kind": "timeline_item", "id": object_id(item),
        "name": _read(lambda: item.GetName()), "track": _track(item),
        "start": _read(lambda: item.GetStart()), "duration": _read(lambda: item.GetDuration()),
    }


def clip(media: Any, *, role: str = "target") -> Dict[str, Any]:
    return {
        "role": role, "kind": "media_pool_clip", "id": object_id(media),
        "name": _read(lambda: media.GetName()),
        "file_path": _read(lambda: media.GetClipProperty("File Path")),
    }


def timeline(tl: Any, *, role: str = "target") -> Dict[str, Any]:
    return {"role": role, "kind": "timeline", "id": object_id(tl), "name": _read(lambda: tl.GetName())}


def folder(bin_: Any, *, role: str = "target", recursive: bool = True) -> Dict[str, Any]:
    """A bin, with the ids of everything in it (None where unreadable): what deleting it removes."""
    contents: List[Optional[str]] = []
    stack, seen = [bin_], set()
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        for getter in ("GetClipList", "GetSubFolderList"):
            if getter == "GetSubFolderList" and not recursive:
                continue
            try:
                children = getattr(current, getter)() or []
                children = list(children)
            except Exception:
                contents.append(None)
                continue
            contents.extend(object_id(child) for child in children)
            if getter == "GetSubFolderList":
                stack.extend(children)
    return {"role": role, "kind": "folder", "id": object_id(bin_),
            "name": _read(lambda: bin_.GetName()), "contents": sorted(contents, key=str)}


def file(path: Any) -> Dict[str, Any]:
    """Path and content hash of a file the change reads or replaces."""
    row: Dict[str, Any] = {"path": str(path), "sha256": None}
    try:
        # Only a regular file is opened: a pipe or device named here would never end.
        info = os.stat(path)
        if not stat.S_ISREG(info.st_mode):
            return row
        if info.st_size > _MAX_HASHED_BYTES:
            return {**row, "size": info.st_size, "modified_ns": info.st_mtime_ns}
        with open(path, "rb") as handle:
            return {**row, "sha256": hashlib.sha256(handle.read(_MAX_HASHED_BYTES + 1)).hexdigest()}
    except (OSError, TypeError, ValueError):
        return row


def frozen(targets: Iterable[Dict[str, Any]] = (), *, files: Iterable[Any] = (),
           **facts: Any) -> Dict[str, Any]:
    """The state a token is bound to. `facts` are other values that must not move."""
    rows = [file(path) for path in dict.fromkeys(str(f) for f in files if f)]
    return {"kind": KIND, "targets": list(targets), "files": rows, "facts": facts}


def is_frozen(state: Any) -> bool:
    return isinstance(state, dict) and state.get("kind") == KIND


def comparable(state: Dict[str, Any]) -> Dict[str, Any]:
    """`state` without the fields that only describe a target, in a fixed order."""
    rows = [{k: row[k] for k in _COMPARED if k in row} for row in state["targets"]]
    return {**state, "targets": sorted(rows, key=repr)}


def unknown_targets(state: Any) -> List[Dict[str, Any]]:
    """Targets that cannot be pinned down: no id, or a bin with contents that cannot be read."""
    if not is_frozen(state):
        return []
    return [row for row in state["targets"] if not row.get("id") or None in row.get("contents", ())]


def shown(state: Dict[str, Any]) -> Dict[str, Any]:
    """The part of the frozen list a preview carries."""
    rows = []
    for row in state["targets"][:MAX_SHOWN]:
        row = dict(row)
        if "contents" in row:
            row["contents"] = len(row["contents"])
        rows.append(row)
    return {"count": len(state["targets"]), "targets": rows,
            "files": state["files"][:MAX_SHOWN]}


def _label(row: Dict[str, Any]) -> str:
    name = row.get("name")
    return f"{str(row['kind']).replace('_', ' ')} {name!r}" if name else f"{row['kind']} {row.get('id')}"


_FIELD_WORDS = {"track": "track", "start": "start", "duration": "duration", "file_path": "file"}


def describe_change(before: Any, after: Any) -> List[str]:
    """What differs between two frozen lists, one plain sentence each."""
    if not is_frozen(before) or not is_frozen(after):
        return []
    out: List[str] = []
    old = {(r["role"], r["kind"], r.get("id")): r for r in before["targets"]}
    new = {(r["role"], r["kind"], r.get("id")): r for r in after["targets"]}
    for key, row in old.items():
        now = new.get(key)
        if now is None:
            out.append(f"{_label(row)} is no longer selected by these params")
            continue
        for field, word in _FIELD_WORDS.items():
            if row.get(field) != now.get(field):
                out.append(f"{_label(row)}: {word} was {row.get(field)}, is now {now.get(field)}")
        if row.get("contents") != now.get("contents"):
            out.append(f"{_label(row)}: its contents changed "
                       f"({len(row.get('contents') or [])} entries, now {len(now.get('contents') or [])})")
    for key, row in new.items():
        if key not in old:
            out.append(f"{_label(row)} was not in the preview" if row.get("id")
                       else f"a {row['kind'].replace('_', ' ')} has no id that can be read")
    old_files = {f["path"]: f for f in before["files"]}
    new_files = {f["path"]: f for f in after["files"]}
    for path in dict.fromkeys([*old_files, *new_files]):
        if path not in new_files or path not in old_files:
            out.append(f"file {path} is {'new' if path not in old_files else 'no longer used'}")
        elif old_files[path] != new_files[path]:
            out.append(f"file {path} has different contents")
    for fact in dict.fromkeys([*before["facts"], *after["facts"]]):
        if before["facts"].get(fact) != after["facts"].get(fact):
            out.append(f"{fact.replace('_', ' ')} changed")
    return out
