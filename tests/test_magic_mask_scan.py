"""render find_magic_masks — list Magic Mask clips before a render (issue #430)."""
import unittest
from unittest import mock

from src import server


def _graph(*nodes):
    graph = mock.Mock()
    graph.GetNumNodes.return_value = len(nodes)
    graph.GetToolsInNode.side_effect = lambda i: nodes[i - 1]
    graph.GetNodeLabel.side_effect = lambda i: f"N{i}"
    return graph


def _item(start, end, graph, enabled=True, group=None):
    item = mock.Mock()
    item.GetName.return_value = f"clip{start}"
    item.GetStart.return_value, item.GetEnd.return_value = start, end
    item.GetClipEnabled.return_value, item.GetColorGroup.return_value = enabled, group
    item.GetNodeGraph.return_value = graph
    return item


class FindMagicMasks(unittest.TestCase):
    def run_scan(self, items, version=21, timeline_graph=None, track_enabled=True, layers=None, **params):
        tl = mock.Mock()
        tl.GetName.return_value = "T"
        tl.GetTrackCount.return_value = 1
        tl.GetIsTrackEnabled.return_value = track_enabled
        tl.GetItemListInTrack.return_value = items
        tl.GetNodeGraph.return_value = timeline_graph
        proj, resolve = mock.Mock(), mock.Mock()
        proj.GetCurrentTimeline.return_value = tl
        proj.GetSetting.side_effect = lambda name: layers if name == "nodeStackLayers" else ""
        resolve.GetVersion.return_value = [version, 0, 0, 0, ""]
        with mock.patch.object(server, "_check", lambda: (None, proj, None)), \
                mock.patch.object(server, "get_resolve", lambda: resolve):
            return server.render("find_magic_masks", params)

    def test_lists_the_node_and_the_clip(self):
        out = self.run_scan([_item(0, 10, _graph(None, ["Primary", "AI Magic Mask"])), _item(10, 20, _graph(["Primary"]))])
        self.assertEqual(out["items_scanned"], 2)
        self.assertEqual([(h["item_index"], [n["node_index"] for n in h["nodes"]]) for h in out["magic_masks"]], [(0, [2])])
        self.assertIn("note", out)

    def test_only_clips_in_the_range_that_will_render(self):
        mask = _graph(["Magic Mask"])
        items = [_item(0, 10, mask), _item(10, 20, mask), _item(20, 30, mask), _item(12, 14, mask, enabled=False)]
        out = self.run_scan(items, mark_in=10, mark_out=19)
        self.assertEqual([h["start"] for h in out["magic_masks"]], [10])
        self.assertEqual(self.run_scan(items, track_enabled=False)["magic_masks"], [])

    def test_group_and_timeline_graphs_are_scanned_once(self):
        group = mock.Mock()
        group.GetName.return_value = "G"
        group.GetPreClipNodeGraph.return_value = _graph(["AI Magic Mask"])
        group.GetPostClipNodeGraph.return_value = None
        items = [_item(0, 10, _graph([]), group=group), _item(10, 20, _graph([]), group=group)]
        out = self.run_scan(items, timeline_graph=_graph(["AI Magic Mask"]))
        self.assertEqual([h["graph"] for h in out["magic_masks"]], ["color_group_pre", "timeline"])

    def test_a_graph_that_cannot_be_read_is_reported_not_hidden(self):
        bad = mock.Mock()
        bad.GetNumNodes.side_effect = RuntimeError("gone")
        out = self.run_scan([_item(0, 10, bad)])
        self.assertEqual((out["magic_masks"], out["unreadable"][0]["error"]), ([], "gone"))

    def test_older_resolve_needs_consent_and_is_not_touched_without_it(self):
        graph = _graph(["Magic Mask"])
        out = self.run_scan([_item(0, 10, graph)], version=19)
        self.assertEqual(out["error"]["code"], "NODE_SCAN_CAN_CRASH")
        graph.GetToolsInNode.assert_not_called()
        self.assertEqual(len(self.run_scan([_item(0, 10, graph)], version=19, allow_node_scan=True)["magic_masks"]), 1)

    def test_every_layer_of_the_node_stack_is_read(self):
        item = _item(0, 10, None)
        stack = {1: _graph(["Primary"]), 2: None, 3: _graph(["AI Magic Mask"])}
        item.GetNodeGraph.side_effect = lambda layer=1: stack[layer]
        out = self.run_scan([item], layers="3")
        self.assertEqual([(h["graph"], h["layer"]) for h in out["magic_masks"]], [("item", 3)])
        self.assertEqual(out["layers_scanned"], 3)

    def test_an_unknown_layer_count_is_said_not_assumed(self):
        for answer in (None, "", "0", "many"):
            with self.subTest(answer=answer):
                out = self.run_scan([_item(0, 10, _graph(["Primary"]))], layers=answer)
                self.assertEqual(out["layers_scanned"], 1)
                self.assertTrue(any("layer" in limit for limit in out["limits"]))
        self.assertFalse(any("layer" in limit for limit in self.run_scan([], layers="1")["limits"]))

    def test_an_empty_answer_is_not_a_clean_bill(self):
        out = self.run_scan([_item(0, 10, _graph(["Primary"]))], layers="1")
        self.assertEqual(out["magic_masks"], [])
        self.assertTrue(any("Fusion" in limit for limit in out["limits"]))

    def test_bad_marks_are_refused(self):
        for params in ({"mark_in": "x"}, {"mark_in": 20, "mark_out": 10}):
            self.assertEqual(self.run_scan([], **params)["error"]["code"], "INVALID_PARAMETER")


if __name__ == "__main__":
    unittest.main()
