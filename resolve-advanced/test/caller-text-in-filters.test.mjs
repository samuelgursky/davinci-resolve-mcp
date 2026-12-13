/**
 * Caller text never reaches the module loader or an ffmpeg filter graph.
 *
 *  - a Fusion template name is looked up in the fixed list of shipped
 *    templates; a path to any other module is refused before it loads;
 *  - numbers that end up in a filter (conform.qc dimensions, audio.split
 *    silence settings, audio.trim fades) are numbers, range-checked at the
 *    tool schema and again where the filter is built;
 *  - conform.qc's tmpDir goes through the output-root check;
 *  - every filter in server/ and vendor/ is built by vendor/ffmpeg-filter.js,
 *    and the guard at the bottom fails when a string-built one appears.
 *
 * ffmpeg only ever runs against tiny files this test generates in its own
 * temp folder; those cases skip when ffmpeg is not on PATH.
 */

import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';

import { OUTPUT_ROOT_ENV } from '../server/output-root.mjs';
import { callTool } from '../server/index.mjs';
import { fusionTool } from '../server/tools/fusion.mjs';
import { audioTool } from '../server/tools/audio.mjs';
import { conformTool } from '../server/tools/conform.mjs';
import { makeSamplers } from '../server/qc-sampler.mjs';
import { hasSharp } from '../server/capabilities.mjs';

const require = createRequire(import.meta.url);
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const TEMPLATE_DIR = path.join(ROOT, 'vendor', 'fusion-codec', 'templates');

const OUT = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'filter-guard-')));
const savedEnv = process.env[OUTPUT_ROOT_ENV];
process.env[OUTPUT_ROOT_ENV] = OUT;
test.after(() => {
  if (savedEnv === undefined) delete process.env[OUTPUT_ROOT_ENV];
  else process.env[OUTPUT_ROOT_ENV] = savedEnv;
  fs.rmSync(OUT, { recursive: true, force: true });
});

const HAS_FFMPEG = spawnSync('ffmpeg', ['-version'], { stdio: 'ignore' }).status === 0;
const ffmpeg = (...args) => {
  const r = spawnSync('ffmpeg', ['-v', 'error', '-y', ...args], { encoding: 'utf8' });
  assert.equal(r.status, 0, r.stderr);
};
const errorText = (res) => (res.isError ? res.content.map((c) => c.text).join('\n') : '');
const fresh = (name) => {
  const d = path.join(OUT, `${name}-${Math.random().toString(36).slice(2)}`);
  fs.mkdirSync(d);
  return d;
};

// ── Fusion template names ───────────────────────────────────────────────────

test('a template name that points outside the template folder never loads the module', async () => {
  const dir = fresh('planted');
  const planted = path.join(dir, 'planted.js');
  fs.writeFileSync(planted, 'globalThis.__plantedTemplateRan = true;\nmodule.exports = { generate: () => ({ nodes: [] }) };\n');
  const relative = path.relative(TEMPLATE_DIR, planted).replace(/\.js$/, '');
  for (const name of [relative, relative.split(path.sep).join('/'), planted, planted.replace(/\.js$/, '')]) {
    const res = await callTool(fusionTool, { action: 'generate_from_template', args: { templateName: name } });
    assert.ok(res.isError, `${name} should be refused`);
    assert.match(errorText(res), /not a built-in template/);
  }
  assert.equal(globalThis.__plantedTemplateRan, undefined, 'the planted module ran');
});

test('names that are not templates but resolve on a plain object are refused too', async () => {
  for (const name of ['constructor', '__proto__', 'toString', 'hasOwnProperty', '', 'templates/vignette', 'vignette.js', './vignette', 'VIGNETTE']) {
    const res = await callTool(fusionTool, { action: 'generate_from_template', args: { templateName: name } });
    assert.ok(res.isError, `${JSON.stringify(name)} should be refused`);
    assert.match(errorText(res), /not a built-in template/);
  }
  const fx = require('../vendor/fusion-codec/composition-generator.js');
  assert.equal(fx.loadTemplate('../composition-generator'), null);
  assert.equal(fx.loadTemplate('constructor'), null);
});

test('control: every shipped template file is listed, and each generates a comp through the tool', async () => {
  const files = fs.readdirSync(TEMPLATE_DIR).filter((f) => f.endsWith('.js')).map((f) => f.slice(0, -3)).sort();
  const listed = (await fusionTool.handler({ action: 'list_templates', args: {} })).templates.map((t) => t.name).sort();
  assert.deepEqual(listed, files);
  for (const name of files) {
    const res = await callTool(fusionTool, { action: 'generate_from_template', args: { templateName: name } });
    assert.ok(!res.isError, `${name}: ${errorText(res)}`);
    assert.match(res.content[0].text, /Tools = ordered\(\)/, name);
  }
});

// ── conform.qc sampler numbers and tmpDir ───────────────────────────────────

const QC_BASE = { seqW: 64, seqH: 36, hrW: 64, hrH: 36, decodeW: 64, decodeH: 36, fps: 24 };

test('makeSamplers refuses a dimension that is not a number in range', () => {
  const bad = ['36,metadata=mode=print:file=x', '36', -1, 0, 1e9, 1.5, Infinity, null, [36]];
  for (const key of ['seqW', 'seqH', 'hrW', 'hrH', 'decodeW', 'decodeH']) {
    for (const v of bad) {
      assert.throws(() => makeSamplers({ ...QC_BASE, tmpDir: OUT, [key]: v }), new RegExp(key), `${key}=${JSON.stringify(v)}`);
    }
  }
  for (const v of ['24,metadata', 0, -24, 1e6]) {
    assert.throws(() => makeSamplers({ ...QC_BASE, tmpDir: OUT, fps: v }), /fps/, `fps=${v}`);
  }
  assert.throws(() => makeSamplers({ ...QC_BASE, tmpDir: OUT, refOffset: '1,null' }), /refOffset/);
});

test('a filter injected through a conform.qc dimension does not make ffmpeg write a file', { skip: !HAS_FFMPEG || !hasSharp() }, async () => {
  const dir = fresh('qc-poc');
  const movie = path.join(dir, 'tiny.mp4');
  ffmpeg('-f', 'lavfi', '-i', 'testsrc=s=64x36:d=1:r=24', '-pix_fmt', 'yuv420p', movie);
  const marker = path.join(dir, 'MARK.txt');
  let threw = false;
  try {
    const s = makeSamplers({ ...QC_BASE, referenceMovie: movie, tmpDir: dir, decodeH: `36,metadata=mode=print:file=${marker}` });
    await s.sampleReference({ record_start: 0 });
  } catch {
    threw = true;
  }
  assert.equal(fs.existsSync(marker), false, 'ffmpeg wrote the injected file');
  assert.ok(threw, 'the injected dimension was accepted');
});

test('control: a normal QC sample decodes both sides of a cut', { skip: !HAS_FFMPEG || !hasSharp() }, async () => {
  const dir = fresh('qc-ok');
  const movie = path.join(dir, 'tiny.mp4');
  ffmpeg('-f', 'lavfi', '-i', 'testsrc=s=64x36:d=1:r=24', '-pix_fmt', 'yuv420p', movie);
  const s = makeSamplers({ ...QC_BASE, referenceMovie: movie, tmpDir: dir });
  const ref = await s.sampleReference({ record_start: 3 });
  const conf = await s.sampleConform({ source_path: movie, oracle_source_frame: 3, scale_corrected: 110 });
  assert.equal(ref.length, 64 * 36);
  assert.equal(conf.length, 64 * 36);
});

const QC_TOOL = { op: 'run', lineageDb: path.join(os.tmpdir(), 'no-such.lineage.db'), snapshotId: 1, referenceMovie: '/nonexistent/ref.mov', ...QC_BASE };

test('conform.qc refuses a tmpDir outside the output root', async () => {
  // A sibling of the output root, so outside it.
  const outside = fs.mkdtempSync(path.join(os.tmpdir(), 'filter-guard-outside-'));
  try {
    for (const tmpDir of [outside, path.parse(OUT).root, 'relative/dir']) {
      const res = await callTool(conformTool, { action: 'qc', args: { ...QC_TOOL, tmpDir } });
      assert.ok(res.isError);
      assert.match(errorText(res), /tmpDir .* refused/, tmpDir);
    }
  } finally {
    fs.rmSync(outside, { recursive: true, force: true });
  }
});

test('conform.qc refuses dimensions that are not numbers in range, before anything runs', async () => {
  for (const [key, v] of [['seqW', '64:64:0:0,metadata=mode=print:file=/tmp/x'], ['decodeH', '36,null'], ['hrW', -5], ['fps', 0], ['decodeW', 100000]]) {
    const res = await callTool(conformTool, { action: 'qc', args: { ...QC_TOOL, tmpDir: OUT, [key]: v } });
    assert.ok(res.isError);
    assert.match(errorText(res), new RegExp(key), `${key}=${v}`);
  }
});

test('control: conform.qc accepts a tmpDir inside the output root (fails later, on the missing lineage db)', async () => {
  const res = await callTool(conformTool, { action: 'qc', args: { ...QC_TOOL, tmpDir: fresh('qc-tmp') } });
  assert.doesNotMatch(errorText(res), /tmpDir|seqW|seqH|hrW|hrH|decodeW|decodeH|fps/);
});

// ── audio.split / audio.trim numbers ────────────────────────────────────────

test('audio.split refuses silence settings that are not numbers in range', async () => {
  const output = fresh('split-bad');
  for (const [key, v] of [
    ['silenceThreshold', '-40dB:d=1,ametadata=mode=print:file=/tmp/x'],
    ['silenceThreshold', 10],
    ['silenceMinDuration', '1,anull'],
    ['silenceMinDuration', -1],
    ['interval', 'x'],
    ['timecodes', ['1,anull']],
  ]) {
    const res = await callTool(audioTool, { action: 'split', args: { input: '/nonexistent.wav', output, opts: { [key]: v } } });
    assert.ok(res.isError);
    assert.match(errorText(res), new RegExp(key), `${key}=${JSON.stringify(v)}`);
  }
});

test('audio.trim refuses fades and windows that are not numbers', async () => {
  for (const [key, v] of [['fadeIn', '1,anull'], ['fadeOut', 'x'], ['startTime', '0,anull'], ['preRoll', -1]]) {
    const res = await callTool(audioTool, {
      action: 'trim',
      args: { input: '/nonexistent.wav', output: path.join(OUT, `t-${key}.wav`), durationFrames: 24, opts: { [key]: v } },
    });
    assert.ok(res.isError);
    assert.match(errorText(res), new RegExp(key), `${key}=${JSON.stringify(v)}`);
  }
});

test('the vendored split refuses a non-numeric silence setting even when called directly', async () => {
  const { detectSilencePoints } = require('../vendor/audio/split.js');
  await assert.rejects(() => detectSilencePoints('/nonexistent.wav', { minDuration: '1,anull' }), /minDuration/);
  await assert.rejects(() => detectSilencePoints('/nonexistent.wav', { threshold: '-40dB:d=1' }), /threshold/);
});

function makeTalkWav(dir) {
  const wav = path.join(dir, 'talk.wav');
  ffmpeg(
    '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000:duration=1',
    '-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=mono',
    '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000:duration=1',
    '-filter_complex', '[1:a]atrim=duration=1[s];[0:a][s][2:a]concat=n=3:v=0:a=1', '-ac', '1', wav,
  );
  return wav;
}

test('a filter injected through audio.split does not make ffmpeg write a file', { skip: !HAS_FFMPEG }, async () => {
  const dir = fresh('split-poc');
  const wav = makeTalkWav(dir);
  const marker = path.join(dir, 'MARK.txt');
  const res = await callTool(audioTool, {
    action: 'split',
    args: { input: wav, output: path.join(dir, 'segs'), opts: { silenceMinDuration: `0.5,ametadata=mode=print:file=${marker}` } },
  });
  assert.equal(fs.existsSync(marker), false, 'ffmpeg wrote the injected file');
  assert.ok(res.isError, 'the injected value was accepted');
});

test('control: audio.split on silence and audio.trim with fades still work', { skip: !HAS_FFMPEG }, async () => {
  const dir = fresh('split-ok');
  const wav = makeTalkWav(dir);
  const split = await callTool(audioTool, {
    action: 'split',
    args: { input: wav, output: path.join(dir, 'segs'), mode: 'silence', opts: { silenceThreshold: -50, silenceMinDuration: 0.5 } },
  });
  assert.ok(!split.isError, errorText(split));
  assert.equal(JSON.parse(split.content[0].text).count, 2);
  const out = path.join(dir, 'trimmed.wav');
  const trim = await callTool(audioTool, {
    action: 'trim',
    args: { input: wav, output: out, durationFrames: 48, opts: { startTime: 0, fadeIn: 0.1, fadeOut: 0.2 } },
  });
  assert.ok(!trim.isError, errorText(trim));
  assert.ok(fs.statSync(out).size > 0);
});

// ── the filter builder ──────────────────────────────────────────────────────

test('the filter builder escapes text and refuses bad numbers', () => {
  const ff = require('../vendor/ffmpeg-filter.js');
  assert.equal(ff.filter('scale', [1200, 720]), 'scale=1200:720');
  assert.equal(ff.filter('silencedetect', { noise: ff.text(`${-40}dB`), d: 0.5 }), 'silencedetect=noise=-40dB:d=0.5');
  assert.equal(ff.chain([ff.filter('scale', [2, 2]), ff.filter('format', [ff.text('gray')])]), 'scale=2:2,format=gray');
  // Two levels of escaping: the option value, then the filter in the graph.
  assert.equal(ff.filter('lut3d', { file: ff.text("/a/b's,c:d;[e]") }), "lut3d=file=/a/b\\\\\\'s\\,c\\\\:d\\;\\[e\\]");
  assert.equal(ff.selectFrame(5), 'select=eq(n\\,5)');
  assert.throws(() => ff.selectFrame(-1), /frame index/);
  assert.equal(ff.filter('afade', { st: 1e-7 }), 'afade=st=0.0000001');
  for (const v of [NaN, Infinity, '5', null, undefined, {}, [1]]) assert.throws(() => ff.filter('scale', [v, 1]), /scale/);
  assert.throws(() => ff.number(5, { field: 'w', min: 6 }), /w/);
  assert.throws(() => ff.number(5.5, { field: 'w', integer: true }), /w/);
  assert.throws(() => ff.filter('scale,movie', [1, 1]), /filter name/);
  assert.throws(() => ff.filter('x', { 'a:b': 1 }), /option name/);
  assert.throws(() => ff.filter('x', [ff.text('a\0b')]), /NUL/);
});

test('control: an escaped path with filter metacharacters reaches ffmpeg as one file name', { skip: !HAS_FFMPEG }, async () => {
  const ff = require('../vendor/ffmpeg-filter.js');
  const dir = fresh('escape');
  const name = process.platform === 'win32' ? "o'dd,[x];y.cube" : "o'dd,[x];y:z.cube";
  const lut = path.join(dir, name);
  fs.writeFileSync(lut, 'LUT_3D_SIZE 2\n0 0 0\n1 0 0\n0 1 0\n1 1 0\n0 0 1\n1 0 1\n0 1 1\n1 1 1\n');
  const png = path.join(dir, 'out.png');
  const vf = ff.chain([ff.filter('lut3d', { file: ff.text(lut) }), ff.filter('format', [ff.text('rgb24')])]);
  ffmpeg('-f', 'lavfi', '-i', 'color=c=red:s=8x8', '-frames:v', '1', '-vf', vf, png);
  assert.ok(fs.statSync(png).size > 0);
});

// ── guard: no string-built filters ──────────────────────────────────────────

const FILTER_FLAG = /['"](-vf|-af|-filter_complex|-lavfi|-filter(?::[va])?|-filter_script(?::[va])?|-filter_complex_script)['"]\s*,\s*/g;

/** Offending lines in one source file: [line, why]. */
export function scanForBuiltFilters(text) {
  const out = [];
  const lineOf = (i) => text.slice(0, i).split('\n').length;
  // A template literal or a concatenation that starts like a filter: name=…${…} / 'name=' + …
  for (const m of text.matchAll(/`[a-z][a-z0-9_]*=[^`]*\$\{/g)) out.push([lineOf(m.index), 'template-literal filter']);
  for (const m of text.matchAll(/['"][a-z][a-z0-9_]*=[^'"\n]*['"]\s*\+/g)) out.push([lineOf(m.index), 'concatenated filter']);
  // Whatever follows a filter flag in an argv must not be assembled in place.
  for (const m of text.matchAll(FILTER_FLAG)) {
    const rest = text.slice(m.index + m[0].length);
    const arg = rest.match(/^(?:'[^'\n]*'|"[^"\n]*"|[^,\]\n)]+)/);
    const a = arg ? arg[0] : rest.slice(0, 40);
    if (a.startsWith('`') || /\+/.test(a) || /^\[/.test(a)) out.push([lineOf(m.index), `filter argument built in place: ${a.trim()}`]);
  }
  return out;
}

function sourceFiles(dir) {
  const out = [];
  for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
    const p = path.join(dir, e.name);
    if (e.isDirectory()) {
      if (['node_modules', 'test', '__tests__', '__fixtures__'].includes(e.name)) continue;
      out.push(...sourceFiles(p));
    } else if (/\.(m?js|cjs)$/.test(e.name)) out.push(p);
  }
  return out;
}

// Computed module paths that are known to be built only from constants in the same file.
const COMPUTED_LOADS = new Set([
  'server/lineage-db.mjs: require(`${V}/parse/index.js`)',
  'server/lineage-db.mjs: require(`${V}/oracle/resolve.js`)',
  'server/tools/audio.mjs: require(`../../vendor/audio/${mod}.js`)',
  'server/tools/conform.mjs: require(`${V}/parse/index.js`)',
  'server/tools/conform.mjs: require(`${V}/oracle/index.js`)',
  'server/tools/conform.mjs: require(`${V}/repair/index.js`)',
  'server/tools/conform.mjs: require(`${V}/packaging/index.js`)',
  'server/tools/conform.mjs: require(`${V}/report/index.js`)',
  'server/tools/conform.mjs: require(`${V}/repair/media-index.js`)',
  'server/tools/conform.mjs: require(`${V}/packaging/surgical-relink.js`)',
  'server/tools/conform.mjs: require(`${V}/repair/media-analysis.js`)',
  'server/tools/conform.mjs: require(`${V}/ops/verify.js`)',
]);

test('guard: no module is loaded from a path computed at run time, beyond the audited constant ones', () => {
  const found = [];
  for (const f of [...sourceFiles(path.join(ROOT, 'server')), ...sourceFiles(path.join(ROOT, 'vendor'))]) {
    const text = fs.readFileSync(f, 'utf8');
    const rel = path.relative(ROOT, f).split(path.sep).join('/');
    for (const m of text.matchAll(/\b(require|import)\(\s*(`[^`]*`|[A-Za-z_$][\w$.]*\s*\)|[^)'"`]*\+)/g)) {
      found.push(`${rel}: ${m[1]}(${m[2].replace(/\s*\)$/, '')})`);
    }
  }
  const unexpected = found.filter((s) => !COMPUTED_LOADS.has(s) && !/`[^$`]*`\)$/.test(s));
  assert.deepEqual(unexpected, [], 'load modules by literal path, or from a fixed name → module table (see vendor/fusion-codec/composition-generator.js)');
});

test('guard: the scanner flags each way of string-building a filter', () => {
  assert.equal(scanForBuiltFilters("a = ['-af', `silencedetect=noise=${t}dB`]").length >= 1, true);
  assert.equal(scanForBuiltFilters("const vf = `scale=${w}:${h}`;").length, 1);
  assert.equal(scanForBuiltFilters("const vf = 'scale=' + w;").length, 1);
  assert.equal(scanForBuiltFilters("args.push('-vf', `${pre},scale`)").length, 1);
  assert.equal(scanForBuiltFilters("args.push('-filter_complex', a + ',' + b)").length, 1);
  assert.equal(scanForBuiltFilters("args.push('-af', 'ebur128=peak=true')").length, 0);
  assert.equal(scanForBuiltFilters("args.push('-vf', ff.filter('scale', [w, h]))").length, 0);
  assert.equal(scanForBuiltFilters("args.push('-vf', vf)").length, 0);
});

test('guard: no filter in server/ or vendor/ is built from strings outside the builder', () => {
  const builder = path.join(ROOT, 'vendor', 'ffmpeg-filter.js');
  const offenders = [];
  for (const f of [...sourceFiles(path.join(ROOT, 'server')), ...sourceFiles(path.join(ROOT, 'vendor'))]) {
    if (f === builder) continue;
    const text = fs.readFileSync(f, 'utf8');
    if (!/ffmpeg|ffprobe/i.test(text)) continue;
    for (const [line, why] of scanForBuiltFilters(text)) offenders.push(`${path.relative(ROOT, f)}:${line} ${why}`);
  }
  assert.deepEqual(offenders, [], 'build ffmpeg filters with vendor/ffmpeg-filter.js, which escapes text and range-checks numbers');
});
