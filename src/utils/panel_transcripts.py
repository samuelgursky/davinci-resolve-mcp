"""Keeping hand-edited transcripts safe while the control panel changes them.

A clip's machine transcript lives in analysis.json, the hand edits in
transcript-corrections.json beside it, and the edit planners read a copy in the
project database. These helpers keep the three in step and one person's edits
from replacing another's.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from typing import Any, Dict, Optional

# Held while a clip's edits are read, checked and written. The panel answers
# every request on its own thread.
WRITES = threading.RLock()


def revision(corrections: Optional[Dict[str, Any]], transcription: Any) -> str:
    """Names the transcript a page was shown, so a save can tell it has changed since."""
    segments = transcription.get("segments") if isinstance(transcription, dict) else None
    shown = json.dumps([corrections, segments], sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(shown.encode("utf-8")).hexdigest()[:16]


def belongs_elsewhere(project_root: str, clip_dir: str) -> Optional[str]:
    """Why this clip's report must not be changed from here, or None.

    A batch job can reuse a report kept in another project's folder. It can be
    read, but its transcript is that project's.
    """
    clips = os.path.normcase(os.path.realpath(os.path.join(project_root, "clips")))
    folder = os.path.normcase(os.path.realpath(clip_dir))
    if os.path.dirname(folder) == clips:
        return None
    return (f"This clip's analysis belongs to another project ({os.path.dirname(os.path.dirname(clip_dir))}). "
            "Open that project to edit its transcript, or analyze the clip again in this one.")


def set_aside(path: str) -> str:
    """Rename replaced edits to a dated file beside them and return its path."""
    stem, extension = os.path.splitext(path)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    kept = f"{stem}.replaced-{stamp}{extension}"
    number = 2
    while os.path.lexists(kept):
        kept = f"{stem}.replaced-{stamp}-{number}{extension}"
        number += 1
    os.rename(path, kept)
    return kept
