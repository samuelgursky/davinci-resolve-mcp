"""media_pool_item_markers still accepts five clip actions, through one handler.

get_name, set_name, link_full_resolution_media, monitor_growing_file and
replace_clip_preserve_sub_clip belong to media_pool_item. The markers tool kept
copies, so the two drifted risk-free only by luck. They now share one handler,
keep one risk rating, and the markers tool no longer advertises them.
"""

import sys
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from src import server  # noqa: E402
from src.utils import tool_action_index  # noqa: E402
from src.utils.destructive_hook import risk_level_for_action  # noqa: E402

SHARED = ("get_name", "set_name", "link_full_resolution_media", "monitor_growing_file",
          "replace_clip_preserve_sub_clip")


class _Root:
    pass


class MarkersSharedClipActionsTest(unittest.TestCase):

    def _call(self, tool, action, params):
        clip = mock.Mock(name="clip")
        mp = mock.Mock(); mp.GetRootFolder.return_value = _Root()
        with mock.patch.object(server, "_get_mp", return_value=(None, None, mp, None)), \
                mock.patch.object(server, "_find_clip", return_value=clip), \
                mock.patch.object(server, "_media_pool_item_shared_action",
                                  return_value={"success": True, "via": "shared"}) as shared, \
                mock.patch.object(server, "_check", return_value=(None, None, None), create=True):
            result = getattr(server, tool)(action, params)
        return result, shared, clip

    def test_both_tools_reach_the_one_handler(self):
        for action in SHARED:
            for tool in ("media_pool_item_markers", "media_pool_item"):
                with self.subTest(tool=tool, action=action):
                    result, shared, clip = self._call(tool, action, {"clip_id": "c1", "name": "n", "path": "/x"})
                    if action == "get_name" and tool == "media_pool_item":
                        # media_pool_item answers get_name in its own read path.
                        continue
                    shared.assert_called_once()
                    self.assertEqual(shared.call_args.args[1], action)
                    self.assertEqual(result.get("via"), "shared")

    def test_the_risk_rating_is_the_same_on_both_tools(self):
        for action in SHARED:
            with self.subTest(action=action):
                self.assertEqual(risk_level_for_action("media_pool_item_markers", action),
                                 risk_level_for_action("media_pool_item", action))

    def test_the_markers_tool_no_longer_advertises_them(self):
        advertised = set(tool_action_index.TOOL_ACTIONS["media_pool_item_markers"])
        self.assertFalse(advertised & set(SHARED))
        self.assertTrue(set(SHARED) <= set(tool_action_index.TOOL_ACTIONS["media_pool_item"]))
        doc = server.media_pool_item_markers.__doc__ or ""
        for action in SHARED:
            self.assertNotIn(f"{action}(", doc)

    def test_the_shared_handler_still_does_the_work(self):
        clip = mock.Mock()
        clip.GetName.return_value = "A"
        clip.SetName.side_effect = lambda name: setattr(clip.GetName, "return_value", name) or True
        with mock.patch.object(server, "_requires_method", return_value=None):
            self.assertEqual(server._media_pool_item_shared_action(clip, "set_name", {"name": "B"}),
                             {"success": True, "verified": True})
            self.assertEqual(server._media_pool_item_shared_action(clip, "get_name", {}), {"name": "B"})
            refused = server._media_pool_item_shared_action(clip, "link_full_resolution_media", {})
        clip.SetName.assert_called_once_with("B")
        self.assertFalse(refused.get("success", False))


if __name__ == "__main__":
    unittest.main()
