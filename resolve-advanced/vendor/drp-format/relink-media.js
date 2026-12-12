/**
 * relink-media — repoint a Resolve project's media to new file paths, OFFLINE
 * (without Resolve running).
 *
 * Finding (verified live, Resolve 21): Resolve links media by the path stored INSIDE
 * the Media Pool's binary `BtVideoInfo`/`BtAudioInfo` "Clip" blobs, NOT by the timeline
 * clip's plain-text <MediaFilePath>. Editing only the plain text leaves the clip pointing
 * at the old file. And Resolve does NOT re-conform metadata on import — it keeps the
 * blob's cached resolution/duration/fps. So relink = rewrite the blob path (+ the plain
 * text), and the clip comes online (lint: 0 offline) carrying its existing metadata.
 *
 * Blob layout: `[4-byte ?][4-byte BE payload-length][payload]`, where the payload holds
 * the directory and filename as protobuf-style length-delimited fields
 * (`0x0a <varint len> <dir>`, `0x12 <varint len> <filename>`). Rewriting a field updates
 * its varint length and the 4-byte payload-length header by the byte delta.
 *
 * Scope: repoints existing media (keeps the source's cached specs — intended for moved/
 * renamed files or same-spec swaps). It does NOT synthesize metadata for a differently-
 * formatted file; run Resolve's media "Update"/reconform for that.
 *
 * @module drp-format/relink-media
 */

const fs = require('node:fs');
const nodePath = require('node:path');
const JSZip = require('jszip');
let _fzstd = null;
try { _fzstd = require('fzstd'); } catch (e) { /* optional; zstd Clip blobs need it */ }
const _zlib = require('node:zlib');
const _crypto = require('node:crypto');
const _fs = require('node:fs');

function varintEncode(n) {
  const out = [];
  let v = n >>> 0;
  while (v > 0x7f) { out.push((v & 0x7f) | 0x80); v >>>= 7; }
  out.push(v);
  return Buffer.from(out);
}

// Replace a length-delimited field whose VALUE is `oldVal` with `newVal`, rewriting the
// preceding minimal varint length. Returns { buf, delta, found }.
function replaceLenField(buf, oldVal, newVal) {
  const i = buf.indexOf(oldVal);
  if (i < 0) return { buf, delta: 0, found: false };
  const oldLen = varintEncode(oldVal.length);
  const lenStart = i - oldLen.length;
  if (lenStart < 0 || !buf.subarray(lenStart, i).equals(oldLen)) {
    // Length prefix doesn't match the minimal varint we expect — refuse rather than corrupt.
    return { buf, delta: 0, found: false };
  }
  const newLen = varintEncode(newVal.length);
  const out = Buffer.concat([buf.subarray(0, lenStart), newLen, newVal, buf.subarray(i + oldVal.length)]);
  return { buf: out, delta: out.length - buf.length, found: true };
}

// Rewrite dir + filename inside one media blob and fix its 4-byte BE payload-length header.
function relinkBlob(blob, fromDir, fromName, toDir, toName) {
  let buf = blob;
  let delta = 0;
  let touched = false;
  for (const [oldV, newV] of [[fromDir, toDir], [fromName, toName]]) {
    if (oldV.equals(newV)) continue;
    const r = replaceLenField(buf, oldV, newV);
    buf = r.buf; delta += r.delta; touched = touched || r.found;
  }
  if (!touched) return { blob, changed: false };
  // Header payload length lives at bytes [4,8) big-endian.
  if (buf.length >= 8) {
    const hdr = buf.readUInt32BE(4);
    buf.writeUInt32BE(hdr + delta, 4);
  }
  return { blob: buf, changed: true };
}

/**
 * Directory and file name held in one media-identity <Clip> blob, or null if it cannot be read.
 * Two framings exist: 0x81 + compressed protobuf after the 8-byte header, or the bare protobuf.
 */
function readClipIdentity(hex) {
  try {
    const raw = Buffer.from(hex, 'hex');
    let plain;
    if (raw[8] === 0x81) {
      const payload = raw.subarray(9);
      if (payload.length >= 4 && payload.readUInt32BE(0) === 0x28b52ffd) {
        if (!_fzstd) return null;
        plain = Buffer.from(_fzstd.decompress(new Uint8Array(payload)));
      } else if (payload[0] === 0x78) plain = _zlib.inflateSync(payload);
      else plain = _zlib.inflateRawSync(payload);
    } else plain = raw.subarray(8);
    const values = {};
    let o = 0;
    const varint = () => {
      let v = 0;
      let scale = 1;
      for (;;) {
        if (o >= plain.length) throw new Error('truncated');
        const b = plain[o++];
        v += (b & 0x7f) * scale;
        if (!(b & 0x80)) return v;
        scale *= 128;
      }
    };
    while (o < plain.length && !(values[1] && values[2])) {
      const tag = varint();
      const wire = tag % 8;
      if (wire === 0) varint();
      else if (wire === 1) o += 8;
      else if (wire === 5) o += 4;
      else if (wire === 2) {
        const len = varint();
        if (o + len > plain.length) return null;
        values[Math.floor(tag / 8)] = plain.toString('utf8', o, o + len);
        o += len;
      } else return null;
    }
    return values[1] && values[2] ? { dir: values[1], name: values[2] } : null;
  } catch (e) {
    return null;
  }
}

/** Every distinct media file the Media Pool refers to, in all bins, and how many entries are unreadable. */
async function listPoolMedia(zip) {
  const media = new Map();
  let unreadable = 0;
  for (const name of Object.keys(zip.files)) {
    if (!/(^|\/)MpFolder\.xml$/.test(name)) continue;
    const xml = await zip.file(name).async('string');
    for (const m of xml.matchAll(/<Clip>([0-9a-fA-F]+)<\/Clip>/g)) {
      const id = readClipIdentity(m[1]);
      if (id) media.set(`${id.dir}/${id.name}`, id);
      else unreadable += 1;
    }
  }
  return { media: [...media.values()], unreadable };
}

function refuseOthers(action, others, unreadable, why) {
  const named = others.slice(0, 5).map((o) => `${o.dir}/${o.name}`).join(', ');
  const more = others.length > 5 ? ` and ${others.length - 5} more` : '';
  const unread = unreadable ? ` ${unreadable} media entr${unreadable === 1 ? 'y' : 'ies'} could not be read.` : '';
  throw new Error(
    `${action} refused: ${why}${named ? ` Affected: ${named}${more}.` : ''}${unread} Nothing was written. `
    + 'Relink these clips in Resolve instead (media_pool safe_relink, or Relink Selected Clips in the Media Pool).',
  );
}

/**
 * The relink below replaces a folder or file name wherever it appears, so any other clip that shares
 * one is moved too. Refuse rather than point a clip the caller did not name at the wrong file.
 */
async function assertRelinkTouchesOnlyNamed(zip, mappings) {
  const { media, unreadable } = await listPoolMedia(zip);
  for (const m of mappings) {
    const dir = nodePath.dirname(m.from);
    const name = nodePath.basename(m.from);
    const others = media.filter((o) => (o.dir === dir || o.name === name) && !(o.dir === dir && o.name === name));
    if (others.length || (unreadable && media.length + unreadable > 1)) {
      refuseOthers('relinkMedia', others, unreadable,
        `other clips share the folder or file name of ${m.from}, and they would be moved too.`);
    }
  }
}

/** repointClipBlobsInXml rewrites every identity in the pool, so it is only correct for a one-file project. */
async function assertRepointHasOneMedia(zip, mappings) {
  const { media, unreadable } = await listPoolMedia(zip);
  const others = media.filter((o) => !mappings.some((m) => nodePath.basename(m.from) === o.name));
  if (mappings.length > 1 || media.length > 1 || others.length || (unreadable && media.length + unreadable > 1)) {
    refuseOthers('repointMedia', others.length ? others : media, unreadable,
      'it only supports a project with a single media file, because it rewrites the identity of every clip.');
  }
}

/**
 * Relink one or more media files to new paths across a .drp, offline.
 *
 * @param {Buffer|string} drpInput
 * @param {object} opts
 * @param {Array<{from:string,to:string}>} [opts.mappings] - absolute path remaps.
 * @param {string} [opts.from] - single remap source (with opts.to).
 * @param {string} [opts.to]   - single remap destination.
 * @returns {Promise<{buffer:Buffer, relinked:Array<{from:string,to:string,blobsEdited:number,textRefs:number}>}>}
 */
async function relinkMedia(drpInput, opts = {}) {
  const mappings = opts.mappings || (opts.from && opts.to ? [{ from: opts.from, to: opts.to }] : []);
  if (mappings.length === 0) throw new TypeError('relinkMedia: provide { from, to } or { mappings: [...] }');
  for (const m of mappings) {
    if (!nodePath.isAbsolute(m.from) || !nodePath.isAbsolute(m.to)) {
      throw new Error(`relinkMedia: paths must be absolute (got ${m.from} -> ${m.to})`);
    }
  }

  const buf = Buffer.isBuffer(drpInput) ? drpInput : await fs.promises.readFile(drpInput);
  const zip = await JSZip.loadAsync(buf);

  await assertRelinkTouchesOnlyNamed(zip, mappings);

  const report = mappings.map((m) => ({ from: m.from, to: m.to, blobsEdited: 0, textRefs: 0 }));

  const names = Object.keys(zip.files).filter((n) => !zip.files[n].dir && n.endsWith('.xml'));
  for (const name of names) {
    let xml = await zip.file(name).async('string');
    let dirty = false;

    mappings.forEach((m, mi) => {
      const fromDir = nodePath.dirname(m.from);
      const fromName = nodePath.basename(m.from);
      const toDir = nodePath.dirname(m.to);
      const toName = nodePath.basename(m.to);

      // 1) plain-text <MediaFilePath> (timeline clips) and <Name> (media pool).
      const beforeText = xml;
      xml = xml.split(`<MediaFilePath>${m.from}</MediaFilePath>`).join(`<MediaFilePath>${m.to}</MediaFilePath>`);
      xml = xml.split(`<Name>${fromName}</Name>`).join(`<Name>${toName}</Name>`);
      if (xml !== beforeText) { dirty = true; report[mi].textRefs += 1; }

      // 2) binary media blobs (hex between > and <).
      const fromDirB = Buffer.from(fromDir, 'utf8');
      const fromNameB = Buffer.from(fromName, 'utf8');
      const toDirB = Buffer.from(toDir, 'utf8');
      const toNameB = Buffer.from(toName, 'utf8');
      xml = xml.replace(/>([0-9a-fA-F]{40,})</g, (whole, hex) => {
        const blob = Buffer.from(hex, 'hex');
        if (blob.indexOf(fromNameB) < 0 && blob.indexOf(fromDirB) < 0) return whole;
        const r = relinkBlob(blob, fromDirB, fromNameB, toDirB, toNameB);
        if (!r.changed) return whole;
        dirty = true;
        report[mi].blobsEdited += 1;
        return `>${r.blob.toString('hex')}<`;
      });
    });

    if (dirty) zip.file(name, xml);
  }

  const outBuf = await zip.generateAsync({ type: 'nodebuffer', compression: 'DEFLATE' });
  return { buffer: outBuf, relinked: report };
}

// In-place same-length value replacement inside a blob (no header bookkeeping needed).
function bufReplaceU32BE(buf, oldV, newV) {
  if (oldV == null || newV == null || oldV === newV) return buf;
  const o = Buffer.alloc(4); o.writeUInt32BE(oldV >>> 0, 0);
  const n = Buffer.alloc(4); n.writeUInt32BE(newV >>> 0, 0);
  const out = Buffer.from(buf);
  let i = 0; while ((i = out.indexOf(o, i)) >= 0) { n.copy(out, i); i += 4; }
  return out;
}
function bufReplaceDoubleLE(buf, oldV, newV) {
  if (oldV == null || newV == null || oldV === newV) return buf;
  const o = Buffer.alloc(8); o.writeDoubleLE(oldV, 0);
  const n = Buffer.alloc(8); n.writeDoubleLE(newV, 0);
  const out = Buffer.from(buf);
  let i = 0; while ((i = out.indexOf(o, i)) >= 0) { n.copy(out, i); i += 8; }
  return out;
}

// Patch resolution (Geometry blob: width/height u32be) + frame count & fps (Time blob: u32be + LE
// double) for the Media Pool entry whose <Name> matches `toName`. Verified mapping (Resolve 21):
// see resolve21-schema-reconciliation.md / design note P8.
function patchSpecBlobs(mpXml, toName, fromSpec, toSpec) {
  let patched = false;
  const out = mpXml.replace(/<Sm2MpVideoClip\b[\s\S]*?<\/Sm2MpVideoClip>/g, (entry) => {
    const nm = entry.match(/<Name>([^<]*)<\/Name>/);
    if (!nm || nm[1] !== toName) return entry;
    let e = entry;
    e = e.replace(/<Geometry>([0-9a-fA-F]+)<\/Geometry>/, (_m, hex) => {
      let b = Buffer.from(hex, 'hex');
      b = bufReplaceU32BE(b, fromSpec.width, toSpec.width);
      b = bufReplaceU32BE(b, fromSpec.height, toSpec.height);
      patched = true;
      return `<Geometry>${b.toString('hex')}</Geometry>`;
    });
    e = e.replace(/<Time>([0-9a-fA-F]+)<\/Time>/, (_m, hex) => {
      let b = Buffer.from(hex, 'hex');
      b = bufReplaceU32BE(b, fromSpec.frameCount, toSpec.frameCount);
      b = bufReplaceDoubleLE(b, fromSpec.fps, toSpec.fps);
      patched = true;
      return `<Time>${b.toString('hex')}</Time>`;
    });
    return e;
  });
  return { xml: out, patched };
}

/**
 * Relink media to a new file AND fix its cached specs (resolution / frame count / fps) so the clip
 * is correct for a differently-formatted file. Resolve doesn't reconform on import, so the cached
 * Media Pool metadata must match the target file — patched here by same-length value replacement.
 *
 * @param {Buffer|string} drpInput
 * @param {object} opts
 * @param {Array<{from:string,to:string,fromSpec:object,toSpec:object}>} [opts.mappings]
 *   fromSpec/toSpec: { width, height, frameCount, fps } — fromSpec = the entry's CURRENT specs
 *   (what to find), toSpec = the target file's specs (e.g. from ffprobe). Same codec family.
 * @param {string} [opts.from] @param {string} [opts.to] @param {object} [opts.fromSpec] @param {object} [opts.toSpec]
 * @param {boolean} [opts.ownTemplate] - internal: the input is our own one-clip template, so skip the single-file check.
 * @returns {Promise<{buffer:Buffer, relinked:Array, specPatched:Array<{to:string,patched:boolean}>}>}
 */

/**
 * Rewrite the media-identity <Clip> blobs in MpFolder.xml for a repoint.
 *
 * The blob is [u32BE version][u32BE len][0x81][compressed protobuf] where the
 * protobuf is FLAT: f1 dir, f2/f6 filename, f3 mtime string, f7 uuid,
 * f13 file size bytes, f14 media frame count. Resolve links media by THIS
 * identity in preference to the plain-text MediaFilePath — measured live
 * 2026-08-30: a template whose Clip blob still named its capture source made
 * ImportTimelineFromFile link that ORIGINAL file (a real client asset) while
 * every visible field said the new path, and the relinked render came out
 * black. relinkMedia's raw-bytes blob pass cannot see through the
 * compression, so this decompresses (zstd via optional fzstd, zlib, or raw
 * deflate), patches the fields, and re-emits as zlib — the decoder framing
 * accepts either codec.
 */
function repointClipBlobsInXml(xml, { toDir, toName, toSpec }) {
  let patched = 0;
  const out = xml.replace(/<Clip>([0-9a-f]{40,})<\/Clip>/g, (whole, hex) => {
    try {
      const raw = Buffer.from(hex, 'hex');
      if (raw.length < 10 || raw[8] !== 0x81) return whole;
      const payload = raw.subarray(9);
      let plain;
      if (payload[0] === 0x28 && payload[1] === 0xb5 && payload[2] === 0x2f && payload[3] === 0xfd) {
        if (!_fzstd) return whole;
        plain = Buffer.from(_fzstd.decompress(new Uint8Array(payload)));
      } else if (payload[0] === 0x78) {
        plain = _zlib.inflateSync(payload);
      } else {
        plain = _zlib.inflateRawSync(payload);
      }
      // Parse flat top-level protobuf fields.
      const fields = [];
      let o = 0;
      while (o < plain.length) {
        const start = o;
        let shift = 0; let tag = 0;
        for (;;) { const b = plain[o++]; tag |= (b & 0x7f) << shift; if (!(b & 0x80)) break; shift += 7; }
        const field = tag >>> 3; const wire = tag & 7;
        if (wire === 0) { for (;;) { const b = plain[o++]; if (!(b & 0x80)) break; } }
        else if (wire === 1) o += 8;
        else if (wire === 5) o += 4;
        else if (wire === 2) {
          let len = 0; shift = 0;
          for (;;) { const b = plain[o++]; len |= (b & 0x7f) << shift; if (!(b & 0x80)) break; shift += 7; }
          o += len;
        } else return whole; // unknown wire type: leave the blob alone
        fields.push({ field, wire, bytes: plain.subarray(start, o) });
      }
      const varint = (v) => {
        const bs = [];
        let r = v;
        while (r > 0x7f) { bs.push((r & 0x7f) | 0x80); r = Math.floor(r / 128); }
        bs.push(r & 0x7f);
        return Buffer.from(bs);
      };
      const strField = (field, str) => {
        const body = Buffer.from(str, 'utf8');
        return Buffer.concat([varint((field << 3) | 2), varint(body.length), body]);
      };
      const intField = (field, v) => Buffer.concat([varint(field << 3), varint(v)]);
      let stat = null;
      try { stat = _fs.statSync(`${toDir}/${toName}`); } catch (e) { /* offline authoring: file may not exist yet */ }
      const rebuilt = fields.map((f) => {
        if (f.field === 1) return strField(1, toDir);
        if (f.field === 2) return strField(2, toName);
        if (f.field === 6) return strField(6, toName);
        if (f.field === 7) return strField(7, _crypto.randomUUID());
        // f13 is the file's MTIME IN MICROSECONDS — verified by capturing the
        // same file natively (Resolve wrote 1788121973071908 for an
        // Aug-30-2026 mtime). Writing anything else here makes the render
        // engine refuse with "Full resolution media not found" while every
        // structural readback stays green. f14 is absent from native captures
        // of plain mp4 media; a stale template value is dropped.
        if (f.field === 13 && stat) return intField(13, Math.floor(stat.mtimeMs * 1000));
        if (f.field === 14) return Buffer.alloc(0);
        if (f.field === 3 && stat) {
          // ctime() layout, matching Resolve's own stamps: 'Sun Aug 17 15:01:38 2025'
          const d = stat.mtime;
          const days = ['Sun','Mon','Tue','Wed','Thu','Fri','Sat'];
          const months = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
          const pad = (n) => String(n).padStart(2, '0');
          const ctime = `${days[d.getDay()]} ${months[d.getMonth()]} ${String(d.getDate()).padStart(2, ' ')} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())} ${d.getFullYear()}`;
          return strField(3, ctime);
        }
        return f.bytes;
      });
      const fresh = Buffer.concat(rebuilt);
      const compressed = _zlib.deflateSync(fresh);
      const head = Buffer.alloc(9);
      head.writeUInt32BE(raw.readUInt32BE(0), 0);
      head.writeUInt32BE(1 + compressed.length, 4);
      head[8] = 0x81;
      patched += 1;
      return `<Clip>${Buffer.concat([head, compressed]).toString('hex')}</Clip>`;
    } catch (e) {
      return whole; // never corrupt a blob we cannot fully parse
    }
  });
  return { xml: out, patched };
}

async function repointMedia(drpInput, opts = {}) {
  const mappings = opts.mappings
    || (opts.from && opts.to ? [{ from: opts.from, to: opts.to, fromSpec: opts.fromSpec, toSpec: opts.toSpec }] : []);
  if (mappings.length === 0) throw new TypeError('repointMedia: provide { from, to, fromSpec, toSpec } or { mappings }');

  const input = Buffer.isBuffer(drpInput) ? drpInput : await fs.promises.readFile(drpInput);
  // Our bundled one-clip template names a different file in its identity than in its timeline.
  if (!opts.ownTemplate) await assertRepointHasOneMedia(await JSZip.loadAsync(input), mappings);

  // 1) relink the path (handles plain text + Clip-blob path with varint framing).
  const relinked = await relinkMedia(input, { mappings: mappings.map((m) => ({ from: m.from, to: m.to })) });

  // 2) patch the cached specs per entry.
  const zip = await JSZip.loadAsync(relinked.buffer);
  const mpPath = 'MediaPool/Master/MpFolder.xml';
  let mp = await zip.file(mpPath).async('string');
  const specPatched = [];
  for (const m of mappings) {
    if (!m.toSpec || !m.fromSpec) { specPatched.push({ to: m.to, patched: false }); continue; }
    const res = patchSpecBlobs(mp, nodePath.basename(m.to), m.fromSpec, m.toSpec);
    mp = res.xml;
    specPatched.push({ to: m.to, patched: res.patched });
  }
  // 3) rewrite the compressed media-identity Clip blobs — the field Resolve
  // actually links by (see repointClipBlobsInXml).
  let clipBlobsPatched = 0;
  for (const m of mappings) {
    const res = repointClipBlobsInXml(mp, {
      toDir: nodePath.dirname(m.to),
      toName: nodePath.basename(m.to),
      toSpec: m.toSpec,
    });
    mp = res.xml;
    clipBlobsPatched += res.patched;
  }
  zip.file(mpPath, mp);
  const buffer = await zip.generateAsync({ type: 'nodebuffer', compression: 'DEFLATE' });
  return { buffer, relinked: relinked.relinked, specPatched, clipBlobsPatched };
}

module.exports = { relinkMedia, repointMedia };
