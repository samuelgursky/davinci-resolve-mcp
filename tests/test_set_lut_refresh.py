"""set_lut has Resolve read its LUT files again first.

Resolve draws an edited LUT file with its old content until RefreshLUTList is called
(measured on Studio 19.1.3.7), so a set_lut without it reports success over an old picture.
"""

import unittest
from unittest import mock

import src.granular.graph as granular_graph
import src.server as server


class Graph:
    def __init__(self, log, found=("MCP/a.cube", "")):
        self.log, self.found = log, found

    def SetLUT(self, _index, path):
        self.log.append(("SetLUT", path))
        return path in self.found


class Project:
    def __init__(self, log, answer=True):
        self.log, self.answer = log, answer

    def RefreshLUTList(self):
        self.log.append(("RefreshLUTList",))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


class SetLutRefreshes(unittest.TestCase):
    def both(self, path, answer=True, relocated=None):
        """What each server did, in order, and whether it reported success."""
        out = []
        log = []
        item = mock.Mock(GetNodeGraph=lambda *_: Graph(log))
        with mock.patch.object(server, "_get_item", return_value=(None, item, None)), \
                mock.patch.object(server, "_check", return_value=(None, Project(log, answer), None)), \
                mock.patch.object(server, "_ensure_lut_in_master", return_value=relocated):
            done = server.graph.__wrapped__("set_lut", {"source": "item", "node_index": 1, "lut_path": path})
        out.append((log, done["success"]))
        log = []
        item = mock.Mock(GetNodeGraph=lambda *_: Graph(log))
        with mock.patch.object(granular_graph, "_get_timeline_item", return_value=(item, None)), \
                mock.patch.object(granular_graph, "current_project_of", return_value=Project(log, answer)), \
                mock.patch.object(granular_graph, "ensure_lut_in_master", return_value=relocated):
            done = granular_graph.graph_set_lut.__wrapped__(1, path)
        out.append((log, done["success"]))
        return out

    def test_the_list_is_refreshed_before_the_lut_is_set(self):
        for log, success in self.both("MCP/a.cube"):
            self.assertEqual(log, [("RefreshLUTList",), ("SetLUT", "MCP/a.cube")])
            self.assertTrue(success)

    def test_clearing_a_lut_needs_no_refresh(self):
        for log, success in self.both(""):
            self.assertEqual(log, [("SetLUT", "")])
            self.assertTrue(success)

    def test_a_copied_file_is_refreshed_before_the_second_try(self):
        for log, success in self.both("a.cube", relocated="MCP/a.cube"):
            self.assertEqual(log, [("RefreshLUTList",), ("SetLUT", "a.cube"),
                                   ("RefreshLUTList",), ("SetLUT", "MCP/a.cube")])
            self.assertTrue(success)

    def test_a_refresh_that_fails_does_not_stop_the_lut(self):
        for answer in (False, RuntimeError("gone")):
            for log, success in self.both("MCP/a.cube", answer):
                self.assertEqual(log[-1], ("SetLUT", "MCP/a.cube"))
                self.assertTrue(success)


if __name__ == "__main__":
    unittest.main()
