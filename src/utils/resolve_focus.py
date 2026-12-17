"""Bring the running Resolve forward and send it one key, addressed by process id (macOS).

``tell application "DaVinci Resolve" to activate`` names an application, not a process.
With two installs on one Mac (Studio and the free edition share that name), it can bring
forward, or even start, the one that is not running. And a key sent through System Events
goes to whatever app is in front, which may not be Resolve by the time it is sent.

So both go through the process id of the one Resolve that is running:

- With no Resolve, or more than one, nothing is sent: which one the server is connected to
  cannot be told from the process list.
- The key is sent only if that process is in front at the moment of sending, checked in the
  same script that sends it.
- In that same script, the key is not sent while keyboard focus is in a text entry (a typed
  Shift+I lands there as a capital I) or while a modal window has focus (Resolve's own
  dialogs; the key would reach the dialog, not the viewer). If focus cannot be read, the
  key is not sent either. Measured on Resolve Studio 19.1.3.7 (2026-12-16): with New
  Timeline Properties open, focus was in its name field and the dialog window reported
  AXModal = true; with no dialog, focus was an AXGroup and the main window AXModal = false.

Sending keys needs the Accessibility permission for the app that runs the server, as before.
Nothing here clicks a menu or closes a dialog, and nothing reads more than focus.
"""
from __future__ import annotations

import subprocess
from typing import Any, Callable, Dict, Optional, Tuple

from src.utils import resolve_runtime

#: macOS key code for the I key. Shift+I is Resolve's "Go to In".
KEY_I = 34

NOT_FRONT = "not_front"
SENT = "sent"
TEXT_FOCUS = "text_focus"
MODAL = "modal"
FOCUS_UNKNOWN = "focus_unknown"

#: Roles whose focus means typing: Shift+I would enter a capital I.
TEXT_ROLES = ("AXTextField", "AXTextArea", "AXComboBox", "AXSearchField")


def target_pid(pids_reader: Optional[Callable[[], Optional[set]]] = None) -> Tuple[Optional[int], Optional[str]]:
    """(pid, None) for the one running Resolve, else (None, why nothing can be sent)."""
    pids = (pids_reader or resolve_runtime.running_pids)()
    if pids is None:
        return None, "The process list could not be read, so the running Resolve is not known."
    if not pids:
        return None, "No DaVinci Resolve is running."
    if len(pids) > 1:
        return None, (f"{len(pids)} DaVinci Resolve processes are running; which one this server "
                      "is connected to cannot be told, so none is brought forward.")
    return int(next(iter(pids))), None


def _osascript(script: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["osascript", "-e", script],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=5, stdin=subprocess.DEVNULL,
    )


def activate_script(pid: int) -> str:
    return (
        'tell application "System Events"\n'
        f'    set frontmost of (first process whose unix id is {int(pid)}) to true\n'
        'end tell'
    )


def key_script(pid: int, key_code: int = KEY_I, modifiers: str = "shift down") -> str:
    """Sends the key only if the process is in front, focus is not in a text entry and no
    modal window has focus, all checked in the script that sends it.

    Answers: "sent", "not_front", "focus_unknown", "text_focus<TAB>role" or
    "modal<TAB>window title".
    """
    roles = ", ".join(f'"{r}"' for r in TEXT_ROLES)
    return (
        'tell application "System Events"\n'
        f'    set p to first process whose unix id is {int(pid)}\n'
        f'    if frontmost of p is false then return "{NOT_FRONT}"\n'
        '    try\n'
        '        set r to role of (value of attribute "AXFocusedUIElement" of p)\n'
        '    on error\n'
        f'        return "{FOCUS_UNKNOWN}"\n'
        '    end try\n'
        f'    if r is in {{{roles}}} then return "{TEXT_FOCUS}" & tab & r\n'
        '    set m to false\n'
        '    try\n'
        '        set w to value of attribute "AXFocusedWindow" of p\n'
        '        set m to ((value of attribute "AXModal" of w) is true)\n'
        '    end try\n'
        '    if m then\n'
        '        set t to ""\n'
        '        try\n'
        '            set t to (name of w) as text\n'
        '        end try\n'
        f'        return "{MODAL}" & tab & t\n'
        '    end if\n'
        f'    key code {int(key_code)} using {{{modifiers}}}\n'
        f'    return "{SENT}"\n'
        'end tell'
    )


def activate(pids_reader: Optional[Callable[[], Optional[set]]] = None,
             run: Optional[Callable[[str], Any]] = None) -> Dict[str, Any]:
    pid, why = target_pid(pids_reader)
    if pid is None:
        return {"activated": False, "platform": "darwin", "error": why}
    proc = (run or _osascript)(activate_script(pid))
    ok = proc.returncode == 0
    return {"activated": ok, "platform": "darwin", "pid": pid,
            "error": None if ok else (proc.stderr or "").strip() or "osascript failed"}


def go_to_mark_in(pids_reader: Optional[Callable[[], Optional[set]]] = None,
                  run: Optional[Callable[[str], Any]] = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {"sent": False, "platform": "darwin", "shortcut": "Shift+I"}
    pid, why = target_pid(pids_reader)
    if pid is None:
        out["error"] = why
        return out
    out["pid"] = pid
    proc = (run or _osascript)(key_script(pid))
    answer = (proc.stdout or "").strip()
    kind, _, detail = answer.partition("\t")
    if proc.returncode != 0:
        out["error"] = (proc.stderr or "").strip() or "osascript failed"
    elif answer == NOT_FRONT:
        out["error"] = "DaVinci Resolve was not in front, so the key was not sent."
    elif kind == TEXT_FOCUS:
        out["focus_role"] = detail
        out["error"] = (f"Keyboard focus in DaVinci Resolve is in a text entry ({detail}), so the key "
                        "was not sent: Shift+I would have typed a capital I there.")
    elif kind == MODAL:
        out["modal_window"] = detail
        out["error"] = (f"A dialog has focus in DaVinci Resolve ({detail!r}), so the key was not "
                        "sent. Close the dialog, then try again.")
    elif answer == FOCUS_UNKNOWN:
        out["error"] = ("Which control has keyboard focus in DaVinci Resolve could not be read, "
                        "so the key was not sent.")
    elif answer == SENT:
        out["sent"] = True
        out["error"] = None
    else:
        out["error"] = f"Unexpected answer from osascript: {answer!r}"
    return out
