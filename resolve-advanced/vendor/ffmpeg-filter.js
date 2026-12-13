/**
 * The one place an ffmpeg filter string is built.
 *
 * A filter graph is a small language: ',' ';' '[' ']' end a filter, ':' and
 * '=' split its options, and some filters open or write files. A caller value
 * pasted into one can therefore add a filter of its own. Here every number is
 * checked to be a finite number in range, and every piece of text is escaped
 * at both levels ffmpeg reads (the option value, then the filter inside the
 * graph), so a value can only ever be one value.
 *
 * test/caller-text-in-filters.test.mjs fails when a filter is string-built
 * anywhere else in server/ or vendor/.
 */

'use strict';

const TEXT = Symbol('ffmpeg filter text');

/** Mark a string as one option value to be escaped (a path, an expression built from checked numbers). */
function text(value) {
  if (typeof value !== 'string') throw new Error(`ffmpeg filter text must be a string, got ${typeof value}`);
  if (value.includes('\0')) throw new Error('ffmpeg filter text contains a NUL byte');
  return { [TEXT]: value };
}

/**
 * A finite number within [min, max] (and a whole number when integer), or
 * throw naming the field. Returns the number.
 */
function number(value, { field = 'value', min = -Infinity, max = Infinity, integer = false } = {}) {
  const ok = typeof value === 'number' && Number.isFinite(value) && value >= min && value <= max && (!integer || Number.isInteger(value));
  if (!ok) {
    const range = `${Number.isFinite(min) ? min : '-∞'}..${Number.isFinite(max) ? max : '∞'}`;
    throw new Error(`${field} must be a ${integer ? 'whole number' : 'number'} in ${range}, got ${JSON.stringify(value) ?? String(value)}`);
  }
  return value;
}

// Level 1: inside an option value, '\', '\'' and ':' are special.
// Level 2: inside the filter graph, '\', '\'', '[', ']', ',' and ';' are special.
const escapeOption = (s) => s.replace(/[\\':]/g, '\\$&');
const escapeGraph = (s) => s.replace(/[\\'[\],;]/g, '\\$&');

function formatNumber(n) {
  // Exponent notation is not a valid ffmpeg duration; plain decimals are.
  const s = String(n);
  return /e/i.test(s) ? n.toFixed(20).replace(/\.?0+$/, '') : s;
}

function value(v, where) {
  if (typeof v === 'number') return formatNumber(number(v, { field: where }));
  if (v && typeof v === 'object' && TEXT in v) return escapeGraph(escapeOption(v[TEXT]));
  // A bare string is refused so text is always marked on purpose, and a string
  // can never stand in where a number was meant.
  throw new Error(`${where} must be a number or text(), got ${v === null ? 'null' : Array.isArray(v) ? 'an array' : typeof v}`);
}

/**
 * One filter: name plus positional values (array) or named options (object).
 * filter('scale', [1200, 720]) → 'scale=1200:720'
 * filter('silencedetect', { noise: text('-40dB'), d: 0.5 }) → 'silencedetect=noise=-40dB:d=0.5'
 */
function filter(name, options) {
  if (typeof name !== 'string' || !/^[a-z0-9_]+$/.test(name)) throw new Error(`not an ffmpeg filter name: ${JSON.stringify(name)}`);
  if (options === undefined) return name;
  const parts = Array.isArray(options)
    ? options.map((v, i) => value(v, `${name} value ${i + 1}`))
    : Object.entries(options).map(([k, v]) => {
        if (!/^[a-z0-9_]+$/i.test(k)) throw new Error(`not an ffmpeg option name: ${JSON.stringify(k)}`);
        return `${k}=${value(v, `${name} ${k}`)}`;
      });
  return parts.length ? `${name}=${parts.join(':')}` : name;
}

/** A linear chain of filters built by filter(). */
function chain(filters) {
  return filters.join(',');
}

/** select=eq(n,<frame>): pass exactly one frame, by 0-based index. */
function selectFrame(frame) {
  const n = number(frame, { field: 'frame index', min: 0, integer: true });
  return filter('select', [text(`eq(n,${n})`)]);
}

module.exports = { filter, chain, text, number, selectFrame };
