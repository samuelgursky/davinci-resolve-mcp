# Native Resolve 21.1 multicam creation and flattening

Compound `media_pool create_multicam_clip` accepts `clip_ids` (media-pool unique
IDs) and optional `options`. Granular `create_multicam_clip` takes the same
arguments. Every ID must resolve before the native call; missing/duplicate IDs
are errors, never silently dropped angles. Success returns the IDs and names of
all returned multicam clips. An empty native result is success:false. This does
not replace the existing stacked-timeline preparation workflow on older Resolve.

All eleven MulticamOptions fields are supported: name, startTimecode, frameRate,
angleSyncMode, channelConfig, multicamAudioMode, angleNameMode, splitAtGaps,
useFullClipExtents, createBinForSourceClips and detectSameCameraClipsMode.
Documented Resolve constant names (for example MULTICAM_ANGLE_SYNC_TIMECODE) are
resolved against the live Resolve object. Integral native numeric constant values
are also accepted; the wrapper does not invent their numbering. Unknown option
keys, invalid named constants, malformed booleans and non-positive/non-finite
frame rates are refused. Omitted options stay omitted. Resolve controls native
defaults, including createBinForSourceClips=true, which can reorganize source
clips in the media pool. No source files are modified by this wrapper.

All Channels is an exception. A standalone audio file in this mode has
coincided with a Resolve crash on Windows. For both single and batch creation,
use All Channels only with verified video inputs. For a separate recorder,
choose Source or Reference. The guard applies on every platform.

## Many at once

Compound `media_pool create_multicam_clips` takes `multicams`, a list of
`{name, clip_ids, options?}`, plus optional shared `options` (an entry's own
options win) and `dry_run`. Every entry is checked before anything is created,
and a bad one fails alone. Each entry needs its own name and at least two clips.

The same call can be sent again after a disconnect: a name that already belongs to
a clip whose `Type` is `Multicam` is reported as `exists` and not created again.
That match is by name only, because scripting cannot list a multicam's angles. A
name held by a clip of any other type, or one whose type cannot be read, is refused.
If Resolve gives a new clip another name, the result carries a `warning`.

Bulk creation is tested against stand-in objects only. It has not been run in a live
Resolve, and neither has the assumption that the `name` option becomes the clip's name.

## Recover a multicam after a Start TC change

Use this when a multicam still appears in the timeline but an angle shows **Media Offline**. If the source timecode was changed by mistake, restoring the previous Start TC may be enough. If the change was intentional, the actions below can build a **separate** multicam. They never replace an existing cut or change the sources' timecodes.

### Check the camera links

Save the project first and pause playback. Call `media_pool_item(action="multicam_inspect", params={"clip_id": "<multicam id>"})`. Each inspection exports the **entire project** once, without stills or LUTs. It compares the exported angle tracks with the current Media Pool and removes the temporary local export. It does not save the project. A snapshot may omit unsaved edits.

**Allow for four more full-project exports per multicam** if you proceed with the default confirmation workflow. The preview and token request each export once. The confirmed rebuild exports once to recheck the original and once to verify the copy. A separate inspection brings the total to five. On a large project, account for that cost before processing many multicams.

The export layout was verified on DaVinci Resolve Studio 21.2.2.9 for Windows. If another version stores angles differently, the inspector may refuse a layout even when the project is healthy.

- `source_id` is the Media Pool reference stored on that segment. `candidate_id` is a suggestion when the reference disappeared but exactly one live clip has the same full path. A replacement at the same path can still be the wrong recording. Verify each candidate before approving it.
- `range_matches` means the retained source start agrees with the current source start. This does not prove playback. `detached` means the reference is gone. `outside_source_range` means the retained and current frame ranges are disjoint.
- Other statuses describe ambiguous, unavailable, unsupported or partly overlapping sources. The inspector reports what it can identify and the reasons a rebuild is blocked. The original sync method is unknown.

### Make a separate copy

Select the destination bin. Call `media_pool(action="rebuild_multicam", params={"clip_id": "<multicam id>", "source_ids": ["<camera A>", "<camera B>", "<recorder>"]})` to preview. Use the inspector's `input_ids` order after verifying each identity. List each input once, with a separate recorder last if present. When every reference remains, `source_ids` can be omitted. Choose an unused `name` or accept the default ` (rebuilt)` suffix.

Review the proposed sources, destination, start timecode and sync markers. To proceed, pass `dry_run=false`. With confirmation enabled (the default), show the returned preview to the editor and submit the identical parameters plus its one-use `confirm_token` only after approval.

The rebuild requires at least two distinct full-length video sources. Each angle must have one normal-speed clip, no existing markers or in/out marks, and an unambiguous overlap. The server places temporary markers at the same instant on each source, asks Resolve for marker sync with full clip extents, and removes only its own markers. Leave the project and bin open while it runs.

- **Frame rates.** Supported clocks are 23.976, 24, 25, 29.97, 30, 50, 59.94 and 60 fps, including drop-frame labels at 29.97 and 59.94. Each source and the multicam have their own clock. Mixed-rate video requires an exact shared frame boundary. If no safe frame exists, the preview refuses the rebuild. Variable-rate material and timecode wraps are outside the verified scope.
- **Camera audio.** Matching, untrimmed 48 kHz mono or stereo tracks can follow their cameras (`audio_mode="source"`). Audio must use the multicam rate and the original channel order. Mixed-rate audio, external links on a camera file, sample-offset edits, custom routing, effects and remapped or muted tracks are outside this workflow.
- **Separate recorder.** A single 48 kHz recording on silent cameras can be a standalone audio angle (`source`) or the shared recording on every camera (`reference`). These are different layouts. The rebuild follows the exported track associations. It does not run a new waveform sync.
- **Safety.** Rebuilds never request All Channels, retry creation automatically, or substitute a different routing. Adaptive and multi-track outputs that cannot be reproduced are refused.

A second export checks the new clip’s identity, order, timing, source links and audio layout. If creation or cleanup fails, inspect the bin and reported markers before retrying. A created copy can still be present if verification fails. `layout_verified` confirms the structure only. Play both picture and sound before using the copy. Grades, custom angle names, transitions, effects, mix automation and previous angle switches are not copied. Existing timelines keep their original multicams.

## Flattening

Compound `timeline_item flatten_multicam` and granular
`flatten_timeline_item_multicam` use the normal 1-based track/0-based item
locators and optional `grade_option`, default FLATTEN_MULTICAM_COPY_GRADE.
FLATTEN_MULTICAM_RETAIN_GRADE_FROM_ANGLE is also accepted. This replaces the
multicam item with its active angle, so re-query the timeline afterward. Native
false stays success:false. Both methods require 21.1 and callable APIs; both
compound actions are registered as destructive MEDIUM-risk writes in the two
risk tables. Granular annotations also declare destructive writes. Explicit
compound dry-run requests are refused before mutation.

## Contributor validation

Contributor-validated on macOS Studio 21.1.0.14 using generated red/blue media in
a disposable 640x360/24 fps project. Both interfaces created a native Multicam
media-pool item, appended it to a timeline, rendered it, flattened with COPY_GRADE,
and rendered again. All four complete decoded RGB movies were identical, each
144 frames. Flattened media type changed from Multicam to Video; start0 and
144-frame duration were preserved. This proves preservation of the native-selected angle video in
an ungraded fixture. It does not prove second-angle switching, grade-copy versus
retained-grade differences, audio routing, audio synchronization, gap splitting
or camera-detection behavior. These options are documented pass-through, not
claimed live verified.

`tests/live_resolve211_multicam.py OUTPUT_DIR` requires the named disposable
project Codex Multicam Validation 20260909 with synthetic red.mov and blue.mov
six-second clips. It creates timelines and render jobs and saves that project.
Use the synthetic FFmpeg fixture commands in resolve211-native-transitions.md;
never run the fixture against production media. Compare complete decoded frames
from compound-before/compound-flattened/granular-before/granular-flattened.mov.

Smart Switch remains separate work. Native timecode and waveform alignment now
have dedicated wrappers and rendered video/audio comparisons documented in
[alignment controls](resolve211-alignment.md). Silent color-card Smart Switch
returned false and is not a meaningful positive speaking-camera test. This
does not claim the entire multicam family completed.

Do not infer angle order from clip_ids order. The wrapper forwards the requested
source order, but this measurement establishes the selected angle and its
preservation, not a contract for Resolve's default angle selection.
