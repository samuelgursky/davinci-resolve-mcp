"""A stand-in ProjectManager that loses unsaved work the way Resolve does.

Switching, closing or quitting drops whatever the open project had not saved, and the
fake writes the project's name to `lost`. `fail[method]` makes one method answer
something else: a value, an exception to raise, or a list of answers to give in turn
(then the method works again). `calls` counts every call that would reach Resolve.
"""

from __future__ import annotations

from collections import Counter
from typing import Any, Dict, List, Optional

UNTITLED = "Untitled Project"
OK = object()  # in a `fail` list: answer normally this time


class _Counted:
    def __init__(self, manager: "FakeProjectManager", label: str) -> None:
        self._manager = manager
        self._label = label

    def _answer(self, method: str, normal):
        manager = self._manager
        key = f"{self._label}.{method}" if self._label else method
        manager.calls[key] += 1
        manager.log.append(key)
        planned = manager.fail.get(key, OK)
        if isinstance(planned, list):
            planned = planned.pop(0) if planned else OK
        if isinstance(planned, Exception):
            raise type(planned)(*planned.args)
        return normal() if planned is OK else planned


class FakeFolder(_Counted):
    def __init__(self, manager, clips=()):
        super().__init__(manager, "Folder")
        self.clips = list(clips)

    def GetName(self):
        return self._answer("GetName", lambda: "Master")

    def GetClipList(self):
        return self._answer("GetClipList", lambda: list(self.clips))

    def GetSubFolderList(self):
        return self._answer("GetSubFolderList", lambda: [])


class FakeProject(_Counted):
    def __init__(self, manager, name: str, uid: str, *, dirty: bool = False, clips=()):
        super().__init__(manager, "Project")
        self.name, self.uid, self.dirty = name, uid, dirty
        self.rendering = False
        self.settings: Dict[str, str] = {}
        self.root = FakeFolder(manager, clips)

    def GetName(self):
        return self._answer("GetName", lambda: self.name)

    def GetUniqueId(self):
        return self._answer("GetUniqueId", lambda: self.uid)

    def IsRenderingInProgress(self):
        return self._answer("IsRenderingInProgress", lambda: self.rendering)

    def StopRendering(self):
        def stop():
            self.rendering = False
        return self._answer("StopRendering", stop)

    def GetTimelineCount(self):
        return self._answer("GetTimelineCount", lambda: 0)

    def GetCurrentTimeline(self):
        return None

    def GetMediaPool(self):
        return self

    def GetRootFolder(self):
        return self.root

    def GetSetting(self, key=""):
        return self.settings.get(key)

    def SetSetting(self, key, value):
        self._manager.log.append(f"write:{self.name}")
        self.settings[key] = value
        self.dirty = True
        return True


class FakeProjectManager(_Counted):
    def __init__(self, open_name: Optional[str] = "Client Show", others=("Other Show",), *, dirty: bool = True):
        super().__init__(self, "")
        self.calls: Counter = Counter()
        self.log: List[str] = []
        self.fail: Dict[str, Any] = {}
        self.lost: List[str] = []
        self.deleted: List[str] = []
        self.database = {"DbType": "Disk", "DbName": "Local Database"}
        self.saved = {name: FakeProject(self, name, f"id-{name}")
                      for name in [*others, *([open_name] if open_name not in (None, UNTITLED) else [])]}
        if open_name == UNTITLED:
            self.open: Optional[FakeProject] = FakeProject(self, UNTITLED, "id-untitled", dirty=dirty,
                                                           clips=["clip"] if dirty else ())
        else:
            self.open = self.saved.get(open_name) if open_name else None
            if self.open:
                self.open.dirty = dirty

    def _leave(self):
        if self.open and self.open.dirty:
            self.lost.append(self.open.name)
            self.open.dirty = False
        self.open = None

    def _show(self, project):
        self._leave()
        self.open = project
        return project

    def GetCurrentProject(self):
        return self._answer("GetCurrentProject", lambda: self.open)

    def GetProjectListInCurrentFolder(self):
        return self._answer("GetProjectListInCurrentFolder", lambda: list(self.saved))

    def GetCurrentDatabase(self):
        return self._answer("GetCurrentDatabase", lambda: dict(self.database))

    def SaveProject(self):
        def save():
            if self.open is None or self.open.name == UNTITLED:
                return False
            self.open.dirty = False
            return True
        return self._answer("SaveProject", save)

    def LoadProject(self, name):
        return self._answer("LoadProject", lambda: self._show(self.saved[name]) if name in self.saved else None)

    def CreateProject(self, name, media_location_path=None):
        def create():
            if name in self.saved:
                return None
            self.saved[name] = FakeProject(self, name, f"id-{name}")
            return self._show(self.saved[name])
        return self._answer("CreateProject", create)

    def CloseProject(self, project):
        def close():
            if project is not self.open:
                return False
            self._leave()
            self.open = FakeProject(self, UNTITLED, "id-fresh-untitled")
            return True
        return self._answer("CloseProject", close)

    def DeleteProject(self, name):
        def delete():
            if self.open and self.open.name == name:
                return False  # the session holds its lock
            if name not in self.saved:
                return False
            self.deleted.append(name)
            return bool(self.saved.pop(name))
        return self._answer("DeleteProject", delete)

    def ImportProject(self, path, name=None):
        return self._answer("ImportProject", lambda: True)

    def RestoreProject(self, path, name=None):
        return self._answer("RestoreProject", lambda: True)

    def SetCurrentDatabase(self, info):
        def switch():
            self._leave()
            self.database = dict(info)
            return True
        return self._answer("SetCurrentDatabase", switch)

    def CreateCloudProject(self, settings):
        return self._answer("CreateCloudProject", lambda: self._show(FakeProject(self, "Cloud", "id-cloud")))

    def LoadCloudProject(self, settings):
        return self._answer("LoadCloudProject", lambda: self._show(FakeProject(self, "Cloud", "id-cloud")))

    def ImportCloudProject(self, path, settings):
        return self._answer("ImportCloudProject", lambda: True)

    def RestoreCloudProject(self, path, settings):
        return self._answer("RestoreCloudProject", lambda: True)

    def OpenFolder(self, name):
        return self._answer("OpenFolder", lambda: True)

    def GotoRootFolder(self):
        return self._answer("GotoRootFolder", lambda: True)

    def GotoParentFolder(self):
        return self._answer("GotoParentFolder", lambda: True)


class FakeResolve:
    CLOUD_SETTING_PROJECT_NAME = "name"
    CLOUD_SETTING_PROJECT_MEDIA_PATH = "media"
    CLOUD_SETTING_SYNC_MODE = "sync"
    CLOUD_SYNC_PROXY_ONLY = "proxy"

    def __init__(self, manager: FakeProjectManager):
        self.manager = manager
        self.quits = 0
        self.on_quit = lambda: None

    def GetProjectManager(self):
        return self.manager

    def GetVersion(self):
        return [19, 1, 3, 7, ""]

    def GetVersionString(self):
        return "19.1.3.7"

    def GetProductName(self):
        return "DaVinci Resolve Studio"

    def GetCurrentPage(self):
        return "edit"

    def Quit(self):
        self.quits += 1
        self.manager.log.append("Quit")
        self.manager._leave()
        self.on_quit()
