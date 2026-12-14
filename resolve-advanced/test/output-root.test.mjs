/**
 * GHSA-8vh3-54gx-85jp: whole-path output arguments (outputPath, outPath,
 * output, outDir, emitDir) went straight to fs.writeFile, so a prompt-injected
 * agent could replace any file the user can write. Covers the resolver, the
 * tool layer end to end, and a guard that keeps raw writes out of the tools.
 *
 * Hermetic: RESOLVE_ADVANCED_OUTPUT_DIR points at a fresh directory ROOT, and
 * OUTSIDE is a sibling directory that must never be written.
 */
import { test, after } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import { OUTPUT_ROOT_ENV, SHARED_OUTPUT_ROOT_ENV, outputRoots, resolveOutputPath, windowsTextProblem, writeOutputFile } from '../server/output-root.mjs';
import { drpTool } from '../server/tools/drp.mjs';
import { relayoutDrpNodeGraphs } from '../server/drp-node-graph-relayout.mjs';
import { frameOutputPath } from '../server/extract-frames.mjs';
import { makeSamplers } from '../server/qc-sampler.mjs';
import { editorialTool } from '../server/tools/editorial.mjs';
import { drxTool } from '../server/tools/drx.mjs';
import { drtTool } from '../server/tools/drt.mjs';
import { offlineRefTool } from '../server/tools/offline_ref.mjs';
import { callTool } from '../server/index.mjs';

const require = createRequire(import.meta.url);
const HERE = path.dirname(fileURLToPath(import.meta.url));
const SERVER = path.join(HERE, '..', 'server');

const BASE = fs.mkdtempSync(path.join(os.tmpdir(), 'output-root-'));
const ROOT = path.join(BASE, 'root');
const OUTSIDE = path.join(BASE, 'outside');
fs.mkdirSync(ROOT);
fs.mkdirSync(OUTSIDE);
const savedEnv = process.env[OUTPUT_ROOT_ENV];
process.env[OUTPUT_ROOT_ENV] = ROOT;
after(() => {
  if (savedEnv === undefined) delete process.env[OUTPUT_ROOT_ENV];
  else process.env[OUTPUT_ROOT_ENV] = savedEnv;
  fs.rmSync(BASE, { recursive: true, force: true });
});

const HOME = path.join(BASE, 'home');
for (const name of ['Documents', 'Movies', 'Desktop', 'Downloads', 'Library/Preferences']) fs.mkdirSync(path.join(HOME, name), { recursive: true });
/** Run `fn` with a made-up home folder and these output variables only. */
function withHome(fn, env = {}) {
  const names = ['HOME', 'USERPROFILE', 'DAVINCI_RESOLVE_MCP_ANALYSIS_ROOT', OUTPUT_ROOT_ENV, SHARED_OUTPUT_ROOT_ENV];
  const saved = names.map((name) => process.env[name]);
  const set = (name, value) => (value === undefined ? delete process.env[name] : (process.env[name] = value));
  for (const name of names) set(name, { HOME, USERPROFILE: HOME, ...env }[name]);
  try {
    return fn();
  } finally {
    names.forEach((name, i) => set(name, saved[i]));
  }
}

const VICTIM_TEXT = 'precious user content\n';
function victim(dir, name = 'victim.txt') {
  const p = path.join(dir, name);
  fs.writeFileSync(p, VICTIM_TEXT);
  return p;
}
const EVENTS = [
  {
    id: 'e1', track: 'V', type: 'cut', source: 'a.mov', source_basename: 'a.mov', name: 'clip', reel: 'AX',
    recIn: 0, recOut: 24, srcIn: 0, srcOut: 24, speed: 1, record_in: 0, record_out: 24, source_in: 0, source_out: 24,
  },
];
const edlArgs = (outputPath, extra = {}) => ({ target: 'edl', name: 'x', fps: 24, events: EVENTS, outputPath, ...extra });

// ---- resolver --------------------------------------------------------------

test('roots come from the env list, realpath-resolved; the default is the standard folders', () => {
  assert.deepEqual(outputRoots(), [fs.realpathSync.native(ROOT)]);
  const standard = withHome(() => outputRoots({}));
  assert.ok(standard.includes(fs.realpathSync.native(os.tmpdir())));
  assert.ok(standard.includes(fs.realpathSync.native(path.join(HOME, 'Documents'))));
  assert.ok(!standard.includes(fs.realpathSync.native(HOME)), 'never the home folder itself');
  const both = outputRoots({ [OUTPUT_ROOT_ENV]: `${ROOT}${path.delimiter}${OUTSIDE}` });
  assert.equal(both.length, 2);
  assert.deepEqual(outputRoots({ [OUTPUT_ROOT_ENV]: 'relative/dir' }), [], 'relative roots are ignored');
});

test('a new file inside the root resolves to the caller spelling', () => {
  const p = path.join(ROOT, 'sub', 'new.drt');
  assert.equal(resolveOutputPath(p), p);
});

test('outside the root, relative, traversal and the root itself are refused', () => {
  for (const bad of [
    path.join(OUTSIDE, 'x.drt'),
    path.join(ROOT, '..', 'outside', 'x.drt'),
    'x.drt',
    '',
    path.join(ROOT, 'a\0b'),
    os.homedir(),
  ]) {
    assert.throws(() => resolveOutputPath(bad), /refused/, JSON.stringify(bad));
  }
  assert.throws(() => resolveOutputPath(ROOT), /output root itself/);
  assert.equal(resolveOutputPath(ROOT, { kind: 'dir' }), ROOT);
});

test('an existing file is refused unless overwrite, and a directory is never a file target', () => {
  const v = victim(ROOT, 'exists.txt');
  assert.throws(() => resolveOutputPath(v), /already exists/);
  assert.equal(resolveOutputPath(v, { overwrite: true }), v);
  assert.throws(() => resolveOutputPath(ROOT + path.sep + '.', { overwrite: true }), /root itself|directory/);
  assert.throws(() => resolveOutputPath(v, { kind: 'dir' }), /not a directory/);
});

test('symlinks: a link at the target, or a linked parent that leads out, is refused', () => {
  const target = victim(OUTSIDE, 'linked-victim.txt');
  const link = path.join(ROOT, 'link.txt');
  fs.symlinkSync(target, link);
  assert.throws(() => resolveOutputPath(link, { overwrite: true }), /symbolic link/);
  const dirLink = path.join(ROOT, 'escape');
  fs.symlinkSync(OUTSIDE, dirLink);
  assert.throws(() => resolveOutputPath(path.join(dirLink, 'new.drt')), /outside the output root/);
  assert.throws(() => resolveOutputPath(dirLink, { kind: 'dir' }), /symbolic link/);
  assert.equal(fs.readFileSync(target, 'utf8'), VICTIM_TEXT);
});

test('an approved folder may itself be a link', () => {
  const linkedRoot = path.join(BASE, 'linked-root');
  fs.symlinkSync(OUTSIDE, linkedRoot);
  withHome(() => {
    assert.equal(resolveOutputPath(linkedRoot, { kind: 'dir' }), linkedRoot);
    assert.equal(resolveOutputPath(path.join(linkedRoot, 'a.edl')), path.join(linkedRoot, 'a.edl'));
  }, { [OUTPUT_ROOT_ENV]: linkedRoot });
});

test('writeOutputFile is exclusive by default and never follows a link', async () => {
  const p = path.join(ROOT, 'excl.txt');
  await writeOutputFile(p, 'one');
  await assert.rejects(() => writeOutputFile(p, 'two'), { code: 'EEXIST' });
  await writeOutputFile(p, 'three', { overwrite: true });
  assert.equal(fs.readFileSync(p, 'utf8'), 'three');
  if (fs.constants.O_NOFOLLOW) {
    const target = victim(OUTSIDE, 'nofollow.txt');
    const link = path.join(ROOT, 'nofollow-link.txt');
    fs.symlinkSync(target, link);
    await assert.rejects(() => writeOutputFile(link, 'pwned', { overwrite: true }));
    await assert.rejects(() => writeOutputFile(link, 'pwned'));
    assert.equal(fs.readFileSync(target, 'utf8'), VICTIM_TEXT);
  }
});

// ---- tool layer ------------------------------------------------------------

test('editorial.convert_to_interchange: the advisory PoC no longer replaces a file outside the root', async () => {
  const v = victim(OUTSIDE);
  await assert.rejects(
    () => editorialTool.handler({ action: 'convert_to_interchange', args: edlArgs(v) }),
    /outside the output root/,
  );
  assert.equal(fs.readFileSync(v, 'utf8'), VICTIM_TEXT);
  // and through the MCP dispatch path too
  const res = await callTool(editorialTool, { action: 'convert_to_interchange', args: edlArgs(v, { overwrite: true }) });
  assert.equal(res.isError, true);
  assert.equal(fs.readFileSync(v, 'utf8'), VICTIM_TEXT);
});

test('editorial.convert_to_interchange: inside the root it writes new files, and replaces only with overwrite', async () => {
  const out = path.join(ROOT, 'cut.edl');
  const r = await editorialTool.handler({ action: 'convert_to_interchange', args: edlArgs(out) });
  assert.equal(r.outputPath, out);
  assert.match(fs.readFileSync(out, 'utf8'), /^TITLE: x/);
  const v = victim(ROOT, 'keep.edl');
  await assert.rejects(() => editorialTool.handler({ action: 'convert_to_interchange', args: edlArgs(v) }), /already exists/);
  assert.equal(fs.readFileSync(v, 'utf8'), VICTIM_TEXT);
  await editorialTool.handler({ action: 'convert_to_interchange', args: edlArgs(v, { overwrite: true }) });
  assert.match(fs.readFileSync(v, 'utf8'), /^TITLE: x/);
});

test('drx.generate and drt.author refuse destinations outside the root', async () => {
  const v1 = victim(OUTSIDE, 'grade.drx');
  await assert.rejects(
    () => drxTool.handler({ action: 'generate', args: { gradeParams: { saturation: 60 }, outputPath: v1, overwrite: true } }),
    /outside the output root/,
  );
  assert.equal(fs.readFileSync(v1, 'utf8'), VICTIM_TEXT);
  const v2 = victim(OUTSIDE, 'tl.drt');
  const res = await callTool(drtTool, { action: 'author', args: { outputPath: v2, spec: { timelineName: 'T' } } });
  assert.equal(res.isError, true);
  assert.equal(fs.readFileSync(v2, 'utf8'), VICTIM_TEXT);
});

test('drx batch emitters: outDir outside the root is refused before anything is written', async () => {
  const ccc = '<ColorDecisionList><ColorDecision><ColorCorrection id="A001"><SOPNode><Slope>1 1 1</Slope><Offset>0 0 0</Offset><Power>1 1 1</Power></SOPNode></ColorCorrection></ColorDecision></ColorDecisionList>';
  const outDir = path.join(OUTSIDE, 'grades');
  await assert.rejects(() => drxTool.handler({ action: 'cdl_io', args: { content: ccc, outDir } }), /outside the output root/);
  assert.equal(fs.existsSync(outDir), false);
  const inside = path.join(ROOT, 'grades');
  const r = await drxTool.handler({ action: 'cdl_io', args: { content: ccc, outDir: inside } });
  assert.equal(r.imported, 1);
  assert.ok(fs.readdirSync(inside).length >= 1);
});

test('drx library-written outputs (grade_transfer) are confined too', async () => {
  const gen = await drxTool.handler({ action: 'generate', args: { gradeParams: { saturation: 60 } } });
  const content = gen.content ?? gen.drxContent;
  const v = victim(OUTSIDE, 'look.drx');
  await assert.rejects(() => drxTool.handler({ action: 'grade_transfer', args: { content, outPath: v, overwrite: true } }), /outside the output root/);
  assert.equal(fs.readFileSync(v, 'utf8'), VICTIM_TEXT);
});

test('offline_ref: outputPath is required, and it no longer defaults to rewriting the input', async () => {
  const src = victim(OUTSIDE, 'project.drp');
  const links = [{ allTimelines: true, referenceDbId: 'x' }];
  await assert.rejects(() => offlineRefTool.handler({ action: 'set', args: { filePath: src, links } }), /outputPath/);
  await assert.rejects(
    () => offlineRefTool.handler({ action: 'clear', args: { filePath: src, outputPath: src, all: true, overwrite: true } }),
    /outside the output root/,
  );
  assert.equal(fs.readFileSync(src, 'utf8'), VICTIM_TEXT);
  assert.equal(fs.existsSync(`${src}.bak`), false, 'no backup is written beside a source outside the root');
});

// ---- one setting for both servers, and what it never allows -----------------

test('the Python server\'s variable works here too; this server\'s own one wins', () => {
  const real = (p) => fs.realpathSync.native(p);
  assert.deepEqual(outputRoots({ [SHARED_OUTPUT_ROOT_ENV]: OUTSIDE }), [real(OUTSIDE)], 'the list replaces the standard folders');
  assert.deepEqual(outputRoots({ [SHARED_OUTPUT_ROOT_ENV]: OUTSIDE, [OUTPUT_ROOT_ENV]: ROOT }), [real(ROOT)]);
  const both = withHome(() => outputRoots({ [SHARED_OUTPUT_ROOT_ENV]: `default${path.delimiter}${OUTSIDE}` }));
  assert.ok(both.includes(real(OUTSIDE)) && both.includes(real(path.join(HOME, 'Documents'))), '`default` keeps the standard folders');
});

test('the standard folders work; home itself, hidden names, app settings and another drive do not', () => {
  withHome(() => {
    for (const name of ['Documents', 'Movies', 'Desktop', 'Downloads']) {
      const p = path.join(HOME, name, 'cut.edl');
      assert.equal(resolveOutputPath(p), p);
    }
  });
  withHome(
    () => {
      for (const [bad, why] of [
        [path.join(HOME, '.zshrc'), /hidden name/],
        [path.join(HOME, '.config', 'x.json'), /hidden name/],
        [path.join(HOME, 'Documents', '.git', 'hooks', 'post-commit'), /hidden name/],
        [path.join(HOME, 'Documents', 'PowerShell', 'profile.ps1'), /PowerShell/],
        [path.join(HOME, 'Library', 'Preferences', 'x.plist'), /application settings/],
      ]) {
        assert.throws(() => resolveOutputPath(bad, { overwrite: true }), why, bad);
      }
      const fine = path.join(HOME, 'Renders', 'cut.edl');
      assert.equal(resolveOutputPath(fine), fine);
    },
    { [SHARED_OUTPUT_ROOT_ENV]: HOME },
  );
});

test('the refusal names the folder, how to approve it, and that the value replaces the list', () => {
  let text = '';
  // A made-up home: on Windows the real one holds the temp folder, in AppData, which is never suggested.
  withHome(() => {
    try {
      resolveOutputPath(path.join(OUTSIDE, 'x.edl'));
    } catch (e) {
      text = e.message;
    }
  }, { [OUTPUT_ROOT_ENV]: ROOT });
  const folder = fs.realpathSync.native(OUTSIDE);
  assert.ok(text.includes(JSON.stringify(folder)), text);
  assert.ok(text.includes(JSON.stringify(`default${path.delimiter}${folder}`)), text);
  assert.match(text, /no tool call can/);
  assert.match(text, /replaces the folders/);
});

test('analysis state is not an output, but its outputs folder is', () => {
  const analysis = path.join(ROOT, 'analysis');
  fs.mkdirSync(path.join(analysis, 'outputs'), { recursive: true });
  fs.writeFileSync(path.join(analysis, 'analysis_registry.json'), '{}');
  assert.throws(() => resolveOutputPath(path.join(analysis, 'analysis_registry.json'), { overwrite: true }), /never replace/);
  assert.throws(() => resolveOutputPath(path.join(analysis, 'new.json')), /analysis state/);
  const fine = path.join(analysis, 'outputs', 'new.json');
  assert.equal(resolveOutputPath(fine), fine);
});

test('Windows spellings that name another file than they seem to are refused', () => {
  const listed = ['C:\\Users\\me\\Documents', '\\\\nas\\renders'];
  for (const bad of ['\\\\evil\\share\\x.edl', '\\\\?\\C:\\x', 'C:\\Users\\me\\Documents\\a.txt:hidden', 'C:\\Users\\me\\Documents\\x.edl.', 'C:\\Users\\me\\Documents\\.. \\x']) {
    assert.equal(typeof windowsTextProblem(bad, listed), 'string', bad);
  }
  for (const fine of ['C:\\Users\\me\\Documents\\x.edl', 'D:/Renders/x.edl', '\\\\NAS\\Renders\\x.edl']) {
    assert.equal(windowsTextProblem(fine, listed), null, fine);
  }
});

// ---- never an input, never half a file ---------------------------------------

test('an output that is also an input is refused, however it is spelled', async () => {
  const real = path.join(ROOT, 'media');
  fs.mkdirSync(real);
  const source = victim(real, 'source.drp');
  const alias = path.join(ROOT, 'alias');
  fs.symlinkSync(real, alias);
  await assert.rejects(() => relayoutDrpNodeGraphs(path.join(alias, 'source.drp'), { outputPath: source }), /refusing to overwrite the source/);
  for (const action of ['inject_grades', 'relayout_node_graphs']) {
    await assert.rejects(
      () => drpTool.handler({ action, args: { drpPath: path.join(alias, 'source.drp'), ...(action === 'inject_grades' ? { grades: [] } : {}), outputPath: source, overwrite: true } }),
      /cannot also write it/,
      action,
    );
  }
  assert.equal(fs.readFileSync(source, 'utf8'), VICTIM_TEXT);
});

test('replacing a file keeps its mode, leaves no temp file, and a second hard link is never cut loose', async () => {
  const dir = path.join(ROOT, 'replace');
  fs.mkdirSync(dir);
  const p = victim(dir, 'a.txt');
  if (process.platform !== 'win32') fs.chmodSync(p, 0o640);
  const inode = fs.statSync(p).ino;
  await writeOutputFile(resolveOutputPath(p, { overwrite: true }), 'new', { overwrite: true });
  assert.equal(fs.readFileSync(p, 'utf8'), 'new');
  assert.notEqual(fs.statSync(p).ino, inode, 'a complete new file took its place');
  if (process.platform !== 'win32') assert.equal(fs.statSync(p).mode & 0o777, 0o640);
  assert.deepEqual(fs.readdirSync(dir), ['a.txt']);
  fs.linkSync(p, path.join(OUTSIDE, 'second-name.txt'));
  assert.throws(() => resolveOutputPath(p, { overwrite: true }), /hard link/);
});

test('a batch emitter does not replace a file it finds under its own name without overwrite', async () => {
  const content = '<ColorDecisionList><ColorDecision><ColorCorrection id="B001"><SOPNode><Slope>1.1 1 1</Slope><Offset>0 0 0</Offset><Power>1 1 1</Power></SOPNode></ColorCorrection></ColorDecision></ColorDecisionList>';
  const outDir = path.join(ROOT, 'emit');
  fs.mkdirSync(outDir);
  const v = victim(outDir, 'B001.drx');
  await assert.rejects(() => drxTool.handler({ action: 'cdl_io', args: { content, outDir } }), /already exists/);
  assert.equal(fs.readFileSync(v, 'utf8'), VICTIM_TEXT);
  await drxTool.handler({ action: 'cdl_io', args: { content, outDir, overwrite: true } });
  assert.match(fs.readFileSync(v, 'utf8'), /<Body>/);
});

test('qc frames go to a new folder inside tmpDir, never over files already there', () => {
  const tmpDir = path.join(ROOT, 'qc');
  const size = { seqW: 64, seqH: 36, hrW: 64, hrH: 36, decodeW: 64, decodeH: 36 };
  const one = makeSamplers({ ...size, tmpDir }).tmpDir;
  const two = makeSamplers({ ...size, tmpDir }).tmpDir;
  assert.notEqual(one, two);
  assert.equal(path.dirname(one), tmpDir);
  assert.ok(frameOutputPath(one, 'a1').startsWith(one));
});

test('every drx action that fills a folder refuses the same bad folders', async () => {
  const fileThere = victim(ROOT, 'a-file');
  const linked = path.join(ROOT, 'linked-dir');
  fs.symlinkSync(OUTSIDE, linked);
  const before = fs.readdirSync(OUTSIDE);
  for (const action of ['level_clips', 'skin_match', 'shot_match', 'cdl_io', 'white_balance_match', 'contrast_normalize', 'tone_curve_transfer', 'match_to_reference', 'saturation_match', 'black_balance', 'extract_frames']) {
    for (const outDir of [OUTSIDE, path.join(ROOT, '..', 'outside'), linked, path.join(linked, 'x'), path.join(ROOT, '.hidden'), fileThere, 'relative']) {
      await assert.rejects(() => drxTool.handler({ action, args: { clips: [], content: '', outDir, overwrite: true } }), /outDir .* refused/, `${action} ${outDir}`);
    }
  }
  assert.deepEqual(fs.readdirSync(OUTSIDE), before);
});

test('packaging never copies a source over itself, and path helpers read whole folder names', () => {
  const { copyFull } = require('../vendor/conform-qc/packaging/media-ops.js');
  const dir = path.join(ROOT, 'pack');
  fs.mkdirSync(dir);
  const source = victim(dir, 'source.mov');
  fs.symlinkSync(source, path.join(dir, 'alias.mov'));
  assert.throws(() => copyFull(source, path.join(dir, 'alias.mov')), /source file itself/);
  assert.equal(copyFull(source, path.join(dir, 'copy.mov')).bytes, VICTIM_TEXT.length);
  assert.equal(fs.readFileSync(source, 'utf8'), VICTIM_TEXT);

  const { isSafeArchiveEntryName } = require('../vendor/drp-format/utils/safe-archive.js');
  for (const bad of ['C:evil.txt', 'C:\\evil.txt', '..\\evil.txt', '/evil']) assert.equal(isSafeArchiveEntryName(bad), false, bad);
  assert.equal(isSafeArchiveEntryName('SeqContainer/a.xml'), true);

  const { PrefixRemapMediaResolver } = require('../vendor/conform-qc/adapters/rendernode-ffmpeg-sampler.js');
  const remap = new PrefixRemapMediaResolver('/Volumes/A', '/Volumes/B');
  assert.equal(remap.resolve('/Volumes/A/x.mov'), '/Volumes/B/x.mov');
  assert.equal(remap.resolve('/Volumes/AB/x.mov'), '/Volumes/AB/x.mov');
});

// ---- guard -----------------------------------------------------------------

const RAW_WRITE = /\b(?:writeFile|copyFile|appendFile|rename|cp)(?:Sync)?\s*\(|\bcreateWriteStream\s*\(|\.toFile\s*\(|'-y'/;

// Every line in server/ and vendor/ that writes a file itself, per file. A new
// one belongs in output-root.mjs (a tool) or vendor/atomic-write.js (a library);
// add it here only with the reason it can neither follow a link nor replace
// anything a user made.
const REVIEWED_WRITERS = {
  'vendor/atomic-write.js': 3, // the helper itself: two writes into its own new staging file, one rename
  'vendor/audio/format-converter.js': 1, // ffmpeg -y into the staging file writeThrough made
  'vendor/audio/split.js': 1, // the same
  'vendor/audio/trim.js': 1, // the same
  'vendor/conform-qc/packaging/media-ops.js': 3, // the same, through writeMedia
  'server/extract-frames.mjs': 1, // the same
  'server/offline-ref.mjs': 1, // backup beside the source, COPYFILE_EXCL under a free name
  'server/qc-sampler.mjs': 1, // ffmpeg -y inside a new mkdtemp folder
  'server/reverse-clip-db.mjs': 1, // exclusive, inside a new mkdtemp folder
  'vendor/conform-qc/reference/burnin-ocr.js': 1, // inside a new mkdtemp folder
  'vendor/drx-parameters/tools/drx-analyzer.js': 1, // the same
  'vendor/fairlight/index.js': 1, // exclusive, a timestamped backup beside the project database
  'vendor/conform-qc/synthetic/generate.js': 4, // fixture generator; no tool reaches it
};

test('GUARD: only reviewed lines write files; everything else goes through the helpers', () => {
  const found = {};
  const lines = [];
  for (const top of ['server', 'vendor']) {
    for (const name of fs.readdirSync(path.join(SERVER, '..', top), { recursive: true })) {
      const rel = `${top}/${String(name).split(path.sep).join('/')}`;
      if (!/\.(mjs|cjs|js)$/.test(rel) || /\/(__tests__|__fixtures__|test|node_modules)\//.test(rel)) continue;
      fs.readFileSync(path.join(SERVER, '..', rel), 'utf8').split('\n').forEach((line, i) => {
        if (!RAW_WRITE.test(line) || /^\s*(\/\/|\*)/.test(line)) return;
        found[rel] = (found[rel] || 0) + 1;
        lines.push(`${rel}:${i + 1}: ${line.trim()}`);
      });
    }
  }
  assert.deepEqual(found, { ...REVIEWED_WRITERS }, `write through output-root.mjs or vendor/atomic-write.js\n${lines.join('\n')}`);
});
