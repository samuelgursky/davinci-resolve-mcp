"""Which optional dependencies the advanced (Node) server has, and how to add each.

The managed install runs `npm install --omit=optional` in resolve-advanced, so a
native build failure cannot break it. The features that need `sharp`,
`better-sqlite3`, `js-yaml` or `pg` then refuse until the dependency is added.
This reports, for each one, whether it is installed, what it turns on, and the
one command that installs it where the advanced server loads it from. The
advanced server's own `capabilities` tool reports the same commands.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Optional

REPO = Path(__file__).resolve().parents[2]

ENABLES = {
    "sharp": "drx grading catalog, conform.verify and conform.qc frame compare, deliverable reframe check",
    "better-sqlite3": "pipeline project DB, project_db and fairlight live Project.db paths, conform lineage DB (not needed on Node 24+)",
    "js-yaml": "pipeline compile from a YAML directory",
    "pg": "Postgres project-library paths",
}


def _declared(advanced: Path) -> Dict[str, str]:
    try:
        data = json.loads((advanced / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    optional = data.get("optionalDependencies")
    return {str(k): str(v) for k, v in optional.items()} if isinstance(optional, dict) else {}


def _installed(advanced: Path, name: str) -> bool:
    """Found where Node looks: the package's own folder and every folder above it."""
    return any((folder / "node_modules" / name / "package.json").is_file()
               for folder in (advanced, *advanced.parents))


def install_command(advanced: Path, name: str, version_range: Optional[str]) -> str:
    spec = f"{name}@{version_range}" if version_range else name
    return f'npm install --no-save --prefix "{advanced}" "{spec}"'


def report(project_dir: Optional[Path] = None) -> Dict[str, Any]:
    advanced = Path(project_dir or REPO) / "resolve-advanced"
    declared = _declared(advanced)
    if not declared:
        return {"present": False, "note": "the advanced server tree is not in this install"}
    deps = {}
    for name, version_range in declared.items():
        deps[name] = {
            "installed": _installed(advanced, name),
            "enables": ENABLES.get(name, ""),
            "install": install_command(advanced, name, version_range),
        }
    return {
        "present": True,
        "package_root": str(advanced),
        "optional": deps,
        "missing": sorted(name for name, entry in deps.items() if not entry["installed"]),
        "install_all_optional": f'npm install --omit=dev --include=optional --prefix "{advanced}"',
    }
