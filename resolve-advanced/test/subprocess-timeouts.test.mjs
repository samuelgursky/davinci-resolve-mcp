/** A program the server starts must have an end: a dead network volume never answers. */

import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';

const require = createRequire(import.meta.url);
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const { analyzeMediaList } = require('../vendor/conform-qc/repair/media-analysis.js');
const { LocalFfmpegFrameSampler } = require('../vendor/conform-qc/adapters/local-ffmpeg-sampler.js');

function sources(dir, out = []) {
  for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, e.name);
    if (e.isDirectory()) {
      if (!['node_modules', 'test', '__tests__', 'tools-dev'].includes(e.name)) sources(full, out);
    } else if (/\.m?js$/.test(e.name)) out.push(full);
  }
  return out;
}

/** The text of a call, from its name to the matching parenthesis. */
function callText(src, at) {
  let depth = 0;
  for (let i = src.indexOf('(', at); i < src.length; i++) {
    if (src[i] === '(') depth += 1;
    else if (src[i] === ')' && --depth === 0) return src.slice(at, i + 1);
  }
  return src.slice(at);
}

test('every program started has a time limit', () => {
  const offenders = [];
  for (const file of [...sources(path.join(ROOT, 'server')), ...sources(path.join(ROOT, 'vendor', 'conform-qc'))]) {
    const src = fs.readFileSync(file, 'utf8');
    for (const m of src.matchAll(/(?<![\w$])(?:spawnSync|execFileSync|execSync|spawn|execFile|execFileAsync|execFileP)\(/g)) {
      if (/^\s*(\*|\/\/)/.test(src.slice(src.lastIndexOf('\n', m.index) + 1, m.index))) continue;
      const limited = /\btimeout\b/.test(callText(src, m.index)) || /setTimeout\(/.test(src.slice(m.index, m.index + 900));
      if (!limited) offenders.push(`${path.relative(ROOT, file)}:${src.slice(0, m.index).split('\n').length}`);
    }
  }
  assert.deepEqual(offenders, []);
});

const posixOnly = { skip: process.platform === 'win32' ? 'needs an executable script' : false };

function withStuckProgram(fn) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'stuck-'));
  const program = path.join(dir, 'stuck');
  fs.writeFileSync(program, `#!${process.execPath}\nsetTimeout(() => {}, 60000);\n`, 'utf8');
  fs.chmodSync(program, 0o755);
  return Promise.resolve(fn(program, dir)).finally(() => fs.rmSync(dir, { recursive: true, force: true }));
}

test('a probe that never answers is reported, and its folder is not asked again', posixOnly, () => withStuckProgram((program, dir) => {
  const files = ['a.mov', 'b.mov', 'c.mov'].map((n) => {
    fs.writeFileSync(path.join(dir, n), 'x');
    return path.join(dir, n);
  });
  const started = Date.now();
  const r = analyzeMediaList(files, { ffprobePath: program, timeoutMs: 1500 });
  assert.ok(Date.now() - started < 4400, 'one wait, not three');
  assert.deepEqual(r.map((m) => m.ok), [false, false, false]);
  assert.match(r[0].error, /did not answer within/);
  assert.match(r[2].error, /not tried/);
}));

test('a frame grab that never ends is stopped', posixOnly, () => withStuckProgram(async (program, dir) => {
  const media = path.join(dir, 'a.mov');
  fs.writeFileSync(media, 'x');
  await assert.rejects(new LocalFfmpegFrameSampler({ ffmpegPath: program, timeoutMs: 500 }).sample(media, 3, { width: 4, height: 4 }), /stopped after/);
}));

test('looking a project up by name never walks a library that does not answer', () => {
  const offenders = sources(path.join(ROOT, 'server'))
    .filter((f) => path.basename(f) !== 'db-patch.mjs')
    .filter((f) => /import\s*\{[^}]*(?<! as )\bresolveDbPath\b[^}]*\}\s*from\s*'[^']*db-patch/.test(fs.readFileSync(f, 'utf8')))
    .map((f) => path.relative(ROOT, f));
  assert.deepEqual(offenders, [], 'import resolveResponsiveDbPath instead');
});

test('a database path looked up by name is waited for', () => {
  const offenders = [];
  for (const f of sources(path.join(ROOT, 'server')).filter((x) => path.basename(x) !== 'db-patch.mjs')) {
    const text = fs.readFileSync(f, 'utf8');
    if (!text.includes('resolveResponsiveDbPath')) continue;
    const call = path.basename(f) === 'project_read.mjs' ? /(?<!await |function |\.)\b(?:open|resolveDbPath)\(/ : /(?<!await |\.)\b(?:resolveResponsiveDbPath|resolveDbPath)\(/;
    text.split('\n').forEach((line, i) => { if (call.test(line)) offenders.push(`${path.relative(ROOT, f)}:${i + 1}`); });
  }
  assert.deepEqual(offenders, []);
});
