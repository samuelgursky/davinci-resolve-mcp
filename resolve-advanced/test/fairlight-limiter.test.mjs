import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createRequire } from 'node:module';
import assert from 'node:assert/strict';
import test from 'node:test';
import AdmZip from 'adm-zip';
import { fairlightTool } from '../server/tools/fairlight.mjs';

const require = createRequire(import.meta.url);
const fl = require('../vendor/fairlight');
const { mixerLayout } = require('../vendor/fairlight/mixer-layout');
const { recordRuns } = require('../vendor/fairlight/bus-records');
const { inspectLimiters, setCeiling } = require('../vendor/fairlight/limiter');
const { inspectProject } = require('../vendor/fairlight/limiter-project');

const master = 'MediaPool/Master/MpFolder.xml';
const header = '<?xml version="1.0" encoding="UTF-8"?>\n<!--DbAppVer="21.2.2.0009" DbPrjVer="17"-->\n';
const source = new AdmZip(fs.readFileSync(new URL('../vendor/drp-format/templates/empty-project.drp', import.meta.url)));
const base = Buffer.from(source.readAsText(master).match(/<Sm2Sequence [^>]*>\s*<FieldsBlob>([a-f0-9]+)<\/FieldsBlob>/i)[1], 'hex');
const field = fl.parseFieldsBlob(base).entries.find((e) => e.key === 'FLStudioModelBA');
const template = fl.decompressFLModel(field.rawValue.subarray(4));

// Build only the records under test. Never bundle a user's export or plugins.
function fixture(kinds = ['track', 'bus']) {
  const { sections } = mixerLayout(template);
  const ctx = sections.get('EffectContext');
  const context = Buffer.alloc(76);
  context.writeUInt32LE(6);
  for (let i = 0; i < 6; i++) context.writeUInt32LE(27 + i, 4 + i * 8);
  context.writeUInt32LE(6, 48);
  for (let i = 0; i < 6; i++) context.writeUInt32LE(1412 + i, 52 + 4 * i);
  const header = Buffer.alloc(56);
  header.write('EffectPresets');
  [2, 0x77668866, 1, 0, 5, kinds.length].forEach((v, i) => header.writeUInt32LE(v, 32 + i * 4));
  const inserts = kinds.map((kind, i) => {
    const data = Buffer.alloc(i === 0 ? 908 : 904);
    data.writeUInt32LE(kind === 'bus' ? 7 : 0);
    data.writeUInt32LE(data.length - 424, 4);
    data.writeUInt32LE(2, 8);
    data.write('bmd:Limiter:1112362098', 12);
    data.write('Limiter', 384);
    data.writeUInt32LE(3, 424);
    data.writeUInt32LE(4, 428);
    ['INPUT_GAIN', 'THRESHOLD', 'RELEASE', 'SOFT'].forEach((key, j) => {
      data.write('BMDLimiter::' + key, 496 + j * 68);
      data.writeFloatLE(j === 1 && kind === 'bus' ? 0.75 : 0.5, 560 + j * 68);
    });
    return data;
  });
  const presets = Buffer.concat([header, ...inserts]);
  presets.writeUInt32LE(presets.length - 48, 44);
  const model = Buffer.concat([template.subarray(0, ctx.start), context, presets, template.subarray(ctx.end)]);
  model.writeUInt32LE(model.length - 12, 8);
  model.writeUInt32LE(context.length, ctx.start - 4);
  for (const run of recordRuns(model, 1, mixerLayout(model).table)) {
    if (![313, 494].includes(run.length)) continue;
    const r = run.find((e) => e.id === 29);
    if (kinds.includes(run.length === 313 ? 'bus' : 'track')) {
      for (let i = 0; i < r.count; i++) model.writeUInt32LE(1, r.dataStart + 4 * i);
    }
  }
  return model;
}

function project(model, tracks = 1, suffix = Buffer.alloc(0)) {
  const zip = new AdmZip();
  const compressed = Buffer.concat([fl.compressFLModel(model), suffix]);
  const rawValue = Buffer.alloc(4 + compressed.length);
  rawValue.writeUInt32BE(compressed.length);
  compressed.copy(rawValue, 4);
  const hex = fl.encodeFieldsBlob([{ ...field, rawValue }]).toString('hex');
  zip.addFile('project.xml', Buffer.from(header + '<Project/>'));
  zip.addFile(master, Buffer.from(header + '<Sm2Timeline><Sm2Sequence DbId="abc"><FieldsBlob>' + hex + '</FieldsBlob></Sm2Sequence></Sm2Timeline>'));
  const track = '<Sm2TiTrack><Type>1</Type><SubType>0</SubType><Sequence>abc</Sequence></Sm2TiTrack>';
  zip.addFile('SeqContainer/one.xml', Buffer.from(header + '<AudioTrackVec>' + track.repeat(tracks) + '</AudioTrackVec>'));
  zip.addFile('Gallery.xml', Buffer.from('<Gallery>Åä</Gallery>'));
  return zip.toBuffer();
}

test('change every tenth of a dB without touching the other insert or source', () => {
  const model = fixture();
  const before = Buffer.from(model);
  const expected = [{ target: 'track', ceilingDbtp: -12, bypassed: false }, { target: 'bus', ceilingDbtp: -6, bypassed: false }];
  assert.deepEqual(inspectLimiters(model), expected);
  for (let i = -240; i <= 0; i++) {
    if (i === -60) continue;
    const updated = setCeiling(model, 'bus', -6, i / 10);
    assert.deepEqual(inspectLimiters(updated), [expected[0], { ...expected[1], ceilingDbtp: i / 10 }]);
    assert.ok(setCeiling(updated, 'bus', i / 10, -6).equals(before));
  }
  assert.ok(model.equals(before));
  assert.equal(inspectLimiters(setCeiling(model, 'track', -12, 0))[1].ceilingDbtp, -6);
});

test('refuse stale, absent, ambiguous, bypassed and malformed inserts', () => {
  const bus = fixture(['bus']);
  const pos = mixerLayout(bus).sections.get('EffectPresets').start + 8;
  for (const v of [-25, 0.1, -6, -5.12, NaN, Infinity, '-3']) assert.throws(() => setCeiling(bus, 'bus', -6, v));
  assert.throws(() => setCeiling(bus, 'track', -6, -1), /No native/);
  assert.throws(() => setCeiling(bus, 'bus', -5, -1), /changed/);
  assert.throws(() => inspectLimiters(fixture(['bus', 'bus'])), /layout/);
  for (const off of [0, 4, 12, 284, 384, 424, 428, 496, 564, 628, 632, 700]) {
    const bad = Buffer.from(bus);
    bad.writeUInt32LE(0xffffffff, pos + off);
    assert.throws(() => inspectLimiters(bad), /layout/);
  }
  bus.writeUInt32LE(0, pos);
  assert.throws(() => inspectLimiters(bus), /layout/);
  bus.writeUInt32LE(7, pos);
  bus.writeUInt32LE(2, pos + 284);
  assert.ok(inspectLimiters(bus)[0].bypassed);
  assert.throws(() => setCeiling(bus, 'bus', -6, -1), /bypassed/);
});

test('refuse unknown effect versions or parameter bindings and swapped track and bus labels', () => {
  const model = fixture();
  const { sections } = mixerLayout(model);
  const context = sections.get('EffectContext').start;
  const presets = sections.get('EffectPresets').start;
  for (const pos of [context - 16, presets - 16, context + 52, context + 72]) {
    const bad = Buffer.from(model);
    bad.writeUInt32LE(777, pos);
    assert.throws(() => setCeiling(bad, 'bus', -6, -3), /layout/);
  }
  const swapped = Buffer.from(model);
  swapped.writeUInt32LE(7, presets + 8);
  swapped.writeUInt32LE(0, presets + 8 + 908);
  assert.throws(() => setCeiling(swapped, 'bus', -12, -3), /layout/);
});

test('require the same build in each project, master and sequence header', async () => {
  for (const entry of ['project.xml', master, 'SeqContainer/one.xml']) {
    const zip = new AdmZip(project(fixture()));
    zip.updateFile(entry, Buffer.from(zip.readAsText(entry).replace('21.2.2.0009', '22.0.0.0001')));
    await assert.rejects(inspectProject(zip.toBuffer()), /21\.2\.2/);
  }
});

test('refuse a mixer inside a comment or CDATA section', async () => {
  for (const [open, close] of [['<!--', '-->'], ['<![CDATA[', ']]>']]) {
    const zip = new AdmZip(project(fixture()));
    const hidden = zip.readAsText(master).replace('<Sm2Sequence ', open + '<Sm2Sequence ')
      .replace('</Sm2Sequence>', '</Sm2Sequence>' + close);
    zip.updateFile(master, Buffer.from(hidden));
    await assert.rejects(inspectProject(zip.toBuffer()), /single-timeline/);
  }
});

test('refuse ambiguous archive names on case-insensitive filesystems', async () => {
  const zip = new AdmZip(project(fixture()));
  zip.addFile('PROJECT.XML', Buffer.from(header + '<Other/>'));
  await assert.rejects(inspectProject(zip.toBuffer()), /duplicate/i);
});

test('refuse a cut-short mixer even when its container length is adjusted', () => {
  const full = fixture(['bus']);
  const shortened = Buffer.from(full.subarray(0, -45734));
  shortened.writeUInt32LE(shortened.length - 12, 8);
  assert.throws(() => setCeiling(shortened, 'bus', -6, -3), /layout/);
});

test('refuse trailing mixer bytes and duplicate archive entries before repacking', async () => {
  const zip = new AdmZip(project(fixture()));
  zip.addFile('Gallerx.xml', Buffer.from('<SecondGallery/>'));
  const duplicate = Buffer.from(zip.toBuffer().toString('latin1').replaceAll('Gallerx.xml', 'Gallery.xml'), 'latin1');
  await assert.rejects(inspectProject(duplicate), /duplicate/i);
  await assert.rejects(inspectProject(project(fixture(), 1, Buffer.from('unknown'))), /compressed/i);
});

test('offline MCP previews by default and writes a checked copy only', async (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'fairlight-limiter-'));
  const old = process.env.RESOLVE_ADVANCED_OUTPUT_DIR;
  process.env.RESOLVE_ADVANCED_OUTPUT_DIR = dir;
  t.after(() => {
    if (old === undefined) delete process.env.RESOLVE_ADVANCED_OUTPUT_DIR;
    else process.env.RESOLVE_ADVANCED_OUTPUT_DIR = old;
    fs.rmSync(dir, { recursive: true, force: true });
  });
  const inputPath = path.join(dir, 'test source.drp');
  const outputPath = path.join(dir, 'new.drp');
  const original = project(fixture());
  fs.writeFileSync(inputPath, original);
  const change = (overrides) => fairlightTool.handler({
    action: 'set_limiter_ceiling', args: { inputPath, outputPath, target: 'bus', expectedCeilingDbtp: -6, ceilingDbtp: -1, ...overrides },
  });
  assert.equal((await change({})).dryRun, true);
  assert.equal(fs.existsSync(outputPath), false);
  await assert.rejects(change({ dryRun: false, outputPath: inputPath }));
  await assert.rejects(change({ dryRun: false, overwrite: true }));
  assert.equal((await change({ dryRun: false })).dryRun, false);
  const { limiters } = await fairlightTool.handler({ action: 'inspect_limiters', args: { inputPath: outputPath } });
  assert.deepEqual(limiters.map((x) => x.ceilingDbtp), [-12, -1]);
  assert.equal(new AdmZip(outputPath).readAsText('Gallery.xml'), '<Gallery>Åä</Gallery>');
  await assert.rejects(change({ dryRun: false }));
  assert.ok(fs.readFileSync(inputPath).equals(original));
  await assert.rejects(inspectProject(project(fixture(), 2)), /single-timeline/);
});
