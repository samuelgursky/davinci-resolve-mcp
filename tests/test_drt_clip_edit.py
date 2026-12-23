"""The DRT clip edit changes only the named clips' <In>, <Duration> and (head trim) <Start>, and refuses what it cannot read."""
import io
import re
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from src.utils import drt_clip_edit as d
from tests import _speed_map

FIXTURE = Path(__file__).resolve().parents[1] / "resolve-advanced" / "test" / "fixtures" / "E127_resolve_nested_export.drt"


def clip(tag, uid, name, start, duration, source_in, ref="m1", extra=""):
    in_tag = "<In/>" if source_in is None else f"<In>{source_in}</In>"
    return (f'<{tag} DbId="{uid}"><Name>{name}</Name><Start>{start}</Start><Duration>{duration}</Duration>'
            f"{in_tag}<MediaRef>{ref}</MediaRef>{extra}<Grade>keep me</Grade></{tag}>")


def track(uid, kind, clips, sequence="S1"):
    return (f'<Sm2TiTrack DbId="{uid}"><Type>{0 if kind == "video" else 1}</Type><Sequence>{sequence}</Sequence>'
            f"<Items>{''.join(clips)}</Items></Sm2TiTrack>")


def drt(tracks, timelines=1):
    folder = "".join(f'<Sm2Timeline DbId="T{n}"><Name>tl</Name><Sequence><Sm2Sequence DbId="S{n}"/></Sequence>'
                     f"</Sm2Timeline>" for n in range(1, timelines + 1))
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as out:
        out.writestr("project.xml", "<Project/>")
        out.writestr("MediaPool/Master/MpFolder.xml", f"<MpFolder>{folder}</MpFolder>")
        out.writestr("SeqContainer/c.xml", f"<SeqContainer>{''.join(tracks)}</SeqContainer>")
    return buffer.getvalue()


V, A = "Sm2TiVideoClip", "Sm2TiAudioClip"


def two_clips():
    return drt([track("t1", "video", [clip(V, "a", "one", 86400, 60, 12), clip(V, "b", "two", 86500, 48, None, "m2")]),
                track("t2", "audio", [clip(A, "c", "one", 86400, 60, 12)])])


def want(kind, track_index, start, duration, source_in, name, **change):
    return {"kind": kind, "track": track_index, "start": start, "duration": duration, "in": source_in,
            "name": name, **change}


class EditTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.out = self.dir / "out.drt"

    def entries(self, data):
        with zipfile.ZipFile(io.BytesIO(data) if isinstance(data, bytes) else data) as z:
            return {name: z.read(name) for name in z.namelist()}

    def test_reads_rows_with_absolute_starts_and_blank_in(self):
        rows = d.read_clips(two_clips())
        self.assertEqual([(r["kind"], r["track"], r["start"], r["in"]) for r in rows],
                         [("video", 1, "86400", "12"), ("video", 1, "86500", ""), ("audio", 1, "86400", "12")])

    def test_slip_and_trim_change_only_those_tags(self):
        source = two_clips()
        report = d.edit_clips(source, self.out, [want("video", 1, 86400, 60, 12, "one", slip=8, trim_tail=10)])
        self.assertEqual(report["changes"][0]["in_after"], 20)
        self.assertEqual(report["changes"][0]["duration_after"], 50)
        before, after = self.entries(source), self.entries(self.out)
        self.assertEqual(set(before), set(after))
        for name in before:
            if name != "SeqContainer/c.xml":
                self.assertEqual(before[name], after[name], name)
        expected = before["SeqContainer/c.xml"].decode().replace(
            "<Duration>60</Duration><In>12</In><MediaRef>m1</MediaRef><Grade>keep me</Grade></Sm2TiVideoClip>",
            "<Duration>50</Duration><In>20</In><MediaRef>m1</MediaRef><Grade>keep me</Grade></Sm2TiVideoClip>", 1)
        self.assertEqual(after["SeqContainer/c.xml"].decode(), expected)

    def test_head_trim_moves_start_and_in_together(self):
        source = two_clips()
        report = d.edit_clips(source, self.out, [want("video", 1, 86400, 60, 12, "one", trim_head=6),
                                                 want("audio", 1, 86400, 60, 12, "one", trim_head=6)])
        self.assertEqual([(c["start_after"], c["in_after"], c["duration_after"]) for c in report["changes"]],
                         [(86406, 18, 54), (86406, 18, 54)])
        rows = d.read_clips(self.out)
        self.assertEqual([(r["start"], r["duration"], r["in"]) for r in rows],
                         [("86406", "54", "18"), ("86500", "48", ""), ("86406", "54", "18")])
        expected = self.entries(source)["SeqContainer/c.xml"].decode().replace(
            "<Start>86400</Start><Duration>60</Duration><In>12</In>",
            "<Start>86406</Start><Duration>54</Duration><In>18</In>")
        self.assertEqual(self.entries(self.out)["SeqContainer/c.xml"].decode(), expected)

    def test_head_trim_from_a_blank_in_and_with_the_other_edits(self):
        d.edit_clips(two_clips(), self.out, [want("video", 1, 86500, 48, 0, "two", trim_head=4, trim_tail=3, slip=2)])
        row = d.read_clips(self.out)[1]
        self.assertEqual((row["start"], row["duration"], row["in"]), ("86504", "41", "6"))

    def test_head_trim_refusals(self):
        source = two_clips()
        for edit, text in (
                (want("video", 1, 86400, 60, 12, "one", trim_head=-1), "shorten only"),
                (want("video", 1, 86400, 60, 12, "one", trim_head=40, trim_tail=20), "leaves nothing"),
                (want("video", 1, 86400, 60, 12, "one", trim_head=2, slip=-15), "before the first frame")):
            with self.subTest(edit=edit), self.assertRaises(d.DrtEditError) as caught:
                d.edit_clips(source, self.out, [edit])
            self.assertIn(text, str(caught.exception))
            self.assertFalse(self.out.exists())
        doubled = drt([track("t1", "video", [clip(V, "a", "one", 86400, 60, 12, extra="<Start>1</Start>")])])
        with self.assertRaises(d.DrtEditError) as caught:
            d.edit_clips(doubled, self.out, [want("video", 1, 86400, 60, 12, "one", trim_head=2)])
        self.assertIn("<Start> tags", str(caught.exception))

    def test_blank_in_becomes_a_value(self):
        d.edit_clips(two_clips(), self.out, [want("video", 1, 86500, 48, 0, "two", slip=5)])
        self.assertEqual(d.read_clips(self.out)[1]["in"], "5")

    def test_linked_audio_is_edited_when_named(self):
        d.edit_clips(two_clips(), self.out, [want("video", 1, 86400, 60, 12, "one", slip=3),
                                              want("audio", 1, 86400, 60, 12, "one", slip=3)])
        self.assertEqual([r["in"] for r in d.read_clips(self.out)], ["15", "", "15"])

    def refused(self, source, edits, text):
        with self.assertRaises(d.DrtEditError) as caught:
            d.edit_clips(source, self.out, edits)
        self.assertIn(text, str(caught.exception))
        self.assertFalse(self.out.exists())

    def test_refusals_write_nothing(self):
        source = two_clips()
        self.refused(source, [want("video", 1, 86400, 60, 12, "one", slip=-13)], "before the first frame")
        self.refused(source, [want("video", 1, 86400, 60, 12, "one", trim_tail=60)], "leaves nothing")
        self.refused(source, [want("video", 1, 86400, 60, 12, "one", trim_tail=-1)], "shorten only")
        self.refused(source, [want("video", 1, 86400, 60, 12, "one")], "slip, trim_tail, trim_head, split or speed")
        self.refused(source, [want("video", 1, 86400, 60, 11, "one", slip=1)], "0 clips")
        self.refused(source, [want("video", 2, 86400, 60, 12, "one", slip=1)], "0 clips")
        self.refused(source, [want("video", 1, 86400, 60, 12, "one", slip=1),
                              want("video", 1, 86400, 60, 12, "one", slip=2)], "named twice")
        self.refused(source, [], "no clips")

    def test_composite_in_is_refused_with_why(self):
        source = drt([track("t1", "video", [clip(V, "a", "one", 86400, 60, "12|0000eaffffffef3f")])])
        self.refused(source, [want("video", 1, 86400, 60, 12, "one", slip=1)], "a fraction of a frame")

    def test_two_in_tags_are_refused(self):
        source = drt([track("t1", "video", [clip(V, "a", "one", 86400, 60, 12, extra="<Fx><In>3</In></Fx>")])])
        self.refused(source, [want("video", 1, 86400, 60, 12, "one", slip=1)], "one of each is covered")

    def test_other_sequences_are_left_alone(self):
        source = drt([track("t1", "video", [clip(V, "a", "one", 86400, 60, 12)]),
                       track("n1", "video", [clip(V, "z", "one", 86400, 60, 12)], sequence="S9")])
        d.edit_clips(source, self.out, [want("video", 1, 86400, 60, 12, "one", slip=2)])
        xml = self.entries(self.out)["SeqContainer/c.xml"].decode()
        self.assertEqual(xml.count("<In>14</In>"), 1)
        self.assertEqual(xml.count("<In>12</In>"), 1)

    def test_more_than_one_timeline_is_refused(self):
        self.refused(drt([track("t1", "video", [clip(V, "a", "one", 86400, 60, 12)])], timelines=2),
                     [want("video", 1, 86400, 60, 12, "one", slip=1)], "expected one timeline")

    def test_existing_output_is_refused(self):
        self.out.write_bytes(b"x")
        with self.assertRaises(d.DrtEditError):
            d.edit_clips(two_clips(), self.out, [want("video", 1, 86400, 60, 12, "one", slip=1)])
        self.assertEqual(self.out.read_bytes(), b"x")

    @unittest.skipUnless(FIXTURE.is_file(), "resolve-advanced fixture not present")
    def test_resolve_export_fixture(self):
        rows = d.read_clips(FIXTURE)
        self.assertEqual(rows[0]["in"], "24|fa7e6abc7493983f")
        self.refused(FIXTURE, [want("video", 1, 86400, 48, 24, "cut_src.mp4", slip=1)], "a fraction of a frame")
        d.edit_clips(FIXTURE, self.out, [want("video", 1, 86448, 48, 0, "E57_OUT", slip=4, trim_tail=3)])
        self.assertEqual((d.read_clips(self.out)[1]["in"], d.read_clips(self.out)[1]["duration"]), ("4", "45"))



VID = "a06a3458-2b05-4bb3-98d2-55d5030d8b1a"
AUD = "5c5c4323-f044-4bfc-8e30-7ace6e06491a"
VER = "11111111-2222-4333-8444-555555555555"
OTHER = "e8b1e1c3-0000-4000-8000-000000000000"


def blob(partner, compressed=True):
    """A version-2 FieldsBlob naming ``partner`` as Resolve writes a link (UTF-16)."""
    data = b"\x0a\x65\x0a\x61" + partner.encode("utf-16-be") + b"\x20\x01"
    flag = b"\x80"
    if compressed:
        from compression import zstd
        data, flag = zstd.compress(data), b"\x81"
    return (b"\0\0\0\x02" + (len(data) + 1).to_bytes(4, "big") + flag + data).hex()


def linked(compressed=True, audio_partner=VID):
    """A graded video clip and its linked audio, each alone in its <Element>, as Resolve writes them."""
    version = (f'<Element><Sm2LmVersion DbId="{VER}"><Name>Version 1</Name></Sm2LmVersion></Element>'
               f"<pActive>{VER}</pActive>")
    video = f"<Element>{clip(V, VID, 'one', 86400, 60, 12, extra=f'<FieldsBlob>{blob(AUD, compressed)}</FieldsBlob>' + version)}</Element>"
    other = f"<Element>{clip(V, OTHER, 'two', 86500, 48, None, 'm2')}</Element>"
    audio = f"<Element>{clip(A, AUD, 'one', 86400, 60, 12, extra=f'<FieldsBlob>{blob(audio_partner, compressed)}</FieldsBlob>')}</Element>"
    return drt([track("t1", "video", [video, other]), track("t2", "audio", [audio])])


def names_in_blob(text):
    import re

    found = []
    for hex_text in re.findall(r"<FieldsBlob>([0-9a-f]*)</FieldsBlob>", text):
        data, _ = d._blob_data(hex_text)
        found += [data.decode("utf-16-be", "replace")]
    return found


@unittest.skipIf(d._zstd() is None, "zstd is in the standard library from Python 3.14")
class SplitTests(unittest.TestCase):
    def setUp(self):
        self.out = Path(tempfile.mkdtemp()) / "out.drt"

    def xml(self):
        with zipfile.ZipFile(self.out) as z:
            return z.read("SeqContainer/c.xml").decode()

    def split_both(self, source, at=20):
        return d.edit_clips(source, self.out, [want("video", 1, 86400, 60, 12, "one", split=at),
                                               want("audio", 1, 86400, 60, 12, "one", split=at)])

    def test_split_makes_two_clips_each_linked_to_its_own_partner(self):
        import re

        report = self.split_both(linked())
        rows = d.read_clips(self.out)
        self.assertEqual([(r["kind"], r["start"], r["duration"], r["in"], r["name"]) for r in rows],
                         [("video", "86400", "20", "12", "one"), ("video", "86420", "40", "32", "one"),
                          ("video", "86500", "48", "", "two"),
                          ("audio", "86400", "20", "12", "one"), ("audio", "86420", "40", "32", "one")])
        self.assertEqual([(c["split"], c["copy"]) for c in report["changes"]],
                         [(20, {"start": 86420, "in": 32, "duration": 40})] * 2)
        xml = self.xml()
        ids = re.findall(r'<(Sm2TiVideoClip|Sm2TiAudioClip) DbId="([^"]+)"', xml)
        video_copy, audio_copy = ids[1][1], ids[4][1]
        self.assertEqual((ids[0][1], ids[2][1], ids[3][1]), (VID, OTHER, AUD))
        self.assertNotIn(video_copy, (VID, AUD))
        self.assertEqual(len({one for _, one in ids}), 5)
        # the copy's grade version has a new id, and its pActive names it
        versions = re.findall(r'<Sm2LmVersion DbId="([^"]+)"', xml)
        actives = re.findall(r"<pActive>([^<]+)</pActive>", xml)
        self.assertEqual(versions[0], VER)
        self.assertNotEqual(versions[1], VER)
        self.assertEqual(actives, versions)
        # each piece names its own partner: the first pieces as before, the copies each other
        blobs = names_in_blob(xml)
        self.assertIn(AUD, blobs[0])
        self.assertIn(audio_copy, blobs[1])
        self.assertIn(VID, blobs[2])
        self.assertIn(video_copy, blobs[3])
        self.assertEqual(xml.count("<Element>"), 7)  # five clips, two grade versions
        self.assertEqual(xml.count("<Grade>keep me</Grade>"), 5)

    def test_a_plain_blob_is_renamed_too(self):
        self.split_both(linked(compressed=False))
        blobs = names_in_blob(self.xml())
        self.assertIn(AUD, blobs[0])
        self.assertNotIn(AUD, blobs[1])

    def test_an_unlinked_clip_splits_alone(self):
        d.edit_clips(linked(), self.out, [want("video", 1, 86500, 48, 0, "two", split=8)])
        rows = d.read_clips(self.out)
        self.assertEqual([(r["start"], r["duration"], r["in"]) for r in rows[1:3]],
                         [("86500", "8", ""), ("86508", "40", "8")])

    def test_split_refusals_write_nothing(self):
        source = linked()
        for edits, text in (
                ([want("video", 1, 86400, 60, 12, "one", split=20)], "not split at the same frame"),
                ([want("video", 1, 86400, 60, 12, "one", split=20), want("audio", 1, 86400, 60, 12, "one", split=21)],
                 "not split at the same frame"),
                ([want("video", 1, 86400, 60, 12, "one", split=60)], "not inside"),
                ([want("video", 1, 86400, 60, 12, "one", split=-1)], "not inside"),
                ([want("video", 1, 86400, 60, 12, "one", split=20, slip=1)], "given alone")):
            with self.subTest(edits=edits), self.assertRaises(d.DrtEditError) as caught:
                d.edit_clips(source, self.out, edits)
            self.assertIn(text, str(caught.exception))
            self.assertFalse(self.out.exists())

    def test_a_clip_outside_an_element_is_not_split(self):
        with self.assertRaises(d.DrtEditError) as caught:
            d.edit_clips(two_clips(), self.out, [want("video", 1, 86500, 48, 0, "two", split=8)])
        self.assertIn("not alone in an <Element>", str(caught.exception))

    def test_without_zstd_a_compressed_link_is_refused(self):
        from unittest import mock

        with mock.patch.object(d, "_zstd", return_value=None), self.assertRaises(d.DrtEditError) as caught:
            self.split_both(linked())
        self.assertIn("no zstd", str(caught.exception))
        self.assertFalse(self.out.exists())

def boxed(*clips):
    return [f"<Element>{one}</Element>" for one in clips]


class TransitionTests(unittest.TestCase):
    def setUp(self):
        self.out = Path(tempfile.mkdtemp()) / "out.drt"
        self.source = drt([track("t1", "video", boxed(clip(V, "a", "one", 100, 60, 12), clip(V, "b", "two", 160, 48, 30),
                                                      clip(V, "c", "three", 210, 20, 9)))])

    def at(self, at, frames, **more):
        return {"kind": "video", "track": 1, "at": at, "frames": frames, **more}

    def xml(self, source):
        with zipfile.ZipFile(io.BytesIO(source) if isinstance(source, bytes) else source) as archive:
            return archive.read("SeqContainer/c.xml").decode()

    def test_one_element_is_added_between_the_clips_and_every_other_byte_stays(self):
        report = d.edit_clips(self.source, self.out, [], [self.at(160, 24)])
        self.assertEqual(report["transitions"], [{"kind": "video", "track": 1, "type": "Cross Dissolve", "at": 160,
                                                  "start": 148, "duration": 24}])
        before, after = self.xml(self.source), self.xml(self.out)
        begin, end = after.index("\n<Element>\n<Sm2TiTransition"), after.index("</Sm2TiTransition>\n</Element>")
        element = after[begin:end + len("</Sm2TiTransition>\n</Element>")]
        self.assertEqual(after.replace(element, ""), before)
        self.assertTrue(after[:begin].endswith("</Sm2TiVideoClip></Element>"))
        self.assertIn('DbId="b"', after[end:end + 80])
        self.assertEqual(d.read_transitions(self.out),
                         [{"kind": "video", "track": 1, "type": "Cross Dissolve", "start": "148", "duration": "24"}])

    def test_the_element_is_the_one_resolve_wrote(self):
        template = (FIXTURE.parents[2] / "vendor" / "drp-format" / "templates" / "transition-cross-dissolve.xml").read_text(encoding="utf-8")

        def fields(text):
            return [(tag, value) for tag, value in re.findall(r"<(\w+)>([^<]*)</\1>", text)
                    if tag not in ("Start", "Duration")]
        self.assertEqual(fields(d._DISSOLVE), fields(template))

    def test_an_element_that_reads_back_differently_is_not_written(self):
        broken = d._DISSOLVE.replace("<Start>{start}</Start>", "<Start>1{start}</Start>")
        with mock.patch.object(d, "_DISSOLVE", broken), self.assertRaises(d.DrtEditError) as caught:
            d.edit_clips(self.source, self.out, [], [self.at(160, 24)])
        self.assertIn("other transitions than planned", str(caught.exception))
        self.assertFalse(self.out.exists())

    def test_it_lands_on_the_cut_an_edit_in_the_same_call_leaves(self):
        d.edit_clips(self.source, self.out, [want("video", 1, 160, 48, 30, "two", split=20)], [self.at(180, 6)])
        self.assertEqual([(r["start"], r["duration"]) for r in d.read_transitions(self.out)], [("177", "6")])

    def test_refusals_write_nothing(self):
        plain = drt([track("t1", "video", [clip(V, "a", "one", 100, 60, 12), clip(V, "b", "two", 160, 48, 30)])])
        for source, wants, text in (
                (self.source, [self.at(208, 4)], "no two clips touch"),  # a 2-frame gap
                (self.source, [self.at(150, 4)], "no two clips touch"),
                (self.source, [self.at(160, 1)], "at least 2"),
                (self.source, [self.at(160, 97)], "reach past"),
                (self.source, [self.at(160, 10), self.at(160, 4)], "in the way"),
                (self.source, [{**self.at(160, 10), "kind": "audio"}], "video track only"),
                (self.source, [{**self.at(160, 10), "track": 2}], "no two clips touch"),
                (plain, [self.at(160, 10)], "not alone in an <Element>")):
            with self.subTest(text=text), self.assertRaises(d.DrtEditError) as caught:
                d.edit_clips(source, self.out, [], wants)
            self.assertIn(text, str(caught.exception))
            self.assertFalse(self.out.exists())


#: (speed, media frames, fps, digest)
SPEED_MAPS = (
    ({"percent": 200}, 240, 24, "311bd13105b59d60537e5394ab3142cd29e9ab0859f7466af7575122dcf27e0a"),
    ({"percent": 50}, 240, 24, "df7a933b95787a1d87a33885a08f589403c46fc8effd6bb2e05c86349a7cd74f"),
    ({"percent": 75}, 101, 24, "1214bbbf39f107585db18f752d3a58588cc12cf148ac6ae01f40df0e5287fab8"),
    ({"percent": 110}, 240, 30000 / 1001, "4842694c529eb9d7822cabb7f01d7d250655ee8c25d4e853e388f87a5b783de1"),
    ({"percent": 333}, 97, 25, "5e04c23daae3bca7570f8cd63b7db7cb213a7659173570b9a579280f39921b3f"),
    ({"percent": -100}, 192, 24, "099c5cd61ab3fe7c831a13dfc0b6af2ff4d9666f094223f8fad282e5c696e28c"),
    ({"percent": 0}, 240, 24, "e425758cb6f4d542b87cd0a5263cd9a591d34f8c7f10788191dcab069267887f"),
    ({"ramp": [(24, 50.0), (24, 100.0)]}, 192, 24, "3f03d03848bc99eddba40d7f64df48f4ce048b98d2730d218bc8e23d9ce64002"),
)


class SpeedTests(unittest.TestCase):
    def setUp(self):
        self.out = Path(tempfile.mkdtemp()) / "out.drt"

    def source(self, source_in=12, normal=None, tag=V, **more):
        normal = _speed_map.normal(200) if normal is None else normal
        kind = "video" if tag == V else "audio"
        return drt([track("t1", kind, [
            clip(tag, "a", "one", 86400, 60, source_in, extra=f"<MediaTimemapBA>{normal}</MediaTimemapBA>"),
            clip(tag, "b", "two", 86500, 48, None, "m2", extra=f"<MediaTimemapBA>{normal}</MediaTimemapBA>")])])

    def edit(self, source=None, source_in=12, kind="video", **change):
        row = want(kind, 1, 86400, 60, source_in, "one", **{"speed": 200.0, "fps": 24.0, "media_frames": 200, **change})
        return d.edit_clips(source or self.source(source_in), self.out, [row])

    def test_a_sound_gets_the_same_map_as_a_picture(self):
        def written(tag, kind):
            self.edit(self.source(tag=tag), kind=kind)
            with zipfile.ZipFile(self.out) as archive:
                xml = archive.read("SeqContainer/c.xml").decode()
                rows = d._clips(xml, d._main_sequence(archive))
            row = next(row for row in rows if row["name"] == "one")
            self.assertEqual(row["kind"], kind)
            Path(self.out).unlink()
            at = _speed_map.plays(row["maps"][0], row["in"])  # the map's own id is new each time
            return row["in"], row["duration"], [at(n) for n in range(int(row["duration"]) + 1)]

        self.assertEqual(written(A, "audio"), written(V, "video"))

    def test_the_map_is_byte_for_byte_the_one_the_advanced_server_writes(self):
        # sha256 of the output of its build...TimemapKeyed functions for the same input (resolve-advanced/vendor).
        import hashlib
        for speed, frames, fps, digest in SPEED_MAPS:
            with self.subTest(speed=speed):
                made = d.Retime(0, 9, frames, fps, **speed).map_hex("11111111-2222-4333-8444-555555555555")
                self.assertEqual(hashlib.sha256(made.encode()).hexdigest(), digest)

    def test_a_speed_changes_that_clip_only(self):
        report = self.edit()
        change = report["changes"][0]
        self.assertEqual((change["in_after"], change["duration_after"], change["speed_after"]), ("6", 60, 200.0))
        self.assertNotIn("map", change)
        first, second = d.read_clips(self.out)
        self.assertEqual((first["start"], first["duration"], first["in"]), ("86400", "60", "6"))
        self.assertEqual((second["start"], second["duration"], second["in"]), ("86500", "48", ""))
        with zipfile.ZipFile(self.out) as z:
            maps = re.findall(r"<MediaTimemapBA>([^<]*)<", z.read("SeqContainer/c.xml").decode())
        at = _speed_map.plays(maps[0], first["in"])
        self.assertAlmostEqual(at(0), 12)
        self.assertAlmostEqual(at(59), 130)
        self.assertEqual(maps[1], _speed_map.normal(200))

    def test_the_in_point_keeps_its_fraction_and_loses_float_noise(self):
        # Studio 19.1.3.7 wrote these values back as they are, and drew the frames they mean.
        for source_in, speed, text in ((13, 200.0, "6|000000000000e03f"), (10, 75.0, "13|605555555555d53f"),
                                       (10, 110.0, "9|80175d74d145b73f"), (40, 50.0, "80"), (33, 110.0, "30"),
                                       (51, 5.1, "1000")):
            with self.subTest(speed=speed, source_in=source_in):
                self.assertEqual(d.Retime(source_in, 24, 300, 24.0, percent=speed).in_text(), text)

    def test_the_frames_shown_are_the_ones_resolve_drew(self):
        # Read from stills exported by Studio 19.1.3.7, media of 96 frames, clips of 24.
        at = (0, 1, 2, 3, 11, 12, 13, 22, 23)
        for source_in, how, text, frames in (
                (12, {"percent": 200}, "6", None), (10, {"percent": 75}, "13|605555555555d53f", None),
                (12, {"percent": -100}, "60", (35, 34, 33, 32, 24, 23, 22, 13, 12)),
                (12, {"percent": -200}, "18|000000000000e03f", (58, 56, 54, 52, 36, 34, 32, 14, 12)),
                (13, {"percent": -50}, "141", (24, 24, 23, 23, 19, 18, 18, 13, 13)),
                (72, {"percent": -50}, "23", (83, 83, 82, 82, 78, 77, 77, 72, 72)),
                (13, {"percent": -75}, None, (30, 29, 28, 28, 22, 21, 20, 13, 13)),
                (40, {"percent": 0}, "", (40,) * 9),
                (12, {"ramp": [(12, 50.0), (12, 200.0)]}, "0", (12, 12, 13, 13, 17, 18, 20, 38, 40)),
                (17, {"ramp": [(8, 100.0), (8, 30.0), (8, 150.0)]}, "0", (17, 18, 19, 20, 25, 26, 26, 36, 37))):
            with self.subTest(source_in=source_in, how=how):
                plays = d.Retime(source_in, 24, 96, 24.0, **how)
                if text is not None:
                    self.assertEqual(plays.in_text(), text)
                if frames is None:  # forwards
                    frames = [int(source_in + n * how["percent"] / 100) for n in at]
                self.assertEqual([plays.shown(n) for n in at], list(frames))
                self.assertTrue(plays.fits())

    def test_a_slow_backwards_clip_that_ends_with_the_media_starts_with_the_map(self):
        plays = d.Retime(84, 24, 96, 24.0, percent=-50)  # the first frame would lie before the map
        self.assertEqual((plays.left, plays.shown(0), plays.shown(23)), (0.0, 95, 83))
        self.assertTrue(plays.fits())

    def test_a_freeze_writes_a_blank_in_point_and_a_ramp_starts_at_zero(self):
        self.edit(speed=0.0)
        self.assertEqual(d.read_clips(self.out)[0]["in"], "")
        self.out = self.out.with_name("ramp.drt")
        report = self.edit(speed=None, ramp=[(20, 50.0), (40, 150.0)])
        self.assertEqual(report["changes"][0]["speed_after"], [[20, 50.0], [40, 150.0]])
        self.assertEqual(d.read_clips(self.out)[0]["in"], "0")

    def test_the_length_can_change(self):
        self.edit(length=30)
        self.assertEqual(d.read_clips(self.out)[0]["duration"], "30")

    def test_refusals_write_nothing(self):
        retimed = d.Retime(0, 9, 200, 24.0, percent=50).map_hex("x")
        for text, source, change in (
                ("already retimed", self.source(normal=retimed), {}),
                ("no single readable", self.source(normal=""), {}),
                ("covers 200 frames", None, {"media_frames": 201}),
                ("runs past", None, {"speed": 320.0}), ("runs past", None, {"speed": -320.0}),
                ("runs past", None, {"speed": None, "ramp": [(30, 100.0), (30, 600.0)]}),
                ("the speed it has", None, {"speed": 100}), ("not both", None, {"ramp": [(60, 50.0)]}),
                ("in all", None, {"speed": None, "ramp": [(30, 50.0), (29, 100.0)]}),
                ("above 0", None, {"speed": None, "ramp": [(30, 50.0), (30, 0.0)]}),
                ("leaves nothing", None, {"length": -1}),
                ("a speed is given alone", None, {"slip": 2}), ("a speed is given alone", None, {"split": 9})):
            with self.subTest(text=text), self.assertRaises(d.DrtEditError) as caught:
                self.edit(source, **change)
            self.assertIn(text, str(caught.exception))
            self.assertFalse(self.out.exists())

    def test_a_file_with_another_speed_than_planned_is_not_written(self):
        real = d._speed_body

        def other(text, want, label):
            body, values = real(text, want, label)
            return body, {**values, "map": values["map"][:-2] + "00"}

        with mock.patch.object(d, "_speed_body", other), self.assertRaises(d.DrtEditError) as caught:
            self.edit()
        self.assertIn("other speeds than planned", str(caught.exception))
        self.assertFalse(self.out.exists())


if __name__ == "__main__":
    unittest.main()
