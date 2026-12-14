"""Whether asking Resolve which tools a node holds can crash it.

Graph.GetToolsInNode crashed Resolve 19.1.3 on some graphs, natively, so no
``except`` helps. Which graphs is not known, and neither is whether 20.x is
affected, so only 21 and later are read without being asked to.
"""
from __future__ import annotations

from typing import Any, Optional

FIRST_SAFE_MAJOR = 21
OVERRIDE_PARAM = "allow_node_scan"
REFUSED = "NODE_SCAN_CAN_CRASH"
REMEDIATION = f"Save the project, then pass {OVERRIDE_PARAM}=true to read them anyway."


def crash_risk(resolve: Any) -> Optional[str]:
    """Why GetToolsInNode must not be called on this build, or None when it may be."""
    try:
        major = int((resolve.GetVersion() or [0])[0])
    except Exception:
        major = 0
    if major >= FIRST_SAFE_MAJOR:
        return None
    return f"Reading node tools can crash Resolve {major or '(version unreadable)'}"
