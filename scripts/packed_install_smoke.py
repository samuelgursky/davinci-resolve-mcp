#!/usr/bin/env python3
"""Install from the npm tarball, not the checkout, and check what a user gets.

Every other install check in this repository starts from a checkout, where every
file exists. A user starts from the tarball `npm publish` uploads, which holds
only what `files` in package.json lists, and the launcher then copies only what
SYNC_ITEMS lists out of it. A path missing from either list is present for a
developer and absent for a user, and until this script nothing compared the two:
the workflow skills and requirements.txt were both missing from the package
while every check passed.

What it does:

1. `npm pack` the checkout (or take `--tarball` / `--package-dir`).
2. Unpack it and run the packed launcher's `sync` into a temporary managed root.
3. In that root, with no access to the checkout:
   - the knowledge corpus is complete and serves a workflow skill,
   - the topic count matches the checkout's,
   - requirements.txt arrived and names what install.py installs from it,
   - the advanced (Node) server completes an MCP handshake (skipped with
     `--no-deps`, which keeps the run offline).

Exit status is 0 only when every check passed. Read-only for the checkout: all
output goes to a temporary directory that is removed afterwards.

    python scripts/packed_install_smoke.py            # full, needs network for npm
    python scripts/packed_install_smoke.py --no-deps  # offline
"""

from __future__ import annotations

import argparse
import functools
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
# A tar archive is a binary container; the alias keeps the UTF-8 discipline lint,
# which reads any `.open(` without an encoding as a text-file call, from flagging it.
from tarfile import open as open_tarball
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parents[1]
NODE_MIN = (20, 9)

# Run inside the managed root. Prints one JSON object describing the corpus as
# that install sees it; imports nothing that reaches Resolve.
_KNOWLEDGE_PROBE = r"""
import json, sys
sys.path.insert(0, ".")
from src.utils import knowledge
topics = knowledge.topics()
out = {
    "count": len(topics),
    "workflow": sorted(t["topic"] for t in topics if t["category"] == "workflow"),
    "missing_corpus": knowledge.missing_corpus(),
    "repo_root": str(knowledge.REPO_ROOT),
}
try:
    out["sample"] = bool(knowledge.get("resolve-color").get("content"))
except Exception as exc:
    out["sample"] = False
    out["sample_error"] = str(exc)
print(json.dumps(out))
"""

_HANDSHAKE = "\n".join([
    json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2024-11-05", "capabilities": {},
        "clientInfo": {"name": "packed-install-smoke", "version": "1"}}}),
    json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
    json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
]) + "\n"


# Decode child output as UTF-8 whatever the console code page is: a temp path
# with a non-ASCII user name otherwise raises under cp1252 on Windows.
_run = functools.partial(subprocess.run, capture_output=True, text=True,
                         encoding="utf-8", errors="replace", check=False)


def _node_version(command: str) -> Optional[Tuple[int, int]]:
    try:
        out = subprocess.run([command, "--version"], capture_output=True, text=True,
                             timeout=10, check=False).stdout.strip()
        major, minor = out.lstrip("v").split(".")[:2]
        return int(major), int(minor)
    except Exception:
        return None


def find_node() -> Optional[str]:
    """A Node at or above the repository floor: PATH first, then nvm's installs."""
    on_path = shutil.which("node")
    if on_path and (_node_version(on_path) or (0, 0)) >= NODE_MIN:
        return on_path
    best: Optional[Tuple[Tuple[int, int], str]] = None
    nvm = Path.home() / ".nvm" / "versions" / "node"
    if nvm.is_dir():
        for entry in nvm.iterdir():
            candidate = entry / "bin" / "node"
            version = _node_version(str(candidate)) if candidate.exists() else None
            if version and version >= NODE_MIN and (best is None or version > best[0]):
                best = (version, str(candidate))
    return best[1] if best else None


def packed_entry(output: str) -> Dict[str, Any]:
    """The package in `npm pack --json` output: npm 11 and older print a list,
    npm 12 an object keyed by package name (issue #458)."""
    packed = json.loads(output)
    return packed[0] if isinstance(packed, list) else next(iter(packed.values()))


def pack(destination: Path) -> Path:
    npm = shutil.which("npm")
    if npm is None:
        raise SystemExit("packed-install smoke: npm is not on PATH")
    proc = _run(
        [npm, "pack", "--json", "--ignore-scripts", "--pack-destination", str(destination)],
        cwd=str(REPO_ROOT), timeout=600)
    if proc.returncode != 0:
        raise SystemExit(f"packed-install smoke: npm pack failed:\n{proc.stderr[-2000:]}")
    return destination / packed_entry(proc.stdout)["filename"]


def unpack(tarball: Path, destination: Path) -> Path:
    with open_tarball(tarball) as archive:
        root = destination.resolve()
        for member in archive.getmembers():
            target = (destination / member.name).resolve()
            if root not in target.parents and target != root:
                raise SystemExit(f"packed-install smoke: refusing path outside the unpack root: {member.name}")
        archive.extractall(destination)
    package = destination / "package"
    if not (package / "package.json").is_file():
        raise SystemExit("packed-install smoke: tarball has no package/package.json")
    return package


def checkout_topic_count() -> int:
    """Topics a packed install should serve: the checkout's, minus the `repo` skills.

    `house-style` and `release-check` are about working on this repository, so
    package.json leaves them out of the tarball on purpose (the plugin does the
    same). Everything else the checkout serves must arrive.
    """
    sys.path.insert(0, str(REPO_ROOT))
    from src.utils import knowledge

    return sum(1 for topic in knowledge.topics() if topic["category"] != "repo")


def parse_handshake(stdout: str) -> Tuple[Optional[list], List[str]]:
    """(tools, problems) from a stdio MCP exchange.

    Stdout is the JSON-RPC channel, so every non-empty line on it must be JSON:
    a banner printed there passes a lenient reader and breaks a real client.
    """
    problems: List[str] = []
    initialized = False
    tools = None
    for line in stdout.splitlines():
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except ValueError:
            problems.append(f"the advanced server wrote a non-JSON line to stdout: {line[:120]!r}")
            continue
        if message.get("id") == 1 and "result" in message:
            initialized = True
        if message.get("id") == 2:
            tools = (message.get("result") or {}).get("tools")
    if not initialized:
        problems.append("the advanced server never answered initialize")
    if not tools:
        problems.append("the advanced server never answered tools/list")
    return tools, problems


def check_handshake(node: str, advanced: Path, env: dict, managed: Path) -> List[str]:
    try:
        shake = _run([node, str(advanced)], input=_HANDSHAKE, env=env, timeout=120, cwd=str(managed))
    except subprocess.TimeoutExpired:
        return ["the advanced server did not finish the handshake within 2 minutes"]
    tools, problems = parse_handshake(shake.stdout)
    if problems:
        return [f"{problem} (stderr: {shake.stderr[-400:].strip()})" for problem in problems]
    print(f"  advanced server: {len(tools)} tools")
    return []


def check_locked_install(package: Path, managed: Path) -> List[str]:
    """After provisioning: what npm installed is what the shipped lockfile says.

    The file arriving is not the claim. The claim is that `npm install` beside
    it installs those versions and leaves it alone, so compare npm's own record
    of what it installed with the lock, and the lock with the one in the package.
    """
    shipped = package / "resolve-advanced" / "package-lock.json"
    synced = managed / "resolve-advanced" / "package-lock.json"
    record = managed / "resolve-advanced" / "node_modules" / ".package-lock.json"
    if not shipped.is_file() or not synced.is_file():
        return []  # already reported by the presence check
    problems: List[str] = []
    if synced.read_bytes() != shipped.read_bytes():
        problems.append("provisioning rewrote resolve-advanced/package-lock.json in the managed install")
    if not record.is_file():
        return problems + ["npm left no node_modules/.package-lock.json to compare with the lockfile"]
    locked = json.loads(shipped.read_text(encoding="utf-8"))["packages"]
    installed = json.loads(record.read_text(encoding="utf-8"))["packages"]
    different = sorted(
        f"{name} {entry.get('version')} (locked {locked[name].get('version')})"
        for name, entry in installed.items()
        if name in locked and entry.get("version") != locked[name].get("version"))
    unlocked = sorted(name for name in installed if name not in locked)
    if different:
        problems.append("installed versions differ from the lockfile: " + ", ".join(different[:8]))
    if unlocked:
        problems.append("packages were installed that the lockfile does not list: " + ", ".join(unlocked[:8]))
    if not problems:
        print(f"  advanced dependencies: {len(installed)} packages, all at their locked versions")
    return problems


def check_cli(node: str, package: Path, env: dict, managed: Path) -> List[str]:
    """The packed `davinci-resolve-cli` runs from the managed install and answers in JSON.

    Without the Python dependencies (this smoke does not build the venv) a tool
    listing cannot be produced, and the CLI has to say so as JSON: a traceback
    on stdout is what a caller parsing the output would choke on.
    """
    failures: List[str] = []
    entry = package / "bin" / "davinci-resolve-cli.mjs"
    if not entry.is_file() or not (managed / "src" / "cli.py").is_file():
        return ["the package or the managed install is missing the davinci-resolve-cli entry point"]
    for arguments, accepted in ((["--version", "--json"], ("ok",)), (["tools", "--json"], ("ok", "error"))):
        try:
            proc = _run([node, str(entry), *arguments], env=env, timeout=300, cwd=str(package))
        except subprocess.TimeoutExpired:
            failures.append(f"davinci-resolve-cli {' '.join(arguments)} did not finish within 5 minutes")
            continue
        try:
            payload = json.loads(proc.stdout)
        except ValueError:
            failures.append(f"davinci-resolve-cli {' '.join(arguments)} did not print JSON: "
                            f"{(proc.stdout or proc.stderr)[-400:]}")
            continue
        if payload.get("status") not in accepted:
            failures.append(f"davinci-resolve-cli {' '.join(arguments)} answered {payload.get('status')!r}: "
                            f"{str(payload.get('error'))[:300]}")
        elif payload.get("status") == "error" and (payload.get("error") or {}).get("code") != "DEPENDENCIES_MISSING":
            failures.append(f"davinci-resolve-cli {' '.join(arguments)} failed for a reason other than "
                            f"missing dependencies: {str(payload.get('error'))[:300]}")
    if not failures:
        print("  davinci-resolve-cli: runs from the managed install")
    return failures


_OFFLINE_PROBE = r"""
import json, os, sys, tempfile
sys.path.insert(0, os.getcwd())
from src.utils import offline_fallback
caps = offline_fallback.capabilities()
out = {"available": caps.get("available"), "missing": {k: caps.get(k) for k in ("node_path", "bridge_script", "authoring_module")},
       "bridge": offline_fallback.BRIDGE_SCRIPT}
if caps.get("available"):
    target = os.path.join(tempfile.mkdtemp(prefix="packed_offline_"), "smoke.edl")
    try:
        result = offline_fallback.author(
            [{"path": "/media/A001.mov", "start_frame": 0, "end_frame": 24,
              "media_start_tc_frame": 86400}],
            target, target="edl", name="Packed Smoke", fps=24)
        out["bytes"] = result["bytes"] if os.path.isfile(result["output_path"]) else 0
    except Exception as exc:
        out["author_error"] = str(exc)
print(json.dumps(out))
"""


def check_offline_authoring(node: str, env: dict, managed: Path) -> List[str]:
    """The offline interchange tier works from the managed install.

    It is the fallback when Resolve cannot be scripted (free 21.1), and it
    needs `scripts/author_interchange.mjs`, which the package once left out:
    every npx install then reported the tier unavailable.
    """
    probe_env = dict(env)
    probe_env["PATH"] = os.pathsep.join([str(Path(node).parent), env.get("PATH", "")])
    try:
        proc = _run([sys.executable, "-c", _OFFLINE_PROBE], env=probe_env, timeout=180, cwd=str(managed))
    except subprocess.TimeoutExpired:
        return ["the offline authoring probe did not finish within 3 minutes"]
    if proc.returncode != 0:
        return [f"the offline authoring probe failed: {proc.stderr[-800:]}"]
    seen = json.loads(proc.stdout.strip().splitlines()[-1])
    if not seen.get("available"):
        return [f"offline interchange authoring is unavailable in the managed install: {seen.get('missing')}"]
    if not seen.get("bytes"):
        return [f"offline authoring wrote no file from the managed install: {seen.get('author_error')}"]
    print(f"  offline authoring: EDL written ({seen['bytes']} bytes)")
    return []


def run_checks(package: Path, managed: Path, node: str, *, provision: bool,
               expected_topics: Optional[int]) -> List[str]:
    """Sync `package` into `managed` and return the list of failures (empty = pass)."""
    failures: List[str] = []
    env = dict(os.environ)
    env["DAVINCI_RESOLVE_MCP_INSTALL_ROOT"] = str(managed)
    # The managed root must stand on its own: nothing below may fall back to the
    # checkout this script happens to live in.
    env.pop("PYTHONPATH", None)

    sync_args = [node, str(package / "bin" / "davinci-resolve-mcp.mjs"), "sync"]
    if not provision:
        sync_args.append("--no-deps")
    try:
        sync = _run(sync_args, env=env, timeout=900, cwd=str(package))
    except subprocess.TimeoutExpired:
        return ["sync from the packed launcher did not finish within 15 minutes"]
    if sync.returncode != 0:
        return [f"sync from the packed launcher failed: {(sync.stderr or sync.stdout)[-800:]}"]

    try:
        probe = _run([sys.executable, "-c", _KNOWLEDGE_PROBE], env=env, timeout=120, cwd=str(managed))
    except subprocess.TimeoutExpired:
        probe = None
        failures.append("the knowledge probe did not finish within 2 minutes")
    if probe is None:
        pass
    elif probe.returncode != 0:
        failures.append(f"knowledge could not be imported from the managed install: {probe.stderr[-800:]}")
    else:
        seen = json.loads(probe.stdout.strip().splitlines()[-1])
        if Path(seen["repo_root"]).resolve() != managed.resolve():
            # An editable install or a .pth file can put another `src` first; a
            # pass would then describe that tree, not the one just installed.
            failures.append(f"the probe imported knowledge from {seen['repo_root']}, "
                            f"not from the managed install at {managed}")
        if seen["missing_corpus"]:
            paths = ", ".join(entry["path"] for entry in seen["missing_corpus"])
            failures.append(f"the managed install is missing part of the knowledge corpus: {paths}")
        if not seen["workflow"]:
            failures.append("the managed install serves no workflow skills")
        if not seen["sample"]:
            failures.append("knowledge could not serve 'resolve-color' from the managed install: "
                            + seen.get("sample_error", "empty content"))
        if expected_topics is not None and seen["count"] != expected_topics:
            failures.append(f"the managed install serves {seen['count']} knowledge topics; "
                            f"the checkout serves {expected_topics}")
        print(f"  knowledge: {seen['count']} topics, {len(seen['workflow'])} workflow skills")

    requirements = managed / "requirements.txt"
    if not requirements.is_file():
        failures.append("requirements.txt did not reach the managed install, so install.py skips pyaaf2")
    elif not any(line.split("#", 1)[0].strip().lower().startswith("pyaaf2")
                 for line in requirements.read_text(encoding="utf-8").splitlines()):
        # A requirement line, not a mention: the file's header comment also
        # names pyaaf2 and would satisfy a substring match with the line gone.
        failures.append("requirements.txt in the managed install no longer requires pyaaf2")
    else:
        print("  requirements.txt: present")

    # With the lockfile beside the manifest, the `npm install` that provisions
    # the advanced server installs the versions that were tested, instead of
    # whatever each range resolves to on the day.
    if not (managed / "resolve-advanced" / "package-lock.json").is_file():
        failures.append("resolve-advanced/package-lock.json did not reach the managed install, "
                        "so its Node dependencies are resolved fresh on every machine")
    else:
        print("  advanced lockfile: present")

    failures.extend(check_cli(node, package, env, managed))
    failures.extend(check_offline_authoring(node, env, managed))

    if provision:
        failures.extend(check_locked_install(package, managed))
        advanced = managed / "bin" / "davinci-resolve-advanced-mcp.mjs"
        failures.extend(check_handshake(node, advanced, env, managed))
    else:
        print("  advanced server: skipped (--no-deps)")
    return failures


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--tarball", type=Path, help="use this tarball instead of running npm pack")
    source.add_argument("--package-dir", type=Path,
                        help="use this already-unpacked package directory (it is not modified)")
    parser.add_argument("--no-deps", action="store_true",
                        help="skip the Node dependency install and the advanced-server handshake (offline)")
    parser.add_argument("--no-count-check", action="store_true",
                        help="do not compare the topic count with the checkout's")
    args = parser.parse_args(argv)

    node = find_node()
    if node is None:
        print(f"packed-install smoke: needs Node >= {NODE_MIN[0]}.{NODE_MIN[1]}", file=sys.stderr)
        return 2

    with tempfile.TemporaryDirectory(prefix="packed-install-smoke-") as tmp:
        work = Path(tmp)
        if args.package_dir:
            package = args.package_dir.resolve()
        else:
            tarball = args.tarball.resolve() if args.tarball else pack(work)
            package = unpack(tarball, work / "unpacked")
        print(f"packed-install smoke: package at {package}")
        expected = None if args.no_count_check else checkout_topic_count()
        failures = run_checks(package, work / "managed", node,
                              provision=not args.no_deps, expected_topics=expected)

    if failures:
        for failure in failures:
            print(f"FAIL: {failure}", file=sys.stderr)
        return 1
    print("packed-install smoke: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
