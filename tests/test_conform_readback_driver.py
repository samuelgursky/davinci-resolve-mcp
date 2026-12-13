"""The read-back driver works in a project of its own, and only when nothing else is open.

It runs as a child process against a stand-in for Resolve's scripting module.
"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
DRIVER = ROOT / "resolve-advanced" / "vendor" / "conform-qc" / "adapters" / "resolve" / "driver.py"

FAKE = '''
import json, os, zipfile
S = json.loads(os.environ["FAKE_RESOLVE"])
CALLS = []
def note(*call):
    CALLS.append(call)
    with open(os.environ["FAKE_LOG"], "w", encoding="utf-8") as f:
        json.dump(CALLS, f)
class Folder:
    def GetClipList(self): return S["clips"]
    def GetSubFolderList(self): return []
class Pool:
    def GetRootFolder(self): return Folder()
    def ImportTimelineFromFile(self, path, options): note("import"); return Timeline() if S["imports"] else None
    def DeleteTimelines(self, timelines): return True
class Timeline:
    def GetUniqueId(self): return "imported"
    def GetStartFrame(self): return 0
    def GetItemListInTrack(self, kind, index): return []
class Project:
    def __init__(self, name): self.name = name
    def GetName(self): return self.name
    def GetTimelineCount(self): return S["timelines"]
    def GetMediaPool(self): return Pool()
class Manager:
    def GetCurrentProject(self): return Project(S["open"]) if S["open"] else None
    def LoadProject(self, name): note("load", name); return Project(name)
    def CreateProject(self, name): note("create", name); return Project(name)
    def ExportProject(self, name, path):
        note("export", name)
        with zipfile.ZipFile(path, "w") as z: z.writestr("project.xml", "x")
        return True
class Resolve:
    def GetProjectManager(self): return Manager()
def scriptapp(name): return Resolve()
'''


class ReadbackDriverTests(unittest.TestCase):
    def drive(self, *args, **state):
        state = {"open": None, "timelines": 0, "clips": [], "imports": True, **state}
        with tempfile.TemporaryDirectory() as folder:
            pathlib.Path(folder, "DaVinciResolveScript.py").write_text(FAKE, encoding="utf-8")
            log = pathlib.Path(folder, "calls.json")
            xml = pathlib.Path(folder, "in.xml")
            xml.write_text("<xmeml/>", encoding="utf-8")
            env = {**os.environ, "PYTHONPATH": folder, "FAKE_RESOLVE": json.dumps(state), "FAKE_LOG": str(log)}
            args = [str(xml) if a == "XML" else str(pathlib.Path(folder, "out.drp")) if a == "OUT" else a for a in args]
            done = subprocess.run([sys.executable, str(DRIVER), *args], env=env, capture_output=True, text=True,
                                  encoding="utf-8", timeout=120, check=False)
            calls = json.loads(log.read_text(encoding="utf-8")) if log.exists() else []
            return json.loads(done.stdout), [call[0] for call in calls]

    def test_an_open_project_is_never_switched_away_from(self) -> None:
        for state in ({"open": "Feature"}, {"open": "Untitled Project", "timelines": 1},
                      {"open": "Untitled Project", "clips": ["a"]}):
            for command in (("readback", "XML"), ("export-drp", "XML", "OUT"), ("readback-online", "XML", "a", "b")):
                with self.subTest(state=state, command=command[0]):
                    out, calls = self.drive(*command, **state)
                    self.assertFalse(out["ok"])
                    self.assertIn("open", out["error"])
                    self.assertEqual(calls, [])

    def test_with_nothing_open_it_works_in_its_own_project(self) -> None:
        for open_project in (None, "Untitled Project", "conformqc_p2"):
            with self.subTest(open=open_project):
                out, calls = self.drive("readback", "XML", open=open_project)
                self.assertTrue(out["ok"], out)
                self.assertIn("import", calls)

    def test_an_export_after_a_failed_import_is_a_failure(self) -> None:
        out, calls = self.drive("export-drp", "XML", "OUT", imports=False)
        self.assertFalse(out["ok"])
        self.assertIn("import", out["error"])
        self.assertNotIn("export", calls)
        self.assertTrue(self.drive("export-drp", "XML", "OUT")[0]["ok"])


if __name__ == "__main__":
    unittest.main()
