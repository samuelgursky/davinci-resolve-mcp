"""Is the project open in Resolve the one the control panel shows?

The panel keeps its own project: it can show one project's analysis while
another is open in Resolve. Anything it does to Resolve, or reads from it, has
to be about the project on screen.
"""
from __future__ import annotations

import os
from typing import Any, Callable, Dict, Optional

# Where the panel starts when Resolve has no project to take up yet.
PLACEHOLDER_ID = "dashboard"

# Requests that are not about one project, or that choose it.
PROJECT_FREE_PATHS = ("/api/session", "/api/boot", "/api/projects", "/api/context", "/api/update",
                      "/api/restart_needed", "/api/mcp", "/api/launch", "/api/docs", "/api/doc_asset",
                      "/api/setup", "/api/browse")


def _same_folder(one: Any, other: Any) -> bool:
    if not one or not other:
        return False
    return os.path.normcase(os.path.realpath(str(one))) == os.path.normcase(os.path.realpath(str(other)))


def names_another_project(path: str, named_root: Optional[str], shown_root: str) -> bool:
    """Was this request made for a project the panel no longer shows?

    A request that names no project is left alone: other programs use these
    routes too.
    """
    if not named_root or any(path == free or path.startswith(free + "/") for free in PROJECT_FREE_PATHS):
        return False
    return not _same_folder(named_root, shown_root)


def is_shown_project(shown: Dict[str, Any], open_id: Optional[str], open_root: Callable[[], Optional[str]]) -> bool:
    """Compare by Resolve's own id; without one, by the analysis folder each would use."""
    shown_id = shown.get("project_id")
    if shown_id and shown_id != PLACEHOLDER_ID and open_id:
        return str(shown_id) == str(open_id)
    return _same_folder(open_root(), shown.get("project_root"))


def other_project_message(shown_name: Any, open_name: Any) -> str:
    return (f'Resolve has "{open_name}" open, but this panel shows "{shown_name}". Choose "{open_name}" in the '
            f'project menu, or open "{shown_name}" in Resolve.')
