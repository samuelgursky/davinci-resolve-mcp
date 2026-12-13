/**
 * A generated .comp carries caller text as data, never as Lua.
 *
 * A .comp is a Lua table that Fusion evaluates when the live server imports
 * it, so caller strings are escaped, numbers are numbers, names are plain
 * identifiers, and the tools and inputs that run code or write files (the
 * same table as src/utils/fusion_input_policy.py) are refused.
 */

import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';

const require = createRequire(import.meta.url);
const fx = require('../vendor/fusion-codec/composition-generator.js');
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

const node = (extra) => ({ type: 'Blur', name: 'Blur1', inputs: {}, ...extra });
const gen = (...nodes) => fx.generateComp({ nodes });

test('file-writing and command tools are refused', () => {
  for (const type of ['Saver', 'saver', 'uSaver', 'RunCommand', 'ExporterFBX']) {
    assert.throws(() => gen(node({ type, name: 'T1' })), /refused/, type);
  }
});

test('installed Fuses and OFX plugins are accepted; other dotted types are not', () => {
  const comp = gen(node({ type: 'Fuse.Wave', name: undefined }), node({ type: 'ofx.com.example.fx.SoftBlur', name: 'Soft1' }));
  assert.match(comp, /\tWave1 = Fuse\.Wave \{/);
  assert.match(comp, /\tSoft1 = ofx\.com\.example\.fx\.SoftBlur \{/);
  assert.match(comp, /ActiveTool = "Soft1"/);
  for (const type of ['Fuse.A.B', 'Fuse.', 'os.execute', 'ofx.', 'ofx.a(1)', 'Fuse.Wave {']) {
    assert.throws(() => gen(node({ type, name: 'T1' })), /node type/, type);
  }
});

test('script inputs are refused', () => {
  for (const name of ['FrameRenderScript', 'FrameRenderScriptNest', 'StartRenderScripts', 'StartEndRenderScripts',
    'EndRenderScripts', 'BTNCS_Execute']) {
    assert.throws(() => gen(node({ inputs: { [name]: 'os.exit()' } })), /runs/, name);
  }
  assert.match(gen(node({ inputs: { Description: 'a script-free note' } })), /Description = Input/);
});

test('a custom tool cannot be given expression text', () => {
  assert.throws(() => gen(node({ type: 'Custom', name: 'C1', inputs: { RedExpression: 'os.exit()' } })), /expression/);
  assert.match(gen(node({ type: 'Custom', name: 'C1', inputs: { NumberIn1: 0.5 } })), /NumberIn1 = Input \{ Value = 0.5 \}/);
});

test('a string cannot break out of its quotes', () => {
  const evil = 'x\\" }, Evil = os.execute("touch /tmp/x"), y = { "\nz';
  const comp = gen(node({ type: 'TextPlus', name: 'Text1', inputs: { StyledText: evil } }));
  const line = comp.split('\n').find((l) => l.includes('StyledText'));
  assert.equal(line, '\t\t\tStyledText = Input { Value = "x\\\\\\" }, Evil = os.execute(\\"touch /tmp/x\\"), y = { \\"\\nz" },');
});

test('numbers, names and keys must be what they claim to be', () => {
  const cases = [
    node({ viewX: '0 }, Evil = os.exit(), x = { 0', viewY: 0 }),
    node({ inputs: { Center: { x: 'os.exit()', y: 0 } } }),
    node({ inputs: { Color: { r: 1, g: 'os.exit()', b: 0 } } }),
    node({ inputs: { Blend: Number.NaN } }),
    node({ inputs: { Blend: { keyframes: [{ time: 'os.exit()', value: 1 }] } } }),
    node({ inputs: { Table: { 'a = os.exit(), b': 1 } } }),
    node({ inputs: { 'Size = os.exit(), X': 1 } }),
    node({ name: 'Blur1", Evil = os.exit(), x = "' }),
    node({ type: 'Blur os.exit()' }),
    node({ connections: { Input: 'Bad"Tool.Output' } }),
    node({ effectMask: 'Mask1.Mask"' }),
  ];
  for (const spec of cases) {
    assert.throws(() => gen(spec), /Fusion|number|identifier|refused/, JSON.stringify(spec));
  }
});

test('ordinary specs and every shipped template still generate', () => {
  const comp = gen(
    node({ inputs: { XBlurSize: 2.5, Label: 'Mr. "Q" Smith', Center: { x: 0.5, y: 0.5 } }, viewX: 0, viewY: 0 }),
    { type: 'Merge', name: 'Merge1', connections: { Background: 'Blur1.Output' }, effectMask: 'Blur1' },
  );
  assert.match(comp, /Label = Input \{ Value = "Mr\. \\"Q\\" Smith" \}/);
  assert.match(comp, /Background = Input \{\n\t+SourceOp = "Blur1",\n\t+Source = "Output",/);
  for (const { name } of fx.listTemplates()) {
    assert.ok(fx.generateFromTemplate(name, {}).compContent.length > 0, name);
  }
});

test('the denied tool table matches the live server', () => {
  const py = fs.readFileSync(path.join(ROOT, '..', 'src', 'utils', 'fusion_input_policy.py'), 'utf8');
  const block = py.slice(py.indexOf('DENIED_TOOL_TYPES'), py.indexOf('EXPRESSION_TOOL_TYPES'));
  const pyNames = [...block.matchAll(/^\s+"([A-Za-z0-9_.]+)":/gm)].map((m) => m[1]).sort();
  assert.deepEqual([...fx.DENIED_TOOL_TYPES].sort(), pyNames);
});
