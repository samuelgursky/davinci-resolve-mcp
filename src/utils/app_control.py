#!/usr/bin/env python3
"""
DaVinci Resolve MCP Server - Application Control Utilities

This module provides functions for controlling DaVinci Resolve application:
- Quitting the application
- Checking application state
- Handling basic application functions
"""

import os
import logging
import time
import sys
import platform
from typing import Any, Callable, Dict

from src.utils import project_switch, render_target, resolve_runtime
from src.utils.resolve_connection import configured_remote_host
from src.utils.resolve_probe import has_method
from src.utils.proc import launch_detached

# Configure logging
logger = logging.getLogger("davinci-resolve-mcp.app_control")
#: A large project takes a while to save and close. Nothing here is measured.
EXIT_WAIT_SECONDS = 30
START_WAIT_SECONDS = 60


def _refused(code: str, error: str, remediation: str = "", **more: Any) -> Dict[str, Any]:
    logger.error(error)
    return {"success": False, "code": code, "error": error, "remediation": remediation, **more}


def _wait_for(ready: Callable[[], Any], seconds: float, pause: float) -> Any:
    """`ready()` once it is true, or its last answer when `seconds` are over."""
    deadline = time.monotonic() + seconds
    while True:
        answer = ready()
        if answer or time.monotonic() >= deadline:
            return answer
        time.sleep(pause)


def quit_resolve_app(resolve_obj, force: bool = False, save_project: bool = True,
                     wait_seconds: float = EXIT_WAIT_SECONDS, discard_untitled: bool = False,
                     discard_hint: str = "") -> Dict[str, Any]:
    """Save the open project, quit Resolve, and wait until its process is gone.

    `save_project=False` and `force=True` are the two ways to quit with unsaved work:
    the first does not try to save, the second goes on when saving fails. Neither
    quits during a render, and neither kills a process. Resolve refuses Quit behind a
    dialog no script can close, so a process that stays is reported, not a success.

    `discard_untitled=True` quits without saving only when the open project is a never-saved
    "Untitled Project", and refuses every other one. `discard_hint` tells the caller how to
    ask for that, and is added to the refusal it applies to.

    Returns {"success", "exited"[, "saved_project", "discarded_project", "note"]}, or {"success": False,
    "code", "error", "remediation"}. `exited` is None when the process cannot be seen
    from here: a remote Resolve, or an unreadable process list.
    """
    remote = configured_remote_host()
    ours = set() if remote else resolve_runtime.running_pids() or set()

    manager = resolve_obj.GetProjectManager()
    if discard_untitled:
        left = project_switch.leave_unsaved_default(manager, "quit Resolve")
    else:
        left = project_switch.leave_open_project(manager, "quit Resolve", save=save_project)
    if not left.ok and not (force and not discard_untitled and left.code != "RENDER_IN_PROGRESS"):
        hint = f" {discard_hint}" if discard_hint and left.code == "UNSAVED_PROJECT" else ""
        return _refused(left.code, left.message, left.remediation + hint)
    said = {**left.note(), **({"discarded_project": left.name} if discard_untitled else {})}

    quit_error = ""
    try:
        resolve_obj.Quit()
    except Exception as exc:  # the connection can drop before the call returns
        quit_error = f" Quit raised {exc!r}."

    if not ours:
        why = f"it runs on {remote!r}" if remote else "its process could not be seen"
        return {"success": not quit_error, "exited": None, **said,
                **({"code": "QUIT_FAILED", "error": quit_error.strip(), "remediation": ""} if quit_error else {}),
                "note": f"Resolve was asked to quit. Whether it has gone is not confirmed: {why}."}

    def gone() -> bool:
        now = resolve_runtime.running_pids()
        return now is not None and not ours <= now

    if not _wait_for(gone, wait_seconds, 0.5):
        return _refused(
            "RESOLVE_STILL_RUNNING",
            f"Resolve was asked to quit but is still running after {wait_seconds:.0f}s.{quit_error} "
            "Nothing was killed.", "Resolve is probably showing a dialog: answer it in Resolve.",
            exited=False, **left.note())
    # Restart can reconnect directly, without encountering a dead handle first.
    render_target.forget_targets()
    return {"success": True, "exited": True, **said}


def get_app_state(resolve_obj) -> Dict[str, Any]:
    """
    Get DaVinci Resolve application state information.
    
    Args:
        resolve_obj: DaVinci Resolve API object
        
    Returns:
        Dictionary with application state information
    """
    state = {
        "connected": resolve_obj is not None,
        "version": "Unknown",
        "product_name": "Unknown",
        "platform": platform.system(),
        "python_version": sys.version,
    }
    
    if resolve_obj:
        try:
            state["version"] = resolve_obj.GetVersionString()
        except Exception:
            logger.debug("Could not read Resolve version string", exc_info=True)
            
        try:
            state["product_name"] = resolve_obj.GetProductName()
        except Exception:
            logger.debug("Could not read Resolve product name", exc_info=True)
            
        try:
            state["current_page"] = resolve_obj.GetCurrentPage()
        except Exception:
            logger.debug("Could not read Resolve current page", exc_info=True)
            state["current_page"] = "Unknown"
            
        # Get project manager and project information
        try:
            pm = resolve_obj.GetProjectManager()
            if pm:
                state["project_manager_available"] = True
                
                current_project = pm.GetCurrentProject()
                if current_project:
                    state["project_open"] = True
                    state["project_name"] = current_project.GetName()
                    
                    # Check if timeline is open
                    current_timeline = current_project.GetCurrentTimeline()
                    if current_timeline:
                        state["timeline_open"] = True
                        state["timeline_name"] = current_timeline.GetName()
                    else:
                        state["timeline_open"] = False
                else:
                    state["project_open"] = False
            else:
                state["project_manager_available"] = False
        except Exception as e:
            state["project_error"] = str(e)
    
    return state

def restart_resolve_app(resolve_obj, wait_seconds: float = 5,
                        connect: Callable[[], Any] = lambda: None) -> Dict[str, Any]:
    """Save, quit, and start the same Resolve again in the same mode.

    Refuses before quitting unless exactly one Resolve runs here and its own process
    says where it is installed and how it was started. `wait_seconds` is how long it
    may take to quit, at least EXIT_WAIT_SECONDS. Success means that install is the
    one running and `connect()` got an answer from it.
    """
    remote = configured_remote_host()
    if remote:
        return _refused("RESOLVE_IS_REMOTE", f"Resolve runs on {remote!r} and cannot be started from here. "
                        "It was not quit.", "Restart it on that machine.")
    command = resolve_runtime.relaunch_command()
    if command is None:
        return _refused("RESTART_NOT_SAFE",
                        "Cannot tell which Resolve to start again, so it was not quit: that needs exactly one "
                        "running Resolve, started by this user, whose path and arguments can be read.",
                        "Quit and start Resolve by hand.")
    left = quit_resolve_app(resolve_obj, wait_seconds=max(float(wait_seconds), EXIT_WAIT_SECONDS))
    if not left["success"]:
        return left

    # Detached like the server's own launcher (#432): the restarted Resolve
    # must not write into this server's stdout (the JSON-RPC stream) or
    # hold its stderr pipe and session.
    launch_detached(command)

    def back() -> bool:
        return resolve_runtime.relaunch_command() == command and bool(connect())

    if not _wait_for(back, START_WAIT_SECONDS, 2.0):
        return _refused(
            "RESTART_NOT_CONFIRMED",
            f"Resolve quit and {command[-1] if command[0] == 'open' else command[0]!r} was started, but after "
            f"{START_WAIT_SECONDS}s that Resolve is not the one running, or it does not answer.",
            "Look at Resolve: it may still be starting or show a dialog. On the free edition, run "
            "Workspace > Scripts > resolve_bridge in it.", exited=True,
            saved_project=left.get("saved_project"))
    return left


def _open_dialog(resolve_obj, method_name: str, label: str) -> Dict[str, Any]:
    """Ask Resolve to open a dialog, and say what actually happened.

    Returns {"success", "supported", "message"}.

    The route this module has always used is Resolve.GetUIManager() and then a
    method on the manager. Neither half exists on any build measured so far.
    On Studio 19.1.3.7 (2026-09-30): dir(resolve) lists 23 methods and
    GetUIManager is not one of them; Fusion().UIManager is real but offers
    neither OpenProjectSettings nor OpenPreferences; and none of the three
    names appears in the 21.1 typed API. So the old code raised "'NoneType'
    object is not callable" on its first line, caught it, logged an error and
    returned a bare False — a tool that could never work, reporting that as an
    ordinary failure with no reason.

    `hasattr` cannot make this distinction: it is True for every name on a
    Resolve object (see src/utils/resolve_probe.py). `has_method` can, so the
    route is probed with it, and a build that does grow these calls is used
    and its answer reported instead of assumed.
    """
    if not has_method(resolve_obj, "GetUIManager"):
        return {
            "success": False,
            "supported": False,
            "message": (
                f"Not supported: DaVinci Resolve's scripting API has no call that opens the "
                f"{label} dialog. Resolve.GetUIManager does not exist on this build."
            ),
        }
    ui_manager = resolve_obj.GetUIManager()
    if not has_method(ui_manager, method_name):
        return {
            "success": False,
            "supported": False,
            "message": (
                f"Not supported: DaVinci Resolve's scripting API has no call that opens the "
                f"{label} dialog. UIManager.{method_name} does not exist on this build."
            ),
        }
    try:
        opened = getattr(ui_manager, method_name)()
    except Exception as exc:
        logger.error("UIManager.%s raised: %s", method_name, exc)
        return {
            "success": False,
            "supported": True,
            "message": f"Failed to open the {label} dialog: UIManager.{method_name} raised {exc}",
        }
    if opened is False:
        return {
            "success": False,
            "supported": True,
            "message": f"Failed to open the {label} dialog: UIManager.{method_name} returned False",
        }
    return {"success": True, "supported": True, "message": f"{label} dialog opened"}


def open_project_settings(resolve_obj) -> Dict[str, Any]:
    """Open the Project Settings dialog. See `_open_dialog` for the result shape."""
    return _open_dialog(resolve_obj, "OpenProjectSettings", "Project Settings")


def open_preferences(resolve_obj) -> Dict[str, Any]:
    """Open the Preferences dialog. See `_open_dialog` for the result shape."""
    return _open_dialog(resolve_obj, "OpenPreferences", "Preferences")


# ── Script execution priority ───────────────────────────────────────────────
#
# Resolve 21.1 retyped `Resolve.SetHighPriority(highPriority: bool) -> bool`
# ("Sets the script execution priority to high or normal"). Reported by
# @legionsound on Studio 21.1.0.14 (issue #207): (False) -> True, (True) ->
# True, and the no-argument call this server used to make -> False, a no-op;
# (1) and ("high") also -> False. So on 21.1 the argument must be a real bool
# and the setting is reversible. On 19.1.3.7 the method takes no argument and
# there is no way to lower it again within the session. No build has a getter.

#: First build whose stub types the boolean argument.
HIGH_PRIORITY_TYPED_FLOOR = "21.1"

_NO_READBACK_NOTE = (
    "Resolve exposes no getter for script execution priority on any build, so "
    "the state cannot be read back; success reflects the native return only."
)


def set_high_priority(resolve_obj, high: Any = True) -> Dict[str, Any]:
    """Set script execution priority, choosing the call form by build.

    `high` is coerced with `recognised_bool` (so "false" means False) and a
    value that names no boolean is refused before any call: Resolve 21.1
    returns a silent False for 1 or "high", so forwarding a guess would turn
    the caller's mistake into a no-op. The native call always receives a real
    bool. Returns a plain dict; a refusal carries `error` and `refused: True`
    and means nothing was called.
    """
    from src.utils.bool_params import recognised_bool
    from src.utils.resolve_versions import at_least

    requested = recognised_bool(high)
    if requested is None:
        return {
            "success": False,
            "refused": True,
            "error": "high must be a boolean (true for high priority, false for normal)",
        }
    try:
        version = resolve_obj.GetVersion()
    except Exception:  # noqa: BLE001 — an unreadable version routes as unknown
        version = None
    typed = at_least(version, HIGH_PRIORITY_TYPED_FLOOR)
    base: Dict[str, Any] = {
        "high_priority": requested,
        "resolve_version": version,
        "readback": None,
        "note": _NO_READBACK_NOTE,
    }

    def _typed_call() -> Dict[str, Any]:
        ok = bool(resolve_obj.SetHighPriority(requested))
        out = dict(base, success=ok, signature="SetHighPriority(bool)", reversible=True)
        if not ok:
            out["warning"] = (
                "SetHighPriority returned False. On 21.1 that is the answer to a "
                "rejected call; the priority is most likely unchanged, but it "
                "cannot be read back to confirm."
            )
        return out

    def _legacy_call() -> Dict[str, Any]:
        if not requested:
            return dict(
                base,
                success=False,
                refused=True,
                signature="SetHighPriority()",
                reversible=False,
                error=(
                    "This Resolve build takes SetHighPriority() with no argument and "
                    "can only RAISE priority; it cannot be lowered back to normal "
                    "without restarting Resolve (Resolve 21.1+ accepts a boolean). "
                    "Nothing was called."
                ),
            )
        ok = bool(resolve_obj.SetHighPriority())
        return dict(base, success=ok, signature="SetHighPriority()", reversible=False)

    if typed is True:
        return _typed_call()
    if typed is False:
        return _legacy_call()
    # Version unreadable: try the typed form and fall back only on the
    # signature mismatch an older build raises, never on a False return.
    try:
        return _typed_call()
    except TypeError:
        return _legacy_call()
