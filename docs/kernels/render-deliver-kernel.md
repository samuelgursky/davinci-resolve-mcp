# Render / Deliver Kernel

The Render / Deliver kernel adds a safer planning and validation layer over
Resolve's render queue, render settings, format/codec discovery, presets, and
Quick Export APIs.

Live probes use disposable `_mcp_...` projects, generated synthetic media, and
temporary output directories only. They may render derivatives of generated
fixtures, but never render, transcode, proxy, or overwrite user source media.

## New Compound Actions

All actions are under `render(action=...)`.

| Action | Status | Purpose |
| --- | --- | --- |
| `render_capabilities` | Supported | Reports render method availability, formats, presets, quick-export presets, setting keys, and safety guards. |
| `probe_render_matrix` | Supported | Builds a format/codec/resolution compatibility matrix. |
| `probe_render_settings` | Supported with readback boundary | Captures current format/codec, mode, jobs, render state, and settings when Resolve exposes settings readback. |
| `validate_render_settings` | Supported | Validates supported setting keys, value types, frame ranges, and optional temp-target requirements. |
| `safe_set_render_settings` | Supported | Validates settings before `SetRenderSettings`, reports post-set readback/coercion when available, and supports dry-run. `restore=true` puts back only the keys it read, and is refused before any change where settings cannot be read. |
| `prepare_render_job` | Supported | Validates target directory/settings, optionally sets format/codec, applies settings, and adds a render job without starting it. `format` and `codec` go together; `left_changed` says what stays on the Deliver page when no job was queued. |
| `render_job_lifecycle_probe` | Supported | Adds a job, reads status, and deletes the job to validate queue lifecycle safely. |
| `quick_export_capabilities` | Supported | Lists Quick Export presets and enforced safety guards. |
| `safe_quick_export` | Supported dry-run | Validates temp target, forces `EnableUpload=False`, and requires `allow_render=True` before actual Quick Export execution. A failure status, no new file, or an unplayable one is `success: false`. |
| `export_render_boundary_report` | Supported | Combines capabilities, settings snapshot, format matrix, and Quick Export capabilities. |
| `list_delivery_targets` | Supported | Lists named render intents, optionally filtered by tier and checked against the live format/codec matrix. |
| `resolve_delivery_target` | Supported | Resolves a named target to live format/codec ids plus its render settings and QC spec. |
| `prepare_delivery_job` | Supported | Resolves a named target and queues a render job for it, returning the QC spec that verifies the output. |

## Starting And Verifying

- `start` renders the jobs in `job_ids`. The whole queue needs `all: true`;
  Resolve itself takes a missing id list for "everything".
- `verify_output` compares the file with what sat at that path when `start` ran
  (kept in `render-starts.json` in the server's private state folder, so a later
  process can read it), counts its frames or frame files, and decodes it at the
  start, middle and end within 30 seconds. `verdict` is `verified`,
  `contradicted` or `unverified`; a check that could not run is never a pass.
- Bit depth is part of a delivery target: the 12-bit DNxHR 444 target is
  unavailable where only 10-bit is offered, rather than rendering that.

## Checking every image in a sequence

`render(action="verify_output")` uses the existing three-point sample by default.
For a final image delivery, keep the completed job in the queue and request a
full check. Start the job through this server so its output history is available.

```json
{
  "action": "verify_output",
  "params": {
    "job_id": "my-job",
    "sequence_mode": "full",
    "expected_frames": 96,
    "expected_width": 1920,
    "expected_height": 1080
  }
}
```

A numbered output such as `shot.00086400.exr` identifies the first frame.
For a plain output such as `shot.exr`, the check looks for the job's Mark In
number. If numbering starts elsewhere, supply `sequence_start_frame`, including
zero when appropriate. A missing first image must never shift the expected range
forward. Use a dedicated output folder, consistent padding and a separator
between a numeric shot name and its frame counter. For example, Resolve Studio
21.2.2.9 on Windows produced `cut2_00086405.png` for `cut2` at frame 86405.

Supply `expected_frames` for deliberate excerpts or when either the timeline
or output frame rate is unavailable. Full mode needs both rates to infer a
length from the marks. Full verification requires 100% progress, no reported
error and a completed job's `TimeTakenToRenderInMs`. A build that omits that
field will return `unverified`. The check works independently of the display
language of `JobStatus`.

The check reads existing files only. It checks for holes, empty files, stale
outputs, unreadable images and changes in dimensions. FFmpeg receives only
selected local files, up to eight at once. A failed batch is retried in smaller
groups to isolate the affected frames. Supply both dimensions
to require a specific delivery size. Otherwise the first successfully decoded
image sets a consistency reference. A consistent but incorrect size can pass
without explicit dimensions. Identical images are allowed. This does not compare
content, color, alpha, or pixel accuracy against the timeline.

Read `checks.sequence_integrity`. The checked count includes definite failures. A complete directory scan
can report missing and empty frames even if decoding stops before them.
An unsupported decoder or a frame that could not be checked is counted as
unchecked. Up to 12 runs of problems include the first and last frame
numbers, both inclusive. For example, the 18th frame of a sequence starting at
86400 is frame 86417. The result can help locate repairs but never starts them.

The default time budget is 30 seconds per call. Use `sequence_budget_seconds`
to ask for less. When a response contains `checks.sequence_integrity.resume_token`,
repeat the same request with that value as `sequence_resume_token`. Tokens
are single-use and live in that server process for up to ten minutes, with at
most 32 saved checks. Reuse a token only with the same job and expectations.
A changed file or another render invalidates previous evidence. Restart a check
without a token if the server restarted or the checkpoint expired.

Run the full check on the same host as Resolve. It accepts one numbered
image sequence in a local directory. On Windows, use a local drive without
directory junctions. On POSIX, a mounted volume must already be accessible.
Movies and individual-clip exports still use the default checks. Full mode examines at most
100,000 expected images and 200,000 directory entries. An incomplete inventory
or missing start evidence cannot verify a delivery. The time budget is shared
by discovery, decoding and file checks. The verifier re-reads the checked
files on resume and at completion to catch changes to their contents. A large
sequence can exceed the budget even for these reads alone. An individual
filesystem operation can block on a slow volume. Check a finished render
while the files are idle. These checks do not lock them against other writers.

A read failure keeps the earlier findings. Fix the access problem and resume
if a token is available. Changes to the files require a fresh check.

The existing start snapshot stops after 20,000 directory entries. A larger
folder at start cannot establish origin. The snapshot now records the folder
identity for competing jobs. Images dated more than two seconds before the job
are flagged even if the folder was empty. This allows for coarse file clocks.

Resuming checks the previously visited files against a content digest. The
folder, frame identities and render record must also remain stable. If the
inventory or prefix check cannot finish in the budget, allow more time or
verify a smaller delivery. A checkpoint is not a permanent certificate.

The decoder limits each input to 40 million pixels. An unsupported format,
a link, ambiguous numbering or a decoder warning can leave the result
unverified. FFmpeg can accept a truncated OpenEXR, so the check also confirms
the block coordinates and extents of single-part scanline images, including
the byte count of uncompressed rows. Tiled, deep, subsampled and multipart
EXRs remain unverified. This is a check of structure
and decodability, not proof that the content matches the edit.

## Delivery Targets

A delivery target is a **named render intent** (`prores422hq_master`,
`h264_1080p_web`, `dnxhr_hqx_master`, ...) defined once in
`src/utils/delivery_targets.py` and projected two ways: onto Resolve
`SetRenderSettings` keys, and onto the ffprobe-shaped spec the advanced server's
`deliverable_qc` consumes. The render and the check that verifies it therefore
come from one definition.

- **Ids describe the deliverable; platform names are aliases.** `youtube`,
  `tiktok`, `reels` and friends point at spec-descriptive ids. When a platform
  changes its guidance you repoint an alias rather than rewrite a target, so no
  committed id can become a lie about what it produces.
- **Format and codec are candidate lists**, resolved against the live matrix at
  call time. Codec description strings vary by Resolve version, license, and
  installed IO plugins, so a target names the spellings it knows and the first
  available one wins.
- **Unavailable targets fail loudly** with `DELIVERY_TARGET_FORMAT_UNAVAILABLE` /
  `DELIVERY_TARGET_CODEC_UNAVAILABLE` and the machine's actual available lists.
  Use `list_delivery_targets` with `check_availability` to see what this install
  can render before planning around it.
- **The QC spec asserts only what the render settings pin.** Bitrate is not
  encoded (Resolve exposes no bitrate key — only `VideoQuality`, whose type
  varies per codec), and image-sequence targets carry no QC spec at all because
  `deliverable_qc` probes a single file.
- Users can add targets in `logs/delivery-targets.json` (override the path with
  `DAVINCI_RESOLVE_MCP_DELIVERY_TARGETS`). A malformed entry is skipped with a
  warning rather than taking out the shipped set.

## Supported Boundaries

- Format discovery through `GetRenderFormats`.
- Codec discovery for every returned format through `GetRenderCodecs`.
- Resolution discovery for every format/codec pair through
  `GetRenderResolutions`.
- Current format/codec set and readback.
- Current render mode get/set.
- Render preset list, save, and delete for temporary MCP-named presets.
- Render setting validation for documented `SetRenderSettings` keys.
- Safe render job preparation into a temp target directory.
- Job queue lifecycle: add, status, delete.
- Actual synthetic render start/completion for a two-second generated timeline.
- Quick Export preset discovery and guarded dry-run planning.

## Version Or Page Dependent Boundaries

- `GetRenderSettings` was unavailable in the Studio 20.3.2.9 probe and on
  Studio 21.2.2.9 for Windows. Set `TargetDir` for the current project in the
  same server session after loading any preset. Both `render.add_job` and
  `add_render_job` refuse an unknown folder before calling `AddRenderJob` (#499).
  A folder changed on the Deliver page cannot be detected without readback.
- Render format and codec availability is machine, OS, license, and plugin
  dependent, and it varies a lot: a live probe found 23 formats / 99 pairs on one
  build, and 20 formats / 271 pairs on Studio 19.1.3.7. Treat neither figure as
  the expected count — probe the machine you are on
  (`probe_render_matrix`, or `list_delivery_targets` with `check_availability`).
- Codec **descriptions are not codec ids**. `GetRenderCodecs` returns
  `{description: id}` and every setter wants the id, so the name shown in the
  Deliver page is rejected — for `H.264` (`H264`) just as much as for
  `Apple ProRes 422 HQ` (`ProRes422HQ`). `src/utils/render_ids.py` normalizes
  either form; see `docs/reference/api-limitations.md`.
- Some formats expose **no codecs at all** (`Wave`, `GIF` on 19.1.3.7) and then
  reject every codec value, so they cannot be selected through this API.
- Some settings may be accepted but not readable for coercion checks on builds
  where `GetRenderSettings` is unavailable.
- Quick Export actual execution is intentionally gated behind
  `allow_render=True`, because it starts rendering immediately and can involve
  upload-capable presets. The safe helper always forces `EnableUpload=False`.

## Unsupported Or Guarded

- Render lifecycle helpers require temp output directories by default. Passing
  real delivery paths requires explicit lower-level actions or disabling the
  temp guard.
- Upload-enabled Quick Export is not allowed through `safe_quick_export`.
- Import/export of render and burn-in preset files remains exposed through the
  existing `render_presets` tool, but the live kernel probe does not fabricate
  arbitrary preset files.

## Advanced (offline) server — deliverable QC, media front-end, provenance

The live actions above plan and drive renders in a *running* Resolve. The
companion advanced server (`davinci-resolve-advanced`, see
`resolve-advanced/README.md`) QCs the **finished render** and manages media/
provenance with **no Resolve running**. It is report-only —
**`gate: review`, never auto-pass-clear.**

- **`deliverable`** — `deliverable_qc` (ffprobe a render vs its spec → pass/fail
  **per field**), `loudness_qc` (ebur128 LUFS/true-peak/LRA of every audio stream,
  or of those in `target.streams`),
  `reframe_blanking_check`, `conform_completeness` (every intended shot present),
  `re_delivery_diff`, `render_manifest` (build/reconcile), `expand_deliverable`
  (texted/textless/stems/slate/leader entities). The checks answer with a
  `verdict`: `verified`, `contradicted`, or `unknown` when nothing was checked or
  something asked for could not be. `pass` is true only for `verified`.
- **`media`** (front-end / AE) — `ingest_verify` (hash seal/verify/dupes),
  `media_inventory` (fps/codec/colorspace/TC + card gaps), `sync` (picture↔sound
  TC + drift/MOS), `relink_manifest`, `rename_plan` (**refuses camera
  originals**) / `reel_normalize`, `turnover_package`, `project_hygiene`.
- **`provenance`** (audit) — `grade_provenance` ("why is this graded this way"),
  `gallery_lineage`, `cdl_export` / `cdl_diff` (round-trip asserted),
  `revision_tracking`, `episode_report`.

Rules an agent must know:

- QC tools **refuse rather than fabricate** — a "refused" result means missing
  file, wrong spec, or a metric it cannot honestly compute.
- Deliverable gates never auto-clear; surface the per-field verdict to a human.
- **Deps.** `deliverable`/`media` QC needs **ffmpeg + ffprobe on PATH** (GPL, not
  bundled) — call the advanced `capabilities` tool for status + install hints.

See the `resolve-delivery` skill (`.agents/skills/resolve-delivery/SKILL.md`) for the
craft ↔ live ↔ offline routing.

## Live Evidence

Final validation ran on May 9, 2026 with DaVinci Resolve Studio 20.3.2.9 and
Python 3.11.14.

```
python3.11 tests/live_render_deliver_validation.py \
  --output-dir /private/tmp/render-deliver-probe-20260509-release
```

Result:

- `supported`: 23
- `version_or_page_dependent`: 1
- `unsupported`: 0
- `partially_supported`: 0
- `write_only_unverifiable`: 0
- `read_only`: 0
- `not_applicable`: 0
- `error`: 0

The live harness created and deleted a disposable project named
`_mcp_render_deliver_probe_1778342107`, generated synthetic media, probed 23
formats and 99 format/codec pairs **on that build** (a later probe on Studio
19.1.3.7 saw 20 formats / 271 pairs — the counts are not portable), rendered one
tiny synthetic output, wrote
JSON and Markdown reports, and removed the generated media and render output
directories after the report was written.
