"""The one way to leave the open project.

Creating, loading, closing, importing or restoring a project, changing the database and
quitting all drop whatever the open project had not saved. Resolve says nothing when it
does that, and it has no "is this project modified" question to ask (api_truth,
ProjectManager.CreateProject). So the open project is checked and saved first, every time:

1. Who is open? An answer that cannot be read is not "nothing is open".
2. Is it rendering? Leaving mid-render wedges Resolve until it is restarted.
3. Save it, and take only a True answer as saved. The never-saved default project cannot
   be saved at all, so it is left only when it has no timelines, clips or bins.
4. Make the change, then read back which project is open, by id.

Any answer that is missing or unclear refuses, and the refusal names the way forward.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional

from src.utils import confirm_targets, project_cleanup

logger = logging.getLogger("davinci-resolve-mcp.project_switch")

BY_HAND = "Check Resolve for an open dialog or a running job, save the project there, then try again."


@dataclass
class OpenProject:
    """`state` is open, none (Resolve answers and no project is open) or unknown."""

    state: str
    project: Any = None
    name: Optional[str] = None
    uid: Optional[str] = None
    reason: str = ""


@dataclass
class SwitchResult:
    """What happened. On success `project`, `name` and `uid` describe the project now open."""

    ok: bool
    project: Any = None
    name: Optional[str] = None
    uid: Optional[str] = None
    saved: Optional[str] = None  # name of the project that was saved before leaving it
    code: str = ""
    message: str = ""
    remediation: str = ""

    @property
    def text(self) -> str:
        return f"{self.message} {self.remediation}".strip()

    def note(self) -> Dict[str, Any]:
        """Reply fields saying that the outgoing project was saved."""
        return {"saved_project": self.saved} if self.saved else {}


def _refuse(code: str, message: str, remediation: str = BY_HAND, **kept: Any) -> SwitchResult:
    return SwitchResult(False, code=code, message=message, remediation=remediation, **kept)


def read_open_project(pm: Any) -> OpenProject:
    """Which project is open. Never raises."""
    project = None
    for _ in range(2):  # one None can be a failed read
        try:
            project = pm.GetCurrentProject()
        except Exception as exc:
            return OpenProject("unknown", reason=f"GetCurrentProject raised {exc!r}")
        if project:
            break
    if not project:
        # A handle that answers nothing looks the same as an empty session. The database
        # is the read that tells them apart (api_truth, ProjectManager.GetCurrentDatabase).
        try:
            attached = pm.GetCurrentDatabase()
        except Exception:
            attached = None
        if attached:
            return OpenProject("none")
        return OpenProject("unknown", reason="Resolve named neither an open project nor a database")
    try:
        name, uid = project.GetName(), project.GetUniqueId()
    except Exception as exc:
        return OpenProject("unknown", reason=f"its name or id could not be read: {exc!r}")
    if not name or not uid:
        return OpenProject("unknown", name=name or None, reason="its name or id came back empty")
    return OpenProject("open", project, name, uid)


def is_open(pm: Any, uid: Optional[str]) -> bool:
    """Whether the project with this id is the open one. For a write that follows a switch."""
    if not uid:
        return False
    try:
        return pm.GetCurrentProject().GetUniqueId() == uid
    except Exception:
        return False


def _provably_empty(project: Any) -> bool:
    """No timelines, clips or bins. Anything unreadable is not empty."""
    try:
        count = project.GetTimelineCount()
        if count is None or int(count) != 0:
            return False
        root = project.GetMediaPool().GetRootFolder()
        if not root.GetName():  # a dead handle would answer "no clips" too
            return False
        return not (root.GetClipList() or root.GetSubFolderList())
    except Exception:
        return False


def leave_open_project(pm: Any, action: str, *, save: bool = True, stop_render: bool = False,
                       now: Optional[OpenProject] = None) -> SwitchResult:
    """Make it safe to leave the open project. `ok` means the caller may go on to `action`.

    `save=False` is for a caller whose user passed an existing "do not save" flag.
    `project`, `name` and `uid` are those of the project about to be left, or None.
    """
    now = now or read_open_project(pm)
    if now.state == "none":
        return SwitchResult(True)
    if now.state != "open":
        return _refuse("OPEN_PROJECT_UNKNOWN",
                       f"Could not {action}: the open project could not be read ({now.reason}), so "
                       "unsaved work in it could be lost. Nothing was changed.")
    kept = {"project": now.project, "name": now.name, "uid": now.uid}

    try:
        rendering = now.project.IsRenderingInProgress()
    except Exception:
        rendering = None
    if rendering is None:
        return _refuse("RENDER_STATE_UNKNOWN",
                       f"Could not {action}: Resolve did not say whether {now.name!r} is rendering. "
                       "Leaving a project during a render orphans the render. Nothing was changed.", **kept)
    if rendering and not stop_render:
        return _refuse("RENDER_IN_PROGRESS",
                       f"Could not {action}: {now.name!r} is rendering. Leaving it now would orphan the "
                       "render and wedge Resolve's render pipeline: the stuck IsRenderingInProgress flag "
                       "blocks every later render and refuses Quit until Resolve is restarted.",
                       "Wait for the render (poll render.get_job_status) or stop it, then try again.", **kept)
    if rendering:
        stopped = project_cleanup.stop_render_before_close(now.project)
        if not stopped.get("safe"):
            return _refuse("RENDER_IN_PROGRESS", stopped["detail"], "Restart Resolve by hand.", **kept)

    if not save:
        return SwitchResult(True, **kept)
    if now.name == project_cleanup.UNSAVED_DEFAULT_PROJECT:
        # SaveProject cannot succeed here, and headless it never returns.
        if _provably_empty(now.project):
            return SwitchResult(True, **kept)
        return _refuse("UNSAVED_PROJECT",
                       f"Could not {action}: the open project is a never-saved {now.name!r} that is not "
                       "empty, or could not be read. It would be lost, and Resolve's API cannot save it. "
                       "Nothing was changed.",
                       "Save it under a name in Resolve (File > Save Project As), or clear it by hand, then try again.",
                       **kept)
    try:
        saved, reason = pm.SaveProject(), ""
    except Exception as exc:
        saved, reason = False, f" ({exc!r})"
    if not saved:
        return _refuse("SAVE_FAILED",
                       f"Could not {action}: Resolve did not save {now.name!r}{reason}, so unsaved work in "
                       "it would be lost. It is still open and nothing else was changed.", **kept)
    return SwitchResult(True, saved=now.name, **kept)


def leave_unsaved_default(pm: Any, action: str) -> SwitchResult:
    """`leave_open_project` for a user who chose to lose the never-saved default project.

    Refuses every other project. One that was saved under the default's name is in the
    project list, so a list that cannot be read refuses too.
    """
    now = read_open_project(pm)
    if now.state == "unknown":
        return leave_open_project(pm, action, now=now)
    if now.state == "none" or now.name != project_cleanup.UNSAVED_DEFAULT_PROJECT:
        return _refuse("NOT_AN_UNSAVED_PROJECT",
                       f"Could not {action} and discard the open project: {_describe(now)}, and only a never-saved "
                       f"{project_cleanup.UNSAVED_DEFAULT_PROJECT!r} can be discarded. Nothing was changed.",
                       "Leave the discard flag out: the project is then saved first.")
    try:
        listed = pm.GetProjectListInCurrentFolder()
        saved = None if listed is None else now.name in list(listed)
    except Exception:
        saved = None
    if saved is not False:
        why = "is in the project list, so it was saved" if saved else "could not be looked up in the project list"
        return _refuse("NOT_AN_UNSAVED_PROJECT",
                       f"Could not {action} and discard the open project: {now.name!r} {why}. Nothing was changed.")
    return leave_open_project(pm, action, save=False, now=now)


def contents_summary(project: Any) -> Dict[str, Any]:
    """What is lost with `project`. None where it cannot be read."""
    out: Dict[str, Any] = {"timelines": None, "clips_and_bins": None}
    try:
        out["timelines"] = int(project.GetTimelineCount())
    except Exception:
        logger.debug("Could not count timelines", exc_info=True)
    try:
        out["clips_and_bins"] = len(confirm_targets.folder(project.GetMediaPool().GetRootFolder())["contents"])
    except Exception:
        logger.debug("Could not count media pool contents", exc_info=True)
    return out


def _describe(now: OpenProject) -> str:
    return {"open": f"{now.name!r} is open now", "none": "no project is open now"}.get(
        now.state, "which project is open now could not be read")


def _run(call: Callable[[], Any]) -> tuple:
    try:
        return call(), ""
    except Exception as exc:
        return None, f" ({exc!r})"


def switch_project(pm: Any, call: Callable[[], Any], action: str, *, name: Optional[str] = None) -> SwitchResult:
    """Leave the open project through `call`, which creates or loads one and returns it.

    Success means the returned project, by id, is the open one (and is called `name`).
    Saves the outgoing project: a tool that uses this has to say so.
    """
    left = leave_open_project(pm, action)
    if not left.ok:
        return left
    opened, reason = _run(call)
    now = read_open_project(pm)
    if not opened:
        return _refuse("PROJECT_SWITCH_FAILED", f"Failed to {action}{reason}. {_describe(now)}.", "", saved=left.saved)
    try:
        uid = opened.GetUniqueId()
    except Exception:
        uid = None
    if now.state != "open" or not uid or uid != now.uid or (name and now.name != name):
        return _refuse("PROJECT_SWITCH_NOT_CONFIRMED",
                       f"Resolve accepted the call to {action}, but {_describe(now)}.",
                       "Check which project is open in Resolve before changing anything.", saved=left.saved)
    return SwitchResult(True, now.project, now.name, now.uid, saved=left.saved)


def add_project(pm: Any, call: Callable[[], Any], action: str) -> SwitchResult:
    """Import or restore a project through `call`, which answers True or False.

    Whether Resolve then opens the new project is not on record, so the open project is
    saved first and the result names the one that is open afterwards.
    """
    left = leave_open_project(pm, action)
    if not left.ok:
        return left
    done, reason = _run(call)
    now = read_open_project(pm)
    if not done:
        return _refuse("PROJECT_NOT_ADDED", f"Failed to {action}{reason}. {_describe(now)}.", "", saved=left.saved)
    return SwitchResult(True, now.project, now.name, now.uid, saved=left.saved)


def close_open_project(pm: Any, *, stop_render: bool = False) -> SwitchResult:
    left = leave_open_project(pm, "close the project", stop_render=stop_render)
    if not left.ok:
        return left
    if left.project is None:
        return _refuse("NO_PROJECT_OPEN", "No project open", "")
    closed, reason = _run(lambda: pm.CloseProject(left.project))
    if not closed or (is_open(pm, left.uid) and left.name != project_cleanup.UNSAVED_DEFAULT_PROJECT):
        return _refuse("CLOSE_FAILED", f"Failed to close {left.name!r}{reason}.", saved=left.saved)
    return SwitchResult(True, name=left.name, uid=left.uid, saved=left.saved)


def delete_project(pm: Any, name: str, *, close_current: bool = False, save: bool = True) -> Dict[str, Any]:
    """Delete `name`. The open project is refused unless `close_current`, and is saved first.

    Saving first is for the delete that fails after the close. Returns the result of
    `delete_project_safely`, with `refused` (a SwitchResult) when nothing was tried.
    """
    now = read_open_project(pm)
    left = SwitchResult(True)
    if now.state == "unknown":
        left = leave_open_project(pm, f"delete {name!r}", now=now)
    elif now.state == "open" and now.name == name:
        if not close_current:
            left = _refuse("PROJECT_IS_OPEN",
                           "Refusing to delete the currently open project; pass close_current=True",
                           "That saves the project, closes it and deletes it.")
        else:
            left = leave_open_project(pm, f"delete {name!r}", save=save, stop_render=True, now=now)
    if not left.ok:
        return {"success": False, "refused": left, "detail": left.message, "leftover": name, "attempts": 0}
    deleted = project_cleanup.delete_project_safely(pm, name, close_current=close_current and bool(left.uid))
    return {**deleted, **left.note()}


def switch_database(pm: Any, db_info: Dict[str, Any]) -> SwitchResult:
    """Change the project database, which closes the open project. Saves it first."""
    action = f"switch to the database {db_info.get('DbName')!r}"
    left = leave_open_project(pm, action)
    if not left.ok:
        return left
    switched, reason = _run(lambda: pm.SetCurrentDatabase(db_info))
    if not switched:
        return _refuse("DATABASE_SWITCH_FAILED", f"Failed to {action}{reason}.", saved=left.saved)
    current, _ = _run(pm.GetCurrentDatabase)
    if not isinstance(current, dict) or any(current.get(k) != db_info.get(k) for k in ("DbType", "DbName")):
        return _refuse("DATABASE_SWITCH_NOT_CONFIRMED",
                       f"Resolve accepted the call to {action}, but reports {current!r} as the current database.",
                       "Check the Project Manager in Resolve before changing anything.", saved=left.saved)
    return SwitchResult(True, saved=left.saved)


def change_folder(pm: Any, call: Callable[[], Any]) -> SwitchResult:
    """Move the Project Manager to another folder. Closes nothing, so it saves nothing.

    The open project's id is read before and after: a later save or close has to reach
    the same project.
    """
    before = read_open_project(pm)
    if before.state == "unknown":
        return _refuse("OPEN_PROJECT_UNKNOWN",
                       f"The project folder was not changed: the open project could not be read ({before.reason}).")
    moved, reason = _run(call)
    if not moved:
        return _refuse("FOLDER_NOT_CHANGED", f"Resolve did not change the project folder{reason}.", "")
    after = read_open_project(pm)
    if (after.state, after.uid) != (before.state, before.uid):
        return _refuse("OPEN_PROJECT_CHANGED",
                       f"The project folder changed, but so did the open project: it was {before.name!r} and "
                       f"{_describe(after)}.", "Check which project is open in Resolve before changing anything.")
    return SwitchResult(True, after.project, after.name, after.uid)
