"""Which graph a .drx apply really changed, for callers that hold only the item.

`Graph.ApplyGradeFromDRX` returns True whether the grade lands in the clip's graph,
in its color group's, or in the timeline's (api_truth, "grade lands in another graph").
"""

from typing import Any, Callable, Dict, List, Optional, Tuple


def graph_state(graph: Any) -> Optional[List[Tuple[Any, Any]]]:
    """(label, LUT) of every node, or None when the graph cannot be read.

    Not GetToolsInNode: it crashes Resolve 19.1.3 on some graphs.
    """
    try:
        return [(graph.GetNodeLabel(index), graph.GetLUT(index))
                for index in range(1, int(graph.GetNumNodes() or 0) + 1)]
    except Exception:
        return None


def apply_to_item(item: Any, timeline: Any, apply: Callable[[], Any]) -> Dict[str, Any]:
    """Run `apply()` for the item's own graph and say if another graph changed instead.

    {"success"}, plus {"changed_graphs", "error"} when the grade landed elsewhere.
    """
    getters = {"item": lambda: item.GetNodeGraph(), "timeline": lambda: timeline.GetNodeGraph()}
    try:
        group = item.GetColorGroup()
    except Exception:
        group = None
    if group:
        getters["color_group_pre"] = lambda: group.GetPreClipNodeGraph()
        getters["color_group_post"] = lambda: group.GetPostClipNodeGraph()

    def read() -> Dict[str, Any]:
        out = {}
        for name, getter in getters.items():
            try:
                out[name] = graph_state(getter())
            except Exception:
                out[name] = None
        return out

    before = read()
    native = bool(apply())
    after = read()
    changed = [name for name in getters
               if before[name] is not None and after[name] is not None and before[name] != after[name]]
    if changed and "item" not in changed:
        return {"success": False, "changed_graphs": changed,
                "error": f"The grade went to the {', '.join(changed)} graph, not the clip's own. Check the "
                         "graph dropdown in the Node Editor on the Color page, and restore the changed "
                         "graph from a still or a grade version before trying again."}
    return {"success": native}
