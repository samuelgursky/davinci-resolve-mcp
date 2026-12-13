"""The transcription model and language names a caller may choose.

A Whisper model given as a file path is loaded with torch.load, which can
unpickle code, and mlx_whisper downloads and loads whatever Hugging Face repo
it is named. So a caller picks a model by name from these fixed lists; a path,
URL or other repo is refused. An HTTP provider's own configured model is the
operator's choice, so a caller naming it exactly is accepted too.
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

# openai-whisper's `whisper.available_models()`.
OPENAI_WHISPER_MODELS = frozenset({
    "tiny.en", "tiny", "base.en", "base", "small.en", "small",
    "medium.en", "medium", "large-v1", "large-v2", "large-v3", "large",
    "large-v3-turbo", "turbo",
})

# mlx-community's converted Whisper repos (verified to exist); the turbo one
# is this server's default.
MLX_WHISPER_DEFAULT_MODEL = "mlx-community/whisper-large-v3-turbo"
MLX_WHISPER_MODELS = frozenset(f"mlx-community/{name}" for name in (
    "whisper-tiny", "whisper-tiny-mlx", "whisper-base-mlx", "whisper-small-mlx",
    "whisper-medium-mlx", "whisper-large-v2-mlx", "whisper-large-v3-mlx",
    "whisper-large-v3-turbo",
))

# Whisper's language codes and names (whisper.tokenizer.LANGUAGES), plus the
# aliases whisper itself accepts (TO_LANGUAGE_CODE).
WHISPER_LANGUAGES: Dict[str, str] = {
    "en": "english", "zh": "chinese", "de": "german", "es": "spanish", "ru": "russian",
    "ko": "korean", "fr": "french", "ja": "japanese", "pt": "portuguese", "tr": "turkish",
    "pl": "polish", "ca": "catalan", "nl": "dutch", "ar": "arabic", "sv": "swedish",
    "it": "italian", "id": "indonesian", "hi": "hindi", "fi": "finnish", "vi": "vietnamese",
    "he": "hebrew", "uk": "ukrainian", "el": "greek", "ms": "malay", "cs": "czech",
    "ro": "romanian", "da": "danish", "hu": "hungarian", "ta": "tamil", "no": "norwegian",
    "th": "thai", "ur": "urdu", "hr": "croatian", "bg": "bulgarian", "lt": "lithuanian",
    "la": "latin", "mi": "maori", "ml": "malayalam", "cy": "welsh", "sk": "slovak",
    "te": "telugu", "fa": "persian", "lv": "latvian", "bn": "bengali", "sr": "serbian",
    "az": "azerbaijani", "sl": "slovenian", "kn": "kannada", "et": "estonian", "mk": "macedonian",
    "br": "breton", "eu": "basque", "is": "icelandic", "hy": "armenian", "ne": "nepali",
    "mn": "mongolian", "bs": "bosnian", "kk": "kazakh", "sq": "albanian", "sw": "swahili",
    "gl": "galician", "mr": "marathi", "pa": "punjabi", "si": "sinhala", "km": "khmer",
    "sn": "shona", "yo": "yoruba", "so": "somali", "af": "afrikaans", "oc": "occitan",
    "ka": "georgian", "be": "belarusian", "tg": "tajik", "sd": "sindhi", "gu": "gujarati",
    "am": "amharic", "yi": "yiddish", "lo": "lao", "uz": "uzbek", "fo": "faroese",
    "ht": "haitian creole", "ps": "pashto", "tk": "turkmen", "nn": "nynorsk", "mt": "maltese",
    "sa": "sanskrit", "lb": "luxembourgish", "my": "myanmar", "bo": "tibetan", "tl": "tagalog",
    "mg": "malagasy", "as": "assamese", "tt": "tatar", "haw": "hawaiian", "ln": "lingala",
    "ha": "hausa", "ba": "bashkir", "jw": "javanese", "su": "sundanese", "yue": "cantonese",
}
_LANGUAGE_ALIASES = {
    "burmese": "my", "valencian": "ca", "flemish": "nl", "haitian": "ht",
    "letzeburgesch": "lb", "pushto": "ps", "panjabi": "pa", "moldavian": "ro",
    "moldovan": "ro", "sinhalese": "si", "castilian": "es", "mandarin": "zh",
}
_LANGUAGE_CODES = {
    **{code: code for code in WHISPER_LANGUAGES},
    **{name: code for code, name in WHISPER_LANGUAGES.items()},
    **_LANGUAGE_ALIASES,
}


def allowed_models(backend: Any, configured: Optional[str] = None) -> frozenset:
    """Names a caller may pick for ``backend``; ``configured`` is an HTTP provider's own model."""
    if backend == "whisper_cli":
        return OPENAI_WHISPER_MODELS
    if backend == "mlx_whisper":
        return MLX_WHISPER_MODELS
    extra = frozenset({configured}) if configured else frozenset()
    return OPENAI_WHISPER_MODELS | MLX_WHISPER_MODELS | extra


def model_refusal(backend: Any, model: Any, configured: Optional[str] = None) -> Optional[str]:
    """Why a caller's ``model`` is refused for ``backend``, or None. Empty means the default."""
    if model is None or model == "":
        return None
    names = allowed_models(backend, configured)
    if isinstance(model, str) and model in names:
        return None
    return (f"transcription.model {model!r} is not an allowed model name for {backend}. "
            f"Use one of: {', '.join(sorted(names))}. Paths, URLs and other repos are refused "
            "because a model file can carry code.")


def language_code(language: Any) -> Tuple[Optional[str], Optional[str]]:
    """(code, None) for a known Whisper language code or name, (None, reason) otherwise."""
    if language is None or language == "":
        return None, None
    code = _LANGUAGE_CODES.get(language.strip().lower()) if isinstance(language, str) else None
    if code is None:
        return None, (f"transcription.language {language!r} is not a Whisper language code or name "
                      "(for example 'en', 'english', 'ja').")
    return code, None
