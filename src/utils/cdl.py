"""CDL normalization helpers shared by compound and granular servers."""

import math
from typing import Any, Dict, List, Tuple

_CDL_KEY_ALIASES = {
    "nodeindex": "NodeIndex",
    "node_index": "NodeIndex",
    "slope": "Slope",
    "offset": "Offset",
    "power": "Power",
    "saturation": "Saturation",
}


def canonicalize_cdl_keys(cdl: Any) -> Any:
    """Canonicalize lowercase/snake_case CDL keys to Resolve's PascalCase keys."""
    if not isinstance(cdl, dict):
        return cdl
    out: Dict[str, Any] = {}
    for key, value in cdl.items():
        canonical = _CDL_KEY_ALIASES.get(str(key).lower(), key)
        if canonical not in out or key == canonical:
            out[canonical] = value
    return out


def normalize_cdl_payload(cdl: Any) -> Any:
    """Resolve's SetCDL expects strings like ``"1.0 1.0 1.0"`` instead of arrays."""
    if not isinstance(cdl, dict):
        return cdl
    canonical_cdl = canonicalize_cdl_keys(cdl)
    out: Dict[str, Any] = {}
    for key, value in canonical_cdl.items():
        if isinstance(value, (list, tuple)):
            out[key] = " ".join(str(item) for item in value)
        elif isinstance(value, bool):
            out[key] = str(value)
        elif isinstance(value, (int, float)):
            out[key] = str(value)
        else:
            out[key] = value
    return out


def _finite(value: Any) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(value)
    return number


def check_cdl_payload(cdl: Dict[str, Any]) -> Tuple[List[str], Dict[str, Any]]:
    """(errors, normalized payload). A key left out is neutral; a null or non-number is an error."""
    cdl = canonicalize_cdl_keys(cdl)
    errors = []
    node_index = cdl.get("NodeIndex", 1)
    if isinstance(node_index, bool):
        errors.append("NodeIndex must be an integer")
    else:
        try:
            node_index = int(node_index)
            if node_index < 1:
                errors.append("NodeIndex must be >= 1")
        except (TypeError, ValueError, OverflowError):
            errors.append("NodeIndex must be an integer")
    normalized = dict(cdl)
    normalized["NodeIndex"] = node_index
    for key in ("Slope", "Offset", "Power"):
        value = cdl.get(key, [1.0, 1.0, 1.0] if key != "Offset" else [0.0, 0.0, 0.0])
        if isinstance(value, str):
            parts = value.split()
        elif isinstance(value, (list, tuple)):
            parts = list(value)
        else:
            errors.append(f"{key} must be a 3-value list or space-separated string")
            continue
        if len(parts) != 3:
            errors.append(f"{key} must contain exactly 3 values")
            continue
        try:
            normalized[key] = [_finite(part) for part in parts]
        except (TypeError, ValueError, OverflowError):
            errors.append(f"{key} values must be finite numbers")
    saturation = cdl.get("Saturation", 1.0)
    try:
        normalized["Saturation"] = _finite(saturation)
    except (TypeError, ValueError, OverflowError):
        errors.append("Saturation must be a finite number")
    return errors, normalized
