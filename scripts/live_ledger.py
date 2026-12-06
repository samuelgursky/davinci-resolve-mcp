#!/usr/bin/env python3
"""Run the live Resolve test scripts and keep a record of what passed, where.

The offline suite runs against stand-ins. The only evidence that this server
does what it says against a real DaVinci Resolve is the set of `tests/live_*.py`
scripts, run by hand. Until this script, nothing recorded which of them had been
run, on which Resolve build, at which commit, or how it went, so "live-tested"
was a claim with no trail behind it.

    python scripts/live_ledger.py list                 # every live script and how it is classified
    python scripts/live_ledger.py run --dry-run        # what a run would do, without doing it
    python scripts/live_ledger.py run                  # run what is safe by default, record each result
    python scripts/live_ledger.py run --only marker_validation,enum_settings_check
    python scripts/live_ledger.py report               # the latest recorded result per script

Each run appends one line per script to docs/reference/evidence/live-runs.jsonl:
the commit, the server version, the Resolve product and build, the OS, the script
and its outcome. Output is NOT recorded there: a live script prints paths and
project names, and that file is public. Full output goes to logs/live-runs/,
which is not tracked.

What is safe to run is decided by tests/live_manifest.json, not by this script.
Each live script is listed there with what it touches:

    nothing            reads the running Resolve only
    open-project-read  reads the project that is open and needs content in it
    own-project        creates a disposable project, works in it, deletes it
    own-project-kept   the same, but leaves its project behind
    outside-project    writes outside any project (plugin or LUT folders)
    interactive        waits for a person
    unreviewed         nobody has checked: never run by default

A plain `run` takes only `nothing` and `own-project`, and only scripts whose
minimum Resolve version the running build meets. Everything else has to be named
with --only, which is a person saying they have read that script.

The runner starts nothing by itself: without --launch it refuses to run when
Resolve is not already up. It never touches the project that is open beyond what
the scripts it runs do, so save your work and switch to a disposable project
first if anything is open that matters.
"""

from __future__ import annotations

import argparse
import datetime as _datetime
import json
import os
import platform
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

REPO = Path(__file__).resolve().parents[1]
MANIFEST = REPO / "tests" / "live_manifest.json"
LEDGER = REPO / "docs" / "reference" / "evidence" / "live-runs.jsonl"
LOG_ROOT = REPO / "logs" / "live-runs"

TOUCHES = ("nothing", "open-project-read", "own-project", "own-project-kept",
           "outside-project", "interactive", "unreviewed")
DEFAULT_TOUCHES = ("nothing", "own-project")
DEFAULT_TIMEOUT = 900


def load_manifest(path: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    data = json.loads((path or MANIFEST).read_text(encoding="utf-8"))
    scripts = data["scripts"]
    for name, entry in scripts.items():
        if entry.get("touches") not in TOUCHES:
            raise SystemExit(f"live_ledger: {name}: touches must be one of {', '.join(TOUCHES)}")
    return scripts


def live_scripts_on_disk(tests_dir: Path) -> List[str]:
    return sorted(path.stem[len("live_"):] for path in tests_dir.glob("live_*.py"))


def parse_version(text: Optional[str]) -> Tuple[int, ...]:
    parts: List[int] = []
    for piece in str(text or "").split("."):
        if not piece.isdigit():
            break
        parts.append(int(piece))
    return tuple(parts)


def meets(minimum: Optional[str], running: Optional[str]) -> bool:
    """True when the running build is at least `minimum` (or no minimum is set)."""
    if not minimum:
        return True
    need, have = parse_version(minimum), parse_version(running)
    if not have:
        return False
    return have[:len(need)] >= need


def resolve_info(launch: bool) -> Optional[Dict[str, str]]:
    """The running Resolve's product and build, or None when there is none to ask.

    Connects to a Resolve that is already up. Only with `launch` does it use the
    server's own connect-or-launch path, which starts the application when
    nothing is running.
    """
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    import src.server as server

    handle = server.get_resolve() if launch else server._try_connect()
    if not handle:
        return None
    transport = "bridge" if type(handle).__module__.endswith("resolve_bridge_client") else "direct"
    return {"product": str(handle.GetProductName()), "version": str(handle.GetVersionString()),
            "transport": transport}


def repository_state() -> Dict[str, str]:
    def git(*args: str) -> str:
        proc = subprocess.run(["git", *args], cwd=str(REPO), capture_output=True, text=True,
                              encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, check=False)
        return proc.stdout.strip()

    version = json.loads((REPO / "package.json").read_text(encoding="utf-8"))["version"]
    return {"commit": git("rev-parse", "--short=12", "HEAD"), "version": version,
            "dirty": "yes" if git("status", "--porcelain") else "no"}


def plan(manifest: Dict[str, Dict[str, Any]], on_disk: List[str], running_version: Optional[str],
         only: Optional[List[str]]) -> List[Dict[str, Any]]:
    """One row per live script: whether it will run, and if not, why not."""
    rows = []
    wanted = set(only or [])
    unknown = wanted - set(on_disk)
    if unknown:
        raise SystemExit(f"live_ledger: no such live script: {', '.join(sorted(unknown))}")
    for name in on_disk:
        entry = manifest.get(name, {"touches": "unreviewed"})
        touches = entry["touches"]
        row = {"script": name, "touches": touches, "min_resolve": entry.get("min_resolve"), "run": False}
        if only is not None and name not in wanted:
            row["reason"] = "not selected"
        elif touches == "interactive":
            row["reason"] = "waits for a person; run it by hand"
        elif only is None and touches not in DEFAULT_TOUCHES:
            row["reason"] = f"touches '{touches}': name it with --only to run it"
        elif not meets(entry.get("min_resolve"), running_version):
            row["reason"] = f"needs Resolve {entry.get('min_resolve')} or later"
        else:
            row["run"] = True
        rows.append(row)
    return rows


def run_script(name: str, tests_dir: Path, log_dir: Path, timeout: int,
               runner: Callable = subprocess.run) -> Dict[str, Any]:
    """Run one live script. Returns outcome, exit code and seconds; the output goes to a log file."""
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{name}.log"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    started = time.monotonic()
    with open(log_path, "w", encoding="utf-8") as log:
        try:
            proc = runner([sys.executable, str(tests_dir / f"live_{name}.py")], cwd=str(REPO), env=env,
                          stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                          timeout=timeout, check=False)
            code: Optional[int] = proc.returncode
            outcome = "passed" if code == 0 else "failed"
        except subprocess.TimeoutExpired:
            code, outcome = None, "timeout"
    return {"outcome": outcome, "exit_code": code, "seconds": round(time.monotonic() - started, 1)}


def append(records: List[Dict[str, Any]], ledger: Optional[Path] = None) -> None:
    # Looked up at call time, like every other path here: a default argument
    # would be fixed when the module loads, and a caller that redirects LEDGER
    # (a test) would still write to the real file.
    ledger = ledger or LEDGER
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with open(ledger, "a", encoding="utf-8", newline="\n") as handle:
        for record in records:
            handle.write(json.dumps(record, sort_keys=True) + "\n")


def read_ledger(ledger: Optional[Path] = None) -> List[Dict[str, Any]]:
    ledger = ledger or LEDGER
    if not ledger.is_file():
        return []
    return [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]


def latest_per_script(records: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    latest: Dict[str, Dict[str, Any]] = {}
    for record in records:
        if record.get("outcome") in ("passed", "failed", "timeout"):
            latest[record["script"]] = record
    return latest


def command_list(args: argparse.Namespace) -> int:
    manifest = load_manifest()
    on_disk = live_scripts_on_disk(REPO / "tests")
    latest = latest_per_script(read_ledger())
    print(f"{'script':<42}{'touches':<20}{'min':<8}last run")
    for name in on_disk:
        entry = manifest.get(name, {"touches": "unreviewed"})
        last = latest.get(name)
        shown = f"{last['outcome']} on {last['resolve']['version']} at {last['commit']}" if last else "-"
        print(f"{name:<42}{entry['touches']:<20}{(entry.get('min_resolve') or '-'):<8}{shown}")
    missing = sorted(set(manifest) - set(on_disk))
    if missing:
        print(f"\nIn the manifest but not on disk: {', '.join(missing)}", file=sys.stderr)
        return 1
    return 0


def command_run(args: argparse.Namespace) -> int:
    manifest = load_manifest()
    on_disk = live_scripts_on_disk(REPO / "tests")
    only = [name.strip() for name in args.only.split(",") if name.strip()] if args.only else None
    info = None if args.dry_run and not args.launch else resolve_info(args.launch)
    if info is None and not args.dry_run:
        print("live_ledger: Resolve is not running (or not answering scripting). Start it, or pass "
              "--launch to let the server start it.", file=sys.stderr)
        return 2
    rows = plan(manifest, on_disk, info["version"] if info else None, only)
    to_run = [row for row in rows if row["run"]]
    for row in rows:
        if only is None or row["script"] in (only or []):
            print(f"  {'RUN ' if row['run'] else 'skip'} {row['script']:<42}{row.get('reason', '')}")
    if args.dry_run:
        print(f"\n{len(to_run)} would run. Nothing was run and nothing was recorded.")
        return 0

    state = repository_state()
    stamp = _datetime.datetime.now(_datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    log_dir = LOG_ROOT / stamp
    base = {
        "at": _datetime.datetime.now(_datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "commit": state["commit"], "version": state["version"], "uncommitted_changes": state["dirty"],
        "resolve": {"product": info["product"], "version": info["version"]},
        "transport": info["transport"],
        "os": f"{platform.system()} {platform.release()} {platform.machine()}",
        "python": platform.python_version(),
    }
    records = []
    for row in to_run:
        print(f"running {row['script']} ...", flush=True)
        result = run_script(row["script"], REPO / "tests", log_dir, args.timeout)
        print(f"  {result['outcome']} in {result['seconds']}s (exit {result['exit_code']})", flush=True)
        records.append({**base, "script": row["script"], "touches": row["touches"], **result})
    append(records)
    failed = [record["script"] for record in records if record["outcome"] != "passed"]
    print(f"\n{len(records) - len(failed)} passed, {len(failed)} did not. "
          f"Recorded in {LEDGER.relative_to(REPO)}; output in {log_dir.relative_to(REPO)}/")
    return 1 if failed else 0


def command_report(args: argparse.Namespace) -> int:
    latest = latest_per_script(read_ledger())
    on_disk = live_scripts_on_disk(REPO / "tests")
    print(f"{'script':<42}{'outcome':<10}{'Resolve':<34}{'commit':<14}when")
    for name in on_disk:
        record = latest.get(name)
        if record:
            build = f"{record['resolve']['product']} {record['resolve']['version']}"
            print(f"{name:<42}{record['outcome']:<10}{build:<34}{record['commit']:<14}{record['at']}")
    never = [name for name in on_disk if name not in latest]
    print(f"\n{len(latest)} of {len(on_disk)} live scripts have a recorded run. Never recorded: {len(never)}.")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="every live script and how it is classified").set_defaults(run=command_list)
    run = commands.add_parser("run", help="run live scripts and record each result")
    run.add_argument("--only", help="comma-separated script names (without live_ and .py)")
    run.add_argument("--dry-run", action="store_true", help="show what would run; run and record nothing")
    run.add_argument("--launch", action="store_true", help="start Resolve if it is not running")
    run.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT, help="seconds allowed per script")
    run.set_defaults(run=command_run)
    commands.add_parser("report", help="the latest recorded result per script").set_defaults(run=command_report)
    args = parser.parse_args(argv)
    return args.run(args)


if __name__ == "__main__":
    sys.exit(main())
