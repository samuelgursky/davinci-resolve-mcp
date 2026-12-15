"""The DRT clip edit changes only the named clips' <In>, <Duration> and (head trim) <Start>, and refuses what it cannot read."""
import io
import tempfile
import unittest
import zipfile
from pathlib import Path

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
        self.refused(source, [want("video", 1, 86400, 60, 12, "one")], "slip, trim_tail or trim_head")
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


if __name__ == "__main__":
    unittest.main()
