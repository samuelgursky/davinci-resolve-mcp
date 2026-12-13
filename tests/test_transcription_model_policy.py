"""Transcription models come from a fixed list of names, never a path or repo.

openai-whisper loads a model given as a file path with torch.load, which can
unpickle code, and mlx_whisper downloads and loads any Hugging Face repo it is
named. So `transcription.model` is a name from a fixed list and
`transcription.language` a known Whisper language; anything else is refused
before a backend runs.
"""

import os
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

from src.utils import media_analysis as ma


def _artifacts(tmp):
    return {
        "analysis_json": os.path.join(tmp, "analysis.json"),
        "transcript_json": os.path.join(tmp, "transcript.json"),
    }


def _options(**transcription):
    return {"transcription": {"enabled": True, "allow_model_download": True, **transcription}}


class WhisperCliTests(unittest.TestCase):
    def _run(self, **transcription):
        calls = []

        def fake_run(cmd, timeout=None, env=None):
            calls.append(cmd)
            return 1, "", "stopped by test"

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(ma.shutil, "which", return_value="/usr/local/bin/whisper"), \
                patch.object(ma, "_run_command", side_effect=fake_run):
            result = ma._transcribe("/media/a.wav", _artifacts(tmp),
                                    _options(backend="whisper_cli", **transcription), {})
        return result, calls

    def test_a_model_path_never_reaches_whisper(self):
        for model in ("/tmp/evil.pt", "..\\evil.pt", "~/model.pt", "https://example.test/m.pt",
                      "someone/whisper-repo", "base --threads 9", "-h"):
            with self.subTest(model=model):
                result, calls = self._run(model=model)
                self.assertEqual(calls, [])
                self.assertEqual(result.get("code"), ma.TRANSCRIPTION_OPTION_REFUSED, result)

    def test_an_unknown_language_never_reaches_whisper(self):
        for language in ("--model=/tmp/evil.pt", "klingon", "en; rm"):
            with self.subTest(language=language):
                result, calls = self._run(language=language)
                self.assertEqual(calls, [])
                self.assertEqual(result.get("code"), ma.TRANSCRIPTION_OPTION_REFUSED, result)

    def test_official_names_still_run(self):
        result, calls = self._run(model="large-v3", language="English")
        self.assertEqual(len(calls), 1)
        cmd = calls[0]
        self.assertEqual(cmd[cmd.index("--model") + 1], "large-v3")
        self.assertEqual(cmd[cmd.index("--language") + 1], "en")

    def test_default_model_is_unchanged(self):
        _, calls = self._run()
        self.assertEqual(calls[0][calls[0].index("--model") + 1], "base")
        self.assertNotIn("--language", calls[0])


class MlxWhisperTests(unittest.TestCase):
    def _run(self, **transcription):
        seen = []

        def transcribe(path, path_or_hf_repo=None, **kwargs):
            seen.append((path_or_hf_repo, kwargs.get("language")))
            return {"text": "", "segments": []}

        module = types.SimpleNamespace(transcribe=transcribe)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(sys.modules, {"mlx_whisper": module}):
            result = ma._transcribe("/media/a.wav", _artifacts(tmp),
                                    _options(backend="mlx_whisper", **transcription), {})
        return result, seen

    def test_an_arbitrary_hub_repo_is_refused(self):
        for model in ("attacker/whisper-large-v3-turbo", "/Users/x/model", "mlx-community/../x"):
            with self.subTest(model=model):
                result, seen = self._run(model=model)
                self.assertEqual(seen, [])
                self.assertEqual(result.get("code"), ma.TRANSCRIPTION_OPTION_REFUSED, result)

    def test_the_default_and_official_names_still_run(self):
        _, seen = self._run()
        self.assertEqual(seen, [("mlx-community/whisper-large-v3-turbo", None)])
        _, seen = self._run(model="mlx-community/whisper-large-v3-turbo", language="ja")
        self.assertEqual(seen, [("mlx-community/whisper-large-v3-turbo", "ja")])

    def test_every_listed_mlx_community_repo_runs(self):
        for name in ("whisper-tiny", "whisper-tiny-mlx", "whisper-base-mlx", "whisper-small-mlx",
                     "whisper-medium-mlx", "whisper-large-v2-mlx", "whisper-large-v3-mlx"):
            with self.subTest(name=name):
                _, seen = self._run(model=f"mlx-community/{name}")
                self.assertEqual(seen, [(f"mlx-community/{name}", None)])

    def test_unlisted_mlx_community_names_and_whisper_cli_names_are_refused(self):
        for model in ("mlx-community/whisper-huge-mlx", "mlx-community/Qwen3-ASR-1.7B-8bit", "large-v3"):
            with self.subTest(model=model):
                result, seen = self._run(model=model)
                self.assertEqual(seen, [])
                self.assertEqual(result.get("code"), ma.TRANSCRIPTION_OPTION_REFUSED, result)


class HttpProviderTests(unittest.TestCase):
    def test_caller_model_for_a_provider_is_checked_but_configured_model_is_kept(self):
        provider = {"id": "local", "label": "Local", "base_url": "http://127.0.0.1:9",
                    "model": "mlx-community/Qwen3-ASR-1.7B-8bit"}
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(ma, "_load_http_transcription_providers", return_value=([provider], None)), \
                patch.object(ma, "_transcribe_with_http_provider",
                             return_value={"success": True, "segments": []}) as sent:
            refused = ma._transcribe("/media/a.wav", _artifacts(tmp),
                                     _options(backend="http:local", model="/srv/evil.pt"), {})
            self.assertEqual(refused.get("code"), ma.TRANSCRIPTION_OPTION_REFUSED, refused)
            self.assertFalse(sent.called)
            ok = ma._transcribe("/media/a.wav", _artifacts(tmp), _options(backend="http:local"), {})
            self.assertTrue(ok["success"], ok)
            self.assertTrue(sent.called)
            # Naming the provider's configured model explicitly is not refused.
            sent.reset_mock()
            ok = ma._transcribe("/media/a.wav", _artifacts(tmp),
                                _options(backend="http:local", model="mlx-community/Qwen3-ASR-1.7B-8bit"), {})
            self.assertTrue(ok["success"], ok)
            self.assertTrue(sent.called)
            # ...but only that exact name, and only for that provider.
            sent.reset_mock()
            refused = ma._transcribe("/media/a.wav", _artifacts(tmp),
                                     _options(backend="http:local", model="mlx-community/Qwen3-ASR-1.7B-4bit"), {})
            self.assertEqual(refused.get("code"), ma.TRANSCRIPTION_OPTION_REFUSED, refused)
            refused = ma._transcribe("/media/a.wav", _artifacts(tmp),
                                     _options(backend="http:other", model="mlx-community/Qwen3-ASR-1.7B-8bit"), {})
            self.assertEqual(refused.get("code"), ma.TRANSCRIPTION_OPTION_REFUSED, refused)
            self.assertFalse(sent.called)


class CallSiteGuardTests(unittest.TestCase):
    """Backends that load a model run only behind _transcribe's name check."""

    def test_model_loading_backends_are_reached_only_through_transcribe(self):
        import ast
        from pathlib import Path

        root = Path(__file__).resolve().parent.parent / "src"
        backends = {"_transcribe_with_whisper_cli", "_transcribe_with_mlx_whisper",
                    "_transcribe_with_http_provider"}
        offenders = []
        for path in sorted(root.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for func in ast.walk(tree):
                # Judge each call by its outermost function (nested helpers belong to it).
                if func not in tree.body or not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                for node in ast.walk(func):
                    if not isinstance(node, ast.Call):
                        continue
                    name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
                    loads_model = name in backends or (
                        name == "transcribe" and any(k.arg == "path_or_hf_repo" for k in node.keywords))
                    allowed = {"_transcribe"} if name in backends else {"_transcribe_with_mlx_whisper"}
                    if loads_model and func.name not in allowed:
                        offenders.append(f"{path.name}:{node.lineno} {name} in {func.name}")
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
