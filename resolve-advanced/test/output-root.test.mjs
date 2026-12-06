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
import { fileURLToPath } from 'node:url';
import { OUTPUT_ROOT_ENV, outputRoots, resolveOutputPath, writeOutputFile } from '../server/output-root.mjs';
import { editorialTool } from '../server/tools/editorial.mjs';
import { drxTool } from '../server/tools/drx.mjs';
import { drtTool } from '../server/tools/drt.mjs';
import { offlineRefTool } from '../server/tools/offline_ref.mjs';
import { callTool } from '../server/index.mjs';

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

test('roots come from the env list, realpath-resolved; the default is the temp dir', () => {
  assert.deepEqual(outputRoots(), [fs.realpathSync.native(ROOT)]);
  assert.deepEqual(outputRoots({}), [fs.realpathSync.native(os.tmpdir())]);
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

// ---- guard -----------------------------------------------------------------

const RAW_WRITE = /\b(?:writeFileSync|writeFile|copyFileSync|copyFile|appendFileSync|appendFile|createWriteStream|renameSync|rename)\s*\(/;

test('GUARD: tool handlers never write files directly — every write goes through output-root', () => {
  const dir = path.join(SERVER, 'tools');
  const offenders = [];
  for (const f of fs.readdirSync(dir).filter((n) => n.endsWith('.mjs'))) {
    fs.readFileSync(path.join(dir, f), 'utf8')
      .split('\n')
      .forEach((line, i) => {
        if (RAW_WRITE.test(line) && !/^\s*(\/\/|\*)/.test(line)) offenders.push(`tools/${f}:${i + 1}: ${line.trim()}`);
      });
  }
  assert.deepEqual(offenders, [], 'route the write through writeToolOutput/resolveOutputPath (server/output-root.mjs)');
});

// Library modules that write a path they are given. Each is reached from a
// tool only with a destination the tool confined first (or, for the DB
// patchers, a project database under the Resolve roots db-patch enforces). A
// new writer must be reviewed the same way before it is added here.
const REVIEWED_LIBRARY_WRITERS = [
  'cdl-io.mjs', // drx.cdl_io: outDir confined by confineLibraryOutputs
  'db-patch.mjs', // project_db: Project.db backup beside a DB under the Resolve roots
  'drp-node-graph-relayout.mjs', // drp.relayout_node_graphs: outputPath confined in drp.mjs
  'drx-write.mjs', // matchers: outDir confined by confineLibraryOutputs
  'grade-transfer.mjs', // drx.grade_transfer / author_look: outPath confined
  'lut-apply.mjs', // drx.lut_apply: outPath confined
  'offline-ref-db.mjs', // offline_ref *_in_project: Project.db backup, project closed
  'offline-ref.mjs', // offline_ref set/clear: outputPath confined; exclusive backup
  'output-root.mjs', // the helper itself
  'reverse-clip-db.mjs', // exclusive write into a private mkdtemp dir
  'subtitle-timeline.mjs', // exclusive (wx) writes; no tool caller
];

test('GUARD: only reviewed library modules write files', () => {
  const writers = fs
    .readdirSync(SERVER)
    .filter((n) => n.endsWith('.mjs'))
    .filter((n) => fs.readFileSync(path.join(SERVER, n), 'utf8').split('\n').some((l) => RAW_WRITE.test(l) && !/^\s*(\/\/|\*)/.test(l)))
    .sort();
  assert.deepEqual(writers, [...REVIEWED_LIBRARY_WRITERS].sort());
});
