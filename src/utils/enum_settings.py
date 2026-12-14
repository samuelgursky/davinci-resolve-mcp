"""Build a settings dict whose keys, and some values, are Resolve constants."""

from typing import Any, Dict, Optional, Tuple

from src.utils.resolve_probe import api_constant


class Constant(str):
    """A value given by the name of a Resolve constant."""


def enum_settings(resolve_obj: Any, named: Dict[str, Any]) -> Tuple[Optional[Dict[Any, Any]], Optional[Dict[str, Any]]]:
    """({constant: value}, None), or (None, error).

    A constant reads None on a build without it, and on 19.1.3 until a media pool or a
    timeline was read in this session. Under a None key Resolve ignores the setting.
    """
    settings: Dict[Any, Any] = {}
    for key, value in named.items():
        constant = api_constant(resolve_obj, key)
        wanted = api_constant(resolve_obj, value) if isinstance(value, Constant) else value
        if constant is None or (wanted is None and isinstance(value, Constant)):
            return None, {"success": False, "error": (
                f"This Resolve does not offer {key if constant is None else value}. Open a timeline and try "
                "again; if the message stays, this build does not have the setting.")}
        settings[constant] = wanted
    return settings, None
