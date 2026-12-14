"""The named operation surface the in-app bridge exposes. Stdlib-only.

`resolve_bridge` is transport: authentication, framing, lifecycle. This is what
it is allowed to *do*. The split matters because the transport is generic and the
surface is the actual security boundary.

## Named operations, not a method-name proxy

The tempting design is one generic `call(object, method, args)` with a
method-name prefix allowlist. It costs nothing to write and covers the whole API.
It is also not a security boundary: `startswith("Delete")` admits
`DeleteProject`, and prefix-matched `Import`/`Export` admit arbitrary filesystem
paths. Anything that reaches the socket then has the run of the project.

So operations are named, arguments are validated, and paths are checked against
configured roots. Adding an operation is a deliberate act.

## The generic `call` operation, and its actual security model

`call` proxies one method invocation onto a live Resolve object, which is what
lets the MCP server's existing call sites work over the bridge unchanged. It is
deliberately NOT gated by a method-name allowlist — that was never a security
boundary anyway (`startswith("Delete")` admits `DeleteProject`).

The honest model: **`call` is gated by the token, and that is stronger than the
baseline it replaces.** Resolve's own external scripting API has no
authentication at all — any local process that can load `fusionscript` gets
unrestricted control of the running application. This bridge adds HMAC-signed
requests, one-use nonces, a freshness window, loopback-only binding and
pre-auth bounds on top of the same capability. Refusing `call` on security
grounds while native scripting sits wide open would be theatre.

What `call` genuinely constrains:

- **Only objects the API itself returned.** Targets are either one of the named
  roots or a handle this bridge minted from a Resolve return value. A caller can
  never name an arbitrary Python object, reach a module, or touch `__globals__`.
- **Dunder and private names are refused**, so `__class__`/`__globals__`
  traversal is closed.
- **Fusion's methods that run code are refused** (`Execute`, `RunScript`): the
  server never runs code it was handed, and no tool of it needs them.
- **The handle table is bounded and session-scoped.** An unbounded table is a
  slow memory leak inside Resolve — every enumerated timeline item pinning a
  live proxy object forever.

The named operations below still exist and remain the stricter surface. Use them
when a caller only needs the common path; use `call` when the existing code has
to work unmodified.

## Reads may be broad; writes are narrow

Reading cannot damage a project, so the read surface covers what an agent needs
to orient. Writes are deliberately few here: this bridge exists to reach the free
edition, and the destructive surface belongs behind the main server's existing
confirm-token and versioning discipline, not duplicated inside Resolve where
neither is available.

**This is a subset, and says so.** `health` reports exactly which operations
exist, so a caller discovers the surface rather than assuming parity with the
direct transport.

## Lifecycle operations act on the bridge, not the project

`shutdown` and `reload` stop the listener. They exist because the launcher blocks
— the script that started the bridge cannot be re-run while it is alive, and the
runtime inside Resolve's Scripts folder is a copy taken at install time, so a
repository change strands a stale bridge with no way back short of quitting
Resolve. `reload` re-imports from disk in place and needs no UI interaction.

They carry no gate beyond the token, deliberately: a caller holding it can
already drive Resolve through `call`, so refusing them would guard nothing while
removing the only remote recovery path.

## False is an error

Resolve's API returns False or None for failure far more often than it raises.
`_call(..., false_is_error=True)` turns that into a real failure instead of a
silent success — the single most common way these connectors lie.
"""

from __future__ import annotations

import os
from collections import OrderedDict
from typing import Any, Callable, Dict, List, Optional, Tuple

PROTOCOL_SURFACE_VERSION = "1.0"


class OperationError(RuntimeError):
    """A refused or failed operation, carrying a stable code."""

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


# ── path policy ──────────────────────────────────────────────────────────────


class PathPolicy:
    """Confine filesystem arguments to configured roots, after symlink resolution.

    Resolution happens before the check, so a symlink pointing out of an allowed
    root is rejected rather than followed.
    """

    def __init__(self, media_roots: List[str], output_roots: List[str]) -> None:
        self.media_roots = self._normalize(media_roots, "media")
        self.output_roots = self._normalize(output_roots, "output")

    @staticmethod
    def _normalize(roots: Any, kind: str) -> Tuple[str, ...]:
        if not isinstance(roots, list) or not roots:
            raise OperationError("policy_invalid", f"no {kind} roots configured")
        resolved = []
        for raw in roots:
            if not isinstance(raw, str) or not raw:
                raise OperationError("policy_invalid", f"invalid {kind} root")
            resolved.append(os.path.realpath(os.path.expanduser(raw)))
        return tuple(dict.fromkeys(resolved))

    @staticmethod
    def _under(path: str, roots: Tuple[str, ...]) -> bool:
        return any(path == root or path.startswith(os.path.join(root, "")) for root in roots)

    def input_file(self, raw: Any) -> str:
        if not isinstance(raw, str) or not raw:
            raise OperationError("invalid_path", "input path must be a non-empty string")
        expanded = os.path.expanduser(raw)
        if not os.path.isabs(expanded):
            raise OperationError("invalid_path", "input path must be absolute")
        path = os.path.realpath(expanded)
        if not os.path.isfile(path):
            raise OperationError("input_not_found", "input file does not exist", path=raw)
        if not self._under(path, self.media_roots):
            raise OperationError("path_not_allowed", "input path is outside the configured media roots")
        return path


# ── the surface ──────────────────────────────────────────────────────────────


class ResolveOperations:
    """Explicit router over Resolve's native proxy objects."""

    #: Read-only: cannot damage a project, so the surface is generous.
    READ_OPERATIONS = (
        "health",
        "list_projects",
        "get_project",
        "list_timelines",
        "get_timeline",
        "list_media",
        "get_render_formats",
    )
    #: Writes: deliberately narrow. Destructive work stays behind the main
    #: server's confirm-token + versioning discipline, which does not exist here.
    WRITE_OPERATIONS = (
        "save_project",
        "set_current_timeline",
    )
    #: The transparent proxy. See the module docstring for its security model.
    PROXY_OPERATIONS = ("call", "release_handles", "list_methods", "get_attribute", "get_item", "set_item")
    #: Lifecycle: they act on the bridge, never on the project. Separated from the
    #: write surface so "writes stay narrower than reads" keeps measuring what it
    #: was written to measure.
    LIFECYCLE_OPERATIONS = ("shutdown", "reload")
    OPERATIONS = READ_OPERATIONS + WRITE_OPERATIONS + PROXY_OPERATIONS + LIFECYCLE_OPERATIONS

    #: Handle-table ceiling. Every entry pins a live Resolve proxy object, so an
    #: unbounded table is a memory leak inside Resolve that grows with every
    #: timeline item anyone enumerates. Oldest entries are evicted; a caller that
    #: loses a handle gets a clear `stale_handle` error and can re-fetch.
    MAX_HANDLES = 16384

    #: Elements carried out of one encoded return value. A timeline-scale
    #: enumeration has to fit: the old 500 silently halved an 864-item
    #: `AppendToTimeline` return, and the caller counted the 500 it got as the
    #: whole truth (a 432+432 variant read back as 250+250, issue: silence-ripple
    #: audio_accounting). Whatever the ceiling is, exceeding it is now REPORTED
    #: — see `_encode` — because a short list that looks complete is the failure
    #: mode, not the bound itself. The client refuses a read that did not fit, so
    #: this has to clear a long timeline's track; half the handle table is left for
    #: what the caller already holds.
    DEFAULT_MAX_ITEMS = 8192

    def __init__(
        self,
        resolve: Any,
        *,
        media_roots: List[str],
        output_roots: List[str],
        max_items: int = DEFAULT_MAX_ITEMS,
        lifecycle: Optional[Callable[[str], Dict[str, Any]]] = None,
    ) -> None:
        if resolve is None:
            raise OperationError("resolve_unavailable", "Resolve object is not available")
        self.resolve = resolve
        # Supplied by whatever owns the listener (the launcher). Absent means the
        # lifecycle operations report `capability_unavailable` rather than
        # pretending to stop something they have no handle on.
        self._lifecycle = lifecycle
        self.policy = PathPolicy(media_roots, output_roots)
        # Capped at MAX_HANDLES, not at some larger round number: every live
        # object in an encoded list mints a handle, so a list longer than the
        # table evicts its own earliest entries before the client can use them
        # and hands back handles that are already `stale_handle`. A ceiling
        # above the table would trade a short list for a poisoned one.
        self.max_items = max(1, min(int(max_items), self.MAX_HANDLES))
        #: Set by `_encode` when a return value did not fit, read by the ops
        #: that encode. Not a counter across calls — it answers "was THIS reply
        #: complete", which is the only question a caller can act on.
        self._encode_truncation: List[Dict[str, Any]] = []
        #: Does the client of this reply read `__pairs__` in one? See `_encode`.
        self._client_reads_pairs = False
        #: What `health` last learned from Resolve, for `busy_health`.
        self._identity: Dict[str, Any] = {"product": None, "version": None, "edition": None}
        self._routes: Dict[str, Callable[[Dict[str, Any]], Any]] = {
            name: getattr(self, f"op_{name}") for name in self.OPERATIONS
        }
        # Handles are session-scoped: a new ResolveOperations means new ids, so a
        # stale handle from a previous bridge run can never silently resolve to a
        # different object.
        self._handles: "OrderedDict[str, Any]" = OrderedDict()
        self._handle_counter = 0
        self._session = os.urandom(4).hex()

    # -- plumbing ---------------------------------------------------------

    def dispatch(self, operation: str, arguments: Optional[Dict[str, Any]] = None) -> Any:
        route = self._routes.get(operation)
        if route is None:
            raise OperationError(
                "operation_not_allowed",
                f"operation {operation!r} is not exposed by this bridge",
                available=sorted(self.OPERATIONS),
            )
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise OperationError("invalid_arguments", "arguments must be an object")
        return route(arguments)

    @staticmethod
    def _call(obj: Any, method: str, *args: Any, false_is_error: bool = False) -> Any:
        fn = getattr(obj, method, None)
        if not callable(fn):
            raise OperationError("capability_unavailable", f"Resolve does not expose {method} in this build")
        value = fn(*args)
        if false_is_error and (value is False or value is None):
            raise OperationError("operation_failed", f"Resolve returned failure from {method}")
        return value

    def _project_manager(self) -> Any:
        manager = self._call(self.resolve, "GetProjectManager")
        if manager is None:
            raise OperationError("resolve_not_ready", "Resolve has no project manager yet")
        return manager

    def _project(self) -> Any:
        project = self._call(self._project_manager(), "GetCurrentProject")
        if project is None:
            raise OperationError("no_project", "no Resolve project is currently open")
        return project

    def _timeline(self, arguments: Dict[str, Any]) -> Any:
        project = self._project()
        name = arguments.get("timeline_name")
        if not name:
            timeline = self._call(project, "GetCurrentTimeline")
            if timeline is None:
                raise OperationError("no_timeline", "no current timeline is selected")
            return timeline
        matches = []
        for index in range(1, int(self._call(project, "GetTimelineCount") or 0) + 1):
            candidate = self._call(project, "GetTimelineByIndex", index)
            if candidate is not None and self._call(candidate, "GetName") == name:
                matches.append(candidate)
        if not matches:
            raise OperationError("not_found", f"timeline {name!r} was not found")
        if len(matches) > 1:
            # Resolve permits duplicate timeline names; acting on an arbitrary
            # one of them is exactly the kind of silent wrong-target this refuses.
            raise OperationError("ambiguous_locator", f"more than one timeline is named {name!r}")
        return matches[0]

    # -- reads ------------------------------------------------------------

    def op_health(self, _arguments: Dict[str, Any]) -> Dict[str, Any]:
        manager = self._project_manager()
        project = self._call(manager, "GetCurrentProject")
        product = str(self._call(self.resolve, "GetProductName") or "")
        self._identity = {
            "product": product,
            "version": self._call(self.resolve, "GetVersionString"),
            "edition": "studio" if "studio" in product.lower() else "free",
        }
        return {
            "connected": True,
            **self._identity,
            "current_page": self._call(self.resolve, "GetCurrentPage"),
            "current_project": self._call(project, "GetName") if project is not None else None,
            **self._surface(),
        }

    def busy_health(self) -> Dict[str, Any]:
        """`health` while another call occupies Resolve: nothing here asks it anything.

        `connected` is None because nobody can tell until that call returns.
        """
        return {"connected": None, **self._identity, "current_page": None, "current_project": None,
                **self._surface()}

    def _surface(self) -> Dict[str, Any]:
        return {
            "surface_version": PROTOCOL_SURFACE_VERSION,
            # Handles are scoped to this id. A client that sees it change knows
            # its handles are gone — which is how `reload` is waited on, since
            # the bridge comes back on the same port with a new object graph.
            "session": self._session,
            # The caller discovers the surface rather than assuming parity with
            # the direct transport — this bridge is deliberately a subset.
            "operations": sorted(self.OPERATIONS),
            "read_operations": sorted(self.READ_OPERATIONS),
            "write_operations": sorted(self.WRITE_OPERATIONS),
            # False when nothing owns the listener, so a client can tell
            # "this bridge cannot be stopped remotely" from "I forgot to ask".
            "lifecycle_available": self._lifecycle is not None,
            "policy": {
                "media_roots": list(self.policy.media_roots),
                "output_roots": list(self.policy.output_roots),
                "max_items": self.max_items,
            },
        }

    def op_list_projects(self, _arguments: Dict[str, Any]) -> Dict[str, Any]:
        manager = self._project_manager()
        current = self._call(manager, "GetCurrentProject")
        database = self._call(manager, "GetCurrentDatabase") or {}
        if isinstance(database, dict):
            database = {k: v for k, v in database.items() if k != "IpAddress"}
        return {
            "folder": self._call(manager, "GetCurrentFolder"),
            "projects": list(self._call(manager, "GetProjectListInCurrentFolder") or [])[: self.max_items],
            "current_project": self._call(current, "GetName") if current else None,
            "database": database,
        }

    def op_get_project(self, _arguments: Dict[str, Any]) -> Dict[str, Any]:
        project = self._project()
        return {
            "name": self._call(project, "GetName"),
            "timeline_count": int(self._call(project, "GetTimelineCount") or 0),
            "current_timeline": (
                self._call(self._call(project, "GetCurrentTimeline"), "GetName")
                if self._call(project, "GetCurrentTimeline") is not None
                else None
            ),
        }

    def op_list_timelines(self, _arguments: Dict[str, Any]) -> Dict[str, Any]:
        project = self._project()
        count = int(self._call(project, "GetTimelineCount") or 0)
        timelines = []
        for index in range(1, min(count, self.max_items) + 1):
            timeline = self._call(project, "GetTimelineByIndex", index)
            if timeline is None:
                continue
            timelines.append({
                "index": index,
                "name": self._call(timeline, "GetName"),
                "start_frame": self._call(timeline, "GetStartFrame"),
                "end_frame": self._call(timeline, "GetEndFrame"),
            })
        return {"timelines": timelines, "total": count, "truncated": count > self.max_items}

    def op_get_timeline(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        timeline = self._timeline(arguments)
        tracks = []
        for track_type in ("video", "audio", "subtitle"):
            count = int(self._call(timeline, "GetTrackCount", track_type) or 0)
            for index in range(1, count + 1):
                tracks.append({
                    "type": track_type,
                    "index": index,
                    "name": self._call(timeline, "GetTrackName", track_type, index),
                    "enabled": self._call(timeline, "GetIsTrackEnabled", track_type, index),
                    "locked": self._call(timeline, "GetIsTrackLocked", track_type, index),
                })
        return {
            "name": self._call(timeline, "GetName"),
            "start_frame": self._call(timeline, "GetStartFrame"),
            "end_frame": self._call(timeline, "GetEndFrame"),
            "start_timecode": self._call(timeline, "GetStartTimecode"),
            "tracks": tracks,
        }

    def op_list_media(self, _arguments: Dict[str, Any]) -> Dict[str, Any]:
        pool = self._call(self._project(), "GetMediaPool")
        root = self._call(pool, "GetRootFolder", false_is_error=True)
        clips: List[Dict[str, Any]] = []
        pending = [root]
        seen = set()
        while pending and len(clips) < self.max_items:
            folder = pending.pop()
            unique = str(self._call(folder, "GetUniqueId"))
            if unique in seen:
                continue
            seen.add(unique)
            for clip in list(self._call(folder, "GetClipList") or []):
                if len(clips) >= self.max_items:
                    break
                props = self._call(clip, "GetClipProperty") or {}
                raw_path = str(props.get("File Path", "") or "")
                clips.append({
                    "name": self._call(clip, "GetName"),
                    # A path outside the configured roots is reported as such
                    # rather than leaked: the bridge should not become a way to
                    # enumerate the filesystem.
                    "file_path": raw_path if self._path_visible(raw_path) else "<outside-allowed-roots>",
                    "duration": props.get("Duration"),
                    "fps": props.get("FPS"),
                    "resolution": props.get("Resolution"),
                })
            pending.extend(list(self._call(folder, "GetSubFolderList") or []))
        return {"clips": clips, "truncated": len(clips) >= self.max_items}

    def _path_visible(self, raw: str) -> bool:
        if not raw:
            return False
        try:
            resolved = os.path.realpath(os.path.expanduser(raw))
        except OSError:
            return False
        return self.policy._under(resolved, self.policy.media_roots)

    def op_get_render_formats(self, _arguments: Dict[str, Any]) -> Dict[str, Any]:
        project = self._project()
        formats = self._call(project, "GetRenderFormats") or {}
        return {
            "formats": formats,
            "current": self._call(project, "GetCurrentRenderFormatAndCodec") or {},
        }

    # -- writes -----------------------------------------------------------

    def op_save_project(self, _arguments: Dict[str, Any]) -> Dict[str, Any]:
        self._project()
        return {"saved": bool(self._call(self._project_manager(), "SaveProject", false_is_error=True))}

    def op_set_current_timeline(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        name = arguments.get("timeline_name")
        if not isinstance(name, str) or not name.strip():
            raise OperationError("invalid_arguments", "timeline_name is required")
        timeline = self._timeline({"timeline_name": name})
        project = self._project()
        self._call(project, "SetCurrentTimeline", timeline, false_is_error=True)
        active = self._call(project, "GetCurrentTimeline")
        active_name = self._call(active, "GetName") if active is not None else None
        if active_name != name:
            raise OperationError(
                "operation_failed",
                f"Resolve accepted the change to timeline {name!r}, but {active_name!r} is the current one",
            )
        return {"current_timeline": active_name}


# ── the transparent proxy ────────────────────────────────────────────────────

    #: Roots a caller may start a chain from by name. Everything else must be a
    #: handle this bridge minted, and therefore already a descendant of the live
    #: `resolve` object.
    ROOT_NAMES = ("resolve", "project_manager", "project", "media_pool", "current_timeline")

    def _mint(self, obj: Any, shape: str = "?") -> str:
        self._handle_counter += 1
        handle = "h:%s:%d" % (self._session, self._handle_counter)
        self._handles[handle] = (obj, shape)
        # Bounded, **least-recently-used** — `_resolve_target` promotes on access,
        # so a handle in continuous use is never the one dropped. Measured on a
        # 400-item timeline: 6000 handles minted, a handle touched each round
        # still valid, an untouched one evicted and refusing with `stale_handle`.
        # That is the property that matters. An unbounded table would pin every
        # enumerated item for the session; a recycled id resolving to a
        # *different* object would be a wrong-target edit with no error anywhere.
        while len(self._handles) > self.MAX_HANDLES:
            self._handles.popitem(last=False)
        return handle

    def _shape_of(self, target: Any) -> str:
        """Provenance, used by the client as a method-set cache key.

        `type(obj).__name__` cannot serve: every live Resolve object is a
        `PyRemoteObject`, so caching on it makes the first object touched define
        `hasattr` for every object afterwards. Provenance — "whatever
        `resolve.GetProjectManager` returns" — actually discriminates, and costs
        nothing to compute.

        It is a *hint*, not a proof: it assumes one method always returns one
        shape. The client is required to re-verify before reporting a method
        **missing**, so a wrong hint can never manufacture an absence. A wrong
        hint in the other direction just yields a method that fails when called,
        which is what native Resolve does for every name anyway.
        """
        if isinstance(target, str) and target in self.ROOT_NAMES:
            return target
        entry = self._handles.get(target) if isinstance(target, str) else None
        return entry[1] if entry else "?"

    def _named_root(self, name: str) -> Any:
        if name == "resolve":
            return self.resolve
        manager = self._project_manager()
        if name == "project_manager":
            return manager
        project = self._call(manager, "GetCurrentProject")
        if name == "project":
            if project is None:
                raise OperationError("no_project", "no Resolve project is currently open")
            return project
        if project is None:
            raise OperationError("no_project", "no Resolve project is currently open")
        if name == "media_pool":
            return self._call(project, "GetMediaPool")
        if name == "current_timeline":
            timeline = self._call(project, "GetCurrentTimeline")
            if timeline is None:
                raise OperationError("no_timeline", "no current timeline is selected")
            return timeline
        raise OperationError("invalid_arguments", f"unknown root object {name!r}")

    def _resolve_target(self, target: Any) -> Any:
        if not isinstance(target, str) or not target:
            raise OperationError("invalid_arguments", "target must be a root name or a bridge handle")
        if target in self.ROOT_NAMES:
            return self._named_root(target)
        if target.startswith("h:"):
            if target in self._handles:
                self._handles.move_to_end(target)
                return self._handles[target][0]
            raise OperationError(
                "stale_handle",
                "that handle is no longer held by the bridge — re-fetch the object and retry",
                hint="handles are session-scoped and bounded; a restart or heavy enumeration evicts them",
            )
        raise OperationError(
            "invalid_arguments",
            f"target must be one of {list(self.ROOT_NAMES)} or a bridge-issued handle",
        )

    #: The keys that mean something on the wire, in both directions.
    _MARKER_KEYS = ("__handle__", "__pairs__")

    def _encode(self, value: Any, depth: int = 0, shape: str = "?") -> Any:
        """Resolve return value -> JSON-safe, minting handles for live objects.

        Every object produced by one call carries the same shape, including the
        elements of a returned list — a track's timeline items are homogeneous,
        which is exactly the case where sharing a cached method set pays.

        **Dropping elements is recorded, never silent.** A container longer than
        `max_items` used to come back shortened with nothing anywhere saying so,
        and a short list is indistinguishable from a genuinely short result: an
        864-clipInfo `AppendToTimeline` returned 500 items, the caller counted
        them, and a variant holding 432 video + 432 audio was reported to the
        operator as 250 + 250 — which reads exactly like 182 ranges failing to
        land. The bound itself is legitimate (see `max_items`); hiding it is
        not, so every drop is reported alongside the value.
        """
        if value is None or isinstance(value, (bool, int, float, str)):
            return value
        if depth > 6:
            return str(value)
        if isinstance(value, (list, tuple)):
            items = list(value)
            self._note_truncation(len(items), "list", depth, shape)
            return [self._encode(v, depth + 1, shape) for v in items[: self.max_items]]
        if isinstance(value, dict):
            pairs = list(value.items())
            self._note_truncation(len(pairs), "dict", depth, shape)
            encoded = [(k if isinstance(k, (int, float, str)) else str(k), self._encode(v, depth + 1, shape))
                       for k, v in pairs[: self.max_items]]
            # JSON keys are strings, and markers are keyed by frame number. The
            # same form keeps a project's own "__handle__" key (metadata is free
            # text) from reading as one of this bridge's objects.
            if self._client_reads_pairs and any(
                    not isinstance(k, str) or k in self._MARKER_KEYS for k, _ in encoded):
                return {"__pairs__": [[k, v] for k, v in encoded]}
            return {str(k): v for k, v in encoded}
        return {
            "__handle__": self._mint(value, shape),
            "__type__": type(value).__name__,
            "__shape__": shape,
        }

    def _note_truncation(self, total: int, kind: str, depth: int, shape: str) -> None:
        if total <= self.max_items:
            return
        self._encode_truncation.append({
            "shape": shape, "kind": kind, "depth": depth,
            "returned": self.max_items, "total": total,
            "dropped": total - self.max_items,
        })

    def _encoded(self, value: Any, shape: str, pairs: Any = False) -> Dict[str, Any]:
        """Encode one return value into a reply, carrying any truncation with it.

        The `truncated` block is the whole point: a caller that reads `value` as
        a complete answer is wrong exactly when this key is present, and it
        cannot know that from the value alone.
        """
        self._encode_truncation = []
        self._client_reads_pairs = pairs is True
        encoded = self._encode(value, shape=shape)
        reply: Dict[str, Any] = {"value": encoded}
        if self._encode_truncation:
            dropped = sum(row["dropped"] for row in self._encode_truncation)
            reply["truncated"] = {
                "dropped": dropped,
                "limit": self.max_items,
                "containers": self._encode_truncation[:8],
                "hint": (
                    "This reply is INCOMPLETE — the value is not evidence of how many "
                    "items exist. Re-read in smaller pieces, or count from the object "
                    "itself rather than from this list."
                ),
            }
            self._encode_truncation = []
        return reply

    def _decode(self, value: Any) -> Any:
        """Argument -> live object, rehydrating handles the bridge itself issued."""
        if isinstance(value, dict):
            handle = value.get("__handle__")
            if handle is not None:
                if len(value) != 1:
                    raise OperationError("invalid_arguments", "__handle__ must be the only key")
                return self._resolve_target(handle)
            if "__pairs__" in value:
                # A dict with non-string keys (see the client's _encode_argument).
                pairs = value["__pairs__"]
                if len(value) != 1 or not isinstance(pairs, list):
                    raise OperationError("invalid_arguments", "__pairs__ must be the only key and hold a list")
                return {self._decode_key(pair): self._decode(pair[1]) for pair in pairs}
            return {k: self._decode(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self._decode(v) for v in value]
        return value

    @staticmethod
    def _decode_key(pair: Any) -> Any:
        """The key of one ``[key, value]`` pair; only JSON scalars can be dict keys."""
        if not (isinstance(pair, list) and len(pair) == 2):
            raise OperationError("invalid_arguments", "a __pairs__ entry must be [key, value]")
        key = pair[0]
        if not (key is None or isinstance(key, (bool, int, float, str))):
            raise OperationError("invalid_arguments", "a __pairs__ key must be a number, string, bool or null")
        return key

    #: Fusion's ways to run a script, as methods and as the actions `DoAction` takes.
    _CODE_METHODS = ("execute", "runscript")

    def op_call(self, arguments: Dict[str, Any]) -> Any:
        """Invoke one method on a live Resolve object. See the module docstring.

        Returns whatever Resolve returned, verbatim — including False. The proxy
        is transparent on purpose: the MCP server's existing call sites already
        interpret False correctly, and re-interpreting it here would change the
        meaning of code that was written against the native API.
        """
        method = arguments.get("method")
        if not isinstance(method, str) or not method:
            raise OperationError("invalid_arguments", "method must be a non-empty string")
        if method.startswith("_"):
            # Closes __class__/__globals__/__reduce__ traversal off the live object.
            raise OperationError("method_not_allowed", "private and dunder attributes are not reachable")
        target_key = arguments.get("target", "resolve")
        target = self._resolve_target(target_key)
        if target is None:
            raise OperationError("not_found", "the requested object is not available right now")
        fn = getattr(target, method, None)
        if not callable(fn):
            raise OperationError(
                "capability_unavailable",
                f"{type(target).__name__} has no callable {method!r} in this Resolve build",
            )
        raw_args = arguments.get("args") or []
        if not isinstance(raw_args, list):
            raise OperationError("invalid_arguments", "args must be a list")
        if len(raw_args) > 64:
            raise OperationError("invalid_arguments", "too many arguments")
        action = raw_args[0] if method in ("DoAction", "QueueAction") and raw_args else method
        if str(action).lower() in self._CODE_METHODS:
            raise OperationError("method_not_allowed", f"{action} runs code, which this bridge never does")
        try:
            result = fn(*[self._decode(a) for a in raw_args])
        except OperationError:
            raise
        except Exception as exc:
            raise OperationError(
                "resolve_raised",
                f"Resolve raised while running {method}: {str(exc)[:200]}",
            )
        return self._encoded(result, shape=f"{self._shape_of(target_key)}.{method}", pairs=arguments.get("pairs"))

    def op_list_methods(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """The public attribute names on a target — what `hasattr` should answer.

        The proxy needs this. Without it a `__getattr__`-based proxy claims every
        name exists, so capability detection — `getattr(obj, "CreateMagicMask",
        None)` — silently passes for methods this Resolve build does not have,
        and the failure resurfaces later as an unrelated error.

        **`dir()` is the whole answer; do not filter with `callable(getattr(...))`.**
        Two measured reasons, both specific to Resolve's Python objects:

        1. It cannot reject anything. Resolve's bridge fabricates a callable for
           *any* attribute name, so the test is true by construction — that is the
           documented limitation this operation exists to work around, and `dir()`
           is the only thing that tells the truth.
        2. It is ruinously slow. Each `getattr` is an IPC round trip into Resolve,
           so filtering costs one round trip **per name**: measured at 5-10 ms for
           a 30-88 method object against 0.85 ms for an ordinary call. Removing it
           makes introspection as cheap as any other call.

        `type()` is returned for diagnostics only. It is **not** an identity: every
        live Resolve object is a `PyRemoteObject` regardless of what it is, so
        anything that caches on it conflates a Timeline with the Resolve root.
        """
        target_key = arguments.get("target", "resolve")
        target = self._resolve_target(target_key)
        names = sorted(name for name in dir(target) if not name.startswith("_"))
        return {"type": type(target).__name__, "shape": self._shape_of(target_key), "methods": names}

    # -- lifecycle ---------------------------------------------------------
    #
    # These stop or restart the bridge, never the project. No extra gate beyond
    # the token: a caller holding it can already drive Resolve through `call`, so
    # refusing them here would guard nothing while removing the only way to
    # recover a stale bridge without quitting Resolve.

    def _lifecycle_stop(self, mode: str) -> Dict[str, Any]:
        if self._lifecycle is None:
            raise OperationError(
                "capability_unavailable",
                "this bridge was started without a lifecycle owner, so it cannot stop itself; "
                "quit the script inside Resolve instead",
            )
        outcome = self._lifecycle(mode) or {}
        # The reply has to be written before the listener goes away, so the
        # handler returns now and the teardown happens in the serve loop.
        return {"stopping": True, "mode": mode, **outcome}

    def op_shutdown(self, _arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Stop the listener so Workspace ▸ Scripts can start it again."""
        return self._lifecycle_stop("exit")

    def op_reload(self, _arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Re-import the runtime from disk and serve again, in the same process.

        The in-Resolve runtime is a copy taken at install time, so a repository
        change leaves the bridge stale with no way back except quitting Resolve.
        This closes that loop: re-run the installer, call `reload`, and the new
        code is live without touching the UI.

        Handles do not survive: the new `ResolveOperations` has a new session, so
        a client's existing proxies get `stale_handle` and re-fetch. That is the
        designed behaviour — silently resolving an old handle against a new object
        graph is the wrong-target failure the session scoping exists to prevent.
        """
        return self._lifecycle_stop("reload")

    #: Distinguishes "attribute is absent" from "attribute is present and None",
    #: which `getattr(obj, name, None)` cannot.
    _MISSING = object()

    def op_get_attribute(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Read a non-callable attribute — Resolve's API constants live here.

        `Timeline.Export(path, resolve.EXPORT_AAF, resolve.EXPORT_AAF_NEW)` is the
        documented way to export, and `resolve.AUDIO_SYNC_*` is the documented way
        to configure AutoSyncAudio. Both are plain attributes, and **`dir()` does
        not list them** — measured on 21.0.3.7, where `dir(resolve)` returns 34
        names and not one `EXPORT_*` among them.

        Without this operation the proxy answers `hasattr(resolve, "EXPORT_AAF")`
        with False, and the server's own resolver then falls back to passing the
        bare string `"EXPORT_AAF"` to Resolve. That is a silent degradation of the
        entire conform surface, which is why reading attributes is a first-class
        operation rather than something a caller works around.

        `kind` is reported rather than a bare value so a caller can tell a
        constant from a method from an absence, instead of inferring it from a
        None that could mean any of the three.
        """
        name = arguments.get("name")
        if not isinstance(name, str) or not name:
            raise OperationError("invalid_arguments", "name must be a non-empty string")
        if name.startswith("_"):
            raise OperationError("method_not_allowed", "private and dunder attributes are not reachable")
        target = self._resolve_target(arguments.get("target", "resolve"))
        try:
            value = getattr(target, name, self._MISSING)
        except Exception as exc:  # noqa: BLE001 - a raising getattr is an answer
            raise OperationError("resolve_raised", f"reading {name} raised: {str(exc)[:200]}")
        if value is self._MISSING:
            return {"kind": "absent"}
        if callable(value):
            # Left to `call`. Reported rather than returned because Resolve
            # fabricates a callable for names that do not exist, so "callable"
            # is not evidence the attribute is real — `dir()` is.
            return {"kind": "callable"}
        if value is None:
            # Measured on 21.0.3.7: `getattr(resolve, "Xyzzy_NotAThing")` returns
            # None rather than raising, so the sentinel above never fires on a
            # Resolve object and None cannot be told apart from absence. Reported
            # as its own kind instead of as a value, because returning it would
            # make `hasattr` true for every name anyone ever asks about — the
            # always-true trap this whole path exists to avoid.
            return {"kind": "none",
                    "note": "present-but-None; on Resolve objects this is indistinguishable "
                            "from absent, because getattr never raises"}
        encoded = self._encoded(value, shape=f"{self._shape_of(arguments.get('target', 'resolve'))}.{name}",
                                pairs=arguments.get("pairs"))
        return {"kind": "value", **encoded}

    @staticmethod
    def _item_key(arguments: Dict[str, Any]) -> Any:
        """The subscript of `get_item`/`set_item`: a string or a number, never bool."""
        key = arguments.get("key")
        if isinstance(key, bool) or not isinstance(key, (str, int, float)):
            raise OperationError("invalid_arguments", "key must be a string or a number")
        return key

    def op_get_item(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """`target[key]` on a live object: how Fusion hands out its Inputs.

        Fusion reaches an Input object by subscripting its Tool
        (`tool["XRefraction"]`), and the server's `fusion_comp` actions do the
        same, because the Input is what carries `GetConnectedOutput`,
        `SetExpression` and `GetKeyFrames`. Over `call` alone there is no way to
        express a subscript, so every one of those actions failed on the bridge
        with "'BridgeProxy' object is not subscriptable" (issue #451). The key is
        data, not an attribute name, so it opens no attribute traversal: only
        objects the bridge already handed out can be subscripted.
        """
        target_key = arguments.get("target", "resolve")
        target = self._resolve_target(target_key)
        if target is None:
            raise OperationError("not_found", "the requested object is not available right now")
        key = self._item_key(arguments)
        try:
            value = target[key]
        except Exception as exc:  # noqa: BLE001 - reported, as `call` does
            raise OperationError("resolve_raised", f"reading [{key!r}] raised: {str(exc)[:200]}")
        return self._encoded(value, shape=f"{self._shape_of(target_key)}[]", pairs=arguments.get("pairs"))

    def op_set_item(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """`target[key] = value` on a live object: how Fusion sets a keyframe.

        `tool[input][time] = value` is the documented way to key an animated
        Fusion Input, and the server's `add_keyframe` writes keys exactly so.
        The value is decoded like a `call` argument, so a proxy sent back
        arrives as the live object it stands for.
        """
        target = self._resolve_target(arguments.get("target", "resolve"))
        if target is None:
            raise OperationError("not_found", "the requested object is not available right now")
        key = self._item_key(arguments)
        value = self._decode(arguments.get("value"))
        try:
            target[key] = value
        except Exception as exc:  # noqa: BLE001 - reported, as `call` does
            raise OperationError("resolve_raised", f"setting [{key!r}] raised: {str(exc)[:200]}")
        return {"set": True}

    def op_release_handles(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Drop handles a client no longer needs, or all of them."""
        handles = arguments.get("handles")
        if handles is None:
            count = len(self._handles)
            self._handles.clear()
            return {"released": count, "all": True}
        if not isinstance(handles, list):
            raise OperationError("invalid_arguments", "handles must be a list")
        released = sum(1 for h in handles if self._handles.pop(h, None) is not None)
        return {"released": released, "all": False, "held": len(self._handles)}


def make_dispatch(operations: ResolveOperations) -> Callable[[str, Dict[str, Any]], Any]:
    """Adapt a `ResolveOperations` into the callable `Bridge` expects."""

    def dispatch(operation: str, arguments: Dict[str, Any]) -> Any:
        return operations.dispatch(operation, arguments)

    # For `health` while a call is running, which must not wait for Resolve.
    dispatch.busy_health = operations.busy_health
    return dispatch
