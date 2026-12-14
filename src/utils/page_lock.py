"""Serialize DaVinci Resolve page switches across threads and processes.

Resolve has a single globally-active page (Edit / Color / Fusion / Fairlight /
Deliver / Cut). An operation that switches the page, does work there, and reads a
result is only correct if no other operation flips the page underneath it. With a
single stdio client that never happens, but the moment two agents (threads, or
separate server processes) drive one Resolve, concurrent page switches corrupt
each other. This primitive serializes the critical section, so it must be in
place before any concurrent-agent feature ships.

A caller waits for both locks together at most as long as for the Resolve gate
(RESOLVE_MCP_GATE_TIMEOUT), then gets PageLockBusy. It never switches the page
without its turn.

- Intra-process: a reentrant lock (nested page_lock() calls are safe).
- Inter-process: a best-effort advisory file lock around the OUTERMOST section
  (fcntl). On platforms without fcntl (Windows) the inter-process guard is a
  no-op and only the intra-process lock applies.

Usage:

    with page_lock():
        resolve.OpenPage("color")
        ... do color-page work, read results ...
"""
import logging
import os
import threading
import time
from contextlib import contextmanager
from typing import Any, Dict, Tuple

from src.utils.private_state import open_private, shared_temp_path
from src.utils import screen_notes
from src.utils.resolve_gate import ResolveGateBusy, default_timeout

logger = logging.getLogger("resolve-mcp.page-lock")

try:
    import fcntl  # type: ignore
    _HAS_FCNTL = True
except ImportError:  # pragma: no cover - Windows
    _HAS_FCNTL = False

_INTRA = threading.RLock()
_LOCKFILE = shared_temp_path("davinci_resolve_mcp_page.lock")

# Nesting depth and the held file handle, both guarded by _INTRA. The file lock
# is taken only at the outermost level — a second fcntl.flock() on a new fd from
# the same process would block on the first, deadlocking nested page_lock()s.
_depth = 0
_fh = None
_POLL_SECONDS = 0.05


class PageLockBusy(ResolveGateBusy):
    """Another call kept Resolve's page for longer than this one may wait."""

    def __init__(self, waited):
        super().__init__("page switch", waited, None)
        self.args = (f"Resolve is busy: another call kept its page for the {waited:.0f}s this one waited."
                     " The page was not switched, and this call stopped there.",)


def _lock_file(handle, start, limit):
    """Take the file lock, or raise PageLockBusy at the limit."""
    if not _HAS_FCNTL:
        return
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            waited = time.monotonic() - start
            if waited >= limit:
                raise PageLockBusy(waited) from None
            time.sleep(_POLL_SECONDS)


@contextmanager
def page_lock():
    """Hold the page-switch lock for the duration of the block (reentrant)."""
    global _depth, _fh
    start, limit = time.monotonic(), default_timeout()
    if not _INTRA.acquire(timeout=min(limit, threading.TIMEOUT_MAX)):
        raise PageLockBusy(time.monotonic() - start)
    _depth += 1
    try:
        if _depth == 1 and _HAS_FCNTL:
            try:
                _fh = os.fdopen(open_private(_LOCKFILE, os.O_WRONLY), "w", encoding="utf-8")
                _lock_file(_fh, start, limit)
            except OSError:
                # Advisory lock is best-effort; never block real work on it.
                if _fh is not None:
                    _fh.close()
                _fh = None
        yield
    finally:
        _depth -= 1
        # `_fh` is only ever set inside the `_HAS_FCNTL` branch above, so this
        # is transitively safe — but state the dependency rather than relying on
        # a reader tracing it, since a future assignment elsewhere would make
        # this an AttributeError on a platform without fcntl.
        if _depth == 0 and _fh is not None and _HAS_FCNTL:
            try:
                fcntl.flock(_fh, fcntl.LOCK_UN)
            except OSError:
                pass
            _fh.close()
            _fh = None
        _INTRA.release()


def open_page_serialized(resolve, page):
    """Switch Resolve to `page` under the page lock. Returns OpenPage's result."""
    with page_lock():
        return resolve.OpenPage(page)


# A refused page switch has not been measured on any build: on Studio 19.1.3.7
# OpenPage back to the caller's page took on the first call, straight after a
# render. The short retry is a hedge against a transient refusal, not a fix for
# a known one. The readback is the point — it is what turns a switch that did
# not take into something the caller hears about.
PAGE_RESTORE_ATTEMPTS = 3
PAGE_RESTORE_DELAY = 0.25


def _read_page(resolve):
    """The current page as a non-empty string, or None when it cannot be read."""
    try:
        page = resolve.GetCurrentPage()
    except Exception:
        return None
    return page if isinstance(page, str) and page else None


def describe_restore(outcome: Dict[str, Any]) -> str:
    """One sentence on a page that restore_page did not put back."""
    page = outcome["target"]
    if outcome.get("left"):
        return (f"Resolve is on the {outcome['page']!r} page, not back on {page!r}: the page was changed "
                "while this call ran, so it was left there.")
    return (f"Resolve is not back on the {page!r} page (it reads {outcome['page']!r}): the switch failed "
            f"after {outcome['attempts']} attempt(s) ({outcome['error']}). Restore it with "
            f"resolve_control(action='open_page', params={{'page': {page!r}}}).")


def _put_back(resolve, page, *, what, moved_to):
    """restore_page for a guard, which has no answer of its own to report in."""
    outcome = restore_page(resolve, page, what=what, moved_to=moved_to)
    if not outcome["restored"]:
        screen_notes.note(describe_restore(outcome))


def restore_page(resolve, page, *, what, attempts=PAGE_RESTORE_ATTEMPTS,
                 delay=PAGE_RESTORE_DELAY, moved_to: Tuple[str, ...] = ()):
    """Put Resolve back on `page` and PROVE it got there. Logged, never raised.

    Every caller runs this in a `finally`, after the work the user asked for,
    so a failure here must not replace that work's result — but it must not
    vanish either. A discarded OpenPage strands the user on a page they did
    not choose with nothing to say why. The outcome is returned for callers
    that can pass it on, and a failure is logged for the ones that cannot.

    Already on `page` is a success with zero attempts: nothing is switched.

    `moved_to` names the pages this server's own calls opened. On any other page
    the user switched meanwhile, and the page stays as it is (`left`: True).

    Returns {target, restored, page, attempts[, error, left]}: `page` is the last
    page read back (None when unreadable), `attempts` the OpenPage calls made.
    OpenPage's own True is accepted only when GetCurrentPage cannot be read at
    all; a readable page that is not the target is a failure whatever OpenPage
    returned.
    """
    outcome = {"target": page, "restored": False, "page": None, "attempts": 0}
    try:
        with page_lock():
            current = _read_page(resolve) if moved_to else None
            if current is not None and current != page and current not in moved_to:
                outcome.update(page=current, left=True, error="the page was changed meanwhile")
                return outcome
            error = _restore_attempts(resolve, page, outcome, attempts, delay)
    except PageLockBusy as exc:
        error = str(exc)
    if not outcome["restored"]:
        outcome["error"] = error or "OpenPage did not take"
        logger.warning(
            "could not restore the %r page after %s: %s (Resolve is on %r, %d attempt(s))",
            page, what, outcome["error"], outcome["page"], outcome["attempts"],
        )
    return outcome


def _restore_attempts(resolve, page, outcome, attempts, delay):
    """The switches and readbacks of restore_page; fills `outcome`, returns the last error."""
    error = None
    for attempt in range(1, max(1, int(attempts)) + 1):
        current = _read_page(resolve)
        if current == page:
            outcome.update(restored=True, page=current)
            break
        try:
            opened = bool(resolve.OpenPage(page))
            error = None if opened else "OpenPage returned False"
        except Exception as exc:
            opened, error = False, f"OpenPage raised {exc}"
        outcome["attempts"] = attempt
        current = _read_page(resolve)
        outcome["page"] = current
        if current == page or (opened and current is None):
            outcome["restored"] = True
            break
        if opened:
            error = f"OpenPage returned True but Resolve is on {current!r}"
        if attempt < attempts:
            time.sleep(delay)
    return error


@contextmanager
def restoring_page(resolve, *, what, moved_to: Tuple[str, ...] = ("deliver",)):
    """Put Resolve back on the page it was on when the block began.

    For calls that move the page as a side effect. Several of the render calls
    do, and one of them is a getter: measured on Studio 19.1.3.7,
    Project.GetCurrentRenderMode() leaves Resolve on the Deliver page from
    Edit, Color and Fairlight alike (api_truth has the full list). Issue #270
    was that getter running before the page was read, so the page recorded as
    "where the user was" was already Deliver and nothing was put back.

    The page is read BEFORE the block runs, which is the whole contract. If it
    cannot be read, nothing is restored, so a skipped restore can never move
    the user somewhere they were not. Yields the page that will be restored.
    `moved_to`: the pages the block itself opens, see restore_page.
    """
    original = _read_page(resolve) if resolve is not None else None
    with page_lock():
        try:
            yield original
        finally:
            if original:
                _put_back(resolve, original, what=what, moved_to=moved_to)


@contextmanager
def color_page_for_thumbnails(resolve):
    """Hold the Color page for the block, restoring the user's page after.

    GetCurrentClipThumbnailImage returns data only "for current media in the
    Color Page" (docs/reference/resolve_scripting_api.txt) — on every other
    page it silently returns None. Yields True when Resolve is on the Color
    page for the block. If the current page can't be captured (GetCurrentPage
    returned None or raised), no switch is attempted, so a skipped restore can
    never strand the user on the Color page.

    Switching to Color is not free in the GUI: besides the visible page flash,
    Resolve may start cache/render work for the current clip.
    """
    original = None
    try:
        original = resolve.GetCurrentPage() if resolve else None
    except Exception:
        original = None
    with page_lock():
        on_color = original == "color"
        if original and not on_color:
            try:
                on_color = bool(resolve.OpenPage("color"))
            except Exception:
                pass
        try:
            yield on_color
        finally:
            if original and original != "color":
                _put_back(resolve, original, what="a Color-page read", moved_to=("color",))


@contextmanager
def edit_page_for_timeline_edits(resolve):
    """Hold the Edit page for the block, restoring the user's page after.

    api_truth 'Timeline.DeleteClips (requires the Edit page; flaky first
    attempt)': off the Edit page the call returns False and deletes nothing,
    retries included — retrying cannot clear a page gate. Yields True when
    Resolve is on the Edit page for the block.

    Same shape as color_page_for_thumbnails, and for the same reason it lives
    here rather than at the callsite: the switch must be serialized. Resolve has
    one globally-active page, so an unlocked switch-work-restore races every
    other page-switching operation — and losing that race puts the delete on
    some other page, which is exactly the failure this guard exists to prevent.

    Nesting is free (page_lock is reentrant, and an inner guard finds the page
    already on edit and switches nothing), so a caller that deletes in a LOOP
    should hold this once around the loop. Otherwise it pays a switch and a
    restore per iteration: from Fairlight, N cuts cost 2N page flips, each a
    visible flash and possible cache/render work.

    If the current page can't be captured (GetCurrentPage returned None or
    raised), no switch is attempted, so a skipped restore can never strand the
    user on the Edit page.
    """
    original = None
    try:
        original = resolve.GetCurrentPage() if resolve else None
    except Exception:
        original = None
    with page_lock():
        on_edit = original == "edit"
        if original and not on_edit:
            try:
                on_edit = bool(resolve.OpenPage("edit"))
            except Exception:
                pass
        try:
            yield on_edit
        finally:
            # Restore only a page we actually left: `on_edit` is False here when
            # OpenPage refused, and restoring then would flip a page the user is
            # still on.
            if original and original != "edit" and on_edit:
                _put_back(resolve, original, what="an Edit-page edit", moved_to=("edit",))
