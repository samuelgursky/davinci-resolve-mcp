"""The live round, run whole against the stand-in for Resolve.

What matters here is what it does to the project that is open: nothing, also when a check fails and
when a call never comes back.
"""

from __future__ import annotations

import contextlib
import functools
import io
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from src import server
from src.utils import frame_math, offline_fallback, resolve_edit_history, resolve_focus, resolve_isolated, resolve_runtime, resolve_dialog_close, resolve_smart_bin, resolve_ui_state, timeline_brain_db
from tests import _speed_map, fake_resolve, live_safety_round as live
from tests._analysis_folder import analysis_folder
from tests.fake_resolve import FakeItem, FakePool, FakeProject, FakeResolve, FakeTimeline


def _import_media(pool, paths):
    made = []
    for path in paths:
        clip = next((each for each in live.CLIPS if each.name == Path(path).stem),
                    live.Media(Path(path).stem, "24", 24.0, None))
        item = pool.current.add_clip(Path(path).name, path, frames=round(clip.fps * live.SECONDS), audio=clip.audio)
        item.properties["FPS"] = str(clip.fps)
        made.append(item)
    return made


def _export(timeline, path, kind, subtype=None):
    """Like the real exports in what the checks look at; a list of the cuts for the import below."""
    cuts = [[Path(item.clip.properties["File Path"]).stem, item.start - timeline.start, item.duration, item.left]
            for item in timeline.tracks["video"][0].items]
    note, suffix = json.dumps({"name": timeline.name, "cuts": cuts}), Path(path).suffix
    if suffix == ".drt":
        _export_drt(timeline, path)
        return True
    text = {".otio": json.dumps({"OTIO_SCHEMA": "Timeline.1", "note": note}), ".edl": f"TITLE: cut\n{note}",
            ".fcpxml": f"<fcpxml/><!--{note}-->"}.get(suffix, f"<xmeml/><!--{note}-->")
    Path(path).write_text(text, encoding="utf-8")
    return True


def _db_id(item):
    """Resolve's DbIds are uuids; the file gives each item one made from its id."""
    import uuid

    return str(uuid.uuid5(uuid.NAMESPACE_URL, str(item.uid)))


def _link_blob(item):
    """A plain version-2 FieldsBlob naming each linked item's DbId (UTF-16), as Resolve records a link."""
    data = b"".join(b"\x0a\x48" + _db_id(other).encode("utf-16-be") for other in item.linked) + b"\x20\x01"
    return (b"\0\0\0\x02" + (len(data) + 1).to_bytes(4, "big") + b"\x80" + data).hex()


def _export_drt(timeline, path):
    """A native timeline file in the shape drt_clip_edit reads: every video and audio clip, each in
    its own <Element>, with its absolute start, length, in-point (a blank <In/> at the first
    frame), media and links."""
    tracks = []
    for kind, tag, code in (("video", "Sm2TiVideoClip", 0), ("audio", "Sm2TiAudioClip", 1)):
        for index, track in enumerate(timeline.tracks.get(kind, []), 1):
            clips = "".join(
                f'<Element><{tag} DbId="{_db_id(item)}"><FieldsBlob>{_link_blob(item)}</FieldsBlob>'
                f"<Name>{item.name}</Name><Start>{item.start}</Start>"
                f"<Duration>{item.duration}</Duration>{'<In/>' if not item.left else f'<In>{item.left}</In>'}"
                f"<MediaRef>{item.clip.uid if item.clip else ''}</MediaRef>"
                f"<MediaTimemapBA>{_speed_map.normal(item.clip.frames if item.clip else 1)}</MediaTimemapBA>"
                f"<Grade>{json.dumps([item.version, item.versions], default=str).encode().hex()}</Grade></{tag}>"
                "</Element>"
                for item in track.items)
            tracks.append(f'<Sm2TiTrack DbId="{kind}{index}"><Type>{code}</Type><Sequence>S</Sequence>'
                          f"<Items>{clips}</Items></Sm2TiTrack>")
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("project.xml", "<project/>")
        archive.writestr("MediaPool/Master/MpFolder.xml", f'<Sm2Timeline DbId="T"><Name>{timeline.name}</Name>'
                         '<Sequence><Sm2Sequence DbId="S"/></Sequence></Sm2Timeline>')
        archive.writestr("SeqContainer/c.xml", f"<SeqContainer>{''.join(tracks)}</SeqContainer>")


def _import_drt(pool, path):
    """Resolve names an imported DRT after its file; items are linked as the file's link records say."""
    import re

    from src.utils.drt_clip_edit import _blob_refs, _clips, _main_sequence, _transitions

    timeline = pool.CreateEmptyTimeline(Path(path).stem)
    clips = {clip.uid: clip for clip in pool.root.clips}
    with zipfile.ZipFile(path) as archive:
        xml = archive.read("SeqContainer/c.xml").decode()
        rows, dissolves = _clips(xml, _main_sequence(archive)), _transitions(xml, _main_sequence(archive))
    made = {}
    for row in rows:
        made[row["id"]] = timeline.add_item(row["name"], int(row["start"]), int(row["duration"].split("|")[0]),
                                            kind=row["kind"], track=row["track"], clip=clips.get(row["media_ref"]),
                                            left=int((row["in"] or "0").split("|")[0]))
        if not row["maps"][0].startswith("02"):
            item, long = made[row["id"]], int(row["duration"])
            item.shows = lambda n, at=_speed_map.plays(row["maps"][0], row["in"]): int(at(n) + 1e-6)
            item.GetSourceStartFrame = lambda item=item: item.shows(0)
            item.GetSourceEndFrame = lambda item=item, long=long: item.shows(long)
    # DRT is the exchange that keeps the grade and its versions (measured on 19.1.3.7).
    with zipfile.ZipFile(path) as archive:
        grades = re.findall(r"<Grade>([0-9a-f]*)</Grade>", archive.read("SeqContainer/c.xml").decode())
    for item, grade in zip([i for kind in ("video", "audio") for track in timeline.tracks.get(kind, [])
                            for i in track.items], grades):
        item.version, item.versions = json.loads(bytes.fromhex(grade))
    for row in rows:
        begin, end = row["clip_span"]
        made[row["id"]].linked = [made[one] for one in _blob_refs(xml[begin:end], list(made), row["name"])
                                  if one != row["id"]]
    for row in dissolves:  # Resolve lists a transition among the track's items, with no media
        timeline.add_item(row["type"], int(row["start"]), int(row["duration"]), kind=row["kind"], track=row["track"])
    return timeline


def _import_timeline(pool, path, options=None):
    """Brings in what the scripted writers below wrote, or the note of `_export`."""
    if path.endswith(".drt"):
        return _import_drt(pool, path)
    else:
        text = Path(path).read_text(encoding="utf-8")
        note = json.loads(text[text.index("{"):text.rindex("}") + 1])
        note["name"] = options["timelineName"]
    timeline = pool.CreateEmptyTimeline(note["name"])
    for stem, offset, long, left in note["cuts"]:
        clip = next(each for each in pool.root.clips if Path(each.properties["File Path"]).stem == stem)
        timeline.add_item(stem, timeline.start + offset, long, clip=clip, left=left)
    return timeline


def _author(plan, path, *, target, name, fps):
    origin = 86400 if target == "edl" else 0
    Path(path).write_text(json.dumps({"cuts": [[Path(row["path"]).stem, row["record_frame"], row["duration_frames"],
                                                row["start_frame"] - origin] for row in plan]}), encoding="utf-8")


def _sanitize(path, **_options):
    return {"output_path": path}


def _set_property(item, key, value):
    item.properties[key] = value
    return True


def _export_project(manager, name, path, with_stills):
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("project.xml", "<project/>")
    return True


def _make_smart_bin(resolve, bins, name, contains):
    """The dialog: on the Media page only, and it keeps no name with a slash."""
    got = {"created": False, "error": None, "dialog_open": False, "may_exist": False}
    if resolve.page != "media":
        return {**got, "error": "the New Smart Bin dialog did not open."}
    if "/" in name:
        return {**got, "error": "the dialog did not take the name or the text as given, so it was cancelled."}
    bins.append({"id": str(len(bins)), "name": name, "file_name_contains": contains})
    return {**got, "created": True}


class _Dialogs:
    """Resolve's window: a menu item opens a dialog, and the script cancels the one it names."""

    def __init__(self):
        self.open, self.front = [], False

    def put_in_front(self, resolve_too):
        self.front = resolve_too
        return True

    def open_dialog(self, menu, item, typed=None):
        self.open = [{"New Smart Bin": "Smart Bin", "New Timeline": "New Timeline Properties"}.get(item, item)]
        return list(self.open)

    def read(self):
        return {"status": "ok", "windows": 1 + len(self.open), "dialogs": [{"title": t} for t in self.open]}

    def osascript(self, script, pid, title, other):
        answer = "in_front" if self.front else "none" if not self.open else "other" if self.open != [title] else "clicked"
        if answer == "clicked":
            self.open = []
        return subprocess.CompletedProcess([], 0, answer + "\n", "")


def _luma_at(timeline, frame):
    """What the stand-in draws at a frame: 40 for a graded clip, 120 for a plain one, mixed in a dissolve."""
    def of(item):
        return 40.0 if any(node.get("cdl") for node in item.nodes) else 120.0

    items = timeline.tracks["video"][0].items
    clips = [item for item in items if item.clip]
    for mix in (item for item in items if not item.clip and item.start <= frame < item.start + item.duration):
        out = max((c for c in clips if c.start < mix.start), key=lambda c: c.start)
        into = min((c for c in clips if c.start > mix.start), key=lambda c: c.start)
        share = (frame - mix.start) / mix.duration
        return of(out) * (1 - share) + of(into) * share
    return next((of(c) for c in clips if c.start <= frame < c.start + c.duration), 0.0)


def _source_frame_at(timeline, frame):
    """The source frame the stand-in draws: a retimed clip has `shows`, any other plays one for one."""
    for item in timeline.tracks["video"][0].items:
        if item.clip and item.start <= frame < item.start + item.duration:
            offset = frame - item.start
            return item.shows(offset) if "shows" in item.__dict__ else item.left + offset
    return 0


def _small_frames(path):
    """Pictures that say which frame they are: the generated clip's, or the one still's."""
    if str(path).endswith(".mov"):
        return [bytes([n]) for n in range(96)]
    return [bytes([int(Path(path).read_bytes()[6:].split(b";")[1])])]


def _make_chirp(folder):
    (folder / "chirp.mov").write_bytes(b"clip")
    return folder / "chirp.mov"


def _heard_frames(r, _folder, offsets):
    """The source frame in the middle of the 50 ms; a freeze is silent."""
    timeline, found = r.project.GetCurrentTimeline(), []
    for frame in (timeline.start + offset for offset in offsets):
        item = next(i for i in timeline.tracks["audio"][0].items if i.start <= frame < i.start + i.duration)
        at, step = item.__dict__.get("shows", lambda n, item=item: item.left + n), frame - item.start
        found.append(None if at(0) == at(item.duration - 1) else at(step) + 0.5)
    return found


def _still(project, path):
    timeline = project.current
    fps = frame_math.parse_frame_rate(timeline.GetSetting("timelineFrameRate"))
    frame = frame_math.timecode_to_frames(timeline.GetCurrentTimecode(), fps)
    Path(path).write_bytes(b"\x89PNG\r\n" + f"{_luma_at(timeline, frame)};{_source_frame_at(timeline, frame)}".encode())
    return True


def _flags(item):
    return list(item.__dict__.setdefault("flags", []))


def _add_flag(item, color):
    item.__dict__.setdefault("flags", []).append(color)
    return True


def _clear_flags(item, color):
    item.__dict__["flags"] = []
    return True


def _set_cache(graph, index, mode):
    graph.owner.nodes[index - 1]["cache"] = mode
    return True


def _export_lut(item, kind, path):
    """The grade as a file: the same nodes write the same text."""
    grade = json.dumps(item.nodes, sort_keys=True, default=str)
    rows = "\n".join(f"{ord(char) / 255:.6f} 0.000000 0.000000" for char in grade)
    # The title differs per item here, so a fingerprint that read it would tell two same grades apart.
    Path(path).write_text(f'TITLE "{item.uid}"\nLUT_3D_SIZE 33\n{rows}\n', encoding="utf-8")
    return True


#: What the shared stand-in does not model and the round asks for.
class EditHistory:
    """Resolve's undo list as Edit > History shows it (newest first, the current step checked),
    fed by the two edits the round's undo checks make, and undone by a click on Edit > Undo."""

    def __init__(self):
        self.steps = []  # (name, inverse), oldest first, all done

    def record(self, name, inverse):
        self.steps.append((name, inverse))

    def menu(self):
        lines = [f"{name}\t{'✓' if i == 0 else 'missing value'}"
                 for i, (name, _) in enumerate(reversed(self.steps))]
        lines.append(f"Original\t{'✓' if not self.steps else ''}")
        return "\n".join(lines + ["missing value\t", "Open History Window\t"]) + "\n"

    def __call__(self, script, *args):
        from src.utils import resolve_edit_history as h
        out = ""
        if script is h._READ:
            out = self.menu()
        elif script is h._UNDO:
            current = self.steps[-1][0] if self.steps else "Original"
            if current != args[1]:
                out = f"moved\t{current}"
            else:
                self.steps.pop()[1]()
                out = "clicked"
        return subprocess.CompletedProcess([], 0, out, "")


HISTORY = EditHistory()
_set_color, _append = FakeItem.SetClipColor, FakePool.AppendToTimeline


def _recorded_color(item, color):
    old = item.GetClipColor()
    done = _set_color(item, color)
    if done:
        HISTORY.record("Change Clip Color", lambda: setattr(item, "color", old))
    return done


def _recorded_append(pool, *clips):
    timeline = pool.project.current
    made = _append(pool, *clips)
    if made:
        HISTORY.record("Append film24.mov", lambda: timeline.DeleteClips(made))
    return made


MODELLED = (
    (FakeItem, "SetClipColor", _recorded_color), (FakePool, "AppendToTimeline", _recorded_append),
    (FakeItem, "ExportLUT", _export_lut),
    (FakePool, "SetSelectedClip", lambda pool, clip: True),
    (fake_resolve.FakeClip, "GetMediaId", lambda clip: clip.uid),
    (FakePool, "ImportMedia", _import_media), (FakePool, "ImportTimelineFromFile", _import_timeline),
    (FakeTimeline, "Export", _export), (FakeItem, "SetProperty", _set_property),
    (fake_resolve.FakeManager, "ExportProject", _export_project), (FakeProject, "ExportCurrentFrameAsStill", _still),
    (FakeItem, "GetFlagList", _flags), (FakeItem, "AddFlag", _add_flag), (FakeItem, "ClearFlags", _clear_flags),
    (fake_resolve.FakeGraph, "SetNodeCacheMode", _set_cache),
    (fake_resolve.FakeGraph, "GetNodeCacheMode", lambda graph, index: graph.owner.nodes[index - 1].get("cache", -1)),
)


class Gone(Exception):
    code = "stale_handle"


class OtherConnection:
    """The isolated connection: the same Resolve, until it is closed."""

    def __init__(self, resolve):
        self._resolve, self._open = resolve, True

    def __getattr__(self, name):
        if not self._open:
            raise Gone()
        return getattr(self._resolve, name)


class LiveRoundTest(unittest.TestCase):

    def setUp(self):
        self.resolve = resolve = FakeResolve("Feature", "Reel 1", page="color")
        dialogs = _Dialogs()
        smart_bins = []  # of the round's project: [{id, name, file_name_contains}]
        item = resolve.timeline.add_item("shot", 86400, 500)
        item.markers[3] = {"color": "Red", "duration": 1, "note": "", "name": "keep", "customData": ""}
        resolve.timeline.markers[10] = {"color": "Red", "duration": 1, "note": "", "name": "keep", "customData": ""}
        resolve.project.add_timeline("Reel 2")
        resolve.project.current = resolve.project.timelines[1]
        resolve.timeline.playhead = 86500
        self.user = resolve.project
        self.before = self.picture()

        root = self.enterContext(analysis_folder()) if hasattr(self, "enterContext") else self._enter(analysis_folder())
        self.out = Path(root) / "round.jsonl"
        self.connections = []
        commands = mock.Mock(name="subprocess")
        self.addCleanup(self.assert_no_command_ran, commands)
        for patch in (
            mock.patch.object(live, "subprocess", commands),
            *(mock.patch.object(cls, name, function, create=True) for cls, name, function in MODELLED),
            mock.patch.dict(os.environ),
            mock.patch.object(server, "get_resolve", return_value=resolve),
            mock.patch.object(server, "sanitize_timeline_xml", side_effect=_sanitize),
            mock.patch.object(live, "connect", side_effect=lambda: (server, resolve, None)),
            mock.patch.object(live, "make_media", side_effect=self.make_media),
            mock.patch.object(live, "mean_luma", lambda path: float(Path(path).read_bytes()[6:].split(b";")[0])),
            mock.patch.object(live, "small_frames", _small_frames),
            mock.patch.object(live, "make_chirp", _make_chirp),
            mock.patch.object(live, "heard_frames", _heard_frames),
            mock.patch.object(offline_fallback, "capabilities", return_value={"available": True}),
            mock.patch.object(offline_fallback, "author", side_effect=_author),
            mock.patch.object(resolve_isolated, "connect", side_effect=self.isolated),
            mock.patch.object(resolve_isolated, "close", side_effect=self.end_isolated),
            # One Resolve, in front: nothing reaches the real one through osascript.
            mock.patch.object(resolve_runtime, "running_pids", return_value={4242}),
            mock.patch.object(resolve_focus, "_osascript",
                              return_value=subprocess.CompletedProcess([], 0, "sent\n", "")),
            mock.patch.object(resolve_edit_history, "_osascript", HISTORY),
            mock.patch.object(resolve_smart_bin, "create", functools.partial(_make_smart_bin, resolve, smart_bins)),
            mock.patch.object(live, "open_dialog", dialogs.open_dialog),
            mock.patch.object(live, "put_in_front", dialogs.put_in_front),
            mock.patch.object(resolve_ui_state, "read", dialogs.read),
            mock.patch.object(resolve_dialog_close, "_osascript", dialogs.osascript),
            mock.patch.object(resolve_smart_bin, "in_project_file", lambda path: list(smart_bins)),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(self.let_late_calls_end)

    def assert_no_command_ran(self, commands):
        """Whatever the round asks of the desktop goes through a helper the setup replaces (issue #486)."""
        self.assertEqual([call.args[0] for call in commands.run.call_args_list], [],
                         "the offline round ran a real command")

    def let_late_calls_end(self):
        """A thread that was given up still uses the stand-in and the databases once its call is let go."""
        for thread in threading.enumerate():
            if thread.name == "live-round":
                thread.join(10)
                self.assertFalse(thread.is_alive(), "a late call did not end")

    def _enter(self, manager):
        value = manager.__enter__()
        self.addCleanup(manager.__exit__, None, None, None)
        return value

    def make_media(self, folder):
        self.folder = folder
        paths = {clip.name: folder / f"{clip.name}.mov" for clip in live.CLIPS}
        for path in paths.values():
            path.write_bytes(b"clip")
        return paths

    def isolated(self):
        if not self.connections or not self.connections[-1]._open:
            self.connections.append(OtherConnection(self.resolve))
        return self.connections[-1]

    def end_isolated(self):
        for connection in self.connections:
            connection._open = False

    def picture(self):
        """Everything of the user's that must be the same afterwards."""
        project = self.user
        return {
            "project": self.resolve.manager.open.uid, "page": self.resolve.page, "current": project.current.uid,
            "playheads": [timeline.playhead for timeline in project.timelines], "settings": dict(project.settings),
            "timelines": [(timeline.uid, timeline.name, dict(timeline.markers), dict(timeline.settings),
                           [(kind, index, item.uid, item.start, item.duration, dict(item.markers), dict(item.properties))
                            for kind, index, track in timeline.each_track() for item in track.items])
                          for timeline in project.timelines],
            "bin": [clip.uid for clip in project.root.clips],
        }

    def run_round(self, *arguments):
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            code = live.main(["--run", "--results", str(self.out), *arguments])
        self.said = said.getvalue()
        lines = self.out.read_text(encoding="utf-8").splitlines() if self.out.exists() else []
        self.rows = {row["name"]: row for row in map(json.loads, lines)}
        return code

    def failed(self):
        return {name: row for name, row in self.rows.items() if row["result"] == live.FAIL}

    def assert_put_back(self, *, call_was_out=False):
        self.assertEqual(self.picture(), self.before)
        self.assertEqual(list(self.resolve.manager.projects), ["Feature"], "the disposable project is still there")
        self.assertEqual(self.resolve.lost, [])
        if call_was_out and os.name == "nt":
            # The call may still use a database in it, and Windows does not delete an open file.
            self.assertIn("LEFT BEHIND: the folder", self.said)
        else:
            self.assertFalse(self.folder.exists(), "the temporary folder is still there")

    def test_the_whole_round_passes_and_leaves_the_open_project_as_it_was(self):
        code = self.run_round()
        self.assertEqual(self.failed(), {})
        self.assertEqual(code, live.OK, self.said)
        for name in live.SECTIONS:
            self.assertTrue(any(row.startswith(f"{name}: ") for row in self.rows), f"{name} checked nothing")
        self.assertFalse([name for name in self.rows if name.startswith("restart")])
        for row in self.rows.values():
            self.assertEqual(set(row), {"name", "expected", "got", "result", "why", "seconds"})
        self.assert_put_back()
        for call in ("Graph.GetToolsInNode", "TimelineItem.CreateMagicMask", "Resolve.Quit", "Graph.ApplyGradeFromDRX"):
            self.assertEqual(self.resolve.calls[call], 0, call)

    def test_a_drop_frame_project_runs_and_skips_what_is_written_at_24(self):
        code = self.run_round("--only", "append,marks,imports", "--project-rate", live.DROP_RATE)
        self.assertEqual(self.failed(), {})
        self.assertEqual(code, live.OK)
        self.assertEqual(self.rows["imports: the rest"]["result"], live.SKIPPED)
        self.assert_put_back()

    def test_a_rate_this_build_cannot_make_is_skipped_and_says_how_to_get_it(self):
        self.resolve.accept_only("Timeline.SetSetting")
        self.assertEqual(self.run_round("--only", "marks"), live.OK)
        row = self.rows[f"marks: on {live.DROP_RATE}: the rest"]
        self.assertEqual(row["result"], live.SKIPPED)
        self.assertIn("--project-rate", row["why"])
        self.assert_put_back()

    def test_a_failed_check_is_recorded_and_the_rest_still_runs(self):
        self.resolve.accept_only("Timeline.SetTrackName")  # says True and does nothing
        code = self.run_round("--only", "setters,metadata")
        self.assertEqual(code, live.FAILED)
        self.assertEqual(list(self.failed()), ["setters: track name"])
        self.assertEqual(self.rows["setters: track name"]["got"]["tool"], "WRITE_NOT_APPLIED")
        self.assertEqual(self.rows["setters: timeline name"]["result"], live.PASS)
        self.assertFalse([name for name in self.rows if name.startswith("append")])
        self.assert_put_back()

    def test_a_write_that_worked_and_is_reported_as_not_applied_is_a_false_alarm(self):
        with mock.patch.object(server, "_write", return_value={
                "success": False, "error": {"code": "WRITE_NOT_APPLIED", "message": "no"}}) as write:
            def wrote_it(obj, method, *args):
                getattr(obj, method)(*args)
                return mock.DEFAULT
            write.side_effect = wrote_it
            self.run_round("--only", "setters")
        self.assertIn("false alarm", self.rows["setters: track name"]["why"])
        self.assert_put_back()

    def test_a_section_that_breaks_off_does_not_take_the_next_one_with_it(self):
        self.resolve.answer("MediaPool.CreateEmptyTimeline", None, times=2)
        code = self.run_round("--only", "exports,marks")
        self.assertEqual(code, live.FAILED)
        self.assertIn("exports: the rest", self.failed())
        self.assertEqual(self.rows[f"marks: the playhead to ten minutes at {live.DROP_RATE}"]["result"], live.PASS)
        self.assert_put_back()

    def test_a_call_that_does_not_return_ends_the_round_and_is_not_sent_again(self):
        name = "copy_delete: one clip deleted"
        parked = self.resolve.park("Timeline.GetTrackName")
        self.addCleanup(parked.release)
        with mock.patch.dict(live.LIMIT_OF, {"setters: track name": 1.0}), \
                mock.patch.object(timeline_brain_db, "close_all") as close_all:
            code = self.run_round("--only", "setters,copy_delete")
        close_all.assert_not_called()  # the late call may still be using one
        self.assertEqual(code, live.STOPPED)
        self.assertEqual(self.resolve.calls["Timeline.GetTrackName"], 1)
        self.assertIn("did not return within 1 s", self.rows["setters: track name"]["why"])
        self.assertEqual(self.rows["setters: item Pan"]["result"], live.PASS, "the lines before it are kept")
        self.assertNotIn("setters: timeline name", self.rows)
        self.assertNotIn(name, self.rows)
        self.assertEqual(self.rows["put back: the project is as it was"]["result"], live.PASS)
        self.assert_put_back(call_was_out=True)
        # The call comes back after all, when its project is long deleted.
        lines = self.out.read_text(encoding="utf-8")
        parked.release()
        self.let_late_calls_end()
        self.assertEqual(self.resolve.calls["Timeline.GetTrackName"], 1)
        self.assertEqual(self.resolve.calls["Timeline.SetTrackName"], 0, "the tool went on to its write")
        self.assertEqual(self.out.read_text(encoding="utf-8"), lines)
        self.assert_put_back(call_was_out=True)
        timeline_brain_db.close_all()
        shutil.rmtree(self.folder, ignore_errors=True)

    def test_a_resolve_that_stays_stuck_is_not_asked_for_more(self):
        parks = [self.resolve.park("Timeline.GetTrackName")]
        real = live.put_back

        def stuck(r, before):
            parks.append(self.resolve.park("Resolve.GetVersionString"))
            real(r, before)

        with mock.patch.dict(live.LIMIT_OF, {"setters: track name": 1.0, "put back: Resolve answers": 1.0}), \
                mock.patch.object(live, "put_back", stuck):
            code = self.run_round("--only", "setters")
        try:
            self.assertEqual(code, live.STOPPED)
            self.assertIn("LEFT BEHIND: the project _mcp_round", self.said)
            self.assertEqual(self.resolve.calls["ProjectManager.CloseProject"], 0)
        finally:
            for parked in parks:
                parked.release()

    def test_it_stops_when_the_user_opens_another_project(self):
        other = self.resolve.add_project("Another")
        self.resolve.swap_between("Timeline.SetTrackName", "Timeline.GetTrackName", project=other)
        code = self.run_round("--only", "setters")
        self.assertEqual(code, live.STOPPED)
        self.assertIs(self.resolve.manager.open, other, "the project the user opened stays open")
        self.assertEqual(sorted(self.resolve.manager.projects), ["Another", "Feature"])
        self.assertEqual(other.timelines, [])

    def test_what_it_refuses(self):
        def rendering():
            self.user.rendering = True

        def playing():
            timeline = self.user.current
            self.resolve.answer("Timeline.GetCurrentTimecode", "01:00:00:01", times=1)
            self.resolve.answer("Timeline.GetCurrentTimecode", "01:00:00:05", times=1)
            return timeline

        for name, begin, why in (
            ("rendering", rendering, "render"), ("playing", playing, "playback"),
            ("unreadable", lambda: self.resolve.answer("Timeline.GetCurrentTimecode", None), "playhead"),
            ("not saved", lambda: self.resolve.answer("ProjectManager.SaveProject", False), "could not be saved"),
            ("untitled", lambda: setattr(self.user, "name", fake_resolve.UNTITLED), "never been saved"),
        ):
            with self.subTest(name):
                begin()
                code = self.run_round()
                self.assertEqual(code, live.REFUSED, self.said)
                self.assertIn(why, self.said)
                self.assertEqual(self.resolve.calls["ProjectManager.CreateProject"], 0)
                self.assertIs(self.resolve.manager.open, self.user)
            self.resolve.answers.clear()
            self.user.rendering, self.user.name = False, "Feature"

    def test_without_run_it_does_not_even_connect(self):
        for arguments, code in (([], live.REFUSED), (["--list"], live.OK)):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(live.main(arguments), code)
        self.assertEqual(sum(self.resolve.calls.values()), 0)
        live.connect.assert_not_called()

    def test_a_restart_has_to_be_asked_for_by_name(self):
        self.assertNotIn("restart", live.SECTIONS)
        self.assertNotIn("restart", live.arguments(["--run"]).sections)
        self.assertEqual(live.arguments(["--run", "--only", "restart"]).sections, ["restart"])
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            live.arguments(["--only", "no_such_section"])


    def test_a_restart_runs_after_the_project_is_back_and_opens_it_again(self):
        seen = []

        def quit_it(resolve, **_options):
            seen.append(self.picture())
            self.assertTrue(resolve.Quit())
            self.assertIsNone(resolve.manager.open)
            return {"success": True, "exited": True}

        with mock.patch.object(server.app_control, "quit_resolve_app", side_effect=quit_it), \
                mock.patch.object(server._resolve_runtime, "describe", return_value={}), \
                mock.patch.object(server, "_launch_resolve"):
            code = self.run_round("--only", "restart")
        self.assertEqual(self.failed(), {})
        self.assertEqual(code, live.OK, self.said)
        self.assertEqual(seen, [self.before])
        self.assertEqual(self.resolve.calls["Resolve.Quit"], 1)
        self.assert_put_back()


class PartsTest(unittest.TestCase):

    def test_a_result_is_on_the_disk_before_the_next_check(self):
        with tempfile.TemporaryDirectory() as folder, contextlib.redirect_stdout(io.StringIO()):
            results = live.Results(Path(folder) / "round.jsonl")
            try:
                results.add("one", 1, object(), live.PASS, "", 0.1)
                self.assertEqual(json.loads(results.path.read_text(encoding="utf-8"))["name"], "one")
            finally:
                results.close()

    def test_nothing_is_not_taken_for_what_was_expected(self):
        for expected, got in (({}, {"video": {}}), ({"in": 1}, None), ([], None), (0, None), ("ok", "no")):
            self.assertFalse(live.matches(expected, got), (expected, got))
        for expected, got in (({"in": 1}, {"in": 1.0, "out": 4}), (True, "1"), (24.0, "24"), ([], [])):
            self.assertTrue(live.matches(expected, got), (expected, got))

    def test_the_connection_never_starts_resolve(self):
        with mock.patch.object(server, "_launch_resolve") as launch, \
                mock.patch.object(server, "_try_connect", return_value=None):
            _, resolve, launcher = live.connect()
            self.assertIsNone(resolve)
            self.assertIs(launcher, launch)
            with self.assertRaises(RuntimeError):
                server._launch_resolve()
        launch.assert_not_called()

    def test_the_labels_around_a_dropped_one(self):
        # The two sides of a minute that `marks` asks for, on the clock that skips labels.
        self.assertEqual(frame_math.timecode_to_frames("00:01:00:02", 29.97, drop_frame=True), 1800)
        self.assertEqual(frame_math.frames_to_timecode(1799, 29.97, drop_frame=True), "00:00:59;29")


if __name__ == "__main__":
    unittest.main()
