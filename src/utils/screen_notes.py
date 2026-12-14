"""What a call could not put back on the user's screen, collected for its answer.

The page, the playhead and the current timeline are put back in `finally` blocks, deep in
helpers that must not replace the result of the call. `note` leaves one sentence for the
tool call around them, which adds it to its answer. Outside a call it does nothing.
"""

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator, List, Optional

#: Key of a dict answer that lists the sentences.
KEY = "not_restored"

_notes: ContextVar[Optional[List[str]]] = ContextVar("screen_notes", default=None)


def note(text: str) -> None:
    notes = _notes.get()
    if notes is not None and text not in notes:
        notes.append(text)


@contextmanager
def collecting() -> Iterator[List[str]]:
    """Collect notes for the block. Inside another one, they go to the outer list."""
    outer = _notes.get()
    if outer is not None:
        yield outer
        return
    notes: List[str] = []
    token = _notes.set(notes)
    try:
        yield notes
    finally:
        _notes.reset(token)


def attach(answer: Any, notes: List[str]) -> Any:
    """`answer` with the notes: a key of a dict, a text block after an image."""
    if not notes:
        return answer
    if isinstance(answer, dict):
        return {**answer, KEY: list(notes)}
    block = {"warnings": list(notes)}
    return [*answer, block] if isinstance(answer, list) else [answer, block]
