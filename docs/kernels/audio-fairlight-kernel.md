# Audio / Fairlight Kernel

For animated subtitle effects use live `timeline_ai.set_subtitle_preset` with
Resolve open. It applies/adjusts Word Highlight through native DRT interchange
and selects a recoverable revision. For caption text/word timing use the live
UI, or explicit offline advanced `project_db` maintenance after fully quitting.
See [subtitle-track editing](../guides/subtitle-track-editing.md). The basic
`set_subtitle_style` action does not edit animated Fusion presets.

The Audio / Fairlight kernel expands `timeline` into a safer audio-state,
mapping, voice isolation, auto-sync, transcription, subtitle, and Fairlight
boundary layer.

Live validation was run against DaVinci Resolve Studio 20.3.2.9 with a
disposable `_mcp_audio_fairlight_probe_*` project and generated synthetic video
plus audio-only media. Final release probe counts:

| Status | Count |
| --- | ---: |
| `supported` | 13 |
| `partially_supported` | 3 |
| `unsupported` | 0 |
| `version_or_page_dependent` | 0 |
| `not_applicable` | 0 |
| `error` | 0 |

The partially supported results were generated-item `Volume` property writes,
`AutoSyncAudio` execution, and `InsertAudioToCurrentTrackAtPlayhead`; all
returned false in the release probe while their guarded planning/probe layers
worked.

## Added Actions

All kernel actions are exposed through `timeline`.

| Action | Purpose |
| --- | --- |
| `audio_capabilities` | Return track, item, media pool, timeline AI, Fairlight, and known boundary support. |
| `probe_audio_track` | Snapshot audio track subtype, name, lock/enable state, and track voice isolation state. |
| `probe_audio_item` | Snapshot audio item properties, source audio mapping, voice isolation, and method availability. |
| `safe_set_audio_properties` | Validate audio property keys, write with readback, and restore original values by default. Refuses `Pan`, which is the video transform. |
| `voice_isolation_capabilities` | Report track-level and item-level voice isolation availability and state. |
| `audio_mapping_report` | Report timeline item source audio mappings and MediaPoolItem audio mappings. |
| `safe_auto_sync_audio` | Validate clip selection and normalize Resolve audio-sync constants; dry-run by default. |
| `transcription_capabilities` | Report clip and folder transcription method availability without mutating by default. |
| `subtitle_generation_probe` | Dry-run subtitle generation by default; requires `allow_generate=True` to call Resolve. |
| `fairlight_boundary_report` | Return capabilities, track/item probes, mappings, transcription state, presets, and project methods. |

## Supported Findings

- Audio track subtype, name, lock, enable, and voice isolation state probing
  worked.
- Audio item source audio mapping and MediaPoolItem audio mapping readback
  worked on generated media.
- Guarded audio property dry-run worked.
- Voice isolation capability reporting worked for track and item scopes.
- Auto-sync dry-run produced a normalized Resolve-constant settings payload.
- MediaPoolItem transcription and clear-transcription both returned true on the
  generated video clip.
- Subtitle generation from the generated timeline returned true.
- Fairlight preset listing and the full boundary report worked.

## Rough mix (`media_analysis`)

Offline and file-based — no Resolve connection — sitting between measuring loudness and
grading it against a spec. The step nothing else covered was deciding the gains.

- `measure_loudness(path|paths)` — integrated LUFS, loudness range, and true peak per
  file via ffmpeg `ebur128`.
- `mix_plan(dialogue[], music?, sfx?, standard?, target_lufs?, bed_offset_lu?, duck_db?,
  attack_s?, release_s?, hold_s?, dry_run?, output_path?, program_normalize?)` —
  dialogue-normalisation gain, a bed level relative to it, and ducking windows derived
  from silence detection **on the dialogue stem**, so the bed follows the words rather
  than a hand-placed envelope. `dry_run` defaults to true and renders nothing.
- `mix_plan_capabilities()` — dependency state, the standards it knows, and the defaults.

Three things worth knowing before using it:

- **The achieved loudness is measured, not derived.** The premix is rendered, then
  re-measured, and `achieved` carries what came back. A plan that hits its target on
  paper and clips on true peak is a failed plan; only the measurement distinguishes them.
- **Dialogue-anchored, then programme-trimmed.** Anchoring dialogue at target is right
  for a dialogue-gated standard and wrong for a full-programme one the moment a bed is
  added. For non-dialogue-gated standards a single measured trim is applied to everything
  equally — preserving the dialogue-to-bed relationship — and reported as
  `program_normalize.trim_db`. It never runs on a dialogue-gated standard.
- **Nothing else is corrected.** Over true peak or clipped comes back as a flag with a
  remedy, never as a quietly normalised file. Pulling the mix down to fix a peak would
  move the loudness off the target it just hit.

Standards come from `src/utils/delivery_targets.py` (`web`, `podcast`, `ebu_r128`,
`atsc_a85`, `ott_dialogue_gated`) — the same table the delivery tools grade against, not
a second copy. It is a rough mix: gain staging, a bed, and ducking. No EQ, compression,
de-essing, or limiting.

## Boundaries

- Timeline item audio properties may be readable as `None` and can reject writes
  for some generated item types. The release probe saw `Volume` write and
  restore return false.
- `AutoSyncAudio` depends on media content and Resolve's sync engine. The
  guarded call normalized waveform/channel settings but Resolve returned false
  for the generated video/audio pair.
- `InsertAudioToCurrentTrackAtPlayhead` can return false depending on current
  track, page, and insertion state even with a valid generated audio path.
- Transcription and subtitle APIs can be asynchronous, language-component
  dependent, and license/build dependent even when they return true quickly.
- The public API does not expose full Fairlight mix automation curves or plugin
  parameter graphs.

## Advanced (offline) server — Fairlight planning + bus routing

The actions above drive audio on a *running* Resolve. The companion advanced
server (`davinci-resolve-advanced`, see `resolve-advanced/README.md`) plans and
patches audio **offline, no Resolve running**:

- **`audio_plan`** (pure Node) — `list_templates`, `select_template`,
  `track_plan`, `analyze_coverage`, `check_loudness` (against R128/ATSC/streaming
  targets). Plan the Fairlight track/bus layout before building it live.
- **`fairlight`** — Fairlight **bus routing**, which has *no scripting API*: it
  patches the `FLStudioModelBA` blob directly. `read_buses_from_blob` (offline
  codec); `read_buses_from_db`, `expand_buses`, `export_template` /
  `import_template`, `backup`, `restore` (DB path — needs optional
  `better-sqlite3`). The writes need Resolve quit plus
  `iConfirmProjectClosed:true` and take a Project.db snapshot first, like other
  DB patches; relaunch afterwards. Pass `timeline` when several timelines have
  a mixer; `expand_buses` from another timeline replaces the target's whole mixer
  and needs `replaceTargetMixer:true`.
  The offline `read_buses_from_blob` reader follows the named sections in the
  decompressed mixer. Their sizes vary with the saved views and Resolve version.
  A successful read only identifies buses. It does not authorize a database
  write or establish which effects are active on a bus.
- **Native limiter on a project export.** The advanced `fairlight` tool can
  inspect an existing Fairlight FX Limiter and change its ceiling in a new
  project copy. Use a saved Studio 21.2.2.9 export. The selected timeline
  needs one stereo audio track and one stereo main bus. Single-timeline
  renders were verified on Windows. For projects with a backup timeline,
  offline tests compared both mixes before and after the edit.
  This first implementation supports the observed layout with at most one
  native Limiter per target. Projects with additional sequences such as
  compound clips or inconsistent timeline and bin links can be refused.
  Other effects, custom routing, automation and
  other builds are outside the verified scope. Do not assume the reported
  ceiling is a measured output peak or loudness.
- **`audio`** — offline ffmpeg ops: `split` (silence/TC/intervals), `trim`,
  `convert` (needs ffmpeg on PATH — GPL, not bundled). Align/loudness-measure are
  not yet vendored.

### Check a limiter and preview a new ceiling

1. Call `fairlight` with action `inspect_limiters` and `args: {inputPath}` on a
   local .drp export. If the project includes multiple timelines, such as
   a backup saved before applying a Fairlight preset, the reply contains
   `selectionRequired: true` and a list of names and IDs. Choose the intended
   timeline and repeat the inspection with its `timelineId`. Use that same
   ID in both the preview and the write. Names can repeat, and an ID from
   another export may no longer match.

   The result lists the target (`bus` or `track`), the individual plug-in
   bypass flag and the ceiling in dBTP. The mixer can still bypass a whole
   group of effects.
2. Use the returned ceiling for `expectedCeilingDbtp`. For example, to
   preview lowering the bus limiter from -1 to -6 dBTP in a project
   with one timeline, send

   ```json
   {
     "action": "set_limiter_ceiling",
     "args": {
       "inputPath": "/projects/mix.drp",
       "target": "bus",
       "expectedCeilingDbtp": -1,
       "ceilingDbtp": -6
     }
   }
   ```

3. To create the copy, add `dryRun: false` and a new absolute `outputPath`
   ending in `.drp` under an allowed output root. The tool refuses existing
   files, bypassed inserts and stale ceilings. The range is -24 to 0 dBTP
   in 0.1 dB steps. Import the copy as a separate project and measure a
   render before relying on it. The tool checks the other timelines and
   entries against the original before saving. It refuses missing or
   ambiguous sequence links. No live project or database is edited.

For a mix without a limiter, add one in Fairlight or try a saved Fairlight
Configuration Preset on a test timeline using `project_settings` with
`apply_fairlight_preset`. A configuration may change other mixer settings.
Check the result before using it elsewhere.

Rule of thumb: plan/measure offline, apply mix/track changes live; use
`fairlight` for bus work the scripting API can't reach. See the `resolve-audio`
skill (`.agents/skills/resolve-audio/SKILL.md`) and the `/audio_workflow` prompt.

## Live Probe

Run the live boundary probe with:

```bash
python3.11 tests/live_audio_fairlight_validation.py --output-dir /tmp/audio-fairlight-probe
```

The harness creates a disposable project, generates synthetic video and
audio-only media, probes track/item audio state, source/audio mappings,
voice-isolation state, guarded property writes, auto-sync, transcription,
subtitle generation, Fairlight preset listing, audio insertion, writes JSON and
Markdown reports, deletes the project, and removes generated media.

Use `--keep-open` only when you intentionally want to inspect the disposable
project by hand.
