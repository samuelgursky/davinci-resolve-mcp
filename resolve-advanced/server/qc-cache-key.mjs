/**
 * What a stored frame-QC verdict was about: the two files it compared (path,
 * size, modification time), the frames it sampled, and every setting that can
 * change the answer. A verdict is reused only while this key is the same, so a
 * replaced source or a re-rendered reference is always looked at again.
 */

import crypto from 'node:crypto';
import fs from 'node:fs';

/** Raise this when the comparison itself changes, so older verdicts are re-checked. */
const COMPARISON_VERSION = 2;

const sha1 = (data) => crypto.createHash('sha1').update(data).digest('hex');

/** A file as it is now: path, size and modification time; `absent` when it cannot be read. */
export function fileIdentity(filePath) {
  if (!filePath) return null;
  try {
    const s = fs.statSync(filePath, { bigint: true });
    return [String(filePath), String(s.size), String(s.mtimeNs)];
  } catch {
    return [String(filePath), 'absent'];
  }
}

/** JSON with object keys in one order, so the order options were given in does not matter. */
function stable(value) {
  if (value === undefined || value === null) return 'null';
  if (ArrayBuffer.isView(value)) return `"${sha1(Buffer.from(value.buffer, value.byteOffset, value.byteLength))}"`;
  if (Array.isArray(value)) return `[${value.map(stable).join(',')}]`;
  if (typeof value === 'object') {
    return `{${Object.keys(value).filter((k) => value[k] !== undefined).sort().map((k) => `${JSON.stringify(k)}:${stable(value[k])}`).join(',')}}`;
  }
  return JSON.stringify(value);
}

export function qcCacheKey(parts) {
  return sha1(stable({ comparison: COMPARISON_VERSION, ...parts }));
}
