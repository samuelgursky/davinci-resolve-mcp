"""Settings that only the operator may weaken: one table, checked by the writers.

Safe mode, confirm tokens, the audit and operation logs, automatic updates and
the analysis folder decide what every later tool call is allowed to do. If an
MCP caller could change them, one prompt-injected call could switch the guards
off for the rest of the session and beyond (GHSA-3rvw-8897-xq63). So a change
that weakens one of them is refused unless it comes from the operator:

- the person editing the preferences file or the server's environment,
- the installer (`python install.py --update-policy ...`),
- the local control panel's settings routes, which run inside
  :func:`operator_context`.

Turning a protection ON through a tool stays allowed. The writers
(`_write_media_analysis_preferences` in src/server.py and
`update_check.set_update_mode`) call :func:`media_preference_violations` /
:func:`update_mode_violation` on every write and raise
:class:`OperatorOnlyChange` when a non-operator write would weaken something.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import os
from typing import Any, Callable, Dict, Iterator, List, Optional

from src.utils.bool_params import coerce_bool

_OPERATOR: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "resolve_mcp_operator", default=False)


@contextlib.contextmanager
def operator_context() -> Iterator[None]:
    """Mark the enclosed writes as made by the operator.

    Never entered on an MCP request path: only the installer and the control
    panel's settings routes use it (a guard test pins the call sites).
    """
    token = _OPERATOR.set(True)
    try:
        yield
    finally:
        _OPERATOR.reset(token)


def is_operator() -> bool:
    return _OPERATOR.get()


class OperatorOnlyChange(Exception):
    """A non-operator write tried to weaken an operator-only setting."""

    def __init__(self, violations: List[Dict[str, Any]]) -> None:
        self.violations = violations
        super().__init__(refusal_message(violations))


def _section(prefs: Any, name: str) -> Dict[str, Any]:
    value = prefs.get(name) if isinstance(prefs, dict) else None
    return value if isinstance(value, dict) else {}


def _confirm_tokens_on(raw: Any) -> bool:
    # Same reading as confirm_tokens.gate_required_from: default on, and only
    # these strings count as off.
    if raw is None:
        return True
    if isinstance(raw, str):
        return raw.strip().lower() not in {"0", "false", "no", "off"}
    return bool(raw)


def _path_text(raw: Any) -> Optional[str]:
    if not isinstance(raw, str) or not raw.strip():
        return None
    return os.path.realpath(os.path.abspath(os.path.expanduser(raw)))


def analysis_root_problem(path: Any, *, approved: Any = None) -> Optional[str]:
    """Why a caller may not choose this analysis folder, or None when it may.

    Allowed are the default analysis root, the one the operator prefers
    (`approved`), and any folder a tool output may go to.
    """
    target = _path_text(path)
    if target is None:
        return "analysis_root must be a non-empty path"
    from src.utils import media_analysis, output_paths

    for root in (str(media_analysis.default_analysis_root()), approved):
        root = _path_text(root)
        if root and output_paths.is_inside(root, target):
            return None
    try:
        output_paths.confine_output_path(target, field="analysis_root", kind="dir")
    except output_paths.OutputPathRefused as exc:
        return str(exc)
    return None


def analysis_root_allowed(path: Any) -> bool:
    """May a caller choose this analysis folder? Inside an output root or the default analysis root."""
    return analysis_root_problem(path) is None


def _bool_weakened(default: bool,
                   read: Optional[Callable[[Any], bool]] = None) -> Callable[[Any, Any], bool]:
    reader = read or (lambda raw: coerce_bool(raw, default))
    return lambda before, after: reader(before) and not reader(after)


def _path_changed(before: Any, after: Any) -> bool:
    return _path_text(before) != _path_text(after)


def _analysis_root_weakened(before: Any, after: Any) -> bool:
    target = _path_text(after)
    if target is None or target == _path_text(before):
        return False
    return not analysis_root_allowed(target)


#: The operator-only settings in the media-analysis preferences file.
#: (section or None, key, weakened(before_raw, after_raw), what a caller may do, env var)
MEDIA_PREFERENCE_RULES = (
    ("destructive", "safe_mode", _bool_weakened(False), "switch it on", None),
    ("destructive", "require_confirm_token", _bool_weakened(True, _confirm_tokens_on),
     "switch it on", None),
    ("destructive", "audit_log", _bool_weakened(True), "switch it on", None),
    ("destructive", "operation_log", _bool_weakened(True), "switch it on", None),
    ("destructive", "audit_log_path", _path_changed, "nothing", "RESOLVE_MCP_AUDIT_LOG_FILE"),
    ("destructive", "operation_log_path", _path_changed, "nothing",
     "RESOLVE_MCP_OPERATION_LOG_FILE"),
    (None, "preferred_analysis_root", _analysis_root_weakened,
     "choose a folder inside the output roots or the default analysis folder",
     "DAVINCI_RESOLVE_MCP_ANALYSIS_ROOT"),
)


def _get(prefs: Any, section: Optional[str], key: str) -> Any:
    holder = _section(prefs, section) if section else (prefs if isinstance(prefs, dict) else {})
    return holder.get(key)


def _violation(setting: str, current: Any, requested: Any, *, file: str, file_key: List[str],
               allowed: str, env: Optional[str]) -> Dict[str, Any]:
    return {
        "setting": setting,
        "current": current,
        "requested": requested,
        "file": file,
        "file_key": file_key,
        "caller_may": allowed,
        "env": env,
    }


def media_preference_violations(before: Any, after: Any, *, path: str) -> List[Dict[str, Any]]:
    """Operator-only changes between two media-analysis preference payloads."""
    found: List[Dict[str, Any]] = []
    for section, key, weakened, allowed, env in MEDIA_PREFERENCE_RULES:
        old, new = _get(before, section, key), _get(after, section, key)
        if weakened(old, new):
            setting = f"{section}.{key}" if section else key
            found.append(_violation(
                setting, old, new, file=path,
                file_key=[section, key] if section else [key], allowed=allowed, env=env))
    return found


def update_mode_violation(before_mode: Any, after_mode: Any, *, path: str) -> Optional[Dict[str, Any]]:
    """Switching automatic updates on is operator-only; every other mode is not."""
    if after_mode == "auto" and before_mode != "auto":
        return _violation(
            "updates.mode", before_mode, "auto", file=path, file_key=["update_mode"],
            allowed="choose prompt, notify or never", env="DAVINCI_RESOLVE_MCP_UPDATE_MODE")
    return None


def check(violations: List[Dict[str, Any]]) -> None:
    """Raise unless the operator is writing or nothing operator-only changed."""
    if violations and not is_operator():
        raise OperatorOnlyChange(violations)


def _how_to(v: Dict[str, Any]) -> str:
    keys = v["file_key"]
    if len(keys) == 2:
        snippet = json.dumps({keys[0]: {keys[1]: v["requested"]}})
    else:
        snippet = json.dumps({keys[0]: v["requested"]})
    text = f"{v['setting']}: edit {v['file']} and set {snippet}"
    if v["setting"] == "updates.mode":
        text += ", or run `python install.py --update-policy auto`"
    if v.get("env"):
        text += f", or set {v['env']} in the server's environment"
    return text + "."


def refusal_message(violations: List[Dict[str, Any]]) -> str:
    names = ", ".join(v["setting"] for v in violations)
    return (
        f"Refusing to change operator-only settings through an MCP tool: {names}. "
        "Nothing was changed."
    )


def refusal_remediation(violations: List[Dict[str, Any]]) -> str:
    lines = [_how_to(v) for v in violations]
    allowed = "; ".join(f"{v['setting']}: a tool may {v['caller_may']}" for v in violations)
    return (
        "These protect every later call, so only you (the operator) can weaken them. "
        + " ".join(lines)
        + f" ({allowed}.)"
    )
