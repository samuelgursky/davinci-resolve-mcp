"""One way for our own live scripts to make, use and remove a throwaway project.

A live script runs against whatever Resolve the user has open. Doing the steps by
hand went wrong in the same ways in many scripts: CreateProject failed and the
teardown then closed and deleted the user's project, a fixed name matched a
project that was already there, or a folder was removed that the script had not made.

The rules here:

* The project is ours only if CreateProject returned it under a new unique name and
  it is the current project. Its id is recorded and checked again before anything
  is closed or deleted.
* Opening is refused when it could lose the user's work: an unsaved project with
  content, a save that fails, or a project we could not load again afterwards.
* If another project is current at the end, it is left alone.
* A folder is removed only if it holds the marker we wrote when we created it.

Used by scripts/, tests/live_*.py and the *_live_probe modules. Not an MCP tool.
"""

from __future__ import annotations

import shutil
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Union

from src.utils.project_cleanup import (
    UNSAVED_DEFAULT_PROJECT,
    delete_project_safely,
    save_project_if_safe,
    stop_render_before_close,
)

MARKER = ".mcp-disposable"


class DisposableProjectRefused(RuntimeError):
    """Nothing was created, closed or deleted."""


def _name(project: Any) -> Optional[str]:
    return project.GetName() if project else None


def _uid(project: Any) -> Optional[str]:
    try:
        return project.GetUniqueId() or None
    except Exception:
        return None


def _has_content(project: Any) -> bool:
    """True unless the project is provably empty."""
    try:
        root = project.GetMediaPool().GetRootFolder()
        return bool(project.GetTimelineCount() or root.GetClipList() or root.GetSubFolderList())
    except Exception:
        return True


class DisposableProject:
    """`with DisposableProject(resolve, "PIXEQ") as scratch: scratch.project ...`

    `start()` and `close()` can also be called directly. `close()` never raises: it
    returns what it did, with `success`, and `error` and `leftover` when a step failed.
    """

    def __init__(self, resolve: Any, prefix: str = "_mcp_live", *, name: Optional[str] = None,
                 media_location: Optional[str] = None, import_from: Optional[str] = None,
                 create: Optional[Callable[[str], Any]] = None) -> None:
        """`media_location` sets where Resolve writes files for the project, when the build
        accepts it. `import_from` makes the project from a .drp. `create(name)` replaces the
        create call, for a script that is testing a create tool."""
        self.pm = resolve.GetProjectManager()
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        # An explicit name must still be unused: start() refuses one that exists.
        self.name = name or f"{prefix}_{stamp}_{uuid.uuid4().hex[:8]}"
        self._create = create or self._create_default
        self.media_location = media_location
        self.import_from = import_from
        self.project: Any = None
        self.uid: Optional[str] = None
        self.incumbent: Optional[str] = None
        self.created = False

    def start(self) -> Any:
        current = self.pm.GetCurrentProject()
        current_name = _name(current)
        if current_name == UNSAVED_DEFAULT_PROJECT:
            if _has_content(current):
                raise DisposableProjectRefused(
                    "the open project has never been saved and is not empty. Save it under a name first")
        elif current_name:
            # LoadProject only finds projects in the folder the Project Manager is showing.
            if current_name not in (self.pm.GetProjectListInCurrentFolder() or []):
                raise DisposableProjectRefused(
                    f"{current_name!r} is not in the Project Manager's current folder, so it could not be "
                    "reopened afterwards. Open that folder in the Project Manager first")
            saved = save_project_if_safe(self.pm)
            if not saved["saved"]:
                raise DisposableProjectRefused(f"{current_name!r} could not be saved ({saved['reason'] or 'SaveProject returned False'})")
            self.incumbent = current_name

        if self.name in (self.pm.GetProjectListInCurrentFolder() or []):
            raise DisposableProjectRefused(f"a project named {self.name!r} already exists")
        if not self._create(self.name):
            raise DisposableProjectRefused(f"Resolve would not create {self.name!r}")
        self.created = True
        try:
            loaded = True if self.is_current() else self.pm.LoadProject(self.name)
            project = self.pm.GetCurrentProject()
            if not loaded or _name(project) != self.name:
                raise RuntimeError(f"{self.name!r} was created but {_name(project)!r} is open")
            self.project, self.uid = project, _uid(project)
        except Exception:
            self.close()
            raise
        return self.project

    def _create_default(self, name: str) -> Any:
        if self.import_from:
            return self.pm.ImportProject(str(self.import_from), name)
        if self.media_location:
            try:
                made = self.pm.CreateProject(name, str(self.media_location))
            except TypeError:
                made = None
            if made:
                return made
        return self.pm.CreateProject(name)

    def is_current(self) -> bool:
        """Whether the open project is the one we made."""
        try:
            project = self.pm.GetCurrentProject()
            return _name(project) == self.name and (self.uid is None or _uid(project) == self.uid)
        except Exception:
            return False

    def require_current(self) -> Any:
        """The open project, or an error if the user switched away mid-run."""
        if not self.is_current():
            raise RuntimeError(f"{self.name!r} is no longer the open project; stopping before touching another one")
        return self.pm.GetCurrentProject()

    def close(self, *, keep: bool = False) -> Dict[str, Any]:
        """Close and delete our project, then reopen the user's. `keep` only saves it."""
        notes = self._close(keep)
        notes["success"] = not notes.get("error")
        return notes

    def _close(self, keep: bool) -> Dict[str, Any]:
        notes: Dict[str, Any] = {"project": self.name, "created": self.created}
        if not self.created:
            return notes
        try:
            if self.is_current():
                project = self.pm.GetCurrentProject()
                notes["saved"] = save_project_if_safe(self.pm)["saved"]
                if keep:
                    notes["kept"] = True
                    return notes
                render = stop_render_before_close(project)
                if not render["safe"]:
                    notes.update(error=render["detail"], leftover=self.name)
                    return notes
                # CloseProject releases the session's lock; after a plain LoadProject the delete
                # keeps failing. Then reopen at once, so Resolve does not rest on the unsaveable
                # Untitled Project.
                notes["closed"] = bool(self.pm.CloseProject(project))
                if self.incumbent:
                    notes["restored"] = bool(self.pm.LoadProject(self.incumbent))
            else:
                notes["not_current"] = _name(self.pm.GetCurrentProject())
                if keep:
                    notes["kept"] = True
                    return notes
            if self.name == _name(self.pm.GetCurrentProject()) and not self.is_current():
                notes.update(error="the open project has our name but not our id", leftover=self.name)
                return notes
            deleted = delete_project_safely(self.pm, self.name, switch_to=self.incumbent)
            notes["deleted"] = deleted["success"]
            if deleted["success"]:
                self.created = False
            else:
                notes.update(error=deleted.get("detail"), leftover=self.name)
        except Exception as exc:
            notes.update(error=repr(exc), leftover=self.name)
        return notes

    def __enter__(self) -> "DisposableProject":
        self.start()
        return self

    def __exit__(self, *exc_info: Any) -> None:
        notes = self.close()
        if notes.get("error"):
            print(f"clean-up of {self.name} did not finish: {notes['error']}")


def make_disposable_dir(path: Union[str, Path]) -> Path:
    """Create `path` and mark it as ours. Refuses a folder that already holds anything."""
    path = Path(path)
    if path.is_symlink() or (path.exists() and (not path.is_dir() or any(path.iterdir()))):
        if path.is_symlink() or not (path / MARKER).is_file():
            raise DisposableProjectRefused(f"{path} already exists and was not made by this script")
        shutil.rmtree(path)
    path.mkdir(parents=True, exist_ok=True)
    (path / MARKER).write_text("Made by a davinci-resolve-mcp live script. Safe to delete.\n", encoding="utf-8")
    return path


def remove_disposable_dir(path: Union[str, Path]) -> bool:
    """Remove a folder made by `make_disposable_dir`. Anything else is left alone."""
    path = Path(path)
    if path.is_symlink() or not (path / MARKER).is_file():
        return False
    shutil.rmtree(path, ignore_errors=True)
    return not path.exists()
