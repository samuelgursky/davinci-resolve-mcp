#!/usr/bin/env python3
"""Sync user-facing skills into the installable plugin package.

`.agents/skills/` is the canonical in-repo corpus (and may point at local
`docs/` paths that only resolve inside a checkout). The marketplace plugin at
`plugins/davinci-resolve-mcp/` must ship real copies that work after install
outside this repository:

- exclude maintainer-only skills (see EXCLUDE)
- rewrite repo-relative doc/path references to absolute GitHub blob URLs
- keep sidecar files (e.g. agents/openai.yaml) alongside SKILL.md

    venv/bin/python scripts/agent-rules/sync_plugin_skills.py          # write
    venv/bin/python scripts/agent-rules/sync_plugin_skills.py --check  # verify only

`tests/test_plugin_skills.py` fails the suite when the plugin skills drift or
still contain checkout-only relative paths.
"""

from __future__ import annotations

import argparse
import re
import shutil
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
AGENT_SKILLS = REPO / ".agents" / "skills"
PLUGIN_SKILLS = REPO / "plugins" / "davinci-resolve-mcp" / "skills"

# Never ship in the marketplace plugin:
# - release-check: maintainer-only, for cutting releases of this repository.
# - house-style: a per-project file the agent appends corrections to; in an installed
#   plugin those appends would land in the client's plugin cache and be lost on update.
EXCLUDE = frozenset({"release-check", "house-style"})

GITHUB_BLOB = "https://github.com/samuelgursky/davinci-resolve-mcp/blob/main/"

# Markdown links that already point at a relative docs/resolve-advanced path,
# or at AGENTS.md — rewrite the href to an absolute blob URL.
_MD_LINK_RE = re.compile(
    r"\[([^\]]*)\]\((?:\.\./)*(docs/[^)\s]+|resolve-advanced/[^)\s]+|AGENTS\.md)\)"
)

# Backtick-wrapped repo paths (the common citation style in these skills).
_BACKTICK_PATH_RE = re.compile(
    r"`((?:docs|resolve-advanced)(?:/[^`\s]+)?|AGENTS\.md)`"
)

# Prose "AGENTS.md" that is not already a link or backtick path.
_BARE_AGENTS_RE = re.compile(r"(?<!\[)(?<!`)(?<!/)AGENTS\.md(?!\])(?!`)")


def user_facing_skill_names() -> list[str]:
    names = sorted(
        p.name for p in AGENT_SKILLS.iterdir() if p.is_dir() and p.name not in EXCLUDE
    )
    return names


def rewrite_standalone(text: str) -> str:
    """Make skill body usable with no repo checkout around it."""

    def md_link(m: re.Match[str]) -> str:
        label, rel = m.group(1), m.group(2)
        return f"[{label}]({GITHUB_BLOB}{rel})"

    text = _MD_LINK_RE.sub(md_link, text)

    def backtick(m: re.Match[str]) -> str:
        rel = m.group(1)
        # Plain markdown link (no nested backticks) so scanners stay quiet.
        return f"[{rel}]({GITHUB_BLOB}{rel})"

    text = _BACKTICK_PATH_RE.sub(backtick, text)
    text = _BARE_AGENTS_RE.sub(f"[AGENTS.md]({GITHUB_BLOB}AGENTS.md)", text)
    return text


def has_checkout_only_refs(text: str) -> list[str]:
    """Return leftover relative/checkout-only path citations, if any."""
    hits: list[str] = []
    for m in re.finditer(r"(?<![/\w])((?:\.\./)+(?:docs|resolve-advanced)/[^\s)\]`]+)", text):
        hits.append(m.group(0))
    # Bare backtick docs paths that were not rewritten into markdown links.
    for m in re.finditer(r"`((?:docs|resolve-advanced)(?:/[^`]+)?|AGENTS\.md)`", text):
        hits.append(m.group(0))
    # Relative markdown hrefs into the repo (../docs, docs/, resolve-advanced/).
    for m in re.finditer(r"\]\((?:\.\./)*(?:docs|resolve-advanced)/[^)]+\)", text):
        hits.append(m.group(0))
    return hits


def expected_plugin_text(skill_name: str) -> dict[str, str]:
    """Map relative path under the skill dir → rewritten file contents."""
    src_root = AGENT_SKILLS / skill_name
    out: dict[str, str] = {}
    for path in sorted(src_root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(src_root).as_posix()
        raw = path.read_text(encoding="utf-8")
        out[rel] = rewrite_standalone(raw) if path.suffix.lower() in {".md", ".yaml", ".yml"} else raw
    return out


def run(check_only: bool) -> int:
    problems: list[str] = []

    if PLUGIN_SKILLS.is_symlink():
        problems.append(f"{PLUGIN_SKILLS} is a symlink; it must be a real directory of user-facing skills")
        if check_only:
            for p in problems:
                print("DRIFT: " + p)
            return 1
        PLUGIN_SKILLS.unlink()

    if PLUGIN_SKILLS.exists() and not PLUGIN_SKILLS.is_dir():
        problems.append(f"{PLUGIN_SKILLS} exists but is not a directory")
        if check_only:
            for p in problems:
                print("DRIFT: " + p)
            return 1
        PLUGIN_SKILLS.unlink()

    names = user_facing_skill_names()
    if not names:
        problems.append("no user-facing skills found under .agents/skills")

    expected_dirs = set(names)
    actual_dirs = set()
    if PLUGIN_SKILLS.is_dir():
        actual_dirs = {p.name for p in PLUGIN_SKILLS.iterdir() if p.is_dir()}

    for extra in sorted(actual_dirs - expected_dirs):
        problems.append(f"plugin skill '{extra}' should not ship (not in user-facing set)")
        if not check_only:
            shutil.rmtree(PLUGIN_SKILLS / extra)

    for name in names:
        expected = expected_plugin_text(name)
        dest_root = PLUGIN_SKILLS / name
        for rel, want in expected.items():
            dest = dest_root / rel
            if not dest.exists():
                problems.append(f"skill '{name}': missing {rel}")
                if not check_only:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_text(want, encoding="utf-8")
                continue
            have = dest.read_text(encoding="utf-8")
            if have != want:
                problems.append(f"skill '{name}': {rel} differs from rewritten .agents copy")
                if not check_only:
                    dest.write_text(want, encoding="utf-8")
            leftovers = has_checkout_only_refs(want if not check_only else have)
            for hit in leftovers:
                problems.append(f"skill '{name}'/{rel}: checkout-only ref remains: {hit}")

        # Drop unexpected files inside a shipped skill.
        if dest_root.is_dir():
            for path in sorted(dest_root.rglob("*")):
                if not path.is_file():
                    continue
                rel = path.relative_to(dest_root).as_posix()
                if rel not in expected:
                    problems.append(f"skill '{name}': unexpected file {rel}")
                    if not check_only:
                        path.unlink()

    if problems:
        for p in problems:
            print(("DRIFT: " if check_only else "SYNCED: ") + p)
        return 1 if check_only else 0

    print("plugin skills in sync")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--check", action="store_true", help="verify only; non-zero exit on drift")
    args = ap.parse_args()
    return run(check_only=args.check)


if __name__ == "__main__":
    sys.exit(main())
