"""File identity, numbering, provenance and interrupted sequence checks, without Resolve."""
from itertools import islice
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from src.utils import render_check, render_sequence as qc, render_start


class FullSequenceTests(unittest.TestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.root = Path(sandbox.name)
        self.job = {"JobId": "render", "TargetDir": str(self.root), "OutputFilename": "test.0100.png",
                    "MarkIn": 86400, "MarkOut": 86403, "FrameRate": "24"}
        self.start = {"path": render_start.job_output_path(self.job), "at": time.time(),
                      "scanned": True, "newest": None}
        self.starts = {"render": [self.start]}
        self.patch(render_start, "all_starts", return_value=self.starts)
        self.patch(qc, "_saved", qc.OrderedDict())
        self.seen = []
        self._decoder = qc.sequence_decode.iter_decoded
        self.decode = self.patch(qc.sequence_decode, "iter_decoded", side_effect=self.succeed)
        for n in range(100, 104):
            self.image(n).write_bytes(b"synthetic")

    def patch(self, *args, **kwargs):
        p = mock.patch.object(*args, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def image(self, n):
        return self.root / f"test.{n:04d}.png"

    def succeed(self, files, deadline):
        for n, path in files:
            self.seen.append(n)
            yield n, "passed", (128, 72), ""

    def run_check(self, count=4, **params):
        request = qc.request(self.job, {"sequence_mode": "full", **params})
        return qc.verify(self.job, True, render_check.Expected(count, None, 4, 24, 24), request)

    def interrupt(self):
        def partial(files, deadline):
            yield from self.succeed(islice(files, 2), deadline)

        self.decode.side_effect = partial
        result = self.run_check()
        self.assertEqual(result["verdict"], "unverified")
        status = result["checks"]["sequence_integrity"]
        self.assertEqual((status["checked_frames"], status["unchecked_frames"]), (2, 2))
        self.decode.side_effect = self.succeed
        return status["resume_token"]

    def test_resume_checks_only_the_remainder_and_retains_the_reference_dimensions(self):
        token = self.interrupt()

        def changed_size(files, deadline):
            for n, _, _, _ in self.succeed(files, deadline):
                yield n, "passed", (64, 72), ""

        self.decode.side_effect = changed_size
        out = self.run_check(sequence_resume_token=token)
        self.assertEqual(out["verdict"], "contradicted")
        info = out["checks"]["sequence_integrity"]
        self.assertEqual(info["dimensions"], [128, 72])
        self.assertEqual(info["failed_frames"], 2)
        self.assertEqual([(p["first"], p["last"]) for p in info["problems"]], [(102, 103)])
        self.assertEqual(self.seen, [100, 101, 102, 103])

    def test_resume_is_single_use(self):
        token = self.interrupt()
        self.assertEqual(self.run_check(sequence_resume_token=token)["verdict"], "verified")
        self.assertEqual(self.run_check(sequence_resume_token=token)["verdict"], "unverified")
        self.assertEqual(self.seen, [100, 101, 102, 103])

    def test_expired_checkpoint_is_not_an_instruction_to_skip_files(self):
        token = self.interrupt()
        with mock.patch.object(qc, "time") as clock:
            clock.monotonic.return_value = time.monotonic() + 3600
            self.assertEqual(self.run_check(sequence_resume_token=token)["verdict"], "unverified")
        self.assertEqual(self.seen, [100, 101])

    def test_rerender_or_changed_files_require_a_new_check(self):
        for cause in ("job", "start", "file", "size", "length"):
            with self.subTest(cause=cause):
                self.seen.clear()
                token = self.interrupt()
                args = {"sequence_resume_token": token}
                if cause == "job":
                    self.job["JobId"] = "another"
                elif cause == "start":
                    self.start["at"] += 1
                elif cause == "file":
                    self.image(100).write_bytes(b"replacement")
                elif cause == "size":
                    args.update(expected_width=128, expected_height=72)
                elif cause == "length":
                    args["count"] = 3
                self.assertEqual(self.run_check(**args)["verdict"], "unverified")
                self.assertEqual(self.seen, [100, 101])
                self.job["JobId"] = "render"

    def test_prior_failures_cannot_be_forgotten_on_resume(self):
        self.image(100).write_bytes(b"")
        self.decode.side_effect = lambda files, deadline: self.succeed(islice(files, 1), deadline)
        first = self.run_check()
        self.assertEqual(first["verdict"], "contradicted")
        self.decode.side_effect = self.succeed
        token = first["checks"]["sequence_integrity"]["resume_token"]
        final = self.run_check(sequence_resume_token=token)
        self.assertEqual(final["verdict"], "contradicted")
        self.assertEqual(final["checks"]["sequence_integrity"]["failed_frames"], 1)

    def test_missing_first_plus_a_tail_does_not_shift_the_range(self):
        self.image(100).unlink()
        self.image(104).write_bytes(b"unrelated")
        out = self.run_check()
        self.assertEqual(out["verdict"], "contradicted")
        self.assertEqual(out["checks"]["sequence_integrity"]["problems"][0]["first"], 100)
        self.assertEqual(self.seen, [101, 102, 103])

    def test_numbering_and_filename_selection(self):
        # Extra files outside the requested numbers must not be opened.
        self.image(99).touch()
        self.image(104).touch()
        (self.root / "testX0101.png").touch()
        with mock.patch.object(os, "scandir", wraps=os.scandir) as listing:
            self.assertEqual(self.run_check()["verdict"], "verified")
        self.assertEqual(listing.call_count, 1)
        self.assertEqual(self.seen, [100, 101, 102, 103])
        (self.root / "test.101.png").touch()
        self.assertEqual(self.run_check()["verdict"], "unverified")

    def test_incomplete_listing_is_never_reported_as_a_hole(self):
        with mock.patch.object(qc, "_MAX_ENTRIES", 2):
            self.assertEqual(self.run_check()["verdict"], "unverified")
        with mock.patch.object(os, "scandir", side_effect=PermissionError):
            self.assertEqual(self.run_check()["verdict"], "unverified")
        self.assertEqual(self.seen, [])

    def test_new_render_during_check_invalidates_a_success(self):
        def after_first(files, deadline):
            for row in self.succeed(files, deadline):
                if row[0] == 103:
                    self.image(100).write_bytes(b"changed before completion")
                yield row

        self.decode.side_effect = after_first
        self.assertEqual(self.run_check()["verdict"], "unverified")

    def test_changed_target_or_competing_render_cannot_certify_origin(self):
        self.starts["other"] = [dict(self.start, path=str(self.root / "test.png"))]
        self.assertEqual(self.run_check()["verdict"], "verified")  # different prefix
        self.starts["other"][0]["path"] = str(self.root / "test.0102.png")
        self.assertEqual(self.run_check()["verdict"], "unverified")
        self.starts.pop("other")
        self.start["path"] = str(self.root / "different.0100.png")
        self.assertEqual(self.run_check()["verdict"], "unverified")

    def test_only_explicit_start_evidence_can_certify_output(self):
        for field, value in (("newest", "absent"), ("scanned", "false"), ("newest", False),
                             ("directory_id", [0, 42])):
            with self.subTest(field=field, value=value):
                start = dict(self.start)
                if value == "absent":
                    start.pop(field)
                else:
                    start[field] = value
                self.starts["render"] = [start]
                self.assertEqual(self.run_check()["verdict"], "unverified")

    def test_verification_does_not_access_other_jobs_directories(self):
        self.starts["other"] = [dict(self.start, path="//outside.invalid/share/another.0123.png")]
        actual = os.path.realpath

        def local_only(path, *args, **kwargs):
            if "outside.invalid" in str(path):
                self.fail("inspected a different job's output folder")
            return actual(path, *args, **kwargs)

        with mock.patch.object(os.path, "realpath", side_effect=local_only):
            self.assertEqual(self.run_check()["verdict"], "verified")

    def test_distinguish_recorded_directory_identities_without_probing_aliases(self):
        stat = self.root.stat()
        other = dict(self.start, path=str(self.root.parent / "alias" / "test.0101.png"),
                     directory_id=[stat.st_dev, stat.st_ino])
        self.starts["other"] = [other]
        self.assertEqual(self.run_check()["verdict"], "unverified")
        other["directory_id"] = [stat.st_dev, stat.st_ino + 1]
        self.assertEqual(self.run_check()["verdict"], "verified")

    @unittest.skipUnless(os.name == "nt", "Windows drives only")
    def test_mapped_network_output_is_refused_before_reading_it(self):
        with mock.patch("src.utils.platform._windows_drive_type", return_value=4), \
                mock.patch.object(os, "scandir") as scan:
            self.assertEqual(self.run_check()["verdict"], "unverified")
        scan.assert_not_called()

    def test_earlier_files_and_unknown_directory_history(self):
        self.start["newest"] = max(self.image(n).stat().st_mtime_ns for n in range(100, 104))
        self.assertEqual(self.run_check()["verdict"], "contradicted")
        self.start["scanned"] = False
        self.assertEqual(self.run_check()["verdict"], "unverified")

    def test_restored_images_cannot_look_new_just_because_the_folder_was_empty(self):
        older = self.start["at"] - 60
        os.utime(self.image(100), (older, older))
        for newest in (None, int((older - 30) * 1e9)):
            with self.subTest(newest=newest):
                self.start["newest"] = newest
                out = self.run_check()
                self.assertEqual(out["verdict"], "unverified")
                self.assertEqual(out["checks"]["written_by_this_start"]["status"], "unknown")

    def test_expiry_in_the_final_recheck_preserves_coverage_and_known_failures(self):
        self.image(102).unlink()
        real = qc._Inventory.confirm

        def final_pass(scan, deadline):
            # Consume the budget after the decoder returned the last image.
            return real(scan, 0)

        with mock.patch.object(qc._Inventory, "confirm", final_pass):
            first = self.run_check()
        self.assertEqual(first["verdict"], "contradicted")
        status = first["checks"]["sequence_integrity"]
        self.assertEqual(status["failed_frames"], 1)
        self.assertEqual(status["checked_frames"], 4)
        resumed = self.run_check(sequence_resume_token=status["resume_token"])
        self.assertEqual(resumed["verdict"], "contradicted")
        self.assertEqual(self.seen, [100, 101, 103])
        self.assertEqual(resumed["checks"]["sequence_integrity"]["problems"][0]["first"], 102)

    def test_blocked_final_stat_keeps_the_failure_and_can_resume(self):
        self.image(102).unlink()
        with mock.patch.object(qc._Inventory, "confirm", side_effect=PermissionError("private path")):
            first = self.run_check()
        self.assertNotIn("private path", str(first))
        self.assertEqual(first["verdict"], "contradicted")
        info = first["checks"]["sequence_integrity"]
        self.assertEqual((info["failed_frames"], info["checked_frames"]), (1, 4))
        final = self.run_check(sequence_resume_token=info["resume_token"])
        self.assertEqual(final["verdict"], "contradicted")
        self.assertEqual(self.seen, [100, 101, 103])

    def test_no_verdict_until_successful_final_recheck(self):
        with mock.patch.object(qc._Inventory, "confirm", lambda scan, end: qc._remaining(0)):
            state = self.run_check()["checks"]["sequence_integrity"]
        self.assertEqual(state["status"], "unknown")
        self.assertEqual(state["checked_frames"], 4)
        result = self.run_check(sequence_resume_token=state["resume_token"])
        self.assertEqual(result["verdict"], "verified")
        self.assertEqual(self.seen, [100, 101, 102, 103])

    def test_resume_requires_same_content_even_when_an_edit_preserves_timestamps(self):
        token = self.interrupt()
        first = self.image(100)
        stamp = qc._stamp(first)
        read = qc._stamp
        before = first.stat()
        first.write_bytes(b"damaged!!")
        os.utime(first, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertEqual(first.stat().st_size, before.st_size)

        def windows_stamp(path, directory=False):
            # Older Windows Python builds report creation time as st_ctime.
            return stamp if Path(path) == first else read(path, directory)

        with mock.patch.object(qc, "_stamp", side_effect=windows_stamp):
            self.assertEqual(self.run_check(sequence_resume_token=token)["verdict"], "unverified")
        self.assertEqual(self.seen, [100, 101])

    def test_edit_while_decoding_the_tail_can_keep_its_size_and_timestamps(self):
        first = self.image(100)
        stamp = qc._stamp(first)
        read = qc._stamp

        def windows_stamp(path, directory=False):
            return stamp if Path(path) == first else read(path, directory)

        def edit_during_final_frame(files, deadline):
            for row in self.succeed(files, deadline):
                if row[0] == 103:
                    first.write_bytes(b"damaged!!")
                yield row

        with mock.patch.object(qc, "_stamp", side_effect=windows_stamp):
            for resume in (False, True):
                with self.subTest(resumed=resume):
                    first.write_bytes(b"synthetic")
                    options = {"sequence_resume_token": self.interrupt()} if resume else {}
                    self.decode.side_effect = edit_during_final_frame
                    self.assertEqual(self.run_check(**options)["verdict"], "unverified")

    def test_two_numbered_names_for_the_same_file_need_review(self):
        second = self.image(101)
        second.unlink()
        try:
            os.link(self.image(100), second)
        except OSError as exc:
            self.skipTest(f"hard links unavailable ({exc.errno})")
        self.assertEqual(self.run_check()["verdict"], "unverified")
        self.decode.assert_not_called()

    def test_known_gap_or_empty_image_is_reported_before_the_decoder_gets_there(self):
        for kind in ("missing", "empty"):
            with self.subTest(kind=kind):
                if kind == "missing":
                    self.image(103).unlink()
                else:
                    self.image(103).touch()
                self.decode.side_effect = lambda files, end: self.succeed(islice(files, 2), end)
                partial = self.run_check()
                self.assertEqual(partial["verdict"], "contradicted")
                detail = partial["checks"]["sequence_integrity"]
                self.assertEqual((detail["checked_frames"], detail["failed_frames"]), (3, 1))
                self.assertEqual(detail["problems"][0]["first"], 103)
                self.assertEqual(detail["problems"][0]["reason"], kind)
                self.decode.side_effect = self.succeed
                final = self.run_check(sequence_resume_token=detail["resume_token"])
                self.assertEqual(final["checks"]["sequence_integrity"]["failed_frames"], 1)

    def test_permission_error_keeps_known_failures_and_allows_retry(self):
        self.image(100).write_bytes(b"")
        with mock.patch.object(qc, "_digest", side_effect=PermissionError("private path")):
            out = self.run_check()
        self.assertEqual(out["verdict"], "contradicted")
        detail = out["checks"]["sequence_integrity"]
        self.assertEqual(detail["failed_frames"], 1)
        self.assertIn("101", detail["detail"])
        self.assertNotIn("private path", str(detail))
        final = self.run_check(sequence_resume_token=detail["resume_token"])
        self.assertEqual(final["checks"]["sequence_integrity"]["unchecked_frames"], 0)
        self.assertEqual(final["verdict"], "contradicted")

    def test_competing_render_is_not_excluded_by_case_alone(self):
        self.starts["other"] = [dict(self.start, path=str(self.root / "TEST.0100.PNG"))]
        # normcase is a no-op even on a case-insensitive macOS volume.
        with mock.patch.object(os.path, "normcase", side_effect=lambda path: path):
            self.assertEqual(self.run_check()["verdict"], "unverified")

    def test_known_failure_survives_an_unknown_later_frame(self):
        self.image(100).write_bytes(b"")

        def cannot_read(files, deadline):
            for n, _ in files:
                yield n, "unknown", None, "unavailable"

        self.decode.side_effect = cannot_read
        out = self.run_check()
        self.assertEqual(out["verdict"], "contradicted")
        status = out["checks"]["sequence_integrity"]
        self.assertEqual(status["failed_frames"], 1)
        self.assertEqual(status["unchecked_frames"], 3)

    def test_error_report_is_capped_and_still_counts_all_frames(self):
        self.decode.side_effect = lambda files, end: (
            (n, "failed", None, str(n)) for n, _ in files)
        for n in range(104, 140):
            self.image(n).write_bytes(b"image")
        detail = self.run_check(40)["checks"]["sequence_integrity"]
        self.assertEqual(detail["failed_frames"], 40)
        self.assertEqual(len(detail["problems"]), 12)
        self.assertEqual(detail["omitted_problems"], 28)

    def test_unknown_decoder_results_do_not_become_a_pass(self):
        def missing(files, deadline):
            for n, _ in files:
                yield n, "unknown", None, "decoder unavailable"

        self.decode.side_effect = missing
        result = self.run_check()
        self.assertEqual(result["verdict"], "unverified")
        info = result["checks"]["sequence_integrity"]
        self.assertEqual(info["checked_frames"], 0)
        self.assertEqual(info["unchecked_frames"], 4)
        self.assertEqual(len(info["problems"]), 1)

    def test_unavailable_decoder_is_probed_once_for_the_sequence(self):
        for n in range(104, 124):
            self.image(n).write_bytes(b"image")
        self.decode.side_effect = self._decoder
        error = mock.Mock(returncode=1, stderr="Decoder (codec png) not found", stdout="")
        with mock.patch.object(qc.sequence_decode.shutil, "which", return_value="ffmpeg"), \
                mock.patch.object(qc.sequence_decode, "safe_run", return_value=error) as run:
            self.assertEqual(self.run_check(24)["verdict"], "unverified")
        self.assertEqual(run.call_count, 1)

    def test_refuse_reparse_point_without_following_it(self):
        original = os.stat

        def observe(path, *args, **kwargs):
            if os.fspath(path) == str(self.image(101)):
                self.assertFalse(kwargs["follow_symlinks"])
                return mock.Mock(st_file_attributes=qc.stat.FILE_ATTRIBUTE_REPARSE_POINT)
            return original(path, *args, **kwargs)

        with mock.patch.object(os, "stat", side_effect=observe):
            self.assertEqual(self.run_check()["verdict"], "unverified")
        self.decode.assert_not_called()
