/**
 * Delivery checks say what they looked at: a check that could not be made is `unknown`, never a
 * pass, and every audio stream of a file counts. Media is generated here; ffmpeg runs are faked
 * except where a test says otherwise.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createHash } from 'node:crypto';
import { createRequire } from 'node:module';
import { spawnSync } from 'node:child_process';

import { checkDeliverable, compareRenders, conformCompleteness, loudnessQc, reframeBlankingCheck } from '../server/deliverable-qc.mjs';
import { buildManifest, checksumFile, reconcileManifest } from '../server/render-manifest.mjs';
import { findDupesByHash, projectHygiene, relinkManifest, sealFiles, verifyFiles } from '../server/media-ops.mjs';
import { framesToTc, syncByTC } from '../server/media-inventory.mjs';
import { fileInside } from '../server/safe-path.mjs';
import { audioPlanTool } from '../server/tools/audio_plan.mjs';
import { audioTool } from '../server/tools/audio.mjs';
import { hasFfmpeg, hasFfprobe } from '../server/capabilities.mjs';

const require = createRequire(import.meta.url);
const FF = hasFfmpeg() && hasFfprobe();
const tmp = () => fs.mkdtempSync(path.join(os.tmpdir(), 'delivery-'));
const write = (dir, name, text) => {
  const file = path.join(dir, name);
  fs.writeFileSync(file, text);
  return file;
};

// ── seal and verify ───────────────────────────────────────────────────

test('a manifest that lists nothing is unknown, not a pass', () => {
  for (const manifest of [{}, { files: [] }, sealFiles([])]) {
    const r = verifyFiles(manifest);
    assert.equal(r.pass, false);
    assert.equal(r.verdict, 'unknown');
    assert.equal(r.complete, false);
  }
  const r = reconcileManifest({ outputs: [] }, { probeFrames: false });
  assert.equal(r.pass, false);
  assert.equal(r.verdict, 'unknown');
  assert.throws(() => verifyFiles(undefined), /manifest/);
});

test('a manifest that lost some of its entries does not verify', () => {
  const dir = tmp();
  const seal = sealFiles([write(dir, 'a.mov', 'one'), write(dir, 'b.mov', 'two')]);
  assert.equal(verifyFiles(seal).verdict, 'verified');
  const short = verifyFiles({ ...seal, files: seal.files.slice(0, 1) });
  assert.equal(short.pass, false);
  assert.equal(short.complete, false);
  const built = buildManifest([{ path: path.join(dir, 'a.mov') }, { path: path.join(dir, 'b.mov') }], { probeFrames: false });
  assert.equal(reconcileManifest(built, { probeFrames: false }).verdict, 'verified');
  assert.equal(reconcileManifest({ ...built, outputs: built.outputs.slice(1) }, { probeFrames: false }).pass, false);
});

test('verify reads only inside the copy folder it was given', (t) => {
  const root = tmp();
  const copy = path.join(root, 'copy');
  fs.mkdirSync(path.join(copy, 'day1'), { recursive: true });
  const original = write(root, 'A001.mov', 'camera bytes');
  const sealed = sealFiles([original]).files[0];
  for (const name of ['../A001.mov', original]) {
    const r = verifyFiles({ files: [{ ...sealed, name }] }, { baseDir: copy });
    assert.equal(r.pass, false, name);
    assert.equal(r.results[0].status, 'outside_base_dir');
    assert.equal(r.results[0].actualSha, undefined);
  }
  // A copy, also in a subfolder, still verifies.
  write(path.join(copy, 'day1'), 'A001.mov', 'camera bytes');
  assert.equal(verifyFiles({ files: [{ ...sealed, name: 'day1/A001.mov' }] }, { baseDir: copy }).pass, true);
  // A link back to the original is not a copy.
  try {
    fs.symlinkSync(original, path.join(copy, 'A001.mov'));
  } catch {
    t.diagnostic('links cannot be made here');
    return;
  }
  const linked = verifyFiles({ files: [sealed] }, { baseDir: copy });
  assert.equal(linked.pass, false);
  assert.equal(linked.results[0].status, 'outside_base_dir');
});

test('one empty or unreadable copy is reported beside the others', () => {
  const dir = tmp();
  const a = write(dir, 'a.mov', 'one');
  const b = write(dir, 'b.mov', 'two');
  const c = write(dir, 'c.mov', 'three');
  const seal = sealFiles([a, b, c]);
  fs.writeFileSync(b, '');
  fs.rmSync(c);
  fs.mkdirSync(c);
  const r = verifyFiles(seal);
  assert.deepEqual(r.results.map((x) => x.status), ['ok', 'empty', 'unreadable']);
  assert.equal(r.pass, false);
});

test('a duplicate search says which files it could not read', () => {
  const dir = tmp();
  const r = findDupesByHash([write(dir, 'a.mov', 'one'), path.join(dir, 'gone.mov')]);
  assert.equal(r.checked, 1);
  assert.deepEqual(r.missing, [path.join(dir, 'gone.mov')]);
});

test('a checksum is read in pieces no larger than the chunk', () => {
  const dir = tmp();
  const bytes = Buffer.from('0123456789'.repeat(7));
  const file = path.join(dir, 'master.mov');
  fs.writeFileSync(file, bytes);
  const real = fs.readSync;
  let largest = 0;
  fs.readSync = (fd, buffer, offset, length, position) => {
    largest = Math.max(largest, length);
    return real(fd, buffer, offset, length, position);
  };
  try {
    assert.deepEqual(checksumFile(file, { chunkBytes: 16 }), { sha256: createHash('sha256').update(bytes).digest('hex'), size: 70 });
  } finally {
    fs.readSync = real;
  }
  assert.equal(largest, 16);
});

// ── per-field and per-stream checks ───────────────────────────────────

const stream = (over = {}) => ({ codec: 'pcm_s24le', channels: 2, channelLayout: 'stereo', sampleRate: 48000, bitDepth: 24, duration: 10, ...over });
const probe = (audio, over = {}) => ({ video: null, audio, format: { container: 'mov', duration: 10, size: 1, nbStreams: audio.length }, ...over });

test('a spec that checks nothing is unknown', () => {
  const r = checkDeliverable(probe([stream()]), {});
  assert.equal(r.pass, false);
  assert.equal(r.verdict, 'unknown');
  assert.equal(checkDeliverable(probe([stream()]), { container: 'mov' }).verdict, 'verified');
});

test('audio fields are checked on every stream', () => {
  const spec = { audio: { sampleRate: 48000, codec: 'pcm_s24le', bitDepth: 24, channelLayout: 'stereo' } };
  assert.equal(checkDeliverable(probe([stream(), stream()]), spec).pass, true);
  const r = checkDeliverable(probe([stream(), stream({ sampleRate: 44100, bitDepth: 16 })]), spec);
  assert.deepEqual(r.failed, ['audio.sampleRate', 'audio.bitDepth']);
  assert.deepEqual(r.fields.find((f) => f.field === 'audio.sampleRate').actual, [48000, 44100]);
  // No audio at all satisfies none of them.
  assert.equal(checkDeliverable(probe([]), spec).failedCount, 4);
  // A 5.1 plus stereo master names one layout per stream.
  const mixed = probe([stream({ channels: 6, channelLayout: '5.1' }), stream()]);
  assert.equal(checkDeliverable(mixed, { audio: { channelLayout: ['5.1', 'stereo'] } }).pass, true);
  assert.equal(checkDeliverable(mixed, { audio: { channelLayout: ['5.1'] } }).pass, false);
  assert.equal(checkDeliverable(mixed, { audio: { channelLayout: '5.1' } }).pass, false);
});

test('a redelivery compares later audio streams and sound-only lengths', () => {
  const before = probe([stream(), stream()]);
  const after = probe([stream(), stream({ channels: 1 })]);
  assert.deepEqual(compareRenders(before, after).specDrift, [{ field: 'audio[1].channels', old: 2, new: 1 }]);
  assert.deepEqual(compareRenders(before, probe([stream()])).specDrift[0], { field: 'audio.streams', old: 2, new: 1 });

  const longer = probe([stream()], { format: { container: 'mov', duration: 12, size: 1, nbStreams: 1 } });
  const short = probe([stream()]);
  assert.equal(compareRenders(short, longer).sameLength, false);
  assert.equal(compareRenders(short, longer).frameDelta, null);
  assert.equal(compareRenders(short, probe([stream()])).sameLength, true);
  const picture = (frameCount) => probe([stream()], { video: { codec: 'prores', frameCount } });
  assert.equal(compareRenders(picture(240), picture(240)).sameLength, true);
  assert.equal(compareRenders(picture(240), picture(241)).sameLength, false);
  const unread = probe([stream()], { format: { container: 'mov', duration: 0, size: 1, nbStreams: 1 } });
  assert.equal(compareRenders(unread, unread).sameLength, null);
});

test('conform completeness does not count what it was not told', () => {
  const online = { id: 'a', online: true, handleIn: 12, handleOut: 12 };
  assert.equal(conformCompleteness({ clips: [online] }, { minHandle: 8 }).verdict, 'verified');
  for (const [clips, opts] of [
    [[], {}],
    [[online, { id: 'b' }], {}],
    [[{ id: 'a', online: true, handleIn: 12 }], { minHandle: 8 }],
    [[online], { referenceFrames: 100 }],
  ]) {
    const r = conformCompleteness({ clips }, opts);
    assert.equal(r.pass, false);
    assert.equal(r.verdict, 'unknown', JSON.stringify([clips, opts]));
  }
  // A known fault outranks an unknown.
  assert.equal(conformCompleteness({ clips: [{ id: 'a', online: false }, { id: 'b' }] }).verdict, 'contradicted');
});

// ── loudness ──────────────────────────────────────────────────────────

const summary = (lufs, peak = -3) =>
  `[Parsed_ebur128_0 @ 0x1] Summary:\n\n  Integrated loudness:\n    I:         ${lufs.toFixed(1)} LUFS\n\n  Loudness range:\n    LRA:         5.0 LU\n\n  True peak:\n    Peak:       ${peak.toFixed(1)} dBFS\n`;
/** Run loudnessQc on fakes; `runs[n]` is what ffmpeg answers for audio stream n. */
function loudness(audio, runs, target) {
  const file = write(tmp(), 'master.mov', 'not read');
  const calls = [];
  const r = loudnessQc(file, target, {
    probe: () => probe(audio),
    spawn: (program, argv, options) => {
      const n = Number(/^0:a:(\d+)$/.exec(argv[argv.indexOf('-map') + 1])[1]);
      calls.push({ program, argv, options, n });
      return { status: 0, signal: null, stdout: 'out_time_us=10000000\nprogress=end\n', ...runs[n] };
    },
  });
  return { ...r, calls };
}

test('loudness from an ffmpeg that failed or was stopped is refused', () => {
  const good = { stderr: summary(-23) };
  assert.equal(loudness([stream()], [good], { integrated: -23 }).verdict, 'verified');
  assert.throws(() => loudness([stream()], [{ ...good, status: 255 }], { integrated: -23 }), /ffmpeg/);
  assert.throws(() => loudness([stream()], [{ ...good, status: null, signal: 'SIGTERM', error: Object.assign(new Error('x'), { code: 'ETIMEDOUT' }) }], { integrated: -23 }), /did not finish/);
  assert.throws(() => loudness([], [], { integrated: -23 }), /no audio/);
});

test('loudness is measured on every stream, and one bad stream is enough', () => {
  const r = loudness([stream(), stream()], [{ stderr: summary(-23) }, { stderr: summary(-9, 1) }], { integrated: -23, truePeakMax: -1 });
  assert.equal(r.verdict, 'contradicted');
  assert.deepEqual(r.failed, ['integratedLufs', 'truePeakDbtp']);
  assert.deepEqual(r.streams.map((s) => [s.stream, s.measured.integratedLufs]), [[0, -23], [1, -9]]);
  // A file whose second stream is a stem can have just the mix checked.
  const mix = loudness([stream(), stream()], [{ stderr: summary(-23) }, { stderr: summary(-9) }], { integrated: -23, streams: [0] });
  assert.equal(mix.verdict, 'verified');
  assert.deepEqual(mix.calls.map((c) => c.n), [0]);
  assert.throws(() => loudness([stream()], [{ stderr: summary(-23) }], { streams: [3] }), /stream 3/);
});

test('loudness with no target, or over less than the stream, is unknown', () => {
  assert.equal(loudness([stream()], [{ stderr: summary(-23) }], {}).verdict, 'unknown');
  const partial = loudness([stream({ duration: 600 })], [{ stderr: summary(-23) }], { integrated: -23 });
  assert.equal(partial.verdict, 'unknown');
  assert.match(partial.streams[0].note, /10.*600/);
  // Containers that do not state a stream length are measured as before.
  assert.equal(loudness([stream({ duration: null })], [{ stderr: summary(-23) }], { integrated: -23 }).verdict, 'verified');
});

test('single-channel streams of one mix are not graded one by one', () => {
  const mono = stream({ channels: 1, channelLayout: 'mono' });
  const r = loudness([mono, mono], [{ stderr: summary(-26) }, { stderr: summary(-26) }], { integrated: -23, truePeakMax: -1 });
  assert.equal(r.verdict, 'unknown');
  assert.deepEqual(r.failed, []);
  assert.deepEqual(r.unknown, ['integratedLufs']);
  assert.equal(loudness([mono], [{ stderr: summary(-23) }], { integrated: -23 }).verdict, 'verified');
});

test('a long master gets longer than two minutes, and the picture is not decoded', () => {
  const r = loudness([stream({ duration: null })], [{ stderr: summary(-23) }], { integrated: -23 });
  assert.equal(r.calls[0].options.timeout, 120000);
  assert.ok(r.calls[0].argv.includes('-vn'));
  const file = write(tmp(), 'm.mov', 'x');
  let timeout;
  loudnessQc(file, {}, {
    probe: () => probe([stream({ duration: 7200 })], { format: { container: 'mov', duration: 7200 } }),
    spawn: (_p, _a, o) => ((timeout = o.timeout), { status: 0, stderr: summary(-23), stdout: 'out_time_us=7200000000\n' }),
  });
  assert.equal(timeout, 7200000);
});

test('the target names values, never the program to run', () => {
  const file = write(tmp(), 'm.mov', 'x');
  let ran;
  loudnessQc(file, { ffmpeg: '/tmp/other' }, { probe: () => probe([stream()]), spawn: (program) => ((ran = program), { status: 0, stderr: summary(-23), stdout: '' }) });
  assert.equal(ran, 'ffmpeg');
});

test('loudness_qc on a real file finds the second stream', { skip: !FF }, () => {
  const file = path.join(tmp(), 'two.wav.mkv');
  const made = spawnSync('ffmpeg', ['-v', 'error', '-f', 'lavfi', '-i', 'sine=1000:d=3:r=48000', '-filter_complex', '[0:a]asplit[x][y];[x]volume=-20dB,aformat=channel_layouts=stereo[a];[y]volume=10dB,aformat=channel_layouts=stereo[b]', '-map', '[a]', '-map', '[b]', '-c:a', 'pcm_s16le', file], { encoding: 'utf8' });
  assert.equal(made.status, 0, made.stderr);
  const all = loudnessQc(file, {});
  const [quiet, loud] = all.streams.map((s) => s.measured.integratedLufs);
  assert.ok(loud - quiet > 20, `${quiet} ${loud}`);
  assert.equal(loudnessQc(file, { integrated: quiet }).verdict, 'contradicted');
  assert.equal(loudnessQc(file, { integrated: quiet, streams: [0] }).verdict, 'verified');
});

// ── blanking ──────────────────────────────────────────────────────────

async function frame(paint, w = 96, h = 96) {
  const buf = Buffer.alloc(w * h * 3);
  for (let y = 0; y < h; y++) for (let x = 0; x < w; x++) buf.fill(paint(x, y), (y * w + x) * 3, (y * w + x) * 3 + 3);
  const file = path.join(tmp(), 'f.png');
  await require('sharp')(buf, { raw: { width: w, height: h, channels: 3 } }).png().toFile(file);
  return reframeBlankingCheck(file);
}

test('illegalEdge is light in the blanking, not the picture between the bars', async () => {
  const inPicture = (y) => y >= 16 && y < 80;
  assert.equal((await frame((x, y) => (inPicture(y) ? 130 : 0))).illegalEdge, false);
  assert.equal((await frame((x) => (inPicture(x) ? 130 : 0))).illegalEdge, false);
  assert.equal((await frame(() => 130)).illegalEdge, false);
  // One bright column running through both bars.
  assert.equal((await frame((x, y) => (inPicture(y) ? 130 : x === 0 ? 200 : 0))).illegalEdge, true);
  // A bright line on the outside of a bar.
  const seam = await frame((x, y) => (y === 0 ? 200 : inPicture(y) ? 130 : 0));
  assert.equal(seam.illegalEdge, true);
});

// ── planning helpers ──────────────────────────────────────────────────

test('a relink keeps one separator between the new root and the rest', () => {
  const to = (src, from, root) => relinkManifest([src], [{ from, to: root }], { checkExists: false }).relinkable[0].to;
  assert.equal(to('/Volumes/RAID/a.mov', '/Volumes/RAID/', '/mnt/new'), '/mnt/new/a.mov');
  assert.equal(to('/Volumes/RAID/a.mov', '/Volumes/RAID', '/mnt/new/'), '/mnt/new/a.mov');
  assert.equal(to('/Volumes/RAID/d/a.mov', '/Volumes/RAID/', 'D:\\media'), 'D:\\media\\d\\a.mov');
  assert.equal(to('D:\\media\\a.mov', 'D:\\media\\', '/mnt/new'), '/mnt/new/a.mov');
  assert.equal(to('/Volumes/RAID', '/Volumes/RAID', '/mnt/new'), '/mnt/new');
});

test('a timeline full of clips at another rate is mixed', () => {
  const mixed = (fps, clipFps) => projectHygiene({ timelines: [{ name: 'T', fps, clipFps }] }).findings.mixedFpsTimelines;
  assert.deepEqual(mixed(24, [25, 25]), ['T']);
  assert.deepEqual(mixed(24, [24, 24]), []);
  assert.deepEqual(mixed('24', [24]), []);
  assert.deepEqual(mixed(23.976, [23.98, 24000 / 1001]), []);
  assert.deepEqual(mixed(23.976, [24]), ['T']);
});

test('an empty project, or clips of unknown state, is not a clean one', () => {
  for (const project of [{}, { clips: [{ id: 'a' }] }]) {
    const r = projectHygiene(project);
    assert.equal(r.clean, false);
    assert.equal(r.verdict, 'unknown');
  }
  const ok = projectHygiene({ clips: [{ id: 'a', online: true, path: '/a' }] });
  assert.equal(ok.clean, true);
  assert.equal(ok.verdict, 'verified');
});

test('sync reads an end timecode, and leaves MOS picture without sound', () => {
  const pic = (over) => ({ id: 'P', type: 'picture', fps: 24, tcStart: '10:00:00:00', durationFrames: 240, ...over });
  const snd = (over) => ({ id: 'S', type: 'sound', fps: 24, tcStart: '10:00:00:00', durationFrames: 240, ...over });
  const end = syncByTC([pic({ durationFrames: undefined, tcEnd: 'n/a' }), snd()]);
  assert.deepEqual(end.pairs, []);
  const good = syncByTC([pic({ durationFrames: undefined, tcEnd: '10:00:10:00' }), snd()]);
  assert.equal(good.pairs[0].drift.lenDeltaFrames, 0);
  // Over midnight.
  const night = syncByTC([pic({ tcStart: '23:59:55:00', durationFrames: undefined, tcEnd: '00:00:05:00' }), snd({ tcStart: '23:59:55:00' })]);
  assert.equal(night.pairs[0].drift.lenDeltaFrames, 0);

  const mos = syncByTC([pic({ id: 'MOS', hasAudio: false }), pic(), snd()]);
  assert.deepEqual(mos.pairs.map((p) => p.picture), ['P']);
  assert.deepEqual(mos.mos.map((m) => m.id), ['MOS']);
});

test('sync compares lengths as time across 1000/1001 rates', () => {
  const r = syncByTC([
    { id: 'P', type: 'picture', tcStart: '10:00:00:00', fps: 29.97, durationFrames: 17982 }, // 10 minutes
    { id: 'S', type: 'sound', tcStart: '10:00:00:00', fps: 30, durationFrames: 18000 }, // 10 minutes
  ]);
  assert.equal(r.pairs[0].drift.lenDeltaFrames, 0);
  assert.deepEqual(r.driftFlags, []);
  const slipped = syncByTC([
    { id: 'P', type: 'picture', tcStart: '10:00:00:00', fps: 23.976, durationFrames: 14400 },
    { id: 'S', type: 'sound', tcStart: '10:00:00:00', fps: 24, durationFrames: 14400 },
  ]);
  assert.deepEqual(slipped.driftFlags, ['P']);
});

test('a negative frame count keeps its sign in timecode', () => {
  assert.equal(framesToTc(-1, 24), '-00:00:00:01');
  assert.equal(framesToTc(25, 24), '00:00:01:01');
});

test('a file name Windows cannot hold is refused there only', () => {
  const dir = tmp();
  for (const name of ['nul.drx', 'COM1.drx', 'aux', 'clip.', 'clip ']) {
    assert.equal(fileInside(dir, name, 'win32'), null, name);
    assert.ok(fileInside(dir, name, 'darwin'), name);
  }
  assert.ok(fileInside(dir, 'nullable.drx', 'win32'));
  assert.ok(fileInside(dir, 'A001.drx', 'win32'));
});

// ── audio tools ───────────────────────────────────────────────────────

const plan = (action, args) => audioPlanTool.handler({ action, args });

test('analyze_coverage reads the clip shape its schema names', async () => {
  const named = await plan('analyze_coverage', { clips: [{ start: 0, duration: 2, track: 1 }, { start: 5, duration: 2, track: 1 }, { start: 6, duration: 2, track: 1 }] });
  assert.equal(named.summary.totalGaps, 1);
  assert.equal(named.summary.totalOverlaps, 1);
  assert.equal(named.summary.timelineDuration, 8);
  const native = await plan('analyze_coverage', { clips: [{ startTime: 0, endTime: 2, trackName: 'DX' }, { startTime: 5, endTime: 7, trackName: 'DX' }] });
  assert.equal(native.tracks.DX.gaps.length, 1);
  await assert.rejects(plan('analyze_coverage', { clips: [{ start: 0, track: 1 }] }), /clips\[0\]/);
});

test('check_loudness reads the measurement names its schema gives', async () => {
  const hot = await plan('check_loudness', { measurements: { integratedLUFS: -23, truePeak: 1 }, targetLUFS: -23 });
  assert.equal(hot.pass, false);
  const loudnessQcShape = await plan('check_loudness', { measurements: { integratedLufs: -23, truePeakDbtp: -3, lra: 5 }, targetLUFS: -23 });
  assert.equal(loudnessQcShape.pass, true);
  assert.equal(loudnessQcShape.results.length, 3);
  await assert.rejects(plan('check_loudness', { measurements: { truePeak: -3 }, targetLUFS: -23 }), /integratedLUFS/);
});

test('trim keeps the head unless it is asked to start from the 2-pop', { skip: !FF }, async () => {
  const dir = tmp();
  const input = path.join(dir, 'pop.wav');
  const made = spawnSync('ffmpeg', ['-v', 'error', '-f', 'lavfi', '-i', "aevalsrc='if(between(t,1,1.04),0.5*sin(2*PI*1000*t),0)':d=8:s=48000", input], { encoding: 'utf8' });
  assert.equal(made.status, 0, made.stderr);
  const run = (output, opts) => audioTool.handler({ action: 'trim', args: { input, output: path.join(dir, output), durationFrames: 48, fps: 24, opts } });
  const tail = await run('tail.wav');
  assert.equal(tail.startTime, 0);
  assert.equal(Math.round(tail.duration), 2);
  const popped = await run('pop-start.wav', { preRoll: 2 });
  assert.ok(popped.startTime > 2.9 && popped.startTime < 3.2, String(popped.startTime));
});

test('audio analysis leaves the picture alone and is given time for long files', () => {
  for (const name of ['trim.js', 'split.js']) {
    const source = fs.readFileSync(new URL(`../vendor/audio/${name}`, import.meta.url), 'utf8');
    const calls = source.match(/-nostdin'[^;]*?'-f', 'null', '-'[^;]*;/gs) || [];
    assert.ok(calls.length, `${name}: the scan found no call; its pattern is broken`);
    for (const call of calls) {
      assert.match(call, /'-vn'/, name);
      assert.doesNotMatch(call, /timeout: \d/, name);
    }
    assert.match(source, /'-f', 'null', '-'/);
  }
});

test('convert refuses to write over its input', { skip: !FF }, async () => {
  const dir = tmp();
  const input = path.join(dir, 'noextension');
  const wav = path.join(dir, 'a.wav');
  assert.equal(spawnSync('ffmpeg', ['-v', 'error', '-f', 'lavfi', '-i', 'sine=d=1', wav]).status, 0);
  fs.renameSync(wav, input);
  const before = checksumFile(input).sha256;
  const { convert } = require('../vendor/audio/format-converter.js');
  await assert.rejects(convert(input, null, {}), /input file itself/);
  assert.equal(checksumFile(input).sha256, before);
});
