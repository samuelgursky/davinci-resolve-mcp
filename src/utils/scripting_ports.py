"""Who can reach Resolve's scripting ports, from this computer's own socket table.

Nothing is contacted: the list of listening sockets says which address each
port is bound to. That shows whether another computer *could* knock. It does
not show whether a firewall stops it, or whether Resolve turns it away.
"""
from __future__ import annotations

import os
import platform
import re
import subprocess
import tempfile
import time
from typing import Any, Dict, List, Optional, Set, Tuple

#: What is known to listen where (docs/reference/headless-cli.md; 1144 is
#: Resolve's script runner, seen on 19.1.3.7 on macOS).
KNOWN_PORTS = {15000: "Resolve's scripting listener", 1144: "Resolve's script runner (fuscript)"}

_OUTPUT_LIMIT = 4 * 1024 * 1024

#: (pid or None, program or None, address, port)
Listener = Tuple[Optional[int], Optional[str], str, int]


def run_bounded(command: List[str], timeout: float = 3.0) -> Optional[str]:
    """Output of a short system command, or None when it failed or is too slow.

    A child stuck in the kernel (lsof on a dead network mount) ignores a kill,
    and waiting for it would hang this call too, so it is left behind. Output
    goes to a file: a full pipe would stop the child until the timeout.
    """
    with tempfile.TemporaryFile() as out:
        try:
            child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.DEVNULL)
        except OSError:
            return None
        deadline = time.monotonic() + timeout
        while child.poll() is None:
            if time.monotonic() >= deadline:
                child.kill()
                return None
            time.sleep(0.01)
        out.seek(0)
        text = out.read(_OUTPUT_LIMIT).decode("utf-8", "replace")
    # lsof answers 1 when some of what it was asked for was not there.
    return text if child.returncode == 0 or text.strip() else None


def _split_address(text: str) -> Optional[Tuple[str, int]]:
    address, colon, port = text.rpartition(":")
    return (address.strip("[]"), int(port)) if colon and port.isdigit() else None


def parse_lsof(text: str) -> List[Listener]:
    """`lsof -F pcn`: one field per line, p and c once per process."""
    found: List[Listener] = []
    pid: Optional[int] = None
    program: Optional[str] = None
    for line in text.splitlines():
        tag, value = line[:1], line[1:]
        if tag == "p":
            pid, program = int(value) if value.isdigit() else None, None
        elif tag == "c":
            program = value
        elif tag == "n":
            where = _split_address(value)
            if where:
                found.append((pid, program, *where))
    return found


def parse_ss(text: str) -> List[Listener]:
    """`ss -H -ltnp`: state, queues, local address, peer, then users:(("name",pid=N,fd=N))."""
    found: List[Listener] = []
    for line in text.splitlines():
        fields = line.split()
        where = _split_address(fields[3]) if len(fields) >= 5 else None
        if not where:
            continue
        owners = re.findall(r'\("([^"]*)",pid=(\d+)', line) or [(None, None)]
        found += [(int(pid) if pid else None, program, *where) for program, pid in owners]
    return found


def parse_netstat_windows(text: str) -> List[Listener]:
    """`netstat -ano`. The state word is translated; a peer port of 0 means listening in every language."""
    found: List[Listener] = []
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 4 or fields[0].upper() != "TCP" or not fields[2].endswith(":0"):
            continue
        where = _split_address(fields[1])
        if where:
            found.append((int(fields[-1]) if fields[-1].isdigit() else None, None, *where))
    return found


def _listeners() -> Tuple[Optional[List[Listener]], Optional[str]]:
    """(listening TCP sockets or None, the command that answered)."""
    system = platform.system().lower()
    readers = {
        "windows": ((["netstat", "-ano"], parse_netstat_windows),),
        "linux": ((["ss", "-H", "-ltnp"], parse_ss),
                  (["lsof", "-b", "-w", "-nP", "-iTCP", "-sTCP:LISTEN", "-Fpcn"], parse_lsof)),
    }.get(system, ((["lsof", "-b", "-w", "-nP", "-iTCP", "-sTCP:LISTEN", "-Fpcn"], parse_lsof),))
    for command, parse in readers:
        text = run_bounded(command)
        if text is not None:
            return parse(text), command[0]
    return None, None


def open_to(address: str) -> str:
    """this_computer, all_networks or one_network."""
    bare = address.lower().partition("%")[0]
    bare = bare[len("::ffff:"):] if bare.startswith("::ffff:") else bare
    if bare in ("*", "0.0.0.0", "::", ""):
        return "all_networks"
    if bare in ("::1", "localhost") or bare.startswith("127."):
        return "this_computer"
    return "one_network"


_WIDER = ("this_computer", "one_network", "all_networks")


def report(resolve_pids: Optional[Set[int]]) -> Dict[str, Any]:
    """The ports Resolve and its script runner listen on, and who they are open to."""
    listeners, command = _listeners()
    if listeners is None:
        return {"status": "unknown", "reason": "The socket table could not be read.", "source": None,
                "age_seconds": None}
    pids = resolve_pids or set()
    ports: Dict[int, Dict[str, Any]] = {}
    for pid, program, address, port in listeners:
        runner = os.path.splitext(program or "")[0].lower() == "fuscript"
        if not (pid in pids or runner or (program is None and port in KNOWN_PORTS)):
            continue
        entry = ports.setdefault(port, {
            "port": port, "used_for": KNOWN_PORTS.get(port, "unknown"), "open_to": "this_computer",
            "owner_known": False})
        entry["open_to"] = max(entry["open_to"], open_to(address), key=_WIDER.index)
        entry["owner_known"] = entry["owner_known"] or pid in pids or runner
    listed = [ports[port] for port in sorted(ports)]
    exposed = [entry["port"] for entry in listed if entry["open_to"] != "this_computer"]
    answer: Dict[str, Any] = {
        "status": "ok", "source": f"socket table ({command})", "age_seconds": 0.0,
        "ports": listed, "reachable_from_other_computers": exposed,
        "note": "Taken from the list of listening sockets; nothing was contacted. It does not show whether a "
                "firewall blocks the port or whether Resolve refuses the caller.",
    }
    if exposed:
        answer["warning"] = (
            f"Port(s) {', '.join(map(str, exposed))} accept connections on a network address, not only from "
            "this computer. On a network you do not trust, block them in the firewall.")
    return answer
