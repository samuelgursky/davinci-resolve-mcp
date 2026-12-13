"""Work that only partly landed is not reported as done."""

import unittest
from unittest import mock

from src import server as s
from src.granular import timeline as g_tl
from src.granular import timeline_item as g_item
from tests.replace_item_fakes import Media, world


def _tool(name, action, params, proj, pool):
    with mock.patch.object(s, "_check", return_value=(mock.Mock(), proj, None)), \
         mock.patch.object(s, "_get_mp", return_value=(None, proj, pool, None)), \
         mock.patch.object(s, "_confirm_token_required", return_value=False), \
         mock.patch.object(s, "get_resolve", return_value=None):
        return getattr(s, name)(action, params)


def _rows(media, count):
    return [{"clip_id": media.uid, "start_frame": 0, "end_frame": 20, "record_frame": i * 20, "track_index": 1}
            for i in range(count)]


def _short(pool, landed, returned=None):
    """AppendToTimeline places `landed` rows and answers with that many items."""
    real = pool.AppendToTimeline
    pool.AppendToTimeline = lambda infos: real(infos[:landed])


class AppendVerification(unittest.TestCase):
    def _append(self, landed=None, linked_audio=False):
        _w, proj, tl, pool, media = world(video=1, audio=1)
        pool.clips = [media]
        if landed is not None:
            _short(pool, landed)
        if linked_audio:
            # One clip with sound is two items, so the item count alone says "two landed".
            inner = pool.AppendToTimeline

            def both(infos):
                out = inner(infos)
                for item in out:
                    tl.tracks[("audio", 1)].append(item)
                return out
            pool.AppendToTimeline = both
        return _tool("media_pool", "append_to_timeline", {"clip_infos": _rows(media, 2)}, proj, pool)

    def test_one_of_two_clips_with_sound_is_not_verified(self):
        out = self._append(landed=1, linked_audio=True)
        self.assertNotEqual(out["verified_operation"]["verification_status"], "readback_verified")
        self.assertFalse(out["success"])

    def test_a_complete_append_is_verified(self):
        out = self._append()
        self.assertTrue(out["success"], out)
        self.assertEqual(out["verified_operation"]["verification_status"], "readback_verified")

    def test_the_append_stays_on_the_timeline_its_rows_were_built_for(self):
        _w, proj, tl, pool, media = world(video=1)
        pool.clips = [media]
        other = world(video=1)[2]
        other.GetUniqueId = lambda: "timeline-2"
        real = s._build_append_clip_info_dict

        def switching(*args, **kwargs):
            proj.timeline = other
            return real(*args, **kwargs)
        with mock.patch.object(s, "_build_append_clip_info_dict", side_effect=switching):
            out = _tool("media_pool", "append_to_timeline", {"clip_infos": _rows(media, 1)}, proj, pool)
        self.assertEqual(pool.appends, [])
        self.assertIn("error", out)


class CreatingATimelineFromRows(unittest.TestCase):
    def _create(self, landed=None):
        _w, proj, tl, pool, media = world(video=1)
        pool.clips = [media]
        pool.CreateEmptyTimeline = lambda name: tl
        proj.GetTimelineCount = lambda: 0
        proj.SetCurrentTimeline = lambda timeline: True
        if landed is not None:
            _short(pool, landed)
        out = _tool("media_pool", "create_timeline_from_clips",
                    {"name": "Cut", "clip_infos": _rows(media, 2)}, proj, pool)
        with mock.patch.object(g_tl, "_get_mp", return_value=(proj, pool, None)):
            separate = getattr(g_tl.create_timeline_from_clips, "__wrapped__", g_tl.create_timeline_from_clips)(
                name="Cut", clip_infos=[{**row, "record_frame": row["record_frame"] + 100}
                                        for row in _rows(media, 2)])
        return out, separate

    def test_a_short_build_names_the_timeline_it_left(self):
        for landed in (0, 1):
            with self.subTest(landed=landed):
                out, separate = self._create(landed)
                self.assertEqual(out["error"]["state"]["timeline"]["id"], "timeline-1")
                self.assertEqual(out["error"]["state"]["placed"], landed)
                self.assertFalse(separate["success"])
                self.assertEqual(separate["timeline_id"], "timeline-1")

    def test_a_complete_build_succeeds(self):
        for out in self._create():
            self.assertTrue(out["success"], out)


class EditPlans(unittest.TestCase):
    def _selects(self, clip_infos, landed=None):
        _w, proj, tl, pool, media = world(video=1)
        pool.clips = [media]
        pool.CreateEmptyTimeline = lambda name: tl
        if landed is not None:
            _short(pool, landed)
        plan = {"plan_id": "p1", "kind": "selects", "timeline_name": "Sel", "clip_infos": clip_infos(media)}
        with mock.patch.object(s, "_destructive_versioning_provider",
                               return_value=(mock.Mock(), proj, "/nonexistent-root", "P")), \
             mock.patch.object(s._edit_engine_mod, "load_plan", return_value=plan), \
             mock.patch.object(s._edit_engine_mod, "mark_plan_executed") as marked, \
             mock.patch.object(s._brain_edits, "log_brain_edit"), \
             mock.patch.object(s, "_find_timeline_by_name", return_value=(None, None)), \
             mock.patch.object(s, "_set_current_timeline_checked", return_value=None), \
             mock.patch.object(s, "_edit_engine_capture", return_value={}), \
             mock.patch.object(s, "get_resolve", return_value=None), \
             mock.patch.object(s, "_confirm_token_required", return_value=False):
            return s.edit_engine("execute_selects", {"plan_id": "p1"}), marked

    def test_a_select_that_could_not_be_built_is_not_a_success(self):
        out, marked = self._selects(lambda m: [{"clip_id": m.uid, "start_frame": 0, "end_frame": 20},
                                               {"clip_id": "gone", "start_frame": 0, "end_frame": 20}])
        self.assertFalse(out["success"], out)
        self.assertEqual((out["appended"], out["requested"]), (1, 2))
        self.assertFalse(marked.call_args[0][2]["complete"])

    def test_a_select_that_did_not_land_is_counted(self):
        out, _marked = self._selects(
            lambda m: [{"clip_id": m.uid, "start_frame": 0, "end_frame": 20}] * 2, landed=1)
        self.assertFalse(out["success"], out)
        self.assertEqual(out["appended"], 1)

    def test_complete_selects_succeed(self):
        out, marked = self._selects(lambda m: [{"clip_id": m.uid, "start_frame": 0, "end_frame": 20}] * 2)
        self.assertTrue(out["success"], out)
        self.assertTrue(marked.call_args[0][2]["complete"])

    def test_a_variant_with_fewer_items_than_ranges_is_short(self):
        for placed, short in (({"video": 2, "audio": 2}, False), ({"video": 1, "audio": 2}, True),
                              ({"video": 2, "audio": 0}, True), ({}, False)):
            with self.subTest(placed=placed):
                accounting = s._variant_audio_accounting(
                    {"placed_item_counts": placed or None}, planned_video=2, planned_audio=2)
                self.assertEqual(s._variant_is_short(accounting), short)


class ApplyingALook(unittest.TestCase):
    def _apply(self, copy_works=True, **params):
        _w, _proj, tl, _pool, media = world()
        order = []
        hero = tl.place("hero", ("video", 1), 0, 50, media)
        target = tl.place("target", ("video", 1), 100, 50, media)
        hero.CopyGrades = lambda items: order.append("copy") or copy_works
        target.SetCDL = lambda cdl: order.append("cdl") or True
        return order, s._timeline_apply_look_to_items(tl, {"target_ids": ["target"], **params})

    CDL = {"NodeIndex": 1, "Slope": "1 1 1", "Offset": "0 0 0", "Power": "1 1 1", "Saturation": "1"}

    def test_a_copied_grade_does_not_wipe_the_cdl(self):
        order, out = self._apply(cdl=self.CDL, copy_from_item_id="hero")
        self.assertEqual(order, ["copy", "cdl"])
        self.assertTrue(out["success"], out)

    def test_a_refused_copy_stops_before_the_cdl(self):
        order, out = self._apply(copy_works=False, cdl=self.CDL, copy_from_item_id="hero")
        self.assertEqual(order, ["copy"])
        self.assertFalse(out["success"])

    def test_nothing_to_apply_is_refused(self):
        _order, out = self._apply()
        self.assertIn("error", out)

    def test_each_alone_still_works(self):
        self.assertEqual(self._apply(cdl=self.CDL)[0], ["cdl"])
        self.assertEqual(self._apply(copy_from_item_id="hero")[0], ["copy"])


class Takes(unittest.TestCase):
    def test_unnamed_extents_are_left_to_resolve(self):
        _w, proj, tl, pool, media = world()
        pool.clips = [Media(tl.world, "pool-2")]
        item = tl.place("a", ("video", 1), 0, 50, media)
        item.AddTake = mock.Mock(side_effect=item.AddTake)
        with mock.patch.object(s, "_get_item", return_value=(tl, item, None)):
            run = lambda action, **p: _tool("timeline_item_takes", action, p, proj, pool)
            self.assertTrue(run("add", clip_id="pool-2")["success"])
            self.assertEqual(item.AddTake.call_args[0][1:], ())
            run("add", clip_id="pool-2", start_frame=0, end_frame=10)
            self.assertEqual(item.AddTake.call_args[0][1:], (0, 10))
            count = item.AddTake.call_count
            self.assertIn("error", run("add", clip_id="pool-2", start_frame=5))
            self.assertEqual(item.AddTake.call_count, count)
            item.GetTakeByIndex = lambda index: None
            self.assertIn("error", run("get_by_index", index=9))
        add = getattr(g_item.ti_add_take, "__wrapped__", g_item.ti_add_take)
        with mock.patch.object(g_item, "_get_timeline_item", return_value=(item, None)), \
             mock.patch.object(g_item, "_get_mp", return_value=(proj, pool, None)):
            self.assertTrue(add(media_pool_item_id="pool-2")["success"])
            self.assertEqual(item.AddTake.call_args[0][1:], ())
            self.assertIn("error", add(media_pool_item_id="pool-2", start_frame=5))


if __name__ == "__main__":
    unittest.main()
