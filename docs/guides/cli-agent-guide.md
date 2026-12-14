# Agent-Friendly CLI Guide (`davinci-resolve-cli`)

`davinci-resolve-cli` runs the compound tools of `src/server.py` from the command line: the same tools and actions the MCP server offers, with JSON on stdout and an exit code that says what happened. It was contributed by Murillo Alves in PR #419.

---

## When to use it

Use the **MCP server** when a client connects to it and keeps the connection: that is what most assistants do, and it is where prompts and multi-client coordination live.

Use the **CLI** when an agent or a script is already working in a shell and wants one Resolve operation at a time alongside `ffmpeg` or its own tools. Nothing is loaded into the model's context until it asks: `tools`, `search` and `--describe` are how it finds an action.

Both run the same functions. Safe mode, confirmation tokens, the audit log and output-path confinement apply to a CLI call exactly as they do to an MCP call.

---

## How it runs

- **`davinci-resolve-cli`** is a second name for **`davinci-resolve-mcp cli`**. Both run `src/cli.py` from the managed install, on the managed install's Python, which is where the server's dependencies are. Run `npx davinci-resolve-mcp setup` once first.
- **`src/cli.py`** holds no tool logic. It reads the tools the server registers and the action lists in `src/utils/tool_action_index.py`, and builds its listings from them on every run, so it cannot disagree with the server.

---

## Discovery Commands

```bash
# Check environment, binaries, Resolve scripting preference, and the servers running now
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
```

---

## Context-Window Controls

Protect the agent's context window from large timeline or media-pool payloads:

- **`--fields a,b,c`:** Recursively project only the selected keys from output objects/lists. `media_analysis publish_clip_metadata` has a `fields` parameter of its own, which chooses what is **written**; there the flag sets that.
- **`--limit N` and `--offset M`:** Paginate list responses and attach a `pagination` block (`total`, `limit`, `offset`, `count`, `has_more`, `next_offset`).
- **`--pick dotted.path`:** Extract a nested field directly (supports list indices like `topics.0.topic`). On a read, exits with code `2` if the path does not exist. After an edit, the edit has been made, so the exit code stays `0`, the whole result is shown and `warnings` says the path was not found.

```bash
davinci-resolve-cli knowledge topics --fields topic,category --limit 5 --offset 0 --json
davinci-resolve-cli knowledge topics --pick topics.0.topic --json
```

---

## Safety Rails, Idempotency & Batch Execution

- **`--dry-run`:** Validates tool, action, and required arguments and previews execution without mutating Resolve.
- **`--yes` / `--force`:** Sets `confirm` (and `force`) on the one action it is typed with, where that action takes them. It does not confirm an action that asks for a token, and `batch` and `for-each` refuse it: see [Confirming a gated action](#confirming-a-gated-action).
- **`--if-not-exists`:** Skips creation when a resource of that name already exists (`media_pool create_timeline`, `project_manager_folders create`). If the existing ones cannot be listed, nothing is created. Any other action refuses the option; a still album is named by Resolve itself, so there is nothing to look for.
- **`--timeout <seconds>`:** Enforces an execution deadline (`SIGALRM` / `asyncio.wait_for`), returning exit code `124` on timeout. The action may still have finished: check before running it again.
- **`--params JSON | -`:** Pass nested JSON objects directly or via `stdin`.
- **`--help` (or `-h`), anywhere on the line:** Prints help and runs nothing: no edit, no connection to Resolve, no launch. To pass those characters as a value, write `--name=--help`.
- **Unknown or misplaced options are errors** (exit code `2`, nothing run): a misspelled parameter, `--snapshot` on a single action, an option whose value is missing (`--pick --dry-run`). A value that starts with `--` is passed with `=`.
- **Names, ids, paths and text stay as typed:** `--name 001` is the name `001`, not the number 1. Other values are read as numbers, booleans or JSON when they look like one.
- **`batch` (`--file PATH | --stdin`):** Pre-validates all steps upfront, optionally archives a timeline snapshot via `timeline_versioning.archive_current` (`--snapshot`), and executes every step in one Python process:

```bash
davinci-resolve-cli batch --stdin --snapshot --dry-run --json <<'EOF'
[
  {"tool": "media_pool", "action": "create_timeline", "params": {"name": "Reel_01"}},
  {"tool": "timeline_item_color", "action": "smart_reframe", "params": {"track_index": 1, "item_index": 0}}
]
EOF
```

Supports both JSON arrays and NDJSON (one JSON object per line), plus `--continue-on-error` for resilient partial-success reports. A step holds `tool`, `action` and `params`, and may carry a `comment`, `description`, `id`, `label`, `name` or `note` for the reader. Any other key is an error: a parameter outside `params` would not reach the action.

Some failures stop the run even with `--continue-on-error`, because the steps after them would change the wrong thing:

- **The `--snapshot` fails** (there is no current timeline, for one): no step runs.
- **A step that opens or creates a project, or selects a database or project folder, fails:** the run stops there. `davinci-resolve-mcp batch apply --continue-on-error` stops at the same point.
- **A step that selects or creates a timeline, bin or still album fails:** later steps are reported as `skipped` until one selects that kind of thing again. A step that names its own `timeline_id` still runs.

The report's `stopped` field says why a run ended early.

### Confirming a gated action

An action that cannot be undone answers the first call with a preview and a one-time `confirm_token` (exit code `5`, nothing changed). Read the preview, then repeat the same command with that token. `next_actions` holds the whole command:

```bash
davinci-resolve-cli media_pool delete_timelines --timeline-ids '["<id>"]'
davinci-resolve-cli media_pool delete_timelines --timeline-ids '["<id>"]' --confirm-token <token>
```

The token works once, for 5 minutes, and only for that action with those parameters in the same project and timeline, on the same clips and files the preview listed: if one was moved, replaced or edited in between, the command is refused and says what changed. Between the two commands its record is kept in `~/.davinci-resolve-mcp`, readable only by you. In a batch file, each step that needs confirming carries its own `confirm_token` in its `params`. There is no option that confirms everything, and safe mode refuses a risky action whether or not it carries a token.

---

## Track fan-out (`for-each`), method listing and job status

Apply a timeline-item action across all (or a range of) items on a track with `--snapshot` and `--dry-run`. The action must work on one item; one that takes a list or acts on the whole timeline is refused, because it would be repeated once per clip:

```bash
davinci-resolve-cli for-each timeline_item_color smart_reframe \
  --track-type video --track-index 1 --from-item 0 --to-item 4 --snapshot --dry-run --json
```

See what the connected Resolve build exposes, and watch its background jobs:

```bash
# List the methods a live object has on this build (read-only)
davinci-resolve-cli api methods timeline_item --pattern Smart --json

# Status of Resolve 21.2+ background AI / Quick Export jobs (read-only)
davinci-resolve-cli ai-status --job all --json
davinci-resolve-cli ai-status --job reframe --watch --interval 1 --timeout 120 --json
```

`api methods` lists; it does not call. There is no `api call`: the CLI does work only through tool actions, because those are what safe mode, the confirmation gates, the audit log and output-path confinement are attached to. A Resolve method that no tool action covers is a missing action, and worth an issue.

---

## Ergonomic Shortcuts

| Shortcut | Expands To | Purpose |
|---|---|---|
| `status` | `resolve_control runtime_mode` | Check Resolve runtime & connection state |
| `reframe` | `timeline_item_color smart_reframe` | Apply Smart Reframe to a timeline item |
| `timeline-new` | `media_pool create_timeline` | Create a new timeline |
| `render-start` | `render start` | Start the jobs in `job_ids`, or the whole queue with `all=true` |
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
| `1` | Failed: the action ran, or tried to, and reported an error | — |
| `2` | Invalid usage: unknown or misplaced option, bad value, unknown tool/action, missing required param. Nothing was run. Also a `--pick` path not found in what was read | `--describe` |
| `3` | DaVinci Resolve not running or bridge disconnected | `davinci-resolve-cli status --json` |
| `4` | Target resource not found | — |
| `5` | Refused by the confirmation gate or safe mode. Nothing was changed | the same command with `--confirm-token <token>`, or `--yes` |
| `6` | Cannot tell whether it worked: Resolve did not answer, or the timeline changed part way. Check in Resolve before running it again | — |
| `124` | Timed out (`--timeout`). Cannot tell whether it finished; check before running it again | — |

`batch` and `for-each` exit with the code of the first step that did not succeed; every step's own code is in the report.
