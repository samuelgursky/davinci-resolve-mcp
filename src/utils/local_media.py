"""The one check a caller's path passes before a media decoder opens it.

ffmpeg and ffprobe accept URLs, ``concat:``, ``data:``, ``pipe:`` and devices
wherever they accept a file name, and some files (playlists, manifests) name
further inputs. A path from a tool call must be a plain local file and nothing
else, so every such call builds its argv here:

    ["ffmpeg", "-nostdin", "-v", "error", *ffmpeg_input(path), ...]
    ["ffprobe", "-v", "error", "-show_streams", *ffprobe_input(path)]

Decoders without an argv (OpenCV, librosa, whisper) take ``local_media_input``.
``resolve-advanced/vendor/local-media.js`` is the Node twin; keep them in step.
"""
import os
import re
import stat
from typing import Any, List, Optional

from src.utils.proc import OPTION_LIKE_PATH_REFUSED, option_like_path_error

#: The argument does not name a local file at all (a URL, a protocol, nothing).
MEDIA_INPUT_REFUSED = "MEDIA_INPUT_REFUSED"
#: It names one that is missing, is not a regular file, or points elsewhere.
MEDIA_FILE_UNUSABLE = "MEDIA_FILE_UNUSABLE"

# Two or more characters, so a Windows drive letter is not a protocol.
_PROTOCOL = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]+[:,]")
# ffmpeg looks at no more than this much of a file to decide what it is.
_PROBE_BYTES = 1 << 20
_CHUNK = 4096
_STILL_EXTENSIONS = frozenset(
    ".bmp .dpx .exr .gif .hdr .j2k .jp2 .jpeg .jpg .jxl .pam .pbm .pcx .pfm .pgm .png .ppm .psd .qoi "
    ".ras .sgi .sun .tga .tif .tiff .webp .xbm .xpm .xwd".split()
)


class MediaInputRefused(ValueError):
    """The path is not a local media file. ``code`` is the tool error code."""

    def __init__(self, message: str, code: str = MEDIA_INPUT_REFUSED):
        super().__init__(message)
        self.code = code


def _reference_reason(path: str) -> Optional[str]:
    """Why this file would make the decoder open something else, or None.

    Recognised by content, as ffmpeg does, whatever the extension says. Media
    files hold a NUL within their first bytes, which ends the search early.
    """
    if path.lower().endswith(".avs"):
        return "is an AviSynth script, which is a program"
    with open(path, "rb") as handle:
        head = handle.read(10)
        # ffmpeg skips one leading ID3v2 tag before it identifies the file.
        if len(head) == 10 and head[:3] == b"ID3":
            size = (head[6] & 0x7F) << 21 | (head[7] & 0x7F) << 14 | (head[8] & 0x7F) << 7 | (head[9] & 0x7F)
            handle.seek(10 + size + (10 if head[5] & 0x10 else 0))
            head = b""
        while len(head) < _PROBE_BYTES and b"\0" not in head:
            chunk = handle.read(_CHUNK)
            if not chunk:
                break
            head += chunk
    text = head.split(b"\0", 1)[0]
    if text.startswith((b"#EXTM3U", b"ffconcat version")):
        return "is a playlist that points at other files"
    if b"<CompositionPlaylist" in text or b"<mpd" in text.lower():
        return "is a playlist that points at other files"
    if re.search(rb"(?:^|\n)c=IN IP", text):
        return "is a description of a network stream"
    return None


def local_media_input(path: Any, label: str = "path") -> str:
    """The absolute path of an existing regular file, or ``MediaInputRefused``.

    Links are followed, so a link to a file passes and a link to a device does
    not. The result is absolute, which is also what makes a legal name that
    contains a colon or starts with a dash safe to hand over: ffmpeg reads
    neither a protocol nor an option out of it.
    """
    if not isinstance(path, (str, os.PathLike)) or not os.fspath(path):
        raise MediaInputRefused(f"{label} is required: the path of a media file")
    text = os.fspath(path)
    if not isinstance(text, str):
        raise MediaInputRefused(f"{label} must be text, not bytes")
    option_like = option_like_path_error(text, label)
    if option_like:
        raise MediaInputRefused(option_like, OPTION_LIKE_PATH_REFUSED)
    if os.name == "nt":
        absolute = os.path.abspath(text)
    else:
        # Not abspath: folding "link/.." away can name a different file.
        absolute = os.path.join(os.getcwd(), text)
    try:
        regular = stat.S_ISREG(os.stat(absolute).st_mode)
        reason = _reference_reason(absolute) if regular else "is not a regular file"
    except (OSError, ValueError) as exc:
        if _PROTOCOL.match(text):
            raise MediaInputRefused(
                f"{label} '{text}' is not a local file. URLs and ffmpeg protocols are not "
                "accepted; pass the path of a file on this machine"
            ) from exc
        if isinstance(exc, OSError) and not isinstance(exc, (FileNotFoundError, NotADirectoryError)):
            raise MediaInputRefused(f"{label} '{text}' could not be read: {exc.strerror or exc}",
                                    MEDIA_FILE_UNUSABLE) from exc
        raise MediaInputRefused(f"{label} not found: {text}", MEDIA_FILE_UNUSABLE) from exc
    if reason:
        raise MediaInputRefused(f"{label} '{text}' {reason}; pass the media file itself", MEDIA_FILE_UNUSABLE)
    return absolute


def ffmpeg_input(path: Any, label: str = "path") -> List[str]:
    """ffmpeg arguments that open ``path`` and nothing else, ``-i`` included.

    Options that apply to the input (``-ss``, ``-t``) go before these.
    """
    absolute = local_media_input(path, label)
    return [*_input_options(absolute), "-i", absolute]


def ffprobe_input(path: Any, label: str = "path") -> List[str]:
    """ffprobe arguments that open ``path`` and nothing else."""
    absolute = local_media_input(path, label)
    return [*_input_options(absolute), absolute]


def _input_options(absolute: str) -> List[str]:
    options = ["-protocol_whitelist", "file"]
    if "%" in absolute and os.path.splitext(absolute)[1].lower() in _STILL_EXTENSIONS:
        # Otherwise `shot%03d.png` is read as a numbered sequence, not as the
        # file of that name that was just checked.
        options += ["-f", "image2", "-pattern_type", "none"]
    return options
