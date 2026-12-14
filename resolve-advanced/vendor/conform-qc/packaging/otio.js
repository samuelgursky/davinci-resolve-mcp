'use strict';

/**
 * package/otio.js — OTIO is the INTERNAL CANONICAL timeline (spec §12). Every
 * output format derives from it. Minimal OTIO-shaped JSON (Timeline → tracks →
 * clips and gaps). An OTIO clip has no record position of its own — it plays
 * where the items before it end — so every space between clips is a Gap.
 */

const { layoutTracks } = require('./tracks');

/** Conformed timeline -> OTIO JSON document. */
function toOtio(conformed) {
  const seq = conformed.sequence || {};
  const rate = seq.fps || 24;
  const range = (start, duration) => ({
    OTIO_SCHEMA: 'TimeRange.1',
    start_time: { OTIO_SCHEMA: 'RationalTime.1', value: start, rate },
    duration: { OTIO_SCHEMA: 'RationalTime.1', value: duration, rate },
  });
  const toTrack = (items, t) => {
    const children = [];
    let at = 0;
    for (const { clip: c, index } of items) {
      if (c.seqstart > at) children.push({ OTIO_SCHEMA: 'Gap.1', name: '', source_range: range(0, c.seqstart - at) });
      const end = c.seqend || c.seqstart;
      children.push({
        OTIO_SCHEMA: 'Clip.1',
        name: c.source_basename || c.cutId || `clip${c.seqstart}`,
        source_range: range(c.sourceFrame, end - c.seqstart),
        media_reference: { OTIO_SCHEMA: 'ExternalReference.1', target_url: c.path || null },
        metadata: { conformQc: { sampleFrame: c.sampleFrame, scale: c.scale, seqstart: c.seqstart, index } },
      });
      at = end;
    }
    return { OTIO_SCHEMA: 'Track.1', name: `V${t + 1}`, kind: 'Video', children };
  };
  const tracks = layoutTracks(conformed.clips);
  return {
    OTIO_SCHEMA: 'Timeline.1',
    name: seq.name || 'conform',
    global_start_time: { OTIO_SCHEMA: 'RationalTime.1', value: 0, rate },
    tracks: { OTIO_SCHEMA: 'Stack.1', children: (tracks.length ? tracks : [[]]).map(toTrack) },
  };
}

/** Read back the source frame per clip, in the conformed timeline's own order (round-trip check). */
function readOtioSourceFrames(otio) {
  return otio.tracks.children
    .flatMap((track) => track.children)
    .filter((c) => c.metadata && c.metadata.conformQc)
    .sort((a, b) => a.metadata.conformQc.index - b.metadata.conformQc.index)
    .map((c) => ({
      name: c.name,
      seqstart: c.metadata.conformQc.seqstart,
      sourceFrame: c.source_range.start_time.value,
    }));
}

module.exports = { toOtio, readOtioSourceFrames };
