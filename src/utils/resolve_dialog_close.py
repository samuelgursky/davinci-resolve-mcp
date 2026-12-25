"""Cancel one of a few known Resolve dialogs, when the user asks for it (macOS).

While a dialog is open, scripting calls answer None, so an open dialog blocks everything.
Measured on Studio 19.1.3.7 (2026-12-25): each dialog in CANCELS has one Cancel button; a
click on it through accessibility, with Resolve in the background, closed the dialog, left
the project's settings and timeline count as they were, and the scripting API answered again.
Keyboard Customization has no Cancel (Close and Save), so it is not on the list.

Only Cancel is ever clicked, and only when the one open dialog has the title the caller
named, a title on the list, that dialog's own second button, and exactly one Cancel. No key
is sent. The look and the click are one script, so no other dialog can come in between. The
title reaches AppleScript as an argument, never as script text.
"""
from __future__ import annotations

import subprocess
import time
from typing import Any, Callable, Dict, Optional

from src.utils import resolve_focus, resolve_ui_state

#: Dialog title -> the button beside Cancel, which must be there too.
CANCELS = resolve_ui_state.CANCELS
TIMEOUT_SECONDS = 15.0
#: How long the dialog may take to go away. It took under 1 s; a busy Mac is slower.
CLOSE_WAIT = 6.0

_SCRIPT = (
    'on run argv\n'
    '  set theTitle to item 2 of argv\n'
    '  set theOther to item 3 of argv\n'
    '  tell application "System Events"\n'
    '    set p to first process whose unix id is (item 1 of argv as integer)\n'
    '    if frontmost of p then return "in_front"\n'
    '    if (count of windows of p) is 0 then return "no_window"\n'
    '    set ds to {}\n'
    '    repeat with w0 in (every window of p)\n'
    '      set w to contents of w0\n'
    '      set m to false\n'
    '      try\n'
    '        set m to ((value of attribute "AXModal" of w) is true)\n'
    '      end try\n'
    '      if m then set end of ds to w\n'
    '    end repeat\n'
    '    if (count of ds) is 0 then return "none"\n'
    '    if (count of ds) > 1 then return "several"\n'
    '    set d to item 1 of ds\n'
    '    set cancels to {}\n'
    '    set others to 0\n'
    '    considering case, diacriticals, hyphens, punctuation and white space\n'
    '      if ((name of d) as text) is not theTitle then return "other" & tab & ((name of d) as text)\n'
    '      set holders to {d}\n'
    '      repeat with g in (every group of d)\n'
    '        set end of holders to contents of g\n'
    '      end repeat\n'
    '      repeat with h in holders\n'
    '        repeat with b in (every button of (contents of h))\n'
    '          set n to ""\n'
    '          try\n'
    '            set n to (name of b) as text\n'
    '          end try\n'
    '          if n is "Cancel" then set end of cancels to contents of b\n'
    '          if n is theOther then set others to others + 1\n'
    '        end repeat\n'
    '      end repeat\n'
    '    end considering\n'
    '    if (count of cancels) is not 1 or others is not 1 then return "shape"\n'
    '    click item 1 of cancels\n'
    '    return "clicked"\n'
    '  end tell\n'
    'end run'
)

_REFUSALS = {
    "in_front": ("RESOLVE_IN_FRONT", "DaVinci Resolve is the app in front, so someone may be working in the "
                                     "dialog. Nothing was clicked."),
    "no_window": ("NO_WINDOW", "DaVinci Resolve's window cannot be seen. The screen may be locked. "
                               "Nothing was clicked."),
    "none": ("NO_DIALOG", "No dialog is open in DaVinci Resolve."),
    "several": ("DIALOG_NOT_KNOWN", "More than one dialog is open in DaVinci Resolve. Nothing was clicked."),
    "other": ("DIALOG_NOT_KNOWN", "The open dialog is not the one named. Nothing was clicked."),
    "shape": ("DIALOG_NOT_KNOWN", "The dialog does not have the buttons expected. Nothing was clicked."),
}


def _osascript(script: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["osascript", "-e", script, *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=TIMEOUT_SECONDS, stdin=subprocess.DEVNULL,
    )


def _refused(code: str, error: str) -> Dict[str, Any]:
    return {"closed": False, "clicked": False, "code": code, "error": error}


def cancel(title: str,
           pids_reader: Optional[Callable[[], Optional[set]]] = None,
           run: Optional[Callable[..., Any]] = None,
           read: Optional[Callable[[], Dict[str, Any]]] = None,
           wait: float = CLOSE_WAIT) -> Dict[str, Any]:
    """{closed, clicked, code, error, dialogs?}. `closed` only when a later look shows
    Resolve's window with no dialog on it. `clicked` None: it is not known."""
    if title not in CANCELS:
        return _refused("DIALOG_NOT_KNOWN", f"{title!r} is not a dialog this server closes. It can cancel: "
                                            f"{', '.join(sorted(CANCELS))}. Close any other in Resolve.")
    pid, why = resolve_focus.target_pid(pids_reader)
    if pid is None:
        return _refused("DIALOG_UNREADABLE", why)
    clicked: Optional[bool] = None
    try:
        proc = (run or _osascript)(_SCRIPT, str(pid), title, CANCELS[title])
        answer = (proc.stdout or "").strip("\n").split("\t")[0]
        if proc.returncode == 0:
            if answer in _REFUSALS:
                return _refused(*_REFUSALS[answer])
            clicked = True if answer == "clicked" else None
        elif resolve_ui_state.permission_missing(proc.stderr or ""):
            return _refused("DIALOG_UNREADABLE", resolve_ui_state.NO_PERMISSION)
    except subprocess.TimeoutExpired:
        pass
    except OSError as exc:
        return _refused("DIALOG_UNREADABLE", f"osascript could not be run: {exc}")
    # From here a click may have landed: only what the window shows now counts.
    look = read or resolve_ui_state.read
    deadline = time.monotonic() + wait
    while True:
        state = look()
        dialogs = state.get("dialogs") or []
        if state.get("status") == "ok" and state.get("windows") and not dialogs:
            return {"closed": True, "clicked": clicked, "code": None, "error": None}
        if time.monotonic() >= deadline:
            break
        time.sleep(0.3)
    out: Dict[str, Any] = {"closed": False, "clicked": clicked, "code": "DIALOG_STILL_OPEN", "dialogs": dialogs}
    if state.get("status") != "ok" or not state.get("windows"):
        out.update(code="DIALOG_UNCONFIRMED",
                   error="Cancel may have been clicked, but Resolve's window cannot be read now. Look in Resolve.")
    elif [d.get("title") for d in dialogs] == [title]:
        out["error"] = f"The {title} dialog is still open. Close it in Resolve."
    else:
        out["error"] = "Another dialog is open in Resolve now. Read it with ui_state, and close it in Resolve."
    return out
