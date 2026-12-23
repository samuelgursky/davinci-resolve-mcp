"""Slip and tail trim through an edited DRT copy, against a stand-in Resolve whose export and
import go through real .drt files: the original is kept, the copy is compared, a bad copy is
deleted and the original stays current."""
import io
import itertools
import tempfile
import unittest
import zipfile
from pathlib import Path

from src.utils import drt_clip_edit, timeline_copy_edit as tce

_ids = itertools.count(1)
EXPORT_DRT = "drt"


class Media:
    def __init__(self, uid, frames=200, fps="24"):
        self.uid, self.frames, self.fps = uid, frames, fps

    def GetMediaId(self):
        return self.uid

    def GetClipProperty(self, key):
        return {"Frames": str(self.frames), "FPS": self.fps}.get(key)


def blob(partners):
    """A plain version-2 FieldsBlob naming each partner, as Resolve writes a link (UTF-16)."""
    data = b"".join(b"\x0a\x48" + uid.encode("utf-16-be") for uid in partners) + b"\x20\x01"
    return (b"\0\0\0\x02" + (len(data) + 1).to_bytes(4, "big") + b"\x80" + data).hex()


class Item:
    def __init__(self, name, start, duration, left, media, kind="video", track=1, speed=1, uid=None):
        self.name, self.start, self.duration, self.left, self.media = name, start, duration, left, media
        self.kind, self.track, self.speed, self.linked = kind, track, speed, []
        self.uid = uid or f"00000000-0000-4000-8000-{next(_ids):012d}"

    def GetName(self): return self.name
    def GetStart(self): return self.start
    def GetEnd(self): return self.start + self.duration
    def GetDuration(self): return self.duration
    def GetLeftOffset(self): return self.left
    def GetMediaPoolItem(self): return self.media
    def GetUniqueId(self): return self.uid
    def GetTrackTypeAndIndex(self): return [self.kind, self.track]
    def GetLinkedItems(self): return list(self.linked)
    def GetSourceStartFrame(self): return self.left
    def GetSourceEndFrame(self): return self.left + self.duration * self.speed


def dissolve(start, duration, track=1):
    """A transition as Resolve lists it: an item of the track with no media."""
    return Item("Cross Dissolve", start, duration, 0, None, track=track)


def transition_xml(item):
    return (f'<Element><Sm2TiTransition DbId="{item.uid}"><PrettyType>{item.name}</PrettyType><Name>{item.name}</Name>'
            f"<Start>{item.start}</Start><Duration>{item.duration}</Duration></Sm2TiTransition></Element>")


class Timeline:
    def __init__(self, name, video, audio=()):
        self.name, self.tracks, self.uid = name, {"video": [list(video)], "audio": [list(audio)] if audio else []}, f"tl{next(_ids)}"
        self.timecode, self.export_hook = "01:00:00:00", None

    def GetName(self): return self.name
    def SetName(self, name): self.name = name; return True
    def GetUniqueId(self): return self.uid
    def GetSetting(self, key): return "24" if key == "timelineFrameRate" else None
    def GetTrackCount(self, kind): return len(self.tracks.get(kind, []))
    def GetItemListInTrack(self, kind, index): return list(self.tracks[kind][index - 1])
    def GetCurrentTimecode(self): return self.timecode
    def SetCurrentTimecode(self, tc): self.timecode = tc; return True

    def Export(self, path, kind):
        tracks = []
        for kind_name, tag, code in (("video", "Sm2TiVideoClip", 0), ("audio", "Sm2TiAudioClip", 1)):
            for n, items in enumerate(self.tracks.get(kind_name, []), 1):
                clips = "".join(
                    transition_xml(i) if i.media is None else
                    f'<Element><{tag} DbId="{i.uid}"><FieldsBlob>{blob([o.uid for o in i.linked])}</FieldsBlob>'
                    f"<Name>{i.name}</Name><Start>{i.start}</Start><Duration>{i.duration}</Duration>"
                    f"{'<In/>' if i.left == 0 else f'<In>{i.left}</In>'}<MediaRef>{i.media.uid}</MediaRef></{tag}>"
                    "</Element>"
                    for i in items)
                tracks.append(f'<Sm2TiTrack DbId="{kind_name}{n}"><Type>{code}</Type><Sequence>S</Sequence>'
                              f"<Items>{clips}</Items></Sm2TiTrack>")
        with zipfile.ZipFile(path, "w") as out:
            out.writestr("project.xml", "<Project/>")
            out.writestr("MediaPool/Master/MpFolder.xml",
                         '<Sm2Timeline DbId="T"><Sequence><Sm2Sequence DbId="S"/></Sequence></Sm2Timeline>')
            out.writestr("SeqContainer/c.xml", "".join(tracks))
        return True


class Pool:
    def __init__(self, project):
        self.project, self.import_hook = project, None

    def ImportTimelineFromFile(self, path, options):
        assert options == {"importSourceClips": False}
        media = {m.uid: m for tl in self.project.timelines for k in tl.tracks.values() for t in k for m in [i.media for i in t] if m}
        video, audio = {}, {}
        with zipfile.ZipFile(path) as archive:
            xml = archive.read("SeqContainer/c.xml").decode()
        rows = drt_clip_edit._clips(xml, "S")
        made_items = {}
        for row in rows:
            item = Item(row["name"], int(row["start"]), int(row["duration"]), int(row["in"] or 0),
                        media[row["media_ref"]], row["kind"], row["track"], uid=row["id"])
            made_items[row["id"]] = item
            (video if row["kind"] == "video" else audio).setdefault(row["track"], []).append(item)
        ids = list(made_items)
        for row in rows:  # links as the file records them, like Resolve
            begin, end = row["clip_span"]
            made_items[row["id"]].linked = [made_items[one] for one in drt_clip_edit._blob_refs(xml[begin:end], ids, "")
                                            if one != row["id"]]
        for row in drt_clip_edit._transitions(xml, "S"):  # listed among the track's items, in record order
            tracks = video if row["kind"] == "video" else audio
            tracks.setdefault(row["track"], []).append(Item(row["type"], int(row["start"]), int(row["duration"]), 0, None,
                                                            row["kind"], row["track"]))
            tracks[row["track"]].sort(key=lambda item: item.start)
        made = Timeline(Path(path).stem, video.get(1, []), audio.get(1, []))
        if self.import_hook:
            self.import_hook(made)
        self.project.timelines.append(made)
        return made

    def DeleteTimelines(self, timelines):
        for tl in timelines:
            self.project.timelines.remove(tl)
        return True


class Project:
    def __init__(self, timeline):
        self.timelines, self.current = [timeline], timeline
        self.pool = Pool(self)

    def GetTimelineCount(self): return len(self.timelines)
    def GetTimelineByIndex(self, i): return self.timelines[i - 1]
    def GetCurrentTimeline(self): return self.current
    def SetCurrentTimeline(self, tl): self.current = tl; return True
    def GetMediaPool(self): return self.pool


class Resolve:
    EXPORT_DRT = EXPORT_DRT


class RouteCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.media = Media("m1")
        self.a = Item("one", 86400, 60, 12, self.media)
        self.b = Item("two", 86500, 48, 30, Media("m2"))
        self.a_audio = Item("one", 86400, 60, 12, self.media, kind="audio")
        self.a.linked, self.a_audio.linked = [self.a_audio], [self.a]
        self.tl = Timeline("Cut", [self.a, self.b], [self.a_audio])
        self.project = Project(self.tl)
        self.original = tce.inventory(self.tl)

    def run_edit(self, edits, **params):
        return tce.edit_as_copy(Resolve(), self.project, self.tl, {"edits": edits, **params}, lambda p: self.dir)


class RouteTests(RouteCase):
    def test_head_trim_moves_start_and_in_point_with_linked_audio(self):
        out = self.run_edit([{"timeline_item_id": self.a.uid, "trim_head_frames": 6}], revision_name="Cut head")
        self.assertTrue(out["success"], out)
        copy = self.project.current
        rows = [(i.GetStart(), i.GetDuration(), i.GetLeftOffset()) for i in copy.GetItemListInTrack("video", 1)]
        self.assertEqual(rows, [(86406, 54, 18), (86500, 48, 30)])
        audio = copy.GetItemListInTrack("audio", 1)[0]
        self.assertEqual((audio.GetStart(), audio.GetDuration(), audio.GetLeftOffset()), (86406, 54, 18))
        self.assertEqual(tce.inventory(self.tl), self.original)

    def test_trim_to_playhead_takes_the_frames_from_the_playhead(self):
        self.tl.timecode = "01:00:00:20"  # frame 86420, inside 'one' (86400 to 86460)
        out = self.run_edit([{"timeline_item_id": self.a.uid, "trim_to_playhead": "tail"}], dry_run=True)
        self.assertTrue(out["success"], out)
        self.assertEqual({(e["kind"], e["trim_head"], e["trim_tail"]) for e in out["edits"]},
                         {("video", 0, 40), ("audio", 0, 40)})
        out = self.run_edit([{"timeline_item_id": self.a.uid, "trim_to_playhead": "head"}], revision_name="Cut ph")
        self.assertTrue(out["success"], out)
        first = self.project.current.GetItemListInTrack("video", 1)[0]
        self.assertEqual((first.GetStart(), first.GetDuration(), first.GetLeftOffset()), (86420, 40, 32))

    def test_trim_to_playhead_refusals(self):
        self.tl.timecode = "01:00:05:00"  # frame 86520: inside 'two', not 'one'
        count = len(self.project.timelines)
        for edit, code in (({"trim_to_playhead": "tail"}, "PLAYHEAD_OUTSIDE_ITEM"),
                           ({"trim_to_playhead": "middle"}, "INVALID_EDITS"),
                           ({"trim_to_playhead": "head", "trim_tail_frames": 2}, "INVALID_EDITS"),
                           ({"trim_head_frames": -1}, "INVALID_EDITS"),
                           ({"trim_head_frames": 40, "trim_tail_frames": 20}, "TRIM_TOO_LONG")):
            with self.subTest(edit=edit):
                out = self.run_edit([{"timeline_item_id": self.a.uid, **edit}])
                self.assertFalse(out["success"])
                self.assertEqual(out["error"]["code"], code)
        self.tl.timecode = "01:00:00:00"  # exactly on the start: a head trim would take nothing
        out = self.run_edit([{"timeline_item_id": self.a.uid, "trim_to_playhead": "head"}])
        self.assertEqual(out["error"]["code"], "PLAYHEAD_OUTSIDE_ITEM")
        self.assertEqual(len(self.project.timelines), count)
        self.assertIs(self.project.current, self.tl)

    def pieces(self, timeline, kind):
        return [(i.GetStart(), i.GetDuration(), i.GetLeftOffset()) for i in timeline.GetItemListInTrack(kind, 1)]

    def test_split_makes_two_items_each_linked_to_its_own_audio(self):
        out = self.run_edit([{"timeline_item_id": self.a.uid, "split_frames": 20}], revision_name="Cut split")
        self.assertTrue(out["success"], out)
        self.assertIn("split_links", out["verified_components"])
        copy = self.project.current
        self.assertEqual(self.pieces(copy, "video"), [(86400, 20, 12), (86420, 40, 32), (86500, 48, 30)])
        self.assertEqual(self.pieces(copy, "audio"), [(86400, 20, 12), (86420, 40, 32)])
        first, second = copy.GetItemListInTrack("audio", 1)
        self.assertEqual([i.GetStart() for i in copy.GetItemListInTrack("video", 1)[1].GetLinkedItems()], [86420])
        self.assertEqual([i.GetStart() for i in first.GetLinkedItems()], [86400])
        self.assertEqual({(e["kind"], e["split"]) for e in out["edits"]}, {("video", 20), ("audio", 20)})
        self.assertEqual(tce.inventory(self.tl), self.original)

    def test_split_at_playhead(self):
        self.tl.timecode = "01:00:00:20"  # frame 86420
        out = self.run_edit([{"timeline_item_id": self.a_audio.uid, "split_at_playhead": True}])
        self.assertTrue(out["success"], out)
        self.assertEqual(self.pieces(self.project.current, "video")[:2], [(86400, 20, 12), (86420, 40, 32)])

    def test_split_refusals(self):
        count = len(self.project.timelines)
        for edit, params, code in (
                ({"split_frames": 60}, {}, "SPLIT_OUTSIDE_ITEM"),
                ({"split_frames": -3}, {}, "SPLIT_OUTSIDE_ITEM"),
                ({"split_frames": 20, "slip_frames": 1}, {}, "INVALID_EDITS"),
                ({"split_frames": 20, "split_at_playhead": True}, {}, "INVALID_EDITS"),
                ({"split_at_playhead": True, "trim_to_playhead": "head"}, {}, "INVALID_EDITS"),
                ({"split_frames": 20}, {"include_linked": False}, "DRT_EDIT_REFUSED")):
            with self.subTest(edit=edit, params=params):
                out = self.run_edit([{"timeline_item_id": self.a.uid, **edit}], **params)
                self.assertFalse(out["success"])
                self.assertEqual(out["error"]["code"], code)
        self.tl.timecode = "01:00:05:00"  # inside 'two', not 'one'
        out = self.run_edit([{"timeline_item_id": self.a.uid, "split_at_playhead": True}])
        self.assertEqual(out["error"]["code"], "PLAYHEAD_OUTSIDE_ITEM")
        self.assertEqual(len(self.project.timelines), count)
        self.assertIs(self.project.current, self.tl)

    def test_a_split_that_comes_back_linked_to_the_wrong_piece_is_caught(self):
        def relink(made):  # what the first measurement saw: the copy linked to the first piece's partner
            video = made.tracks["video"][0][1]
            audio_first = made.tracks["audio"][0][0]
            video.linked = [audio_first]
        self.project.pool.import_hook = relink
        out = self.run_edit([{"timeline_item_id": self.a.uid, "split_frames": 20}])
        self.assertEqual(out["error"]["code"], "EDIT_CONTRADICTED")
        self.assertTrue(any("second piece" in line and "linked" in line for line in out["differences"]))
        self.assertEqual(self.project.timelines, [self.tl])
        self.assertIs(self.project.current, self.tl)

    def test_slip_and_trim_make_a_compared_copy_and_keep_the_original(self):
        out = self.run_edit([{"timeline_item_id": self.a.uid, "slip_frames": 8, "trim_tail_frames": 10}],
                            revision_name="Cut v2")
        self.assertTrue(out["success"], out)
        self.assertEqual(out["operation"]["status"], "done")
        copy = self.project.current
        self.assertEqual(copy.GetName(), "Cut v2")
        self.assertIsNot(copy, self.tl)
        self.assertEqual(tce.inventory(self.tl), self.original)
        got = tce.inventory(copy)
        self.assertEqual(got["video"][0][0], ("one", 86400, 86450, "m1", 20))
        self.assertEqual(got["video"][0][1], self.original["video"][0][1])
        self.assertEqual(got["audio"][0][0], ("one", 86400, 86450, "m1", 20), "linked audio follows")
        self.assertEqual(copy.timecode, "01:00:00:00")
        self.assertFalse(out["staging_retained"])

    def test_include_linked_false_edits_only_the_named_item(self):
        out = self.run_edit([{"timeline_item_id": self.a.uid, "slip_frames": 2}], include_linked=False)
        self.assertTrue(out["success"], out)
        self.assertEqual(tce.inventory(self.project.current)["audio"], self.original["audio"])

    def test_dry_run_imports_nothing(self):
        out = self.run_edit([{"timeline_item_id": self.b.uid, "slip_frames": -30}], dry_run=True)
        self.assertTrue(out["dry_run"])
        self.assertEqual(out["file_changes"][0]["in_after"], 0)
        self.assertEqual(self.project.timelines, [self.tl])
        self.assertIs(self.project.current, self.tl)

    def test_a_copy_that_does_not_compare_is_deleted_and_the_original_stays_current(self):
        def drift(made):  # Resolve moves the other clip on import
            made.tracks["video"][0][1].start += 1
        self.project.pool.import_hook = drift
        out = self.run_edit([{"timeline_item_id": self.a.uid, "slip_frames": 1}])
        self.assertFalse(out["success"])
        self.assertEqual(out["error"]["code"], "EDIT_CONTRADICTED")
        self.assertTrue(out["operation"]["original_intact"])
        self.assertTrue(any("video 1" in line for line in out["differences"]))
        self.assertEqual(self.project.timelines, [self.tl])
        self.assertIs(self.project.current, self.tl)
        self.assertTrue(out["staging_retained"])

    def test_a_slip_the_import_ignores_is_caught(self):
        def ignore(made):
            made.tracks["video"][0][0].left = 12
        self.project.pool.import_hook = ignore
        out = self.run_edit([{"timeline_item_id": self.a.uid, "slip_frames": 4}])
        self.assertEqual(out["error"]["code"], "EDIT_CONTRADICTED")
        self.assertEqual(self.project.timelines, [self.tl])

    def test_refusals_change_nothing(self):
        cases = [
            ([{"timeline_item_id": "nope", "slip_frames": 1}], "ITEM_NOT_FOUND"),
            ([{"timeline_item_id": self.a.uid}], "INVALID_EDITS"),
            ([{"timeline_item_id": self.a.uid, "trim_tail_frames": -2}], "INVALID_EDITS"),
            ([{"timeline_item_id": self.a.uid, "slip_frames": -13}], "SLIP_OUT_OF_MEDIA"),
            ([{"timeline_item_id": self.a.uid, "slip_frames": 129}], "SLIP_OUT_OF_MEDIA"),
            ([{"timeline_item_id": self.a.uid, "trim_tail_frames": 60}], "TRIM_TOO_LONG"),
            ([{"timeline_item_id": self.a.uid, "slip_frames": 1},
              {"timeline_item_id": self.a_audio.uid, "slip_frames": 2}], "CONFLICTING_EDITS"),
            ("not a list", "INVALID_EDITS"),
        ]
        for edits, code in cases:
            with self.subTest(code=code):
                out = self.run_edit(edits)
                self.assertEqual((out.get("error") or {}).get("code"), code, out)
                self.assertEqual(self.project.timelines, [self.tl])
                self.assertIs(self.project.current, self.tl)

    def test_retimed_and_other_rate_clips_are_refused(self):
        self.b.speed = 2
        self.assertEqual(self.run_edit([{"timeline_item_id": self.b.uid, "slip_frames": 1}])["error"]["code"], "RETIMED")
        self.b.speed, self.b.media.fps = 1, "25"
        self.assertEqual(self.run_edit([{"timeline_item_id": self.b.uid, "slip_frames": 1}])["error"]["code"],
                         "MIXED_FRAME_RATE")

    def test_a_taken_name_is_refused(self):
        out = self.run_edit([{"timeline_item_id": self.a.uid, "slip_frames": 1}], revision_name="Cut")
        self.assertEqual(out["error"]["code"], "NAME_TAKEN")

    def test_a_file_value_it_cannot_read_is_refused_before_import(self):
        original_export = self.tl.Export

        def composite(path, kind):
            original_export(path, kind)
            data = {}
            with zipfile.ZipFile(path) as z:
                data = {n: z.read(n) for n in z.namelist()}
            data["SeqContainer/c.xml"] = data["SeqContainer/c.xml"].replace(b"<In>12</In>", b"<In>12|0000eaffffffef3f</In>")
            with zipfile.ZipFile(path, "w") as z:
                for n, b in data.items():
                    z.writestr(n, b)
            return True
        self.tl.Export = composite
        out = self.run_edit([{"timeline_item_id": self.a.uid, "slip_frames": 1}])
        self.assertEqual(out["error"]["code"], "DRT_EDIT_REFUSED")
        self.assertIn("has not been measured", out["error"]["message"])
        self.assertEqual(self.project.timelines, [self.tl])


class TransitionTests(RouteCase):
    """A cut at 86460: 'one' ends there with 128 spare frames, 'two' starts there 30 frames in."""

    def setUp(self):
        super().setUp()
        self.b.start = 86460
        self.c = Item("three", 86508, 40, 0, Media("m3"))
        self.tl.tracks["video"][0].append(self.c)
        self.original = tce.inventory(self.tl)

    def dissolved(self, timeline):
        return [(i.GetName(), i.GetStart(), i.GetEnd()) for i in timeline.GetItemListInTrack("video", 1)
                if i.GetMediaPoolItem() is None]

    def refused(self, edits, code):
        out = self.run_edit(edits)
        self.assertFalse(out["success"], out)
        self.assertEqual(out["error"]["code"], code, out)
        self.assertEqual(self.project.timelines, [self.tl])
        self.assertIs(self.project.current, self.tl)
        return out

    def test_a_dissolve_is_centred_on_the_cut_and_nothing_else_changes(self):
        for name, edit in (("end", {"timeline_item_id": self.a.uid}),
                           ("start", {"timeline_item_id": self.b.uid, "transition_at": "start"})):
            with self.subTest(at=name):
                out = self.run_edit([{**edit, "transition_frames": 24}], revision_name=f"Cut {name}")
                self.assertTrue(out["success"], out)
                self.assertIn("added_transition_spans", out["verified_components"])
                copy = self.project.current
                self.assertEqual(self.dissolved(copy), [("Cross Dissolve", 86448, 86472)])
                rest, wrong = tce.without_added(tce.inventory(copy), out["transitions"])
                self.assertEqual((rest, wrong), (self.original, []))
                self.assertEqual(tce.inventory(self.tl), self.original)
                self.assertEqual((out["transitions"][0]["from"], out["transitions"][0]["to"]), ("one", "two"))

    def test_an_odd_length_has_its_extra_frame_after_the_cut(self):
        out = self.run_edit([{"timeline_item_id": self.a.uid, "transition_frames": 5}])
        self.assertTrue(out["success"], out)
        self.assertEqual(self.dissolved(self.project.current), [("Cross Dissolve", 86458, 86463)])

    def test_with_another_edit_elsewhere(self):
        out = self.run_edit([{"timeline_item_id": self.a.uid, "transition_frames": 10},
                             {"timeline_item_id": self.c.uid, "slip_frames": 4}])
        self.assertTrue(out["success"], out)
        self.assertEqual(self.dissolved(self.project.current), [("Cross Dissolve", 86455, 86465)])
        self.assertEqual(self.project.current.GetItemListInTrack("video", 1)[-1].GetLeftOffset(), 4)

    def test_dry_run_plans_it_and_imports_nothing(self):
        out = self.run_edit([{"timeline_item_id": self.a.uid, "transition_frames": 24}], dry_run=True)
        self.assertEqual([(t["at"], t["start"], t["frames"]) for t in out["transitions"]], [(86460, 86448, 24)])
        self.assertEqual(self.project.timelines, [self.tl])

    def test_handles(self):
        self.a.media.frames = 12 + 60 + 10  # 10 frames after the cut
        out = self.refused([{"timeline_item_id": self.a.uid, "transition_frames": 21}], "NOT_ENOUGH_HANDLE")
        self.assertEqual(out["longest_frames"], 20)
        self.assertTrue(self.run_edit([{"timeline_item_id": self.a.uid, "transition_frames": 20}])["success"])

    def test_the_incoming_clip_needs_frames_before_the_cut(self):
        self.b.left = 7
        out = self.refused([{"timeline_item_id": self.a.uid, "transition_frames": 16}], "NOT_ENOUGH_HANDLE")
        self.assertEqual(out["longest_frames"], 15)
        self.assertTrue(self.run_edit([{"timeline_item_id": self.a.uid, "transition_frames": 15}])["success"])

    def test_a_clip_that_starts_at_its_first_frame_cannot_be_dissolved_into(self):
        out = self.refused([{"timeline_item_id": self.b.uid, "transition_frames": 2}], "NOT_ENOUGH_HANDLE")
        self.assertEqual(out["longest_frames"], 0)

    def test_refusals_change_nothing(self):
        one = {"timeline_item_id": self.a.uid}
        self.refused([{**one, "transition_frames": 1}], "INVALID_EDITS")
        self.refused([{**one, "transition_frames": "x"}], "INVALID_EDITS")
        self.refused([{**one, "transition_frames": 10, "transition_at": "middle"}], "INVALID_EDITS")
        self.refused([{**one, "transition_frames": 10, "slip_frames": 1}], "INVALID_EDITS")
        self.refused([{**one, "transition_frames": 10, "transition_at": "start"}], "NO_CUT_THERE")
        self.refused([{"timeline_item_id": "nope", "transition_frames": 10}], "ITEM_NOT_FOUND")
        self.refused([{"timeline_item_id": self.a_audio.uid, "transition_frames": 10}], "UNSUPPORTED_TRACK_TYPE")
        self.refused([{**one, "transition_frames": 10}, {**one, "slip_frames": 1}], "CONFLICTING_EDITS")
        self.refused([{**one, "transition_frames": 10}, {"timeline_item_id": self.b.uid, "trim_head_frames": 1}],
                     "CONFLICTING_EDITS")
        self.refused([{**one, "transition_frames": 10}, {**one, "transition_frames": 6}], "TRANSITION_IN_THE_WAY")
        self.a.media.frames = "?"
        self.refused([{**one, "transition_frames": 10}], "HANDLE_UNKNOWN")

    def test_an_existing_transition_is_in_the_way_only_where_it_overlaps(self):
        self.tl.tracks["video"][0].insert(1, dissolve(86455, 10))
        self.c.left = 10
        self.refused([{"timeline_item_id": self.a.uid, "transition_frames": 4}], "TRANSITION_IN_THE_WAY")
        out = self.run_edit([{"timeline_item_id": self.b.uid, "transition_frames": 8}])
        self.assertTrue(out["success"], out)
        self.assertEqual(self.dissolved(self.project.current),
                         [("Cross Dissolve", 86455, 86465), ("Cross Dissolve", 86504, 86512)])

    def test_a_transition_the_import_drops_or_moves_is_caught(self):
        def drop(made):
            made.tracks["video"][0] = [i for i in made.tracks["video"][0] if i.media]

        def move(made):
            next(i for i in made.tracks["video"][0] if i.media is None).start += 1

        for change in (drop, move):
            with self.subTest(change=change.__name__):
                self.project.pool.import_hook = change
                out = self.refused([{"timeline_item_id": self.a.uid, "transition_frames": 10}], "EDIT_CONTRADICTED")
                self.assertIn("0 came back", out["differences"][0])

    def test_an_import_that_shortens_a_clip_under_the_dissolve_is_caught(self):
        def shorten(made):
            made.tracks["video"][0][0].duration -= 5
        self.project.pool.import_hook = shorten
        self.refused([{"timeline_item_id": self.a.uid, "transition_frames": 10}], "EDIT_CONTRADICTED")


if __name__ == "__main__":
    unittest.main()
