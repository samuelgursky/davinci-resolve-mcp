"""Who could have put this file here: the user, an administrator, or anyone?

The scripting library is native code and the scripting module is Python, and
this server loads both. So a file that was *found*, rather than named by the
operator, is used only when no other ordinary account could have supplied it.

Windows is not covered. Its file owners are not in the standard library
(`os.stat` reports 0 for every file), so everything there is accepted.
"""

from __future__ import annotations

import logging
import os
import stat
from typing import Optional

logger = logging.getLogger(__name__)

#: Groups whose members can already install software for everyone.
_ADMIN_GROUPS = ("admin", "sudo", "wheel")


def _is_administrator(uid: int) -> bool:
    import grp
    import pwd
    try:
        account = pwd.getpwuid(uid)
        groups = set(os.getgrouplist(account.pw_name, account.pw_gid))
    except (KeyError, OSError):
        return False  # no such account: an id nobody vouches for
    for name in _ADMIN_GROUPS:
        try:
            if grp.getgrnam(name).gr_gid in groups:
                return True
        except KeyError:
            continue
    return False


def distrust_reason(path: str, *, open_parents: bool = False) -> Optional[str]:
    """Why `path` must not be loaded, or None when it may be.

    Looks at the path and every folder above it, as written and with links
    resolved. Each must belong to this user, root or an administrator, and none
    may be writable by everyone. Writable by a group is accepted: the macOS
    installer sets that on its own folders. A shared folder that lets nobody
    replace another's entries (`/tmp`) is accepted unless it is the one holding
    `path`, where an added file could be picked up in place of the real one.

    `open_parents` also accepts folders open to everyone above the holding one,
    because the macOS installer leaves one above Developer/Scripting. What
    someone else puts there belongs to them, so the owner test still refuses it.
    """
    if not hasattr(os, "getuid"):
        return None
    trusted = {0, os.getuid()}
    for start in dict.fromkeys((os.path.abspath(path), os.path.realpath(path))):
        holder = os.path.dirname(start)
        current, below = start, None
        while current != below:
            try:
                info = os.lstat(current)
            except FileNotFoundError:
                info = None  # nothing here to load
            except OSError as exc:
                return f"{current} cannot be checked ({exc.strerror})"
            if info is not None:
                if info.st_uid not in trusted:
                    if not _is_administrator(info.st_uid):
                        return f"{current} belongs to another user (id {info.st_uid})"
                    trusted.add(info.st_uid)
                # A link's own permission bits mean nothing.
                if info.st_mode & stat.S_IWOTH and not stat.S_ISLNK(info.st_mode):
                    further_up = current not in (start, holder)
                    if not (further_up and (open_parents or info.st_mode & stat.S_ISVTX)):
                        return f"{current} can be changed by any user"
            current, below = os.path.dirname(current), current
    return None


#: Refusals already logged, so that one install is not reported on every lookup.
_reported = set()


def may_load(path: str, variable: str, *, open_parents: bool = False) -> bool:
    """Is it safe to load `path`? Says why not once, and which variable overrides it."""
    reason = distrust_reason(path, open_parents=open_parents)
    if reason is None:
        return True
    if (path, reason) not in _reported:
        _reported.add((path, reason))
        logger.warning("Not loading %s: %s. If you trust this install, name it in %s.", path, reason, variable)
    return False
