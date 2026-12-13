/**
 * Cluster M — media front-end / AE. fs-based ops tested with real temp files; TC math + sync
 * tested purely; media_inventory gated on ffmpeg.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { sealFiles, verifyFiles, findDupesByHash, relinkManifest, renamePlan, reelNormalize, projectHygiene, turnoverPackage } from '../server/media-ops.mjs';
import { mediaInventory, syncByTC, tcToFrames, framesToTc } from '../server/media-inventory.mjs';
import { hasFfmpeg, hasFfprobe } from '../server/capabilities.mjs';

const FF = hasFfmpeg() && hasFfprobe();

function tmp() {
  return fs.mkdtempSync(path.join(os.tmpdir(), 'media-'));
}

test('ingest_verify: seal then verify detects a changed + missing file', () => {
  const dir = tmp();
  const a = path.join(dir, 'A001C001.mov');
  const b = path.join(dir, 'A001C002.mov');
  fs.writeFileSync(a, 'clip-one-bytes');
  fs.writeFileSync(b, 'clip-two-bytes');
  const seal = sealFiles([a, b]);
  assert.equal(seal.count, 2);
  assert.ok(seal.totalBytes > 0);
  // Clean verify.
  assert.equal(verifyFiles(seal).pass, true);
  // Corrupt one, delete the other.
  fs.writeFileSync(b, 'clip-two-bytes-CORRUPT');
  fs.unlinkSync(a);
  const v = verifyFiles(seal);
  assert.equal(v.pass, false);
  assert.equal(v.results.find((r) => r.name === 'A001C001.mov').status, 'missing');
  assert.equal(v.results.find((r) => r.name === 'A001C002.mov').status, 'changed');
});

test('ingest_verify: seal refuses a 0-byte file (empty-green guard)', () => {
  const dir = tmp();
  const z = path.join(dir, 'zero.mov');
  fs.writeFileSync(z, '');
  assert.throws(() => sealFiles([z]), /0 bytes/);
});

test('dupes are found by HASH, not name', () => {
  const dir = tmp();
  const a = path.join(dir, 'A001C001.mov');
  const b = path.join(dir, 'copy_of_A001C001.mov');
  const c = path.join(dir, 'different.mov');
  fs.writeFileSync(a, 'same-content');
  fs.writeFileSync(b, 'same-content'); // dup content, different name
  fs.writeFileSync(c, 'other');
  const r = findDupesByHash([a, b, c]);
  assert.equal(r.dupeGroups, 1);
  assert.deepEqual(r.dupes[0].names.sort(), ['A001C001.mov', 'copy_of_A001C001.mov']);
});

test('relink_manifest: a path moved between systems takes the target root\'s separators', () => {
  const opts = { checkExists: false };
  const toWin = relinkManifest(['/Volumes/RAID/day1/A001C001.mov'], [{ from: '/Volumes/RAID', to: 'D:\\media' }], opts);
  assert.equal(toWin.relinkable[0].to, 'D:\\media\\day1\\A001C001.mov');
  const toPosix = relinkManifest(['D:\\media\\day1\\A001C001.mov'], [{ from: 'D:\\media', to: '/Volumes/RAID' }], opts);
  assert.equal(toPosix.relinkable[0].to, '/Volumes/RAID/day1/A001C001.mov');
  const mixed = relinkManifest(['D:\\media/day1\\A001C001.mov'], [{ from: 'D:\\media', to: '/Volumes/RAID' }], opts);
  assert.equal(mixed.relinkable[0].to, '/Volumes/RAID/day1/A001C001.mov');
  // Same system on both sides: untouched, including a backslash that is part of a POSIX name.
  const same = relinkManifest(['/old/vol/odd\\name.mov'], [{ from: '/old/vol', to: '/new/vol' }], opts);
  assert.equal(same.relinkable[0].to, '/new/vol/odd\\name.mov');
});

test('relink_manifest: a prefix only matches at a path-segment boundary', () => {
  const opts = { checkExists: false };
  const r = relinkManifest(
    ['/Volumes/RAID/a.mov', '/Volumes/RAID2/b.mov', '/Volumes/RAID'],
    [{ from: '/Volumes/RAID', to: '/mnt/new' }],
    opts,
  );
  assert.deepEqual(r.relinkable.map((x) => x.to), ['/mnt/new/a.mov', '/mnt/new']);
  // The sibling volume is not this mapping's to move.
  assert.deepEqual(r.unmapped, ['/Volumes/RAID2/b.mov']);
  // A mapping written with its trailing separator means the same thing.
  const slash = relinkManifest(['/Volumes/RAID/a.mov'], [{ from: '/Volumes/RAID/', to: '/mnt/new/' }], opts);
  assert.equal(slash.relinkable[0].to, '/mnt/new/a.mov');
});

test('relink_manifest: longest-prefix wins, missing target stays offline', () => {
  const dir = tmp();
  const present = path.join(dir, 'new', 'A001C001.mov');
  fs.mkdirSync(path.dirname(present), { recursive: true });
  fs.writeFileSync(present, 'x');
  const r = relinkManifest(['/old/vol/A001C001.mov', '/old/vol/A001C002.mov', '/unmapped/x.mov'], [{ from: '/old/vol', to: path.join(dir, 'new') }]);
  assert.equal(r.relinkableCount, 1);
  assert.equal(r.relinkable[0].to, present);
  assert.ok(r.stillOffline.some((s) => s.from.endsWith('A001C002.mov')));
  assert.deepEqual(r.unmapped, ['/unmapped/x.mov']);
});

test('relink_manifest: a $ in the target prefix is kept as typed', () => {
  // The prefix used to go through String.replace as a replacement string, so
  // `$$` became `$` and `$&` became the matched source prefix.
  const r = relinkManifest(['/old/vol/A001C001.mov'], [{ from: '/old/vol', to: '/new/Spot $$ 30s $&' }], { checkExists: false });
  assert.equal(r.relinkable[0].to, '/new/Spot $$ 30s $&/A001C001.mov');
});

test('rename_plan REFUSES camera originals and flags collisions', () => {
  const r = renamePlan(['A001C001.mov', 'interview_wide.mov', 'interview_cu.mov'], { find: 'interview_.*', replace: 'EP012_INT.mov' });
  const cam = r.plan.find((p) => p.from === 'A001C001.mov');
  assert.equal(cam.action, 'refuse-camera-original');
  // Both interviews map to the same target → collision.
  assert.equal(r.collisions, 2);
});

test('rename_plan flags a target a name in the set keeps', () => {
  // The refusal protects the camera original; the plan must not then propose
  // renaming another file onto it.
  const r = renamePlan(['A001_C001.mov', 'dailies_A001_C001.mov'], { find: 'dailies_', replace: '' });
  assert.equal(r.plan.find((p) => p.from === 'A001_C001.mov').action, 'refuse-camera-original');
  assert.equal(r.plan.find((p) => p.from === 'dailies_A001_C001.mov').action, 'collision');
  assert.equal(r.collisions, 1);
  assert.equal(r.renameCount, 0);
  // Same for a name the find leaves alone.
  const n = renamePlan(['shot_b.mov', 'b.mov'], { find: 'shot_', replace: '' });
  assert.equal(n.plan.find((p) => p.from === 'shot_b.mov').action, 'collision');
  assert.equal(n.collisions, 1);
});

test('rename_plan treats names differing only in case or Unicode form as one file', () => {
  // macOS (default APFS) and Windows file systems ignore case, and APFS ignores Unicode
  // normalization: renaming onto `A001.mov` overwrites `a001.mov`.
  const r = renamePlan(['take_A.mov', 'a.mov'], { find: 'take_', replace: '' });
  assert.equal(r.plan.find((p) => p.from === 'take_A.mov').action, 'collision');
  assert.equal(r.collisions, 1);
  const nfd = 'cafe\u0301.mov'; // é as e + combining accent
  const u = renamePlan(['x_caf\u00e9.mov', nfd], { find: 'x_', replace: '' });
  assert.equal(u.plan.find((p) => p.from === 'x_caf\u00e9.mov').action, 'collision');
  // A case-only rename of one file is its own target, not a collision.
  const c = renamePlan(['clip.MOV'], { find: 'MOV$', replace: 'mov' });
  assert.equal(c.plan[0].action, 'rename');
  assert.equal(c.collisions, 0);
  // On a case-sensitive volume the caller can say so.
  const s = renamePlan(['take_A.mov', 'a.mov'], { find: 'take_', replace: '', caseSensitive: true });
  assert.equal(s.plan.find((p) => p.from === 'take_A.mov').action, 'rename');
  assert.equal(s.caseSensitive, true);
  assert.equal(r.caseSensitive, false);
});

test('reel_normalize flags a reel already at its normalized name', () => {
  const r = reelNormalize(['card1', 'CARD001']);
  assert.equal(r.plan.find((p) => p.from === 'card1').action, 'collision');
  assert.equal(r.collisions, 1);
  assert.equal(r.normalizeCount, 0);
});

test('reel_normalize uppercases and zero-pads', () => {
  const r = reelNormalize(['a1', 'a02', 'B003']);
  assert.equal(r.plan.find((p) => p.from === 'a1').to, 'A001');
  assert.equal(r.plan.find((p) => p.from === 'B003').action, 'noop');
});

test('project_hygiene finds offline, dupes, mixed-fps, empty bins, unlabeled versions', () => {
  const r = projectHygiene({
    clips: [
      { id: 'c1', online: false, hash: 'h1' },
      { id: 'c2', online: true, hash: 'h2' },
      { id: 'c3', online: true, hash: 'h2' }, // dup of c2 by hash
    ],
    timelines: [{ name: 'TL1', fps: 24, clipFps: [24, 25] }],
    bins: [
      { name: 'Empty', clipCount: 0 },
      { name: 'Full', clipCount: 3 },
    ],
    versions: [{ name: 'v1', label: 'approved' }, { name: 'v2' }],
  });
  assert.equal(r.clean, false);
  assert.deepEqual(r.findings.offlineClips, ['c1']);
  assert.equal(r.findings.dupes[0].ids.sort().join(','), 'c2,c3');
  assert.deepEqual(r.findings.mixedFpsTimelines, ['TL1']);
  assert.deepEqual(r.findings.emptyBins, ['Empty']);
  assert.deepEqual(r.findings.unlabeledVersions, ['v2']);
});

test('turnover_package assembles a dated, checksummed, categorized manifest', () => {
  const dir = tmp();
  const grade = path.join(dir, 'shot.mov');
  const ref = path.join(dir, 'ref.mov');
  fs.writeFileSync(grade, 'graded');
  fs.writeFileSync(ref, 'reference');
  const r = turnoverPackage(
    [
      { path: grade, category: 'color', role: 'hero' },
      { path: ref, category: 'reference' },
    ],
    { date: '20260101', name: 'EP012_COLOR', handles: 12 },
  );
  assert.equal(r.folder, '20260101_EP012_COLOR_TransferFiles');
  assert.equal(r.fileCount, 2);
  assert.equal(r.categories.color.length, 1);
  assert.ok(r.categories.color[0].sha256);
  assert.equal(r.handles, 12);
});

// ── TC + sync (pure) ──────────────────────────────────────────────────
test('tcToFrames / framesToTc round-trip at 24fps', () => {
  assert.equal(tcToFrames('01:00:00:00', 24), 24 * 3600);
  assert.equal(tcToFrames('00:00:02:12', 24), 60);
  assert.equal(framesToTc(60, 24), '00:00:02:12');
});

test('sync pairs picture↔sound by TC and flags MOS + drift on long takes', () => {
  const r = syncByTC(
    [
      { id: 'P1', type: 'picture', tcStart: '01:00:00:00', durationFrames: 5000, fps: 24 },
      { id: 'S1', type: 'sound', tcStart: '01:00:00:05', durationFrames: 5010, fps: 24 }, // +5f offset, +10f drift
      { id: 'P2', type: 'picture', tcStart: '02:00:00:00', durationFrames: 100, fps: 24, hasAudio: false }, // MOS
    ],
    { driftToleranceFrames: 2, longTakeFrames: 3600 },
  );
  const pair = r.pairs.find((p) => p.picture === 'P1');
  assert.equal(pair.sound, 'S1');
  assert.equal(pair.offsetFrames, 5);
  assert.equal(pair.drift.flagged, true, 'long-take drift flagged');
  assert.ok(r.mos.some((m) => m.id === 'P2'));
});

test('sync compares timecode across clips of different frame rates', () => {
  // 24fps picture, sound recorder at 30fps TC: same start, same 10 s.
  const r = syncByTC([
    { id: 'P1', type: 'picture', tcStart: '14:30:00:00', durationFrames: 240, fps: 24 },
    { id: 'S1', type: 'sound', tcStart: '14:30:00:00', durationFrames: 300, fps: 30 },
    { id: 'P2', type: 'picture', tcStart: '14:31:00:00', durationFrames: 240, fps: 24 },
    { id: 'S2', type: 'sound', tcStart: '14:31:00:15', durationFrames: 300, fps: 30 }, // +0.5 s
  ]);
  assert.deepEqual(
    r.pairs.map((p) => [p.picture, p.sound, p.offsetFrames, p.drift.lenDeltaFrames]),
    [
      ['P1', 'S1', 0, 0],
      ['P2', 'S2', 12, 0],
    ],
  );
  assert.deepEqual(r.mos, []);
});

test('sync compares drop-frame and non-drop timecode by the time they name', () => {
  const pairOf = (picture, sound) =>
    syncByTC([
      { id: 'P', type: 'picture', durationFrames: 10 * Math.round(picture.fps), ...picture },
      { id: 'S', type: 'sound', durationFrames: 10 * Math.round(sound.fps), ...sound },
    ]).pairs[0]?.offsetFrames;
  const drop = { tcStart: '14:30:00;00', fps: 29.97 };
  for (const fps of [23.976, 24, 25, 29.97, 59.94]) {
    const nonDrop = { tcStart: '14:30:00:00', fps };
    assert.equal(pairOf(nonDrop, drop), 0, `drop-frame sound, ${fps} picture`);
    assert.equal(pairOf(drop, nonDrop), 0, `drop-frame picture, ${fps} sound`);
  }
  // Same clock on both sides still counts real frames across the skipped labels.
  assert.equal(pairOf({ tcStart: '14:30:59;28', fps: 29.97 }, { tcStart: '14:31:00;02', fps: 29.97 }), 2);
});

// ── media_inventory (gated) ───────────────────────────────────────────
test('media_inventory probes cards and flags mixed fps', { skip: !FF }, async () => {
  const dir = tmp();
  const c24 = path.join(dir, 'A001C001.mp4');
  const c25 = path.join(dir, 'A001C003.mp4'); // note: C002 missing → card gap
  for (const [f, rate] of [
    [c24, 24],
    [c25, 25],
  ]) {
    const r = spawnSync('ffmpeg', ['-v', 'error', '-f', 'lavfi', '-i', `testsrc=duration=1:size=160x120:rate=${rate}`, '-pix_fmt', 'yuv420p', '-y', f], {
      encoding: 'utf8',
    });
    assert.equal(r.status, 0, r.stderr);
  }
  const inv = mediaInventory([c24, c25]);
  assert.equal(inv.count, 2);
  assert.equal(inv.consistency.mixedFps, true);
  assert.ok(inv.consistency.cardGaps.some((g) => g.reel === 'A001' && g.missing.includes(2)));
});
