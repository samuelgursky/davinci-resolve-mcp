"""Turn the names and ids a caller gives into Resolve objects: exactly those, or an error."""

from typing import Any, Dict, List, Optional, Tuple

ROOT_NAMES = ("master", "root")


def _folders(media_pool) -> List[Tuple[Any, str]]:
    """Every bin with its path from Master, parents first."""
    root = media_pool.GetRootFolder() if media_pool else None
    out, stack = [], [(root, "Master")] if root else []
    while stack:
        folder, path = stack.pop()
        out.append((folder, path))
        stack.extend((sub, f"{path}/{sub.GetName()}") for sub in reversed(folder.GetSubFolderList() or []))
    return out


def clip_by_name(media_pool, name: str) -> Tuple[Any, Optional[str]]:
    """(clip, None), or (None, why). Two clips of one name are refused, not guessed between."""
    found = [(clip, path) for folder, path in _folders(media_pool)
             for clip in (folder.GetClipList() or []) if clip.GetName() == name]
    if len(found) == 1:
        return found[0][0], None
    if not found:
        return None, f"Clip '{name}' not found in Media Pool"
    listed = "; ".join(f"{clip.GetUniqueId()} in {path}" for clip, path in found[:20])
    return None, (f"{len(found)} clips are named '{name}', so the name does not say which one: {listed}. "
                  "Nothing was changed. Use the tool that takes a clip_id, or rename the clip.")


def _folder_matches(folders, name: str) -> List[Tuple[Any, str]]:
    alias = name.strip("/").lower() in ROOT_NAMES
    return [(folder, path) for folder, path in folders
            if path in (name.strip("/"), f"Master/{name.strip('/')}")
            or folder.GetName() == name
            or (alias and (path == "Master" or folder.GetName().lower() == name.strip("/").lower()))]


def folder_by_name(media_pool, name: str, _folder_list=None) -> Tuple[Any, Optional[str]]:
    """(bin, None), or (None, why). Takes a name that only one bin has, or a path from Master."""
    folders = _folders(media_pool) if _folder_list is None else _folder_list
    found = _folder_matches(folders, str(name))
    if len(found) > 1 and "/" in str(name):
        exact = [row for row in found if row[1] == str(name).strip("/")]
        found = exact or found
    if len(found) == 1:
        return found[0][0], None
    if not found:
        return None, f"Folder '{name}' not found in Media Pool"
    listed = "; ".join(f"{path} ({folder.GetUniqueId()})" for folder, path in found[:20])
    return None, (f"'{name}' could be {len(found)} folders: {listed}. Nothing was changed. "
                  "Give the path from Master, or rename the folder.")


def folder_ids_by_names(media_pool, names: Any) -> Tuple[Optional[List[str]], Optional[Dict[str, Any]]]:
    """(ids, None) when every name is one bin, else (None, error). All or nothing."""
    if not isinstance(names, list) or not names:
        return None, {"success": False, "error": "folder_names must be a non-empty list of folder names or paths"}
    folders, ids, problems = _folders(media_pool), [], []
    for name in names:
        folder, problem = folder_by_name(media_pool, name, folders)
        if problem:
            problems.append(problem)
        elif folder.GetUniqueId() not in ids:
            ids.append(folder.GetUniqueId())
    if problems:
        return None, {"success": False, "error": " ".join(problems) + " Nothing was changed."}
    return ids, None


def track_items_by_ids(timeline, clip_ids: Any, track_type: str, track_index: int
                       ) -> Tuple[Optional[List[Any]], Optional[Dict[str, Any]]]:
    """(items, None) when every id is on that track, else (None, error). All or nothing."""
    if not isinstance(clip_ids, list) or not clip_ids:
        return None, {"success": False, "error": "clip_ids must be a non-empty list of timeline item unique IDs"}
    wanted = list(dict.fromkeys(str(cid) for cid in clip_ids))
    on_track = {item.GetUniqueId(): item for item in (timeline.GetItemListInTrack(track_type, track_index) or [])}
    missing = [cid for cid in wanted if cid not in on_track]
    if missing:
        return None, {
            "success": False,
            "error": (f"{len(missing)} of {len(wanted)} clip_ids are not on {track_type} track {track_index}: "
                      f"{', '.join(missing)}. Nothing was changed."),
            "unresolved_clip_ids": missing,
        }
    return [on_track[cid] for cid in wanted], None


def every_color(color: Optional[str]) -> str:
    """Resolve's own word for "every colour" where a caller gave none. It ignores ''."""
    return color or "All"


def reel_name_ignored(clip, values: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """An error when Resolve accepted a 'Reel Name' it did not store, else None."""
    if "Reel Name" not in values:
        return None
    try:
        stored = clip.GetClipProperty("Reel Name")
    except Exception:
        return None
    if str(stored or "").strip() == str(values["Reel Name"] or "").strip():
        return None
    return {"success": False, "code": "SILENT_WRITE_FAILURE",
            "error": f"Resolve accepted 'Reel Name' but did not store it; it still reads {str(stored or '')!r}. "
                     "The project setting 'Assist using reel names from the:' (General Options) makes "
                     "Resolve ignore scripted reel names. Turn it off and try again."}
