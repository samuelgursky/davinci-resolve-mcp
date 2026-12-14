"""The Node dependencies are declared twice and locked twice; all four must agree.

The advanced server's runtime dependencies are listed in the root
`package.json` (what `npm install davinci-resolve-mcp` and `npx` install, hoisted
to the package root) and again in `resolve-advanced/package.json` (what the
managed install provisions under `resolve-advanced/`). Nothing made the two
agree, and they had drifted: the root asked for `@modelcontextprotocol/sdk
^1.30.0` and `fast-xml-parser ^5.11.2`, the advanced manifest for `^1.32.2` and
`^5.12.1`. Which one a user got depended on how they installed.

And the managed install ran `npm install` with no lockfile beside the manifest,
because `resolve-advanced/package-lock.json` was not in the published package,
so every machine resolved the ranges for itself.
"""

import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.packed_install_smoke import packed_entry  # noqa: E402

BLOCKS = ("dependencies", "optionalDependencies")


def _load(relative):
    return json.loads((ROOT / relative).read_text(encoding="utf-8"))


class NodeDependencyManifestTest(unittest.TestCase):

    def test_both_manifests_declare_the_same_runtime_dependencies(self):
        root, advanced = _load("package.json"), _load("resolve-advanced/package.json")
        for block in BLOCKS:
            with self.subTest(block=block):
                self.assertEqual(
                    root.get(block, {}), advanced.get(block, {}),
                    f"package.json and resolve-advanced/package.json disagree on {block}; "
                    "change both, then regenerate both lockfiles")

    def test_the_advanced_lockfile_tracks_its_manifest(self):
        # `npm ci` refuses outright when these differ, and `npm install` quietly
        # rewrites the lock on the user's machine, which is the drift this file
        # is shipped to prevent.
        manifest = _load("resolve-advanced/package.json")
        locked = _load("resolve-advanced/package-lock.json")["packages"][""]
        for block in BLOCKS + ("devDependencies",):
            with self.subTest(block=block):
                self.assertEqual(
                    manifest.get(block, {}), locked.get(block, {}),
                    f"resolve-advanced/package-lock.json is stale for {block}; from resolve-advanced "
                    "run: npm install --package-lock-only")

    def test_the_advanced_lockfile_is_published(self):
        npm = shutil.which("npm")
        if npm is None:
            self.skipTest("needs npm")
        proc = subprocess.run(
            [npm, "pack", "--dry-run", "--json", "--ignore-scripts"],
            cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL, timeout=300, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr[-600:])
        packed = {entry["path"] for entry in packed_entry(proc.stdout)["files"]}
        self.assertIn("resolve-advanced/package-lock.json", packed)
        self.assertIn("resolve-advanced/package.json", packed)


if __name__ == "__main__":
    unittest.main()
