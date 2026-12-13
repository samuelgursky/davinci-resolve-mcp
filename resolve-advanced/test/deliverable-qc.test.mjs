/**
 * Cluster D — deliverable QC / compliance. Pure comparison cores unit-tested with synthetic
 * probe objects + fixtures; real-media actions (deliverable_qc, loudness_qc) gated on ffmpeg.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createHash } from 'node:crypto';
import { spawnSync } from 'node:child_process';
import { createRequire } from 'node:module';
import {
  checkDeliverable,
  conformCompleteness,
  compareRenders,
  reframeBlankingCheck,
  parseEbur128,
  deliverableQc,
  loudnessQc,
  renderFilename,
} from '../server/deliverable-qc.mjs';
import { buildManifest, checksumFile, reconcileManifest } from '../server/render-manifest.mjs';
import { sealFiles, verifyFiles } from '../server/media-ops.mjs';
import { expandDeliverable } from '../server/deliverable-entities.mjs';
import { deliverableTool } from '../server/tools/deliverable.mjs';
import { hasFfmpeg, hasFfprobe } from '../server/capabilities.mjs';

const require = createRequire(import.meta.url);
const sharp = require('sharp');
const FF = hasFfmpeg() && hasFfprobe();

const PRORES = {
  video: {
    codec: 'prores',
    profile: '3',
    width: 1920,
    height: 1080,
    fps: 23.976,
    scan: 'progressive',
    colorPrimaries: 'bt709',
    colorTransfer: 'bt709',
    colorMatrix: 'bt709',
    frameCount: 240,
  },
  audio: [{ codec: 'pcm_s24le', channels: 2, channelLayout: 'stereo', sampleRate: 48000 }],
  format: { container: 'mov', duration: 10.0, size: 1000, nbStreams: 2 },
};

test('checkDeliverable passes a matching spec and fails a mismatch per field', () => {
  const spec = {
    video: { codec: 'prores', width: 1920, height: 1080, fps: 23.976, colorTransfer: 'bt709' },
    audio: { channels: 2, sampleRate: 48000 },
    container: 'mov',
  };
  const ok = checkDeliverable(PRORES, spec, { filename: 'EP012_master.mov' });
  assert.equal(ok.pass, true, JSON.stringify(ok.failed));

  const bad = checkDeliverable(PRORES, { video: { width: 3840, fps: 25 } });
  assert.equal(bad.pass, false);
  assert.deepEqual(bad.failed.sort(), ['video.fps', 'video.width']);
});

test('checkDeliverable honors a filename regex', () => {
  const spec = { filenameRegex: '^EP\\d{3}_(texted|textless)\\.mov$' };
  assert.equal(checkDeliverable(PRORES, spec, { filename: 'EP012_texted.mov' }).pass, true);
  assert.equal(checkDeliverable(PRORES, spec, { filename: 'final.mov' }).pass, false);
});

test('conform_completeness flags offline clips, short handles, and duration drift', () => {
  const tl = {
    clips: [
      { id: 'a', online: true, handleIn: 12, handleOut: 12 },
      { id: 'b', online: false, handleIn: 12, handleOut: 12 },
      { id: 'c', online: true, handleIn: 2, handleOut: 12 },
    ],
    timelineFrames: 1000,
  };
  const r = conformCompleteness(tl, { referenceFrames: 1001, minHandle: 8 });
  assert.equal(r.pass, false);
  const online = r.checks.find((c) => c.field === 'all_online');
  assert.deepEqual(online.offline, ['b']);
  const handles = r.checks.find((c) => c.field === 'handles');
  assert.deepEqual(handles.shortHandles, ['c']);
  const dur = r.checks.find((c) => c.field === 'duration_frame_exact');
  assert.equal(dur.pass, false);
});

test('conform_completeness passes a clean conform', () => {
  const tl = { clips: [{ id: 'a', online: true, handleIn: 12, handleOut: 12 }], timelineFrames: 500 };
  assert.equal(conformCompleteness(tl, { referenceFrames: 500, minHandle: 8 }).pass, true);
});

test('compareRenders reports frame delta + spec drift', () => {
  const oldP = PRORES;
  const newP = JSON.parse(JSON.stringify(PRORES));
  newP.video.frameCount = 246;
  newP.video.colorTransfer = 'bt2020-10';
  const d = compareRenders(oldP, newP);
  assert.equal(d.frameDelta, 6);
  assert.equal(d.sameLength, false);
  assert.ok(d.specDrift.some((x) => x.field === 'video.colorTransfer'));
});

test('expandDeliverable models texted/textless/stems entities with the right rules', () => {
  const r = expandDeliverable({
    name: 'EP012',
    spec: { video: { codec: 'prores', width: 1920 }, audio: { channels: 2 } },
    entities: ['texted', 'textless', 'stems_ME'],
  });
  assert.equal(r.entities.length, 3);
  const textless = r.entities.find((e) => e.kind === 'textless');
  assert.ok(textless.rules.includes('no_burned_in_text'));
  const stems = r.entities.find((e) => e.kind === 'stems_ME');
  assert.equal(stems.spec.video, undefined, 'stems are audio-only');
  assert.ok(stems.rules.includes('no_dialogue'));
});

async function barFrame(file, { w = 96, h = 96, barRows = 16 }) {
  const buf = Buffer.alloc(w * h * 3);
  for (let y = 0; y < h; y++) {
    const inBar = y < barRows || y >= h - barRows;
    for (let x = 0; x < w; x++) {
      const i = (y * w + x) * 3;
      const v = inBar ? 0 : 130;
      buf[i] = v;
      buf[i + 1] = v;
      buf[i + 2] = v;
    }
  }
  await sharp(buf, { raw: { width: w, height: h, channels: 3 } })
    .png()
    .toFile(file);
}

test('reframe_blanking_check detects a letterbox and the active rect', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'rf-'));
  const f = path.join(dir, 'lb.png');
  await barFrame(f, { h: 96, barRows: 16 }); // ~1/6 bars top+bottom
  const r = await reframeBlankingCheck(f);
  assert.equal(r.letterboxed, true);
  assert.equal(r.pillarboxed, false);
  assert.ok(r.bars.top > 0.1 && r.bars.bottom > 0.1, JSON.stringify(r.bars));
  assert.ok(r.activeRect.h < r.frameSize.h);
});

test('render_manifest build → reconcile detects a changed file', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'rm-'));
  const a = path.join(dir, 'a.bin');
  const b = path.join(dir, 'b.bin');
  fs.writeFileSync(a, 'alpha-content');
  fs.writeFileSync(b, 'bravo-content');
  const manifest = buildManifest([{ path: a }, { path: b }], { probeFrames: false });
  assert.equal(manifest.count, 2);
  // Unchanged → all ok.
  const clean = reconcileManifest(manifest, { probeFrames: false });
  assert.equal(clean.pass, true);
  // Change b → reconcile flags it.
  fs.writeFileSync(b, 'bravo-content-EDITED');
  const dirty = reconcileManifest(manifest, { probeFrames: false });
  assert.equal(dirty.pass, false);
  assert.ok(dirty.results.find((x) => x.name === 'b.bin' && x.status === 'changed'));
});

test('render_manifest reconcile fails for an expected render that never appeared', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'rm-'));
  const a = path.join(dir, 'a.bin');
  const b = path.join(dir, 'b.bin');
  fs.writeFileSync(a, 'alpha-content');
  const manifest = buildManifest([{ path: a }, { path: b, name: 'reel 2' }], { probeFrames: false });
  const absent = reconcileManifest(manifest, { probeFrames: false });
  assert.equal(absent.pass, false);
  assert.equal(absent.results.find((x) => x.name === 'reel 2').status, 'missing');
  fs.writeFileSync(b, '');
  assert.equal(reconcileManifest(manifest, { probeFrames: false }).results.find((x) => x.name === 'reel 2').status, 'empty');
  // It has no baseline, so it is there, and nothing more is claimed.
  fs.writeFileSync(b, 'bravo-content');
  const present = reconcileManifest(manifest, { probeFrames: false });
  assert.equal(present.pass, true);
  assert.deepEqual(present.withoutBaseline, ['reel 2']);
  assert.equal(reconcileManifest(buildManifest([]), { probeFrames: false }).pass, false);
});

test('a seal with a missing file does not verify as complete', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'rm-'));
  const a = path.join(dir, 'a.bin');
  fs.writeFileSync(a, 'alpha-content');
  const b = path.join(dir, 'b.bin');
  assert.equal(verifyFiles(sealFiles([a])).pass, true);
  for (const write of [() => {}, () => fs.writeFileSync(b, 'late')]) {
    const seal = sealFiles([a, b]);
    write();
    const r = verifyFiles(seal);
    assert.equal(r.pass, false);
    assert.equal(r.complete, false);
    assert.deepEqual(r.failed, ['b.bin']);
  }
});

test('checksumFile does not read the whole file into memory', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'rm-'));
  const f = path.join(dir, 'big.bin');
  const bytes = Buffer.alloc(5 * 1024 * 1024 + 3, 7);
  fs.writeFileSync(f, bytes);
  const real = fs.readFileSync;
  fs.readFileSync = () => {
    throw new Error('read whole');
  };
  try {
    assert.deepEqual(checksumFile(f), { sha256: createHash('sha256').update(bytes).digest('hex'), size: bytes.length });
  } finally {
    fs.readFileSync = real;
  }
});

test('render_manifest guards against an empty (0-byte) output', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'rm-'));
  const z = path.join(dir, 'zero.bin');
  fs.writeFileSync(z, '');
  assert.throws(() => buildManifest([{ path: z }], { probeFrames: false }), /0 bytes/);
});

test('parseEbur128 extracts integrated LUFS + true peak from a summary block', () => {
  const stderr = `[Parsed_ebur128_0 @ 0x0] Summary:\n\n  Integrated loudness:\n    I:         -23.0 LUFS\n    Threshold: -33.2 LUFS\n\n  Loudness range:\n    LRA:         5.4 LU\n\n  True peak:\n    Peak:       -2.1 dBFS\n`;
  const m = parseEbur128(stderr);
  assert.equal(m.integratedLufs, -23.0);
  assert.equal(m.lra, 5.4);
  assert.equal(m.truePeakDbtp, -2.1);
});

test('parseEbur128 ignores per-100ms progress lines, metadata, and Sample peak before Summary', () => {
  const stderr = [
    "Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'clip.mp4':",
    '  Metadata:',
    '    DPI: 72',
    '    comment         : Summary: pre-filter metadata',
    '[Parsed_ebur128_0 @ 0x7f0001] t: 0.0999773  TARGET:-23 LUFS    M:-120.7 S:-120.7     I: -70.0 LUFS       LRA:   0.0 LU  FTPK: -18.1 dBFS  TPK: -18.1 dBFS',
    '[Parsed_ebur128_0 @ 0x7f0001] t: 0.199977   TARGET:-23 LUFS    M:-120.7 S:-120.7     I: -70.0 LUFS       LRA:   0.0 LU  FTPK: -18.1 dBFS  TPK: -18.1 dBFS',
    '[Parsed_ebur128_0 @ 0x7f0001] t: 0.499977   TARGET:-23 LUFS    M: -15.9 S:-120.7     I: -15.9 LUFS       LRA:   0.0 LU  FTPK:  -2.4 dBFS  TPK:  -2.4 dBFS',
    '[Parsed_ebur128_0 @ 0x7f0001] Summary:',
    '',
    '  Integrated loudness:',
    '    I:         -15.3 LUFS',
    '    Threshold: -25.3 LUFS',
    '',
    '  Loudness range:',
    '    LRA:         2.0 LU',
    '    Threshold: -35.3 LUFS',
    '    LRA low:   -16.4 LUFS',
    '    LRA high:  -14.4 LUFS',
    '',
    '  Sample peak:',
    '    Peak:       -2.3 dBFS',
    '',
    '  True peak:',
    '    Peak:       -2.0 dBFS',
    '[out#0/null @ 0x7f0002] video:0KiB audio:258KiB subtitle:0KiB other streams:0KiB global headers:0KiB muxing overhead: unknown',
  ].join('\n');
  const m = parseEbur128(stderr);
  assert.equal(m.integratedLufs, -15.3);
  assert.equal(m.lra, 2.0);
  assert.equal(m.truePeakDbtp, -2.0);
});

test('parseEbur128 stops at trailing log lines (CRLF), scopes True peak, and returns nulls without a real summary', () => {
  // Trailing log line supplies Peak after a CRLF summary that omits True peak — cutoff must prevent it leaking in.
  const crlfWithTrailing = [
    '[Parsed_ebur128_0 @ 0x7f0001] Summary:',
    '',
    '  Integrated loudness:',
    '    I:         -18.5 LUFS',
    '',
    '  Loudness range:',
    '    LRA:         4.2 LU',
    '[other_filter @ 0x7f0003] True peak:',
    '    Peak:       -9.9 dBFS',
  ].join('\r\n');
  assert.deepEqual(parseEbur128(crlfWithTrailing), { integratedLufs: -18.5, lra: 4.2, truePeakDbtp: null });

  // Sample peak alone must never be reported as truePeakDbtp.
  const sampleOnly = [
    '[Parsed_ebur128_0 @ 0x7f0001] Summary:',
    '  Integrated loudness:',
    '    I:         -20.0 LUFS',
    '  Loudness range:',
    '    LRA:         3.1 LU',
    '  Sample peak:',
    '    Peak:       -3.0 dBFS',
  ].join('\n');
  assert.deepEqual(parseEbur128(sampleOnly), { integratedLufs: -20.0, lra: 3.1, truePeakDbtp: null });

  // Silent True peak (-inf) must stay null, never fall back to a numeric Sample peak.
  const silentTruePeak = `${sampleOnly}\n  True peak:\n    Peak:       -inf dBFS\n`;
  assert.deepEqual(parseEbur128(silentTruePeak), { integratedLufs: -20.0, lra: 3.1, truePeakDbtp: null });

  // Positive true peak parses cleanly.
  const positivePeak = [
    '[Parsed_ebur128_0 @ 0x7f0001] Summary:',
    '  Integrated loudness:',
    '    I:         -14.0 LUFS',
    '  Loudness range:',
    '    LRA:         1.5 LU',
    '  True peak:',
    '    Peak:        0.4 dBFS',
  ].join('\n');
  assert.deepEqual(parseEbur128(positivePeak), { integratedLufs: -14.0, lra: 1.5, truePeakDbtp: 0.4 });

  // Absent a real ebur128 Summary header (metadata spoof, bare snippet, progress-only, empty), return nulls.
  const nulls = { integratedLufs: null, lra: null, truePeakDbtp: null };
  const metadataSpoof = [
    "Input #0, matroska,webm, from 'noaudio.mkv':",
    '  Metadata:',
    '    COMMENT         : Summary:',
    '                    :   Integrated loudness:',
    '                    :     I:         -16.0 LUFS',
    '                    :   Loudness range:',
    '                    :     LRA:         4.0 LU',
    '                    :   True peak:',
    '                    :     Peak:       -1.5 dBFS',
  ].join('\n');
  assert.deepEqual(parseEbur128(metadataSpoof), nulls);
  assert.deepEqual(parseEbur128('I: -16.0 LUFS\nLRA: 4.5 LU\nPeak: -1.5 dBFS\n'), nulls);
  assert.deepEqual(
    parseEbur128(
      '[Parsed_ebur128_0 @ 0x7f0001] t: 0.0999773  TARGET:-23 LUFS    M:-120.7 S:-120.7     I: -70.0 LUFS       LRA:   0.0 LU  FTPK: -18.1 dBFS  TPK: -18.1 dBFS\n',
    ),
    nulls,
  );
  assert.deepEqual(parseEbur128(''), nulls);
});

// ── real media (gated) ────────────────────────────────────────────────
test('deliverable_qc probes a real render and checks its spec', { skip: !FF }, async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'dq-'));
  const f = path.join(dir, 'EP012_master.mp4');
  const r = spawnSync(
    'ffmpeg',
    [
      '-v',
      'error',
      '-f',
      'lavfi',
      '-i',
      'testsrc=duration=1:size=320x240:rate=25',
      '-f',
      'lavfi',
      '-i',
      'sine=frequency=440:duration=1',
      '-c:a',
      'aac',
      '-pix_fmt',
      'yuv420p',
      '-y',
      f,
    ],
    { encoding: 'utf8' },
  );
  assert.equal(r.status, 0, r.stderr);
  const res = deliverableQc(f, { video: { width: 320, height: 240, fps: 25 }, filenameRegex: '^EP\\d{3}_master\\.mp4$' });
  assert.equal(res.pass, true, JSON.stringify(res.failed));
  const bad = deliverableQc(f, { video: { width: 1920 } });
  assert.equal(bad.pass, false);
});

test('renderFilename splits a Windows render path on both separators and keeps a POSIX backslash name', () => {
  const BS = String.fromCharCode(92);
  const win = (...parts) => parts.join(BS);
  // Windows host: drive, UNC, mixed separators, extended-length prefix and a plain name all give the file name
  assert.equal(renderFilename(win('D:', 'Renders', 'EP012_master.mp4'), 'win32'), 'EP012_master.mp4');
  assert.equal(renderFilename(win('', '', 'nas', 'share', 'out', 'EP012_master.mp4'), 'win32'), 'EP012_master.mp4');
  assert.equal(renderFilename('D:/Renders/' + win('Final', 'EP012_master.mp4'), 'win32'), 'EP012_master.mp4');
  assert.equal(renderFilename(win('', '', '?', 'C:', 'Renders', 'EP012_master.mp4'), 'win32'), 'EP012_master.mp4');
  assert.equal(renderFilename('EP012_master.mp4', 'win32'), 'EP012_master.mp4');
  // macOS and Linux: only '/' separates folders, a backslash is part of the file name and stays
  assert.equal(renderFilename('/Volumes/Out/EP012_master.mp4', 'darwin'), 'EP012_master.mp4');
  assert.equal(renderFilename('/out/EP012' + BS + '_master.mp4', 'linux'), 'EP012' + BS + '_master.mp4');
  assert.equal(renderFilename(win('C:', 'out', 'EP012_master.mp4'), 'linux'), win('C:', 'out', 'EP012_master.mp4'));
  // no platform given: the host's own path.join result gives the file name on every OS
  assert.equal(renderFilename(path.join(os.tmpdir(), 'dq', 'EP012_master.mp4')), 'EP012_master.mp4');
  // the anchored regex that spec_from_authored writes now matches a Windows render path
  const name = renderFilename(win('C:', 'Renders', 'EP012_master.mp4'), 'win32');
  assert.equal(checkDeliverable({}, { filenameRegex: '^EP\\d{3}_master\\.mp4$' }, { filename: name }).pass, true);
});

test('loudness_qc measures a real file vs a target', { skip: !FF }, async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'lq-'));
  const f = path.join(dir, 'tone.wav');
  // Two sustained levels (5s at -12 dB + 5s at 0 dB) give genuine dynamics (I ≈ -23.8 LUFS, LRA ≈ 12.0 LU)
  // rather than relying on a single-window 3s boundary quirk.
  const r = spawnSync('ffmpeg', ['-v', 'error', '-f', 'lavfi', '-i', "sine=frequency=1000:duration=10,volume='if(lt(t,5),0.25,1)':eval=frame", '-y', f], {
    encoding: 'utf8',
  });
  assert.equal(r.status, 0, r.stderr);
  const res = loudnessQc(f, { integrated: -23.8, integratedTol: 2.0, truePeakMax: 0.0, lraMax: 16.0 });
  assert.equal(res.pass, true, JSON.stringify(res.checks));
  assert.ok(res.measured.lra >= 8 && res.measured.lra <= 16, `expected lra near 12 LU, got ${res.measured.lra}`);
});

test('loudness_qc rejects a video-only file whose metadata mimics an ebur128 summary', { skip: !FF }, async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'lq-noaudio-'));
  const f = path.join(dir, 'noaudio.mkv');
  const spoof = [
    '[Parsed_ebur128_0 @ 0x0] Summary:',
    '  Integrated loudness:',
    '    I:         -16.0 LUFS',
    '  Loudness range:',
    '    LRA:         4.0 LU',
    '  True peak:',
    '    Peak:       -1.5 dBFS',
  ].join('\n');
  const r = spawnSync(
    'ffmpeg',
    ['-v', 'error', '-f', 'lavfi', '-i', 'color=c=black:s=64x64:d=0.2', '-pix_fmt', 'yuv420p', '-metadata', `comment=${spoof}`, '-y', f],
    { encoding: 'utf8' },
  );
  assert.equal(r.status, 0, r.stderr);
  assert.throws(() => loudnessQc(f, { integrated: -16.0, truePeakMax: -1.0 }), /produced no summary/);
});

test('deliverable tool dispatches expand_deliverable', async () => {
  const r = await deliverableTool.handler({
    action: 'expand_deliverable',
    args: { name: 'EP012', spec: { video: { codec: 'prores' } }, entities: ['texted', 'stems_ME'] },
  });
  assert.equal(r.entities.length, 2);
});
