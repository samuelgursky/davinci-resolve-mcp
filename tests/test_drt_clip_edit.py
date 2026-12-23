"""The DRT clip edit changes only the named clips' <In>, <Duration> and (head trim) <Start>, and refuses what it cannot read."""
import io
import re
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from src.utils import drt_clip_edit as d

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
        self.refused(source, [want("video", 1, 86400, 60, 12, "one")], "slip, trim_tail, trim_head or split")
        self.refused(source, [want("video", 1, 86400, 60, 11, "one", slip=1)], "0 clips")
        self.refused(source, [want("video", 2, 86400, 60, 12, "one", slip=1)], "0 clips")
        self.refused(source, [want("video", 1, 86400, 60, 12, "one", slip=1),
                              want("video", 1, 86400, 60, 12, "one", slip=2)], "named twice")
        self.refused(source, [], "no clips")

    def test_composite_in_is_refused_with_why(self):
        source = drt([track("t1", "video", [clip(V, "a", "one", 86400, 60, "12|0000eaffffffef3f")])])
        self.refused(source, [want("video", 1, 86400, 60, 12, "one", slip=1)], "after '|' has not been measured")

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
        self.refused(FIXTURE, [want("video", 1, 86400, 48, 24, "cut_src.mp4", slip=1)], "has not been measured")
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


if __name__ == "__main__":
    unittest.main()
