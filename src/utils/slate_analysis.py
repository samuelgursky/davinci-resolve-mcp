"""Run Resolve's slate analysis with the marker colour it accepts.

`AnalyzeForSlate` takes a `resolve.MARKER_*` constant. A colour name was reported to
return False with no reason on Studio 21.2.1.7, where the constant worked on the same
clip (issue #445). Some builds do not have the constants (measured on 21.0.2.4); there
the name is still passed, and a False says why it may have failed.
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from src.utils.resolve_probe import api_constant, has_method


def marker_constant(resolve: Any, color: str) -> Optional[float]:
    """The `resolve.MARKER_*` value for a colour name, or None when this build has none."""
    try:
        value = api_constant(resolve, f"MARKER_{color.upper()}")
    except Exception:
        return None
    # A bridge handle can answer any attribute name with a callable, so take only numbers.
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    return None


def _extras(resolve: Any) -> Any:
    """What Resolve says about its Extras packages (21.2+), or None."""
    try:
        if resolve is not None and has_method(resolve, "GetExtrasPackages"):
            return resolve.GetExtrasPackages()
    except Exception:
        pass
    return None


def analyze(target: Any, resolve: Any, color: str) -> Tuple[Any, Dict[str, Any]]:
    """Start slate analysis on a clip or folder. Returns Resolve's own answer and the
    extra fields that explain a False."""
    constant = marker_constant(resolve, color)
    returned = target.AnalyzeForSlate(color if constant is None else constant)
    if returned:
        return returned, {}
    if constant is None:
        reason = (f"Resolve returned False with no reason. This build has no resolve.MARKER_{color.upper()} "
                  "constant, so the colour name was sent, which Resolve may not accept.")
    else:
        reason = ("Resolve returned False with no reason. Check in the Extras Download Manager that "
                  "AI Slate ID and AI IntelliSearch - Faster are installed.")
    details: Dict[str, Any] = {"error": reason}
    extras = _extras(resolve)
    if extras:
        details["extras_packages"] = extras
    return returned, details
