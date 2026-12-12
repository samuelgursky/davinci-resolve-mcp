"""The throwaway-project helper never closes, deletes or loses a project it did not make."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src.utils import project_cleanup
from src.utils.disposable_project import (
    MARKER,
    DisposableProject,
    DisposableProjectRefused,
    make_disposable_dir,
    remove_disposable_dir,
)


class _Root:
    def __init__(self, clips):
        self.clips = clips

    def GetClipList(self):
        return self.clips

    def GetSubFolderList(self):
        return []


class _Project:
    def __init__(self, name, uid, clips=()):
        self.name, self.uid, self.clips = name, uid, list(clips)

    def GetName(self):
        return self.name

    def GetUniqueId(self):
        return self.uid

    def GetTimelineCount(self):
        return 0

    def GetMediaPool(self):
        return mock.Mock(GetRootFolder=lambda: _Root(self.clips))

    def IsRenderingInProgress(self):
        return False


class FakeResolve:
    """Holds projects by name, like the Project Manager, and records every change."""

    def __init__(self, current="Client Job", others=(), create=True, save=True):
        self.store = {n: _Project(n, f"uid-{n}") for n in (current, *others)}
        self.listed = {n for n in self.store if n != "Untitled Project"}
        self.current = self.store[current]
        self.create_ok, self.save_ok = create, save
        self.auto_load = True
        self.changes = []

    def GetProjectManager(self):
        return self

    def GetCurrentProject(self):
        return self.current

    def GetProjectListInCurrentFolder(self):
        return sorted(self.listed)

    def SaveProject(self):
        self.changes.append(("save", self.current.name))
        return self.save_ok

    def CreateProject(self, name):
        self.changes.append(("create", name))
        if not self.create_ok:
            return None
        self.store[name] = _Project(name, f"uid-{name}")
        self.listed.add(name)
        if self.auto_load:
            self.current = self.store[name]
        return self.store[name]

    def LoadProject(self, name):
        self.changes.append(("load", name))
        if name not in self.listed:
            return None
        self.current = self.store[name]
        return self.current

    def CloseProject(self, project):
        self.changes.append(("close", project.name))
        self.current = _Project("Untitled Project", "uid-untitled")
        return True

    def DeleteProject(self, name):
        self.changes.append(("delete", name))
        if self.current.name == name or name not in self.listed:
            return False
        self.listed.discard(name)
        self.store.pop(name)
        return True

    def touched(self, name):
        return [c for c in self.changes if c[0] in ("close", "delete") and c[1] == name]


class DisposableProjectTests(unittest.TestCase):
    def setUp(self):
        sleep = mock.patch.object(project_cleanup.time, "sleep")
        sleep.start()
        self.addCleanup(sleep.stop)

    def test_control_normal_run_makes_uses_and_removes_only_its_own(self):
        resolve = FakeResolve()
        with DisposableProject(resolve, "PIX") as scratch:
            self.assertTrue(scratch.name.startswith("PIX_"))
            self.assertIs(resolve.current, scratch.project)
        self.assertEqual(resolve.current.name, "Client Job")
        self.assertEqual(resolve.listed, {"Client Job"})
        self.assertEqual(resolve.touched("Client Job"), [])

    def test_names_never_repeat(self):
        resolve = FakeResolve()
        self.assertNotEqual(DisposableProject(resolve, "A").name, DisposableProject(resolve, "A").name)

    def test_failed_create_touches_nothing(self):
        resolve = FakeResolve(create=False)
        scratch = DisposableProject(resolve, "PIX")
        with self.assertRaises(DisposableProjectRefused):
            scratch.start()
        scratch.close()
        self.assertEqual([c for c in resolve.changes if c[0] not in ("save", "create")], [])
        self.assertEqual(resolve.current.name, "Client Job")

    def test_create_that_does_not_switch_and_will_not_load_is_undone(self):
        resolve = FakeResolve()
        resolve.auto_load = False
        resolve.LoadProject = lambda name: None
        with self.assertRaises(RuntimeError):
            DisposableProject(resolve, "PIX").start()
        self.assertEqual(resolve.current.name, "Client Job")
        self.assertEqual(resolve.touched("Client Job"), [])
        self.assertEqual(resolve.listed, {"Client Job"})

    def test_refuses_when_the_users_project_will_not_save(self):
        resolve = FakeResolve(save=False)
        with self.assertRaisesRegex(DisposableProjectRefused, "could not be saved"):
            DisposableProject(resolve, "PIX").start()
        self.assertEqual(resolve.changes, [("save", "Client Job")])

    def test_refuses_an_unsaved_project_with_content(self):
        resolve = FakeResolve(current="Untitled Project")
        resolve.current.clips = ["clip"]
        with self.assertRaisesRegex(DisposableProjectRefused, "never been saved"):
            DisposableProject(resolve, "PIX").start()
        self.assertEqual(resolve.changes, [])

    def test_refuses_when_unsaved_content_cannot_be_read(self):
        resolve = FakeResolve(current="Untitled Project")
        resolve.current.GetMediaPool = lambda: None
        with self.assertRaises(DisposableProjectRefused):
            DisposableProject(resolve, "PIX").start()

    def test_control_an_empty_untitled_project_is_fine(self):
        resolve = FakeResolve(current="Untitled Project")
        with DisposableProject(resolve, "PIX"):
            pass
        self.assertEqual(resolve.listed, set())

    def test_refuses_when_the_users_project_could_not_be_reopened(self):
        resolve = FakeResolve()
        resolve.listed.clear()
        with self.assertRaisesRegex(DisposableProjectRefused, "reopened"):
            DisposableProject(resolve, "PIX").start()
        self.assertEqual(resolve.changes, [])

    def test_user_switched_away_their_project_is_left_open(self):
        resolve = FakeResolve(others=("Other Job",))
        scratch = DisposableProject(resolve, "PIX")
        scratch.start()
        resolve.current = resolve.store["Other Job"]
        with self.assertRaises(RuntimeError):
            scratch.require_current()
        before = len(resolve.changes)
        notes = scratch.close()
        self.assertEqual(notes["not_current"], "Other Job")
        self.assertEqual(resolve.current.name, "Other Job")
        self.assertEqual(resolve.changes[before:], [("delete", scratch.name)])

    def test_same_name_but_another_id_is_not_ours(self):
        resolve = FakeResolve()
        scratch = DisposableProject(resolve, "PIX")
        scratch.start()
        resolve.current = _Project(scratch.name, "someone-else")
        notes = scratch.close()
        self.assertIn("not our id", notes["error"])
        self.assertEqual(resolve.touched(scratch.name), [])

    def test_failed_delete_is_reported(self):
        resolve = FakeResolve()
        scratch = DisposableProject(resolve, "PIX")
        scratch.start()
        resolve.DeleteProject = lambda name: False
        self.assertEqual(scratch.close()["leftover"], scratch.name)

    def test_keep_saves_and_leaves_it(self):
        resolve = FakeResolve()
        scratch = DisposableProject(resolve, "PIX")
        scratch.start()
        self.assertTrue(scratch.close(keep=True)["kept"])
        self.assertIn(scratch.name, resolve.listed)
        self.assertEqual(resolve.touched(scratch.name), [])

    def test_an_error_in_the_run_still_restores(self):
        resolve = FakeResolve()
        with self.assertRaises(ZeroDivisionError):
            with DisposableProject(resolve, "PIX"):
                1 / 0
        self.assertEqual(resolve.current.name, "Client Job")


class DisposableDirTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)

    def test_a_folder_someone_else_made_is_refused_and_never_removed(self):
        theirs = self.base / "renders"
        theirs.mkdir()
        (theirs / "final.mov").write_bytes(b"x")
        with self.assertRaises(DisposableProjectRefused):
            make_disposable_dir(theirs)
        self.assertFalse(remove_disposable_dir(theirs))
        self.assertTrue((theirs / "final.mov").is_file())

    def test_control_our_own_folder_is_reused_and_removed(self):
        ours = make_disposable_dir(self.base / "a" / "renders")
        (ours / "old.mov").write_bytes(b"x")
        make_disposable_dir(ours)
        self.assertEqual([p.name for p in ours.iterdir()], [MARKER])
        self.assertTrue(remove_disposable_dir(ours))
        self.assertFalse(ours.exists())

    @unittest.skipUnless(hasattr(os, "symlink") and os.name != "nt", "needs symlinks")
    def test_a_symlink_is_never_followed(self):
        target = make_disposable_dir(self.base / "target")
        link = self.base / "link"
        link.symlink_to(target)
        with self.assertRaises(DisposableProjectRefused):
            make_disposable_dir(link)
        self.assertFalse(remove_disposable_dir(link))
        self.assertTrue((target / MARKER).is_file())


if __name__ == "__main__":
    unittest.main()
