"""What the host is asked to look at, and which answers may be stored.

Every payload handed to the host carries a token that belongs to that one run.
The answer has to bring it back: without it there is no telling which frames,
shots or pairs the answer is about.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import time
from typing import Any, Dict, List, Optional, Tuple

from src.utils import timeline_brain_db

#: Words a host sends when it could not look, instead of a result.
_NO_RESULT_STATUSES = {"failed", "failure", "error", "skipped", "disabled", "cancelled", "canceled",
                       "pending", "pending_host_analysis"}
#: Keys that describe the answer, not the pictures.
_NOT_CONTENT = {"success", "status", "provider", "error", "reason", "vision_token", "usage", "confidence",
                "schema_version", "model", "source_model", "frame_count", "frame_paths", "human_overlay"}
_PLACEHOLDERS = {"", "unknown", "unavailable", "none", "n/a", "computed", "null"}


def new_token() -> str:
    return secrets.token_hex(8)


def token_refusal(given: Any, expected: Any, *, again: str) -> Optional[Dict[str, Any]]:
    """Why an answer may not be stored, or None. `again` says how to get a new payload."""
    if not expected:
        return {"success": False, "code": "VISION_TOKEN_MISMATCH",
                "error": f"vision_token mismatch: nothing is waiting for this answer. {again}"}
    if not given:
        return {"success": False, "code": "VISION_TOKEN_REQUIRED",
                "error": "vision_token is required: pass the one from the payload this answers. " + again}
    if str(given) != str(expected):
        return {"success": False, "code": "VISION_TOKEN_MISMATCH",
                "error": f"vision_token mismatch: the answer belongs to an earlier payload. {again}",
                "received_vision_token": given}
    return None


def _has_content(value: Any) -> bool:
    if isinstance(value, dict):
        return any(_has_content(v) for k, v in value.items() if k not in _NOT_CONTENT)
    if isinstance(value, list):
        return any(_has_content(v) for v in value)
    if isinstance(value, str):
        return value.strip().lower() not in _PLACEHOLDERS
    # Numbers and flags only describe something a text already named.
    return False


def empty_answer(visual: Dict[str, Any]) -> Optional[str]:
    """Why a visual answer holds no result, or None when it does."""
    status = str(visual.get("status") or "").strip().lower()
    if visual.get("success") is False or status in _NO_RESULT_STATUSES:
        detail = visual.get("error") or visual.get("reason") or status or "success=false"
        return f"the visual result reports a failure ({detail})"
    return None if _has_content(visual) else "the visual result describes nothing"


# ── requests kept in the database ────────────────────────────────────────────


def issue(project_root: str, *, kind: str, clip_uuid: Optional[str], payload: Dict[str, Any]) -> str:
    """Remember what was asked; returns the token the answer must carry."""
    token = new_token()
    with timeline_brain_db.transaction(project_root) as conn:
        conn.execute(
            "INSERT INTO vision_requests (token, kind, clip_uuid, payload_json, issued_at) VALUES (?, ?, ?, ?, ?)",
            (token, kind, clip_uuid, json.dumps(payload, sort_keys=True),
             time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())))
    return token


def lookup(conn: sqlite3.Connection, *, kind: str, clip_uuid: Optional[str],
           token: Any) -> Tuple[Optional[Dict[str, Any]], bool]:
    """(payload, already committed) for a token, or (None, False) when it was never issued here."""
    row = conn.execute(
        "SELECT payload_json, committed_at FROM vision_requests WHERE token = ? AND kind = ? AND clip_uuid IS ?",
        (str(token or ""), kind, clip_uuid)).fetchone()
    return (json.loads(row["payload_json"]), row["committed_at"] is not None) if row else (None, False)


def mark_committed(project_root: str, token: Any) -> None:
    with timeline_brain_db.transaction(project_root) as conn:
        conn.execute("UPDATE vision_requests SET committed_at = ? WHERE token = ?",
                     (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), str(token)))


# ── metadata writeback, decided when the analysis was asked for ──────────────

#: canonical name -> spellings a caller may use
_WRITEBACK_PARAMS = {
    "publish_metadata": ("publish_metadata", "publishMetadata", "write_metadata", "writeMetadata",
                         "metadata_writeback", "metadataWriteback", "write_to_resolve", "writeToResolve"),
    "dry_run": ("dry_run", "dryRun"),
    "fields": ("fields",),
    "merge_policy": ("merge_policy", "mergePolicy"),
    "overwrite": ("overwrite",),
}


def writeback_request(params: Dict[str, Any], *, preview: Optional[bool] = None) -> Dict[str, Any]:
    """The writeback choices in an analysis request, to keep with a deferred report.

    An analysis run has its own `dry_run`, which says nothing about metadata, so
    only a caller that previews metadata passes `preview`.
    """
    asked: Dict[str, Any] = {}
    for name, spellings in _WRITEBACK_PARAMS.items():
        found = next((params[s] for s in spellings if params.get(s) is not None), None)
        if name != "dry_run" and found is not None:
            asked[name] = found
    if preview:
        asked["dry_run"] = True
    return asked


def with_writeback(params: Dict[str, Any], asked: Any) -> Dict[str, Any]:
    """Commit parameters, with the analysis-time choices where the commit makes none."""
    out = dict(params)
    for name, value in (asked.items() if isinstance(asked, dict) else ()):
        if name in _WRITEBACK_PARAMS and all(out.get(s) is None for s in _WRITEBACK_PARAMS[name]):
            out[name] = value
    return out


def shot_bounds(rows: List[Any]) -> List[Dict[str, Any]]:
    """The shots a payload shows, as kept with the request."""
    return [{"shot_index": int(r["shot_index"]), "shot_uuid": str(r["shot_uuid"]),
             "start": r["time_seconds_start"], "end": r["time_seconds_end"]} for r in rows]
