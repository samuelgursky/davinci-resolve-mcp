/**
 * relink-media — repoint a Resolve project's media to new file paths, OFFLINE
 * (without Resolve running).
 *
 * Finding (verified live, Resolve 21): Resolve links media by the path stored INSIDE
 * the Media Pool's binary `BtVideoInfo`/`BtAudioInfo` "Clip" blobs, NOT by the timeline
 * clip's plain-text <MediaFilePath>. Editing only the plain text leaves the clip pointing
 * at the old file. And Resolve does NOT re-conform metadata on import — it keeps the
 * blob's cached resolution/duration/fps.
 *
 * Identity record ("Clip" blob): `[u32BE version][u32BE length of the rest][body]`, where
 * the body is either a flat protobuf or `0x81` + that protobuf compressed (zstd or zlib).
 * Fields: f1 folder, f2 file name, f3 mtime string, f6 file name again, f7 uuid,
 * f13 mtime in microseconds, f14 frame count.
 *
 * Only the clips the caller names change. A clip is matched by the full path its identity
 * record holds, narrowed to one Media Pool item when `clipId` is given. Its record is decoded,
 * changed and re-encoded; the timeline clips that use it get the new <MediaFilePath>. After
 * the edit the result is read back and compared with the input: anything other than the
 * planned values differing fails the call. Anything that cannot be decoded with certainty
 * is refused, and nothing is returned to write.
 *
 * @module drp-format/relink-media
 */

const fs = require('node:fs');
const nodePath = require('node:path');
const { openArchive, readFileBounded } = require('../bounded-read');
let _fzstd = null;
try { _fzstd = require('fzstd'); } catch (e) { /* optional; zstd Clip blobs need it */ }
const _zlib = require('node:zlib');
const _crypto = require('node:crypto');
const { escapeXml } = require('./xml-builder');
const { decodeKeyedDict, encodeKeyedDict } = require('./keyed-dict');

// An identity record is a few hundred bytes; anything that inflates past this is not one.
const MAX_RECORD_BYTES = 1 << 20;

function unescapeXml(s) {
  return s.replace(/&(amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);/g, (whole, e) => {
    const named = { amp: '&', lt: '<', gt: '>', quot: '"', apos: "'" }[e];
    if (named) return named;
    const cp = e[1] === 'x' ? parseInt(e.slice(2), 16) : parseInt(e.slice(1), 10);
    return cp <= 0x10ffff ? String.fromCodePoint(cp) : whole;
  });
}

/** Folder and file name of a path in either separator style (a POSIX path splits on "/" only). */
function splitPath(p) {
  const i = p.startsWith('/') ? p.lastIndexOf('/') : Math.max(p.lastIndexOf('/'), p.lastIndexOf('\\'));
  if (i < 0) return { dir: '', name: p };
  const keepSep = i === 0 || p[i - 1] === ':';
  return { dir: p.slice(0, keepSep ? i + 1 : i), name: p.slice(i + 1) };
}
function joinPath(dir, name) {
  if (/[\\/]$/.test(dir)) return dir + name;
  return dir + (dir.includes('\\') && !dir.includes('/') ? '\\' : '/') + name;
}

function strictUtf8(buf) {
  const s = buf.toString('utf8');
  return Buffer.from(s, 'utf8').equals(buf) ? s : null;
}

/** Declared decompressed size of a zstd frame, or null when absent or uses a dictionary. */
function zstdContentSize(p) {
  if (p.length < 6) return null;
  const fhd = p[4];
  if (fhd & 0x08 || fhd & 0x03) return null;
  const single = (fhd >> 5) & 1;
  const flag = fhd >> 6;
  const at = 5 + (single ? 0 : 1);
  const n = flag ? (1 << flag) : single;
  if (!n || p.length < at + n) return null;
  let v = 0;
  for (let i = n - 1; i >= 0; i -= 1) v = v * 256 + p[at + i];
  return flag === 1 ? v + 256 : v;
}

function inflateBounded(payload) {
  if (payload.length >= 4 && payload.readUInt32BE(0) === 0x28b52ffd) {
    if (!_fzstd) return null;
    const size = zstdContentSize(payload);
    if (size == null || size > MAX_RECORD_BYTES) return null;
    // A caller-sized output buffer bounds the work: fzstd throws rather than grow it.
    const out = _fzstd.decompress(new Uint8Array(payload), new Uint8Array(size));
    return Buffer.from(out.buffer, out.byteOffset, out.length);
  }
  const opts = { maxOutputLength: MAX_RECORD_BYTES };
  return payload[0] === 0x78 ? _zlib.inflateSync(payload, opts) : _zlib.inflateRawSync(payload, opts);
}

function parseFields(plain) {
  const fields = [];
  let o = 0;
  const varint = () => {
    let v = 0;
    let scale = 1;
    for (let i = 0; i < 10; i += 1) {
      if (o >= plain.length) throw new Error('truncated');
      const b = plain[o++];
      v += (b & 0x7f) * scale;
      if (!(b & 0x80)) return v;
      scale *= 128;
    }
    throw new Error('varint too long');
  };
  while (o < plain.length) {
    const start = o;
    const tag = varint();
    const field = Math.floor(tag / 8);
    const wire = tag % 8;
    if (field < 1) throw new Error('field 0');
    let value = null;
    if (wire === 0) varint();
    else if (wire === 1 || wire === 5) {
      const n = wire === 1 ? 8 : 4;
      if (n > plain.length - o) throw new Error('truncated');
      o += n;
    } else if (wire === 2) {
      const len = varint();
      if (len > plain.length - o) throw new Error('length past end');
      value = plain.subarray(o, o + len);
      o += len;
    } else throw new Error(`wire type ${wire}`);
    fields.push({ field, wire, value, bytes: plain.subarray(start, o) });
  }
  return fields;
}

/** Decoded identity record, or null when it cannot be read with certainty. */
function decodeIdentity(hex) {
  try {
    if (hex.length % 2) return null;
    const raw = Buffer.from(hex, 'hex');
    if (raw.length < 9 || raw.readUInt32BE(4) !== raw.length - 8) return null;
    const compressed = raw[8] === 0x81;
    const plain = compressed ? inflateBounded(raw.subarray(9)) : raw.subarray(8);
    if (!plain) return null;
    const fields = parseFields(plain);
    const text = (n) => {
      const f = fields.filter((x) => x.field === n);
      return f.length === 1 && f[0].wire === 2 ? strictUtf8(f[0].value) : null;
    };
    const dir = text(1);
    const name = text(2);
    if (dir == null || !name) return null;
    return { version: raw.readUInt32BE(0), compressed, fields, dir, name, path: joinPath(dir, name) };
  } catch (e) {
    return null;
  }
}

const varintBytes = (v) => {
  const bs = [];
  let r = v;
  while (r > 0x7f) { bs.push((r % 128) | 0x80); r = Math.floor(r / 128); }
  bs.push(r);
  return Buffer.from(bs);
};
const strField = (field, s) => {
  const body = Buffer.from(s, 'utf8');
  return Buffer.concat([varintBytes(field * 8 + 2), varintBytes(body.length), body]);
};
const intField = (field, v) => Buffer.concat([varintBytes(field * 8), varintBytes(v)]);

// ctime() layout, matching Resolve's own stamps: 'Sun Aug 17 15:01:38 2025'
function ctimeString(d) {
  const days = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
  const months = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  const pad = (n) => String(n).padStart(2, '0');
  return `${days[d.getDay()]} ${months[d.getMonth()]} ${String(d.getDate()).padStart(2, ' ')} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())} ${d.getFullYear()}`;
}

// Fields a repoint may also rewrite: f3/f13 mtime, f7 uuid, f14 frame count.
const PATH_FIELDS = new Set([1, 2, 6]);
const FILE_FIELDS = new Set([1, 2, 3, 6, 7, 13, 14]);

/**
 * New identity hex pointing at `to`. A repoint (refreshFile) also takes the target's mtime when
 * it exists, a fresh uuid, and drops the stale frame count — measured live: f13 is the file's
 * mtime in microseconds, and anything else there makes the render engine refuse with "Full
 * resolution media not found" while every structural readback stays green.
 */
function retargetIdentity(id, to, refreshFile) {
  const { dir, name } = splitPath(to);
  let stat = null;
  if (refreshFile) {
    try { stat = fs.statSync(to); } catch (e) { /* offline authoring: file may not exist yet */ }
  }
  const out = [];
  for (const f of id.fields) {
    if (f.field === 1) out.push(strField(1, dir));
    else if (f.field === 2) out.push(strField(2, name));
    else if (f.field === 6 && f.wire === 2 && f.value.toString('utf8') === id.name) out.push(strField(6, name));
    else if (refreshFile && f.field === 7) out.push(strField(7, _crypto.randomUUID()));
    else if (refreshFile && f.field === 13 && stat) out.push(intField(13, Math.floor(stat.mtimeMs * 1000)));
    else if (refreshFile && f.field === 3 && stat) out.push(strField(3, ctimeString(stat.mtime)));
    else if (!(refreshFile && f.field === 14)) out.push(f.bytes);
  }
  const plain = Buffer.concat(out);
  // zstd is read but not written here; the framing accepts zlib after the 0x81 marker.
  const body = id.compressed ? Buffer.concat([Buffer.from([0x81]), _zlib.deflateSync(plain)]) : plain;
  const head = Buffer.alloc(8);
  head.writeUInt32BE(id.version, 0);
  head.writeUInt32BE(body.length, 4);
  return Buffer.concat([head, body]).toString('hex');
}

function refused(action, why) {
  return new Error(`${action} refused: ${why} Nothing was written. `
    + 'Relink these clips in Resolve instead (media_pool safe_relink, or Relink Selected Clips in the Media Pool).');
}

/** Media Pool items (innermost Sm2Mp* element) with their identity records and spec blobs. */
function scanPool(action, file, xml) {
  const stack = [];
  const items = [];
  const records = [];
  const re = /<(\/?)(Sm2Mp\w*)\b([^>]*)>|<(Clip|Name|UniqueMediaPoolItemId|Geometry|Time)>([^<]*)<\/\4>/g;
  for (const m of xml.matchAll(re)) {
    if (m[2]) {
      if (m[3].endsWith('/')) continue;
      if (m[1]) {
        if (!stack.length || stack[stack.length - 1].tag !== m[2]) throw refused(action, `the Media Pool in ${file} could not be read.`);
        stack.pop();
        continue;
      }
      const id = /\bDbId="([^"]*)"/.exec(m[3]);
      const item = { file, tag: m[2], dbId: id ? id[1] : null, uid: null, name: null, records: [], specs: [] };
      stack.push(item);
      items.push(item);
      continue;
    }
    const top = stack.length ? stack[stack.length - 1] : null;
    const tok = { file, start: m.index, end: m.index + m[0].length, tag: m[4], value: m[5], item: top };
    if (m[4] === 'Clip') {
      if (!m[5]) continue;
      tok.id = decodeIdentity(m[5]);
      records.push(tok);
      if (top) top.records.push(tok);
    } else if (!top) continue;
    else if (m[4] === 'Name') { if (!top.name) top.name = tok; }
    else if (m[4] === 'UniqueMediaPoolItemId') { if (top.uid == null) top.uid = m[5]; }
    else top.specs.push(tok);
  }
  if (stack.length) throw refused(action, `the Media Pool in ${file} could not be read.`);
  return { items, records };
}

/** Timeline clip elements (innermost Sm2Ti* element) with their media reference, name and paths. */
function scanTimelineRefs(file, xml) {
  const stack = [];
  const paths = [];
  const re = /<(\/?)(Sm2Ti\w*)\b([^>]*)>|<(MediaRef|MediaFilePath|Name)>([^<]*)<\/\4>/g;
  for (const m of xml.matchAll(re)) {
    if (m[2]) {
      if (m[3].endsWith('/')) continue;
      if (m[1]) { if (stack.length && stack[stack.length - 1].tag === m[2]) stack.pop(); continue; }
      stack.push({ tag: m[2], ref: null, name: null });
      continue;
    }
    const top = stack.length ? stack[stack.length - 1] : null;
    const tok = { file, start: m.index, end: m.index + m[0].length, value: m[5], el: top };
    if (m[4] === 'MediaFilePath') paths.push(tok);
    else if (!top) continue;
    else if (m[4] === 'MediaRef') { if (top.ref == null) top.ref = m[5]; }
    else if (!top.name) top.name = tok;
  }
  return paths;
}

function strictKeyedDict(action, hex, dbType) {
  let d = null;
  try { d = decodeKeyedDict(hex); } catch (e) { /* refused below */ }
  const ok = d && d.count === d.entries.length && encodeKeyedDict(d).toString('hex') === hex.toLowerCase()
    && (d.entries.find((e) => e.key === 'DbType') || {}).value === dbType;
  if (!ok) throw refused(action, `a ${dbType} record could not be read.`);
  return d;
}

const SPEC_KEYS = { BtGeometry: ['Resolution'], BtVideoTime: ['NumFrames', 'FrameRate'] };

/** Re-encoded Geometry/Time hex with the target spec, checking fromSpec against what is stored. */
function patchSpec(action, tok, m) {
  const dbType = tok.tag === 'Geometry' ? 'BtGeometry' : 'BtVideoTime';
  const d = strictKeyedDict(action, tok.value, dbType);
  const entry = (key, type, len) => {
    const e = d.entries.find((x) => x.key === key);
    if (!e || e.type !== type || (len && (e.value == null || e.value.length !== len * 2))) {
      throw refused(action, `the ${key} of ${m.from} could not be read.`);
    }
    return e;
  };
  const check = (k, stored, close) => {
    const want = m.fromSpec && m.fromSpec[k];
    if (want != null && !close(stored, want)) {
      throw refused(action, `fromSpec.${k} is ${want} but ${m.from} is stored with ${stored}.`);
    }
  };
  const exact = (a, b) => a === b;
  const spec = m.toSpec;
  if (dbType === 'BtGeometry') {
    if (spec.width == null && spec.height == null) return null;
    const e = entry('Resolution', 0x0c, 16);
    const b = Buffer.from(e.value, 'hex');
    check('width', b.readUInt32BE(4), exact);
    check('height', b.readUInt32BE(12), exact);
    if (spec.width != null) b.writeUInt32BE(spec.width >>> 0, 4);
    if (spec.height != null) b.writeUInt32BE(spec.height >>> 0, 12);
    e.value = b.toString('hex');
  } else {
    if (spec.frameCount == null && spec.fps == null) return null;
    if (spec.frameCount != null) {
      const e = entry('NumFrames', 0x02);
      check('frameCount', e.value, exact);
      e.value = spec.frameCount;
    }
    if (spec.fps != null) {
      const e = entry('FrameRate', 0x0c, 16);
      const b = Buffer.from(e.value, 'hex');
      check('fps', b.readDoubleLE(0), (a, w) => Math.abs(a - w) < 1e-6);
      b.writeDoubleLE(spec.fps, 0);
      e.value = b.toString('hex');
    }
  }
  return encodeKeyedDict(d).toString('hex');
}

/**
 * The result read back against the input: same entries, unplanned files byte-identical, and in
 * edited files only the planned values differ — each one checked by decoding it again.
 */
async function verifyOnlyPlanned(action, inZip, outBuf, plan) {
  const fail = (why) => { throw new Error(`${action} failed its read-back check: ${why} Nothing was written.`); };
  const outZip = await openArchive(outBuf);
  // Folder entries are not content (JSZip adds them on write), so only files are compared.
  const files = (z) => Object.keys(z.files).filter((n) => !z.files[n].dir).sort();
  const names = files(inZip);
  if (names.join('\n') !== files(outZip).join('\n')) fail('the archive entries changed.');
  const token = /<(Clip|MediaFilePath|Name|Geometry|Time)>([^<]*)<\/\1>/g;
  for (const name of names) {
    const before = await inZip.file(name).async('nodebuffer');
    const after = await outZip.file(name).async('nodebuffer');
    const checks = plan.get(name);
    if (!checks) {
      if (!before.equals(after)) fail(`${name} changed although nothing in it was named.`);
      continue;
    }
    const sb = before.toString('utf8');
    const sa = after.toString('utf8');
    const tb = [...sb.matchAll(token)];
    const ta = [...sa.matchAll(token)];
    const skeleton = (s) => s.replace(token, '<$1></$1>');
    if (tb.length !== ta.length || skeleton(sb) !== skeleton(sa)) fail(`${name} changed outside the named clips.`);
    tb.forEach((t, i) => {
      if (t[2] === ta[i][2]) return;
      const c = checks.get(t.index);
      if (!c || !c(ta[i][2])) fail(`${name}: a <${t[1]}> changed that was not named, or not as planned.`);
    });
  }
}

/**
 * Shared engine for relinkMedia and repointMedia.
 * @returns {Promise<{buffer:Buffer, relinked:Array, specPatched:Array, clipBlobsPatched:number}>}
 */
async function rewriteMedia(action, drpInput, mappings, { refreshFile, ownTemplate, patchSpecs }) {
  if (!Array.isArray(mappings) || mappings.length === 0) {
    throw new TypeError(`${action}: provide { from, to } or { mappings: [...] }`);
  }
  for (const m of mappings) {
    if (!m || typeof m.from !== 'string' || typeof m.to !== 'string' || !m.from || !splitPath(m.to).name) {
      throw new TypeError(`${action}: each mapping needs string from and to paths`);
    }
    if (m.clipId != null && typeof m.clipId !== 'string') throw new TypeError(`${action}: clipId must be a string`);
  }

  const input = Buffer.isBuffer(drpInput) ? drpInput : await readFileBounded(drpInput);
  const zip = await openArchive(input);
  const xmlNames = Object.keys(zip.files).filter((n) => !zip.files[n].dir && n.endsWith('.xml'));
  const texts = new Map();
  for (const n of xmlNames) texts.set(n, await zip.file(n).async('string'));

  // 1) The Media Pool: every identity record must decode.
  const items = [];
  const records = [];
  for (const n of xmlNames) {
    if (!/(^|\/)MpFolder\.xml$/.test(n)) continue;
    const s = scanPool(action, n, texts.get(n));
    items.push(...s.items);
    records.push(...s.records);
  }
  const unreadable = records.filter((r) => !r.id).length;
  if (unreadable) {
    throw refused(action, `${unreadable} media entr${unreadable === 1 ? 'y' : 'ies'} could not be read, so it cannot be told which clips a mapping names.`);
  }

  // 2) Match each mapping to identity records.
  const report = mappings.map((m) => ({
    from: m.from, to: m.to, ...(m.clipId ? { clipId: m.clipId } : {}), blobsEdited: 0, textRefs: 0, clips: [],
  }));
  const matchedItems = mappings.map(() => new Set());
  mappings.forEach((m, mi) => {
    let hits;
    if (ownTemplate) {
      const withMedia = items.filter((it) => it.records.length);
      if (withMedia.length !== 1) throw refused(action, 'the template must hold exactly one media clip.');
      hits = withMedia[0].records;
    } else if (m.clipId) {
      const owners = items.filter((it) => it.records.length && (it.dbId === m.clipId || it.uid === m.clipId));
      if (!owners.length) throw refused(action, `no media clip with id ${m.clipId} is in the project.`);
      hits = owners.flatMap((it) => it.records).filter((r) => r.id.path === m.from);
      if (!hits.length) throw refused(action, `clip ${m.clipId} does not use ${m.from}.`);
    } else {
      hits = records.filter((r) => r.id.path === m.from);
    }
    for (const r of hits) {
      if (r.mapping != null) throw refused(action, `more than one mapping names ${r.id.path}.`);
      r.mapping = mi;
      if (r.item) matchedItems[mi].add(r.item);
    }
  });

  // 3) Plan the edits: { file -> [{start, end, text}] } plus a read-back check per edit.
  const edits = new Map();
  const plan = new Map();
  const edit = (file, start, end, text, check) => {
    if (!edits.has(file)) { edits.set(file, []); plan.set(file, new Map()); }
    edits.get(file).push({ start, end, text });
    plan.get(file).set(start, check);
  };
  const keep = refreshFile ? FILE_FIELDS : PATH_FIELDS;
  for (const r of records) {
    if (r.mapping == null) continue;
    const m = mappings[r.mapping];
    const hex = retargetIdentity(r.id, m.to, refreshFile);
    const unchanged = r.id.fields.filter((f) => !keep.has(f.field)).map((f) => f.bytes.toString('hex')).join();
    edit(r.file, r.start, r.end, `<Clip>${hex}</Clip>`, (v) => {
      const id = decodeIdentity(v);
      return Boolean(id) && id.path === joinPath(splitPath(m.to).dir, splitPath(m.to).name)
        && id.fields.filter((f) => !keep.has(f.field)).map((f) => f.bytes.toString('hex')).join() === unchanged;
    });
    report[r.mapping].blobsEdited += 1;
  }
  const knownItems = new Set(items.filter((it) => it.records.length && it.dbId).map((it) => it.dbId));
  const specPatched = mappings.map((m) => ({ to: m.to, patched: false }));
  mappings.forEach((m, mi) => {
    const fromName = splitPath(m.from).name;
    const toName = splitPath(m.to).name;
    for (const it of matchedItems[mi]) {
      if (it.dbId) report[mi].clips.push(it.dbId);
      if (it.name && fromName !== toName && unescapeXml(it.name.value) === fromName) {
        edit(it.file, it.name.start, it.name.end, `<Name>${escapeXml(toName)}</Name>`, (v) => unescapeXml(v) === toName);
      }
      if (!patchSpecs || !m.toSpec) continue;
      for (const tok of it.specs) {
        const hex = patchSpec(action, tok, m);
        if (hex == null) continue;
        const dbType = tok.tag === 'Geometry' ? 'BtGeometry' : 'BtVideoTime';
        edit(tok.file, tok.start, tok.end, `<${tok.tag}>${hex}</${tok.tag}>`, (v) => {
          const a = strictKeyedDict(action, v, dbType);
          const b = strictKeyedDict(action, tok.value, dbType);
          return a.entries.length === b.entries.length && a.entries.every((e, i) => e.key === b.entries[i].key
            && (SPEC_KEYS[dbType].includes(e.key) || encodeKeyedDict({ entries: [e] }).equals(encodeKeyedDict({ entries: [b.entries[i]] }))))
            && v === hex;
        });
        specPatched[mi].patched = true;
      }
    }
  });

  // Timeline clips: the <MediaFilePath> of clips whose pool item was matched (or, for a path
  // mapping, of clips with no known pool item), and their name when it was the file name.
  for (const n of xmlNames) {
    for (const tok of scanTimelineRefs(n, texts.get(n))) {
      const value = unescapeXml(tok.value);
      const ref = tok.el && tok.el.ref;
      const takers = [];
      mappings.forEach((m, mi) => {
        if (m.from !== value) return;
        const ok = ref && knownItems.has(ref)
          ? [...matchedItems[mi]].some((it) => it.dbId === ref)
          : !m.clipId;
        if (ok) takers.push(mi);
      });
      if (!takers.length) continue;
      if (takers.length > 1) throw refused(action, `more than one mapping names ${value}.`);
      const mi = takers[0];
      const m = mappings[mi];
      edit(n, tok.start, tok.end, `<MediaFilePath>${escapeXml(m.to)}</MediaFilePath>`, (v) => unescapeXml(v) === m.to);
      report[mi].textRefs += 1;
      const nameTok = tok.el && tok.el.name;
      const fromName = splitPath(m.from).name;
      const toName = splitPath(m.to).name;
      if (nameTok && fromName !== toName && unescapeXml(nameTok.value) === fromName
        && !plan.get(n).has(nameTok.start)) {
        edit(n, nameTok.start, nameTok.end, `<Name>${escapeXml(toName)}</Name>`, (v) => unescapeXml(v) === toName);
      }
    }
  }

  // 4) Apply, then read back.
  for (const [file, list] of edits) {
    const before = texts.get(file);
    if (!Buffer.from(before, 'utf8').equals(await zip.file(file).async('nodebuffer'))) {
      throw refused(action, `${file} is not valid UTF-8 text.`);
    }
    let out = before;
    for (const e of list.sort((a, b) => b.start - a.start)) out = out.slice(0, e.start) + e.text + out.slice(e.end);
    zip.file(file, out);
  }
  const buffer = await zip.generateAsync({ type: 'nodebuffer', compression: 'DEFLATE' });
  await verifyOnlyPlanned(action, await openArchive(input), buffer, plan);
  const clipBlobsPatched = report.reduce((s, r) => s + r.blobsEdited, 0);
  return { buffer, relinked: report, specPatched, clipBlobsPatched };
}

/**
 * Relink media files to new paths across a .drp, offline. Changes only the clips whose stored
 * path equals `from` (and, with `clipId`, only that Media Pool item: its DbId or
 * UniqueMediaPoolItemId). Keeps the cached specs: for moved or renamed files.
 *
 * @param {Buffer|string} drpInput
 * @param {object} opts
 * @param {Array<{from:string,to:string,clipId?:string}>} [opts.mappings] - absolute path remaps.
 * @param {string} [opts.from] - single remap source (with opts.to).
 * @param {string} [opts.to]   - single remap destination.
 * @returns {Promise<{buffer:Buffer, relinked:Array<{from:string,to:string,blobsEdited:number,textRefs:number,clips:string[]}>, clipBlobsPatched:number}>}
 */
async function relinkMedia(drpInput, opts = {}) {
  const mappings = opts.mappings || (opts.from && opts.to ? [{ from: opts.from, to: opts.to }] : []);
  if (mappings.length === 0) throw new TypeError('relinkMedia: provide { from, to } or { mappings: [...] }');
  for (const m of mappings) {
    if (!nodePath.isAbsolute(m.from) || !nodePath.isAbsolute(m.to)) {
      throw new Error(`relinkMedia: paths must be absolute (got ${m.from} -> ${m.to})`);
    }
  }
  const res = await rewriteMedia('relinkMedia', drpInput, mappings, { refreshFile: false });
  return { buffer: res.buffer, relinked: res.relinked, clipBlobsPatched: res.clipBlobsPatched };
}

/**
 * Relink media to a new file AND fix its cached specs (resolution / frame count / fps) so the clip
 * is correct for a differently-formatted file. Resolve doesn't reconform on import, so the cached
 * Media Pool metadata must match the target file. Same matching rules as relinkMedia.
 *
 * @param {Buffer|string} drpInput
 * @param {object} opts
 * @param {Array<{from:string,to:string,clipId?:string,fromSpec?:object,toSpec?:object}>} [opts.mappings]
 *   toSpec: { width, height, frameCount, fps } — the target file's specs (e.g. from ffprobe); only
 *   the keys given are written. fromSpec (optional): what the clip holds now; a mismatch is refused.
 * @param {string} [opts.from] @param {string} [opts.to] @param {object} [opts.fromSpec] @param {object} [opts.toSpec]
 * @param {boolean} [opts.ownTemplate] - internal: the input is our own one-clip template whose
 *   identity names a different file than its timeline, so its one media clip is matched whatever it holds.
 * @returns {Promise<{buffer:Buffer, relinked:Array, specPatched:Array<{to:string,patched:boolean}>, clipBlobsPatched:number}>}
 */
async function repointMedia(drpInput, opts = {}) {
  const mappings = opts.mappings
    || (opts.from && opts.to ? [{ from: opts.from, to: opts.to, fromSpec: opts.fromSpec, toSpec: opts.toSpec }] : []);
  if (mappings.length === 0) throw new TypeError('repointMedia: provide { from, to, fromSpec, toSpec } or { mappings }');
  if (opts.ownTemplate && mappings.length !== 1) throw new TypeError('repointMedia: a template takes one mapping');
  return rewriteMedia('repointMedia', drpInput, mappings, {
    refreshFile: true, ownTemplate: Boolean(opts.ownTemplate), patchSpecs: true,
  });
}

module.exports = { relinkMedia, repointMedia };
