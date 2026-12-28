"""Opt-in, bounded verification of numbered render outputs.

The regular verifier samples three frames. Here an incomplete inventory or
decode can never turn into a verified delivery. Checkpoints contain counts
and a fingerprint, not a list of paths or an offset supplied by the caller.
"""
from __future__ import annotations

import hashlib
import math
import os
import re
import secrets
import stat
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.utils import platform, render_check, render_start, sequence_decode
from src.utils.render_check import FAILED, PASSED, UNKNOWN
from src.utils.resolve_connection import configured_remote_host

_MAX_FILES = 100_000
_MAX_ENTRIES = 200_000
_MAX_NUMBER = 10**15 - 1
_MAX_PROBLEMS = 12
_CACHE_LIMIT = 32
_TTL_SECONDS = 600
_NUMBERED = re.compile(r"(.*?)([0-9]+)$")
_Size = Tuple[int, int]
_Stamp = Tuple[int, int, int, int, int]


@dataclass(frozen=True)
class Request:
    first: Optional[int]
    size: Optional[_Size]
    budget: float
    resume: Optional[str]


def _integer(value: Any, name: str, low: int, high: int) -> int:
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,18}", value.strip()):
        value = int(value)
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{name} must be a whole number between {low} and {high}")
    return value


def _positive(value: Any, name: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        number = 0
    if isinstance(value, bool) or not math.isfinite(number) or number <= 0:
        raise ValueError(f"{name} must be a positive finite number")
    return number


def request(job: dict, params: dict) -> Optional[Request]:
    """Validate before the ordinary file probe can run, including on typos."""
    # The generic ignored-parameter warning arrives too late to prevent an
    # accidental sampled pass when an expectation or scan mode is misspelled.
    strict_keys = {"sequence_start_frame", "expected_width", "expected_height",
                   "sequence_budget_seconds", "sequence_resume_token"}
    allowed = strict_keys | {"sequence_mode", "expected_frames", "expected_duration_seconds"}
    if any(str(key).lower().startswith(("sequence", "expected")) and key not in allowed
           for key in dict.keys(params)):
        raise ValueError("Unrecognized sequence or expectation option. Check the verify_output parameter names.")
    mode = params.get("sequence_mode", "sample")
    if mode not in ("sample", "full"):
        raise ValueError("sequence_mode must be sample or full")
    if mode == "sample":
        if strict_keys.intersection(dict.keys(params)):
            raise ValueError("Sequence verification options require sequence_mode=full")
        return None

    if configured_remote_host():
        raise ValueError("Full sequence checks require Resolve and the verifier to run on the same host")
    folder, name = job.get("TargetDir"), job.get("OutputFilename")
    if (not isinstance(folder, str) or not os.path.isabs(folder) or folder.startswith(("//", "\\\\"))
            or "\x00" in folder or ".." in re.split(r"[/\\]", folder)
            or not isinstance(name, str) or not name or any(c in name for c in "/\\:\x00")
            or name != name.strip() or os.path.splitext(name)[1].lower() not in render_check._STILLS):
        raise ValueError("Full verification requires an absolute local folder and a single image filename")
    if os.name == "nt" and not re.match(r"^[a-zA-Z]:[\\/]", folder):
        raise ValueError("Use a fully qualified local output drive for full sequence checks")
    if params.get("expected_frames") is not None:
        _integer(params["expected_frames"], "expected_frames", 1, _MAX_FILES)
        if params.get("expected_duration_seconds") is not None:
            raise ValueError("Supply expected_frames or expected_duration_seconds, not both")
    if params.get("expected_duration_seconds") is not None:
        _positive(params["expected_duration_seconds"], "expected_duration_seconds")

    first = params.get("sequence_start_frame")
    if first is not None:
        first = _integer(first, "sequence_start_frame", 0, _MAX_NUMBER)
    size = None
    if "expected_width" in params or "expected_height" in params:
        size = (_integer(params.get("expected_width"), "expected_width", 1, 100_000),
                _integer(params.get("expected_height"), "expected_height", 1, 100_000))
    budget = _positive(params.get("sequence_budget_seconds", render_check.DECODE_BUDGET_SECONDS),
                       "sequence_budget_seconds")
    if budget > render_check.DECODE_BUDGET_SECONDS:
        raise ValueError(f"sequence_budget_seconds cannot exceed {render_check.DECODE_BUDGET_SECONDS:g}")
    token = params.get("sequence_resume_token")
    if token is not None and (not isinstance(token, str) or not re.fullmatch("[a-f0-9]{32}", token)):
        raise ValueError("Use a sequence_resume_token from a previous full check")
    return Request(first, size, budget, token)


class _Incomplete(Exception):
    """A reason safe to return to the caller. Never include paths or decoder text."""


@dataclass(frozen=True)
class _Layout:
    folder: str
    prefix: str
    extension: str
    first: int
    width: int
    inferred: bool


def _layout(job: dict, options: Request) -> _Layout:
    stem, ext = os.path.splitext(job["OutputFilename"])
    match = _NUMBERED.fullmatch(stem)
    first = options.first
    width = 0
    if match:
        stem, digits = match.groups()
        width = len(digits)
        named = _integer(digits, "first image number", 0, _MAX_NUMBER)
        if first is not None and first != named:
            raise ValueError("sequence_start_frame conflicts with the numbered output filename")
        first = named
    inferred = first is None
    if inferred:
        first = _integer(job.get("MarkIn"), "MarkIn or sequence_start_frame", 0, _MAX_NUMBER)
    return _Layout(job["TargetDir"], os.path.normcase(stem), os.path.normcase(ext), first, width, inferred)


def _stamp(path: str, directory: bool = False) -> _Stamp:
    info = os.stat(path, follow_symlinks=False)
    if (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not (stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode)):
        raise _Incomplete("The sequence contains a link or a nonregular entry")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


class _Deadline(_Incomplete):
    """The frame inventory may be reused only after a fresh identity check."""


def _remaining(deadline: float) -> None:
    if time.monotonic() >= deadline:
        raise _Deadline("Inventory time limit reached. Retry with a larger budget.")


@dataclass
class _Inventory:
    layout: _Layout
    count: int
    directory: _Stamp
    frames: Dict[int, Tuple[str, _Stamp]] = field(default_factory=dict)

    def numbers(self) -> range:
        return range(self.layout.first, self.layout.first + self.count)

    @property
    def images(self) -> List[int]:
        return [n for n, (_, stamp) in self.frames.items() if stamp[2]]

    def confirm(self, deadline: float) -> None:
        """Recheck the entire inventory, including any previously checked prefix."""
        for path, before in self.frames.values():
            _remaining(deadline)
            if _stamp(path) != before:
                raise _Incomplete("A frame changed during verification. Start a fresh check.")
        if _stamp(self.layout.folder, directory=True) != self.directory:
            raise _Incomplete("The output directory changed. Start a fresh check.")


def _inventory(layout: _Layout, count: int, deadline: float) -> _Inventory:
    """Scan only once. A partial listing is never evidence of missing frames."""
    if os.name == "nt":
        drive = os.path.splitdrive(layout.folder)[0]
        if platform._windows_drive_type(drive + "\\") not in (2, 3, 6):
            raise _Incomplete("Use a local output drive for full verification")
        # Check from the drive down before traversing any child of a junction.
        for parent in reversed(Path(layout.folder).parents):
            _stamp(str(parent), directory=True)
    scan = _Inventory(layout, count, _stamp(layout.folder, directory=True))
    pattern = re.compile(re.escape(layout.prefix) + r"([0-9]+)" + re.escape(layout.extension))
    found = {}
    numbers = scan.numbers()
    with os.scandir(layout.folder) as entries:
        for index, entry in enumerate(entries):
            _remaining(deadline)
            if index >= _MAX_ENTRIES:
                raise _Incomplete("Directory scan limit reached. Use a dedicated output folder.")
            match = pattern.fullmatch(os.path.normcase(entry.name))
            if not match:
                continue
            digits = match[1]
            if len(digits) > 18:
                raise _Incomplete("An image has an ambiguous frame number")
            number = int(digits)
            if number not in numbers:
                continue
            if number in found:
                raise _Incomplete("Multiple filenames represent the same frame number")
            found[number] = (entry.path, digits)
    if layout.inferred and layout.first not in found:
        raise _Incomplete("File numbering could not be inferred. Supply sequence_start_frame.")
    width = layout.width or (len(found[layout.first][1]) if layout.first in found else 0)
    identities = set()
    for number in numbers:
        _remaining(deadline)
        if number not in found:
            continue
        path, digits = found[number]
        if width and digits != str(number).zfill(width):
            raise _Incomplete("Inconsistent frame padding. Check the output prefix and starting number.")
        stamp = _stamp(path)
        if stamp[1]:
            if stamp[:2] in identities:
                raise _Incomplete("Two frame numbers point at the same file")
            identities.add(stamp[:2])
        scan.frames[number] = (path, stamp)
    return scan


def _family(path: str) -> Tuple[str, str]:
    stem, ext = os.path.splitext(os.path.basename(path).casefold())
    return re.sub(r"[0-9]+$", "", stem), ext


def _origin(job: dict, scan: _Inventory, starts: dict) -> Tuple[dict, Optional[dict]]:
    """Check origin separately from image quality, including overlapping jobs."""
    job_id = str(job.get("JobId"))
    history = starts.get(job_id) or []
    if not history:
        return render_check._answer(UNKNOWN, "No record of starting this render here."), None
    start = history[-1]
    path = render_start.job_output_path(job)
    if (not path or start.get("path") != path or start.get("scanned") is not True
            or "newest" not in start or start.get("unreadable")
            or start.get("directory_id") not in (None, list(scan.directory[:2]))):
        return render_check._answer(UNKNOWN, "No matching, complete output snapshot at render start."), None
    at, newest = start.get("at"), start.get("newest")
    if (type(at) not in (int, float) or not math.isfinite(at) or at <= 0 or
            (newest is not None and (type(newest) is not int or newest > at * 1e9 + 6e10))):
        return render_check._answer(UNKNOWN, "Render start time cannot be compared with the files."), None
    family = _family(path)
    for other, rows in starts.items():
        # A legacy record without a folder ID cannot disprove an alias.
        if other != job_id and any((r.get("at") or 0) >= at and isinstance(r.get("path"), str)
                                   and _family(r["path"]) == family
                                   and r.get("directory_id") in (None, list(scan.directory[:2])) for r in rows):
            return render_check._answer(UNKNOWN, "Another job may have written this sequence."), None
    if newest is not None:
        old = sum(stamp[3] <= newest for _, stamp in scan.frames.values())
        if old:
            return render_check._answer(UNKNOWN if len(history) > 1 else FAILED,
                                        f"{old} frame file(s) may predate the latest render."), start
    # The old directory maximum alone cannot detect an old file restored into
    # an empty folder. Leave two seconds for coarse filesystem timestamps.
    if not scan.frames or any(stamp[3] < (at - 2) * 1e9 for _, stamp in scan.frames.values()):
        return render_check._answer(UNKNOWN, "Image dates cannot be tied to this render."), start
    return render_check._answer(PASSED, "The observed images are new since this job started."), start


@dataclass
class _Progress:
    size: Optional[_Size]
    cursor: int = 0
    decoded: int = 0
    failed: int = 0
    unknown: int = 0
    omitted: int = 0
    problems: List[dict] = field(default_factory=list)
    content: Any = field(default_factory=hashlib.sha256, repr=False)

    def problem(self, number: int, status: str, reason: str) -> None:
        if status == FAILED:
            self.failed += 1
        else:
            self.unknown += 1
        last = self.problems[-1] if self.problems else None
        if last and last["last"] + 1 == number and last["reason"] == reason and last["status"] == status:
            last["last"] = number
        elif len(self.problems) < _MAX_PROBLEMS:
            self.problems.append({"first": number, "last": number, "status": status, "reason": reason})
        else:
            self.omitted += 1


def _fingerprint(job: dict, scan: _Inventory, start: Optional[dict], options: Request) -> bytes:
    # Frames are recorded in ascending numeric order. A changed file, clock,
    # job destination, render start or expected geometry invalidates the token.
    h = hashlib.sha256()
    for value in (job.get("JobId"), job.get("MarkIn"), job.get("MarkOut"), job.get("FrameRate"),
                  scan.layout, scan.count, scan.directory, start, options.size):
        h.update(repr(value).encode("utf-8", "surrogatepass") + b"\0")
    for item in scan.frames.items():
        h.update(repr(item).encode("utf-8", "surrogatepass") + b"\0")
    return h.digest()


# A token can only continue checked work from this process. Taking it removes
# it from the cache so concurrent callers cannot update the same progress.
_lock = threading.Lock()
_saved: OrderedDict[str, Tuple[float, bytes, _Progress]] = OrderedDict()


def _restore(token: str, fingerprint: bytes) -> _Progress:
    with _lock:
        record = _saved.pop(token, None)
    if record is None or record[0] <= time.monotonic() or record[1] != fingerprint:
        raise _Incomplete("Checkpoint expired or the job or files changed. Start a fresh check.")
    return record[2]


def _remember(fingerprint: bytes, progress: _Progress) -> str:
    token = secrets.token_hex(16)
    with _lock:
        _saved[token] = (time.monotonic() + _TTL_SECONDS, fingerprint, progress)
        while len(_saved) > _CACHE_LIMIT:
            _saved.popitem(last=False)
    return token


def _digest(path: str, deadline: float) -> bytes:
    # On Windows ctime can be creation time. A replacement can keep both
    # the original modification time and size. Recheck the bytes too.
    checksum = hashlib.sha256()
    with open(path, "rb") as stream:
        while True:
            _remaining(deadline)
            chunk = stream.read(1024 * 1024)
            if not chunk:
                return checksum.digest()
            checksum.update(chunk)


class _ReadBlocked(Exception):
    """An in-range image could not be read. Preserve the checked prefix."""


def _image_digest(scan: _Inventory, n: int, deadline: float) -> bytes:
    path, stamp = scan.frames[n]
    try:
        if _stamp(path) != stamp:
            raise _Incomplete("A frame changed before decoding. Start a fresh check.")
        return _digest(path, deadline)
    except OSError as exc:
        raise _ReadBlocked(f"Could not read frame {n}. Check access and retry.") from exc


def _check_prefix(scan: _Inventory, images: List[int], progress: _Progress, deadline: float) -> None:
    content = hashlib.sha256()
    for n in images[:progress.cursor]:
        content.update(_image_digest(scan, n, deadline))
    if content.digest() != progress.content.digest():
        raise _Incomplete("An earlier image changed. Start a fresh check.")


def _inspect(scan: _Inventory, images: List[int], progress: _Progress, deadline: float) -> None:
    """Decode a contiguous prefix of the nonempty images under one deadline."""
    digests = {}

    def inputs():
        # Keep only the current batch, with one decoder cache across batches.
        for n in images[progress.cursor:]:
            digests[n] = _image_digest(scan, n, deadline)
            yield n, scan.frames[n][0]

    for n, status, size, detail in sequence_decode.iter_decoded(inputs(), deadline):
        if progress.cursor >= len(images) or n != images[progress.cursor]:
            raise _Incomplete("The decoder did not confirm the requested frame order.")
        path, stamp = scan.frames[n]
        try:
            after = _stamp(path)
        except OSError as exc:
            raise _ReadBlocked(f"Could not recheck frame {n}. Check access and retry.") from exc
        if after != stamp:
            raise _Incomplete("A frame changed while decoding. Start a fresh check.")
        progress.content.update(digests.pop(n))
        if status == PASSED and size is not None:
            progress.decoded += 1
            if progress.size is None:
                progress.size = size
            elif size != progress.size:
                progress.problem(n, FAILED, f"unexpected dimensions {size[0]}x{size[1]}")
        else:
            progress.problem(n, FAILED if status == FAILED else UNKNOWN, detail)
        progress.cursor += 1


def _incomplete(reason: str, count: Optional[int] = None) -> dict:
    info = render_check._answer(UNKNOWN, reason, expected_frames=count, checked_frames=0,
                                failed_frames=0, unchecked_frames=count, decoded_frames=0, problems=[])
    return {"verdict": "unverified", "checks": {"sequence_integrity": info}}


def completed(status: dict) -> bool:
    """Use the numeric job record, since Resolve localizes JobStatus (#191).

    The scripting API sets TimeTakenToRenderInMs for completed jobs only.
    Progress alone can hit 100 without confirming a finished render.
    """
    elapsed = status.get("TimeTakenToRenderInMs")
    return (not status.get("Error") and status.get("CompletionPercentage") == 100
            and type(elapsed) in (int, float) and 0 <= elapsed < math.inf
            and status.get("EstimatedTimeRemainingInMs") is None)


def verify(job: dict, completed: bool, expected: render_check.Expected, options: Request) -> dict:
    """Run one bounded pass. A failed or stopped scan never falls back to sampling."""
    if not completed:
        return _incomplete("Full verification needs a finished job with 100% progress, a render time and no error.")
    if render_check._individual(job):
        return _incomplete("Individual clips have no single sequence range.")
    try:
        count, _ = expected.frames(None)
        if not count or not 0 < count <= _MAX_FILES:
            return _incomplete(f"Supply a known sequence length of 1 to {_MAX_FILES} frames.")
        layout = _layout(job, options)
    except (TypeError, ValueError, OverflowError):
        return _incomplete("The expected range is ambiguous. Check the starting number and frame count.")

    deadline = time.monotonic() + options.budget
    try:
        scan = _inventory(layout, count, deadline)
        origin, start = _origin(job, scan, render_start.all_starts())
        fingerprint = _fingerprint(job, scan, start, options)
        images = scan.images
        paused = ""
        state = _restore(options.resume, fingerprint) if options.resume else _Progress(options.size)
        if not options.resume:
            # The inventory is already complete. Report holes and empty files
            # even when decoding never reaches those frame numbers.
            for number in scan.numbers():
                entry = scan.frames.get(number)
                if not entry or not entry[1][2]:
                    state.problem(number, FAILED, "missing" if not entry else "empty")
        try:
            if options.resume and state.cursor < len(images):
                _check_prefix(scan, images, state, deadline)
            _inspect(scan, images, state, deadline)
            complete = state.cursor == len(images)
            if complete:
                # An in-place edit of a previously decoded image may have
                # preserved its length and Windows timestamps during this pass.
                _check_prefix(scan, images, state, deadline)
                try:
                    scan.confirm(deadline)
                except FileNotFoundError as exc:
                    raise _Incomplete("A frame disappeared. Start a fresh check.") from exc
                except OSError as exc:
                    raise _ReadBlocked("Cannot recheck the output files. Check access and retry.") from exc
                if _origin(job, scan, render_start.all_starts()) != (origin, start):
                    raise _Incomplete("The render changed during verification. Start a fresh check.")
                _remaining(deadline)
        except _ReadBlocked as exc:
            complete = False
            paused = str(exc)
        except _Deadline:
            # Keep progress even if the very last stability check ran out of time.
            complete = False
    except _Incomplete as exc:
        return _incomplete(str(exc), count)
    except (OSError, ValueError, OverflowError, TypeError):
        return _incomplete("The output or start record could not be read reliably.", count)

    present = len(scan.frames)
    missing = count - present
    frame_count = render_check._answer(
        FAILED if missing else PASSED,
        f"Found {present} of {count} expected images from frame {layout.first}.",
        frames=present, expected_frames=count)
    checked = count - len(images) + state.cursor - state.unknown
    status = FAILED if state.failed else PASSED if complete and not state.unknown else UNKNOWN
    detail = f"Checked {checked} of {count} images. Failed {state.failed}. Unchecked {count - checked}."
    info = render_check._answer(
        status, detail, first_frame=layout.first, expected_frames=count, checked_frames=checked,
        decoded_frames=state.decoded, failed_frames=state.failed, unchecked_frames=count - checked,
        problems=sorted((dict(p) for p in state.problems), key=lambda p: p["first"]),
        omitted_problems=state.omitted,
        dimensions=list(state.size) if state.size else None,
        dimensions_source="caller" if options.size else "first_decoded_frame" if state.size else None)
    if not complete:
        phase = "final file checks" if state.cursor == len(images) else "decoding"
        info["detail"] += " " + (paused or f"Time limit reached during {phase}.")
        if start is not None:
            info["resume_token"] = _remember(fingerprint, state)
    checks = {"written_by_this_start": origin, "frame_count": frame_count, "sequence_integrity": info}
    statuses = {item["status"] for item in checks.values()}
    verdict = "contradicted" if FAILED in statuses else "unverified" if UNKNOWN in statuses else "verified"
    return {"output_exists": present > 0, "output_frame_files": present, "checks": checks, "verdict": verdict}
