'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const { spawnSync } = require('node:child_process');

const { diffConform, inferOffset } = require('../ops/conform-diff');
const { resolveMedia, ingestHeuristic } = require('../roles');
const { HeadlessResolveDriver } = require('../adapters/resolve-headless-driver');

const truthClip = (seqstart, basename) => ({
  seqstart, source: { basename }, sourceFrame: 10, transform: { zoomX: 1 }, timing: { duration: 24 }, retime: { retimed: false }, flags: {},
});
const dbClip = (start, name) => ({ start, name, duration: 24, mediaStart: 10, zoomX: 1, retimePresent: false });

test('a cut that plays another file is not clean', () => {
  const truth = { clips: [truthClip(0, 'A.mov'), truthClip(24, 'B.mov')], transitions: [] };
  const r = diffConform(truth, { clips: [dbClip(0, 'A.mov'), dbClip(24, 'C.mov')] });
  assert.equal(r.summary.clean, 1);
  assert.deepEqual(r.issues[0].issues, [{ attr: 'source', truth: 'B.mov', db: 'C.mov' }]);
  // A clip given a name of its own in Resolve says nothing about its file.
  assert.equal(diffConform(truth, { clips: [dbClip(0, 'a.MOV'), dbClip(24, 'Interview')] }).summary.clean, 2);
});

test('the start offset is the one most cuts agree on', () => {
  const truth = [0, 24, 60].map((s) => ({ seqstart: s }));
  assert.equal(inferOffset(truth, [86400, 86424, 86460].map((start) => ({ start }))), 86400);
  assert.equal(inferOffset(truth, [86424, 86460].map((start) => ({ start }))), 86400, 'the first cut was dropped on import');
  assert.equal(inferOffset(truth, []), 0);
});

test('4K is read from names with underscores too', () => {
  const versions = [{ name: 'SHOT_010_2K', path: '/2k', width: 2048 }, { name: 'SHOT_010_4K_v02', path: '/4k', width: 10 }];
  assert.equal(resolveMedia({ versions }).path, '/4k');
  assert.equal(ingestHeuristic({ name: 'SHOT_010_4k.mov' }).role, 'finishing');
  assert.equal(ingestHeuristic({ name: 'SHOT_014K.mov' }).role, 'other');
  assert.equal(ingestHeuristic({ name: 'SHOT_4K-2K.mov' }).role, 'proxy');
});

test('a scripting setup the computer already has is kept', () => {
  const kept = { RESOLVE_SCRIPT_API: path.join('opt', 'api'), RESOLVE_SCRIPT_LIB: path.join('opt', 'lib') };
  const before = { ...process.env };
  Object.assign(process.env, kept, { PYTHONPATH: 'mine' });
  try {
    const { env } = new HeadlessResolveDriver();
    assert.equal(env.RESOLVE_SCRIPT_API, kept.RESOLVE_SCRIPT_API);
    assert.equal(env.RESOLVE_SCRIPT_LIB, kept.RESOLVE_SCRIPT_LIB);
    assert.deepEqual(env.PYTHONPATH.split(path.delimiter), [path.join(kept.RESOLVE_SCRIPT_API, 'Modules'), 'mine']);
  } finally {
    for (const k of [...Object.keys(kept), 'PYTHONPATH']) {
      if (before[k] === undefined) delete process.env[k];
      else process.env[k] = before[k];
    }
  }
});

test('the tool list loads without the image library', () => {
  const code = `
    const Module = require('module');
    const load = Module._load;
    Module._load = function (id, ...rest) { if (id === 'sharp') throw new Error('sharp is not installed'); return load.call(this, id, ...rest); };
    console.log(require(${JSON.stringify(path.join(__dirname, '..', 'toolset'))}).TOOLS.length);`;
  const r = spawnSync(process.execPath, ['-e', code], { encoding: 'utf8', timeout: 60000 });
  assert.equal(r.status, 0, r.stderr);
  assert.equal(r.stdout.trim(), '2');
});
