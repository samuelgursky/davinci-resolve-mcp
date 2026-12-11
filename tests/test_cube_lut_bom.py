"""A 3D .cube saved with a UTF-8 byte-order mark must still be readable.

Notepad and many Windows tools write a BOM at the start of a UTF-8 file.
read_cube decoded with plain utf-8, so the BOM stayed glued to the first
keyword: `\\ufeffTITLE "look"` matched no header and was refused as a data row
("expected 3 values, got 2"), and a file starting with LUT_3D_SIZE lost its
size line. Neither the summary nor the attenuation tool could open the LUT.
"""
import os
import tempfile
import unittest
from unittest.mock import patch

from src.utils import cube_lut, lut_files

CUBE = """TITLE "look"
LUT_3D_SIZE 2
0.0 0.0 0.0
1.0 0.0 0.0
0.0 1.0 0.0
1.0 1.0 0.0
0.0 0.0 1.0
1.0 0.0 1.0
0.0 1.0 1.0
1.0 1.0 1.0
"""


class ByteOrderMarkTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.addCleanup(self._tmp.cleanup)
        patcher = patch.object(lut_files, "master_lut_dir", return_value=self.root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, relative, text):
        path = os.path.join(self.root, relative)
        with open(path, "w", encoding="utf-8-sig") as handle:
            handle.write(text)
        return path

    def test_title_first_cube_with_a_bom_reads(self):
        path = self.write("bom.cube", CUBE)
        cube = cube_lut.read_cube(path)
        self.assertEqual(cube["title"], "look")
        self.assertEqual(cube["size"], 2)
        self.assertEqual(cube["table"].shape, (8, 3))

    def test_size_first_cube_with_a_bom_reads(self):
        path = self.write("bom.cube", CUBE.split("\n", 1)[1])
        self.assertEqual(cube_lut.read_cube(path)["size"], 2)

    def test_summary_parses_a_cube_with_a_bom(self):
        self.write("bom.cube", CUBE)
        summary = lut_files.read_lut_summary("bom.cube")
        self.assertTrue(summary["parsed"])
        self.assertEqual(summary["size"], 2)


if __name__ == "__main__":
    unittest.main()
