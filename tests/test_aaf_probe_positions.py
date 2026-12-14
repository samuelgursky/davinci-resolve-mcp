"""Where the AAF probe says a clip's frames are.

Stand-ins for pyaaf2 objects (the probe reads classes by name), so nothing has to be installed:
source positions across edit rates, a dark camera in a group clip, a component that cannot be read,
lanes beside a nested scope, nested clips that play backwards, and numbers JSON cannot hold.
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "resolve-advanced", "server"))
import aaf_probe as probe  # noqa: E402


def mk(cls, **attrs):
    return type(cls, (), attrs)()


def clip(start, length, mob=None, slot_id=1):
    return mk("SourceClip", start=start, length=length, mob=mob, slot_id=slot_id)


def slot(segment, rate=24, slot_id=1, kind="Picture"):
    return mk("MobSlot", segment=segment, edit_rate=rate, slot_id=slot_id, media_kind=kind)


def seq(*components):
    return mk("Sequence", components=list(components), length=sum(getattr(c, "length", 0) for c in components))


_next_id = iter(range(1, 10_000))


def mob(cls, name, *slots):
    return mk(cls, name=name, mob_id=f"mob-{next(_next_id)}", slots=list(slots))


def timecode(start, fps, rate=None):
    return slot(mk("Timecode", start=start, fps=fps, drop=False, length=10**6), rate=rate or fps, slot_id=9, kind="Timecode")


def walk(segment, fps=24, prefix="V"):
    state = {"idx": 1, "events": [], "unhandled": {}}
    probe._walk_slot(segment, prefix=prefix, fps=fps, state=state)
    return state


def run_probe(*composition_mobs):
    content = types.SimpleNamespace(toplevel=lambda: list(composition_mobs), mobs=list(composition_mobs))
    opened = contextlib.nullcontext(types.SimpleNamespace(content=content))
    with mock.patch.dict(sys.modules, {"aaf2": types.SimpleNamespace(open=lambda *a, **k: opened)}):
        return probe.probe("unused.aaf")


class SourcePosition(unittest.TestCase):
    def test_a_chain_at_one_rate_adds_up(self):
        tape = mob("SourceMob", "TAPE", slot(None), timecode(86400, 24))
        master = mob("MasterMob", "A001", slot(clip(1200, 500, tape)))
        event = walk(clip(42, 24, master))["events"][0]
        self.assertEqual((event["srcIn"], event["srcPos"], event["srcTcFrame"], event["srcTc"]), (42, 1242, 87642, "01:00:51:18"))

    def test_sound_counted_in_samples_lands_on_the_same_timecode_as_its_picture(self):
        tape = mob("SourceMob", "TAPE", slot(None, rate=48000), timecode(86400, 24))
        master = mob("MasterMob", "A001", slot(clip(50 * 48000, 10 * 48000, tape), rate=48000, kind="Sound"))
        event = walk(clip(42, 24, master), prefix="A")["events"][0]
        self.assertEqual((event["srcPos"], event["srcTcFrame"]), (1242, 87642))

    def test_a_thirty_frame_timecode_under_a_24_frame_clip(self):
        tape = mob("SourceMob", "TAPE", slot(None), timecode(108000, 30))
        event = walk(clip(48, 24, mob("MasterMob", "A001", slot(clip(0, 500, tape)))))["events"][0]
        self.assertEqual((event["srcTcFrame"], event["srcTc"]), (108060, "01:00:02:00"))

    def test_2398_and_24_count_the_same_frames(self):
        tape = mob("SourceMob", "TAPE", slot(None, rate=24000 / 1001), timecode(86400, 24, rate=24000 / 1001))
        event = walk(clip(100000, 24, mob("MasterMob", "A001", slot(clip(1, 500000, tape), rate=24000 / 1001))), fps=23.976024)["events"][0]
        self.assertEqual((event["srcPos"], event["srcTcFrame"]), (100001, 186401))

    def test_a_trimmed_nested_clip_moves_its_timecode_with_its_source(self):
        tape = mob("SourceMob", "TAPE", slot(None), timecode(86400, 24))
        inner = mob("CompositionMob", "NESTED", slot(seq(clip(100, 48, mob("MasterMob", "A001", slot(clip(0, 500, tape)))))))
        event = walk(clip(12, 24, inner))["events"][0]
        self.assertEqual((event["srcIn"], event["srcOut"], event["srcTcFrame"], event["srcTc"]), (112, 136, 86512, "01:00:04:16"))


class GroupClip(unittest.TestCase):
    def group(self, segment):
        other = slot(clip(0, 500, mob("MasterMob", "CAMERA_A")), slot_id=1)
        return mob("CompositionMob", None, other, slot(segment, slot_id=2))

    def test_a_camera_that_is_dark_there_is_not_replaced_by_another_one(self):
        camera_b = clip(0, 100, mob("MasterMob", "CAMERA_B"))
        dark = self.group(seq(clip(0, 100, mob("MasterMob", "CAMERA_B")), mk("Filler", length=100), camera_b))
        event = walk(clip(150, 24, dark, slot_id=2))["events"][0]
        self.assertNotEqual(event["source"], "CAMERA_A")
        # control: the same camera where it is running
        self.assertEqual(walk(clip(50, 24, dark, slot_id=2))["events"][0]["source"], "CAMERA_B")

    def test_a_slot_the_group_does_not_have_still_falls_back(self):
        lone = mob("CompositionMob", None, slot(clip(0, 500, mob("MasterMob", "CAMERA_A")), slot_id=1))
        self.assertEqual(walk(clip(0, 24, lone, slot_id=7))["events"][0]["source"], "CAMERA_A")


class RecordPosition(unittest.TestCase):
    def test_a_component_that_cannot_be_read_still_takes_its_time(self):
        class Selector:  # noqa: D401 - the probe reads the class name
            length = 30

            def __getattr__(self, name):
                raise RuntimeError("damaged")

            def __getitem__(self, name):
                raise RuntimeError("damaged")

        def selected(comp):
            raise RuntimeError("damaged")

        with mock.patch.object(probe, "_selector_selected", selected):
            state = walk(seq(clip(0, 10), Selector(), clip(0, 10)))
        self.assertEqual([(e["recIn"], e["recOut"]) for e in state["events"]], [(0, 10), (40, 50)])
        self.assertEqual(state["unhandled"], {"Selector": 1})

    def test_lanes_after_a_nested_scope_are_numbered_past_its_layers(self):
        scope = mk("NestedScope", length=24, slots=[mk("NestedSlot", segment=clip(0, 24)) for _ in range(2)])
        with mock.patch.object(probe, "_nested_layers", lambda s: [layer.segment for layer in s.slots]):
            top = mob("CompositionMob", "TOP", slot(scope), slot(clip(0, 24), slot_id=2), slot(scope, slot_id=3))
            labels = [e["track"] for e in run_probe(top)[0]["events"]]
        self.assertEqual(labels, ["V1", "V2", "V3", "V4", "V5"])
        flat = mob("CompositionMob", "FLAT", slot(clip(0, 24)), slot(clip(0, 24), slot_id=2))
        self.assertEqual([e["track"] for e in run_probe(flat)[0]["events"]], ["V", "V2"])

    def test_the_start_timecode_is_the_one_at_the_picture_rate(self):
        top = mob(
            "CompositionMob", "TOP",
            slot(clip(0, 48000), rate=48000, kind="Sound"), slot(clip(0, 24), rate=24, slot_id=2),
            timecode(108000, 30), timecode(86400, 24),
        )
        self.assertEqual(run_probe(top)[0]["startFrame"], 86400)

    def test_a_nested_clip_that_plays_backwards_is_trimmed_at_the_other_end(self):
        def retime(segment, **fields):
            group = mk("OperationGroup", segments=[segment], length=48)
            return group, fields

        group, fields = retime(clip(100, 48, mob("MasterMob", "A001")), speed=100, reverse=True)
        inner = mob("CompositionMob", "NESTED", slot(seq(group)))
        with mock.patch.object(probe, "_operation_name", lambda g: "Motion Effect"), mock.patch.object(probe, "_retime_fields", lambda g: fields):
            head = walk(clip(12, 36, inner))["events"][0]
            tail = walk(clip(0, 36, inner))["events"][0]
            whole = walk(clip(0, 48, inner))["events"][0]
        self.assertEqual((head["srcIn"], head["srcOut"]), (100, 136))
        self.assertEqual((tail["srcIn"], tail["srcOut"]), (112, 148))
        self.assertEqual((whole["srcIn"], whole["srcOut"]), (100, 148))

    def test_a_nested_freeze_holds_its_frame_when_trimmed(self):
        group = mk("OperationGroup", segments=[clip(100, 48, mob("MasterMob", "A001"))], length=48)
        inner = mob("CompositionMob", "NESTED", slot(seq(group)))
        with mock.patch.object(probe, "_operation_name", lambda g: "Motion Effect"), mock.patch.object(probe, "_retime_fields", lambda g: {"speed": 0}):
            self.assertEqual(walk(clip(12, 36, inner))["events"][0]["srcIn"], 100)


class Numbers(unittest.TestCase):
    def test_a_number_json_cannot_hold_is_unreadable_not_written(self):
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value):
                self.assertIsNone(probe._param_number(mk("ConstantValue", value=value)))
                self.assertIsNone(probe._fps_from_edit_rate(value))
        self.assertEqual(probe._param_number(mk("ConstantValue", value=1.5)), 1.5)

    def test_the_answer_is_json_any_reader_accepts(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "x.aaf")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("x")
            for value, code in ((1.0, 0), (float("nan"), 4)):
                out, err = io.StringIO(), io.StringIO()
                with mock.patch.object(probe, "probe", lambda p, v=value: [{"v": v}]), mock.patch.dict(sys.modules, {"aaf2": types.SimpleNamespace()}), \
                        contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    self.assertEqual(probe.main(["aaf_probe.py", path]), code)
                if code == 0:
                    json.loads(out.getvalue(), parse_constant=lambda c: self.fail(c))
                else:
                    self.assertEqual(out.getvalue(), "")
                    self.assertIn("AAF_PROBE_UNREADABLE", err.getvalue())


if __name__ == "__main__":
    unittest.main()
