"""Size limits for files and archives the server did not write itself.

A project archive of a few kilobytes can unpack to terabytes, and a path can name a pipe that
never ends. Readers of such input go through here, so an unreasonable one is refused with the
limit and the size found instead of filling memory. Nothing is ever shortened silently.

The Node server keeps the same numbers in `resolve-advanced/vendor/bounded-read.js`.
"""

from __future__ import annotations

import os
import re
import stat
import zipfile
from typing import Any

MIB = 1024 * 1024

#: One file inside an archive, or one XML document read whole. The largest media pool XML of a
#: feature project is tens of megabytes.
MAX_DOCUMENT_BYTES = 512 * MIB
#: Everything read from one archive. Feature project exports unpack to a few hundred megabytes.
MAX_ARCHIVE_BYTES = 2048 * MIB
#: Files in one archive. A project has one per timeline and bin, so hundreds.
MAX_ARCHIVE_ENTRIES = 100_000


class LimitError(ValueError):
    """The input is larger than this server will read. The message names the limit and the size."""


def check_size(found: int, limit: int, what: str) -> None:
    if found > limit:
        raise LimitError(f"{what} is too large to read safely: {found} bytes, and the limit is {limit}")


def check_regular_file(path: Any) -> int:
    """The size of a regular file. A pipe or a device can block a read forever, so it is refused."""
    info = os.stat(path)
    if not stat.S_ISREG(info.st_mode):
        raise LimitError(f"{path} is not a regular file")
    return info.st_size


def read_text(path: Any, *, encoding: str = "utf-8", errors: str = "strict", limit: int = MAX_DOCUMENT_BYTES) -> str:
    """The whole of a text file that is regular and within the limit."""
    check_size(check_regular_file(path), limit, str(path))
    with open(path, encoding=encoding, errors=errors) as handle:
        return handle.read()


_XML_PART = re.compile(
    r"<!--.*?(?:-->|\Z)|<!\[CDATA\[.*?(?:\]\]>|\Z)|<[?!][^<>]*>|<(/?)([\w:.-]+)(?:[^<>\"']|\"[^\"]*\"|'[^']*')*>",
    re.DOTALL,
)


def check_xml(text: str, what: str = "XML") -> None:
    """Refuse XML with a tag that is opened and never closed.

    The readers look for ``<Tag ...>[\\s\\S]*?</Tag>``, which is linear on a whole document. In a
    cut-off or crafted one every opening tag scans to the end of the text, and a few hundred
    thousand of them take hours.
    """
    left_open = {}
    for part in _XML_PART.finditer(text):
        name = part.group(2)
        if name is not None and (part.group(1) or text[part.end() - 2] != "/"):
            left_open[name] = not part.group(1)
    for name, is_open in left_open.items():
        if is_open:
            raise LimitError(f"{what} is not a complete XML document: <{name}> is never closed")


class BoundedZipFile(zipfile.ZipFile):
    """A ZipFile whose ``read`` counts towards a size budget before anything is unpacked.

    ZipFile itself stops at the size an entry states, so checking the stated size is enough.
    """

    def __init__(self, file: Any, *args: Any, **kwargs: Any) -> None:
        super().__init__(file, *args, **kwargs)
        self._label = os.path.basename(str(file)) if isinstance(file, (str, os.PathLike)) else "archive"
        self._bytes_read = 0
        if len(self.filelist) > MAX_ARCHIVE_ENTRIES:
            count = len(self.filelist)
            self.close()
            raise LimitError(f"{self._label} holds {count} files, and the limit is {MAX_ARCHIVE_ENTRIES}")

    def read(self, name: Any, pwd: Any = None) -> bytes:
        info = name if isinstance(name, zipfile.ZipInfo) else self.getinfo(name)
        check_size(info.file_size, MAX_DOCUMENT_BYTES, f"{self._label}: {info.filename}")
        check_size(self._bytes_read + info.file_size, MAX_ARCHIVE_BYTES, self._label)
        self._bytes_read += info.file_size
        return super().read(info, pwd)


def read_zip_xml(archive: zipfile.ZipFile, name: str) -> str:
    """One XML entry as text, refused unless every tag in it is closed."""
    text = archive.read(name).decode("utf-8", "replace")
    check_xml(text, name)
    return text
