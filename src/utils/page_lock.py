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
- Inter-process: a best-effort advisory file lock around the OUTERMOST section,
  beside the Resolve gate's, and like the gate also where earlier versions keep theirs.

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

from src.utils import playback_guard, screen_notes
from src.utils.private_state import earlier_lock_paths, open_earlier, open_private, run_dir
from src.utils.resolve_gate import ResolveGateBusy, _try_lock, _unlock, default_timeout

logger = logging.getLogger("resolve-mcp.page-lock")

_INTRA = threading.RLock()
_LOCKFILE = None  # set by tests, to one file of their own

# Nesting depth and the held descriptors, both guarded by _INTRA. The file lock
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


class PlaybackActive(PageLockBusy):
    """The page was not switched because playback is running, which has hung Resolve."""

    def __init__(self, page, probe):
        ResolveGateBusy.__init__(self, "page switch", 0.0, None)
        self.detail = playback_guard.refusal_detail(
            f"the switch to the {page!r} page", {"timecodes": probe["timecodes"], "stage": "page switch"})
        self.args = (self.detail["message"],)


def _refuse_during_playback(resolve, page):
    probe = playback_guard.playing_now(resolve)
    if probe:
        raise PlaybackActive(page, probe)


def _switch(resolve, page):
    """Every call of OpenPage that can move the page goes through here."""
    _refuse_during_playback(resolve, page)
    return resolve.OpenPage(page)


def _open_files():
    """Descriptors of the page lock's files, ours first."""
    moved = _LOCKFILE or os.environ.get("RESOLVE_MCP_GATE_LOCK", "") and os.environ["RESOLVE_MCP_GATE_LOCK"] + ".page"
    if moved:
        return [open_private(moved, os.O_RDWR)]
    ours = open_private(os.path.join(run_dir(), "page.lock"), os.O_RDWR)
    earlier = (open_earlier(path) for path in earlier_lock_paths("davinci_resolve_mcp_page.lock"))
    return [ours, *(fd for fd in earlier if fd is not None)]


def _close_files():
    global _fh
    for fd in _fh or ():
        _unlock(fd)
        os.close(fd)
    _fh = None


def _lock_file(fd, start, limit):
    """Take the file lock, or raise PageLockBusy at the limit."""
    while not _try_lock(fd):
        waited = time.monotonic() - start
        if waited >= limit:
            raise PageLockBusy(waited)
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
        if _depth == 1:
            try:
                _fh = _open_files()
                for fd in _fh:
                    _lock_file(fd, start, limit)
            except OSError:
                # Advisory lock is best-effort; never block real work on it.
                _close_files()
        yield
    finally:
        _depth -= 1
        if _depth == 0:
            _close_files()
        _INTRA.release()


def open_page_serialized(resolve, page):
    """Switch Resolve to `page` under the page lock. Returns OpenPage's result.

    Raises PlaybackActive, like every switch here, while playback is running."""
    with page_lock():
        if _read_page(resolve) == page:
            return resolve.OpenPage(page)  # nothing moves
        return _switch(resolve, page)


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
            opened = bool(_switch(resolve, page))
            error = None if opened else "OpenPage returned False"
        except PlaybackActive as exc:
            outcome["page"], error = current, str(exc)
            break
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

    Nothing runs during playback unless Resolve is on Deliver already: the call
    itself would switch the page.
    """
    original = _read_page(resolve) if resolve is not None else None
    with page_lock():
        if resolve is not None and original != "deliver":
            _refuse_during_playback(resolve, "deliver")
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
                on_color = bool(_switch(resolve, "color"))
            except PlaybackActive:
                raise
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
                on_edit = bool(_switch(resolve, "edit"))
            except PlaybackActive:
                raise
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
