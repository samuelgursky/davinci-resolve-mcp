"""Synthetic DRP snapshot tests for src.utils.multicam_snapshot.read_angles."""

from __future__ import annotations

import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from xml.sax.saxutils import escape

from src.utils.multicam_snapshot import read_angles, snapshot

_FRAME_RATE = "00000000000038400000000000000000"
_TIMEMAP = "02400faaaaaaaaaaab"
_MP_FOLDER = "MediaPool/Master/MpFolder.xml"


def _clip_entry(clip_id="mc", seq_id="seq", name="Pair", tag="Sm2MpMulticamClip"):
    return (
        f'<Element><{tag} DbId="{escape(clip_id)}"><Name>{escape(name)}</Name>'
        f'<Sequence><Sm2Sequence DbId="{escape(seq_id)}"><FrameRate>{_FRAME_RATE}</FrameRate>'
        f"</Sm2Sequence></Sequence></{tag}></Element>"
    )


def _mp_folder(*entries):
    return f"<Sm2MpFolder><MediaVec>{''.join(entries)}</MediaVec></Sm2MpFolder>"


def _segment(name="Scene", start=0, duration=96, media_ref="a", media_path="dummy/a.mov", media_start=36000.5, include_ref=True):
    ref_xml = "" if not include_ref else ("<MediaRef/>" if media_ref is None else f"<MediaRef>{escape(media_ref)}</MediaRef>")
    return (
        f"<Element><Sm2TiVideoClip><Name>{escape(name)}</Name>"
        f"<Start>{start}</Start><Duration>{duration}</Duration><In/>{ref_xml}"
        f"<MediaFilePath>{escape(media_path)}</MediaFilePath><MediaStartTime>{media_start}</MediaStartTime>"
        f"<MediaFrameRate>{_FRAME_RATE}</MediaFrameRate><MediaTimemapBA>{_TIMEMAP}</MediaTimemapBA>"
        "</Sm2TiVideoClip></Element>"
    )


def _track(seq_id="seq", name="A", track_type=0, segments=()):
    return (
        f"<Element><Sm2TiTrack><Type>{track_type}</Type><Sequence>{escape(seq_id)}</Sequence>"
        f"<UserDefinedName>{escape(name)}</UserDefinedName><Items>{''.join(segments)}</Items>"
        "</Sm2TiTrack></Element>"
    )


def _seq_container(*tracks):
    return f"<Sm2SequenceContainer><VideoTrackVec>{''.join(tracks)}</VideoTrackVec></Sm2SequenceContainer>"


class TestMulticamSnapshot(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self._root = Path(self._tmpdir.name)

    def _write_drp(self, files, filename="sample.drp"):
        path = self._root / filename
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
            for member, content in files.items():
                archive.writestr(member, content)
        return str(path)

    def test_private_export_is_removed_on_success_and_failure(self):
        project = SimpleNamespace(GetUniqueId=lambda: "project", GetName=lambda: "Sample")
        manager = SimpleNamespace(GetCurrentProject=lambda: project)
        def export(name, path, stills):
            self.assertEqual(name, "Sample")
            self.assertFalse(stills)
            self.assertTrue(Path(path).resolve().is_relative_to(self._root.resolve()))
            with zipfile.ZipFile(path, "x") as z:
                z.writestr("project.xml", '<SM_Project DbId="project"/>')
                z.writestr(_MP_FOLDER, _mp_folder(_clip_entry()))
                z.writestr("SeqContainer/1.xml", _seq_container(_track(segments=[_segment()])))
            return True
        manager.ExportProject = export
        self.assertEqual(len(snapshot(manager, project, "mc", str(self._root))), 1)
        self.assertEqual(list(self._root.iterdir()), [])
        with self.assertRaises(ValueError):
            snapshot(manager, project, "missing", str(self._root))
        self.assertEqual(list(self._root.iterdir()), [])
        manager.ExportProject = lambda *a: False
        with self.assertRaises(ValueError):
            snapshot(manager, project, "mc", str(self._root))
        self.assertEqual(list(self._root.iterdir()), [])

    def test_reads_ordered_angles_and_ignores_unrelated_sequence(self):
        drp = self._write_drp({
            _MP_FOLDER: _mp_folder(_clip_entry("mc", "seq", "Pair"), _clip_entry("other-mc", "other-seq", "OtherPair")),
            "SeqContainer/unrelated-one.xml": _seq_container(
                _track("seq", "A", segments=(_segment("Scene", 0, 96, "a", "dummy/a.mov", 36000.5),)),
                _track("seq", "B", segments=(_segment("SceneB", 12, 48, "b", "dummy/b.mov", 120.25),)),
            ),
            "SeqContainer/unrelated-two.xml": _seq_container(
                _track("other-seq", "Other", segments=(_segment("X", 0, 24, "x", "dummy/x.mov", 10.0),)),
            ),
        })
        angles = read_angles(drp, "mc")
        self.assertEqual([a["index"] for a in angles], [1, 2])
        self.assertEqual([a["name"] for a in angles], ["A", "B"])
        first, second = angles[0]["segments"][0], angles[1]["segments"][0]
        self.assertEqual((first["source_id"], first["media_path"]), ("a", "dummy/a.mov"))
        self.assertEqual((first["start"], first["duration"]), (0, 96))
        self.assertIs(type(first["start"]), int)
        self.assertIs(type(first["duration"]), int)
        self.assertAlmostEqual(first["media_start"], 36000.5)
        self.assertEqual((second["source_id"], second["media_path"]), ("b", "dummy/b.mov"))
        self.assertEqual((second["start"], second["duration"]), (12, 48))
        self.assertAlmostEqual(second["media_start"], 120.25)

    def test_missing_or_empty_media_ref_has_no_name_fallback(self):
        drp = self._write_drp({
            _MP_FOLDER: _mp_folder(_clip_entry("mc", "seq")),
            "SeqContainer/container.xml": _seq_container(
                _track("seq", "A", segments=(
                    _segment("NameOnlyA", 0, 24, media_ref=None, media_path="dummy/a.mov", include_ref=True),
                    _segment("NameOnlyB", 24, 24, media_path="dummy/b.mov", include_ref=False),
                )),
            ),
        })
        segments = read_angles(drp, "mc")[0]["segments"]
        self.assertEqual(len(segments), 2)
        self.assertEqual([s["source_id"] for s in segments], [None, None])
        self.assertEqual([s["media_path"] for s in segments], ["dummy/a.mov", "dummy/b.mov"])

    def test_missing_clip_duplicate_identity_and_wrong_type_raise(self):
        cases = (
            ("missing_clip", _mp_folder(_clip_entry("other", "seq")), "mc"),
            ("duplicate_identity", _mp_folder(_clip_entry("mc", "seq-1"), _clip_entry("mc", "seq-2")), "mc"),
            ("duplicate_sequence_wrapper", _mp_folder(_clip_entry().replace("<Sequence>", "<Sequence/><Sequence>")), "mc"),
            ("duplicate_owner_missing_sequence", _mp_folder(
                _clip_entry("mc", "seq"),
                '<Element><Sm2MpMulticamClip DbId="mc"><Name>Duplicate</Name></Sm2MpMulticamClip></Element>',
            ), "mc"),
            ("shared_sequence_id", _mp_folder(
                _clip_entry("mc", "seq", "Pair"),
                _clip_entry("other-mc", "seq", "OtherPair"),
            ), "mc"),
            ("wrong_clip_type", _mp_folder(_clip_entry("mc", "seq", tag="Sm2MpTimelineClip")), "mc"),
        )
        for label, folder_xml, target_id in cases:
            with self.subTest(label):
                drp = self._write_drp(
                    {_MP_FOLDER: folder_xml, "SeqContainer/c.xml": _seq_container(_track("seq", "A"))},
                    filename=f"{label}.drp",
                )
                with self.assertRaises(ValueError):
                    read_angles(drp, target_id)

    def test_no_matching_tracks_raises(self):
        cases = (
            ("only_other_sequence", _seq_container(_track("other-seq", "Other"))),
            ("empty_video_tracks", _seq_container()),
        )
        for label, container_xml in cases:
            with self.subTest(label):
                drp = self._write_drp(
                    {_MP_FOLDER: _mp_folder(_clip_entry("mc", "seq")), "SeqContainer/c.xml": container_xml},
                    filename=f"{label}.drp",
                )
                with self.assertRaises(ValueError):
                    read_angles(drp, "mc")

    def test_normal_speed_map_depends_on_clip_length(self):
        import struct
        for frames in (48, 96, 114, 128, 5000):
            end = (frames - 1) / 24
            for values, normal in [((end,), True), ((end, 0, end, 0, end), True),
                                   ((end + 1,), False), ((end, 0, end, 0, end / 2), False)]:
                encoded = (b"\x02" + struct.pack(">" + "d" * len(values), *values)).hex()
                segment = _segment(duration=frames).replace(_TIMEMAP, encoded)
                path = self._write_drp({_MP_FOLDER: _mp_folder(_clip_entry()),
                                        "SeqContainer/t.xml": _seq_container(_track(segments=[segment]))})
                self.assertEqual(read_angles(path, "mc")[0]["segments"][0]["frames"] == frames, normal)

    def test_real_channel_headers_and_unknown_mapping(self):
        # Channel metadata only, from the synthetic 21.2.2 Windows exports.
        for layout, code, blob in (
            ("mono", 257, "000000010000000200000014004300680061006e006e0065006c0073004200410000000c"
             "000000000c000000020000000100004001000000120041007500640069006f0054007900700065000000020000000001"),
            ("stereo", 258, "000000010000000200000014004300680061006e006e0065006c0073004200410000000c"
             "000000001000000002000000020000400100004002000000120041007500640069006f0054007900700065000000020000000000"),
            (None, 257, "0000"),
        ):
            with self.subTest(layout=layout):
                audio = _segment().replace("VideoClip", "AudioClip").replace(
                    "<In/>", "<In/><MediaTrackIdx>0</MediaTrackIdx><Flags>0</Flags>"
                    f"<VirtualAudioTrackBA>{blob}</VirtualAudioTrackBA>")
                track = _track(track_type=1, segments=[audio]).replace(
                    "<Items>", f"<SubType>{code}</SubType><Flags>0</Flags><Items>")
                doc = _seq_container(_track(segments=[_segment()])).replace(
                    "</Sm2SequenceContainer>", f"<AudioTrackVec>{track}</AudioTrackVec></Sm2SequenceContainer>")
                path = self._write_drp({_MP_FOLDER: _mp_folder(_clip_entry()), "SeqContainer/1.xml": doc})
                part = read_angles(path, "mc")[0]["audio"][0]
                self.assertEqual(part["channel_layout"], layout)
                self.assertEqual(part["track_type"], str(code))
                self.assertEqual(part["media_track"], "0")

    def test_mixed_source_map_keeps_both_clocks(self):
        # 96 frames from a 30 fps camera occupy 76 whole frames at 24 fps.
        clip = _segment(duration=76).replace(_FRAME_RATE, "0000000000003e400000000000000000")
        clip = clip.replace(_TIMEMAP, "0240095555555555560000000000000000400944444444444500000000000000004009555555555556")
        path = self._write_drp({_MP_FOLDER: _mp_folder(_clip_entry()),
                                "SeqContainer/1.xml": _seq_container(_track(segments=[clip]))})
        angle = read_angles(path, "mc")[0]
        item = angle["segments"][0]
        self.assertEqual((item["fps"], item["frames"]), (30, 96))
        self.assertEqual((angle["timeline_fps"], item["duration"]), (24, 76))

    def test_duplicate_fields_unexpected_wrappers_and_invalid_times_refuse(self):
        doc = _seq_container(_track(segments=[_segment()]))
        for changed in (doc.replace("<MediaRef>", "<MediaRef>x</MediaRef><MediaRef>"),
                        doc.replace("<Items>", "<Items><Unknown/>"),
                        doc.replace("<Items>", "<Flags>1</Flags><Items>"),
                        doc.replace("<In/>", "<In/><MediaTrackIdx>1</MediaTrackIdx>"),
                        doc.replace("<In/>", "<In/><Flags>1</Flags>"),
                        doc.replace("<Type>0</Type>", "<Type>0</Type><Type>1</Type>"),
                        doc.replace("<Start>0", "<Start>private/file"),
                        doc.replace("<VideoTrackVec>", "<VideoTrackVec><Element/>"),
                        doc.replace("36000.5", "NaN"), "<!DOCTYPE foo>" + doc):
            path = self._write_drp({_MP_FOLDER: _mp_folder(_clip_entry()), "SeqContainer/t.xml": changed})
            with self.assertRaises(ValueError) as raised:
                read_angles(path, "mc")
            self.assertNotIn("private/file", str(raised.exception))

    def test_invalid_xml_and_malformed_export_raise(self):
        cases = (
            ("broken_mp_folder", {_MP_FOLDER: "<Sm2MpFolder><MediaVec>"}),
            ("broken_seq_container", {
                _MP_FOLDER: _mp_folder(_clip_entry("mc", "seq")),
                "SeqContainer/bad.xml": "<Sm2SequenceContainer><VideoTrackVec>",
            }),
            ("missing_mp_folder", {"SeqContainer/c.xml": _seq_container(_track("seq", "A"))}),
        )
        for label, files in cases:
            with self.subTest(label):
                with self.assertRaises(ValueError):
                    read_angles(self._write_drp(files, filename=f"{label}.drp"), "mc")
        bad_zip = self._root / "not_a_zip.drp"
        bad_zip.write_bytes(b"not a valid zip archive")
        with self.assertRaises(ValueError):
            read_angles(str(bad_zip), "mc")


if __name__ == "__main__":
    unittest.main()
