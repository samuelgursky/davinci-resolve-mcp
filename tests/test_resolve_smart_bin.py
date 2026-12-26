"""Smart Bins: the texts that are allowed, the dialog script's answers, the rule in an exported
project, and what the server reports. The dialog itself is checked by the live round."""

import contextlib
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

import src.server as server
from src.utils import page_lock, resolve_smart_bin as s

PID = {4242}

#: SearchFilter as Studio 19.1.3.7 wrote it for "File Name contains film", from an exported project.
MEASURED = bytes.fromhex(
    "000000010000000300000008004a004f0049004e0000000200000000000000001600460049004c005400450052005f004c00490053"
    "00540000000900000000010000000c00000000c0000000010000000300000008004a004f0049004e0000000200ffffffff00000016"
    "00460049004c005400450052005f004c004900530054000000090000000000000000080043004f004e00440000000c000000006b00"
    "000001000000040000000600560041004c0000000a000000000800660069006c006d0000000e0050004100520041004d0049004400"
    "00000200000000b400000004004f0050000000020000000005000000120043004f004e0044005f0046004c00410047000000010001"
    "000000080043004f004e00440000000c000000006300000001000000040000000600560041004c0000000001ffffffff0000000e00"
    "50004100520041004d004900440000000200ffffffff00000004004f00500000000200ffffffff000000120043004f004e0044005f"
    "0046004c00410047000000010000")


def rule_for(text):
    """The measured rule with another text: the two sizes around it change."""
    old, new = "film".encode("utf-16-be"), text.encode("utf-16-be")
    grow = len(new) - len(old)
    data = MEASURED.replace(struct.pack(">I", len(old)) + old, struct.pack(">I", len(new)) + new)
    for size in (0xC0, 0x6B):
        data = data.replace(b"\x0c\x00" + struct.pack(">I", size), b"\x0c\x00" + struct.pack(">I", size + grow), 1)
    return data


def bin_xml(uid, name, rule):
    return (f'<Element><Sm2MpSmartFolder DbId="{uid}"><FieldsBlob>00</FieldsBlob><Name>{name}</Name>'
            f"<SearchFilter>{rule.hex()}</SearchFilter><ChildFolderVec/></Sm2MpSmartFolder></Element>")


class Texts(unittest.TestCase):
    def test_what_the_dialog_takes_is_allowed(self):
        for name in ("Day 1", "A&B", "it's", "Prøbe", "日本", "a.b-c_d (e) [f] #1, +=@!%"):
            self.assertIsNone(s.problem(name, 'a/b"\\:*?<>|'), name)

    def test_what_it_refuses_is_refused_first(self):
        for name in ['a%sb' % c for c in s.NAME_REFUSES] + ["", " ", " a", "a ", "a\nb", "a\tb", "x" * 201, None, 5]:
            self.assertIsNotNone(s.problem(name, "film"), repr(name))
        for text in ("", "  ", " a", "a\n", "a\tb", "x" * 201, None, 5, ["film"]):
            self.assertIsNotNone(s.problem("Day 1", text), repr(text))


class Dialog(unittest.TestCase):
    def answer(self, stdout, code=0):
        self.sent = []

        def run(script, *args):
            self.sent.append((script, args))
            return subprocess.CompletedProcess([], code, stdout, "no permission")
        return s.create("Day 1", "film", lambda: PID, run)

    def test_the_texts_are_arguments_and_never_script(self):
        done = self.answer("created\n")
        self.assertEqual(done, {"created": True, "error": None, "dialog_open": False, "may_exist": False})
        self.assertEqual(self.sent, [(s._CREATE, ("4242", "Day 1", "film"))])
        self.assertNotIn("keystroke", s._CREATE + s._CANCEL)
        self.assertNotIn("key code", s._CREATE + s._CANCEL)

    def test_every_other_answer_is_an_error(self):
        for answer, still_open, may_exist in (
                ("modal\tProject Settings", False, False), ("no_menu", False, False), ("disabled", False, False),
                ("no_window", False, False),
                ("not_open", False, False), ("shape\t2/Any\ttrue", False, False), ("shape\t2/Any\tfalse", True, False),
                ("refused\t\ttrue", False, False), ("refused\t\tfalse", True, False), ("stayed\t\ttrue", False, True),
                ("stayed\t\tfalse", True, True), ("error\tgone\ttrue\tfalse", False, False),
                ("error\tgone\ttrue\ttrue", False, True), ("error\tgone\tfalse\ttrue", True, True), ("what", False, False)):
            done = self.answer(answer)
            self.assertFalse(done["created"], answer)
            self.assertTrue(done["error"], answer)
            self.assertEqual((done["dialog_open"], done["may_exist"]), (still_open, may_exist), answer)

    def test_a_failed_script_and_an_unknown_resolve(self):
        self.assertEqual(self.answer("created", code=1)["error"], "no permission")
        for pids in (set(), {1, 2}, None):
            done = s.create("Day 1", "film", lambda: pids, lambda *a: self.fail("something was sent"))
            self.assertTrue(done["error"])

    def test_no_answer_in_time_cancels_the_dialog(self):
        for closed, still_open in (("true\n", False), ("false\n", True)):
            sent = []

            def run(script, *args):
                sent.append(script)
                if script is s._CREATE:
                    raise subprocess.TimeoutExpired("osascript", 25)
                return subprocess.CompletedProcess([], 0, closed, "")
            done = s.create("Day 1", "film", lambda: PID, run)
            self.assertEqual(sent, [s._CREATE, s._CANCEL])
            self.assertEqual((done["created"], done["dialog_open"], done["may_exist"]), (False, still_open, True))

    @unittest.skipUnless(sys.platform == "darwin" and shutil.which("osacompile"), "AppleScript is on macOS only")
    def test_the_scripts_compile(self):
        with tempfile.TemporaryDirectory() as folder:
            for script in (s._CREATE, s._CANCEL):
                done = subprocess.run(["osacompile", "-o", os.path.join(folder, "x.scpt"), "-e", script],
                                      capture_output=True, text=True, timeout=30)
                self.assertEqual(done.returncode, 0, done.stderr)


class Rules(unittest.TestCase):
    def read(self, body):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "a.drp")
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("project.xml", f"<SM_Project><SmartFolderVec>{body}</SmartFolderVec></SM_Project>")
            return s.in_project_file(path)

    def test_the_measured_rule_is_read(self):
        self.assertEqual(s.file_name_contains(s.decode_rule(MEASURED)), "film")
        self.assertEqual(s.file_name_contains(s.decode_rule(rule_for("日本 & more"))), "日本 & more")

    def test_another_rule_is_not_put_into_words(self):
        for old, new in (((180).to_bytes(4, "big"), (181).to_bytes(4, "big")),
                         (struct.pack(">IBI", 2, 0, 5), struct.pack(">IBI", 2, 0, 6))):
            self.assertEqual(MEASURED.count(old), 1)
            self.assertIsNone(s.file_name_contains(s.decode_rule(MEASURED.replace(old, new))))
        rule = s.decode_rule(MEASURED)
        rule["FILTER_LIST"] *= 2
        self.assertIsNone(s.file_name_contains(rule))

    def test_damaged_data_is_an_error_and_not_a_hang(self):
        for data in (b"", MEASURED[:-1], MEASURED + b"\0", b"\0\0\0\x02" + MEASURED[4:], b"\0\0\0\x01\xff\xff\xff\xff"):
            with self.assertRaises(ValueError):
                s.decode_rule(data)

    def test_the_bins_of_a_project(self):
        got = self.read(bin_xml("a", "One &amp; &quot;two&quot;", MEASURED)
                        + '<Element><Sm2MpSmartFolder DbId="b"><Name>No rule</Name></Sm2MpSmartFolder></Element>'
                        + bin_xml("c", "Damaged", MEASURED[:9]) + bin_xml("d", "Four", rule_for("x")))
        self.assertEqual([(b["id"], b["name"], b["file_name_contains"]) for b in got],
                         [("a", 'One & "two"', "film"), ("b", "No rule", None), ("c", "Damaged", None), ("d", "Four", "x")])
        self.assertEqual(self.read(""), [])


class Server(unittest.TestCase):
    ONE = {"id": "a", "name": "One", "file_name_contains": "x"}
    NEW = {"id": "b", "name": "Day 1", "file_name_contains": "film"}

    def make(self, reads, done=None, name="Day 1", contains="film", page="media", platform="darwin", after="media"):
        """The answer when the project's bins read like this, one reading after the other (the last one stays)."""
        self.made, self.pages, reads = [], [], list(reads)
        app = mock.Mock()
        app.GetCurrentPage.side_effect = lambda: after if self.made else page

        def read(_proj):
            got = reads.pop(0) if len(reads) > 1 else reads[0]
            return (None, "not exported") if got is None else (got, None)

        def create(*texts):
            self.made.append(texts)
            return {"created": True, "error": None, "dialog_open": False, "may_exist": False, **(done or {})}

        @contextlib.contextmanager
        def restoring(_app, **_):
            yield "edit"
            self.pages.append("put back")

        with mock.patch.object(server, "_smart_bins", read), mock.patch.object(s, "create", create), \
                mock.patch.object(server, "get_resolve", return_value=app), \
                mock.patch.object(page_lock, "restoring_page", restoring), \
                mock.patch.object(page_lock, "open_page_serialized", lambda _app, to: self.pages.append(to)), \
                mock.patch.object(server, "_SMART_BIN_WAIT", 0.02), mock.patch.object(server.time, "sleep"), \
                mock.patch.object(server.sys, "platform", platform):
            got = server._create_smart_bin(mock.Mock(), name, contains)
        return got if got.get("success") else got["error"]["code"]

    def test_success_needs_the_bin_in_the_project(self):
        got = self.make([[self.ONE], [self.ONE], [self.ONE, self.NEW]])  # not there yet the first time
        self.assertEqual(got["smart_bin"], self.NEW)
        self.assertEqual((self.made, self.pages), ([("Day 1", "film")], ["media", "put back"]))

    def test_a_bin_that_is_not_as_asked_is_not_a_success(self):
        for after in ([self.ONE], [self.ONE, {**self.NEW, "file_name_contains": "fil"}], None,
                      [self.ONE, {**self.NEW, "name": "Day"}], [self.ONE, self.NEW, {**self.NEW, "id": "c"}]):
            self.assertEqual(self.make([[self.ONE], after]), "SMART_BIN_UNCONFIRMED", after)

    def test_nothing_is_started_when_it_could_not_be_proved_or_would_clash(self):
        for wanted, change in (("SMART_BIN_EXISTS", {"name": "One"}), ("INVALID_PARAMETER", {"name": "a/b"}),
                               ("INVALID_PARAMETER", {"contains": None}), ("UNSUPPORTED_PLATFORM", {"platform": "linux"}),
                               ("PAGE_NOT_OPENED", {"page": "edit"})):
            self.assertEqual(self.make([[self.ONE]], **change), wanted)
            self.assertEqual(self.made, [], wanted)
        self.assertEqual(self.make([None]), "SMART_BINS_UNREADABLE")
        self.assertEqual(self.made, [])

    def test_the_dialogs_answers(self):
        failed = {"created": False, "error": "It failed."}
        self.assertEqual(self.make([[]], failed), "SMART_BIN_NOT_MADE")
        self.assertEqual(self.make([[]], {**failed, "dialog_open": True}), "DIALOG_LEFT_OPEN")
        self.assertEqual(self.make([[]], {**failed, "may_exist": True}), "SMART_BIN_UNCONFIRMED")
        self.assertTrue(self.make([[], [self.NEW]], {**failed, "may_exist": True})["success"])

    def test_a_dialog_that_cannot_be_seen_is_still_reported(self):
        # Screen locked: no window to find, and Resolve answers None until someone closes the dialog.
        with mock.patch.object(server, "_scripting_is_blocked", lambda app: app.GetCurrentPage() is None):
            for done in ({"created": False, "error": "the New Smart Bin dialog did not open."}, None):
                self.assertEqual(self.make([[]], done, after=None), "DIALOG_LEFT_OPEN")
        app = mock.Mock()
        app.GetCurrentPage.side_effect = [None, None, "media"]
        with mock.patch.object(server.time, "sleep"):
            self.assertFalse(server._scripting_is_blocked(app))
            app.GetCurrentPage.side_effect = lambda: None
            self.assertTrue(server._scripting_is_blocked(app, wait=0.01))

    def test_the_scripts_do_not_take_no_windows_for_a_closed_dialog(self):
        self.assertLess(s._CREATE.index('return "no_window"'), s._CREATE.index("click i"))
        for script in (s._CREATE, s._CANCEL):
            self.assertIn("if (count of ds) is 0 and (count of windows of p) > 0 then return true", script)

    def test_the_project_is_read_from_an_export_that_is_removed(self):
        seen = []

        def export(name, path, stills):
            seen.append((name, path, stills))
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("project.xml", bin_xml("a", "One", rule_for("x")))
            return True
        proj, app = mock.Mock(), mock.Mock()
        proj.GetName.return_value = "Feature"
        app.GetProjectManager.return_value.ExportProject.side_effect = export
        with mock.patch.object(server, "get_resolve", return_value=app):
            self.assertEqual(server._smart_bins(proj), ([self.ONE], None))
            self.assertEqual((seen[0][0], seen[0][2], os.path.exists(seen[0][1])), ("Feature", False, False))
            app.GetProjectManager.return_value.ExportProject.side_effect = None
            app.GetProjectManager.return_value.ExportProject.return_value = False
            bins, why = server._smart_bins(proj)
        self.assertIsNone(bins)
        self.assertIn("Save the project", why)


if __name__ == "__main__":
    unittest.main()
