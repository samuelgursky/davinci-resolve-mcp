"""Live check of `timeline rebuild_offline` (issue #447).

Run with:  venv/bin/python tests/live_offline_rebuild_validation.py

Works in a throwaway project with generated media. A timeline is dressed and rendered, two
clips get a new Start TC, which takes their items offline, and the timeline is rebuilt. The
rebuilt timeline is rendered too, and every frame is compared with the first render.
"""

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.utils.disposable_project import DisposableProject, make_disposable_dir, remove_disposable_dir

FAILED = []


def check(label, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}" + (f": {detail}" if detail != "" else ""))
    if not ok:
        FAILED.append(label)


def make_media(folder):
    jobs = []
    for name, rate, tone in (("A", 24, 440), ("B", 24, 550), ("C", 25, 660)):
        path = folder / f"{name}.mov"
        jobs.append(subprocess.Popen([
            "ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"testsrc2=size=320x180:rate={rate}:duration=12",
            "-f", "lavfi", "-i", f"sine=frequency={tone}:duration=12:sample_rate=48000", "-c:v", "prores_ks",
            "-profile:v", "2", "-c:a", "pcm_s16le", "-timecode", "01:00:00:00", str(path)]))
    if any(job.wait() for job in jobs):
        raise RuntimeError("ffmpeg could not make the test media")


def render(project, timeline, folder, name):
    project.SetCurrentTimeline(timeline)
    project.SetCurrentRenderFormatAndCodec("mov", "ProRes422HQ")
    project.SetRenderSettings({"SelectAllFrames": True, "TargetDir": str(folder), "CustomName": name})
    job = project.AddRenderJob()
    project.StartRendering([job], False)
    end = time.time() + 60
    while project.IsRenderingInProgress() and time.time() < end:
        time.sleep(0.3)
    status = project.GetRenderJobStatus(job)
    project.DeleteRenderJob(job)
    found = sorted(folder.glob(f"{name}*.mov"))
    if not found:
        raise RuntimeError(f"render of {name} left no file: {status}")
    return found[0]


def worst_psnr(first, second):
    out = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(first), "-i", str(second), "-lavfi",
                          "[0:v][1:v]psnr=stats_file=-", "-f", "null", "-"], capture_output=True, text=True).stdout
    values = [float(v) for v in re.findall(r"psnr_avg:(\S+)", out)]
    print("  frames below 55 dB:", [n for n, v in enumerate(values) if v < 55][:20])
    return len(values), min(values) if values else 0.0


def items(timeline, kind="video", track=1):
    return timeline.GetItemListInTrack(kind, track) or []


def main():
    from src import server
    from src.server import _resolve_safe_dir, get_resolve

    resolve = get_resolve()
    if not resolve:
        print("No Resolve connection")
        return 1
    page = resolve.GetCurrentPage()
    print(f"Resolve {resolve.GetVersionString()}")
    folder = make_disposable_dir(Path(_resolve_safe_dir("/tmp")) / f"mcp_offline_rebuild_{os.getpid()}")
    try:
        make_media(folder)
        with DisposableProject(resolve, "_mcp_offline_rebuild") as scratch:
            run(server, resolve, scratch, folder)
    finally:
        remove_disposable_dir(folder)
        resolve.OpenPage(page)
    print(f"\n{len(FAILED)} failed" if FAILED else "\nAll checks passed")
    return 1 if FAILED else 0


def run(server, resolve, scratch, folder):
    project = scratch.project
    for key, value in (("timelineFrameRate", "24"), ("timelineResolutionWidth", "320"),
                       ("timelineResolutionHeight", "180")):
        project.SetSetting(key, value)
    pool = project.GetMediaPool()
    clips = {clip.GetName()[0]: clip for clip in pool.ImportMedia([str(folder / f"{n}.mov") for n in "ABC"])}
    cut = pool.CreateEmptyTimeline("cut")
    project.SetCurrentTimeline(cut)
    resolve.OpenPage("edit")
    start = cut.GetStartFrame()

    def add(clip, first, last, at, **extra):
        return pool.AppendToTimeline([{"mediaPoolItem": clips[clip], "startFrame": first, "endFrame": last,
                                       "recordFrame": start + at, **extra}])

    add("B", 0, 24, 0)
    add("A", 48, 96, 24)
    add("A", 120, 168, 72, mediaType=1, trackIndex=1)
    add("C", 51, 101, 120)
    online, graded = items(cut)[0], items(cut)[1]
    for item in (online, graded):  # a comp with a tool in it, on a clip that stays online and on one that does not
        comp = item.AddFusionComp()
        tool = comp.AddTool("BrightnessContrast", 1, 1)
        tool.SetInput("Gain", 0.6)
        tool.FindMainInput(1).ConnectTo(comp.FindToolByID("MediaIn").FindMainOutput(1))
        comp.FindToolByID("MediaOut").FindMainInput(1).ConnectTo(tool.FindMainOutput(1))
    resolve.OpenPage("color")
    time.sleep(0.7)
    graded.SetCDL({"NodeIndex": "1", "Slope": "0.6 0.8 1.1", "Offset": "0.02 0 0", "Power": "1 1 1", "Saturation": "0.7"})
    resolve.OpenPage("edit")
    time.sleep(0.3)
    graded.SetProperty("ZoomX", 1.5)
    graded.AddMarker(5, "Red", "marker", "note", 1)
    graded.SetClipColor("Orange")
    cut.SetCurrentTimecode("01:00:12:00")
    cut.InsertTitleIntoTimeline("Text")
    cut.InsertFusionTitleIntoTimeline("Text+")
    cut.SetTrackLock("audio", 1, True)
    before = render(project, cut, folder, "before")
    resolve.OpenPage("edit")
    project.SetCurrentTimeline(cut)

    plain = cut.DuplicateTimeline("plain duplicate")
    print("  plain DuplicateTimeline, Fusion comps on the online clip:",
          online.GetFusionCompCount(), "->", items(plain)[0].GetFusionCompCount())
    project.SetCurrentTimeline(cut)

    for name in "AC":
        clips[name].SetClipProperty("Start TC", "10:00:00:00")
    check("the new Start TC took the clips offline", [bool(i.GetMediaPoolItem()) for i in items(cut)[:4]]
          == [True, False, False, False])

    planned = server.timeline("rebuild_offline", {"dry_run": True})
    row = planned["timelines"][0]
    check("the dry run warns that the 25 fps clip may be a frame out",
          [bool(r.get("note")) for r in row["replace"]] == [False, False, True, False, True])
    check("dry run plans every offline item", row["status"] == "would_rebuild" and len(row["replace"]) == 5, row["status"])
    check("titles are not taken for offline clips", row["titles_and_generators"] == 2, row["titles_and_generators"])
    check("dry run made nothing", project.GetTimelineCount() == 2)

    began = time.time()
    done = server.timeline("rebuild_offline", {"old_start_tc": {"C.mov": "01:00:00:00"}})
    print(f"  rebuild took {time.time() - began:.1f} s")
    row = done["timelines"][0]
    check("rebuilt", done.get("success") is True and row["status"] == "rebuilt", json.dumps(done, default=str)[:2500])
    check("the original is current again", project.GetCurrentTimeline().GetUniqueId() == cut.GetUniqueId())
    check("the original was not changed", not any(i.GetMediaPoolItem() for i in items(cut)[1:4]))
    copies = [project.GetTimelineByIndex(i) for i in range(1, project.GetTimelineCount() + 1)]
    copy = next((t for t in copies if t.GetName() == "cut (rebuilt)"), None)
    if copy is None:
        return check("the rebuilt timeline exists", False, [t.GetName() for t in copies])
    made = items(copy)
    check("every clip has its media", all(i.GetMediaPoolItem() for i in made[:4]))
    check("grade, sizing, marker and colour", (made[1].GetProperty("ZoomX"), list(made[1].GetMarkers()),
          made[1].GetClipColor()) == (1.5, [5], "Orange"))
    check("Fusion comps", [i.GetFusionCompCount() for i in made[:2]] == [1, 1], [i.GetFusionCompCount() for i in made[:2]])
    check("picture and sound are linked as before", [len(i.GetLinkedItems() or []) for i in made[:4]] == [1, 1, 0, 1])
    check("the original's track is still locked", cut.GetIsTrackLocked("audio", 1) is True)
    project.SetCurrentTimeline(copy)  # a timeline that is not current answers False
    check("the locked track is locked again", copy.GetIsTrackLocked("audio", 1) is True)
    project.SetCurrentTimeline(cut)
    again = server.timeline("rebuild_offline", {"timelines": "all"})
    check("sent again, it makes nothing new", again["counts"] == {"exists": 1, "nothing_offline": 0} or
          again["counts"].get("exists") == 1, again["counts"])

    frames, worst = worst_psnr(before, render(project, copy, folder, "after"))
    check("every rendered frame matches the first render", frames > 200 and worst > 55, f"{frames} frames, worst {worst} dB")


if __name__ == "__main__":
    raise SystemExit(main())
