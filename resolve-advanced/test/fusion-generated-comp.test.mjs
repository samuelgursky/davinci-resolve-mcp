/**
 * What a generated .comp says is what the spec said.
 *
 * Text stays text whatever it looks like, a connection exists only where the
 * spec asked for one by name, keyframes reach the file, and the live-call plan
 * carries the same values as the file.
 */

import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createRequire } from 'node:module';

import { OUTPUT_ROOT_ENV } from '../server/output-root.mjs';
import { fusionTool } from '../server/tools/fusion.mjs';

const require = createRequire(import.meta.url);
const fx = require('../vendor/fusion-codec/composition-generator.js');

const OUT = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'fusion-comp-')));
const savedEnv = process.env[OUTPUT_ROOT_ENV];
process.env[OUTPUT_ROOT_ENV] = OUT;
test.after(() => {
  if (savedEnv === undefined) delete process.env[OUTPUT_ROOT_ENV];
  else process.env[OUTPUT_ROOT_ENV] = savedEnv;
  fs.rmSync(OUT, { recursive: true, force: true });
});

const AWKWARD = [
  'Vol. 2 of 3', 'Merge1.Output', 'example.com', 'Mr.Smith', '"quoted"', 'back\\slash\\', 'two\nlines\r\n\tand a tab',
  ']] }, Evil = os.exit(), x = [[', '-- not a comment', '{keyframes}', 'Ünïcødé 字幕 🎬', '\u0000\u001f1', '', 'nil', '0.5',
];

/** Read a double-quoted Lua literal starting at `at`; returns its value. */
function readLua(text, at) {
  assert.equal(text[at], '"');
  const bytes = [];
  for (let i = at + 1; ; i += 1) {
    const ch = text[i];
    assert.ok(ch !== undefined && ch !== '\n', 'unterminated Lua string');
    if (ch === '"') return bytes.join('');
    if (ch !== '\\') { bytes.push(ch); continue; }
    i += 1;
    const digits = /^\d{1,3}/.exec(text.slice(i, i + 3));
    if (digits) { bytes.push(String.fromCharCode(Number(digits[0]))); i += digits[0].length - 1; }
    else bytes.push({ n: '\n', r: '\r', t: '\t' }[text[i]] ?? text[i]);
  }
}
const inputText = (comp, input) => {
  const marker = `${input} = Input { Value = `;
  const at = comp.indexOf(marker);
  assert.ok(at >= 0, `no plain value for ${input} in\n${comp}`);
  return readLua(comp, at + marker.length);
};
const call = async (action, args) => fusionTool.handler({ action, args });

// ── text ────────────────────────────────────────────────────────────────────

test('awkward text survives generate as text, and never becomes a connection', () => {
  for (const text of AWKWARD) {
    const comp = fx.generateComp({ nodes: [{ type: 'TextPlus', name: 'T1', inputs: { StyledText: text } }] });
    assert.equal(inputText(comp, 'StyledText'), text);
    assert.doesNotMatch(comp, /SourceOp/, JSON.stringify(text));
  }
});

test('awkward text survives every shipped template that takes text', () => {
  let checked = 0;
  for (const { name, parameters } of fx.listTemplates()) {
    for (const param of ['text', 'title', 'subtitle', 'font'].filter((k) => k in parameters)) {
      for (const text of AWKWARD.filter(Boolean)) {
        const { compContent } = fx.generateFromTemplate(name, { [param]: text });
        const input = param === 'font' ? 'Font' : 'StyledText';
        const tool = param === 'subtitle' ? compContent.slice(compContent.indexOf('-- Text_Subtitle')) : compContent;
        assert.equal(inputText(tool, input), text, `${name}.${param}`);
        checked += 1;
      }
    }
  }
  assert.ok(checked > 50, `only ${checked} template texts checked`);
});

test('no template parameter is pasted raw', () => {
  const hostile = 'x" }, Evil = os.exit(), y = { "\n';
  let checked = 0;
  for (const { name, parameters } of fx.listTemplates()) {
    for (const [param, { default: value }] of Object.entries(parameters)) {
      const given = typeof value === 'object' ? { r: hostile, g: 0, b: 0 } : hostile;
      let comp = '';
      try { comp = fx.generateFromTemplate(name, { [param]: given }).compContent; } catch (err) { assert.match(err.message, /number/); }
      assert.ok(!comp.includes(hostile), `${name}.${param}`);
      checked += 1;
    }
  }
  assert.ok(checked > 50);
});

test('control: a connection named under connections or effectMask is still a connection', () => {
  const comp = fx.generateComp({
    nodes: [{ type: 'Blur', name: 'Blur1' }, { type: 'EllipseMask', name: 'Mask1' },
      { type: 'Merge', name: 'Merge1', connections: { Background: 'Blur1.Output', Foreground: 'Blur1' }, effectMask: 'Mask1.Mask' }],
  });
  for (const input of ['Background', 'Foreground']) {
    assert.match(comp, new RegExp(`${input} = Input \\{\\s+SourceOp = "Blur1",\\s+Source = "Output",`));
  }
  assert.match(comp, /EffectMask = Input \{\s+SourceOp = "Mask1",\s+Source = "Mask",/);
});

test('text that names a tool in the spec is kept as text and reported', async () => {
  const spec = { nodes: [{ type: 'Blur', name: 'Blur1' }, { type: 'Merge', name: 'Merge1', inputs: { Background: 'Blur1.Output' } }] };
  const res = await call('generate', { spec });
  assert.equal(inputText(res.comp, 'Background'), 'Blur1.Output');
  assert.equal(res.warnings.length, 1);
  assert.match(res.warnings[0], /Merge1\.Background.*connections/);
  const plain = await call('generate', { spec: { nodes: [{ type: 'TextPlus', inputs: { StyledText: 'Vol. 2 of 3' } }] } });
  assert.equal(plain.warnings, undefined);
});

// ── generate_from_template ──────────────────────────────────────────────────

test('generate_from_template returns and writes the .comp itself', async () => {
  const { comp } = await call('generate_from_template', { templateName: 'lower-third', params: { text: 'Ann "A" Lee' } });
  assert.match(comp, /^\{\n\tTools = ordered\(\) \{/);
  assert.equal(inputText(comp, 'StyledText'), 'Ann "A" Lee');
  const outputPath = path.join(OUT, 'third.comp');
  const res = await call('generate_from_template', { templateName: 'lower-third', params: { text: 'Ann "A" Lee' }, outputPath });
  assert.equal(fs.readFileSync(res.outputPath, 'utf8'), comp);
});

// ── tool names ──────────────────────────────────────────────────────────────

test('every connection names a tool the file defines', () => {
  const specs = fx.listTemplates().map(({ name }) => [name, fx.generateFromTemplate(name, {}).compContent]);
  for (const [name, comp] of specs) {
    const defined = new Set([...comp.matchAll(/^\t(\w+) = [\w.]+ \{/gm)].map((m) => m[1]));
    for (const [, source] of comp.matchAll(/SourceOp = "(\w+)"/g)) assert.ok(defined.has(source), `${name}: ${source} is not defined`);
  }
});

test('unnamed tools get distinct names; a repeated name is refused', () => {
  const comp = fx.generateComp({ nodes: [{ type: 'Blur' }, { type: 'Blur' }, { type: 'Fuse.Wave' }, { type: 'Blur', name: 'Blur2' }] });
  const names = [...comp.matchAll(/^\t(\w+) = [\w.]+ \{/gm)].map((m) => m[1]);
  assert.deepEqual(names, ['Blur1', 'Blur3', 'Wave1', 'Blur2']);
  assert.throws(() => fx.generateComp({ nodes: [{ type: 'Blur', name: 'A' }, { type: 'Glow', name: 'A' }] }), /two nodes are named "A"/);
});

// ── keyframes ───────────────────────────────────────────────────────────────

test('spec keyframes and inline keyframes become a spline the input reads', () => {
  const keys = [{ time: 12, value: 0.4 }, { time: 0, value: 0 }];
  const listed = { nodes: [{ type: 'Blur', name: 'Blur1', inputs: { XBlurSize: 0.4 } }], keyframes: keys.map((k) => ({ tool: 'Blur1', input: 'XBlurSize', ...k })) };
  const inline = { nodes: [{ type: 'Blur', name: 'Blur1', inputs: { XBlurSize: { keyframes: keys } } }] };
  for (const spec of [listed, inline]) {
    const comp = fx.generateComp(spec);
    assert.match(comp, /XBlurSize = Input \{\s+SourceOp = "Blur1XBlurSize",\s+Source = "Value",/);
    assert.doesNotMatch(comp, /XBlurSize = Input \{ Value/);
    assert.match(comp, /Blur1XBlurSize = BezierSpline \{/);
    assert.match(comp, /\[0\] = \{ 0, RH = \{ 4, [\d.]+ \}, Flags = \{ Linear = true \} \},\n\s+\[12\] = \{ 0\.4, LH = \{ 8, [\d.]+ \}, Flags/);
  }
});

test('the animated templates are animated', () => {
  for (const [name, input, count] of [['lower-third', 'Width', 4], ['title-card', 'Mix', 1]]) {
    const comp = fx.generateFromTemplate(name, {}).compContent;
    assert.equal([...comp.matchAll(/= BezierSpline \{/g)].length, count, name);
    assert.match(comp, new RegExp(`${input} = Input \\{\\s+SourceOp = `), name);
  }
});

test('a keyframe that cannot be written is refused, not dropped', () => {
  const node = { type: 'Merge', name: 'Merge1', inputs: {}, connections: { Background: 'Blur1.Output' } };
  const gen = (kf) => () => fx.generateComp({ nodes: [node, { type: 'Blur' }], keyframes: [{ tool: 'Merge1', input: 'Blend', time: 0, value: 1, ...kf }] });
  assert.doesNotThrow(gen({}));
  assert.throws(gen({ tool: 'Nope1' }), /Nope1/);
  assert.throws(gen({ value: { x: 0, y: 0 } }), /number/);
  assert.throws(gen({ time: '0] = os.exit(), [1' }), /number/);
  assert.throws(gen({ input: 'Background' }), /both connected and keyframed/);
  assert.throws(gen({ input: 'FrameRenderScript' }), /refused/);
  for (const keyframes of [[], 'x', { time: 0, value: 1 }]) {
    assert.throws(() => fx.generateComp({ nodes: [{ type: 'Blur', inputs: { XBlurSize: { keyframes } } }] }), /at least one/);
  }
  assert.throws(() => fx.generateComp({ nodes: [{ type: 'Blur', name: 'end' }] }), /identifier/);
});

// ── to_api_calls ────────────────────────────────────────────────────────────

test('the live-call plan sets text with a period, points as pairs, and keys as keys', async () => {
  const spec = {
    nodes: [
      { type: 'MediaIn', name: 'MediaIn1' },
      { type: 'TextPlus', name: 'T1', inputs: { StyledText: 'Vol. 2 of 3', Center: { x: 0.5, y: 0.25 }, Size: { keyframes: [{ time: 0, value: 0.1 }, { time: 9, value: 0.2 }] } } },
      { type: 'Fuse.Wave' },
      { type: 'MediaOut', name: 'MediaOut1', connections: { Input: 'T1.Output' } },
    ],
  };
  const { apiCalls } = await call('to_api_calls', { spec });
  const of = (action) => apiCalls.filter((c) => c.action === action).map((c) => c.params);
  assert.deepEqual(of('set_input'), [
    { tool_name: 'T1', input_name: 'StyledText', value: 'Vol. 2 of 3' },
    { tool_name: 'T1', input_name: 'Center', value: [0.5, 0.25] },
  ]);
  assert.deepEqual(of('add_keyframe'), [
    { tool_name: 'T1', input_name: 'Size', time: 0, value: 0.1 }, { tool_name: 'T1', input_name: 'Size', time: 9, value: 0.2 },
  ]);
  // A clip's comp already holds MediaIn1 and MediaOut1; adding them again makes unconnected twins.
  assert.deepEqual(of('add_tool').map((p) => p.name), ['T1', 'Wave1']);
  assert.deepEqual(of('connect').map((p) => [p.target_tool, p.source_tool]), [['MediaOut1', 'T1']]);
});

test('control: a second MediaIn is still added', () => {
  const calls = fx.specToApiCalls({ nodes: [{ type: 'MediaIn' }, { type: 'MediaIn' }] });
  assert.deepEqual(calls.filter((c) => c.action === 'add_tool').map((c) => c.params.name), ['MediaIn2']);
});
