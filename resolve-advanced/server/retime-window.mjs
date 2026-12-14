/**
 * Which source frames a retimed clip shows, for comparing clips across timelines.
 *
 * On a retimed clip Resolve's <In> counts RECORD frames into the speed map, not source
 * frames (measured on 19.1.3.7; see drtEventsFromParsed in editorial.mjs). Read as a source
 * frame it lands (1/speed - 1) x In away, on another shot. So a retimed range is either
 * converted, compared only with a clip that has the same speed map, or not compared at all.
 */

import { createHash } from 'node:crypto';
import { createRequire } from 'node:module';

const { decodeTimemap } = createRequire(import.meta.url)('../vendor/drp-format/media-timemap.js');

const digest = (value) => createHash('sha256').update(value).digest('hex').slice(0, 16);
const round = (n) => Math.round(Number(n) * 1e6) / 1e6;

/**
 * MediaTimemapBA (Buffer or hex) → null for a clip at normal speed, else
 * { speed, signature }. `speed` is source frames per record frame, and null when the map is
 * anything but one constant forward speed from its start (ramp, ease, reverse, freeze,
 * unreadable). Two clips with the same `signature` play the same map.
 */
export function describeRetime(blob) {
  if (blob === null || blob === undefined || blob.length === 0) return null;
  const bytes = typeof blob === 'string' ? Buffer.from(blob.replace(/\s+/g, ''), 'hex') : Buffer.from(blob);
  if (!bytes.length) return null;
  let map;
  try {
    map = decodeTimemap(bytes);
  } catch {
    return { speed: null, signature: `unreadable:${digest(bytes)}` };
  }
  if (map.form === 'identity') return null;
  const points = [map.origin, ...map.keyframes].map((k) => [round(k.recordSec), round(k.sourceSec), (k.handles || []).map(round)]);
  const plain = map.keyframes.length > 0 && !map.variable && !map.eased && points[0][0] === 0 && points[0][1] === 0 && map.speed > 0;
  if (plain && Math.abs(map.speed - 1) < 1e-6) return null;
  return { speed: plain ? map.speed : null, signature: digest(JSON.stringify(points)) };
}

const signature = (clip) => (clip.retime ? clip.retime.signature : null);

/** True when both clips count their in-point the same way: both unretimed, or the same map. */
export const sameTimeBase = (a, b) => signature(a) === signature(b);

/** [first, end) in source frames, or null when the retime cannot be converted. */
export function inSourceFrames(clip, range) {
  if (!range || !clip.retime) return range;
  const { speed } = clip.retime;
  return speed ? [range[0] * speed, range[1] * speed] : null;
}
