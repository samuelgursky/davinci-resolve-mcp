"""Talk to the opt-in Lua mailbox bridge (free Resolve 21.1+, UNSUPPORTED tier).

    python scripts/resolve_lua_bridge.py status      # is the loop running? (reads the signed heartbeat)
    python scripts/resolve_lua_bridge.py health      # the bridge's health op
    python scripts/resolve_lua_bridge.py project     # current project name, timeline count
    python scripts/resolve_lua_bridge.py timelines   # timeline list
    python scripts/resolve_lua_bridge.py stop        # signed shutdown; the Console is free again
    python scripts/resolve_lua_bridge.py bench -n 50 # round-trip and signing cost

Set it up first with `python scripts/install_resolve_bridge.py --lua-bridge`, then
start the loop from Workspace > Console with the line that prints.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import platform
import statistics
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from src.utils import resolve_bridge  # noqa: E402
from src.utils import resolve_lua_mailbox as lua  # noqa: E402
from src.utils.resolve_bridge_client import BridgeCallError, BridgeUnavailable  # noqa: E402


def _print(value: object) -> None:
    print(json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False))


def _percentile(values: list, fraction: float) -> float:
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(fraction * (len(ordered) - 1))))
    return ordered[index]


def bench(client: lua.LuaBridgeClient, count: int) -> dict:
    """Round trips of each read op, plus what signing costs on this side.

    The Lua side's own signing cost is inside the round trip; the heartbeat's
    `primitives.jit_enabled` says whether it ran compiled.
    """
    results: dict = {}
    for operation in ("health", "get_project", "list_timelines"):
        samples = []
        for _ in range(count):
            started = time.perf_counter()
            client.request(operation)
            samples.append(time.perf_counter() - started)
        results[operation] = {
            "n": count,
            "median_s": round(statistics.median(samples), 4),
            "p95_s": round(_percentile(samples, 0.95), 4),
            "max_s": round(max(samples), 4),
        }
    token = client.transport._token
    payload = {"protocol": "1.0", "id": "x" * 36, "timestamp": int(time.time()),
               "nonce": "n" * 32, "operation": "health", "arguments": {}}
    started = time.perf_counter()
    for _ in range(1000):
        resolve_bridge.sign_request(token, payload)
    results["python_sign_request_us"] = round((time.perf_counter() - started) * 1000, 2)
    body = os.urandom(1_048_576)
    started = time.perf_counter()
    hmac.new(token.encode("utf-8"), body, hashlib.sha256).hexdigest()
    results["python_hmac_1mib_ms"] = round((time.perf_counter() - started) * 1000, 2)
    health = client.health()
    results["resolve"] = {k: health.get(k) for k in ("product", "version", "edition")}
    results["primitives"] = health.get("primitives")
    results["host"] = f"{platform.system()} {platform.release()} {platform.machine()}"
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("status", "health", "project", "timelines", "stop", "bench"))
    parser.add_argument("-n", type=int, default=20, help="round trips per operation for bench")
    parser.add_argument("--timeout", type=float, default=None, help="seconds to wait for one reply")
    args = parser.parse_args()

    if args.command == "status":
        report = lua.status()
        _print(report)
        return 0 if report.get("alive") else 1
    try:
        client = lua.connect(timeout=args.timeout)
        if args.command == "health":
            _print(client.health())
        elif args.command == "project":
            _print(client.get_project())
        elif args.command == "timelines":
            _print(client.list_timelines())
        elif args.command == "stop":
            _print(client.shutdown())
        elif args.command == "bench":
            _print(bench(client, max(1, args.n)))
    except (BridgeUnavailable, BridgeCallError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
