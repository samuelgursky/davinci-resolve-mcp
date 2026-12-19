"""Read Resolve's Edit > History menu, and undo one step only when it is the step the caller made (macOS).

Measured on Resolve Studio 19.1.3.7 (2026-12-19), with System Events reading the menu by process id:

- An edit made through the scripting API enters Resolve's undo list as a named step:
  SetClipColor shows as "Change Clip Color", AppendToTimeline as "Append <clip name>".
- Edit > History lists the steps newest first, then "Original", a separator and "Open History
  Window". The current step carries the check mark (AXMenuItemMarkChar). Undone steps stay
  listed above it until a new edit discards them.
- Cmd+Z moved the check mark down exactly one step and took the edit back.
- Read before Resolve had been brought forward once, the menu missed the newest step; after
  that every read was current. So Resolve is brought forward before each read.

A step's name does not say who made it: an append through the API and one by hand look the
same. So "the step is ours" is checked the only way the menu allows: the caller reads the
history before its edit (``done``: the current step and those below it), and an undo is sent
only if, now, exactly one new step sits on top of that list and holds the check mark, and its
name is the one expected when one is given. A step the editor made by hand in between makes
two new steps, and the undo is refused.

Names come from Resolve and can hold anything a user typed (timeline and clip names), so they
reach AppleScript as arguments, never as script text. Nothing here types into Resolve: the
undo is a click on Edit > Undo, sent in the same script that re-checks the current step.
"""
from __future__ import annotations

import subprocess
import time
from typing import Any, Callable, Dict, List, Optional, Sequence

from src.utils import resolve_focus

#: The entries after the steps: a separator (no name) and the window command.
_TRAILER = ("Open History Window",)
ORIGINAL = "Original"

_READ = (
    'on run argv\n'
    '  tell application "System Events"\n'
    '    set p to first process whose unix id is (item 1 of argv as integer)\n'
    '    set e to menu 1 of menu bar item "Edit" of menu bar 1 of p\n'
    '    set h to first menu item of e whose name starts with "History"\n'
    '    set out to ""\n'
    '    repeat with m in (every menu item of menu 1 of h)\n'
    '      set mk to ""\n'
    '      try\n'
    '        set mk to value of attribute "AXMenuItemMarkChar" of m\n'
    '      end try\n'
    '      if mk is missing value then set mk to ""\n'
    '      set nm to name of m\n'
    '      if nm is missing value then set nm to ""\n'
    '      set out to out & nm & tab & mk & linefeed\n'
    '    end repeat\n'
    '    return out\n'
    '  end tell\n'
    'end run'
)

#: Re-checks, in the script that clicks, that the checked step is still the one expected.
_UNDO = (
    'on run argv\n'
    '  set wanted to item 2 of argv\n'
    '  tell application "System Events"\n'
    '    set p to first process whose unix id is (item 1 of argv as integer)\n'
    '    set m to false\n'
    '    try\n'
    '      set w to value of attribute "AXFocusedWindow" of p\n'
    '      set m to ((value of attribute "AXModal" of w) is true)\n'
    '    end try\n'
    '    if m then return "modal"\n'
    '    set e to menu 1 of menu bar item "Edit" of menu bar 1 of p\n'
    '    set h to first menu item of e whose name starts with "History"\n'
    '    set cur to missing value\n'
    '    repeat with x in (every menu item of menu 1 of h)\n'
    '      set mk to missing value\n'
    '      try\n'
    '        set mk to value of attribute "AXMenuItemMarkChar" of x\n'
    '      end try\n'
    '      if mk is not missing value and mk is not "" then\n'
    '        set cur to name of x\n'
    '        exit repeat\n'
    '      end if\n'
    '    end repeat\n'
    '    if cur is missing value or (cur as text) is not wanted then return "moved" & tab & (cur as text)\n'
    '    set u to first menu item of e whose name starts with "Undo"\n'
    '    if enabled of u is false then return "disabled"\n'
    '    click u\n'
    '    return "clicked"\n'
    '  end tell\n'
    'end run'
)


def _osascript(script: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["osascript", "-e", script, *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=8, stdin=subprocess.DEVNULL,
    )


def parse(text: str) -> List[Dict[str, Any]]:
    """Menu lines "name<TAB>mark" -> [{name, current}], the steps only, newest first."""
    steps: List[Dict[str, Any]] = []
    for line in (text or "").splitlines():
        name, _, mark = line.partition("\t")
        if not name or name == "missing value":
            break  # the separator ends the steps
        if name in _TRAILER:
            break
        steps.append({"name": name, "current": bool(mark.strip()) and mark.strip() != "missing value"})
    return steps


def done_steps(steps: Sequence[Dict[str, Any]]) -> Optional[List[str]]:
    """The current step and every step below it; None when no step is checked."""
    for index, step in enumerate(steps):
        if step["current"]:
            return [s["name"] for s in steps[index:]]
    return None


def one_new_step(since: Sequence[str], now: Sequence[str]) -> Optional[str]:
    """None when ``now`` is exactly one new step on top of ``since``; otherwise why not.

    The menu shows a limited number of steps, so the older end of either list may be cut off:
    the overlap is compared, and at least two steps of it (or the whole of a list that reaches
    "Original") must agree, so that repeated names alone cannot make a match.
    """
    since, now = list(since), list(now)
    if not since:
        return "the history read before the edit is empty"
    if len(now) < 2:
        return "the history now has no step below the current one"
    overlap = min(len(now) - 1, len(since))
    if now[1:1 + overlap] != since[:overlap]:
        if now == since:
            return "no new step since the history was read: the edit did not enter the undo list"
        return ("more than one step, or a different step, was made since the history was read "
                "(a change made by hand in between, or an undo)")
    complete = since[overlap - 1] == ORIGINAL
    if overlap < 2 and not complete:
        return "too few steps are listed to tell this edit's step from another"
    return None


def _moved_down_one(before: Sequence[str], after: Sequence[str]) -> bool:
    """True when the check mark now sits on the step that was below it, the rest unchanged."""
    overlap = min(len(after), len(before) - 1)
    return overlap >= 1 and list(after[:overlap]) == list(before[1:1 + overlap])


def read(pids_reader: Optional[Callable[[], Optional[set]]] = None,
         run: Optional[Callable[..., Any]] = None,
         bring_forward: bool = True) -> Dict[str, Any]:
    """{steps, current, done} from Edit > History, or {error}."""
    pid, why = resolve_focus.target_pid(pids_reader)
    if pid is None:
        return {"error": why}
    runner = run or _osascript
    if bring_forward:
        runner(resolve_focus.activate_script(pid))
        time.sleep(0.5)
    proc = runner(_READ, str(pid))
    if proc.returncode != 0:
        return {"error": (proc.stderr or "").strip() or "osascript failed", "pid": pid}
    steps = parse(proc.stdout or "")
    if not steps:
        return {"error": "Edit > History lists no steps.", "pid": pid}
    done = done_steps(steps)
    if done is None:
        return {"error": "No step in Edit > History is checked, so the current one is not known.",
                "pid": pid, "steps": steps}
    return {"pid": pid, "steps": steps, "current": done[0], "done": done, "error": None}


def undo_last(since: Sequence[str], expect: Optional[str] = None,
              pids_reader: Optional[Callable[[], Optional[set]]] = None,
              run: Optional[Callable[..., Any]] = None,
              settle: float = 0.8) -> Dict[str, Any]:
    """Undo one step only if it is exactly the one made since ``since`` was read."""
    out: Dict[str, Any] = {"undone": False, "platform": "darwin"}
    before = read(pids_reader, run)
    if before.get("error"):
        out.update(error=before["error"], code="HISTORY_UNREADABLE")
        return out
    out["before"] = before["done"]
    why = one_new_step(since, before["done"])
    if why:
        out.update(error=f"Not undone: {why}.", code="UNDO_NOT_OURS")
        return out
    step = before["current"]
    out["step"] = step
    if expect is not None and step != expect:
        out.update(error=f"Not undone: the newest step is {step!r}, not {expect!r}.", code="UNDO_NOT_OURS")
        return out
    proc = (run or _osascript)(_UNDO, str(before["pid"]), step)
    answer = (proc.stdout or "").strip()
    kind, _, detail = answer.partition("\t")
    if proc.returncode != 0:
        out.update(error=(proc.stderr or "").strip() or "osascript failed", code="UNDO_NOT_SENT")
        return out
    if answer != "clicked":
        reasons = {
            "modal": "a dialog has focus in DaVinci Resolve",
            "disabled": "Edit > Undo is disabled",
            "moved": f"the current step changed to {detail!r} before the undo was sent",
        }
        out.update(error=f"Not undone: {reasons.get(kind, repr(answer))}.", code="UNDO_NOT_SENT")
        return out
    out["undone"] = True
    time.sleep(settle)
    after = read(pids_reader, run, bring_forward=False)
    out["after"] = after.get("done")
    out["verified"] = _moved_down_one(before["done"], after.get("done") or [])
    if not out["verified"]:
        out["error"] = ("Edit > Undo was clicked, but the history read afterwards does not show the "
                        "step taken back. Check the timeline before doing anything else.")
        out["code"] = "UNDO_UNCONFIRMED"
    else:
        out["error"] = None
    return out
