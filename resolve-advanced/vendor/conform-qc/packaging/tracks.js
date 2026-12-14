'use strict';

/**
 * packaging/tracks.js — lay conformed clips out on video tracks. A clip stays on
 * the track it was cut on; one that would overlap another there (or that carries
 * no track) goes to the first track with room. Nothing is moved in record time.
 */

/** @returns {Array<Array<{ clip, index }>>} tracks, bottom first, each in record order */
function layoutTracks(clips) {
  const tracks = [];
  const order = clips.map((clip, index) => ({ clip, index })).sort((a, b) => a.clip.seqstart - b.clip.seqstart || a.index - b.index);
  const endOf = (t) => (tracks[t] && tracks[t].length ? tracks[t][tracks[t].length - 1].end : -Infinity);
  for (const { clip, index } of order) {
    let t = Number.isInteger(clip.track) && clip.track > 0 ? clip.track - 1 : 0;
    while (endOf(t) > clip.seqstart) t += 1;
    while (tracks.length <= t) tracks.push([]);
    tracks[t].push({ clip, index, end: clip.seqend || clip.seqstart });
  }
  return tracks;
}

module.exports = { layoutTracks };
