/**
 * Caller paths reach ffmpeg and ffprobe only as local files.
 *
 * `-i` takes URLs, `concat:`, `data:`, `pipe:` and devices as readily as file
 * names, and a playlist file can name any of those in turn. These tests pin
 * the shared check in vendor/local-media.js, drive every function that decodes
 * a caller path, and fail when a new call skips the check.
 *
 * ffmpeg only runs against tiny files generated here; those cases skip when it
 * is not on PATH. The refusals are tested without it.
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';

import { extractFrames, probeStream } from '../server/extract-frames.mjs';
import { probeMedia } from '../server/ffprobe-media.mjs';
import { deliverableQc, loudnessQc } from '../server/deliverable-qc.mjs';
import { mediaInventory } from '../server/media-inventory.mjs';
import { makeSamplers } from '../server/qc-sampler.mjs';
import { hasFfmpeg, hasFfprobe, hasSharp } from '../server/capabilities.mjs';

const require = createRequire(import.meta.url);
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const split = require('../vendor/audio/split.js');
const trim = require('../vendor/audio/trim.js');
const converter = require('../vendor/audio/format-converter.js');
const mediaOps = require('../vendor/conform-qc/packaging/media-ops.js');
const analysis = require('../vendor/conform-qc/repair/media-analysis.js');

const FF = hasFfmpeg() && hasFfprobe();
const WIN = process.platform === 'win32';
const DIR = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'local-media-')));
test.after(() => fs.rmSync(DIR, { recursive: true, force: true }));

const write = (name, data = Buffer.from([0, 1, 2, 3])) => {
  const p = path.join(DIR, name);
  fs.writeFileSync(p, data);
  return p;
};

const NOT_FILES = ['http://127.0.0.1:9/a.mov', 'concat:/etc/hosts|/etc/passwd', 'data:audio/wav;base64,AAAA', 'file:///etc/hosts', 'pipe:0', '-f', '-report'];
const PLAYLISTS = {
  'a.mov': '#EXTM3U\n#EXTINF:1,\nhttp://127.0.0.1:9/a.ts\n',
  'b.wav': "ffconcat version 1.0\nfile '/etc/hosts'\n",
  'c.mp4': "<?xml version='1.0'?>\n<MPD profiles='urn:mpeg:dash:profile:full:2011'></MPD>\n",
  'd.mxf': 'v=0\r\nc=IN IP4 127.0.0.1\r\nm=audio 5004 RTP/AVP 0\r\n',
  'e.mxf': "<CompositionPlaylist xmlns='x'></CompositionPlaylist>",
  'f.mp3': Buffer.concat([Buffer.from('ID3\x04\0\0\0\0\0\x20', 'latin1'), Buffer.alloc(32), Buffer.from('#EXTM3U\na.ts\n')]),
  'g.avs': 'Version()\n',
};

/** Every function that decodes a caller path, as [name, thunk]. */
const out = (name) => path.join(DIR, 'out', name);
const drive = (p) => [
  ['extract-frames.probeStream', () => probeStream(p)],
  ['deliverable-qc.loudnessQc', () => loudnessQc(p)],
  ['audio.split', () => split.split(p, out('split'), { mode: 'interval', interval: 1 })],
  ['audio.split.detectSilencePoints', () => split.detectSilencePoints(p)],
  ['audio.trim', () => trim.trim(p, out('trim.wav'), { startTime: 0, duration: 0.2 })],
  ['audio.trim.detectPops', () => trim.detectPops(p)],
  ['audio.probeAudio', () => converter.probeAudio(p)],
  ['audio.convert', () => converter.convert(p, out('convert.wav'))],
  ['media-ops.consolidateClip', () => mediaOps.consolidateClip(p, { usedIn: 0, usedOut: 4, outPath: out('c.mov') })],
  ['media-ops.probeFrameCount', () => mediaOps.probeFrameCount(p)],
  ['media-ops.extractFrame', () => mediaOps.extractFrame(p, 0, out('f.png'))],
  ...(hasSharp()
    ? [
        ['local sampler', () => new (require('../vendor/conform-qc/adapters/local-ffmpeg-sampler.js').LocalFfmpegFrameSampler)().sample(p, 0, { width: 8, height: 8 })],
        ['render node sampler', () => new (require('../vendor/conform-qc/adapters/rendernode-ffmpeg-sampler.js').RenderNodeFrameSampler)().sample(p, 0, { width: 8, height: 8 })],
      ]
    : []),
];

const REFUSED = /^(MEDIA_INPUT_REFUSED|MEDIA_FILE_UNUSABLE|OPTION_LIKE_PATH_REFUSED)$/;
const outcome = async (fn) => {
  try {
    return { value: await fn() };
  } catch (error) {
    return { error };
  }
};

test('every decoder refuses a URL, a protocol, an option, a device and a missing file', async () => {
  for (const p of [...NOT_FILES, '', os.devNull, DIR, path.join(DIR, 'gone.mov')]) {
    for (const [name, fn] of drive(p)) {
      const { error } = await outcome(fn);
      assert.match(String(error?.code), REFUSED, `${name} on ${JSON.stringify(p)}: ${error?.message}`);
    }
  }
});

test('every decoder refuses a file that points at other files', async () => {
  for (const [file, data] of Object.entries(PLAYLISTS)) {
    const p = write(file, data);
    for (const [name, fn] of drive(p)) {
      const { error } = await outcome(fn);
      assert.equal(error?.code, 'MEDIA_FILE_UNUSABLE', `${name} on ${file}: ${error?.message}`);
    }
  }
});

test('a refused split leaves no output folder behind', async () => {
  await outcome(() => split.split('http://127.0.0.1:9/a.wav', out('never'), { mode: 'interval', interval: 1 }));
  assert.equal(fs.existsSync(out('never')), false);
});

test('probeMedia names a URL as the problem, and keeps null for a file it cannot use', { skip: !FF }, () => {
  for (const p of NOT_FILES) assert.throws(() => probeMedia(p), (e) => REFUSED.test(e.code), p);
  assert.equal(probeMedia(path.join(DIR, 'gone.mov')), null);
  assert.equal(probeMedia(write('list.mov', PLAYLISTS['a.mov'])), null);
  assert.throws(() => deliverableQc('http://127.0.0.1:9/a.mov'), /not a local file/);
});

test('one refused path does not end a media inventory', { skip: !FF }, () => {
  const r = mediaInventory(['http://127.0.0.1:9/a.mov', path.join(DIR, 'gone.mov')]);
  assert.equal(r.skipped.length, 2);
  assert.match(r.skipped[0].reason, /not a local file/);
});

test('the media list analyzer reports a refusal per file', () => {
  const rows = analysis.analyzeMediaList(['http://127.0.0.1:9/a.mov', '-report']);
  for (const row of rows) {
    assert.equal(row.ok, false);
    assert.match(row.error, /refused/);
  }
});

const SAMPLER = { seqW: 64, seqH: 48, hrW: 64, hrH: 48, decodeW: 32, decodeH: 24, fps: 10 };
test('conform QC refuses a URL as the reference and skips one as a source', { skip: !hasSharp() }, async () => {
  const s = makeSamplers({ ...SAMPLER, referenceMovie: 'http://127.0.0.1:9/ref.mov' });
  await assert.rejects(() => s.sampleReference({ record_start: 0 }), (e) => e.code === 'MEDIA_INPUT_REFUSED' && /referenceMovie/.test(e.message));
  assert.equal(await s.sampleConform({ source_path: 'http://127.0.0.1:9/src.mov', oracle_source_frame: 0 }), null);
});

// ── the helper ──────────────────────────────────────────────────────────────

test('a legal file name with a colon or a leading dash passes as an absolute path', { skip: WIN }, () => {
  const { localMediaInput, ffmpegInput } = require('../vendor/local-media.js');
  for (const name of ['a b.mov', 'reel:1.mov', 'http:x.mov', 'concat:a|b.mov', '-f', '-report.mov', '100%.mov']) {
    const p = write(name);
    assert.equal(localMediaInput(p), p);
    assert.deepEqual(ffmpegInput(p), ['-protocol_whitelist', 'file', '-i', p]);
  }
  const link = path.join(DIR, 'link.mov');
  fs.symlinkSync(path.join(DIR, 'a b.mov'), link);
  assert.equal(localMediaInput(link), link);
  const device = path.join(DIR, 'device.mov');
  fs.symlinkSync(os.devNull, device);
  assert.throws(() => localMediaInput(device), /not a regular file/);
});

test('a relative path is made absolute', () => {
  const { localMediaInput } = require('../vendor/local-media.js');
  const here = process.cwd();
  write('rel.mov');
  try {
    process.chdir(DIR);
    assert.equal(localMediaInput('rel.mov'), path.join(process.cwd(), 'rel.mov'));
  } finally {
    process.chdir(here);
  }
});

test('control: playlist text inside real media, and an empty file, are not playlists', () => {
  const { localMediaInput } = require('../vendor/local-media.js');
  localMediaInput(write('real.mov', '\0\0\0\x14ftypqt  #EXTM3U\n<MPD c=IN IP4'));
  localMediaInput(write('empty.mov', ''));
});

// ── with a real ffmpeg ──────────────────────────────────────────────────────

const make = (name, ...args) => {
  const p = path.join(DIR, name);
  const r = spawnSync('ffmpeg', ['-nostdin', '-v', 'error', '-y', ...args, path.join(DIR, 'plain.mov')], { encoding: 'utf8' });
  assert.equal(r.status, 0, r.stderr);
  fs.renameSync(path.join(DIR, 'plain.mov'), p);
  return p;
};
const clip = (name) =>
  make(name, '-f', 'lavfi', '-i', 'testsrc2=s=64x48:r=10', '-f', 'lavfi', '-i', 'sine=r=48000', '-t', '1', '-c:v', 'mjpeg', '-c:a', 'pcm_s24le');

test('no decoder fetches a URL, and the protocol list holds if a playlist gets past the check', { skip: !FF }, async () => {
  // A separate process: the decoders under test block this one's event loop.
  const hits = path.join(DIR, 'hits.txt');
  fs.writeFileSync(hits, '');
  const { spawn } = await import('node:child_process');
  const server = spawn(process.execPath, ['-e', `
    const s = require('http').createServer((q, r) => { require('fs').appendFileSync(${JSON.stringify(hits)}, q.url + '\\n'); r.statusCode = 404; r.end(); });
    s.listen(0, '127.0.0.1', () => console.log(s.address().port));`], { stdio: ['ignore', 'pipe', 'inherit'] });
  try {
    const port = await new Promise((resolve) => server.stdout.once('data', (d) => resolve(String(d).trim())));
    await new Promise((resolve, reject) => http.get(`http://127.0.0.1:${port}/control`, (r) => r.resume().on('end', resolve)).on('error', reject));
    assert.equal(fs.readFileSync(hits, 'utf8'), '/control\n', 'the listener must record a fetch');
    for (const [, fn] of [...drive(`http://127.0.0.1:${port}/a.mov`), ['probeMedia', () => probeMedia(`http://127.0.0.1:${port}/a.mov`)]]) await outcome(fn);
    assert.equal(fs.readFileSync(hits, 'utf8'), '/control\n');

    const list = write('seg.m3u8', `#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\nhttp://127.0.0.1:${port}/seg.ts\n#EXT-X-ENDLIST\n`);
    const { ffmpegInput } = require('../vendor/local-media.js');
    const args = ffmpegInput(write('ok.mov')).slice(0, -1);
    const r = spawnSync('ffmpeg', ['-nostdin', '-v', 'error', ...args, list, '-f', 'null', '-'], { encoding: 'utf8', timeout: 30000 });
    assert.notEqual(r.status, 0);
    assert.equal(fs.readFileSync(hits, 'utf8'), '/control\n');
  } finally {
    server.kill();
  }
});

test('control: every decoder still reads a local file, odd names included', { skip: !FF }, async () => {
  fs.mkdirSync(path.join(DIR, 'out'), { recursive: true });
  for (const name of ['take 1 (final).mov', '100%03d.mov', ...(WIN ? [] : ['reel:1.mov', '-f.mov'])]) {
    const p = clip(name);
    for (const [fn, call] of drive(p)) {
      const { error } = await outcome(call);
      assert.equal(error, undefined, `${fn} on ${name}: ${error?.message}`);
    }
    assert.equal(probeMedia(p).video.width, 64);
  }
});

test('control: a still whose name looks like a frame pattern is that one file', { skip: !FF }, () => {
  const r = spawnSync('ffmpeg', ['-nostdin', '-v', 'error', '-f', 'lavfi', '-i', 'color=red:s=32x32', '-frames:v', '1', '-f', 'image2pipe', '-c:v', 'png', 'pipe:1']);
  assert.equal(probeMedia(write('shot%03d.png', r.stdout)).video.width, 32);
});

test('extract_frames does not write through a link left at the output name', { skip: !FF || WIN }, async () => {
  const src = clip('frames.mov');
  const outDir = path.join(DIR, 'frames');
  fs.mkdirSync(outDir);
  const victim = write('victim.txt', 'keep me');
  fs.symlinkSync(victim, path.join(outDir, 'a.png'));
  const r = await extractFrames([{ id: 'a', source: src, at: 0 }, { id: 'b', source: src, at: 0 }], { outDir, displayReferred: true });
  assert.equal(fs.readFileSync(victim, 'utf8'), 'keep me');
  assert.match(r.skipped.find((s) => s.id === 'a').reason, /symbolic link/);
  assert.ok(r.frames.b, 'control: an ordinary output name is written');
});

// ── guard ───────────────────────────────────────────────────────────────────

const PROBE_FLAG = /'-(show_streams|show_format|show_entries|show_frames|show_packets)'/;
/** Why this source bypasses the check, one line per offence. */
function offences(source) {
  const found = [];
  source.split('\n').forEach((line, i) => {
    if (/['"]-i['"]/.test(line)) found.push(`${i + 1}: '-i' without ffmpegInput()`);
  });
  const probes = (source.match(new RegExp(PROBE_FLAG, 'g')) || []).length;
  if (probes && !/ffprobeInput\(/.test(source)) found.push('ffprobe without ffprobeInput()');
  // Each ffprobe spawn needs its own input; a spawn reads `execFile…(ffprobe…` or `spawnSync(ffprobe…`.
  const spawns = (source.match(/(?:execFileAsync|spawnSync|spawn|execFile)\(\s*(?:ffprobe\w*|'ffprobe')/g) || []).length;
  const inputs = (source.match(/ffprobeInput\(/g) || []).length;
  if (spawns > inputs) found.push(`${spawns} ffprobe calls but ${inputs} ffprobeInput()`);
  if (/ffmpegInput\(/.test(source) && (source.match(/ffmpegInput\(/g) || []).length > (source.match(/'-nostdin'/g) || []).length) found.push('ffmpeg without -nostdin');
  return found;
}

test('guard: every ffmpeg and ffprobe call in server/ and vendor/ goes through the check', () => {
  const bad = [];
  const users = [];
  const walk = (dir) => {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      if (['node_modules', 'test', '__tests__', '__fixtures__'].includes(entry.name)) continue;
      const p = path.join(dir, entry.name);
      if (entry.isDirectory()) walk(p);
      else if (/\.(mjs|cjs|js)$/.test(entry.name) && entry.name !== 'local-media.js') {
        const source = fs.readFileSync(p, 'utf8');
        const rel = path.relative(ROOT, p).split(path.sep).join('/');
        if (/ff(mpeg|probe)Input\(/.test(source)) users.push(rel);
        for (const o of offences(source)) bad.push(`${rel}:${o}`);
      }
    }
  };
  walk(path.join(ROOT, 'server'));
  walk(path.join(ROOT, 'vendor'));
  assert.deepEqual(bad, []);
  assert.deepEqual(users.sort(), [
    'server/extract-frames.mjs',
    'server/ffprobe-media.mjs',
    'server/loudness-measure.mjs',
    'server/qc-sampler.mjs',
    'vendor/audio/format-converter.js',
    'vendor/audio/split.js',
    'vendor/audio/trim.js',
    'vendor/conform-qc/adapters/local-ffmpeg-sampler.js',
    'vendor/conform-qc/adapters/rendernode-ffmpeg-sampler.js',
    'vendor/conform-qc/packaging/media-ops.js',
    'vendor/conform-qc/repair/media-analysis.js',
  ]);
});

test('guard: the scan sees each kind of offence', () => {
  for (const bad of ["run(ffmpeg, ['-nostdin', '-i', p])", "spawnSync(ffprobe, ['-show_streams', p])", "spawnSync(ffmpeg, [...ffmpegInput(p)])", "ffprobeInput(a); spawnSync(ffprobe, [b]); spawnSync(ffprobe, [c])"])
    assert.ok(offences(bad).length, bad);
  for (const good of ["spawnSync(ffmpeg, ['-nostdin', ...ffmpegInput(p)])", "spawnSync(ffprobe, ['-show_streams', ...ffprobeInput(p)])"]) assert.deepEqual(offences(good), [], good);
});
