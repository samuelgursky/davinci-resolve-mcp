"""setup and the installer name the exact command for each optional advanced dependency.

The managed install omits the advanced server's optional dependencies, so the
features that need them refuse until one is added. The command must target the
directory the advanced server loads from, at the range package.json declares.
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from src.utils import advanced_optional  # noqa: E402


def _tree(root: Path, installed=()):
    advanced = root / "resolve-advanced"
    advanced.mkdir()
    (advanced / "package.json").write_text(json.dumps({
        "optionalDependencies": {"sharp": "^1.0.0", "better-sqlite3": "^2.0.0", "js-yaml": "^3.0.0", "pg": "^4.0.0"},
    }), encoding="utf-8")
    for name in installed:
        mod = advanced / "node_modules" / name
        mod.mkdir(parents=True)
        (mod / "package.json").write_text("{}", encoding="utf-8")
    return advanced


class AdvancedOptionalDepsTest(unittest.TestCase):

    def test_reports_what_is_missing_with_the_exact_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            advanced = _tree(Path(tmp), installed=("js-yaml",))
            out = advanced_optional.report(Path(tmp))
        self.assertTrue(out["present"])
        self.assertEqual(out["missing"], ["better-sqlite3", "pg", "sharp"])
        self.assertTrue(out["optional"]["js-yaml"]["installed"])
        self.assertEqual(out["optional"]["sharp"]["install"],
                         f'npm install --no-save --prefix "{advanced}" "sharp@^1.0.0"')
        self.assertIn("--include=optional", out["install_all_optional"])
        self.assertIn(f'--prefix "{advanced}"', out["install_all_optional"])
        for name in ("sharp", "better-sqlite3", "js-yaml", "pg"):
            self.assertTrue(out["optional"][name]["enables"], name)

    def test_a_hoisted_module_counts_as_installed(self):
        with tempfile.TemporaryDirectory() as tmp:
            _tree(Path(tmp))
            hoisted = Path(tmp) / "node_modules" / "pg"
            hoisted.mkdir(parents=True)
            (hoisted / "package.json").write_text("{}", encoding="utf-8")
            out = advanced_optional.report(Path(tmp))
        self.assertTrue(out["optional"]["pg"]["installed"])

    def test_no_advanced_tree_says_so(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = advanced_optional.report(Path(tmp))
        self.assertFalse(out["present"])

    def test_the_real_tree_matches_package_json(self):
        declared = json.loads((PROJECT_ROOT / "resolve-advanced" / "package.json").read_text(encoding="utf-8"))
        out = advanced_optional.report(PROJECT_ROOT)
        self.assertEqual(sorted(out["optional"]), sorted(declared["optionalDependencies"]))
        self.assertEqual(sorted(advanced_optional.ENABLES), sorted(declared["optionalDependencies"]))

    def test_setup_schema_carries_the_report(self):
        from src import server
        out = server.setup("schema", {})
        self.assertIn("advanced_optional_dependencies", out)
        self.assertIn("install_all_optional", out["advanced_optional_dependencies"])


if __name__ == "__main__":
    unittest.main()
