"""No page switch while playback runs, and no node read that can crash Resolve."""
import ast
import unittest
from pathlib import Path
from unittest import mock

import src.server as server
from src.granular import graph as granular_graph
from src.utils import node_tools, page_lock, playback_guard

SRC = Path(__file__).resolve().parent.parent / "src"


class Timeline:
    def __init__(self, playing):
        self.playing, self.reads = playing, 0

    def GetCurrentTimecode(self):
        self.reads += 1
        return f"01:00:00:{self.reads % 24 if self.playing else 0:02d}"


class Resolve:
    def __init__(self, playing=False, page="edit", version=(19, 1, 3, 7, "")):
        self.page, self.opened, self.version = page, [], list(version)
        self.timeline = Timeline(playing)

    def GetVersion(self):
        return self.version

    def GetCurrentPage(self):
        return self.page

    def OpenPage(self, page):
        self.opened.append(page)
        self.page = page
        return True

    def GetProjectManager(self):
        return self

    def GetCurrentProject(self):
        return self

    def GetCurrentTimeline(self):
        return self.timeline


class PlaybackCase(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.object(playback_guard.time, "sleep")
        patch.start()
        self.addCleanup(patch.stop)
        playback_guard.begin_call(False)
        self.addCleanup(playback_guard.begin_call, False)


HELPERS = {
    "open_page_serialized": lambda r: page_lock.open_page_serialized(r, "color"),
    "color_page_for_thumbnails": lambda r: page_lock.color_page_for_thumbnails(r).__enter__(),
    "edit_page_for_timeline_edits": lambda r: page_lock.edit_page_for_timeline_edits(r).__enter__(),
    "restoring_page": lambda r: page_lock.restoring_page(r, what="a test").__enter__(),
}


class SwitchTests(PlaybackCase):
    def test_no_helper_switches_during_playback(self):
        for name, switch in HELPERS.items():
            with self.subTest(name):
                resolve = Resolve(playing=True, page="fairlight")
                with self.assertRaises(page_lock.PlaybackActive) as refused:
                    switch(resolve)
                self.assertIn("Playback is running", str(refused.exception))
                self.assertEqual(resolve.opened, [])
                self.assertEqual(page_lock._depth, 0)

    def test_a_stopped_transport_switches_and_comes_back_after_one_look(self):
        resolve = Resolve()
        with page_lock.color_page_for_thumbnails(resolve) as on_color:
            self.assertTrue(on_color)
        self.assertEqual(resolve.opened, ["color", "edit"])
        self.assertEqual(resolve.timeline.reads, 2)

    def test_work_on_the_page_resolve_is_on_is_not_held_up(self):
        resolve = Resolve(playing=True, page="color")
        with page_lock.color_page_for_thumbnails(resolve) as on_color:
            self.assertTrue(on_color)
        self.assertTrue(page_lock.open_page_serialized(resolve, "color"))
        self.assertEqual(resolve.timeline.reads, 0)

    def test_a_playhead_that_cannot_be_read_does_not_block(self):
        resolve = Resolve()
        resolve.timeline = None
        self.assertTrue(page_lock.open_page_serialized(resolve, "color"))

    def test_the_way_back_is_not_taken_when_playback_started_meanwhile(self):
        resolve = Resolve()
        with mock.patch.object(playback_guard, "RECHECK_SECONDS", 0.0), page_lock.page_lock():
            self.assertTrue(page_lock.open_page_serialized(resolve, "color"))
            resolve.timeline.playing = True
            with mock.patch.object(page_lock.logger, "warning"):
                outcome = page_lock.restore_page(resolve, "edit", what="a test")
        self.assertEqual((outcome["restored"], outcome["attempts"], outcome["page"]), (False, 0, "color"))
        self.assertIn("Playback is running", outcome["error"])
        self.assertEqual(resolve.opened, ["color"])

    def test_the_override_of_a_call_reaches_every_switch_and_ends_with_the_call(self):
        resolve = Resolve(playing=True)
        server._params({"allow_during_playback": True})
        with page_lock.edit_page_for_timeline_edits(resolve), page_lock.color_page_for_thumbnails(resolve):
            pass
        self.assertEqual(resolve.opened, ["color", "edit"])
        server._params({})
        with self.assertRaises(page_lock.PlaybackActive):
            page_lock.open_page_serialized(resolve, "color")

    def test_a_tool_answers_playback_active(self):
        resolve = Resolve(playing=True)
        out = server._call_under_gate("t", lambda: page_lock.open_page_serialized(resolve, "color"))
        self.assertEqual(out["error"]["code"], "PLAYBACK_ACTIVE")
        self.assertIn("Space or K", out["error"]["remediation"])


class NodeToolsTests(unittest.TestCase):
    def graph(self):
        graph = mock.Mock(spec=["GetNumNodes", "GetToolsInNode", "GetNodeLabel"])
        graph.GetNumNodes.return_value = 1
        graph.GetToolsInNode.return_value = ["Primary"]
        graph.GetNodeLabel.return_value = "balance"
        return graph

    def snapshot(self, version, **kwargs):
        graph = self.graph()
        with mock.patch.object(server, "get_resolve", return_value=Resolve(version=version)):
            return server._graph_snapshot(graph, **kwargs), graph

    def test_inspection_skips_the_tools_where_the_read_can_crash(self):
        snapshot, graph = self.snapshot((19, 1, 3, 7, ""))
        graph.GetToolsInNode.assert_not_called()
        self.assertEqual(snapshot["nodes"], [{"node_index": 1, "label": "balance"}])
        self.assertIn("allow_node_scan=true", snapshot["tools_not_read"])

    def test_inspection_reads_the_tools_elsewhere_and_when_asked_to(self):
        for version, kwargs in (((21, 1, 0, 0, ""), {}), ((19, 1, 3, 7, ""), {"allow_node_scan": True})):
            snapshot, _graph = self.snapshot(version, **kwargs)
            self.assertEqual(snapshot["nodes"][0]["tools"], ["Primary"])
            self.assertNotIn("tools_not_read", snapshot)

    def test_a_version_that_cannot_be_read_counts_as_one_that_can_crash(self):
        self.assertIn("unreadable", node_tools.crash_risk(None))

    def test_the_full_servers_tool_refuses_too(self):
        graph = self.graph()
        item = mock.Mock()
        item.GetNodeGraph.return_value = graph
        with mock.patch.object(granular_graph, "_get_timeline_item", return_value=(item, None)), \
                mock.patch.object(granular_graph, "get_resolve", return_value=Resolve()):
            self.assertIn("can crash", granular_graph.graph_get_tools_in_node(1)["error"])
            graph.GetToolsInNode.assert_not_called()
            self.assertEqual(granular_graph.graph_get_tools_in_node(1, allow_node_scan=True)["tools"], ["Primary"])


#: Where the direct calls are, and why each is safe there.
ALLOWED = {
    "OpenPage": {
        ("utils/page_lock.py", "_switch"): "looks for playback first",
        ("utils/page_lock.py", "open_page_serialized"): "only for the page Resolve is on",
    },
    "GetToolsInNode": {
        ("server.py", "graph"): "behind _node_tools_refusal",
        ("granular/graph.py", "graph_get_tools_in_node"): "behind node_tools.crash_risk",
        ("utils/magic_mask_scan.py", "_masks_in_graph"): "its only caller is behind _node_tools_refusal",
        ("utils/probe_catalogue.py", "_probe_color_tools_in_node"): "behind node_tools.crash_risk",
    },
}


class NoDirectCallGuard(unittest.TestCase):
    def test_no_new_direct_calls(self):
        found = {name: set() for name in ALLOWED}

        def visit(node, rel, function):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                function = node.name
            if isinstance(node, ast.Call) and getattr(node.func, "attr", None) in found:
                found[node.func.attr].add((rel, function))
            for child in ast.iter_child_nodes(node):
                visit(child, rel, function)

        for path in SRC.rglob("*.py"):
            if not path.name.endswith("_live_probe.py"):  # run by hand against a throwaway project
                visit(ast.parse(path.read_text(encoding="utf-8")), path.relative_to(SRC).as_posix(), "<module>")
        self.assertEqual(found, {name: set(places) for name, places in ALLOWED.items()})


if __name__ == "__main__":
    unittest.main()
