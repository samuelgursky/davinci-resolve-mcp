#!/usr/bin/env python3
"""Live validation that `drx merge` keeps the grade it appends to (issue #429).

Requires DaVinci Resolve Studio running with external scripting set to Local,
plus node and ffmpeg. Saves the open project and stops if that fails, then works
in a disposable project built from one synthetic clip. For each captured grade:

  1. applies the original .drx to the clip and renders one frame;
  2. applies the same grade after `merge` appended one EMPTY node: Resolve must
     report one more node and the rendered frame must not change;
  3. applies the grade after `merge` appended a saturation-0 node: the frame
     must lose its colour, which shows the new node is wired into the output.

The original frame must also differ from a neutral one-node grade, or step 2 would pass
on a grade that does nothing. The disposable project is deleted and the project
that was open is loaded again.

Run:
  env RESOLVE_SCRIPT_API=... RESOLVE_SCRIPT_LIB=... PYTHONPATH=.../Modules \\
    venv/bin/python tests/live_drx_merge_validation.py
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
FIXTURES = REPO / "resolve-advanced/test/fixtures"
#: Captured grades. Not every fixture is here on purpose: loading the unmodified
#: magic-mask2-click.drx onto a synthetic clip crashed Studio 19.1.3.7.
GRADES = ["curve-window.drx", "custom-curve-y.drx", "keyframed-grade.drx", "gradient-window.drx",  # two nodes each
          "blur-key-motionfx.drx", "colorslice-grid.drx", "hdr-zones-grid.drx",
          "hsl-curve-huehue.drx", "keyframe-track.drx", "linear-window-softness.drx", "log-wheels-grid.drx",
          "power-window-circle.drx", "qualifier-3d.drx"]
DRX_JS = """
import fs from 'node:fs';
const { drxTool } = await import(process.argv[1]);
console.log = () => {};
const [action, args, out] = process.argv.slice(2);
fs.writeFileSync(out, (await drxTool.handler({ action, args: JSON.parse(args) })).content);
"""


def _drx(action: str, args: dict, out: Path) -> None:
    tool = (REPO / "resolve-advanced/server/tools/drx.mjs").as_uri()
    subprocess.run(["node", "--input-type=module", "-e", DRX_JS, tool, action, json.dumps(args), str(out)],
                   check=True, stdin=subprocess.DEVNULL, cwd=REPO / "resolve-advanced", timeout=60)


def _merge(base: Path, out: Path, nodes) -> None:
    _drx("merge", {"baseContent": base.read_text(encoding="utf-8"), "newNodes": nodes}, out)


def main() -> int:
    sys.path.insert(0, str(REPO))
    from src.utils.mcp_import_stubs import install_mcp_stubs

    install_mcp_stubs(stdio_note="stdio_server is not used by this live harness")
    import numpy as np
    from PIL import Image

    import src.server as server

    resolve = server.get_resolve()
    if resolve is None:
        print("CANNOT RUN: no Resolve connection")
        return 2
    print("Resolve", resolve.GetVersionString())
    pm = resolve.GetProjectManager()
    start = pm.GetCurrentProject()
    start_name = start.GetName() if start else None
    if start and start.IsRenderingInProgress():
        print("CANNOT RUN: a render is in progress")
        return 2
    # A never-saved Untitled project cannot be saved or loaded again; leaving it is safe only when empty.
    if start and start_name == "Untitled Project":
        root = start.GetMediaPool().GetRootFolder()
        if start.GetTimelineCount() or root.GetClipList() or root.GetSubFolderList():
            print("CANNOT RUN: the open Untitled Project has content and was never saved")
            return 2
        start = start_name = None
    if start:
        saved = server.project_manager("save")
        if not saved.get("success"):
            print("CANNOT RUN: the open project did not save:", saved)
            return 2

    tmp = tempfile.TemporaryDirectory(prefix="drx_merge_")
    work = Path(tmp.name)
    media = work / "synthetic.mov"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=24:duration=2",
                    "-c:v", "prores_ks", "-pix_fmt", "yuv422p10le", str(media)],
                   check=True, stdin=subprocess.DEVNULL, timeout=120)

    name = f"_mcp_drx_merge_{int(time.time())}"
    proj = pm.CreateProject(name)
    if not proj:
        print("CANNOT RUN: CreateProject failed")
        return 2
    failures = []

    def check(label, ok, detail):
        if not ok:
            failures.append(label)
        print(("PASS " if ok else "FAIL ") + label + ": " + json.dumps(detail, default=str))

    try:
        mp = proj.GetMediaPool()
        clips = []
        for _ in range(10):  # a just-created project can refuse the first import
            clips = mp.ImportMedia([str(media)]) or []
            if clips:
                break
            time.sleep(1)
        tl = mp.CreateTimelineFromClips("Merge", clips) if clips else None
        if not tl:
            raise RuntimeError("could not build the disposable timeline")
        proj.SetCurrentTimeline(tl)
        item = tl.GetItemListInTrack("video", 1)[0]
        frame = int(tl.GetStartFrame()) + 12
        proj.SetCurrentRenderMode(1)
        codec = next(iter((proj.GetRenderCodecs("TIFF") or {}).values()))
        renders = iter(range(1, 1000))

        def render():
            folder = work / f"r{next(renders)}"
            folder.mkdir()
            if not proj.SetRenderSettings({"TargetDir": str(folder), "CustomName": "f", "MarkIn": frame, "MarkOut": frame,
                                           "SelectAllFrames": False, "ExportVideo": True, "ExportAudio": False}):
                raise RuntimeError("SetRenderSettings refused")
            if not proj.SetCurrentRenderFormatAndCodec("tif", codec):
                raise RuntimeError("render format refused")
            job = proj.AddRenderJob()
            # StartRendering can refuse just after a page switch or the previous render.
            if not job or not any(proj.StartRendering([job], False) or time.sleep(1) for _ in range(5)):
                raise RuntimeError("render did not start")
            deadline = time.time() + 60
            while proj.IsRenderingInProgress():
                if time.time() > deadline:
                    raise RuntimeError("render timed out")
                time.sleep(0.2)
            proj.DeleteRenderJob(job)
            files = [f for f in folder.rglob("*") if f.is_file()]
            if len(files) != 1:
                raise RuntimeError(f"expected one rendered frame, got {files}")
            return np.asarray(Image.open(files[0]).convert("RGB"), dtype=np.float32)

        def apply(path):
            resolve.OpenPage("color")  # grade calls return False off the Color page
            time.sleep(0.5)
            if not item.GetNodeGraph().ApplyGradeFromDRX(str(path), 0):
                raise RuntimeError(f"ApplyGradeFromDRX refused {path.name}")
            return item.GetNodeGraph().GetNumNodes(), render()

        # An applied one-node grade that does nothing, so only the grade itself can differ.
        neutral = work / "neutral.drx"
        _drx("generate", {"gradeParams": {}, "label": "NEUTRAL"}, neutral)
        _, ungraded = apply(neutral)
        chroma = lambda img: float((img.max(axis=2) - img.min(axis=2)).mean())
        diff = lambda a, b: {"mean": round(float(np.abs(a - b).mean()), 4), "max": float(np.abs(a - b).max())}

        for grade in GRADES:
            base = FIXTURES / grade
            empty, grey = work / f"empty_{grade}", work / f"grey_{grade}"
            _merge(base, empty, [{"label": "TRIM"}])
            _merge(base, grey, [{"label": "GREY", "params": {"space": "drx", "saturation": 0}}])
            try:
                n0, original = apply(base)
                n1, trimmed = apply(empty)
                n2, desaturated = apply(grey)
            except RuntimeError as exc:
                check(f"{grade}: applies and renders", False, str(exc))
                continue
            look = diff(original, ungraded)
            check(f"{grade}: the original grade changes the picture", look["mean"] > 0.2, look)
            same = diff(original, trimmed)
            check(f"{grade}: an empty appended node changes nothing", n1 == n0 + 1 and same["max"] <= 1,
                  {"nodes": [n0, n1], **same})
            check(f"{grade}: the appended node drives the output", n2 == n0 + 1 and chroma(desaturated) < 0.1 * chroma(original),
                  {"nodes": [n0, n2], "chroma": [round(chroma(original), 2), round(chroma(desaturated), 2)]})
    except Exception as exc:
        check("harness", False, f"{type(exc).__name__}: {exc}")
    finally:
        resolve.OpenPage("edit")
        pm.SaveProject()
        if start_name:  # DeleteProject refuses the current project
            loaded = pm.LoadProject(start_name)
            print("loaded again:", start_name, bool(loaded))
        else:
            pm.CloseProject(proj)
        print("deleted disposable project:", bool(pm.DeleteProject(name)))
        tmp.cleanup()

    print(f"\n{len(failures)} failure(s)" + (": " + "; ".join(failures) if failures else ""))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
