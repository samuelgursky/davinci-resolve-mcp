"""Synthetic media fixtures must be the same media on every run.

Some ffmpeg lavfi sources pick a random seed unless one is given, and for
`gradients` the seed changes the ramp's geometry, not just its noise. A test
measured against an unpinned source is measured against a different fixture
every run, which is how an end-to-end grade test came to fail once on CI while
passing every other run. This scans the test and script sources for those
generators and requires an explicit seed.
"""

import os
import re
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCAN_DIRS = ("tests", "scripts", os.path.join("resolve-advanced", "test"))
SCAN_EXTS = (".py", ".mjs", ".js")

# lavfi sources whose output depends on a seed that defaults to random (-1).
SEEDED_SOURCES = ("gradients", "anoisesrc", "cellauto", "life", "sierpinski")
_SOURCE = re.compile(r"\b(" + "|".join(SEEDED_SOURCES) + r")=([^\"'\s,;\]]*)")


def unseeded_uses():
    found = []
    for rel in SCAN_DIRS:
        root = os.path.join(REPO, rel)
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in ("node_modules", "__pycache__")]
            for name in filenames:
                if not name.endswith(SCAN_EXTS):
                    continue
                path = os.path.join(dirpath, name)
                if os.path.abspath(path) == os.path.abspath(__file__):
                    continue  # its own self-test strings are unseeded on purpose
                with open(path, encoding="utf-8", errors="replace") as handle:
                    for lineno, line in enumerate(handle, 1):
                        for match in _SOURCE.finditer(line):
                            if not re.search(r"(^|:)seed=", match.group(2)):
                                found.append(f"{os.path.relpath(path, REPO)}:{lineno}: {match.group(0)}")
    return found


class FixtureSeedTest(unittest.TestCase):
    def test_every_seeded_lavfi_source_pins_its_seed(self):
        self.assertEqual(unseeded_uses(), [], "add an explicit :seed=N to each of these")

    def test_the_scan_catches_an_unseeded_source(self):
        """The guard has to fire on the shape it exists for, or it guards nothing."""
        self.assertTrue(_SOURCE.search('"gradients=s=8x8:c0=0x000000:d=1"'))
        match = _SOURCE.search('"gradients=s=8x8:d=1"')
        self.assertFalse(re.search(r"(^|:)seed=", match.group(2)))
        match = _SOURCE.search('"gradients=s=8x8:d=1:seed=4"')
        self.assertTrue(re.search(r"(^|:)seed=", match.group(2)))


if __name__ == "__main__":
    unittest.main()
