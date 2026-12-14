"""One confirm-token implementation, shared by the compound and granular servers.

A confirm token is the last barrier in front of a mutation that cannot be undone:
the first call mints a token and returns a preview *instead of acting*, and only a
second call carrying that token is allowed through. Tokens are short-lived,
single-use, bound to one action name, and bound to a fingerprint of the params, so
a token issued for one target set is refused when the targets change.

A token is also bound to the MCP client session that asked for it. A networked
server serves several clients from one process; without that binding one client
could spend a token minted for another, confirming a mutation its own user never
previewed. A token presented by another client is refused with
CONFIRM_TOKEN_OTHER_CLIENT and stays valid for the client that holds it. Outside an
MCP request (the control panel) no client is known and nothing is bound.

Tokens live in the process that issued them. The compound server and the granular
(`--full`) server are separate processes and therefore hold separate stores; a
token from one is not honoured by the other, which is what the CONFIRM_TOKEN_INVALID
message says out loud. Sharing this module shares the *implementation*, never the
state. The command line is the one exception: each of its commands is a process, so
src/cli.py hands a token's record from the command that printed it to the next one.

That distinction is the reason this file exists. Both servers reach
`TimelineItem.CopyGrades`, which replaces a target's whole node graph and leaves no
version to go back to, so both need the same gate — and a second hand-rolled copy of
it would drift from this one exactly the way seventeen copies of the live-harness
stub installer drifted before v4.1.3. The error builder differs between the two
surfaces (the compound server has a structured envelope, the granular server returns
plain dicts), so it is injected rather than assumed.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid
from typing import Any, Callable, Dict, Optional

from src.utils import client_session, confirm_targets

#: Long enough for a human to read a preview and decide, short enough that a token
#: left lying around in a transcript is not a standing authorisation.
DEFAULT_TTL_SECONDS = 300


#: Preference key that switches the gate off, and the file both servers read it from.
PREFERENCE_KEY = "require_confirm_token"
PREFERENCE_SECTION = "destructive"

#: Both spellings a caller may hand the token back under. `consume` reads either,
#: and every gated action in the compound server treats either as "a token is
#: present", so `fingerprint` has to ignore both: a spelling the fingerprint does
#: not strip is an ordinary param, and the request looks different after issuance
#: than it did before.
TOKEN_PARAM_KEYS = ("confirm_token", "confirmToken")


def token_supplied(params: Any) -> bool:
    """Did the caller pass a confirm token? The one test every gated action uses.

    Key presence, not truthiness. A caller that passes ``""``, null, false or 0 is
    answering the preview, not asking for one, and that answer has to validate —
    a truthiness test here once let every gated action run with an empty token.
    """
    return isinstance(params, dict) and any(key in params for key in TOKEN_PARAM_KEYS)


def usable_token(params: Any) -> Optional[str]:
    """The token string passed under either spelling, or None if none usable was passed.

    Anything but one non-blank string is unusable: a non-string, a blank, or the two
    spellings carrying different values.
    """
    if not isinstance(params, dict):
        return None
    values = [params[key] for key in TOKEN_PARAM_KEYS if key in params]
    if not values or any(not isinstance(v, str) or not v.strip() for v in values):
        return None
    if len(set(values)) != 1:
        return None
    return values[0]


def _state_fingerprint(state: Any) -> str:
    if confirm_targets.is_frozen(state):
        state = confirm_targets.comparable(state)
    try:
        blob = json.dumps(state, sort_keys=True, default=str)
    except Exception:
        blob = repr(state)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def gate_required_from(preferences: Optional[Dict[str, Any]]) -> bool:
    """Read `destructive.require_confirm_token` out of a preferences payload.

    The policy — default on, and the exact set of strings that count as off — is
    shared even though each server reads the preferences file for itself, because
    the default is the part that must never drift. A surface that defaulted this to
    False would silently have no gate at all while still looking gated in code.
    """
    if not isinstance(preferences, dict):
        return True
    section = preferences.get(PREFERENCE_SECTION)
    if not isinstance(section, dict):
        return True
    value = section.get(PREFERENCE_KEY)
    if value is None:  # absent, or a JSON null: not a choice to turn it off
        return True
    if isinstance(value, str):
        return value.strip().lower() not in {"0", "false", "no", "off"}
    return bool(value)


def timeline_ref(tl: Any) -> Optional[Dict[str, str]]:
    """Return ``{"name", "id"}`` for a Resolve Timeline handle, or None if unreadable."""
    if tl is None:
        return None
    try:
        uid = tl.GetUniqueId()
        if uid is None or str(uid) == "":
            return None
        name = tl.GetName()
        return {"name": str(name) if name is not None else "?", "id": str(uid)}
    except Exception:
        return None


def sidecar_target(item: Any) -> Dict[str, Optional[str]]:
    """The timeline item and media file a RAW sidecar rewrite would touch.

    Both servers preview `TimelineItem.UpdateSidecar` with this and bind the
    token to it, so a confirmation names the file and cannot be spent on another.
    """
    def _read(fn: Callable[[], Any]) -> Optional[str]:
        try:
            value = fn()
        except Exception:
            return None
        return None if value is None or str(value) == "" else str(value)

    media = None
    try:
        media = item.GetMediaPoolItem()
    except Exception:
        media = None
    return {
        "timeline_item_id": _read(item.GetUniqueId),
        "name": _read(item.GetName),
        "file_path": _read(lambda: media.GetClipProperty("File Path")) if media is not None else None,
    }


def _normalized_timeline_ref(ref: Optional[Dict[str, Any]]) -> Optional[Dict[str, str]]:
    if not isinstance(ref, dict):
        return None
    uid = ref.get("id")
    if uid is None or str(uid) == "":
        return None
    name = ref.get("name")
    return {"name": str(name) if name is not None else "?", "id": str(uid)}


def plain_error(message: str, **fields: Any) -> Dict[str, Any]:
    """Error builder for surfaces with no structured envelope (the granular server).

    Keeps the diagnostic fields the confirm flow relies on — `code` above all, since
    that is what a caller branches on — without inventing an envelope the granular
    tools do not otherwise emit.
    """
    body: Dict[str, Any] = {"success": False, "error": message}
    for key, value in fields.items():
        if value is not None:
            body[key] = value
    return body


class ConfirmTokenStore:
    """Mint, hold and redeem one-time confirmation tokens.

    `required` and `err` are callables rather than values so that a caller can swap
    either at runtime: the compound server's preference lookup is patched by tests
    on the module object, and resolving it per call is what makes that patch visible
    here instead of being captured once at construction.
    """

    def __init__(
        self,
        *,
        err: Callable[..., Dict[str, Any]],
        required: Optional[Callable[[], bool]] = None,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
    ) -> None:
        self._err = err
        self._required = required if required is not None else (lambda: True)
        self.ttl_seconds = ttl_seconds
        self.tokens: Dict[str, Dict[str, Any]] = {}
        # The control panel runs on a threaded HTTP server, so issue/consume/gc can
        # run on concurrent threads. Guard every access so a GC pass cannot race a
        # write and so validate-then-pop stays atomic.
        self.lock = threading.RLock()

    # ── internals ────────────────────────────────────────────────────────────

    def required(self) -> bool:
        """Is the gate switched on right now?"""
        return bool(self._required())

    def fingerprint(self, action: str, params: Optional[Dict[str, Any]]) -> str:
        """Stable hash of (action, params) identifying one specific mutation request."""
        payload = {"action": action, "params": params or {}}
        # Strip the token itself if the caller is echoing it back to us, so the
        # fingerprint of "the request" is the same before and after issuance.
        # Both spellings, not just the snake_case one: `consume` accepts either.
        if isinstance(payload["params"], dict):
            payload["params"] = {
                k: v for k, v in payload["params"].items() if k not in TOKEN_PARAM_KEYS
            }
        try:
            blob = json.dumps(payload, sort_keys=True, default=str)
        except Exception:
            blob = repr(payload)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]

    def gc(self) -> None:
        """Drop expired tokens. Callers may already hold the lock; RLock re-entry is safe."""
        now = time.time()
        with self.lock:
            expired = [t for t, rec in self.tokens.items() if rec.get("expires_at", 0) < now]
            for token in expired:
                self.tokens.pop(token, None)

    # ── the gate ─────────────────────────────────────────────────────────────

    def issue(
        self,
        *,
        action: str,
        params: Optional[Dict[str, Any]],
        preview: Dict[str, Any],
        target_timeline: Optional[Dict[str, Any]] = None,
        target_project: Optional[Dict[str, Any]] = None,
        bound_state: Any = None,
    ) -> Dict[str, Any]:
        """Mint a token and return the pending_user_decision response shape.

        `target_project` ({name, id}) binds the token to the project that was open
        when it was issued: a token is a confirmation of one mutation in one
        project, and the same params can name a different object after a switch.

        `bound_state` binds it to what the preview showed (for a delete, the list
        of items it would remove). `consume` must be handed the same state,
        recomputed then, or it refuses. Actions on Resolve objects or files build it
        with `confirm_targets.frozen`; the refusal then says what changed, and a
        target without a readable id gets no token at all.
        """
        unknown = confirm_targets.unknown_targets(bound_state)
        if isinstance(bound_state, dict) and bound_state.get("timeline_item_id", "") is None:
            unknown.append({"kind": "timeline_item", "id": None, "name": bound_state.get("name")})  # sidecar_target
        # A reference without an id is an object that is open and cannot be identified.
        # No reference at all (None) is a surface that binds none, and stays allowed.
        for kind, ref in (("project", target_project), ("timeline", target_timeline)):
            if isinstance(ref, dict) and _normalized_timeline_ref(ref) is None:
                unknown.append({"kind": kind, "id": None, "name": ref.get("name")})
        if unknown:
            kinds = ", ".join(sorted({str(row["kind"]).replace("_", " ") for row in unknown}))
            return self._err(
                f"{action} would act on something that cannot be identified ({kinds}): its unique id "
                "cannot be read, so a confirmation could not be tied to it; nothing was changed",
                code="TARGET_ID_UNREADABLE",
                category="destructive_blocked",
                retryable=True,
                remediation="Check that Resolve is responding and the project is open, then re-call.",
                state={"unreadable_targets": unknown[:10]},
            )
        token = uuid.uuid4().hex
        expires_at = time.time() + self.ttl_seconds
        bound_timeline = _normalized_timeline_ref(target_timeline)
        bound_project = _normalized_timeline_ref(target_project)
        rec: Dict[str, Any] = {
            "action": action,
            "fingerprint": self.fingerprint(action, params),
            "expires_at": expires_at,
            "issued_at": time.time(),
        }
        if bound_state is not None:
            rec["state_fingerprint"] = _state_fingerprint(bound_state)
            if confirm_targets.is_frozen(bound_state):
                rec["frozen_targets"] = bound_state
        if bound_timeline is not None:
            rec["target_timeline"] = bound_timeline
        if bound_project is not None:
            rec["target_project"] = bound_project
        client = client_session.current_client()
        if client is not None:
            rec["client"] = client
        with self.lock:
            self.gc()
            self.tokens[token] = rec
        body = self._err(
            "This action is destructive. Re-call with confirm_token to proceed.",
            code="CONFIRMATION_REQUIRED",
            category="pending_user_decision",
            retryable=False,
            remediation=(
                f"Re-call {action} with params.confirm_token={token!r}; "
                f"token expires in {self.ttl_seconds}s."
            ),
        )
        body.update({
            "status": "confirmation_required",
            "confirm_token": token,
            "preview": preview,
            **({"bound_targets": confirm_targets.shown(bound_state)}
               if confirm_targets.is_frozen(bound_state) else {}),
            "expires_at_epoch": expires_at,
            "ttl_seconds": self.ttl_seconds,
        })
        if bound_timeline is not None:
            body["target_timeline"] = dict(bound_timeline)
        if bound_project is not None:
            body["target_project"] = dict(bound_project)
        return body

    def consume(
        self,
        *,
        action: str,
        params: Optional[Dict[str, Any]],
        target_timeline: Optional[Dict[str, Any]] = None,
        target_project: Optional[Dict[str, Any]] = None,
        bound_state: Any = None,
    ) -> Optional[Dict[str, Any]]:
        """Redeem a token.

        Returns None when the call may proceed: gating is switched off, or the
        token was valid and has now been spent. Returns an error body otherwise —
        including when no usable token was passed at all. A handler checks
        `token_supplied` first and calls `issue` when it is False, so reaching
        here without a token means a handler skipped its preview; refusing keeps
        that mistake from turning into an unconfirmed mutation.
        """
        if not self.required():
            return None
        token = usable_token(params)
        if token is None:
            if token_supplied(params):
                message = (
                    "confirm_token must be the token string a preview returned; an empty, "
                    "null, false or non-string value confirms nothing"
                )
            else:
                message = "this action needs a confirm_token from its preview"
            return self._invalid_token(action, message)
        current_client = client_session.current_client_id()
        with self.lock:
            self.gc()
            rec = self.tokens.get(token)
            owner = (rec or {}).get("client") or {}
            # A token bound to a client is refused when the caller's client is
            # unknown, too: "cannot tell who is asking" is not "the same client".
            foreign = (
                rec is not None
                and owner.get("id") is not None
                and owner["id"] != current_client
            )
            if not foreign:
                rec = self.tokens.pop(token, None)  # one-time use, atomic with gc
        if foreign:
            # Not popped: the token stays good for the client that was shown the
            # preview. Spending it here would let one client confirm, or burn, a
            # mutation another client's user is still deciding on.
            owner_label = client_session.client_label(owner) or owner.get("id")
            presented = (
                "another client" if current_client is not None
                else "a caller with no identifiable client"
            )
            return self._err(
                f"confirm_token was issued to client {owner_label} of this server and "
                f"presented by {presented}; a client can only confirm a preview it was shown",
                code="CONFIRM_TOKEN_OTHER_CLIENT",
                category="destructive_blocked",
                retryable=False,
                remediation=(
                    f"Re-call {action} without confirm_token to receive a preview and "
                    "a token of your own."
                ),
                state={
                    "issued_to": dict(owner),
                    "presented_by": current_client,
                    "stage": "confirm_token validation",
                },
            )
        if rec is None:
            return self._invalid_token(
                action,
                "confirm_token is invalid, expired, or was issued by a different "
                "server instance (tokens are valid only on the instance that "
                "issued them — e.g. a stdio-server token is not honored by the "
                "networked server).",
            )
        if rec.get("action") != action:
            return self._err(
                f"confirm_token issued for {rec.get('action')!r}, not {action!r}",
                code="CONFIRM_TOKEN_ACTION_MISMATCH",
                category="destructive_blocked",
                retryable=False,
            )
        if rec.get("fingerprint") != self.fingerprint(action, params):
            return self._err(
                "confirm_token does not match the current params",
                code="CONFIRM_TOKEN_FINGERPRINT_MISMATCH",
                category="destructive_blocked",
                retryable=False,
                remediation=(
                    "Either re-issue the token with current params or roll back "
                    "the params change."
                ),
            )
        moved = self._binding_refusal(action, rec, target_timeline, target_project)
        if moved is not None:
            return moved
        expected_state = rec.get("state_fingerprint")
        if expected_state is not None and expected_state != _state_fingerprint(bound_state):
            changes = confirm_targets.describe_change(rec.get("frozen_targets"), bound_state)
            return self._err(
                "what this would change is no longer what the preview listed"
                + (f" ({'; '.join(changes[:5])})" if changes else "") + "; nothing was changed",
                code="CONFIRM_TOKEN_STATE_CHANGED",
                category="destructive_blocked",
                retryable=False,
                remediation=(
                    f"Re-call {action} without confirm_token to see a fresh preview "
                    "of what it would change now."
                ),
                state={"stage": "confirm_token validation", **({"changes": changes[:50]} if changes else {})},
            )
        return None

    def redeemable(
        self,
        params: Optional[Dict[str, Any]],
        *,
        target_project: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Is `consume` certain to refuse this token? False means yes. Does not spend it.

        The destructive wrapper asks this before it archives a timeline, so a call
        that is about to be refused changes nothing at all. It checks only what
        `consume` will see the same way — the value, the token's existence and
        expiry, the client, and a readable project that differs — and never the
        action, params or timeline, which the wrapper cannot read as the handler will. It may say
        True for a token `consume` then refuses (an archive is made for nothing),
        but never False for one `consume` would accept: that would skip the
        archive in front of a real mutation.
        """
        if not self.required():
            return True
        token = usable_token(params)
        if token is None:
            return False
        current_client = client_session.current_client_id()
        with self.lock:
            self.gc()
            rec = self.tokens.get(token)
        if rec is None:
            return False
        owner_id = (rec.get("client") or {}).get("id")
        if owner_id is not None and owner_id != current_client:
            return False
        if _normalized_timeline_ref(target_project) is None:
            return True  # unreadable now may be readable when consume looks
        project_only = {k: v for k, v in rec.items() if k != "target_timeline"}
        return self._binding_refusal("", project_only, None, target_project) is None

    def _invalid_token(self, action: str, message: str) -> Dict[str, Any]:
        return self._err(
            message,
            code="CONFIRM_TOKEN_INVALID",
            category="destructive_blocked",
            retryable=False,
            remediation=(
                f"Re-call {action} without confirm_token on this instance to "
                "receive a fresh token."
            ),
        )

    def _binding_refusal(
        self,
        action: str,
        rec: Dict[str, Any],
        target_timeline: Optional[Dict[str, Any]],
        target_project: Optional[Dict[str, Any]],
    ) -> Optional[Dict[str, Any]]:
        """Refuse when the project or timeline the token was bound to is not the current one.

        A current project or timeline that cannot be read counts as not the same one:
        the token confirmed a change to one particular object, and nothing proves
        that object is the one about to change.
        """
        expected_pr = _normalized_timeline_ref(rec.get("target_project"))
        current_pr = _normalized_timeline_ref(target_project)
        if expected_pr is not None and (current_pr is None or current_pr["id"] != expected_pr["id"]):
            exp_name = expected_pr["name"]
            if current_pr is None:
                message = (
                    f"confirm_token was issued in project {exp_name!r}, but the open project "
                    "cannot be read now; refusing rather than mutating an unknown project"
                )
                remediation = (
                    f"Check that project {exp_name!r} is open and Resolve is responding, "
                    f"then re-call {action} without confirm_token to obtain a fresh token."
                )
            else:
                cur_name = current_pr["name"]
                message = (
                    f"confirm_token was issued in project {exp_name!r}, but {cur_name!r} is "
                    f"open now; refusing rather than mutating {cur_name!r}"
                )
                remediation = (
                    f"Open project {exp_name!r} again, or re-call {action} without "
                    f"confirm_token in {cur_name!r} to obtain a token for it."
                )
            return self._err(
                message,
                code="PROJECT_CHANGED",
                category="busy",
                retryable=False,
                remediation=remediation,
                state={
                    "expected_project": dict(expected_pr),
                    "current_project": dict(current_pr) if current_pr is not None else None,
                    "stage": "confirm_token validation",
                },
            )
        expected_tl = _normalized_timeline_ref(rec.get("target_timeline"))
        current_tl = _normalized_timeline_ref(target_timeline)
        if expected_tl is not None and (current_tl is None or current_tl["id"] != expected_tl["id"]):
            exp_name, exp_id = expected_tl["name"], expected_tl["id"]
            if current_tl is None:
                message = (
                    f"confirm_token was issued for timeline {exp_name!r} (id={exp_id!r}), but "
                    "the current timeline cannot be read now; refusing rather than mutating "
                    "an unknown timeline"
                )
            else:
                cur_name, cur_id = current_tl["name"], current_tl["id"]
                message = (
                    f"confirm_token was issued for timeline {exp_name!r} (id={exp_id!r}), "
                    f"but {cur_name!r} (id={cur_id!r}) is current now; refusing rather than "
                    f"mutating {cur_name!r}"
                )
            return self._err(
                message,
                code="TIMELINE_CHANGED",
                category="busy",
                retryable=False,
                remediation=(
                    f"Switch back to timeline {exp_name!r} (or pass timeline_id={exp_id!r} "
                    f"to pin the call), then re-call {action} without confirm_token to "
                    "obtain a fresh token."
                ),
                state={
                    "expected_timeline": dict(expected_tl),
                    "current_timeline": dict(current_tl) if current_tl is not None else None,
                    "stage": "confirm_token validation",
                },
            )
        return None  # OK to proceed
