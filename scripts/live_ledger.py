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

    nothing             reads the running Resolve only
    open-project-read   reads the project that is open and needs content in it
    open-project-write  changes the project that is open
    own-project         creates a disposable project, works in it, deletes it
    own-project-kept    the same, but leaves its project behind
    outside-project     writes outside any project (plugin or LUT folders)
    interactive         waits for a person
    unreviewed          nobody has checked: never run by default

A plain `run` takes only `nothing` and `own-project`, and only scripts whose
minimum Resolve version the running build meets. Everything else has to be named
with --only, which is a person saying they have read that script.

What "own-project" does and does not promise. Such a script creates a project,
works in it and deletes it, and deletes nothing else. But creating a project
switches Resolve away from whatever is open, and Resolve discards an unsaved
current project when that happens. So: SAVE YOUR WORK FIRST, and do not run this
with a project open that matters. The runner cannot check that for you.

The server's own bookkeeping is kept out of the way. Every mutating call records
under an analysis folder and an audit log, which by default are the operator's
real ones. Each script is run with those pointed at this run's own directory
under logs/live-runs/, so a run leaves nothing in ~/Documents and nothing in the
operator's logs.

The runner starts nothing by itself: without --launch it refuses to run when
Resolve is not already up. If a script times out it is killed where it stands,
which can leave its disposable project open, so the batch stops there instead of
running the next script into an unknown state.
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

TOUCHES = ("nothing", "open-project-read", "open-project-write", "own-project", "own-project-kept",
           "outside-project", "interactive", "unreviewed")
DEFAULT_TOUCHES = ("nothing", "own-project")
DEFAULT_TIMEOUT = 900


def load_manifest(path: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    path = path or MANIFEST
    if not path.is_file():
        raise SystemExit(f"live_ledger: {path} is missing. The live scripts and their manifest are "
                         "part of a checkout, not of an installed package: run this from the repository.")
    data = json.loads(path.read_text(encoding="utf-8"))
    scripts = data["scripts"]
    for name, entry in scripts.items():
        if entry.get("touches") not in TOUCHES:
            raise SystemExit(f"live_ledger: {name}: touches must be one of {', '.join(TOUCHES)}")
    return scripts


def live_scripts_on_disk(tests_dir: Path) -> List[str]:
    return sorted(path.stem[len("live_"):] for path in tests_dir.glob("live_*.py"))


def parse_version(text: Optional[str]) -> Tuple[int, ...]:
    # The leading digits of each piece, so a build written "20.0b3" or
    # "21.1.0 (Beta)" still compares as 20.0 and 21.1.0.
    parts: List[int] = []
    for piece in str(text or "").split("."):
        digits = ""
        for character in piece.strip():
            if not character.isdigit():
                break
            digits += character
        if not digits:
            break
        parts.append(int(digits))
        if digits != piece.strip():
            break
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
    transport = "direct"
    if type(handle).__module__.endswith("resolve_bridge_client"):
        isolated = type(handle._transport).__module__.endswith("resolve_isolated")
        transport = "isolated" if isolated else "bridge"
    return {"product": str(handle.GetProductName()), "version": str(handle.GetVersionString()),
            "transport": transport}


def repository_state() -> Dict[str, str]:
    def git(*args: str) -> str:
        proc = subprocess.run(["git", *args], cwd=str(REPO), capture_output=True, text=True,
                              encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, check=False)
        return proc.stdout.strip()

    version = json.loads((REPO / "package.json").read_text(encoding="utf-8"))["version"]
    # Tracked files only, and not the ledger: untracked files do not change
    # what was tested, and the ledger is modified by every run that came before.
    ledger = LEDGER.relative_to(REPO).as_posix() if LEDGER.is_relative_to(REPO) else str(LEDGER)
    changed = git("status", "--porcelain", "--untracked-files=no", "--", ".", f":(exclude){ledger}")
    return {"commit": git("rev-parse", "--short=12", "HEAD"), "version": version,
            "dirty": "yes" if changed else "no"}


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
    env.update(contained_state(log_dir))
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
    if outcome == "passed" and said_skip(log_path):
        # Several scripts print SKIP and exit 0 when the open project has
        # nothing for them to look at. That is not evidence of anything.
        outcome = "skipped"
    return {"outcome": outcome, "exit_code": code, "seconds": round(time.monotonic() - started, 1)}


def contained_state(log_dir: Path) -> Dict[str, str]:
    """Environment that keeps a script's bookkeeping inside this run's directory.

    The analysis folder and the audit, operation and trace logs are where the
    server records what it did. Left alone they are the operator's real ones.
    """
    state = log_dir / "state"
    return {
        "DAVINCI_RESOLVE_MCP_ANALYSIS_ROOT": str(state / "analysis"),
        "RESOLVE_MCP_AUDIT_LOG_FILE": str(state / "security-audit.jsonl"),
        "RESOLVE_MCP_OPERATION_LOG_FILE": str(state / "operation-log.jsonl"),
        "RESOLVE_MCP_TRACE_FILE": str(state / "execution-traces.jsonl"),
        "RESOLVE_MCP_TRACE_REPORT_DIR": str(state / "execution-reports"),
        "RESOLVE_MCP_LOG_FILE": str(state / "server.log"),
    }


def said_skip(log_path: Path) -> bool:
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return any(line.lstrip().upper().startswith("SKIP") for line in text.splitlines())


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


CONCLUSIVE = ("passed", "failed", "timeout")


def latest_per_script(records: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """The newest conclusive result for each script, by its timestamp.

    By `at`, not by position: lines appended on two branches and merged are not
    in time order.
    """
    latest: Dict[str, Dict[str, Any]] = {}
    for record in sorted(records, key=lambda r: str(r.get("at", ""))):
        if record.get("outcome") in CONCLUSIVE:
            latest[record["script"]] = record
    return latest


def latest_per_script_and_build(records: List[Dict[str, Any]]) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """The newest conclusive result for each script on each Resolve build."""
    latest: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for record in sorted(records, key=lambda r: str(r.get("at", ""))):
        if record.get("outcome") in CONCLUSIVE:
            build = f"{record['resolve']['product']} {record['resolve']['version']}"
            latest[(record["script"], build)] = record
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
    only = None
    if args.only is not None:
        only = [name.strip() for name in args.only.split(",") if name.strip()]
        if not only:
            # An empty value (an unset shell variable, say) must not quietly
            # become "run the whole default set".
            print("live_ledger: --only was given no script names.", file=sys.stderr)
            return 2
    # A dry run asks Resolve nothing and starts nothing, whatever else is passed.
    info = None if args.dry_run else resolve_info(args.launch)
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
    stopped = None
    for row in to_run:
        print(f"running {row['script']} ...", flush=True)
        result = run_script(row["script"], REPO / "tests", log_dir, args.timeout)
        print(f"  {result['outcome']} in {result['seconds']}s (exit {result['exit_code']})", flush=True)
        record = {**base, "script": row["script"], "touches": row["touches"], **result}
        # Written as each script finishes: an interrupted batch keeps what it learned.
        append([record])
        records.append(record)
        if result["outcome"] == "timeout":
            stopped = row["script"]
            break
    not_passed = [record["script"] for record in records if record["outcome"] != "passed"]
    print(f"\n{len(records) - len(not_passed)} passed, {len(not_passed)} did not. "
          f"Recorded in {LEDGER.relative_to(REPO)}; output in {log_dir.relative_to(REPO)}/")
    if stopped:
        left = len(to_run) - len(records)
        print(f"STOPPED after {stopped} timed out, with {left} script(s) not run. It was killed where it "
              "stood and may have left its disposable project open in Resolve: look before running again.",
              file=sys.stderr)
    return 1 if not_passed else 0


def command_report(args: argparse.Namespace) -> int:
    # One row per script per Resolve build, so a run on a newer build does not
    # hide what is known about an older one.
    latest = latest_per_script_and_build(read_ledger())
    on_disk = live_scripts_on_disk(REPO / "tests")
    print(f"{'script':<42}{'outcome':<10}{'Resolve':<34}{'commit':<14}when")
    for (name, build), record in sorted(latest.items()):
        if name in on_disk:
            print(f"{name:<42}{record['outcome']:<10}{build:<34}{record['commit']:<14}{record['at']}")
    recorded = {name for name, _ in latest if name in on_disk}
    print(f"\n{len(recorded)} of {len(on_disk)} live scripts have a recorded run. "
          f"Never recorded: {len(on_disk) - len(recorded)}.")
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
