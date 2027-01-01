# davinci-resolve-advanced-mcp

The **beyond-the-API** half of `davinci-resolve-mcp`: a Node MCP server that authors and edits
DaVinci Resolve **files** (`.drp` / `.drt` / `.drx`) and applies DB/XML-level changes (Fairlight
routing, offline-reference, conform, color-group grade read) — **with no DaVinci Resolve running.**

It ships as a second `bin` inside the `davinci-resolve-mcp` npm package (one install, two servers):

```
bin/davinci-resolve-mcp.mjs           → Python, live, sanctioned scripting API (drives Resolve)
bin/davinci-resolve-advanced-mcp.mjs  → Node, beyond-API file/DB authoring (no Resolve required)   [this]
```

Runs cloud or local — the file tools never touch Resolve.

## Two ways to use it

- **As an MCP server** (the bin above) — point any MCP client at it.
- **As a library** — `import` the engine directly. The package exposes a public API surface
  (`server/lib.mjs`, wired via `package.json` `main`/`exports`), grouped as **codec** (offline
  `.drp/.drt/.drx`), **grading** (deterministic compute cores), **pipeline** (the DB-as-truth
  foundation), **tools** (the MCP tool handlers), and **mcp** (the stdio server entry). The MCP
  server is a thin shell over these same exports.

## Usage

**As a library — a grading core.** You extract display-referred frames per clip (ffmpeg, your
call); the engine computes the grade offline and writes an apply-ready `.drx`. Applying it in
Resolve (via the scripting API) is the caller's job.

```js
import { computeSkinMatch } from 'davinci-resolve-advanced-mcp';

const { grades, report, warnings } = await computeSkinMatch(
  [
    { id: 'B_0008', png: '/frames/B_0008.png', group: 'Guest' },
    { id: 'C_0016', png: '/frames/C_0016.png', group: 'Guest' },
  ],
  { outDir: '/out/skin' },
);
// grades[].drxPath → apply in Resolve; warnings flag over-corrections; low-skin clips are skipped, not faked.
```

**The DB-as-truth pipeline** (via the `pipeline` tool handler — same API the MCP server exposes).
Compile YAML specs into the canonical DB, plan a run, execute a deterministic stage (you supply the
tool inputs), then read decoded state back and check drift:

```js
import { pipelineTool } from 'davinci-resolve-advanced-mcp';
const call = (action, args) => pipelineTool.handler({ action, args });

const dbPath = '/proj/project.db';
const now = new Date().toISOString(); // the tool takes an explicit timestamp

await call('compile', { dbPath, now, yamlDir: '/proj/specs' }); // YAML → resolved entity tree
const { runId, stages } = await call('plan', { dbPath, episodeSlug: 'e012', now });

// Deterministic stages run now (you pass the tool args); Resolve-apply stages return an action plan.
await call('execute_stage', {
  dbPath, runId, stageIndex: 0, now,
  toolArgs: { tool: 'gamut_legal', args: { clips: [{ id: 'f', png: '/frames/f.png' }] } },
});

// Pull decoded actual state up and flag intent↔actual drift.
await call('readback', {
  dbPath, entitySlug: 'e012.group.Host', now,
  facts: { 'look.lut': 'Kodak_5219' }, pushFields: [{ field: 'look.lut' }],
});
```

## Where tool calls may write

Every tool argument that names an output (`outputPath`, `outPath`, `output`, and the
`outDir`/`emitDir` of the batch emitters) must resolve inside an **output root**. By default
those are your Documents, Movies, Videos, Desktop and Downloads, the system temp directory,
`/tmp` and the `outputs` folder of the analysis root. To change the list, set
`DAVINCI_RESOLVE_MCP_OUTPUT_DIR` in the server's environment to one or more absolute paths,
separated by `:` (`;` on Windows). The Python server reads the same variable. It **replaces** the
folders above; the word `default` keeps them:

```bash
DAVINCI_RESOLVE_MCP_OUTPUT_DIR="default:/Volumes/Renders"   # the folders above and this one
DAVINCI_RESOLVE_MCP_OUTPUT_DIR="$HOME/Projects/conform"     # only this one
```

`RESOLVE_ADVANCED_OUTPUT_DIR` does the same for this server only, and wins when it is set.

Inside the root:

- Hidden (dot) names, PowerShell profile folders and per-user application folders such as
  `~/Library` are refused.
- An existing file is not replaced unless the call passes `overwrite: true`, and never when
  another argument of the call names it. Batch emitters (`outDir`, `emitDir`, `audio.split`)
  name their own files; a re-run into the same folder needs `overwrite: true` too.
- A symlink at the destination is refused, and so is a symlinked directory that leads out of
  the root. On macOS and Linux, a directory between the root and the destination must belong to
  the user running the server.
- `offline_ref` `set`/`clear` take a required `outputPath`. To rewrite the source in place,
  pass its own path with `overwrite: true`; the source is first copied to a new
  `<file>.bak` (or `.bak.1`, `.bak.2`, ...), never over an older backup.
- `pipeline` `dbPath` names the pipeline's own SQLite database. `compile` and the other writing
  actions create or reuse it; the reading actions (`list_entities`, `get_entity`, `ancestry`,
  `drift`, `get_run`, `list_runs`, `provenance`) open it read-only and refuse a missing file. It must be inside the root. An existing file is opened only if it already holds the
  pipeline's tables, so a Resolve `Project.db` or any other SQLite file is refused unchanged.

The rule applies to calls arriving through MCP, where the arguments may have been steered by
content the agent read. Code that imports the library functions chooses its own paths.

## Tools (18)

`drp` · `drt` · `drx` · `offline_ref` · `conform` · `color_trace` · `fusion` · `audio` ·
`audio_plan` · `fairlight` · `project_db` · `project_read` · `pipeline` · `capabilities` ·
`deliverable` · `media` · `editorial` · `provenance`

Each dispatches on an `action`. Highlights:

- **`drx`** — per-clip grade (`.drx`) codec: `parse`, `generate`, `generate_from_request`,
  `export_cdl`, `merge`, plus the **grading/QC catalog** below.
- **`drp` / `drt`** — project / timeline file authoring + editing + grade injection + structural diff.
  `drp` `relayout_node_graphs` is the whole-project **Cleanup Node Graph** (the UI command has
  no API): every node graph an exported `.drp` carries — every LOCAL version of every clip,
  remote versions, group pre/post, timeline-level — relaid out to Resolve's clean row with the
  grade bytes untouched and `HasCorrection` as found; scoped by timeline / track / clip id /
  name / media / frame range / clip position / color group / version / node count / node
  label; dry-run report, read-back verify. Round trip: `export_project` → `relayout_node_graphs`
  → `import_project` as a sibling. Single `.drx`: `drx` `relayout`; closed `Project.db`:
  `project_db` `relayout_node_graphs`. All three are topology-aware: nodes rank by their
  RGB wiring (chain order, not list order), branches stack into lanes, key links stay put;
  `layout: row` is the old single-row mode.
- **`conform`** — offline conform/relink QC engine (frame-oracle math, not filename matching),
  reverse-clip DB repair, sequence lineage store + diff, per-cut frame QC (sampled clear of
  transition windows; ingests Resolve's own FCP7 export — `-1` edges → junctions, no ticks needed).
  Reading the lineage store opens it read-only and creates nothing; ingest refuses a SQLite file
  that is not a lineage store.
- **`color_trace`** — a ColorTrace that works: matches a graded SOURCE timeline against a TARGET
  timeline (any two projects, from `Project.db`, read-only, no Resolve) on **media identity** —
  pool item id / file path / reel / file name plus source-range overlap, so a stringout cut into
  graded sections, a renamed clip, or relinked media still traces; clip names are the last resort.
  Either side is a `Project.db` (`…ProjectDb` / `…ProjectName`) **or an exported `.drp`**
  (`sourceDrp` / `targetDrp`) — the `.drp` route is how a Postgres / network / cloud library
  is read, since `ProjectManager.ExportProject` works on any project by name without loading
  it. Emits one lossless `.drx` per unique graded match plus a `plan.json`. Matches that are
  not safe to hand over get no `.drx` and say why in `gradeApply.status`: `ambiguous` (clips
  with different grades fit), `partial-overlap` (less than half of the shorter clip in common),
  `inactive-source-grade` / `active-version-unknown` (the grade is not on the version in use,
  or the project does not say). Retimed clips are compared in source frames at a constant
  speed, and otherwise only with a clip that has the same speed map. The live server's
  `timeline_item_color.apply_trace_plan` applies it (dry-run resolution table, one
  confirm_token for the batch, timeline archived first, full per-clip report to a file).
  Live-validated 2026-09-08: 878-clip conform, 254 grades carried, 0 failures.
- **`project_read` / `project_db`** — read/patch the Resolve project DB (SQLite or Postgres).
  Every SQLite write (`project_db`, `offline_ref` on a disk database, `conform`
  `fix_reverse_clip`, and the `fairlight` writes) needs Resolve fully quit, which is checked in the process list, plus
  `iConfirmProjectClosed: true`. A file without the expected Resolve table is refused
  untouched. Each write first takes its own snapshot,
  `Project.db.<action>-<time>-<uuid>.bak`, through SQLite's backup API, WAL included.
  The write is one transaction, with the process check repeated after the snapshot: if anything
  fails, or the process is killed part-way, the database is unchanged. Targets are exact: an id,
  or a name only one row has. A name that fits several is refused.
  For routine live subtitle preset changes use the Python server's
  `timeline_ai.set_subtitle_preset` instead: Resolve stays open and the original
  timeline is retained beside the selected revision. The full-quit requirement
  below applies to direct DB patching, not all subtitle automation.
  Includes `list_subtitle_styles` / `set_subtitle_style` — caption font family/size/weight/italic
  and normalised position, which the scripting API cannot touch at all. Whole-track (not
  per-caption); project must be CLOSED and Resolve fully quit + relaunched afterwards.
  Animated presets use separate `list_subtitle_presets` / `copy_subtitle_preset` /
  `set_subtitle_preset` actions; caption text and word timing use `list_captions` /
  `write_captions` / `check_captions`. These SQLite writes enforce full Resolve
  quit before editing, take unique backups and verify in a transaction.
  See [subtitle-track editing](../docs/guides/subtitle-track-editing.md) for
  parameters, common subtitle controls and measured live-render acceptance.
- **`pipeline`** — the DB-as-truth pipeline foundation (see below).
- **`deliverable`** — deliverable QC / compliance: `deliverable_qc` (ffprobe a render vs its spec →
  pass/fail per field), `loudness_qc` (ebur128 LUFS/true-peak/LRA), `reframe_blanking_check`,
  `conform_completeness`, `re_delivery_diff`, `render_manifest` (build/reconcile), `expand_deliverable`
  (texted/textless/stems/slate/leader entities), `spec_from_authored` (authored deliverable vocabulary —
  codec display names, `"1920x1080"`, `"-16 LUFS"`, naming templates — into a `deliverable_qc` spec plus a
  `loudness_qc` target, reporting anything it could not map). Report-only (`gate: review` — never
  auto-pass-clear): each check answers with a `verdict` of `verified`, `contradicted`, or `unknown` when
  nothing was checked or something asked for could not be, and `pass` is true only for `verified`.
  `loudness_qc` checks every audio stream unless `target.streams` names some (counted from 0).
- **`media`** — media front-end / AE: `ingest_verify` (hash seal/verify/dupes-by-hash), `media_inventory`
  (fps/codec/colorspace/TC + card gaps), `sync` (TC picture↔sound + drift/MOS), `relink_manifest`,
  `rename_plan` (refuses camera originals) / `reel_normalize`, `turnover_package`, `project_hygiene`.
- **`editorial`** — editorial integrity: `parse_interchange` (EDL/OTIO/XMEML natively — XMEML audio
  cross-fades, numbered audio lanes and generatoritem `fillcolor` (fade-to-white / colour
  mattes) included — AAF via pyaaf2,
  **.prproj via gunzip+XML** — pass the file PATH for the binary ones), `list_sequences` (one picker entry
  point across xml/edl/otio/drt/drp/aaf/prproj), `convert_to_interchange` (author OTIO/EDL/DRT that Resolve
  imports, from events or a parsed source — **the .prproj→Resolve conform bridge**, no Premiere needed;
  editorial timing/cuts/transitions carry, per-clip effects/color do not; speed/reverse carry on
  the `otio` and `edl` targets only — this flat `drt` target has no per-clip speed field and reports
  every retime it flattens in `flattened`; an EDL gets unique 8-character reel names, mapped back to the
  sources in `reels`, and any dissolve that had to be shortened is named in `shortenedTransitions`; for a
  `.drt` that AUTHORS retimes (plus dissolves, multi-track, audio) use `drt.assemble_from_interchange` instead). A file with several sequences that hold
  events is never merged: name one with `sequenceName` or `sequenceIndex`. What a reader or writer cannot
  carry is named in `dropped` and counted in `droppedCount`, and so is a clip or track that is disabled in an
  OTIO or FCP7 XML. FCPXML is not read. Also
  `turnover_changelist` (moved/retimed/trimmed/replaced/new/gone PLUS the junction diff —
  `transition_added`/`transition_dropped`/`transition_changed` with fade in/out, outgoing/incoming, span and
  duration/type/pre-roll deltas; CMX carrier lines and BL fade legs fold into the junctions instead of
  reading as gone/new sources; events pair instance-to-instance by closest record position — + timing
  silent-lie guards incl. lost transitions and dropped audio on any A-track), `conform_manifest`,
  `marker_roundtrip`.
- **`provenance`** — provenance / audit: `gallery_lineage`, `grade_provenance` ("why is this graded this
  way"), `cdl_export` (+ `cdl_diff`, round-trip asserted), `revision_tracking`, `episode_report`.

### Grading / QC catalog (`drx` actions — all local, deterministic, no Resolve)

Frame-stats → arithmetic → `.drx` grade. Frame extraction and grade **apply** are the caller's job;
these compute the grade offline. Each carries guards that refuse to fabricate a match rather than emit
a silent no-op.
A frame with nothing to measure (a black channel, no contrast, no colour) is listed in `skipped` with the reason.
A `heroId` that is missing or cannot be measured stops its group; no other clip stands in. Every matcher takes
`intentTags` (`{clipId: tags[]}`): clips ratified as an intentional look get no grade, though they may still lead.

| Action | What |
|---|---|
| `level_clips` | within-camera exposure/WB drift → a group hero (whole-frame mean) |
| `skin_match` | cross-camera skin-tone cohesion (skin-gated mean; throws on log/wrong-space frames) |
| `shot_match` | b-roll cohesion — gray-world `neutralize` or `hero` match (per-channel median) |
| `white_balance_match` | WB from a known-neutral patch (gray card) — accurate, not gray-world guess |
| `contrast_normalize` | match black/white points to a hero (affine gain+offset) |
| `match_to_reference` | affine mean-std transfer toward an approved still (skin-line gated, luma-preserve) |
| `saturation_match` | skin/overall saturation cohesion toward a hero |
| `black_balance` | neutralize a shadow colour cast (p1 black point, offset-only) |
| `cdl_io` | import ASC CDL (`.cc`/`.ccc`/`.cdl`) → `.drx` |
| `grade_transfer` | lossless Body copy — a `.drp` group / `.drx` look → an apply-ready `.drx` |
| `relayout` | programmatic "Cleanup Node Graph" (the UI command has no API) — rewrite node x/y to Resolve's clean row, grade byte-preserved. Live recipe: grab → `relayout` → reset grade → apply (same-structure applies keep the old layout). Bulk whole-project sweep: `project_db` `relayout_node_graphs` |
| `author_look` / `carry_look` | version an approved season/host look + plan carrying it across episodes |
| `lut_apply` | attach a named `.cube` LUT to a node (Body-LUT write path, round-trip asserted). The corrections already on the node are kept; a node whose primary corrections are keyframed or switched off is refused |
| `scope_read` | frame readouts: parade balance, vectorscope skin-line, black-balance, %clip/%crush + intent signals |
| `intent_tags` | derive L1 shot-intent tags (low_key, monochromatic, motivated_warm) to exclude from neutralize |
| `verify_grade` | intended vs applied `.drx` → landed/drifted/missing/unverifiable (= cannot tell: nothing compared, or a node it could not judge) |
| `extract_frames` | ffmpeg display-referred frame extraction (hard log-refuse) |
| `gamut_legal` | broadcast-legal + hard-clip QC (measurement only, no grade emitted) |

### Pipeline foundation (`pipeline` tool — DB-as-truth)

A canonical local **SQLite project DB** is the source of truth; **YAML authoring compiles into it**
(4-layer inheritance: type → series → episode → deliverable, with validation); a **runner** reads the
resolved `pipeline:` and executes stages with gates + provenance; **readback** records decoded actual
state and flags intent↔actual **drift**. Deterministic stages run in Node; Resolve-apply stages emit an
action plan for the live agent (Node can't drive Resolve). `plan` always makes a new run, which keeps
the settings and `profile` it was planned with; plan again after changing the spec. A stage is `done`
only when its own tool's result is right, otherwise `contradicted` or `unknown`, and it can be executed
again. `mark_applied` takes a Resolve-apply stage whose plan was handed out, with `result`: what the
live calls answered. Actions: `compile`, `list_entities`,
`get_entity`, `ancestry`, `catalog`, `plan`, `execute_stage`, `approve_gate`, `mark_applied`,
`readback`, `get_run`, `list_runs`, `provenance`, `drift`.

## Layout
- `vendor/` — vendored, MIT copies of the format libraries (CommonJS):
  - `drp-format/` — `.drp` project authoring/editing + grade injection + structural diff
  - `drt-format/` — `.drt` timeline authoring (delegates to drp-format)
  - `drx-codec/` — per-clip DRX grade parse/generate, CDL export, node-tree/curves/qualifier/window codecs
  - `drx-parameters/` — calibrated parameter ranges/ids consumed by drx-codec
  - `conform-qc/` — the offline conform/relink QC engine
- `server/` — the MCP server, tools, grading cores, and the DB-as-truth pipeline foundation
- `test/` — offline unit suite (`npm test`); `.prettierrc.json` — formatting config
- `package.json` — manifest; intentionally CommonJS (no `"type": "module"`) so the vendored libs load
  under the repo's `type: module` root.

## Requirements & optional features

The **core is pure-JS / MIT with zero required native modules or bundled binaries** — `drp`, `drt`,
`drx` (incl. the grading catalog needs `sharp`, see below), `offline_ref`, `fusion`, `audio_plan`,
`conform` (core), `color_trace`, `project_read`, `capabilities` all work out of the box, cloud or local.

A few features need something the **user installs themselves** (call the `capabilities` tool for live
status + install hints):

| Feature | Needs | Why not bundled / Install |
|---|---|---|
| `audio` (split/trim/convert), conform frame ops | **ffmpeg + ffprobe on PATH** | FFmpeg binaries are **GPL** — bundling them would taint this MIT package. `brew install ffmpeg` / `apt install ffmpeg` / `choco install ffmpeg`. |
| grading/QC catalog, `conform.verify` (frame compare) | `sharp` (optional) | native module |
| `pipeline` (project DB), `project_db`/`fairlight` live-DB paths, conform lineage/reverse | `better-sqlite3` (optional) | native module. Project.db patching also runs on Node 22.16+ through `node:sqlite`; the `.drp`-zip Fairlight path needs neither. |
| YAML authoring (`pipeline compile` from a YAML dir) | `js-yaml` (optional) | pure JS |
| Postgres project libraries (lineage ingest, reversed-clip, `offline_ref`) | `pg` (optional) | pure JS |
| `editorial` AAF offline preview (`parse_interchange` format `aaf`, `list_sequences` on `.aaf`) | **Python 3 + `pyaaf2`** | AAF is binary; no trustworthy pure-JS reader. The server shells out to `aaf_probe.py` (pure-Python `aaf2`). `pip install pyaaf2`. Without it, AAF **honest-refuses** with a convert-upstream hint (EDL/OTIO/`.drt` need nothing). Live AAF import is on the Python `davinci-resolve` MCP (Resolve reads AAF natively). |

The managed install (`davinci-resolve-mcp setup`) leaves optional dependencies out, so a native build
failure cannot break it. A feature that needs one refuses with the exact command that installs it where
this server loads it from, `npm install --no-save --prefix "<package dir>" "<name>@<range>"`. The
`capabilities` tool lists the same command for each, plus `install_all_optional` for all four. The server
logs a one-line "needs setup" summary to stderr at startup.

> **Choosing binaries is the operator's job, not the caller's.** A tool call cannot name the program
> the server runs: an argument such as `ffmpegPath`, `ffprobe`, `pgDumpPath`, `findPath` or `python`
> holding a string is refused before any handler runs (`BINARY_OVERRIDE_REFUSED`). Put the binary on
> PATH, or set it in the server's environment. For `offline_ref` on a Postgres library, `pg_dump` comes
> from PATH or `RESOLVE_ADVANCED_PG_DUMP` (the old `postgres.pgDumpPath` argument is gone), and each
> backup is written to a fresh private directory under the system temp folder. A media path starting
> with `-` is refused wherever ffprobe or ffmpeg would read it as an option (`OPTION_LIKE_PATH_REFUSED`).

> **`PGPASSWORD` goes with `PGHOST`.** A tool call names the Postgres host, so the server's own
> `PGPASSWORD` is used only for the host in `PGHOST`, or this machine when `PGHOST` is not set (and the port in `PGPORT`, default 5432). Any other
> host needs `postgres.password` in the call; without one it is refused (`PG_PASSWORD_HOST_MISMATCH`).
> For a library on another machine, set `PGHOST` next to `PGPASSWORD`, spelled the way calls name the host.

> **Media inputs are local files.** ffmpeg and ffprobe open only an existing regular file: a URL or an
> ffmpeg protocol is refused (`MEDIA_INPUT_REFUSED`), and so is a missing file, a device, or a playlist
> that points at other files (`MEDIA_FILE_UNUSABLE`). Names with spaces or colons work.

> **Pinning the AAF interpreter.** `aaf_probe.py` runs under `AAF_PROBE_PYTHON`, falling back to
> `PYTHON` and then plain `python3` on PATH. `install.py` sets that pin **only inside the `mcpServers`
> JSON entry it writes**, so a host that spawns this advanced server some other way must pin it itself —
> otherwise the reader resolves a `python3` without `pyaaf2` and honest-refuses every AAF.

### AAF multi-layer reading — what it does and does not tell you
Avid exports a multi-layer video timeline as a `NestedScope` segment holding one nested `Sequence` per
layer; those layers are traversed and numbered `V1..Vn`. Each parsed sequence also carries an
`unhandled` map (component class → count) so a structural miss is visible rather than arriving as a
plausible-looking short event list. Three limits are deliberate:

- **Motion Control retimes are flagged, not quantified** — `effect: "Motion Control"` with `speed: 100`,
  because the ratio is not recoverable offline. Reading `speed` alone reports them as full speed.
- **Effect-only layers produce no events.** A layer wrapping `ScopeReference` (subtitle burns, blends,
  mattes) applies to what shows through from below and references no media of its own. OTIO materializes
  such layers as tracks of gaps, so its track count can exceed the number of layers with media.
- **Flat slots number per media kind in slot order** (`A`, `A2`, `A3` … / `V`, `V2` …): an Avid
  turnover carries dialog, music and effects as SEPARATE flat sound MobSlots, and labelling them all
  `A` stacked every bed onto one lane where the bridge refuses the overlap (measured, E109). The first
  slot of a kind keeps the bare letter; `NestedScope` layers keep their own layer numbering. This is
  what `editorial.mjs`'s `/^A\d*$/` audio-follows-video heuristic reads (`A`, `A2`, … all count as audio).

## Provenance & license
Vendored libraries are clean offline format-interop and deterministic compute code: no secrets, no
external service coupling, no network calls, no LLM dependency. Where a feature can take a second
opinion from an AI (the conform engine's advisory `VisionValidator`), it does so only through a
host-injected adapter — the engine ships the interface and a deterministic fake, never a concrete
LLM client. Licensed **MIT** under this repo's root `LICENSE` (Copyright DaVinci Resolve MCP
Contributors and Bradford Operations LLC).

> The bundled `vendor/drp-format/templates/media-clip-h264.drp` uses a neutral synthetic source
> (`/Media/sample.mp4`) — scrubbed of any personal path / third-party clip reference.

DRX write paths were calibrated live against DaVinci Resolve 19 Studio (2026-07): primaries use one
unified `space: 'ui' | 'drx'` value-space flag (panel units by default), and the structural writes —
power windows (circle/linear/gradient + polygon/curve vertex shapes), HSL/RGB/luma qualifiers, HDR
zones, ColorSlice globals, blur/key/motion-effects palettes, sat/lum-axis HSL curves, and hue-axis
HSL curves (single- **and** multi-band, via a canonical bezier-cage emitter that replicates Resolve's
own serialization; edge-on-band-slot geometry passes through raw) — are panel-readback-verified.
OFX/ResolveFX plugin params are read AND write verified (params are self-describing
on the wire; writes render-confirmed live — see the ResolveFX registry for the full
plugin universe, measured ranges, and per-plugin enum vocabularies). HDR zone
DEFINITIONS (custom Max Range/falloff), Motion Effects scales, and the tracker-data
blob are decoded and (where applicable) write-verified. Still experimental to write:
Color Warper on Resolve 19 (the pin-list wire format is R21's). Per-control status
lives in `vendor/drx-parameters/CALIBRATION-STATUS.md` — capabilities are flagged
honestly, not overclaimed.
The grading catalog and pipeline foundation are unit-tested offline; their Resolve **apply** is the
caller's job and is validated live separately.
