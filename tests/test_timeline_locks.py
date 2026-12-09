"""Per-client timeline locks.

A networked server serves several MCP clients. While one client holds the lock
on a timeline, a write from another client that would land on it is refused
with TIMELINE_LOCKED before anything runs. These tests drive the real guarded
tool functions against a fake project with two timelines, and stand in for MCP
clients by setting the SDK's request context to fake sessions: the same context
variable the transport sets per request.
"""
from __future__ import annotations

import gc
import os
import time
import unittest
from contextlib import contextmanager
from unittest import mock

import src.server as server
from src.utils import client_session, timeline_locks


class _Info:
    def __init__(self, name):
        self.name, self.version = name, "1"


class _Params:
    def __init__(self, name):
        self.clientInfo = _Info(name)


class _Session:
    def __init__(self, name):
        self.client_params = _Params(name)


class _Ctx:
    def __init__(self, session):
        self.session = session


@contextmanager
def as_client(session):
    from mcp.server.lowlevel.server import request_ctx

    token = request_ctx.set(_Ctx(session))
    try:
        client_session.note_request("test")
        yield
    finally:
        request_ctx.reset(token)


class _Item:
    def __init__(self, name):
        self.name = name

    def GetName(self):
        return self.name

    def SetName(self, name):
        self.name = name
        return True


class _Timeline:
    def __init__(self, name, uid):
        self.name, self.uid = name, uid
        self.items = [_Item(f"{name}-clip-0")]

    def GetName(self):
        return self.name

    def SetName(self, name):
        self.name = name
        return True

    def GetUniqueId(self):
        return self.uid

    def GetItemListInTrack(self, track_type, index):
        return list(self.items) if (track_type, index) == ("video", 1) else []


class _Project:
    def __init__(self, timelines, current):
        self.timelines, self.current = timelines, current

    def GetName(self):
        return "Lock Test"

    def GetUniqueId(self):
        return "proj-1"

    def GetTimelineCount(self):
        return len(self.timelines)

    def GetTimelineByIndex(self, index):
        return self.timelines[index - 1] if 1 <= index <= len(self.timelines) else None

    def GetCurrentTimeline(self):
        return self.current

    def SetCurrentTimeline(self, tl):
        self.current = tl
        return True


class TimelineLockTests(unittest.TestCase):
    def setUp(self):
        client_session._reset_for_test()
        timeline_locks._reset_for_test()
        self.a = _Timeline("A edit", "uid-a")
        self.b = _Timeline("B scratch", "uid-b")
        self.proj = _Project([self.a, self.b], current=self.a)
        for target, value in (("_check", (object(), self.proj, None)),):
            p = mock.patch.object(server, target, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(server, "_confirm_token_required", lambda: False)
        p.start()
        self.addCleanup(p.stop)
        self.alice, self.bob = _Session("alice-agent"), _Session("bob-agent")
        self.addCleanup(timeline_locks._reset_for_test)
        self.addCleanup(client_session._reset_for_test)

    def rename_item(self, **extra):
        return server.timeline_item("set_name", {"item_index": 0, "name": "renamed", **extra})

    def test_another_clients_write_is_refused_and_nothing_runs(self):
        with as_client(self.alice):
            self.assertTrue(server.timeline("lock", {})["success"])
        with as_client(self.bob):
            refused = self.rename_item()
        self.assertEqual(refused["error"]["code"], "TIMELINE_LOCKED")
        self.assertIn("alice-agent", refused["error"]["message"])
        self.assertEqual(self.a.items[0].name, "A edit-clip-0", "the refused write ran")
        self.assertEqual(refused["error"]["state"]["lock"]["timeline"]["id"], "uid-a")

    def test_the_holder_writes_as_before(self):
        with as_client(self.alice):
            server.timeline("lock", {})
            result = self.rename_item()
        self.assertNotIn("error", result)
        self.assertEqual(self.a.items[0].name, "renamed")

    def test_other_timelines_reads_and_dry_runs_are_unaffected(self):
        with as_client(self.alice):
            server.timeline("lock", {})
        with as_client(self.bob):
            other = self.rename_item(timeline_id="uid-b")
            read = server.timeline_item("get_name", {"item_index": 0})
        self.assertNotIn("error", other)
        self.assertEqual(self.b.items[0].name, "renamed")
        self.assertEqual(read["name"], "A edit-clip-0")
        self.assertIs(self.proj.current, self.a)

    def test_a_pinned_write_onto_the_locked_timeline_is_refused(self):
        self.proj.current = self.b
        with as_client(self.alice):
            server.timeline("lock", {"timeline_id": "uid-a"})
        self.assertIs(self.proj.current, self.b, "locking must not switch timelines")
        with as_client(self.bob):
            refused = self.rename_item(timeline_id="uid-a")
        self.assertEqual(refused["error"]["code"], "TIMELINE_LOCKED")
        self.assertEqual(self.a.items[0].name, "A edit-clip-0")
        self.assertIs(self.proj.current, self.b, "the pin must be restored after a refusal")

    def test_renaming_a_locked_timeline_is_refused(self):
        with as_client(self.alice):
            server.timeline("lock", {})
        with as_client(self.bob):
            refused = server.timeline("set_name", {"name": "stolen"})
        self.assertEqual(refused["error"]["code"], "TIMELINE_LOCKED")
        self.assertEqual(self.a.name, "A edit")

    def test_deleting_a_locked_timeline_is_refused(self):
        with as_client(self.alice):
            server.timeline("lock", {"timeline_id": "uid-b"})
        with as_client(self.bob):
            refused = server.media_pool("delete_timelines", {"timeline_ids": ["uid-b"]})
        self.assertEqual(refused["error"]["code"], "TIMELINE_LOCKED")

    def test_a_second_client_cannot_take_or_release_the_lock(self):
        with as_client(self.alice):
            server.timeline("lock", {"note": "conforming reel 2"})
        with as_client(self.bob):
            taken = server.timeline("lock", {})
            released = server.timeline("unlock", {})
            listing = server.timeline("list_locks", {})
        self.assertEqual(taken["error"]["code"], "TIMELINE_LOCKED")
        self.assertEqual(released["error"]["code"], "TIMELINE_LOCKED")
        self.assertEqual(listing["count"], 1)
        lock = listing["locks"][0]
        self.assertEqual(lock["client"]["name"], "alice-agent")
        self.assertEqual(lock["note"], "conforming reel 2")
        self.assertFalse(lock["yours"])

    def test_unlock_frees_the_timeline(self):
        with as_client(self.alice):
            server.timeline("lock", {})
            self.assertTrue(server.timeline("unlock", {})["released"])
        with as_client(self.bob):
            self.assertNotIn("error", self.rename_item())

    def test_unlock_all(self):
        with as_client(self.alice):
            server.timeline("lock", {"timeline_id": "uid-a"})
            server.timeline("lock", {"timeline_id": "uid-b"})
            self.assertEqual(server.timeline("unlock", {"all": True})["released"], 2)
        self.assertFalse(timeline_locks.any_locks())

    def test_a_lock_lapses_when_its_holder_disconnects(self):
        holder = _Session("short-lived")
        with as_client(holder):
            server.timeline("lock", {})
        del holder
        gc.collect()
        with as_client(self.bob):
            self.assertNotIn("error", self.rename_item())
            lapsed = server.timeline("list_locks", {})
        self.assertEqual(lapsed["count"], 0)

    def test_a_lock_lapses_when_its_holder_is_idle(self):
        with as_client(self.alice):
            server.timeline("lock", {})
        rec = client_session._RECORDS[next(iter(client_session._RECORDS))]
        rec["last_seen"] = time.time() - 10_000
        with mock.patch.dict(os.environ, {timeline_locks.IDLE_ENV: "60"}), as_client(self.bob):
            self.assertNotIn("error", self.rename_item())

    def test_without_a_client_nothing_is_refused_or_locked(self):
        with as_client(self.alice):
            server.timeline("lock", {})
        # The batch CLI and the control panel have no MCP session.
        self.assertNotIn("error", self.rename_item())
        self.assertEqual(server.timeline("lock", {})["error"]["code"], "NO_MCP_CLIENT")

    def test_no_resolve_read_when_nothing_is_locked(self):
        with as_client(self.bob), mock.patch.object(
                server, "_check", side_effect=AssertionError("lock check read Resolve")):
            self.assertIsNone(server._timeline_lock_check("timeline_item", "set_name", {}))


class GranularLockTests(unittest.TestCase):
    """The --full server's timeline writes honour the same locks."""

    def setUp(self):
        client_session._reset_for_test()
        timeline_locks._reset_for_test()
        self.a = _Timeline("A edit", "uid-a")
        self.proj = _Project([self.a, _Timeline("B scratch", "uid-b")], current=self.a)
        p = mock.patch.object(server, "_check", return_value=(object(), self.proj, None))
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(timeline_locks._reset_for_test)
        self.addCleanup(client_session._reset_for_test)
        self.alice, self.bob = _Session("alice-agent"), _Session("bob-agent")

    def test_granular_timeline_write_is_refused_but_navigation_is_not(self):
        from src.granular import timeline as G

        with as_client(self.alice):
            server.timeline("lock", {})
        with as_client(self.bob), \
                mock.patch("src.granular.timeline._get_timeline",
                           side_effect=AssertionError("the refused write ran"), create=True):
            refused = G.timeline_set_name("stolen")
        self.assertEqual(refused["code"] if "code" in refused else refused["error"]["code"],
                         "TIMELINE_LOCKED")
        self.assertEqual(self.a.name, "A edit")
        from src.utils import destructive_hook as H
        self.assertIn("set_current_timeline", H.GRANULAR_LOCK_EXEMPT)


class WritesCurrentTimelineTests(unittest.TestCase):
    def test_classification(self):
        from src.utils import destructive_hook as H

        self.assertTrue(H.writes_current_timeline("timeline", "delete_clips"))
        self.assertTrue(H.writes_current_timeline("timeline", "set_name"))
        self.assertFalse(H.writes_current_timeline("timeline", "duplicate"))
        self.assertFalse(H.writes_current_timeline("media_pool", "import_media"))
        self.assertFalse(H.writes_current_timeline("project_settings", "set_setting"))
        self.assertTrue(H.writes_current_timeline("media_pool", "append_to_timeline"))


if __name__ == "__main__":
    unittest.main()
