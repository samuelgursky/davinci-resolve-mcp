"""The packed-install smoke check must pass on this tree and fail on a gutted one.

`scripts/packed_install_smoke.py` installs from the npm tarball rather than the
checkout. A check like that is only worth running if it can fail, so alongside
the passing run this removes one thing from an unpacked package at a time and
asserts the script notices.
"""

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from scripts import packed_install_smoke as smoke  # noqa: E402

NODE = smoke.find_node()


class NpmPackOutputTest(unittest.TestCase):
    """npm 11 prints a list of packages, npm 12 an object keyed by name (#458)."""

    ENTRY = {"name": "pkg", "version": "1.2.3", "filename": "pkg-1.2.3.tgz", "shasum": "ab",
             "files": [{"path": "package.json"}]}

    def outputs(self):
        return json.dumps([self.ENTRY]), json.dumps({"pkg": self.ENTRY})

    def test_both_shapes_give_the_package(self):
        for output in self.outputs():
            self.assertEqual(smoke.packed_entry(output), self.ENTRY)

    @unittest.skipIf(NODE is None, "needs Node")
    def test_the_publish_workflow_reads_both_shapes(self):
        workflow = (PROJECT_ROOT / ".github/workflows/npm-publish.yml").read_text(encoding="utf-8")
        snippet = workflow.split("node -e '", 1)[1].split("' \"", 1)[0]
        for output in self.outputs():
            with tempfile.TemporaryDirectory() as tmp:
                pack_json = Path(tmp) / "pack.json"
                pack_json.write_text(output, encoding="utf-8")
                proc = subprocess.run([NODE, "-e", snippet, str(pack_json)], capture_output=True,
                                      text=True, timeout=60, check=False)
            self.assertEqual(proc.stdout, "name=pkg\nversion=1.2.3\ntarball=pkg-1.2.3.tgz\nshasum=ab\n", proc.stderr)


@unittest.skipIf(NODE is None or shutil.which("npm") is None, "needs npm and Node >= 20.9")
class PackedInstallSmokeTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        work = Path(cls._tmp.name)
        cls.package = smoke.unpack(smoke.pack(work), work / "unpacked")
        cls.expected = smoke.checkout_topic_count()

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def _run(self, package):
        with tempfile.TemporaryDirectory() as tmp:
            # --no-deps equivalent: the Node dependency install needs the network.
            return smoke.run_checks(package, Path(tmp) / "managed", NODE,
                                    provision=False, expected_topics=self.expected)

    def _gutted(self, tmp, relative):
        copy = Path(tmp) / "package"
        shutil.copytree(self.package, copy)
        target = copy / relative
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()
        return copy

    def test_the_packed_package_installs_whole(self):
        self.assertEqual(self._run(self.package), [])

    def test_a_package_without_the_skills_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            failures = self._run(self._gutted(tmp, ".agents"))
        self.assertTrue(any("knowledge corpus" in failure for failure in failures), failures)
        self.assertTrue(any("serves no workflow skills" in failure for failure in failures), failures)

    def test_a_package_missing_one_skill_fails_on_the_count_alone(self):
        # The corpus directory is still there and the sampled skill still
        # resolves, so only the comparison with the checkout can notice.
        with tempfile.TemporaryDirectory() as tmp:
            failures = self._run(self._gutted(tmp, ".agents/skills/resolve-audio"))
        self.assertEqual(len(failures), 1, failures)
        self.assertIn("knowledge topics; the checkout serves", failures[0])

    def test_a_requirements_file_that_only_mentions_pyaaf2_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "package"
            shutil.copytree(self.package, copy)
            (copy / "requirements.txt").write_text(
                "# pyaaf2 used to be required here\nmcp[cli]>=1.30,<2\n", encoding="utf-8")
            failures = self._run(copy)
        self.assertTrue(any("no longer requires pyaaf2" in failure for failure in failures), failures)

    def test_a_package_without_requirements_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            failures = self._run(self._gutted(tmp, "requirements.txt"))
        self.assertTrue(any("requirements.txt" in failure for failure in failures), failures)

    def test_a_package_without_the_advanced_lockfile_fails(self):
        # Without it the managed install resolves the advanced server's
        # dependency ranges fresh on each machine.
        with tempfile.TemporaryDirectory() as tmp:
            failures = self._run(self._gutted(tmp, "resolve-advanced/package-lock.json"))
        self.assertEqual(len(failures), 1, failures)
        self.assertIn("package-lock.json did not reach the managed install", failures[0])

    def test_the_command_line_exits_non_zero_on_a_gutted_package(self):
        with tempfile.TemporaryDirectory() as tmp:
            gutted = self._gutted(tmp, ".agents")
            proc = subprocess.run(
                [sys.executable, str(PROJECT_ROOT / "scripts" / "packed_install_smoke.py"),
                 "--no-deps", "--package-dir", str(gutted)],
                capture_output=True, text=True, timeout=300, check=False)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("FAIL:", proc.stderr)


class HandshakeParsingTest(unittest.TestCase):
    """Stdout is the JSON-RPC channel; the reader must not forgive noise on it."""

    INIT = '{"jsonrpc":"2.0","id":1,"result":{"serverInfo":{"name":"x"}}}'
    TOOLS = '{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"drp"}]}}'

    def test_a_clean_exchange_passes(self):
        tools, problems = smoke.parse_handshake(self.INIT + "\n" + self.TOOLS + "\n")
        self.assertEqual(problems, [])
        self.assertEqual(len(tools), 1)

    def test_a_banner_on_stdout_fails(self):
        _, problems = smoke.parse_handshake("starting up...\n" + self.INIT + "\n" + self.TOOLS + "\n")
        self.assertTrue(any("non-JSON" in problem for problem in problems), problems)

    def test_a_missing_initialize_reply_fails(self):
        _, problems = smoke.parse_handshake(self.TOOLS + "\n")
        self.assertTrue(any("initialize" in problem for problem in problems), problems)

    def test_an_empty_tool_list_fails(self):
        _, problems = smoke.parse_handshake(
            self.INIT + '\n{"jsonrpc":"2.0","id":2,"result":{"tools":[]}}\n')
        self.assertTrue(any("tools/list" in problem for problem in problems), problems)


if __name__ == "__main__":
    unittest.main()
