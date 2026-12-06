# Agent-Friendly CLI Guide (`davinci-resolve-cli`)

`davinci-resolve-cli` exposes every compound tool and action from `src/server.py` directly on the command line as a lightweight, zero-overhead alternative to running a persistent MCP server for local AI coding and video-editing agents.

---

## Why a CLI Alongside MCP?

Recent empirical studies and benchmarks comparing Model Context Protocol (MCP) servers against CLI-based agent workflows highlight why offering both surfaces matters:

- **Zero Ambient Token Cost (Progressive Disclosure):** Upfront MCP schema injection for large tool catalogs can consume tens of thousands of tokens before an agent starts reasoning. In the [`scalekit-inc/mcp-vs-cli-benchmark`](https://github.com/scalekit-inc/mcp-vs-cli-benchmark) suite, equivalent tasks consumed **1.3× to 80× more tokens** over naive MCP than via CLI (for example, 27,313 vs 1,365 tokens for repo metadata, and 400,013 vs 4,998 tokens for multi-item summarization). With `davinci-resolve-cli`, initial schema cost is **0 tokens**; the agent discovers actions on demand via `search` and `--describe`.
- **Lower Latency & Single-Process Batching:** Comparative analyses — including *MCP vs CLI for AI Agents: A Comparative Analysis of Tool Integration Strategies for Autonomous Systems* (Malik et al.) and *Network and Systems Performance Characterization of MCP-Enabled LLM Agents* (Ding et al., `arXiv:2511.07426`) — report **2–5× lower latency** for local workflows when avoiding protocol serialization overhead. Our `batch` mode executes multi-step edits in a single Python process and Resolve session.
- **Composability & Behavioral Predictability:** As shown in *Matched Capabilities, Different Behaviors* (Shi et al.), the tool interface shapes agent planning and recovery. `davinci-resolve-cli` pairs strict JSON `stdout` envelopes, semantic exit codes, `--fields` / `--limit` context protection, and `--dry-run` validation with Unix-style composability.

Use **MCP** when you need persistent multi-client governance or remote host prompts; use **`davinci-resolve-cli`** when local coding agents (Codex, Claude Code, Gemini CLI) are orchestrating complex edits with `ffmpeg`, `whisper-cli`, or custom scripts.

---

## Architecture

- **`src/cli.py`:** Zero business-logic duplication. Dynamically introspects `src/server.py` (`mcp._tool_manager._tools`) and `src/utils/tool_action_index.py` (`TOOL_ACTIONS`), reusing all existing Resolve guards, governance checks, and error categories.
- **`src/utils/cli_schema_cache.json`:** Lightweight prebuilt metadata index (`refresh-schema`) so `tools`, `search`, `--help`, `--describe`, and `openapi` respond instantaneously without importing FastMCP/Pydantic.
- **`bin/davinci-resolve-cli.mjs`:** Cross-platform Node wrapper (macOS, Linux, Windows) registered in `package.json` `"bin"`.

---

## Discovery Commands

```bash
# Check environment, binaries, schema cache, and Resolve scripting preference
davinci-resolve-cli doctor --json

# Inspect active project, timeline, page, and track counts in one lightweight call
davinci-resolve-cli inspect --json

# Check connected Resolve version, Studio status, and version-gated API capabilities
davinci-resolve-cli capabilities --json

# Search across all 500+ actions and local guides/skills
davinci-resolve-cli search reframe --limit 10 --json

# List all compound tools
davinci-resolve-cli tools --json

# List all actions for a specific tool
davinci-resolve-cli timeline_item_color --help --json

# Inspect schema, required/optional params, and indexing conventions (0-based vs 1-based)
davinci-resolve-cli timeline_item_color smart_reframe --describe

# Export full OpenAPI 3.1.0 specification
davinci-resolve-cli openapi --out openapi.json

# Refresh cached metadata after editing src/server.py
davinci-resolve-cli refresh-schema
```

---

## Context-Window Controls

Protect the agent's context window from large timeline or media-pool payloads:

- **`--fields a,b,c`:** Recursively project only the selected keys from output objects/lists.
- **`--limit N` and `--offset M`:** Paginate list responses and attach a `pagination` block (`total`, `limit`, `offset`, `count`, `has_more`, `next_offset`).
- **`--pick dotted.path`:** Extract a nested field directly (supports list indices like `topics.0.topic`). Exits with code `2` if the path does not exist.

```bash
davinci-resolve-cli knowledge topics --fields topic,category --limit 5 --offset 0 --json
davinci-resolve-cli knowledge topics --pick topics.0.topic --json
```

---

## Safety Rails, Idempotency & Batch Execution

- **`--dry-run`:** Validates tool, action, and required arguments and previews execution without mutating Resolve.
- **`--yes` / `--force`:** Non-interactive bypass for confirmation-gated actions (never hangs on TTY prompts).
- **`--if-not-exists`:** Skips creation when a matching resource already exists (`media_pool create_timeline`, `project_manager_folders create`, `gallery create_still_album`).
- **`--timeout <seconds>`:** Enforces an execution deadline (`SIGALRM` / `asyncio.wait_for`), returning exit code `124` on timeout.
- **`--params JSON | -`:** Pass nested JSON objects directly or via `stdin`.
- **`batch` (`--file PATH | --stdin`):** Pre-validates all steps upfront, optionally archives a timeline snapshot via `timeline_versioning.archive_current` (`--snapshot`), and executes every step in one Python process:

```bash
davinci-resolve-cli batch --stdin --snapshot --dry-run --json <<'EOF'
[
  {"tool": "media_pool", "action": "create_timeline", "params": {"name": "Reel_01"}},
  {"tool": "timeline_item_color", "action": "smart_reframe", "params": {"track_index": 1, "item_index": 0}}
]
EOF
```

Supports both JSON arrays and NDJSON (one JSON object per line), plus `--continue-on-error` for resilient partial-success reports.

---

## Generic Track Fan-Out (`for-each`) & Version-Safe API Bridge (`api`)

Apply **any** timeline-item action across all (or a range of) items on a track with `--snapshot` and `--dry-run`:

```bash
davinci-resolve-cli for-each timeline_item_color smart_reframe \
  --track-type video --track-index 1 --from-item 0 --to-item 4 --snapshot --dry-run --json
```

Access newer Resolve API methods (e.g. 21.1 / 21.2.x additions such as `PerformMulticamSmartSwitch`, `SetProperties`, `SetAudioMapping`, `StartCloneMedia`) safely without breaking legacy Resolve 19.x/20.x users:

```bash
# Discover live callable methods on an object
davinci-resolve-cli api methods timeline_item --pattern Smart --json

# Invoke a native method with has_method() capability check + destructive gate
davinci-resolve-cli api call timeline_item PerformMulticamSmartSwitch --args '[0]' --dry-run --json

# Monitor Resolve 21.2+ async AI / Quick Export jobs (version-safe)
davinci-resolve-cli ai-status --job all --json
davinci-resolve-cli ai-status --job reframe --watch --interval 1 --timeout 120 --json
```

If a method is unavailable on an older Resolve build, `api call` fails cleanly with `UNSUPPORTED_RESOLVE_VERSION` and exit code `2`.

---

## Ergonomic Shortcuts

| Shortcut | Expands To | Purpose |
|---|---|---|
| `status` | `resolve_control runtime_mode` | Check Resolve runtime & connection state |
| `reframe` | `timeline_item_color smart_reframe` | Apply Smart Reframe to a timeline item |
| `timeline-new` | `media_pool create_timeline` | Create a new timeline |
| `render-start` | `render start` | Start queued render jobs |
| `analyze` | `media_analysis analyze_file` | Run source-safe media analysis |

---

## Output Envelope & Semantic Exit Codes

When `--json` is passed (or when `stdout` is not a TTY), `stdout` emits strictly valid JSON and diagnostics go to `stderr`:

```json
{
  "status": "ok",
  "tool": "timeline_item_color",
  "action": "smart_reframe",
  "dry_run": false,
  "data": { ... },
  "error": null,
  "next_actions": []
}
```

| Exit Code | Meaning | Typical `next_actions` Hint |
|---|---|---|
| `0` | Success | — |
| `1` | General/application error | — |
| `2` | Invalid syntax, unknown tool/action, missing required param, or bad `--pick` | `--describe` |
| `3` | DaVinci Resolve not running or bridge disconnected | `davinci-resolve-cli status --json` |
| `4` | Target resource not found | — |
| `5` | Blocked by confirmation/safety gate | `--confirm-token <token>` or `--yes` |
| `124` | Execution timeout exceeded (`--timeout`) | — |
