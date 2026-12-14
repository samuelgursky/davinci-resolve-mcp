"""Run a compound tool's action for a granular tool, so one action has one implementation."""

import inspect
import os
import sys
from typing import Any, Dict, Optional

from src.utils import screen_notes


def _server():
    """The compound server module this process already runs, or a fresh import of it.

    Under `server.py --full` that module is `__main__`. Importing `src.server` there
    would run the whole file a second time, with its own Resolve connection and tokens.
    """
    main = sys.modules.get("__main__")
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "server.py")
    if main is not None and os.path.realpath(getattr(main, "__file__", None) or "") == os.path.realpath(path):
        return main
    import src.server as server
    return server


def _plain(answer: Any) -> Any:
    """A compound answer as granular tools give theirs: the error is a string."""
    if not isinstance(answer, dict):
        return answer
    answer = {key: value for key, value in answer.items() if key != "_operation"}
    error = answer.get("error")
    if isinstance(error, dict):
        answer.update({key: error[key] for key in ("code", "reason", "remediation", "state") if error.get(key)})
        answer["error"] = str(error.get("message") or "The call failed")
    return answer


def compound(tool: str, action: str, params: Dict[str, Any], confirm_token: Optional[str] = None) -> Any:
    """`tool(action, params)` on the compound server. Leaves out every parameter that is None.

    Calls the handler under its decorators. The granular tool carries the safety hook
    itself, and a second one would check, archive and log the same call twice.
    """
    params = {key: value for key, value in params.items() if value is not None}
    if confirm_token is not None:
        params["confirm_token"] = confirm_token
    with screen_notes.collecting() as notes:
        answer = _plain(inspect.unwrap(getattr(_server(), tool))(action, params))
    return screen_notes.attach(answer, notes)


def counted(answer: Any, key: str, count: int) -> Any:
    """Add how many things the call changed: all of them, or none."""
    if isinstance(answer, dict) and "success" in answer and "error" not in answer:
        return {**answer, key: count if answer["success"] else 0}
    return answer
