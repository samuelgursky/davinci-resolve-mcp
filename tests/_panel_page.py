"""Run the control panel's page in a small working DOM and drive it from a test."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import src.analysis_dashboard as dash
from tests.panel_html_lint import page_script

HARNESS = Path(__file__).with_name("control_panel_behaviour_harness.cjs")
NODE = shutil.which("node")

ROOT_A = "/analysis/first"
ROOT_B = "/analysis/second"
SIGNED_IN = {"davinci_panel_token": "t"}


def boot_payload(root=ROOT_A, name="First"):
    context = {"project_root": root, "project_name": name, "project_id": name.lower(), "active": True,
               "analysis_root": "/analysis"}
    return {"success": True, **context, "current": context, "project": context, "contexts": [context], "projects": [context]}


def drive(test, *, routes=None, storage=None, hash_="", language="en"):
    """Run `test` (the body of an async function) in the loaded page; return its result."""
    script, _line = page_script(dash.HTML)
    payload = {"html": dash.HTML, "script": script, "hash": hash_, "storage": SIGNED_IN | (storage or {}),
               "routes": routes or {}, "test": test, "language": language}
    done = subprocess.run([NODE, str(HARNESS)], input=json.dumps(payload), capture_output=True,
                          text=True, encoding="utf-8", timeout=120)
    if done.returncode or not done.stdout:
        raise AssertionError(done.stderr[-4000:])
    out = json.loads(done.stdout)
    if out["error"]:
        raise AssertionError(out["error"] + "\n" + "\n".join(out["pageErrors"]))
    return out["result"]
