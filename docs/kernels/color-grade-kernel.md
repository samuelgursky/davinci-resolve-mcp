# Color / Grade Kernel

The Color / Grade kernel expands `timeline_item_color` into a safer grade
inspection, versioning, copy, LUT, DRX, Gallery, and color-group boundary layer.

Live validation was run against DaVinci Resolve Studio 20.3.2.9 with a
disposable `_mcp_color_grade_probe_*` project and generated synthetic color-bar
media. Final release probe counts:

| Status | Count |
| --- | ---: |
| `supported` | 25 |
| `version_or_page_dependent` | 2 |
| `not_applicable` | 1 |
| `partially_supported` | 0 |
| `unsupported` | 0 |
| `error` | 0 |

The version/page-dependent results were Gallery still export and
`ExportCurrentFrameAsStill(.drx)` in this Resolve/UI state. `safe_apply_drx`
was marked `not_applicable` because the probe could not produce a DRX file
through the public API in that run.

## Added Actions

All actions are exposed through `timeline_item_color`.

| Action | Purpose |
| --- | --- |
| `grade_capabilities` | Return callable item methods, graph sources, LUT export types, version modes, guards, and known boundaries. |
| `probe_grade_item` | Snapshot grade versions, item graph, color group, cache states, ids, names, and callable methods. |
| `probe_node_graph` | Inspect item, timeline, pre-clip group, or post-clip group graph availability and node metadata. Below Resolve 21 the tools of each node are left out (`tools_not_read`), as reading them can crash Resolve; `allow_node_scan=true` reads them anyway. |
| `safe_set_cdl` | Validate and normalize CDL payloads before calling `SetCDL`; supports dry run. |
| `safe_copy_grade` | Resolve target timeline item IDs before calling `CopyGrades`; supports dry run. |
| `safe_apply_drx` | Validate DRX file existence and temp-path guard before calling `ApplyGradeFromDRX`. |
| `apply_trace_plan` | Apply the advanced server's `color_trace` plan to the current timeline: resolve each entry to the one live clip with its name, record start and duration, dry-run resolution table, one confirm_token for the batch, timeline archived first, then `ApplyGradeFromDRX` per clip with a check of which graph changed (a grade that lands in another graph stops the batch); `version_name` adds a local version per clip so the previous grade survives. Unresolved entries are reported, never guessed; the full per-clip tables go to `report_path`, the response carries the summary, an `attention` list and the first `max_rows` rows. |
| `safe_export_lut` | Resolve LUT export type aliases and require temp output paths by default. |
| `grade_version_snapshot` | Read current, local, and remote grade version names. |
| `grade_version_restore` | Safely load a named local/remote version after verifying it exists. |
| `color_group_capabilities` | Report color groups and pre/post graph availability. |
| `gallery_capabilities` | Report Gallery availability, albums, and callable Gallery methods. |
| `grade_boundary_report` | Return capabilities, current item snapshot, color groups, Gallery, and timeline graph summary. |

## Scope Matrix

| Scope | Probe Support | Mutation Support | Notes |
| --- | --- | --- | --- |
| Timeline item graph | Supported | CDL, LUT export, grade copy, DRX apply when file exists | Primary grade entry point. |
| Timeline graph | Supported | Raw `graph` tool can mutate | Live probe found zero timeline nodes by default. |
| Color group pre-clip graph | Supported | Raw `graph` tool can mutate | Requires existing `group_name`. |
| Color group post-clip graph | Supported | Raw `graph` tool can mutate | Requires existing `group_name`. |
| Gallery albums/stills | Partially environment dependent | Album create and list supported; still export may require UI panel state | Public API can return false if Gallery export is not ready. |

## Supported Findings

- `SetCDL` worked after payload validation and Resolve-specific string
  normalization.
- Item graph and timeline graph objects were available; item graph exposed one
  node in the synthetic clip.
- Node graph metadata probes worked for node count, LUT, cache mode, label, and
  tools-in-node where Resolve returned data.
- Local grade version add, rename, load, restore, and delete worked when the
  version to delete was not currently loaded.
- `CopyGrades` worked from the first synthetic timeline item to the second.
- `ExportLUT` produced a 33-point `.cube` file under the generated temp probe
  directory.
- Color group create, assign, capability probe, pre/post graph probe, remove,
  and delete worked.
- Gallery capability and album list/create calls worked.

## Numeric grade QC (`media_analysis`)

Not part of the live kernel — no Resolve connection is involved — but it belongs to the
same decision. Both actions measure a decoded frame of the real result, never a
simulated transform, because LUT interpolation and encode rounding are where banding is
actually introduced.

- `assess_grade(source_path, time_seconds, graded_path|lut_path, working_space)` —
  flags (`flat`, `washed_out`, `milky`, `noisy`, `clipped`, `posterized`, `banding`),
  each with a remedy, plus the raw tonal/noise/damage measurements.
- `grade_loop(source_path, lut_path, times[], strength?, max_tries?, strength_floor?,
  dry_run?)` — the retry ladder over `assess_grade`. Attenuates the look toward identity
  until every sampled frame clears, or returns `needs_human` with the best attempt.
  `dry_run` defaults to **true** and reports the ffmpeg decode budget first.
- `grade_loop_capabilities()` — dependency state, ladder constants, and which modes
  exist. The in-loop **live** mode (apply in Resolve, render, assess) is **not built**;
  the loop returns an apply manifest instead of driving the project.

Both are display-referred only. Log and scene-referred encodings run through the same
arithmetic happily and produce meaningless numbers, so `working_space` must be declared
and non-display-referred values are refused rather than guessed at.

## Boundaries

- Node graph internals are intentionally limited by Resolve's public API. The
  kernel can inspect high-level node count and a few node attributes, but not
  every grading control inside a node.
- `ApplyGradeFromDRX` replaces the target graph. There is no append mode in the
  public API.
- `safe_apply_drx` requires an existing DRX path. The live release probe could
  not produce one because both Gallery still export and
  `ExportCurrentFrameAsStill(.drx)` were unavailable in the current UI/build
  state.
- Gallery still export may require the Color page Gallery panel to be open and
  ready. The public API returned false in the release probe even after the page
  was active.
- LUT export writes files, so `safe_export_lut` requires temp paths by default.
- Stabilize, Smart Reframe, Magic Mask, and Magic Mask regeneration are exposed
  as callable methods but are not forced in the boundary report because they can
  be asynchronous, page dependent, and expensive.

## Advanced (offline) server — the grading / QC catalog

The live actions above drive a *running* Resolve. The companion advanced server
(`davinci-resolve-advanced`, see `resolve-advanced/README.md`) *computes* grades
offline from extracted frames and reads/writes `.drx`/`.drp` grades with **no
Resolve running**. It emits an apply-ready `.drx`; **applying it is this kernel's
job** (`safe_apply_drx` for one clip, `apply_trace_plan` for a whole `color_trace`
plan). Node never drives Resolve.

`drx` grading/QC actions (frame-stats → arithmetic → `.drx`, all local,
deterministic, guarded — they refuse to fabricate a match rather than emit a
silent no-op):

| Action | Use when |
| --- | --- |
| `match_to_reference` | Match a clip toward an approved still (affine mean/std, skin-line gated, luma-preserving). |
| `level_clips` | Level within-camera exposure/WB drift to a group hero. |
| `skin_match` | Cross-camera skin-tone cohesion (skin-gated; throws on log/wrong-space frames). |
| `shot_match` | B-roll cohesion (gray-world neutralize or hero match). |
| `white_balance_match` | WB from a known-neutral patch / gray card. |
| `contrast_normalize` | Match black/white points to a hero (affine gain+offset). |
| `saturation_match` / `black_balance` | Saturation cohesion / neutralize a shadow cast. |
| `cdl_io` | Import ASC CDL (`.cc`/`.ccc`/`.cdl`) → `.drx`, per channel as `SetCDL` writes it; values Resolve cannot store are named in `warnings`. |
| `grade_transfer` | Lossless Body copy — a `.drp` group / `.drx` look → apply-ready `.drx`. |
| `lut_apply` | Attach a named `.cube` LUT to a node (round-trip asserted). The corrections already on the node are kept; a node whose primary corrections are keyframed or switched off is refused. |
| `author_look` / `carry_look` | Version and carry an approved season/host look. |
| `scope_read` / `intent_tags` / `gamut_legal` | Read frames: parade/vectorscope/clip%, shot-intent tags, broadcast-legal QC. |
| `verify_grade` | Intended vs applied `.drx` → landed/drifted/missing/unverifiable. Nothing compared, or a node it could not judge, is `unverifiable` (cannot tell), never `landed`. |

A frame with nothing to measure (a black channel, no contrast, no colour) is listed in `skipped` with the reason.
A `heroId` that is missing or cannot be measured stops its group; no other clip stands in. Every matcher takes
`intentTags` (`{clipId: tags[]}`): clips ratified as an intentional look get no grade, though they may still lead.

Cross-server rules an agent must know:

- **Value space.** `drx` `generate`/`merge` default to `space:'ui'` (Resolve
  panel units; saturation 0–100, neutral 50). Pass `space:'drx'` only for raw
  internal floats. Fidelity is ground-truth only for the calibrated set — check
  the `valueFidelity` marker
  (`resolve-advanced/vendor/drx-parameters/CALIBRATION-STATUS.md`).
- **Hue-axis curves.** Naive `[0,1]` point lists auto-canonicalize into the
  verified bezier cage; a `warnings` array in the result means the curve went
  through raw and will render **FLAT** — surface it, don't ship silently.
- **Apply targeting.** `safe_apply_drx` defaults to video track 1 / item 0 —
  always pass `track_type`/`track_index`/`item_index` explicitly, and grab a
  still/`.drx` backup first (`safe_apply_drx` does not snapshot).
- **Relayout ("Cleanup Node Graph," no UI API).** Single clip, live: grab still →
  `drx(action="relayout")` → `graph.reset_all_grades` → `safe_apply_drx` with
  explicit indices (a same-structure apply keeps the OLD layout — the reset is
  required). Whole project, offline: `project_db(action="relayout_node_graphs")`.
  Any scope, open project: export → `drp(action="relayout_node_graphs")` (every
  version of every clip + group/timeline graphs; dry-run, read-back verify) →
  import as a sibling → re-export the sibling and dry-run again.
- **Deps.** The grading catalog needs `sharp`; call the advanced `capabilities`
  tool for live status and install hints.

See the `resolve-color` skill (`.agents/skills/resolve-color/SKILL.md`) for the
craft ↔ live ↔ offline routing and the frame-first rule.

## Live Probe

Run the live boundary probe with:

```bash
python3.11 tests/live_color_grade_validation.py --output-dir /tmp/color-grade-probe
```

The harness creates a disposable project, generates synthetic color-bar media,
builds a two-item timeline, probes grade/node/version/copy/LUT/group/Gallery
surfaces, writes JSON and Markdown reports, deletes the project, and removes
generated media and exported probe files.

Use `--keep-open` only when you intentionally want to inspect the disposable
project by hand.
