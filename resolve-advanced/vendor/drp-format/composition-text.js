/**
 * composition-text — read/replace the displayed text of a Fusion Title (Text+)
 * inside a Resolve 21 `<CompositionBA>` blob.
 *
 * Encoding (reverse-engineered, verified by live Resolve 21 import + re-export):
 *   CompositionBA = [4-byte BE uncompressed-length][ zlib( outer ) ]
 *   outer         = <UTF-16BE keyed envelope> + `Composition { … Compressed = true, }`
 *                   + 0x00 + [4-byte LE inner-length][ zlib( innerTools ) ]
 *   innerTools    = the Fusion tool table, including
 *                   `StyledText = Input { Value = "<displayed text>", }`
 *
 * So the on-screen text is two zlib layers deep. setTitleText rewrites the
 * StyledText value and re-frames both layers; decodeTitleText reads it back
 * (tolerant of Resolve's own re-compression framing).
 *
 * @module drp-format/composition-text
 */

const zlib = require('node:zlib');
const { inflate, LIMITS, LimitError } = require('../bounded-read');

const COMPRESSED_MARKER = 'Compressed = true, }';

// Fusion stores StyledText as a Lua string. Escape on write, unescape on read so callers
// work with the logical text (quotes, backslashes, newlines all supported).
function luaEscape(s) {
  return String(s)
    .replace(/\\/g, '\\\\')
    .replace(/"/g, '\\"')
    .replace(/\n/g, '\\n')
    .replace(/\r/g, '\\r')
    .replace(/\t/g, '\\t');
}
function luaUnescape(s) {
  return s.replace(/\\(["\\nrt])/g, (_, c) => ({ '"': '"', '\\': '\\', n: '\n', r: '\r', t: '\t' }[c]));
}

// inflate that tolerates trailing bytes after the zlib stream (Resolve re-exports
// embed the nested stream mid-buffer).
function inflateLoose(buf, budget) {
  return inflate(buf, 'title composition', { finishFlush: zlib.constants.Z_SYNC_FLUSH, budget });
}

// A real composition holds one nested stream. The scan below tries every byte pair that looks
// like a zlib header, so bound the tries as well as the bytes they produce.
const MAX_STREAM_TRIES = 10000;

/** Every zlib layer of a CompositionBA as text, the innermost (the tool table) first, or null when it is not one. */
function unpackTexts(hex) {
  const b = Buffer.from(hex, 'hex');
  const budget = { left: LIMITS.blobBytes };
  const attempt = (buf) => {
    try { return inflateLoose(buf, budget); } catch (err) {
      if (err instanceof LimitError) throw err;
      return null; // not a stream here
    }
  };
  const outer = attempt(b.subarray(4)) || attempt(b);
  if (!outer) return null;
  const buffers = [outer];
  let tries = 0;
  // Scan for nested zlib streams (78 01 / 78 9c / 78 da) and decompress each.
  for (let i = 0; i < outer.length - 1; i += 1) {
    if (outer[i] === 0x78 && (outer[i + 1] === 0x01 || outer[i + 1] === 0x9c || outer[i + 1] === 0xda)) {
      tries += 1;
      if (tries > MAX_STREAM_TRIES) throw new LimitError('title composition', 'nested streams', `more than ${MAX_STREAM_TRIES} candidates`, MAX_STREAM_TRIES);
      const inner = attempt(outer.subarray(i));
      if (inner) buffers.push(inner);
    }
  }
  return buffers.reverse().map((b2) => b2.toString('utf8'));
}

/**
 * Read the displayed title text from a CompositionBA hex string.
 * Robust to both tool-authored and Resolve-re-exported framing.
 * @param {string} hex
 * @returns {string|null}
 */
function decodeTitleText(hex) {
  const input = inputReader(hex);
  const value = input && input('StyledText');
  return value ? luaUnescape(value.slice(1, -1)) : null;
}

/**
 * Return a new CompositionBA hex with the displayed title text replaced.
 * Operates on the template framing (the nested tool stream runs to the end
 * of the outer payload). The replacement text must not contain a double-quote.
 * @param {string} hex
 * @param {string} newText
 * @returns {string}
 */
// Re-frame helper: decompress outer + nested inner zlib, transform the inner Fusion-tool
// text, then re-compress both layers and fix both length prefixes. Used by all setters.
function rewriteInner(hex, transform) {
  const b = Buffer.from(hex, 'hex');
  const outer = inflate(b.subarray(4), 'title composition');

  // NOTE (measured 2026-08-30, Studio 19.1.3.7): the mechanics below are
  // generation-agnostic and byte-correct — a patched blob re-inflates with
  // StyledText updated and consistent framing. But on 19, IMPORTED comps
  // render only via the machine's Fusion disk cache, keyed to the EXACT
  // compressed bytes: even an identity reframe (same Lua, different
  // compression) rendered black, while the untouched harvest rendered its
  // cached frames. Offline text patching therefore works on 21-generation
  // hosts (live Fusion render) and CANNOT work on 19 imports — set text
  // post-import with timeline.set_title_text instead.
  const marker = outer.lastIndexOf(COMPRESSED_MARKER);
  if (marker < 0) throw new Error('composition-text: composition marker not found (unexpected framing)');
  const zNull = outer.indexOf(0x00, marker);
  if (zNull < 0) throw new Error('composition-text: inner-length delimiter not found');
  const innerLenOff = zNull + 1;
  const nestedOff = innerLenOff + 4;

  const innerText = inflateLoose(outer.subarray(nestedOff)).toString('utf8');
  const inner2 = Buffer.from(transform(innerText), 'utf8');

  const nInner = zlib.deflateSync(inner2, { level: 9 });
  const innerLen = Buffer.alloc(4);
  innerLen.writeUInt32LE(inner2.length, 0);
  const outer2 = Buffer.concat([outer.subarray(0, innerLenOff), innerLen, nInner]);

  const nOuter = zlib.deflateSync(outer2); // default level (matches Resolve's 78 9c outer)
  const outerLen = Buffer.alloc(4);
  outerLen.writeUInt32BE(outer2.length, 0);
  return Buffer.concat([outerLen, nOuter]).toString('hex');
}

// Settable Text+ inputs that exist in the bundled template (Resolve only serializes
// non-default inputs, so these are the ones present to rewrite). key -> { name, type }.
const TITLE_FIELDS = {
  text: { name: 'StyledText', type: 'string' },
  font: { name: 'Font', type: 'string' },
  style: { name: 'Style', type: 'string' },
  size: { name: 'Size', type: 'number' },
  vJustify: { name: 'VerticalJustificationNew', type: 'int' },
  hJustify: { name: 'HorizontalJustificationNew', type: 'int' },
};

// Blank out every string literal, keeping lengths, so a search cannot land inside displayed text.
const maskStrings = (t) => t.replace(/"(?:[^"\\]|\\.)*"/g, (s) => `"${' '.repeat(s.length - 2)}"`);

/** Where the value of input `name` sits in the tool text: { start, end, value }, or null. */
function findInput(t, name, masked = maskStrings(t)) {
  const m = new RegExp(`(?<![\\w.])${name}\\s*=\\s*Input\\s*\\{\\s*Value\\s*=\\s*("[^"]*"|[^,}]+)`).exec(masked);
  if (!m) return null;
  const end = m.index + m[0].length;
  const start = end - m[1].length;
  return { start, end, value: t.slice(start, end) };
}
/** name → value text of an input in a CompositionBA, or null. Each layer is searched on its own:
 * the outer one is partly binary, and a stray quote in it would shift every string after it. */
function inputReader(hex) {
  const texts = unpackTexts(hex);
  if (texts === null) return null;
  const layers = texts.map((t) => [t, maskStrings(t)]);
  return (name) => {
    for (const [t, masked] of layers) {
      const at = findInput(t, name, masked);
      if (at) return at.value;
    }
    return null;
  };
}
const spliceValue = (t, at, value) => t.slice(0, at.start) + value + t.slice(at.end);

/**
 * Set one or more Text+ inputs on a CompositionBA blob.
 * @param {string} hex
 * @param {{text?:string,font?:string,style?:string,size?:number,vJustify?:number,hJustify?:number}} inputs
 * @returns {string} new hex
 */
// Set/replace the text color (Red1/Green1/Blue1, 0..1). These inputs aren't serialized in the
// default Text+, so when absent we INJECT them right after StyledText (verified live: Resolve
// accepts and persists them). When present, we replace in place.
function applyColor(t, color) {
  for (const [name, v] of [['Red1', color.r], ['Green1', color.g], ['Blue1', color.b]]) {
    const at = findInput(t, name);
    if (v === undefined || v === null) {
      if (at) continue; // a channel that was not named keeps its value
    } else if (!Number.isFinite(Number(v)) || Number(v) < 0 || Number(v) > 1) {
      throw new RangeError(`setTitleInputs: color ${name} must be 0..1`);
    }
    const val = v === undefined || v === null ? 1 : Number(v);
    if (at) { t = spliceValue(t, at, String(val)); continue; }
    const text = findInput(t, 'StyledText');
    const close = text ? t.indexOf('}', text.end) : -1;
    if (close < 0) throw new Error(`setTitleInputs: no StyledText input to add ${name} after`);
    t = `${t.slice(0, close + 1)}, ${name} = Input { Value = ${val}, }${t.slice(close + 1)}`;
  }
  return t;
}

function setTitleInputs(hex, inputs = {}) {
  const { color, ...simple } = inputs;
  const keys = Object.keys(simple).filter((k) => simple[k] !== undefined && simple[k] !== null);
  for (const k of keys) if (!TITLE_FIELDS[k]) throw new Error(`setTitleInputs: unknown input "${k}"`);
  if (keys.length === 0 && !color) return hex;

  const written = rewriteInner(hex, (innerText) => {
    let t = innerText;
    for (const k of keys) {
      const { name, type } = TITLE_FIELDS[k];
      let valueStr;
      if (type === 'string') {
        valueStr = `"${luaEscape(String(simple[k]))}"`;
      } else {
        const n = Number(simple[k]);
        if (!Number.isFinite(n)) throw new TypeError(`setTitleInputs: ${k} must be a number`);
        valueStr = type === 'int' ? String(Math.round(n)) : String(n);
      }
      const at = findInput(t, name);
      if (!at) throw new Error(`setTitleInputs: input "${name}" not present in composition`);
      t = spliceValue(t, at, valueStr);
    }
    if (color) t = applyColor(t, color);
    return t;
  });
  // Read it back: a blob that holds several compositions could be read from one and written to another.
  const back = decodeTitleInputs(written);
  for (const k of keys) {
    const { type } = TITLE_FIELDS[k];
    const want = type === 'string' ? String(simple[k]) : type === 'int' ? Math.round(Number(simple[k])) : Number(simple[k]);
    if (back[k] !== want) throw new Error(`setTitleInputs: ${k} reads back as ${JSON.stringify(back[k])}; nothing was changed`);
  }
  return written;
}

function setTitleText(hex, newText) {
  if (typeof newText !== 'string') throw new TypeError('setTitleText: newText must be a string');
  return setTitleInputs(hex, { text: newText });
}

/**
 * Read all settable Text+ inputs from a CompositionBA blob.
 * @param {string} hex
 * @returns {object} e.g. { text, font, style, size, vJustify, hJustify }
 */
function decodeTitleInputs(hex) {
  const input = inputReader(hex);
  if (!input) return {};
  const out = {};
  for (const [key, { name, type }] of Object.entries(TITLE_FIELDS)) {
    const value = input(name);
    if (value === null) continue;
    out[key] = type === 'string' ? luaUnescape(value.slice(1, -1)) : Number(value);
  }
  const col = {};
  for (const [key, name] of [['r', 'Red1'], ['g', 'Green1'], ['b', 'Blue1']]) {
    const value = input(name);
    if (value !== null) col[key] = Number(value);
  }
  if (Object.keys(col).length) out.color = col;
  return out;
}

module.exports = { decodeTitleText, setTitleText, setTitleInputs, decodeTitleInputs, TITLE_FIELDS };
