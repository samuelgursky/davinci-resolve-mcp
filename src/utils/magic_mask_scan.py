"""Find clips whose grade uses Magic Mask, before rendering them (issue #430).

A render of a clip whose Magic Mask was never tracked can fail with "Unable to
load project". The API does not say whether a mask has been tracked, so this
lists every Magic Mask in the range for someone to check.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple


def _masks_in_graph(graph: Any) -> Tuple[List[Dict[str, Any]], int]:
    """(nodes using Magic Mask, node count) of one graph."""
    count = int(graph.GetNumNodes() or 0)
    found = []
    for index in range(1, count + 1):
        tools = [str(tool) for tool in graph.GetToolsInNode(index) or []]
        if any("magic mask" in tool.lower() for tool in tools):
            found.append({"node_index": index, "label": graph.GetNodeLabel(index) or "", "tools": tools})
    return found, count


def scan(timeline: Any, mark_in: Optional[int] = None, mark_out: Optional[int] = None) -> Dict[str, Any]:
    """Magic Mask nodes of the enabled video items that touch [mark_in, mark_out]."""
    hits: List[Dict[str, Any]] = []
    unreadable: List[Dict[str, Any]] = []
    scanned = 0
    groups: Dict[str, Any] = {}

    def look(graph_name: str, getter: Any, where: Dict[str, Any]) -> None:
        try:
            graph = getter()
            nodes = _masks_in_graph(graph)[0] if graph else []
        except Exception as exc:
            unreadable.append({**where, "graph": graph_name, "error": str(exc)})
            return
        if nodes:
            hits.append({**where, "graph": graph_name, "nodes": nodes})

    for track in range(1, int(timeline.GetTrackCount("video") or 0) + 1):
        if timeline.GetIsTrackEnabled("video", track) is False:
            continue
        for index, item in enumerate(timeline.GetItemListInTrack("video", track) or []):
            start, end = int(item.GetStart()), int(item.GetEnd())  # end is exclusive
            if (mark_in is not None and end <= mark_in) or (mark_out is not None and start > mark_out):
                continue
            if item.GetClipEnabled() is False:
                continue
            scanned += 1
            look("item", item.GetNodeGraph, {"track_index": track, "item_index": index, "name": item.GetName(),
                                             "start": start, "end": end})
            group = item.GetColorGroup()
            if group:
                groups.setdefault(str(group.GetName()), group)
    for name, group in groups.items():
        look("color_group_pre", group.GetPreClipNodeGraph, {"color_group": name})
        look("color_group_post", group.GetPostClipNodeGraph, {"color_group": name})
    look("timeline", timeline.GetNodeGraph, {"name": timeline.GetName()})
    return {"items_scanned": scanned, "magic_masks": hits, "unreadable": unreadable}
