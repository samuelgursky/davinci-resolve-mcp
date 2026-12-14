import unittest
from unittest import mock

import src.server as s
from src.utils.readback import reset_verification_stats, verification_stats
from tests.fake_resolve import FakeResolve


def _open_pool():
    project = FakeResolve(timeline="Timeline 1").project
    project.root.add_clip("source.mov", uid="clip-1")
    return project, project.pool


class MediaPoolAppendVerificationTest(unittest.TestCase):
    def test_append_to_timeline_simple_updates_verified_operation_and_stats(self):
        reset_verification_stats()
        project, media_pool = _open_pool()

        with mock.patch.object(s, "_get_mp", return_value=(None, project, media_pool, None)):
            result = s.media_pool("append_to_timeline", {"clip_ids": ["clip-1"]})

        self.assertTrue(result["success"])
        self.assertEqual(result["count"], 1)
        operation = result["verified_operation"]
        self.assertEqual(operation["name"], "media_pool.append_to_timeline")
        self.assertTrue(operation["verified"])
        self.assertEqual(operation["verification_status"], "readback_verified")
        self.assertEqual(operation["execution"]["success"], True)
        self.assertEqual(operation["readback"]["item_count_delta"], 1)

        stats = verification_stats()
        self.assertEqual(stats["total"], 1)
        self.assertEqual(stats["verified"], 1)
        self.assertEqual(stats["contradicted"], 0)
        self.assertEqual(stats["unverified"], 0)

    def test_append_to_timeline_clip_infos_updates_verified_operation_and_stats(self):
        reset_verification_stats()
        project, media_pool = _open_pool()

        with mock.patch.object(s, "_get_mp", return_value=(None, project, media_pool, None)):
            result = s.media_pool(
                "append_to_timeline",
                {
                    "clip_infos": [
                        {
                            "clip_id": "clip-1",
                            "start_frame": 0,
                            "end_frame": 24,
                            "record_frame": 0,
                            "track_index": 1,
                            "media_type": 1,
                        }
                    ]
                },
            )

        self.assertTrue(result["success"])
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["items"][0]["timeline_item_id"], project.current.tracks["video"][0].items[0].uid)
        operation = result["verified_operation"]
        self.assertEqual(operation["name"], "media_pool.append_to_timeline")
        self.assertTrue(operation["verified"])
        self.assertEqual(operation["verification_status"], "readback_verified")
        self.assertEqual(operation["readback"]["item_count_delta"], 1)

        stats = verification_stats()
        self.assertEqual(stats["total"], 1)
        self.assertEqual(stats["verified"], 1)


if __name__ == "__main__":
    unittest.main()
