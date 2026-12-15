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

The original timeline was unchanged after every export and import. A DRT is named after the file it came from, and when a timeline of that name exists, Resolve answers with that existing timeline instead of a new one, so rename the original before importing its DRT.

So a change made to an exported copy and brought back keeps the grades only through DRT.
