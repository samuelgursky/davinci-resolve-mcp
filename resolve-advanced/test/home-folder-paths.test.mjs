/**
 * Templates and fixtures come from real exports, and an export records where its media and
 * caches were. Those paths sit in plain XML, in zip entries and in hex blobs that are zstd or
 * zlib compressed, so a text search of the repository does not find them. This test opens
 * every layer and allows only made-up home folders.
 */

import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import zlib from 'node:zlib';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';

const require = createRequire(import.meta.url);
const AdmZip = require('adm-zip');
const fzstd = require('fzstd');

const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..');
const ROOTS = ['resolve-advanced/vendor', 'resolve-advanced/assets', 'resolve-advanced/test/fixtures', 'docs/authoring', 'examples'];
const CODE = /\.(js|mjs|cjs|ts|py|md)$/i;
const ALLOWED_USERS = new Set(['example-user']);
const HOME = /(?:\/Users\/|\/home\/|\\Users\\|-Users-)([^\x00-\x1f"'<>/\\-]+(?:-user)?)/g;
const MAX_DEPTH = 6;

function tryInflate(buf) {
  try {
    return zlib.inflateSync(buf, { finishFlush: zlib.constants.Z_SYNC_FLUSH });
  } catch {
    return null;
  }
}

/**
 * The zstd frame at the start of buf, or null. fzstd refuses a frame with bytes after it, which
 * is how a blob holding more than one field stores it, so the frame is measured first.
 */
function zstdFrame(buf) {
  const flags = buf[4];
  const single = (flags >> 5) & 1;
  let at = 5 + (single ? 0 : 1) + [0, 1, 2, 4][flags & 3] + [single, 2, 4, 8][flags >> 6];
  for (let last = 0; !last; ) {
    if (at + 3 > buf.length) return null;
    const header = buf.readUIntLE(at, 3);
    last = header & 1;
    const type = (header >> 1) & 3;
    if (type === 3) return null;
    at += 3 + (type === 1 ? 1 : header >> 3);
  }
  at += flags & 4 ? 4 : 0;
  return at <= buf.length ? buf.subarray(0, at) : null;
}

function tryZstd(buf) {
  const frame = zstdFrame(buf);
  return frame && Buffer.from(fzstd.decompress(frame));
}

/** Every readable layer of a file: the bytes, zip entries, hex blobs, compressed payloads. */
function* layers(buf, trail, depth = 0) {
  yield [trail, buf];
  if (depth >= MAX_DEPTH) return;
  if (buf.length > 4 && buf.readUInt32BE(0) === 0x504b0304) {
    for (const e of new AdmZip(buf).getEntries()) {
      if (!e.isDirectory) yield* layers(e.getData(), `${trail}!${e.entryName}`, depth + 1);
    }
    return;
  }
  for (const m of buf.toString('latin1').matchAll(/[0-9a-fA-F]{24,}/g)) {
    yield* layers(Buffer.from(m[0], 'hex'), `${trail}@hex${m.index}`, depth + 1);
  }
  for (let i = 0; i + 4 < buf.length; i += 1) {
    const plain =
      buf[i] === 0x78 && (buf[i] * 256 + buf[i + 1]) % 31 === 0 ? tryInflate(buf.subarray(i))
      : buf.readUInt32BE(i) === 0x28b52ffd ? tryZstd(buf.subarray(i))
      : null;
    if (plain && plain.length > 8) yield* layers(plain, `${trail}@${i}`, depth + 1);
  }
}

function homeUsers(buf, trail = '') {
  const found = [];
  for (const [where, bytes] of layers(buf, trail)) {
    const text = bytes.toString('latin1');
    // Dropping the zero bytes reads UTF-16 of either byte order.
    for (const reading of new Set([text, text.replace(/\0/g, '')])) {
      for (const m of reading.matchAll(HOME)) if (!ALLOWED_USERS.has(m[1])) found.push([where, m[1]]);
    }
  }
  return found;
}

function* files(dir) {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      if (entry.name !== 'node_modules') yield* files(full);
    } else if (!CODE.test(entry.name)) yield full;
  }
}

test('no shipped template or fixture records a real home folder', () => {
  const offenders = new Set();
  let archives = 0;
  for (const root of ROOTS) {
    const dir = path.join(REPO, root);
    if (!fs.existsSync(dir)) continue;
    for (const file of files(dir)) {
      if (/\.(drp|drt)$/.test(file)) archives += 1;
      // The account name itself is left out of the failure message.
      for (const [where] of homeUsers(fs.readFileSync(file), path.relative(REPO, file))) offenders.add(where);
    }
  }
  assert.ok(archives >= 5, 'the scan must reach the project archives');
  assert.deepEqual([...offenders], []);
});

test('the scan sees through zip, hex, compression and UTF-16', () => {
  const secret = Buffer.from('/Users/planted/Movies/a.mov');
  const utf16 = Buffer.from('/Users/planted/Movies', 'utf16le').swap16();
  const blob = (payload) => `<Clip>${Buffer.concat([Buffer.alloc(9, 1), payload]).toString('hex')}</Clip>`;
  // A raw (stored) zstd block, so the test needs no compressor.
  const zstd = Buffer.concat([Buffer.from([0x28, 0xb5, 0x2f, 0xfd, 0x20, secret.length, (secret.length << 3) | 1, 0, 0]), secret]);
  const zip = new AdmZip();
  zip.addFile('inner/a.xml', Buffer.from(blob(zlib.deflateSync(utf16))));
  const followed = Buffer.concat([zstd, Buffer.from('another field')]);
  for (const planted of [secret, utf16, ...[zlib.deflateSync(secret), zstd, followed].map((p) => Buffer.from(blob(p))), zip.toBuffer()]) {
    assert.ok(homeUsers(planted).some(([, user]) => user === 'planted'));
  }
  assert.deepEqual(homeUsers(Buffer.from('/Users/example-user/Movies /Media/sample.mp4')), []);
});

test('media records name the same neutral file as the timeline that uses them', () => {
  const dir = path.join(REPO, 'resolve-advanced/vendor/drp-format');
  for (const name of ['templates/media-clip-h264.drp', '__tests__/fixtures/p0-3-session30-empty-effectfilters.drp']) {
    const zip = new AdmZip(path.join(dir, name));
    const xml = (match) => zip.getEntries().filter((e) => match.test(e.entryName) && !e.isDirectory).map((e) => e.getData().toString('utf8')).join('');
    const used = /<MediaFilePath>([^<]+)</.exec(xml(/^SeqContainer/))[1];
    const records = [...xml(/MpFolder\.xml$/).matchAll(/<Clip>([0-9a-f]+)<\/Clip>/g)].map((m) => tryZstd(Buffer.from(m[1], 'hex').subarray(9)));
    assert.equal(records.length, 2, 'one video and one audio record');
    for (const plain of records) {
      // Protobuf fields 1 (folder) and 2 (file name), each length-prefixed.
      const text = (at) => plain.subarray(at + 2, at + 2 + plain[at + 1]).toString('utf8');
      assert.equal(path.posix.join(text(0), text(2 + plain[1])), used);
    }
  }
});
