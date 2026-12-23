# Complex-cut round trip: what each format keeps

Two video tracks, audio, a per-item transform, clip colours, flags, item and timeline markers. `kept` = identical to the reference; `n/a` = the API would not set that dimension, so no format can be blamed for losing it.

| format | mode | cut | tracks | transform | colour | flags | markers | timeline_markers | linkage |
|  --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| drt | gui | kept | kept | kept | kept | kept | kept | kept | kept |
| drt | headless | kept | kept | kept | kept | kept | kept | kept | kept |
| fcpxml_1_10 | gui | kept | lost:2v1a!=2v2a | kept | lost | kept | lost | lost | kept |
| fcpxml_1_10 | headless | kept | lost:2v1a!=2v2a | kept | lost | kept | lost | lost | kept |
| fcp7xml | gui | kept | kept | lost:FlipX | lost | kept | lost | lost | kept |
| fcp7xml | headless | kept | kept | lost:FlipX | lost | kept | lost | lost | kept |
| aaf | gui | kept | kept | lost:all | lost | kept | lost | kept | kept |
| aaf | headless | kept | kept | lost:all | lost | kept | lost | kept | kept |
| otio | gui | lost:source | kept | kept | lost | lost | kept | kept | offline:4 |
| otio | headless | lost:source | kept | kept | lost | lost | kept | kept | offline:4 |
| edl | gui | lost | lost:1v1a!=2v2a | lost:item-count | lost | lost | lost | lost | kept |
| edl | headless | lost | lost:1v1a!=2v2a | lost:item-count | lost | lost | lost | lost | kept |

## Grades

Measured on Studio 19.1.3.7 (macOS) by the live round's `roundtrip` section: two clips, one with a CDL, the other with a second grade version holding another CDL. Each format was exported, imported back into the same project as a new timeline, and each clip's grade read as the 33-point LUT Resolve exports for it (the numbers only; the file's title says nothing about the clip). Two runs, same answers.

| format | cut | grade | grade versions |
| --- | --- | --- | --- |
| drt | kept | kept | kept |
| fcpxml_1_10 | kept | lost: the clips come back ungraded | lost |
| fcp7xml | kept | lost: the clips come back ungraded | lost |
| aaf | kept | lost: the clips come back ungraded | lost |

The original timeline was unchanged after every export and import. An imported DRT is named after its file: `slipped.drt` comes back as a timeline called `slipped`.

A DRT edited outside Resolve is taken back as written, at least for a slip: rewriting one clip's `<In>` from 12 to 20 frames and importing the file gave a new timeline with that clip starting 20 frames into its source, the other clip and all record positions unchanged, and the original timeline untouched. Measured with video-only clips whose `<In>` is a plain frame count; some exports write it as `frames|hex`, and only the frames part was ever changed.

So a change made to an exported copy and brought back keeps the grades only through DRT.

### Editing through a DRT copy: `timeline edit_as_copy`

The `timeline` tool's `edit_as_copy` action uses this to slip clips, shorten them from the head or the tail, and split them on 19.x, which has no API for any of these. `trim_to_playhead` (`head` or `tail`) works out the frames from where the playhead sits on the item. `split_frames` or `split_at_playhead` cuts an item in two: the clip is shortened to the split, and a copy of it, in its own `<Element>` right after it, starts at the split with its in-point moved by the same frames. Every DbId declared inside the copy gets a new value, with every reference to it. A linked clip names its partner's DbId inside its `FieldsBlob` (a 9-byte header, then zstd or plain data), so the copy's blob is pointed at the partner's copy, and linked items are split at the same frame. After the import, each piece's links are read back from Resolve and compared too. Reading a zstd blob needs Python 3.14 or later (it is in the standard library there); an older Python refuses a split of a linked clip and says why. It exports the timeline as DRT and changes only the named clips' `<Start>`, `<In>` and `<Duration>`; every other byte is left as Resolve wrote it. A head trim moves all three together: the clip starts later in the record and in the source by the same frames. It imports the file as a new timeline and compares every video and audio item with the plan through Resolve's own answers (record start and end, in-point, media). Only then does it make the copy current. The original timeline is never changed. A copy that does not compare is deleted, and the original stays current. Linked items get the same edit.

An edit row with `transition_frames` (and optionally `transition_at: "start"`; the default is the item's end) adds a cross dissolve between that clip and the one touching it. The file gets one new `<Sm2TiTransition>`, in its own `<Element>` after the outgoing clip's, centred on the cut; an odd length has its extra frame after the cut. The element is one Resolve wrote itself, with a new id, start and length. Neither clip changes. After the import, the transition must be listed once at exactly that span, and every other item must be as it was. Only the picture gets a dissolve; the sound keeps its hard cut. On Resolve 21.1 and later, `timeline_item add_transition` adds one in place.

An edit row with `speed_percent` plays a clip, with the sound linked to it, at one constant speed, from the same first source frame. A negative speed plays the frames the same forward speed would, last one first; `0` freezes the clip's first frame. With `speed_ramp` instead, a list of `{frames, percent}`, each speed holds for that many timeline frames, and the clip becomes as long as they are together. By default the clip keeps its start and end (`speed_keeps: "length"`), so it plays more or fewer source frames. With `speed_keeps: "frames"` it keeps the source frames, and its end moves. The file gets a new speed map (`<MediaTimemapBA>`) in the form Resolve 19 writes, and an in-point counted in timeline frames into that map: for a forward speed, the source in-point divided by the speed. When that is not a whole number, the file writes `whole|fraction`, the fraction as a little-endian double. After the import, Resolve's own source start and end for the clip must match the planned speed, to one frame. Linked items get the same map, each from its own in-point, so the pitch goes up and down with the speed; the sound of a freeze is silent. With `include_linked=false` only the named item changes. On Resolve 21.1 and later, `timeline_item set_speed` changes the speed in place.

Measured on Studio 19.1.3.7 by the live round's `copy_edit` section:
- A slip of 8 frames with a 10-frame tail trim on a graded clip with linked audio came back exactly as planned on both the picture and the sound.
- A clip whose in-point is the first frame, which the file writes as `<In/>`, came back slipped 6 frames.
- The copy's grade had the same LUT as the original's, and the original was untouched.
- A slip past the end of the media was refused, and no timeline was added.
- A head trim of 6 frames written into the file, on a clip and its linked audio, came back 6 frames later and 6 frames shorter, with the in-point 6 frames later and the two still linked (the `drt_split` measurement).
- A split written as a second copy of the clip inside the same track `<Element>` was dropped on import. Written as its own `<Element>`, with every DbId in the copy given a new value and each reference to it (the grade's `pActive` included) changed to match, a split at frame 20 came back as two clips, 0–20 and 20–48 with the in-point carried on, each piece still linked to its audio and with the original's grade (the `drt_split` measurement, Studio 19.1.3.7). That measurement left the link record in the copy's `FieldsBlob` alone, and the second picture piece came back linked to the first sound piece. `edit_as_copy` rewrites it and checks the links.
- A 24-frame dissolve on a cut at frame 48 came back as one `Cross Dissolve` item at 36–60, with every clip as it was. Exported stills show it drawn: a quarter, half and three quarters through, the picture's brightness had moved 0.27, 0.52 and 0.77 of the way from the first clip to the second, and outside the dissolve it was the original's (the `copy_transition` section).
- Forward speeds (200% from source frames 12 and 13, 50% from 40, 75% and 110% from 10), backward ones (100%, 50%), a freeze and a ramp (50%, then 200%), all in one call, came back in place. Every still compared, seven per clip, showed the planned source frame (the `copy_speed` section). Resolve's own `GetSourceStartFrame` can read one frame low.
- Clips with linked sound at 200%, 75%, 50%, -100%, a ramp and a freeze came back in place with their sound still linked. In a render of the sound (a tone that rises 400 Hz a second), the pitch was that of the planned source position, to within one frame, at four points of every clip (the `copy_speed_sound` section).

Refused rather than guessed:
- a retimed clip,
- a clip at another frame rate than its timeline,
- a clip without media,
- a slip, trim or split of a clip whose own value the file writes as `frames|hex` (a fraction of a frame),
- a speed outside 5% to 2000%, either way; a speed that needs more media than there is (`NOT_ENOUGH_HANDLE`, with the fastest that fits), that would run into the next item (`NO_ROOM`), on a clip under a transition, or on a clip whose linked sound does not start and end with it unless `include_linked=false` (`LINKED_SOUND`),
- a split outside the item, a split given with another edit, and a split of a linked item whose partner would not be split at the same frame (`include_linked=false` on a linked item),
- a transition where no clip touches, where either clip lacks the media frames it shows past the cut (`NOT_ENOUGH_HANDLE`, with the longest length that fits), over another transition, or on a clip that has another edit in the same call.

Grade values are compared only in the live round, not by the action itself.
