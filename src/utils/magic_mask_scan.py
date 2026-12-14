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


def stack_layers(setting: Any) -> Optional[int]:
    """The project's nodeStackLayers setting (Resolve returns text) as a count, or None."""
    try:
        count = int(setting)
    except (TypeError, ValueError):
        return None
    return count if count >= 1 else None


def scan(
    timeline: Any, mark_in: Optional[int] = None, mark_out: Optional[int] = None, layers: Optional[int] = None,
) -> Dict[str, Any]:
    """Magic Mask nodes of the enabled video items that touch [mark_in, mark_out].

    `layers` is how many node-stack layers each clip has (see `stack_layers`); None
    reads the first layer only and says so.
    """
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
            where = {"track_index": track, "item_index": index, "name": item.GetName(), "start": start, "end": end}
            look("item", item.GetNodeGraph, where)
            for layer in range(2, (layers or 1) + 1):
                look("item", lambda layer=layer: item.GetNodeGraph(layer), {**where, "layer": layer})
            group = item.GetColorGroup()
            if group:
                groups.setdefault(str(group.GetName()), group)
    for name, group in groups.items():
        look("color_group_pre", group.GetPreClipNodeGraph, {"color_group": name})
        look("color_group_post", group.GetPostClipNodeGraph, {"color_group": name})
    look("timeline", timeline.GetNodeGraph, {"name": timeline.GetName()})
    limits = [
        "Masks inside Fusion compositions are not looked for.",
        "Resolve can report fewer nodes than a graph built on the Color page has, so no hit is not proof of no mask.",
    ]
    if layers is None:
        limits.insert(0, "Resolve did not say how many node-stack layers the clips have; only the first layer was read.")
    return {"items_scanned": scanned, "layers_scanned": layers or 1, "magic_masks": hits,
            "unreadable": unreadable, "limits": limits}
