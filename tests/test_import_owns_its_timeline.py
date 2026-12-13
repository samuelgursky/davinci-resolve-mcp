"""An import may hand back a timeline that was already there.

Resolve returns the existing timeline when the name inside the file matches one.
Nothing may be deleted or relinked unless its id was absent before the import.
"""

import importlib.util
import itertools
import os
import shutil
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

from src import server as s
from src.granular import media_pool as g_pool


class Clip:
    def __init__(self, path):
        self.path = path

    def GetClipProperty(self, key=None):
        return self.path if key == "File Path" else {"File Path": self.path}

    def GetUniqueId(self):
        return self.path


class Item:
    def __init__(self, clip):
        self.clip = clip

    def GetMediaPoolItem(self):
        return self.clip


class Timeline:
    def __init__(self, uid, clips=()):
        self.uid, self.items = uid, [Item(clip) for clip in clips]

    def GetUniqueId(self):
        return self.uid

    def GetName(self):
        return f"name-{self.uid}"

    def GetTrackCount(self, kind):
        return 1 if kind == "video" else 0

    def GetItemListInTrack(self, kind, index):
        return list(self.items)


class Project:
    def __init__(self, timelines):
        self.timelines = list(timelines)
        self.current = self.timelines[0] if self.timelines else None
        self.count_readable = True

    def GetName(self):
        return "Show"

    def GetTimelineCount(self):
        return len(self.timelines) if self.count_readable else None

    def GetTimelineByIndex(self, index):
        return self.timelines[index - 1] if 1 <= index <= len(self.timelines) else None

    def GetCurrentTimeline(self):
        return self.current

    def SetCurrentTimeline(self, timeline):
        self.current = timeline
        return True


class Pool:
    def __init__(self, project, returns=None, new=None):
        self.project, self.returns, self.new = project, returns, new
        self.deleted, self.relinked, self.imports = [], [], []

    def ImportTimelineFromFile(self, path, options=None):
        self.imports.append(path)
        if self.new is not None:
            self.project.timelines.append(self.new)
            return self.new
        return self.returns

    def GetRootFolder(self):
        return None

    def RelinkClips(self, clips, folder):
        self.relinked.extend(clip.path for clip in clips)
        return True

    def DeleteTimelines(self, timelines):
        self.deleted.extend(tl.uid for tl in timelines)
        for tl in timelines:
            self.project.timelines.remove(tl)
        return True


class ImportCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="import_owns_")
        self.addCleanup(shutil.rmtree, self.dir, True)

    def _file(self, name, text="x"):
        path = os.path.join(self.dir, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        return path


class RelinkAfterTheTimelineIsProvenNew(ImportCase):
    def _import(self, proj, pool, **params):
        return s._import_timeline_checked(proj, pool, {
            "path": self._file("cut.aaf"), "relink_search_roots": [self.dir],
            "require_temp_path": False, **params})

    def test_an_existing_timeline_is_not_relinked(self):
        for params in ({}, {"timeline_name": "New Cut"}):
            with self.subTest(params=params):
                existing = Timeline("old", [Clip("/gone/a.mov")])
                proj = Project([existing])
                pool = Pool(proj, returns=existing)
                out = self._import(proj, pool, **params)
                self.assertEqual(pool.relinked, [])
                self.assertFalse(out.get("created_new"))

    def test_an_import_that_cannot_be_told_apart_is_not_relinked(self):
        existing = Timeline("old", [Clip("/gone/a.mov")])
        proj = Project([existing])
        proj.count_readable = False
        pool = Pool(proj, returns=existing)
        out = self._import(proj, pool)
        self.assertEqual(pool.relinked, [])
        self.assertIsNone(out["created_new"])

    def test_a_new_timeline_is_relinked_where_media_is_missing(self):
        online = self._file("online.mov")
        new = Timeline("new", [Clip("/gone/a.mov"), Clip(online)])
        proj = Project([Timeline("old")])
        pool = Pool(proj, new=new)
        out = self._import(proj, pool)
        self.assertTrue(out["created_new"], out)
        self.assertEqual(pool.relinked, ["/gone/a.mov"])
        self.assertEqual(out["media"], {"total": 2, "linked": 1, "offline": 1})


class RoundTripCleansUpOnlyItsOwn(ImportCase):
    def _probe(self, proj, pool, **params):
        export = {"success": True, "path": self._file("cut.drt")}
        with mock.patch.object(s, "_render_temp_path_ok", return_value=True), \
             mock.patch.object(s, "_timeline_export_spec",
                               return_value={"requested": "drt", "extension": ".drt"}), \
             mock.patch.object(s, "_export_timeline_checked", return_value=export), \
             mock.patch.object(s, "_drt_looks_tool_authored", return_value=None), \
             mock.patch.object(s, "_timeline_conform_snapshot", return_value={}), \
             mock.patch.object(s, "_compare_timeline_snapshots", return_value={}):
            return s._probe_interchange_roundtrip(proj, pool, proj.timelines[0], {"format": "drt", **params})

    def test_an_existing_timeline_is_never_deleted(self):
        existing = Timeline("old")
        proj = Project([existing])
        pool = Pool(proj, returns=existing)
        out = self._probe(proj, pool)
        self.assertEqual(pool.deleted, [])
        self.assertFalse(out["cleanup"]["success"])
        self.assertIn("already", out["cleanup"]["reason"])

    def test_the_imported_copy_is_still_deleted(self):
        proj = Project([Timeline("old")])
        pool = Pool(proj, new=Timeline("new"))
        out = self._probe(proj, pool)
        self.assertEqual(pool.deleted, ["new"])
        self.assertTrue(out["success"] and out["cleanup"]["success"], out)


class SelectingTimelinesInAProjectFile(ImportCase):
    def _import(self, **params):
        containers = [{"name": f"Reel {n}", "kind": "timeline", "index": n, "entry": f"e{n}"} for n in range(3)]
        path = os.path.join(self.dir, "show.drp")
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("x", "x")
        with mock.patch.object(s, "_drp_seq_containers", return_value=containers), \
             mock.patch.object(s, "_extract_seqcontainer_from_drp"):
            return s._import_from_drp(None, None, {"drpPath": path, "dry_run": True, **params})

    def test_index_zero_is_the_first_timeline_not_all_of_them(self):
        for params in ({"timelineIndexes": 0}, {"timeline_indexes": [0]}, {"timelineIndexes": "0"}):
            with self.subTest(params=params):
                self.assertEqual([r["index"] for r in self._import(**params)["results"]], [0])

    def test_an_empty_selection_is_refused(self):
        for params in ({"timelineIndexes": []}, {"timelineNames": []}, {"timelineNames": ""},
                       {"timelineIndexes": "x"}, {"timelineIndexes": True}):
            with self.subTest(params=params):
                self.assertIn("error", self._import(**params))

    def test_no_selection_still_means_all(self):
        self.assertEqual(len(self._import()["results"]), 3)
        self.assertEqual([r["index"] for r in self._import(timelineNames="Reel 2")["results"]], [2])


class OtherImports(ImportCase):
    def test_search_roots_do_not_send_otio_through_the_xml_pass(self):
        proj = Project([Timeline("old")])
        pool = Pool(proj, new=Timeline("new"))
        path = self._file("cut.otio", "{}")
        with mock.patch.object(s, "sanitize_timeline_xml") as sanitize:
            out = s._import_timeline_checked(proj, pool, {
                "path": path, "relink_search_roots": [self.dir], "require_temp_path": False})
        sanitize.assert_not_called()
        self.assertTrue(out["success"], out)
        self.assertEqual(pool.imports, [path])

    def test_a_bin_file_can_be_imported(self):
        pool = mock.Mock(ImportFolderFromFile=mock.Mock(return_value=True))
        path = self._file("bin.drb")
        self.assertTrue(s._safe_import_folder(pool, {"path": path})["success"])
        pool.ImportFolderFromFile.assert_called_once_with(path, "")
        self.assertIn("error", s._safe_import_folder(pool, {"path": path + ".gone"}))

    def test_importing_nothing_is_not_a_success(self):
        pool = mock.Mock(ImportMedia=mock.Mock(return_value=[]))
        path = self._file("f_001.png")
        with mock.patch.object(s, "_set_current_folder_temporarily", return_value=(None, None)):
            for out in (s._safe_import_media(pool, {"paths": [path]}),
                        s._safe_import_sequence(pool, {"FilePath": os.path.join(self.dir, "f_%03d.png"),
                                                       "StartIndex": 1, "EndIndex": 1})):
                self.assertFalse(out["success"], out)
                self.assertIn("error", out)
            pool.ImportMedia.return_value = [Clip(path)]
            self.assertTrue(s._safe_import_media(pool, {"paths": [path]})["success"])

    def test_escaped_names_are_not_called_cross_linked(self):
        path = os.path.join(self.dir, "a.drt")
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("SeqContainer/1.xml",
                             "<MediaFilePath>C:\\\\Cut &amp; Paste\\\\a.mov</MediaFilePath>".replace("\\\\", "\\"))
        expected = s._drt_expected_media_paths(path)
        self.assertEqual(expected, {"C:\\Cut & Paste\\a.mov"})
        timeline = Timeline("t", [Clip("C:/Cut & Paste/a.mov")])
        self.assertEqual(s._timeline_cross_link_check(timeline, expected)["missing"], [])
        timeline = Timeline("t", [Clip("C:/Other/a.mov")])
        self.assertEqual(s._timeline_cross_link_check(timeline, expected)["missing"], sorted(expected))

    def test_two_missing_clips_of_one_name_stay_two_rows(self):
        for card in ("A", "B"):
            os.makedirs(os.path.join(self.dir, card))
            self._file(os.path.join(card, "C0001.mov"))
        rows = [{"file_path": f"/gone/{card}/C0001.mov", "name": "C0001"} for card in ("A", "B", "B")]
        with mock.patch.object(s, "_detect_missing_media",
                               return_value={"missing": rows, "missing_count": 3, "diagnosis": {}}):
            plan = s._build_relink_plan(None, {
                "search_roots": [self.dir], "skip_search_when_volume_missing": False})
        self.assertEqual([c["file_path"] for c in plan["candidates"]],
                         ["/gone/A/C0001.mov", "/gone/B/C0001.mov"])
        self.assertEqual([c["timeline_occurrence_count"] for c in plan["candidates"]], [1, 2])
        self.assertTrue(all(c["candidate_count"] == 2 and c["ambiguous"] for c in plan["candidates"]))

    def test_the_separate_import_tool_says_whether_it_made_the_timeline(self):
        existing = Timeline("old")
        for new in (None, Timeline("new")):
            proj = Project([existing])
            pool = Pool(proj, returns=existing, new=new)
            with mock.patch.object(g_pool, "_get_mp", return_value=(proj, pool, None)):
                out = getattr(g_pool.import_timeline_from_file, "__wrapped__",
                              g_pool.import_timeline_from_file)(file_path="/x.xml")
            self.assertEqual(out["created_new"], new is not None)

    def test_the_plain_import_action_says_it_too(self):
        existing = Timeline("old")
        for new in (None, Timeline("new")):
            proj = Project([existing])
            pool = Pool(proj, returns=existing, new=new)
            with mock.patch.object(s, "_get_mp", return_value=(None, proj, pool, None)), \
                 mock.patch.object(s, "get_resolve", return_value=None):
                out = s.media_pool("import_timeline", {"path": "/x.xml"})
            self.assertEqual(out["created_new"], new is not None, out)

    def test_the_conform_driver_deletes_only_its_own_import(self):
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "resolve-advanced",
                            "vendor", "conform-qc", "adapters", "resolve", "driver.py")
        spec = importlib.util.spec_from_file_location("conform_driver_under_test", path)
        driver = importlib.util.module_from_spec(spec)
        # The script runs on import; with no command it defines everything and exits.
        with mock.patch.dict(sys.modules, {"DaVinciResolveScript": mock.Mock()}), \
             mock.patch.object(sys, "argv", ["driver.py"]), mock.patch("builtins.print"), \
             self.assertRaises(SystemExit):
            spec.loader.exec_module(driver)
        xml = self._file("cut.xml", "<xmeml/>")
        commands = (lambda: driver.cmd_readback(mock.Mock(), xml, "p", "tl"),
                    lambda: driver.cmd_readback_online(mock.Mock(), xml, "a", "b", "p", "tl"))
        for command, (new, deleted) in itertools.product(commands, ((None, []), (Timeline("new"), ["new"]))):
            with self.subTest(new=bool(new)):
                existing = Timeline("old")
                proj = Project([existing])
                pool = Pool(proj, returns=existing, new=new)
                proj.GetMediaPool = lambda: pool
                for timeline in (existing, new):
                    if timeline:
                        timeline.items = []
                        timeline.GetStartFrame = lambda: 0
                with mock.patch.object(driver, "get_project", return_value=proj), \
                     mock.patch.object(driver, "out") as out:
                    command()
                self.assertEqual(pool.deleted, deleted)
                self.assertEqual("timeline_kept" in out.call_args[0][0], not deleted)


if __name__ == "__main__":
    unittest.main()
