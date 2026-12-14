"""An edit says it worked only when something read back shows it.

Fakes only. Each case has a step whose result Resolve does not confirm.
"""

import ast
import unittest
from pathlib import Path
from unittest import mock

import src.server as server
from src.granular import graph as granular_graph
from src.granular import media_pool_item as granular_item
from src.granular import project as granular_project
from tests.test_conform_session_gaps import ReplaceSourceRangeTest as _Slip
from tests.test_conform_session_gaps import _SlipItem


class SlipGradeTest(unittest.TestCase):
    _fixture, _run = _Slip._fixture, _Slip._run

    def _slip(self, refuse):
        proj, tl, _, original = self._fixture()
        real = _SlipItem.CopyGrades

        def copy(item, targets):
            return False if refuse(item, original) else real(item, targets)

        with mock.patch.object(_SlipItem, "CopyGrades", copy):
            return self._run(proj, tl, {"timeline_item_id": original.uid, "source_start": 160}), tl, original

    def test_the_original_stays_when_its_grade_was_not_saved(self):
        out, tl, original = self._slip(lambda item, source: item is source)
        self.assertEqual(out["error"]["code"], "SLIP_GRADE_COPY_FAILED")
        self.assertEqual(tl.tracks, {1: [original]})

    def test_the_copy_holding_the_grade_stays_when_the_second_copy_fails(self):
        out, tl, _ = self._slip(lambda item, source: item is not source)
        self.assertEqual(out["error"]["code"], "SLIP_GRADE_COPY_FAILED")
        recovery = out["error"]["state"]["recovery"]
        self.assertEqual(recovery["temp_track"], 2)
        self.assertEqual(tl.tracks[2][0].uid, recovery["temp_item_id"])
        self.assertEqual(tl.tracks[2][0].grade_from, "the-grade")

    def test_control_a_clean_slip(self):
        out, tl, _ = self._slip(lambda item, source: False)
        self.assertTrue(out["verified"], out)
        self.assertEqual(list(tl.tracks), [1])


class Clip:
    def __init__(self, uid, start=100, length=10, media=None):
        self.uid, self.start, self.length, self.media = uid, start, length, media

    def GetUniqueId(self):
        return self.uid

    def GetName(self):
        return "clip"

    def GetStart(self):
        return self.start

    def GetEnd(self):
        return self.start + self.length

    def GetDuration(self):
        return self.length

    def GetMediaPoolItem(self):
        return self.media


class DuplicateTest(unittest.TestCase):
    """Resolve can hand back an item with no id; the track is then searched for it."""

    def _append(self, appended):
        media = mock.Mock()
        media.GetUniqueId.return_value = "media"
        track = [Clip("already-there", media=media)]
        tl = mock.Mock()
        tl.GetItemListInTrack.side_effect = lambda kind, index: list(track)
        tl.GetTrackCount.return_value = 1
        info = {"mediaPoolItem": media, "startFrame": 0, "endFrame": 10, "recordFrame": 100,
                "trackIndex": 1, "mediaType": 1}

        def append(*_args, **_kw):
            if appended:
                track.append(Clip("new", media=media))
            return [Clip("", media=media)]

        with mock.patch.object(server, "_append_clip_info_from_timeline_item", return_value=(info, None)), \
             mock.patch.object(server, "_guarded_append", append), \
             mock.patch.object(server, "_timeline_item_track_info", return_value=(("video", 1), None)), \
             mock.patch.object(server, "_timeline_item_summary", return_value={}):
            row, _, err = server._append_and_recover_timeline_item(
                mock.Mock(), tl, Clip("source", start=0, media=media), track_type="video",
                dest_track=1, record_frame=100, copy_properties=[], source_timeline_item_id="source")
        self.assertIsNone(err)
        return row

    def test_a_clip_that_was_already_there_is_not_the_duplicate(self):
        row = self._append(appended=False)
        self.assertFalse(row["duplicate_verified"])
        self.assertNotEqual(row.get("timeline_item_id"), "already-there")

    def test_control_the_new_clip_is_found(self):
        row = self._append(appended=True)
        self.assertTrue(row["duplicate_verified"])
        self.assertEqual(row["timeline_item_id"], "new")


class Graph:
    def __init__(self, lands_on=None, nodes=1):
        self.nodes, self.lands_on, self.applied = nodes, lands_on, 0

    def GetNumNodes(self):
        return self.nodes

    def GetNodeLabel(self, _index):
        return ""

    def GetLUT(self, _index):
        return ""

    def ApplyGradeFromDRX(self, _path, _mode):
        self.applied += 1
        (self.lands_on or self).nodes += 1
        return True


class GradedClip(Clip):
    def __init__(self, uid, graph, group=None):
        super().__init__(uid)
        self.graph, self.group = graph, group

    def GetNodeGraph(self):
        return self.graph

    def GetColorGroup(self):
        return self.group


def color_group(pre):
    group = mock.Mock()
    group.GetPreClipNodeGraph.return_value = pre
    group.GetPostClipNodeGraph.return_value = Graph()
    return group


class TracePlanTest(unittest.TestCase):
    def _apply(self, clips, timeline_graph=None):
        rows = [{"status": "apply", "reason": None, "ambiguous": False, "source": "S", "method": "m",
                 "confidence": 1.0, "drx_path": "/x.drx",
                 "target": {"name": clip.uid, "start": 100, "duration": 10}, "live": {"id": clip.uid}, "_item": clip} for clip in clips]
        tl = mock.Mock()
        tl.GetName.return_value = "T"
        tl.GetNodeGraph.return_value = timeline_graph or Graph()
        resolve = mock.Mock()
        resolve.GetCurrentPage.return_value = "color"
        with mock.patch.object(server, "_load_trace_plan", return_value=({"matches": []}, None)), \
             mock.patch.object(server, "_get_tl", return_value=(None, tl, None)), \
             mock.patch.object(server, "_resolve_trace_plan", return_value=rows), \
             mock.patch.object(server, "_confirm_token_required", return_value=False), \
             mock.patch.object(server, "_trace_report", return_value=None), \
             mock.patch.object(server, "get_resolve", return_value=resolve):
            return server._apply_trace_plan({})

    def test_a_grade_that_landed_in_the_group_is_a_failure_and_stops_the_batch(self):
        pre = Graph()
        clips = [GradedClip("one", Graph(lands_on=pre), color_group(pre)), GradedClip("two", Graph())]
        out = self._apply(clips)
        self.assertFalse(out["success"])
        self.assertEqual(out["applied"]["count"], 0)
        self.assertEqual([row["reason"] for row in out["failed"]], ["applied_to_other_graph", "not_attempted"])
        self.assertEqual(out["failed"][0]["changed_graphs"], ["color_group_pre"])
        self.assertEqual(clips[1].graph.applied, 0)

    def test_a_grade_that_landed_on_the_timeline_is_reported(self):
        whole = Graph()
        out = self._apply([GradedClip("one", Graph(lands_on=whole))], timeline_graph=whole)
        self.assertFalse(out["success"])
        self.assertEqual(out["failed"][0]["changed_graphs"], ["timeline"])

    def test_control_each_clip_takes_its_own_grade(self):
        clips = [GradedClip("one", Graph()), GradedClip("two", Graph(), color_group(Graph()))]
        out = self._apply(clips)
        self.assertTrue(out["success"], out)
        self.assertEqual([clip.graph.applied for clip in clips], [1, 1])

    def test_the_known_traps_are_attached_to_the_action(self):
        from src.utils.api_truth import traps_for
        self.assertIn("Graph.ApplyGradeFromDRX (grade lands in another graph)",
                      [entry["symbol"] for entry in traps_for("timeline_item_color", "apply_trace_plan")])


class GranularDrxTest(unittest.TestCase):
    def _apply(self, clip):
        tl = mock.Mock()
        tl.GetNodeGraph.return_value = Graph()
        with mock.patch.object(granular_graph, "_get_timeline_item", return_value=(clip, None)), \
             mock.patch.object(granular_graph, "_get_timeline", return_value=(None, tl, None)):
            return granular_graph.graph_apply_grade_from_drx.__wrapped__("/x.drx")

    def test_a_grade_in_the_group_is_not_success(self):
        pre = Graph()
        out = self._apply(GradedClip("one", Graph(lands_on=pre), color_group(pre)))
        self.assertFalse(out["success"])
        self.assertEqual(out["changed_graphs"], ["color_group_pre"])

    def test_control_a_grade_on_the_clip(self):
        self.assertEqual(self._apply(GradedClip("one", Graph(), color_group(Graph()))), {"success": True})


class ReelNameTest(unittest.TestCase):
    """Resolve answers True for a Reel Name it then ignores."""

    def _clip(self, kept):
        clip = mock.Mock()
        clip.GetUniqueId.return_value = "c"
        clip.GetMetadata.return_value = {"Reel Name": "A001"}
        clip.GetThirdPartyMetadata.return_value = {}
        clip.GetClipProperty.side_effect = lambda key="": ("A001" if kept else "old") if key == "Reel Name" else None
        clip.SetMetadata.return_value = clip.SetClipProperty.return_value = True
        return clip

    def test_copied_metadata(self):
        for kept in (False, True):
            clip = self._clip(kept)
            with mock.patch.object(server, "_find_clip", return_value=clip):
                out = server._copy_metadata(None, {"source_clip_id": "s", "target_clip_ids": ["c"]})
            self.assertIs(out["success"], kept)

    def test_single_tools(self):
        pool = mock.Mock()
        calls = (lambda: granular_item.set_clip_metadata.__wrapped__("c", {"Reel Name": "A001"}),
                 lambda: granular_item.set_clip_property.__wrapped__("c", "Reel Name", "A001"))
        for call in calls:
            for kept in (False, True):
                with mock.patch.object(granular_item, "_get_mp", return_value=(None, pool, None)), \
                     mock.patch.object(granular_item, "_find_clip_by_id", return_value=self._clip(kept)):
                    out = call()
                self.assertIs(out["success"], kept, out)


    def test_every_metadata_write_is_followed_by_the_check(self):
        root = Path(server.project_dir)
        missing = []
        for name in ("src/server.py", "src/granular/media_pool_item.py"):
            for node in ast.parse((root / name).read_text(encoding="utf-8")).body:
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                attributes = {n.attr for n in ast.walk(node) if isinstance(n, ast.Attribute)}
                names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
                if "SetMetadata" in attributes and not names & {"_verify_writeback", "_reel_name_checked"}:
                    missing.append(f"{name}: {node.name}")
        self.assertEqual(missing, [])


class Keyed:
    """An input on a spline whose key list can stop being readable."""

    def __init__(self, keys, after="keys"):
        self.keys, self.after, self.deleted = list(keys), after, False

    def GetConnectedOutput(self):
        if self.deleted and self.after == "detached":
            return None
        output = mock.Mock()
        output.GetTool.return_value = self
        return output

    def DeleteKeyFrames(self, frame):
        self.deleted = True
        self.keys = [key for key in self.keys if key != frame]

    def GetKeyFrames(self):
        if self.after == "never" or (self.deleted and self.after in ("raises", "none", "detached")):
            if self.after == "raises":
                raise RuntimeError("gone")
            return None
        return dict(enumerate(self.keys, 1))


class KeyframeReadbackTest(unittest.TestCase):
    def _delete(self, inp):
        return server._fusion_delete_keyframe({"Size": inp}, {"tool_name": "T", "input_name": "Size", "time": 10})

    def test_an_unreadable_list_is_not_a_deleted_key(self):
        for after in ("raises", "none"):
            out = self._delete(Keyed([10.0, 20.0], after))
            self.assertEqual(out["error"]["code"], "FUSION_DELETE_KEYFRAME_UNVERIFIED", after)

    def test_an_unreadable_list_is_not_a_missing_key(self):
        out = self._delete(Keyed([10.0], "never"))
        self.assertEqual(out["error"]["code"], "FUSION_KEYFRAMES_UNREADABLE")

    def test_stray_keys_are_not_called_removed_unread(self):
        out = server._fusion_remove_stray_keys(Keyed([0.0, 10.0], "raises"), [0.0])
        self.assertEqual(out["removed_stray_keys"], [])
        self.assertIn("warning", out)

    def test_control_a_confirmed_delete(self):
        self.assertEqual(self._delete(Keyed([10.0, 20.0]))["remaining_keyframes"], [20.0])
        self.assertEqual(self._delete(Keyed([10.0]))["remaining_keyframes"], [])
        self.assertEqual(self._delete(Keyed([10.0], "detached"))["remaining_keyframes"], [])


class GranularSaveTest(unittest.TestCase):
    def _save(self, name):
        project = mock.Mock()
        project.GetName.return_value = name
        pm = mock.Mock()
        pm.GetCurrentProject.return_value = project
        pm.SaveProject.return_value = True
        with mock.patch.object(granular_project, "get_current_project", return_value=(pm, project)):
            return granular_project.save_project(), pm

    def test_the_call_that_never_returns_is_not_made(self):
        text, pm = self._save("Untitled Project")
        pm.SaveProject.assert_not_called()
        self.assertTrue(text.startswith("Error"), text)

    def test_control_a_named_project_is_saved(self):
        text, pm = self._save("Reel 1")
        pm.SaveProject.assert_called_once_with()
        self.assertIn("Successfully saved", text)


if __name__ == "__main__":
    unittest.main()
