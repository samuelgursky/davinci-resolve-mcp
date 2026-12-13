"""Swap one timeline item for an alternate without a moment where neither exists.

Resolve cannot replace an item's media and keep its place, so a swap deletes and
re-appends. Everything that can fail is tried first: the target is checked
against the plan, the alternate is found, and it is placed for real on a
temporary track, and read back: the slot's own start and length, the planned
media, the planned first frame. Only then is anything deleted, and only whole
items that lie inside the slot, named by id. The
temporary copy stays until the swap has landed, because it also carries the
outgoing item's look across.

`host` is the server module; see edit_executor.
"""

from __future__ import annotations

import contextlib
from typing import Any, Dict, List, Optional, Tuple

from src.utils import edit_ripple, replace_item


class SwapRefused(Exception):
    def __init__(self, error: Dict[str, Any]):
        super().__init__("swap refused")
        self.error = error


def _item_row(host: Any, item: Any, kind: str, index: int) -> Dict[str, Any]:
    return {"timeline_item_id": host._safe_timeline_item_id(item), "name": host._safe_timeline_item_name(item),
            "track_type": kind, "track_index": index,
            "start": host._frame_int(item.GetStart()), "end": host._frame_int(item.GetEnd())}


def linked_audio(host: Any, tl: Any, target: Any, start: int, end: int) -> Tuple[List[Tuple[int, Any]], str]:
    """([(track index, audio item)], note): the sound that belongs to the target."""
    tracks, note = host._edit_engine_linked_audio_tracks(tl, target, start, end)
    if not tracks:
        return [], note
    linked = host._edit_engine_linked_ids(target)
    media_id = host._safe_media_pool_item_id(host._timeline_item_media_pool_item(target))
    found = []
    for index in tracks:
        for item in tl.GetItemListInTrack("audio", index) or []:
            a, b = host._frame_int(item.GetStart()), host._frame_int(item.GetEnd())
            if a is None or b is None or a >= end or b <= start:
                continue
            if (host._safe_timeline_item_id(item) in linked if linked is not None
                    else host._safe_media_pool_item_id(host._timeline_item_media_pool_item(item)) == media_id):
                found.append((index, item))
    return found, note


def preflight(host: Any, proj: Any, tl: Any, plan: Dict[str, Any], alternate: Dict[str, Any],
              *, keep_audio: bool) -> Dict[str, Any]:
    """Everything a swap needs, read only. Raises SwapRefused when it cannot work."""
    def refuse(message: str, code: str, remediation: str, state: Optional[Dict[str, Any]] = None,
               category: str = "precondition"):
        raise SwapRefused(host._err(message + " Nothing was changed.", code=code, category=category,
                                    retryable=False, remediation=remediation, state=state))

    block = plan.get("item") or {}
    try:
        start, end = int(block["timeline_start_frame"]), int(block["timeline_end_frame"])
        track = int(block.get("track_index") or 1)
    except (KeyError, TypeError, ValueError):
        refuse("The swap plan's item has no readable slot frames.", "PLAN_INVALID", "Run plan_swap again.")
    slot = {"track": f"V{track}", "start": start, "end": end, "item_name": block.get("item_name")}
    target = host._edit_engine_find_slot_item(tl, track, start, end)
    if target is None:
        refuse("The slot no longer holds one item with the planned start and end.", "PLAN_STALE",
               "Run plan_swap again on the timeline as it is now.", {"slot": slot})
    media = host._timeline_item_media_pool_item(target)
    media_id = host._safe_media_pool_item_id(media)
    if block.get("media_ref") and media_id != str(block["media_ref"]):
        refuse("A different clip is in the slot now.", "PLAN_STALE",
               "Run plan_swap again on the timeline as it is now.", {"slot": slot})

    mp = proj.GetMediaPool()
    replacement = host._find_clip(mp.GetRootFolder(), alternate.get("resolve_clip_id")) if mp else None
    if not replacement:
        refuse(f"The alternate '{alternate.get('clip_name')}' is not in this project's Media Pool.",
               "ALTERNATE_NOT_FOUND", "Pick another alternate_index, or import the clip and plan again.")
    frames = alternate.get("source_frame_range") or []
    if len(frames) != 2 or int(frames[1]) <= int(frames[0]):
        refuse("The alternate has no readable source range.", "PLAN_INVALID", "Run plan_swap again.")

    audio, note = linked_audio(host, tl, target, start, end)
    swap_audio = False
    if audio and not keep_audio:
        own = [(i, a) for i, a in audio
               if host._safe_media_pool_item_id(host._timeline_item_media_pool_item(a)) == media_id]
        if len(own) != len(audio):
            note = ("The item's linked sound comes from another file, so it was left alone and only the "
                    "picture was swapped.")
        else:
            past = [_item_row(host, a, "audio", i) for i, a in audio
                    if host._frame_int(a.GetStart()) < start or host._frame_int(a.GetEnd()) > end]
            if past:
                refuse("The item's linked sound runs past the slot. Resolve can only delete whole items, so "
                       "swapping it would also remove sound under the neighbouring shots.",
                       "LINKED_AUDIO_PAST_SLOT",
                       "Pass keep_audio=true to swap the picture and leave all the sound as it is.",
                       {"slot": slot, "audio_items": past})
            swap_audio = True
    elif audio:
        note = "keep_audio: only the picture was swapped."
    elif not note:
        note = "no linked audio found for the target item"

    touched = [("video", track)] + ([("audio", i) for i, _ in audio] if swap_audio else [])
    locked = host._timeline_locked_tracks(tl, touched)
    if locked:
        raise SwapRefused(host._track_locked_refusal(locked, "execute_swap"))
    removing = [(target, "video", track)] + ([(a, "audio", i) for i, a in audio] if swap_audio else [])
    rows = [_item_row(host, item, kind, index) for item, kind, index in removing]
    if not all(row["timeline_item_id"] for row in rows):
        refuse("Resolve did not give an id for every item that would be replaced.", "ITEM_ID_UNREADABLE",
               "Retry once Resolve is idle.", {"slot": slot, "items": rows}, "resolve_api_failed")
    return {
        "start": start, "end": end, "track": track, "target": target, "media": media, "media_id": media_id,
        "replacement": replacement, "frames": [int(frames[0]), int(frames[1])],
        "audio": audio if swap_audio else [], "audio_note": note, "slot": slot,
        "would_remove": rows,
    }


def recovery(host: Any, project_root: str, tl: Any) -> Dict[str, Any]:
    """Where the timeline as it was before this call can be found."""
    name = None
    try:
        versions = host._timeline_versioning.list_timeline_versions(
            project_root=project_root, timeline_name=tl.GetName())
        name = versions[-1].get("archived_timeline_name") if versions else None
    except Exception as exc:
        host.logger.warning("could not look up the archived version: %s", exc)
    return {"archived_name": name,
            "how": ("Open that timeline in the Archive bin, or use timeline_versioning(action='rollback')."
                    if name else "No archived version was found; use Undo in Resolve.")}


def _source_info(host: Any, item: Any, media: Any, start: int, track: int, kind: int,
                 fps: Any) -> Dict[str, Any]:
    """clipInfo that puts an existing item back as it was."""
    media_fps = host._media_item_source_fps(media) or fps
    length = host._frame_int(item.GetEnd()) - host._frame_int(item.GetStart())
    first = int(host._source_start_in_media_frames(item, kind, media_fps, fps) or 0)
    return {"mediaPoolItem": media, "startFrame": first,
            "endFrame": first + edit_ripple.source_length(length, media_fps, fps),
            "recordFrame": start, "trackIndex": track, "mediaType": kind}


def perform(host: Any, proj: Any, tl: Any, ready: Dict[str, Any], *, project_root: str, resolve: Any,
            inherit: bool) -> Dict[str, Any]:
    """Place, check, carry the look, delete, place again. Returns success or a recovery."""
    mp = proj.GetMediaPool()
    fps, fps_err = host._timeline_fps(tl)
    if fps_err:
        return fps_err
    start, track, target = ready["start"], ready["track"], ready["target"]
    duration = ready["end"] - start
    new_media = ready["replacement"]
    new_id = host._safe_media_pool_item_id(new_media)
    ratio = (host._media_item_source_fps(new_media) or fps) / fps
    picture = {"mediaPoolItem": new_media, "startFrame": ready["frames"][0], "endFrame": ready["frames"][1],
               "recordFrame": start, "mediaType": 1}
    original = _source_info(host, target, ready["media"], start, track, 1, fps)
    sounds = [(index, host._frame_int(item.GetStart()), host._frame_int(item.GetEnd()),
               _source_info(host, item, host._timeline_item_media_pool_item(item),
                            host._frame_int(item.GetStart()), index, 2, fps))
              for index, item in ready["audio"]]
    wanted = {"start": start, "duration": duration, "source_start": picture["startFrame"],
              "media_pool_item_id": new_id}
    look_keys = [key for group in host._SLIP_COPY_GROUPS for key in host._DUPLICATE_COPY_PROPERTY_KEYS.get(group, ())]
    lost: set = set()
    steps: Dict[str, Any] = {}

    def append(info: Dict[str, Any]):
        return host._slip_append(mp, tl, info, duration=duration, ratio=ratio, resolve=resolve)

    def delete(items: List[Any]) -> bool:
        return bool(host._timeline_delete_clips_verified(tl, items, False, resolve=resolve))

    def carry(source: Any, onto: Any, step: str) -> None:
        steps[f"grades_{step}"] = host._copy_grades_checked(source, onto, resolve)
        steps[f"properties_{step}"] = host._copy_duplicate_item_state(source, onto, list(host._SLIP_COPY_GROUPS))
        look = replace_item.property_check(source, onto, look_keys)
        lost.update(look.get("mismatches", ["unreadable"] if look["state"] == replace_item.UNKNOWN else []))

    def placement(item: Any) -> List[Dict[str, Any]]:
        return replace_item.placement_checks(item, host._timeline_item_summary(item), **wanted)

    def failed(message: str, code: str, **extra: Any) -> Dict[str, Any]:
        return {"success": False, "error": message, "code": code, "steps": steps, **extra}

    guard = host._edit_page_for_timeline_edits(resolve) if resolve is not None else contextlib.nullcontext()
    with guard:
        count = host._timeline_track_count(tl, "video")
        if not tl.AddTrack("video") or host._timeline_track_count(tl, "video") != count + 1:
            return failed("Could not add a temporary video track. Nothing was deleted.", "ADD_TRACK_FAILED")
        temp = count + 1

        def drop_temp(item: Any) -> bool:
            return (item is None or delete([item])) and host._drop_temp_track(tl, temp)

        rehearsal, info, steps["rehearsal"] = append({**picture, "trackIndex": temp})
        if rehearsal is None:
            return failed("The alternate could not be placed at the slot's start and length, so the original was "
                          "left where it is.", "SWAP_REHEARSAL_FAILED", temp_track_removed=drop_temp(None))
        checks = placement(rehearsal)
        grade_refused = False
        if inherit:
            carry(target, rehearsal, "to_temp")
            grade_refused = not steps["grades_to_temp"]["success"]
            checks.append(replace_item.check(
                "grades", replace_item.FAILED if grade_refused else replace_item.OK))
        # Last look before anything goes: the items must still be the ones checked.
        doomed = [target] + [item for _, item in ready["audio"]]
        if host._timeline_items_presence(tl, doomed) == "absent":
            return failed("The item is no longer on the timeline.", "PLAN_STALE",
                          temp_track_removed=drop_temp(rehearsal))
        outcome, = host._settle_timeline_replacements(
            tl, [replace_item.Replacement(doomed, [rehearsal], checks)], resolve=resolve)
        if not outcome["deleted"]:
            if outcome["stage"] == "delete" and outcome["copy_removed"] is False and "originals_not_found" in outcome:
                return failed("Resolve deleted only some of the items that had to go, or did not say which are left. "
                              f"The alternate is on the temporary track V{temp}; nothing was placed in the slot.",
                              "SWAP_DELETE_INCOMPLETE",
                              still_there=host._timeline_item_ids(host._timeline_items_by_ids(
                                  tl, [row["timeline_item_id"] for row in ready["would_remove"]])),
                              recovery=recovery(host, project_root, tl))
            message, code = (
                ("Resolve refused to delete the original; the timeline is as it was.", "SWAP_DELETE_FAILED")
                if outcome["stage"] == "delete" else
                ("The outgoing item's grade could not be copied, so the original was left where it is.",
                 "SWAP_GRADE_FAILED") if grade_refused else
                ("The alternate did not land as planned (" + replace_item.describe_unmet(outcome["failed_checks"])
                 + "), so the original was left where it is.", "SWAP_REHEARSAL_FAILED"))
            return failed(message, code, failed_checks=outcome["failed_checks"],
                          left_on_timeline=outcome["left_on_timeline"],
                          temp_track_removed=bool(outcome["copy_removed"]) and drop_temp(None))
        steps["removed"] = len(doomed)

        def restore() -> Dict[str, Any]:
            """Put the original back over whatever the failed swap left in the slot."""
            back = recovery(host, project_root, tl)
            here = set(host._timeline_item_ids([i for i, _ in placed if i is not None]))
            if here:
                delete(host._timeline_items_by_ids(tl, here))
            returned, _info, attempts = host._slip_append(
                mp, tl, original, duration=duration, ratio=(original["endFrame"] - original["startFrame"]) / duration,
                resolve=resolve)
            sound_back = all(bool(host._guarded_append(mp, tl, [sound])) for *_, sound in sounds)
            back["original_media_back_in_slot"] = returned is not None
            back["original_sound_back_in_slot"] = sound_back if sounds else None
            back["attempts"] = attempts
            if returned is not None:
                back["not_restored"] = ("The grade, sizing, effects, transitions and audio links of the original are "
                                        "only on the archived version.")
            return back

        placed: List[Tuple[Any, str]] = []
        final, info, steps["final"] = append({**info, "trackIndex": track})
        placed.append((final, "video"))
        unmet = replace_item.unmet(placement(final)) if final is not None else []
        if final is None or unmet:
            restored = restore()
            return failed("The original was deleted and the alternate could not be placed in its slot"
                          + (f": {replace_item.describe_unmet(unmet)}." if unmet else "."),
                          "SWAP_APPEND_FAILED", failed_checks=unmet, recovery=restored,
                          temp_track_removed=drop_temp(rehearsal))
        audio_placed, new_audio = [], []
        for index, a_start, a_end, old in sounds:
            # The new sound fills exactly what the old sound filled, so it can
            # never run into a neighbour on that track.
            first = info["startFrame"] + int(round((a_start - start) * ratio))
            replied = host._guarded_append(mp, tl, [{
                "mediaPoolItem": new_media, "startFrame": first,
                "endFrame": first + edit_ripple.source_length(a_end - a_start, ratio * fps, fps),
                "recordFrame": a_start, "trackIndex": index, "mediaType": 2}])
            there = [i for i in tl.GetItemListInTrack("audio", index) or []
                     if host._frame_int(i.GetStart()) == a_start
                     and host._safe_media_pool_item_id(host._timeline_item_media_pool_item(i)) == new_id]
            new_audio.extend(there)
            row = {"track": f"A{index}", "placed": bool(there), "append_answered": bool(replied)}
            if not there:
                # A silent alternate must not cost the timeline its sound.
                row["old_sound_put_back"] = bool(host._guarded_append(mp, tl, [old]))
            audio_placed.append(row)
        if new_audio:
            try:
                steps["linked"] = bool(tl.SetClipsLinked([final, *new_audio], True))
            except Exception:
                steps["linked"] = False
        if inherit:
            carry(rehearsal, final, "to_final")
        steps["temp_track_removed"] = drop_temp(rehearsal)

    warnings = []
    silent = [row["track"] for row in audio_placed if not row["placed"]]
    if silent:
        warnings.append(f"The alternate's sound did not land on {', '.join(silent)}: it may have none. The outgoing "
                        "sound was put back where `old_sound_put_back` is true, without its level and fades, "
                        "which are on the archived version.")
    if inherit:
        if not steps["grades_to_final"]["success"]:
            warnings.append("The grade did not reach the new item; check it, or copy it from the archived version.")
        if lost:
            warnings.append(f"Properties that did not carry over: {sorted(lost)}.")
    if steps.get("linked") is False:
        warnings.append("The new picture and sound could not be linked to each other.")
    if not steps["temp_track_removed"]:
        warnings.append(f"The temporary copy on V{temp} could not be removed; delete it by hand.")
    return {
        "success": True,
        "new_items": [_item_row(host, final, "video", track)],
        "audio_placed": audio_placed,
        "steps": steps,
        "warnings": warnings,
    }


def choice(p: Dict[str, Any]) -> Any:
    """The caller's inherit_properties answer, or None when it was not given."""
    return p.get("inherit_properties") if p.get("inherit_properties") is not None else p.get("inheritProperties")


def choice_needed(host: Any, state: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return host._err(
        "execute_swap needs inherit_properties: should the new shot take the outgoing one's look? Nothing was changed.",
        code="INHERIT_PROPERTIES_REQUIRED", category="invalid_input", retryable=False,
        remediation=("Ask the user, then pass inherit_properties=true (copy the grade, transform, crop, composite, "
                     "scaling, zoom, stabilisation, clip colour, flags, markers and enabled state onto the new "
                     "shot) or false (the new shot arrives as it is in the Media Pool)."),
        state=state)


def call_target(host: Any, p: Dict[str, Any]) -> Tuple[Any, Any, Optional[Dict[str, Any]]]:
    """(project, the plan's timeline, None) for a swap about to run, or (None, None, error).

    Decided before the call is locked, archived or run, so all three concern the
    timeline the plan names and a refusal leaves no archived version behind.
    (None, None, None) leaves the report of a bad plan to the action itself.
    """
    from src.utils import edit_executor

    context = host._destructive_versioning_provider()
    if context is None:
        return None, None, None
    _resolve, proj, project_root, _name = context
    plan, err = edit_executor.load_plan(host, host._edit_engine_root(p) or project_root, p, "swap")
    if err:
        return None, None, None
    if choice(p) is None:
        return None, None, choice_needed(host)
    tl, err = edit_executor.plan_timeline(host, proj, plan, p)
    return (None, None, err) if err else (proj, tl, None)
