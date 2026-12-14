/**
 * The shapes audio_plan callers use, put into the one the planner reads.
 *
 * Clips come as {start, duration, track} or as {startTime, endTime, trackIndex, trackName}, in
 * seconds. Measurements come from a meter's report or from loudness_qc, which spell the same
 * three numbers differently. What names none of them is refused: the planner would otherwise
 * find no gaps, or skip the peak check, and say so as if it had looked.
 */
const first = (o, keys) => keys.map((k) => o[k]).find((v) => v !== undefined && v !== null);

function number(o, keys, where) {
  const v = first(o, keys);
  if (v === undefined) return undefined;
  if (!Number.isFinite(Number(v)) || String(v).trim() === '') throw new Error(`${where}.${keys[0]} must be a number, got ${JSON.stringify(v)}`);
  return Number(v);
}

export function coverageClips(clips) {
  return clips.map((clip, i) => {
    const where = `clips[${i}]`;
    const startTime = number(clip, ['startTime', 'start'], where);
    const duration = number(clip, ['duration'], where);
    const endTime = number(clip, ['endTime', 'end'], where) ?? (duration === undefined ? undefined : startTime + duration);
    if (startTime === undefined || endTime === undefined) throw new Error(`${where} needs start and duration, or startTime and endTime, in seconds`);
    if (endTime < startTime) throw new Error(`${where} ends before it starts`);
    const track = first(clip, ['trackIndex', 'track', 'track_index']);
    const trackName = first(clip, ['trackName', 'track_name']);
    if (track === undefined && trackName === undefined) throw new Error(`${where} needs track (or trackName)`);
    return { ...clip, startTime, endTime, trackIndex: track, ...(trackName === undefined ? {} : { trackName }) };
  });
}

export function loudnessMeasurements(m) {
  const out = {};
  for (const [name, keys] of [
    ['integratedLUFS', ['integratedLUFS', 'integratedLufs', 'integrated']],
    ['truePeakdBTP', ['truePeakdBTP', 'truePeakDbtp', 'truePeak']],
    ['LRA', ['LRA', 'lra']],
  ]) {
    const v = number(m, keys, 'measurements');
    if (v !== undefined) out[name] = v;
  }
  if (out.integratedLUFS === undefined) throw new Error('measurements.integratedLUFS is required: there is nothing to compare with the target');
  return out;
}
