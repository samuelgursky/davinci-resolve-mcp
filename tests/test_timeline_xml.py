"""Unit tests for the FCP7/xmeml timeline sanitizer (src.utils.timeline_xml).

Pure parsing — no DaVinci Resolve connection required.
"""

import os
import tempfile
import unittest
import urllib.parse
import xml.etree.ElementTree as ET
from unittest import mock

from src.utils.timeline_xml import (
    analyze_timeline_xml,
    sanitize_timeline_xml,
    _disk_to_pathurl,
    _pathurl_to_disk,
)
from src.utils import timeline_xml


def _xmeml(present_path, missing_path):
    """Build an xmeml with one linked clip, one reference-by-id reuse of it, one
    missing-media clip, one generator (file w/o pathurl), and one no-file clip."""
    present_url = "file://localhost" + urllib.parse.quote(present_path)
    missing_url = "file://localhost" + urllib.parse.quote(missing_path)
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE xmeml>
<xmeml version="4">
<sequence id="seq1">
<name>TEST_SEQ</name>
<rate><timebase>24</timebase><ntsc>FALSE</ntsc></rate>
<media>
<video>
<track>
<clipitem id="ci1"><name>good</name><start>0</start><end>100</end><in>0</in><out>100</out>
<file id="f1"><name>good.mov</name><pathurl>{present_url}</pathurl>
<duration>500</duration></file></clipitem>
<clipitem id="ci2"><name>good-reuse</name><start>100</start><end>200</end><in>0</in><out>100</out>
<file id="f1"/></clipitem>
<clipitem id="ci3"><name>missing.mov</name><start>200</start><end>300</end><in>0</in><out>100</out>
<file id="f2"><name>missing.mov</name><pathurl>{missing_url}</pathurl>
<duration>500</duration></file></clipitem>
<clipitem id="ci4"><name>Universal Counting Leader</name><start>300</start><end>400</end>
<file id="f3"><name>Slug</name><mediaSource>Slug</mediaSource></file></clipitem>
<clipitem id="ci5"><name>Title 1</name><start>400</start><end>500</end></clipitem>
</track>
</video>
<audio>
<track>
<clipitem id="ca1"><name>mix.wav</name><start>0</start><end>500</end><in>0</in><out>500</out>
<file id="f2"/></clipitem>
</track>
</audio>
</media>
</sequence>
</xmeml>
"""


class TimelineXmlSanitizeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="xmltest_")
        # a real present media file
        self.present = os.path.join(self.tmp, "good.mov")
        with open(self.present, "wb") as fh:
            fh.write(b"\x00" * 16)
        self.missing = os.path.join(self.tmp, "does_not_exist.mov")
        self.xml_path = os.path.join(self.tmp, "seq.xml")
        with open(self.xml_path, "w", encoding="utf-8") as fh:
            fh.write(_xmeml(self.present, self.missing))

    def test_pathurl_to_disk(self):
        self.assertEqual(_pathurl_to_disk("file://localhost/a%20b/c.mov"), "/a b/c.mov")
        self.assertEqual(_pathurl_to_disk("file:///a%20b/c.mov"), "/a b/c.mov")
        self.assertIsNone(_pathurl_to_disk(None))

    def test_disk_to_pathurl_is_a_url_for_every_kind_of_path(self):
        for disk, url in (
            ("/a b/c#1.mov", "file://localhost/a%20b/c%231.mov"),
            ("C:\\My Clips\\a.mov", "file://localhost/C%3A/My%20Clips/a.mov"),
            ("D:/x/a.mov", "file://localhost/D%3A/x/a.mov"),
            ("\\\\server\\share\\a b.mov", "file://server/share/a%20b.mov"),
        ):
            with self.subTest(disk=disk):
                self.assertEqual(_disk_to_pathurl(disk), url)

    def test_pathurl_to_disk_windows_drive_letter(self):
        # Premiere on Windows writes file://localhost/C%3a/dir/clip.mov
        with mock.patch.object(timeline_xml, "_IS_WINDOWS", True):
            self.assertEqual(
                _pathurl_to_disk("file://localhost/C%3a/Users/a/My%20Clip.mp4"),
                "C:/Users/a/My Clip.mp4",
            )
            self.assertEqual(_pathurl_to_disk("file:///d:/x/y.mov"), "d:/x/y.mov")
            self.assertEqual(_pathurl_to_disk("file://localhost/C%3a"), "C:")
            self.assertEqual(_pathurl_to_disk("file://server/share/a%20b.mov"), "//server/share/a b.mov")
            self.assertEqual(_pathurl_to_disk("file://C:/x/y.mov"), "C:/x/y.mov")
            # what this server wrote on Windows up to 7.1.2
            self.assertEqual(_pathurl_to_disk("file://localhostC%3A%5CUsers%5Ca%20b.mov"), "C:\\Users\\a b.mov")
            # not a drive letter: left alone
            self.assertEqual(_pathurl_to_disk("file://localhost/a%20b/c.mov"), "/a b/c.mov")
            self.assertEqual(_pathurl_to_disk("file://localhost/ab:/c.mov"), "/ab:/c.mov")
        with mock.patch.object(timeline_xml, "_IS_WINDOWS", False):
            self.assertEqual(_pathurl_to_disk("file://localhost/C%3a/x.mov"), "/C:/x.mov")

    @unittest.skipUnless(os.name == "nt", "needs a Windows drive-letter path")
    def test_premiere_windows_pathurl_finds_existing_media(self):
        url = "file://localhost/" + urllib.parse.quote(self.present.replace("\\", "/"), safe="/").replace("%3A", "%3a", 1)
        self.assertTrue(timeline_xml._media_exists(url))

    def test_analyze_counts(self):
        rep = analyze_timeline_xml(self.xml_path)
        self.assertEqual(rep["timeline_name"], "TEST_SEQ")
        # kept: ci1, ci2 (reuse of present file) -> 2 video
        self.assertEqual(rep["kept"], 2)
        # missing: ci3 (video) + ca1 (audio, reference to missing f2) -> 2
        self.assertEqual(rep["missing_media_count"], 2)
        # generators: ci4 (file w/o pathurl) + ci5 (no file) -> 2
        self.assertEqual(rep["generator_count"], 2)
        self.assertTrue(rep["needs_sanitize"])

    def test_sanitize_removes_offending_clips(self):
        res = sanitize_timeline_xml(self.xml_path, out_dir=self.tmp)
        self.assertTrue(os.path.exists(res["output_path"]))
        self.assertEqual(res["kept"], 2)
        self.assertEqual(res["removed_total"], 4)

        root = ET.fromstring(open(res["output_path"], encoding="utf-8").read())
        clip_ids = [ci.get("id") for ci in root.iter("clipitem")]
        # only the present-media clips survive
        self.assertEqual(set(clip_ids), {"ci1", "ci2"})
        # the reference-by-id reuse still resolves to the present file definition
        self.assertIn("f1", [f.get("id") for f in root.iter("file")])

    def test_sanitize_output_is_valid_xml_with_doctype(self):
        res = sanitize_timeline_xml(self.xml_path, out_dir=self.tmp)
        raw = open(res["output_path"], encoding="utf-8").read()
        self.assertIn("<!DOCTYPE xmeml>", raw)
        # parses without error
        ET.fromstring(raw)

    def test_clean_timeline_needs_no_sanitize(self):
        # XML where every clip points at present media
        clean = _xmeml(self.present, self.present).replace("does_not_exist", "good")
        p = os.path.join(self.tmp, "clean.xml")
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(clean)
        rep = analyze_timeline_xml(p)
        self.assertEqual(rep["missing_media_count"], 0)

    def test_missing_sequence_raises(self):
        p = os.path.join(self.tmp, "bad.xml")
        with open(p, "w", encoding="utf-8") as fh:
            fh.write('<?xml version="1.0"?><xmeml version="4"></xmeml>')
        with self.assertRaises(ValueError):
            analyze_timeline_xml(p)


    def test_a_server_share_keeps_its_server_name(self):
        with mock.patch.object(timeline_xml, "_IS_WINDOWS", True):
            self.assertEqual(_pathurl_to_disk("file://server/share/a%20b.mov"), "//server/share/a b.mov")
            self.assertEqual(_pathurl_to_disk("file:////server/share/a.mov"), "//server/share/a.mov")
        self.assertEqual(_pathurl_to_disk("FILE://LOCALHOST/a.mov"), "/a.mov")

    def test_a_path_survives_the_trip_through_a_url(self):
        for windows, path, url in (
            (False, "/Volumes/a b/c#1.mov", "file://localhost/Volumes/a%20b/c%231.mov"),
            (True, "C:\\dir\\a b.mov", "file://localhost/C%3A/dir/a%20b.mov"),
            (True, "\\\\server\\share\\a.mov", "file://server/share/a.mov"),
        ):
            with self.subTest(path=path), mock.patch.object(timeline_xml, "_IS_WINDOWS", windows):
                self.assertEqual(timeline_xml._disk_to_pathurl(path), url)
                self.assertEqual(_pathurl_to_disk(url), path.replace("\\", "/"))

    def _nested(self):
        present = "file://localhost" + urllib.parse.quote(self.present)
        inner = (
            '<sequence id="seq2"><name>INNER</name><media><video><track>'
            f'<clipitem id="in1"><name>good</name><file id="f9"><pathurl>{present}</pathurl></file></clipitem>'
            '<clipitem id="in2"><name>gone</name><file id="f8"><pathurl>file://localhost/nowhere/gone.mov</pathurl></file></clipitem>'
            "</track></video></media></sequence>"
        )
        path = os.path.join(self.tmp, "nested.xml")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                '<xmeml version="4"><sequence><name>OUTER</name><media><video><track>'
                f'<clipitem id="n1"><name>INNER</name><start>0</start><end>48</end>{inner}</clipitem>'
                '<clipitem id="n2"><name>Title</name></clipitem>'
                "</track></video></media></sequence></xmeml>"
            )
        return path

    def test_a_nested_sequence_is_kept_and_named_not_removed_as_a_generator(self):
        path = self._nested()
        for rep in (analyze_timeline_xml(path), sanitize_timeline_xml(path, out_dir=self.tmp)):
            self.assertEqual(rep["nested_sequences"], [{"name": "INNER", "track_type": "video"}])
            self.assertEqual([g["name"] for g in rep["generators"]], ["Title"])
            self.assertEqual([m["name"] for m in rep["missing_media"]], ["gone"])
            self.assertEqual((rep["clip_total"], rep["kept"]), (4, 2))
        left = [ci.get("id") for ci in ET.fromstring(open(rep["output_path"], encoding="utf-8").read()).iter("clipitem")]
        self.assertEqual(left, ["n1", "in1"])


if __name__ == "__main__":
    unittest.main()
