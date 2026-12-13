/**
 * bounded-read — size limits shared by every reader of archives, compressed blobs and protobuf.
 *
 * A compressed file says how big it is, and the number can be wrong. Every reader here checks
 * the declared size first (cheap) and then caps the bytes that really come out, so neither a
 * large honest file nor a small lying one can exhaust the server. A limit is always refused
 * with its name, its value and the size found. Nothing is ever cut short silently.
 */
'use strict';

const fs = require('node:fs');
const zlib = require('node:zlib');

// The archive libraries are required where they are used: authoring from templates works in an
// install that does not have them yet.

const MiB = 1024 * 1024;
const GiB = 1024 * MiB;

const LIMITS = {
  // The file itself. Node cannot read a file of 2 GiB or more into one Buffer.
  fileBytes: 2 * GiB - 1,
  // One unpacked XML document. V8 cannot hold a longer string (about 512 MiB), so a larger
  // one could never have been read. A feature's biggest sequence is tens of MiB.
  documentBytes: 512 * MiB,
  // Everything unpacked from one archive. Stills and other entries nobody reads do not count.
  // A whole feature project unpacks to a few hundred MiB of XML.
  archiveBytes: 2 * GiB,
  // Files and folders in one archive: one per timeline and one per bin, so thousands at most.
  archiveEntries: 100000,
  // One compressed blob inside a project: a grade, a composition, a Fairlight model. The largest
  // real ones (tracked windows, mask strokes) are a few MiB.
  blobBytes: 128 * MiB,
  // Timeline events after nested sequences are flattened. Counted over a whole
  // document: a feature reel is about ten thousand, a project holding 700 sequences about 250,000.
  timelineEvents: 500000,
};

class LimitError extends Error {
  constructor(what, name, found, limit) {
    super(`${what} is too large to read safely: ${found}, and the limit (${name}) is ${limit}.`);
    this.name = 'LimitError';
    this.code = 'LIMIT_EXCEEDED';
    this.limitName = name;
    this.limit = limit;
  }
}

const size = (n) => (n >= MiB ? `${Math.round(n / MiB)} MiB` : `${n} bytes`);

function checkBytes(found, name, what) {
  if (found > LIMITS[name]) throw new LimitError(what, name, size(found), size(LIMITS[name]));
}

/** Run a zlib call that is capped by maxOutputLength, naming the limit when the cap is hit. */
function capped(name, what, limit, run) {
  try {
    return run(Math.max(1, limit));
  } catch (err) {
    if (err && err.code === 'ERR_BUFFER_TOO_LARGE') {
      throw new LimitError(what, name, `more than ${size(limit)} when unpacked`, size(limit));
    }
    throw err;
  }
}

/** Read a regular file (never a pipe or a device) that is within the limit. */
function checkFile(stat, file, name) {
  if (!stat.isFile()) throw new Error(`${file} is not a regular file`);
  checkBytes(stat.size, name, file);
}
function readFileBoundedSync(file, name = 'fileBytes') {
  checkFile(fs.statSync(file), file, name);
  return fs.readFileSync(file);
}
async function readFileBounded(file, name = 'fileBytes') {
  checkFile(await fs.promises.stat(file), file, name);
  return fs.promises.readFile(file);
}

// ── XML ─────────────────────────────────────────────────────────────────────

const NOT_TAGS = [['<!--', '-->'], ['<![CDATA[', ']]>'], ['<?', '?>'], ['<!', '>']];
const XML_TAG = /<(\/?)([\w:.-]+)(?:[^<>"']|"[^"]*"|'[^']*')*>/y;

/**
 * Refuse XML with a tag that is opened and never closed. The readers look for
 * `<Tag ...>[\s\S]*?</Tag>`, which is linear on a whole document; in a cut-off or crafted one,
 * every opening tag scans to the end of the text, and a few hundred thousand of them take hours.
 */
function checkXml(text, what = 'XML') {
  const refuse = (why) => { throw new Error(`${what}: not a complete XML document (${why})`); };
  const last = new Map(); // tag name → whether its latest appearance was an opening one
  for (let at = text.indexOf('<'); at >= 0; at = text.indexOf('<', at)) {
    if (text[at + 1] === '!' || text[at + 1] === '?') {
      const skip = NOT_TAGS.find(([open]) => text.startsWith(open, at));
      at = text.indexOf(skip[1], at + skip[0].length);
      if (at < 0) refuse(`${skip[0]} without ${skip[1]}`);
      continue;
    }
    XML_TAG.lastIndex = at;
    const tag = XML_TAG.exec(text);
    if (!tag) refuse(`a broken tag at character ${at}`);
    at = XML_TAG.lastIndex;
    if (tag[1]) last.set(tag[2], false);
    else if (text[at - 2] !== '/') last.set(tag[2], true);
  }
  for (const [name, open] of last) if (open) refuse(`<${name}> is never closed`);
}

// ── archives ────────────────────────────────────────────────────────────────

const STORED = '\x00\x00'; // JSZip's marker for an entry that is not compressed
const CENTRAL_HEADER = Buffer.from('504b0102', 'hex');

function checkEntryCount(buf, what) {
  // 46 bytes is the smallest directory record, so a smaller archive cannot hold too many.
  if (buf.length < LIMITS.archiveEntries * 46) return;
  let count = 0;
  for (let at = buf.indexOf(CENTRAL_HEADER); at >= 0; at = buf.indexOf(CENTRAL_HEADER, at + 46)) {
    count += 1;
    if (count > LIMITS.archiveEntries) {
      throw new LimitError(what, 'archiveEntries', `more than ${LIMITS.archiveEntries} files`, LIMITS.archiveEntries);
    }
  }
}

function checkEntryXml(bytes, name) {
  if (/\.xml$/i.test(name)) checkXml(bytes.toString('latin1'), name); // tags are ASCII
}

/** One entry's bytes, refused unless they are exactly as many as the archive states. */
function unpackEntry(data, declared, name) {
  let bytes = data.compressedContent;
  if (data.compression.magic !== STORED) {
    try {
      bytes = zlib.inflateRawSync(bytes, { maxOutputLength: Math.max(1, declared) });
    } catch (err) {
      if (err.code !== 'ERR_BUFFER_TOO_LARGE') throw err;
      throw new LimitError(name, 'its declared size', 'it unpacks to more than the archive states', size(declared));
    }
  }
  if (bytes.length !== declared) throw new Error(`${name}: the archive states a wrong size for this file`);
  checkEntryXml(bytes, name);
  return Buffer.from(bytes);
}

/**
 * Open a .drp/.drt (path or Buffer) as a JSZip whose entries are size-checked when read.
 * JSZip alone trusts the header and notices a wrong size only after unpacking everything.
 */
async function openArchive(input, what = typeof input === 'string' ? input : 'archive') {
  const buf = typeof input === 'string' ? await readFileBounded(input) : input;
  checkBytes(buf.length, 'fileBytes', what);
  checkEntryCount(buf, what);
  const zip = await require('jszip').loadAsync(buf);
  let total = 0;
  for (const entry of Object.values(zip.files)) {
    const data = entry._data; // { compressedContent, uncompressedSize, compression }
    if (entry.dir || !data || typeof data.uncompressedSize !== 'number') continue;
    const read = entry.async.bind(entry);
    let checked = false;
    entry.async = async (type, onUpdate) => {
      if (checked) return read(type, onUpdate);
      const name = `${what}: ${entry.name}`;
      const declared = data.uncompressedSize;
      checkBytes(declared, 'documentBytes', name);
      checkBytes(total + declared, 'archiveBytes', what);
      const bytes = unpackEntry(data, declared, name);
      total += declared;
      checked = true;
      if (type === 'string' || type === 'text') return bytes.toString('utf8');
      return type === 'nodebuffer' ? bytes : read(type, onUpdate);
    };
  }
  return zip;
}

/**
 * The synchronous twin, for callers that cannot await. adm-zip caps each entry at its declared
 * size itself, so only the sizes are checked here.
 * @returns {{entries:object[], read:(entry)=>Buffer}}
 */
function openArchiveSync(input, what = typeof input === 'string' ? input : 'archive') {
  const buf = typeof input === 'string' ? readFileBoundedSync(input) : input;
  checkEntryCount(buf, what);
  const AdmZip = require('adm-zip');
  const entries = new AdmZip(buf).getEntries();
  let total = 0;
  return {
    entries,
    read(entry) {
      checkBytes(entry.header.size, 'documentBytes', `${what}: ${entry.entryName}`);
      checkBytes(total + entry.header.size, 'archiveBytes', what);
      total += entry.header.size;
      const bytes = entry.getData();
      checkEntryXml(bytes, `${what}: ${entry.entryName}`);
      return bytes;
    },
  };
}

// ── compressed blobs ────────────────────────────────────────────────────────

/** zlib.inflateSync with the blob limit. `options` adds zlib options; `budget` shares one limit over many calls. */
function inflate(buf, what = 'compressed blob', { raw = false, budget = null, ...options } = {}) {
  const limit = budget ? budget.left : LIMITS.blobBytes;
  const run = raw ? zlib.inflateRawSync : zlib.inflateSync;
  const out = capped('blobBytes', what, limit, (maxOutputLength) => run(buf, { ...options, maxOutputLength }));
  if (budget) budget.left -= out.length;
  return out;
}

/** gunzip of a whole document (a Premiere project). */
function gunzipDocument(buf, what = 'compressed document') {
  return capped('documentBytes', what, LIMITS.documentBytes, (maxOutputLength) => zlib.gunzipSync(buf, { maxOutputLength }));
}

const ZSTD_BLOCK = 128 * 1024; // the format's largest decoded block
// fzstd slides its whole window once per block, so many small blocks behind a large window cost
// minutes. Real frames stay far below this (a 100 MiB blob moves about 7 GiB).
const ZSTD_WINDOW_WORK = 16 * GiB;

/**
 * Walk the frame and block headers, without unpacking anything.
 * @returns {{declared:number|null, bound:number}} the size the frames state (null when one states
 *   none) and the most their blocks can hold
 */
function measureZstd(buf, what) {
  const broken = () => new Error(`${what}: not a complete zstd frame`);
  let declared = 0;
  let bound = 0;
  let at = 0;
  while (at < buf.length) {
    if (at + 8 > buf.length) throw broken();
    const magic = buf.readUInt32LE(at);
    if (magic >= 0x184d2a50 && magic <= 0x184d2a5f) { at += 8 + buf.readUInt32LE(at + 4); continue; }
    if (magic !== 0xfd2fb528) throw broken();
    const flags = buf[at + 4];
    const single = (flags >> 5) & 1;
    const sizeBytes = flags >> 6 ? 1 << (flags >> 6) : single;
    const window = single ? 0 : 2 ** (10 + (buf[at + 5] >> 3)) * (1 + (buf[at + 5] & 7) / 8);
    at += 6 - single + [0, 1, 2, 4][flags & 3];
    if (at + sizeBytes > buf.length) throw broken();
    if (sizeBytes) {
      let stated = 0;
      for (let i = sizeBytes - 1; i >= 0; i -= 1) stated = stated * 256 + buf[at + i];
      if (declared !== null) declared += sizeBytes === 2 ? stated + 256 : stated;
    } else declared = null;
    at += sizeBytes;
    checkBytes(window, 'blobBytes', what);
    let blocks = 0;
    for (let last = 0; !last; blocks += 1) {
      if (at + 3 > buf.length) throw broken();
      const header = buf.readUIntLE(at, 3);
      last = header & 1;
      const type = (header >> 1) & 3;
      const length = header >> 3;
      at += 3 + (type === 1 ? 1 : length);
      bound += type === 2 ? ZSTD_BLOCK : length;
    }
    if (blocks * window > ZSTD_WINDOW_WORK) {
      throw new LimitError(what, 'zstd window work', `${blocks} blocks over a ${size(window)} window`, size(ZSTD_WINDOW_WORK));
    }
    at += flags & 4; // checksum
  }
  return { declared, bound };
}

/** zstd decompression with the blob limit: native where Node has it, fzstd where it does not. */
function zstdDecompress(input, what = 'compressed blob', { native = typeof zlib.zstdDecompressSync === 'function' } = {}) {
  const buf = Buffer.isBuffer(input) ? input : Buffer.from(input);
  const { declared, bound } = measureZstd(buf, what);
  if (declared !== null) checkBytes(declared, 'blobBytes', what);
  if (native) {
    return capped('blobBytes', what, LIMITS.blobBytes, (maxOutputLength) => zlib.zstdDecompressSync(buf, { maxOutputLength }));
  }
  checkBytes(bound, 'blobBytes', what);
  return Buffer.from(require('fzstd').decompress(new Uint8Array(buf)));
}

// ── protobuf ────────────────────────────────────────────────────────────────

const VARINT_MAX_BYTES = 10; // 64 bits, 7 per byte

/** Read one varint as a BigInt. Longer than 64 bits is never valid, and costs quadratic time. */
function readVarint(buf, offset) {
  let value = 0n;
  let shift = 0n;
  for (let i = 0; i < VARINT_MAX_BYTES; i += 1) {
    if (offset + i >= buf.length) throw new Error('Truncated varint');
    const byte = buf[offset + i];
    value |= BigInt(byte & 0x7f) << shift;
    if ((byte & 0x80) === 0) return { value, next: offset + i + 1 };
    shift += 7n;
  }
  throw new Error(`varint at ${offset} is longer than ${VARINT_MAX_BYTES} bytes`);
}

/**
 * A length read with 32-bit arithmetic. The top bit makes it negative, and a reader that adds a
 * negative length walks backwards and reads the same bytes forever.
 */
function checkLength(length) {
  if (!Number.isFinite(length) || length < 0) throw new Error(`protobuf: invalid length ${length}`);
  return length;
}

module.exports = {
  LIMITS,
  LimitError,
  checkBytes,
  checkXml,
  readFileBounded,
  readFileBoundedSync,
  openArchive,
  openArchiveSync,
  inflate,
  gunzipDocument,
  zstdDecompress,
  readVarint,
  checkLength,
};
