"""Per-file evidence, bounded retries and literal local inputs for sequence QC."""

import shutil
import struct
import subprocess
import tempfile
import time
import unittest
import zlib
from pathlib import Path
from unittest import mock

from src.utils import sequence_decode as decode


def _output(*sizes):
    headers = [f"#dimensions {i}: {w}x{h}" for i, (w, h) in enumerate(sizes)]
    # ffmpeg need not emit packets in the order in which streams were mapped.
    packets = [f"{i},          0,          0,        1,     123, {'a' * 32}" for i in range(len(sizes))]
    return "\n".join(["#hash: MD5", *headers, *reversed(packets)])


def _done(output="", error="", code=0):
    return subprocess.CompletedProcess([], code, output, error)


def _inputs(argv):
    return [argv[i + 1] for i, arg in enumerate(argv) if arg == "-i"]


class SequenceDecodeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name).resolve()
        self.image = self.write("shot 001.png")
        self.which = self.patch(decode.shutil, "which", return_value="ffmpeg")
        self.run = self.patch(decode, "safe_run")
        self.now = self.patch(decode, "time").monotonic
        self.now.return_value = 10.0

    def patch(self, obj, name, **kwargs):
        patcher = mock.patch.object(obj, name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def write(self, name, data=b"\0image"):
        path = self.folder / name
        path.write_bytes(data)
        return str(path)

    def check(self, files):
        return list(decode.iter_decoded(files, 20.0))

    def test_each_input_is_literal_and_each_mapped_stream_has_its_own_size(self):
        files = [(100 - i, self.write(f"100%03d {i}.png") if i % 2 else self.image) for i in range(11)]
        sizes = {path: (n + 1, 45) for n, path in files}

        def answer(argv, **kwargs):
            paths = _inputs(argv)
            self.assertLessEqual(len(paths), 8)
            self.assertIn("-nostdin", argv)
            self.assertIn("-xerror", argv)
            self.assertIn("-max_alloc", argv)
            self.assertEqual(argv[argv.index("-frames:v") + 1], "1")
            self.assertEqual(argv[-3:], ["-f", "framemd5", "-"])
            self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
            self.assertFalse(kwargs.get("shell"))
            self.assertEqual(kwargs["timeout"], 10.0)
            self.assertEqual([argv[i + 1] for i, a in enumerate(argv) if a == "-map"],
                             [f"{i}:v:0" for i in range(len(paths))])
            for flag, value in (("-pattern_type", "none"), ("-protocol_whitelist", "file"),
                                ("-max_pixels", "40000000")):
                self.assertEqual([argv[i + 1] for i, a in enumerate(argv) if a == flag], [value] * len(paths))
            self.assertEqual(argv.count("image2"), len(paths))
            self.assertEqual(argv.count("-threads"), len(paths) + 1)
            return _done(_output(*(sizes[path] for path in paths)))

        self.run.side_effect = answer
        self.assertEqual(self.check(files), [(n, "passed", sizes[path], "") for n, path in files])
        self.assertEqual(self.run.call_count, 2)

    def test_refused_inputs_never_reach_ffmpeg(self):
        playlist = self.write("private.png", b"#EXTM3U\nhttps://example.invalid/private.png\n")
        paths = ["-report", "pipe:0", "concat:a|b", "https://example.invalid/private.png",
                 str(self.folder), str(self.folder / "private.png.missing"), playlist]
        results = self.check(list(enumerate(paths)))
        self.assertEqual([r[:3] for r in results], [(i, "unknown", None) for i in range(len(paths))])
        self.assertNotIn("private", repr(results))
        self.run.assert_not_called()

    def test_missing_duplicate_malformed_or_conflicting_evidence_never_passes(self):
        good = _output((16, 32))
        header, row = good.rsplit("\n", 1)
        for reply in (_done(), _done(row), _done(header), _done(good + "\n" + row),
                      _done(good + "\n#dimensions 0: 16x32"), _done(good.replace("16x32", "0x32")),
                      _done(good.replace("123,", "0,")), _done(good[:-1]), _done(good.replace("\n0,", "\n1,")),
                      _done(good, "private warning"), _done(good, "invalid header", 1)):
            with self.subTest(reply=reply):
                self.run.return_value = reply
                result, = self.check([(7, self.image)])
                self.assertEqual(result[:3], (7, "unknown", None))
                self.assertNotIn("private", result[3])

    def test_mixed_batch_isolates_damage_and_keeps_caller_order(self):
        bad = self.write("private.png")
        files = [(91, self.image), (3, bad), (66, "-report"), (15, self.image)]

        def answer(argv, **kwargs):
            paths = _inputs(argv)
            self.assertNotIn("-report", paths)
            if bad in paths:
                return _done("", f"[png @ decoder] chunk too big\n{bad}", 1)
            return _done(_output(*[(10, 5)] * len(paths)))

        self.run.side_effect = answer
        rows = self.check(files)
        self.assertEqual([r[:3] for r in rows], [(91, "passed", (10, 5)), (3, "failed", None),
                                                 (66, "unknown", None), (15, "passed", (10, 5))])
        self.assertNotIn("private", repr(rows))
        self.assertNotIn("chunk too big", repr(rows))

    def test_corruption_needs_positive_evidence_in_a_readable_format(self):
        for ext, message in (("png", "Invalid PNG signature"), ("tif", "not enough bytes remaining in EXIF buffer"),
                             ("exr", "Incomplete header"), ("dpx", "Packet too small for DPX header")):
            with self.subTest(ext=ext):
                self.run.return_value = _done("", message, 1)
                self.assertEqual(self.check([(2, self.write("shot." + ext))])[0][1], "failed")
        for message in ("", "process exited", "Permission denied", "unsupported compression", "Cannot allocate memory",
                        "Input/output error", "Picture size exceeds specified max pixel count"):
            with self.subTest(message=message):
                self.run.return_value = _done("", message + ("\nInvalid header" if message else ""), 1)
                self.assertEqual(self.check([(2, self.image)])[0][1], "unknown")
        self.run.return_value = _done("", "Invalid data found when processing input", 1)
        self.assertEqual(self.check([(2, self.write("shot.cin"))])[0][1], "unknown")

    def test_absent_decoder_does_not_retry_for_every_image_or_poison_other_formats(self):
        files = [(i, self.image) for i in range(24)] + [(51, self.write("different.tiff"))]
        self.run.side_effect = [_done("", "Decoder (codec png) not found", 1), _done(_output((1, 2)))]
        rows = self.check(files)
        self.assertEqual([r[1] for r in rows], ["unknown"] * 24 + ["passed"])
        self.assertEqual(self.run.call_count, 2)

    def test_unavailable_or_interrupted_process_is_not_a_bad_frame(self):
        files = [(4, self.image)]
        self.which.return_value = None
        self.assertEqual(self.check(files)[0][1], "unknown")
        self.run.assert_not_called()
        self.which.return_value = "ffmpeg"
        for exc in (OSError("private"), subprocess.TimeoutExpired("private", 1, output=_output((4, 8)))):
            self.run.side_effect = exc
            result, = self.check(files)
            self.assertEqual(result[:3], (4, "unknown", None))
            self.assertNotIn("private", result[3])

    def test_partial_batch_retries_share_deadline_and_stop_at_first_unreported_file(self):
        def answer(argv, **kwargs):
            self.assertEqual(kwargs["timeout"], 20.0 - self.now.return_value)
            self.now.return_value += 4.0
            if self.now.return_value >= 20.0:
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            return _done(_output((1, 2)))  # Initially missing stream 1.

        self.run.side_effect = answer
        self.assertEqual(self.check([(11, self.image), (12, self.image)]), [(11, "passed", (1, 2), "")])
        self.assertEqual(self.run.call_count, 3)
        self.assertEqual(self.check([(12, self.image)]), [])
        self.assertEqual(self.run.call_count, 3)

    def test_expiry_while_caller_consumes_results_does_not_advance_cursor(self):
        self.run.return_value = _done(_output((1, 1), (2, 2)))
        rows = decode.iter_decoded([(9, self.image), (4, self.image)], 20.0)
        self.assertEqual(next(rows), (9, "passed", (1, 1), ""))
        self.now.return_value = 20.0
        self.assertEqual(list(rows), [])

    def test_exr_checks_yield_progress_before_a_later_image_expires(self):
        paths = [self.write(f"{i}.exr") for i in range(3)]
        self.run.return_value = _done(_output(*[(16, 12)] * 3))

        def inspect(path, *args):
            if path == paths[1]:
                self.now.return_value = 20.0
            return True

        with mock.patch.object(decode, "_exr_complete", side_effect=inspect) as check:
            self.assertEqual(self.check(list(enumerate(paths))), [(0, "passed", (16, 12), "")])
        self.assertEqual(check.call_count, 2)

    def test_windows_command_limit_counts_utf16_code_units(self):
        name = "\U0001f600" * 8100 + ".png"
        self.patch(decode, "ffmpeg_input", side_effect=lambda path: ["-protocol_whitelist", "file", "-i", path])
        self.run.return_value = _done(_output((10, 12)))
        rows = self.check([(7, name), (8, name), (9, name * 2)])
        self.assertEqual([r[1] for r in rows], ["passed", "passed", "unknown"])
        self.assertEqual(self.run.call_count, 2)
        for call in self.run.call_args_list:
            self.assertLess(len(subprocess.list2cmdline(call.args[0]).encode("utf-16-le")), 2 * 32767)


def _png(width, height):
    """A tiny solid RGB image, independent of Pillow and the decoder under test."""
    def chunk(tag, payload):
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", zlib.crc32(tag + payload))

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    data = zlib.compress((b"\0" + b"\x40\x60\x80" * width) * height)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", data) + chunk(b"IEND", b"")


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
class RealSequenceDecodeTest(unittest.TestCase):
    def test_a_corrupt_png_checksum_is_not_clean(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "bad-crc.png"
            data = bytearray(_png(16, 12))
            data[data.index(b"IEND") - 5] ^= 1
            path.write_bytes(data)
            rows = list(decode.iter_decoded([(1, str(path))], time.monotonic() + 10))
            self.assertEqual(rows[0][1], "failed")

    def test_literal_percent_gaps_damage_and_independent_dimensions(self):
        with tempfile.TemporaryDirectory() as folder:
            first, broken, last = [Path(folder) / name for name in ("shot%03d.png", "bad.png", "last.png")]
            first.write_bytes(_png(16, 12))
            (Path(folder) / "shot001.png").write_bytes(_png(24, 24))
            broken.write_bytes(_png(16, 12)[:16])
            last.write_bytes(_png(32, 20))
            files = [(8, str(first)), (10, str(broken)), (11, str(last))]
            clean = list(decode.iter_decoded(files[::2], time.monotonic() + 20.0))
            self.assertEqual([r[:3] for r in clean], [(8, "passed", (16, 12)), (11, "passed", (32, 20))])
            rows = list(decode.iter_decoded(files, time.monotonic() + 20.0))
            self.assertEqual([r[:3] for r in rows], [(8, "passed", (16, 12)), (10, "failed", None),
                                                     (11, "passed", (32, 20))])

    def test_openexr_preserves_valid_scanlines_but_rejects_a_short_pixel_block(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "shot.exr"
            made = subprocess.run(
                ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=128x72",
                 "-frames:v", "1", "-threads", "1", "-n", str(path)],
                stdin=subprocess.DEVNULL, capture_output=True, timeout=12)
            if made.returncode:
                self.skipTest("OpenEXR encoder unavailable")
            original = path.read_bytes()

            def verify():
                return next(decode.iter_decoded([(1, str(path))], time.monotonic() + 10))

            self.assertEqual(verify()[1:3], ("passed", (128, 72)))
            with mock.patch.object(decode, "time") as clock:
                clock.monotonic.side_effect = (1.0, 11.0)
                self.assertIsNone(decode._exr_complete(str(path), 10.0))
            # Corruption of an interior block can be concealed by a decoder.
            pos = 8
            while original[pos]:
                pos = original.index(b"\0", original.index(b"\0", pos) + 1) + 1
                pos += 4 + struct.unpack_from("<I", original, pos)[0]
            offset, = struct.unpack_from("<Q", original, pos + 1 + 36 * 8)
            for displacement, value in ((0, 0), (4, 1), (4, len(original))):
                with self.subTest(damaged_field=displacement, value=value):
                    content = bytearray(original)
                    struct.pack_into("<i", content, offset + displacement, value)
                    path.write_bytes(content)
                    self.assertEqual(verify()[1], "failed")
            for n in (len(original) // 2, len(original) - 12):
                with self.subTest(length=n):
                    path.write_bytes(original[:n])
                    self.assertEqual(verify()[1], "failed")

    def test_incomplete_jpeg_cannot_be_certified(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "shot.jpg"
            made = subprocess.run(
                ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=128x72",
                 "-frames:v", "1", "-threads", "1", "-n", str(path)],
                stdin=subprocess.DEVNULL, capture_output=True, timeout=12)
            if made.returncode:
                self.skipTest("JPEG encoder unavailable")
            original = path.read_bytes()
            self.assertTrue(original.endswith(b"\xff\xd9"))
            path.write_bytes(original[:-2])
            row = next(decode.iter_decoded([(1, str(path))], time.monotonic() + 10))
            self.assertNotEqual(row[1], "passed")
