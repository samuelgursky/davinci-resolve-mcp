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
const { inspectProject, changeProject } = require('../vendor/fairlight/limiter-project');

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

const id = (i) => '00000000-0000-4000-8000-' + String(i).padStart(12, '0');
const poolId = id(900);
const masterFolderId = id(800);
function folderXml(folderId, body, mediaPool = poolId) {
  return header + '<Sm2MpFolder DbId="' + folderId + '"><MediaVec>' + body + '</MediaVec><MediaPool>' + mediaPool + '</MediaPool></Sm2MpFolder>';
}
function sequence(model, i, name, tracks = 1, suffix = Buffer.alloc(0), folderId = masterFolderId) {
  const compressed = Buffer.concat([fl.compressFLModel(model), suffix]);
  const rawValue = Buffer.alloc(4 + compressed.length);
  rawValue.writeUInt32BE(compressed.length);
  compressed.copy(rawValue, 4);
  const container = id(300 + i);
  const ref = Buffer.alloc(4 + 72);
  ref.writeUInt32BE(72);
  Buffer.from(container, 'utf16le').swap16().copy(ref, 4);
  const hex = fl.encodeFieldsBlob([{ key: 'SeqRef', typeCode: 10, rawValue: ref }, { ...field, rawValue }]).toString('hex');
  const timeline = '<Element><Sm2MpTimelineClip DbId="' + id(200 + i) + '"><Name>' + name + '</Name><MpFolder>' + folderId + '</MpFolder>' +
    '<TimelineSharedHandle>' +
    '<Sm2Timeline DbId="' + id(i) + '"><FieldsBlob/><Name>' + name + '</Name>' +
    '<MpTimelineClip>' + id(200 + i) + '</MpTimelineClip>' +
    '<Sequence><Sm2Sequence DbId="' + id(100 + i) + '"><FieldsBlob>' + hex +
    '</FieldsBlob><VideoTrackVec/><AudioTrackVec/><Parent>' + id(i) + '</Parent></Sm2Sequence></Sequence></Sm2Timeline>' +
    '</TimelineSharedHandle></Sm2MpTimelineClip></Element>';
  const track = (j) => '<Element><Sm2TiTrack DbId="' + id(400 + 10 * i + j) + '"><Type>1</Type><SubType>0</SubType><Sequence>' +
    id(100 + i) + '</Sequence></Sm2TiTrack></Element>';
  const xml = header + '<Sm2SequenceContainer DbId="' + container + '"><AudioTrackVec>' +
    Array.from({ length: tracks }, (_, j) => track(j)).join('') + '</AudioTrackVec></Sm2SequenceContainer>';
  return { timeline, timelineId: id(i), path: 'SeqContainer/' + container + '.xml', xml };
}

function archive(...items) {
  const zip = new AdmZip();
  const handles = items.map((item) => '<Element>' + item.timelineId + '</Element>').join('');
  zip.addFile('project.xml', Buffer.from(header + '<SM_Project><TimelineHandleVec>' + handles +
    '</TimelineHandleVec><MediaPool><Sm2MediaPool DbId="' + poolId + '"/></MediaPool></SM_Project>'));
  zip.addFile(master, Buffer.from(folderXml(masterFolderId, items.map((i) => i.timeline).join(''))));
  for (const item of items) zip.addFile(item.path, Buffer.from(item.xml));
  zip.addFile('Gallery.xml', Buffer.from('<Gallery>Åä</Gallery>'));
  return zip;
}

function project(model, tracks = 1, suffix = Buffer.alloc(0)) {
  return archive(sequence(model, 1, 'Original', tracks, suffix)).toBuffer();
}

test('a backup can have an unused limiter context and no active insert', () => {
  const model = fixture(['bus']);
  const { sections, table } = mixerLayout(model);
  const { start } = sections.get('EffectContext');
  const bus = recordRuns(model, 1, table).find((r) => r.length === 313).find((r) => r.id === 29);
  const empty = Buffer.concat([model.subarray(0, start + 52), model.subarray(sections.get('EffectPresets').end)]);
  empty.writeUInt32LE(empty.length - 12, 8);
  empty.writeUInt32LE(52, start - 4);
  empty.writeUInt32LE(0, start + 48);
  assert.throws(() => inspectLimiters(empty), /layout/); // still marked as inserted
  empty.writeUInt32LE(0, bus.dataStart - (model.length - empty.length));
  assert.deepEqual(inspectLimiters(empty), []);
  assert.throws(() => setCeiling(empty, 'bus', -6, -3), /No native/);
  empty.writeUInt32LE(1, start + 48);
  assert.throws(() => inspectLimiters(empty), /layout/);
});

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
  for (const entry of ['project.xml', master, 'SeqContainer/' + id(301) + '.xml']) {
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
    await assert.rejects(inspectProject(zip.toBuffer()), /21\.2\.2/);
  }
});

test('bound inflation and verify checksums even on an unrelated compressed entry', async () => {
  const original = project(fixture());
  const central = original.lastIndexOf('Gallery.xml') - 46;
  assert.equal(original.readUInt32LE(central), 0x02014b50);
  const local = original.readUInt32LE(central + 42);
  const undersized = Buffer.from(original);
  undersized.writeUInt32LE(1, central + 24);
  undersized.writeUInt32LE(1, local + 22);
  await assert.rejects(inspectProject(undersized), { code: 'LIMIT_EXCEEDED' });
  for (const offsets of [[central + 16], [local + 14], [central + 16, local + 14]]) {
    const bad = Buffer.from(original);
    for (const offset of offsets) bad[offset] ^= 1;
    await assert.rejects(changeProject(bad, {
      target: 'bus', expectedCeilingDbtp: -6, ceilingDbtp: -3, dryRun: false,
    }), /CRC/i);
  }
});

test('reject malformed timeline metadata before choosing a mix', async () => {
  const zip = new AdmZip(project(fixture()));
  const xml = zip.readAsText(master);
  for (const bad of [xml + '<Other/>', xml.replace('UTF-8', 'UTF-16'),
    ...['\0', '&unknown;', '&#0;', '&#xD800;'].map((s) => xml.replaceAll('Original', s)),
    Buffer.concat([Buffer.from(xml), Buffer.from([0xff])])]) {
    zip.updateFile(master, Buffer.from(bad));
    await assert.rejects(inspectProject(zip.toBuffer()));
  }
});

test('track IDs must be unique and audio tracks must belong to the audio vector', async () => {
  const one = sequence(fixture(), 1, 'One');
  const two = sequence(fixture(), 2, 'Two');
  const video = '<VideoTrackVec><Element><Sm2TiTrack DbId="' + id(500) + '"><Type>0</Type><SubType>32765</SubType>' +
    '<Sequence>' + id(102) + '</Sequence></Sm2TiTrack></Element></VideoTrackVec>';
  const xml = two.xml.replace('<AudioTrackVec>', video + '<AudioTrackVec>');
  assert.equal((await inspectProject(archive(one, { ...two, xml }).toBuffer(), id(2))).limiters.length, 2);
  for (const bad of [xml.replace(id(500), id(420)), xml.replace(id(500), id(410)), xml.replace(id(500), id(2)),
    xml.replace('<Type>0</Type>', '<Type>1</Type>'), xml.replaceAll('VideoTrackVec', 'UnknownTrackVec')]) {
    await assert.rejects(inspectProject(archive(one, { ...two, xml: bad }).toBuffer(), id(2)));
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

test('select by timeline ID, preserve the other mix and never guess from a name or entry order', async () => {
  const name = 'Scène &amp; 音';
  const first = sequence(fixture(['bus']), 1, name);
  const second = sequence(fixture(['bus']), 2, name);
  const zip = archive(second, first);
  const input = zip.toBuffer();
  const params = { target: 'bus', expectedCeilingDbtp: -6, ceilingDbtp: -3 };
  const index = await inspectProject(input);
  assert.equal(index.selectionRequired, true);
  assert.deepEqual(index.timelines, [2, 1].map((i) => ({ timelineId: id(i), name: 'Scène & 音' })));
  for (const timelineId of [undefined, '', 'Scène & 音', id(302), id(101), id(9)]) {
    await assert.rejects(changeProject(input, { ...params, timelineId, dryRun: false }), /timelineId/);
  }
  for (const [selected, other] of [[1, 2], [2, 1]]) {
    const options = { ...params, timelineId: id(selected) };
    const preview = await changeProject(input, options);
    assert.equal(preview.buffer, undefined);
    assert.equal(preview.report.timelineId, id(selected));
    const { buffer } = await changeProject(input, { ...options, dryRun: false });
    assert.equal((await inspectProject(buffer, id(selected))).limiters[0].ceilingDbtp, -3);
    assert.equal((await inspectProject(buffer, id(other))).limiters[0].ceilingDbtp, -6);
    const updated = new AdmZip(buffer);
    assert.ok(updated.readAsText(master).includes((other === 1 ? first : second).timeline));
    for (const item of [first, second]) assert.equal(updated.readAsText(item.path), item.xml);
  }
});

test('a clip in another bin keeps its ID, and ambiguous or crossed references are rejected', async () => {
  const subFolderId = id(801);
  const one = sequence(fixture(['track']), 1, 'One');
  const two = sequence(fixture(['bus']), 2, 'Two', 1, Buffer.alloc(0), subFolderId);
  const zip = archive(one, two);
  const sub = 'MediaPool/Master/000_Archive/MpFolder.xml';
  zip.updateFile(master, Buffer.from(folderXml(masterFolderId, one.timeline)));
  zip.addFile(sub, Buffer.from(folderXml(subFolderId, two.timeline)));
  const opts = { timelineId: id(2), target: 'bus', expectedCeilingDbtp: -6, ceilingDbtp: -1, dryRun: false };
  const { buffer } = await changeProject(zip.toBuffer(), opts);
  assert.deepEqual(new AdmZip(buffer).readFile(master), zip.readFile(master));
  assert.equal((await inspectProject(buffer, id(2))).limiters[0].ceilingDbtp, -1);
  await assert.rejects(changeProject(archive(one).toBuffer(), opts), /timelineId/);
  for (const invalid of ['', '<Element>' + id(1) + '</Element>', '<Element>' + id(3) + '</Element>']) {
    const bad = archive(one, two);
    const registry = bad.readAsText('project.xml').replace('<Element>' + id(2) + '</Element>', invalid);
    bad.updateFile('project.xml', Buffer.from(registry));
    await assert.rejects(changeProject(bad.toBuffer(), opts));
  }
  const unlinkedVideo = '<VideoTrackVec><Element><Sm2TiTrack DbId="' + id(500) +
    '"><Type>0</Type><Sequence/></Sm2TiTrack></Element></VideoTrackVec>';
  for (const bad of [
    { ...two, timeline: two.timeline.replace('<Sequence>', '<Sequence/>').replace('</Sequence>', '') },
    { ...two, timeline: two.timeline.replace('<Parent>', '<FieldsBlob>abcd</FieldsBlob><Parent>') },
    { ...two, xml: two.xml.replace('<AudioTrackVec>', unlinkedVideo + '<AudioTrackVec>') },
    { ...two, xml: two.xml.replace('<Type>1</Type>', '<Type>2</Type><Item><Type>1</Type></Item>') },
    { ...two, timeline: two.timeline.replaceAll(id(2), id(1)) },
    { ...two, timeline: two.timeline.replace(id(102), id(101)) },
    { ...two, timeline: two.timeline.replace('<Parent>' + id(2), '<Parent>' + id(1)) },
    { ...two, xml: two.xml.replace(id(102), id(101)) },
    { ...two, xml: two.xml.replace(id(302), id(301)) },
    { ...two, path: one.path },
    { ...two, timeline: two.timeline.replaceAll(id(202), id(201)) },
    { ...two, timeline: two.timeline.replace('<MpTimelineClip>' + id(202), '<MpTimelineClip>' + id(201)) },
    { ...two, timeline: two.timeline.replace('<Name>Two</Name>', '<Name>Other</Name>') },
    { ...two, timeline: two.timeline.replace('<MpFolder>' + subFolderId + '</MpFolder>', '') },
    { ...two, timeline: two.timeline.replace('<MpFolder>' + subFolderId + '</MpFolder>', '<MpFolder>' + id(899) + '</MpFolder>') },
    { ...two, timeline: two.timeline.replace('<MpFolder>' + subFolderId + '</MpFolder>', '<MpFolder>' + masterFolderId + '</MpFolder>') },
  ]) {
    const crossed = archive(one, bad);
    crossed.updateFile(master, Buffer.from(folderXml(masterFolderId, one.timeline)));
    crossed.addFile(sub, Buffer.from(folderXml(subFolderId, bad.timeline)));
    await assert.rejects(changeProject(crossed.toBuffer(), opts));
  }
  const swappedOwners = archive(one, two);
  swappedOwners.updateFile(master, Buffer.from(folderXml(masterFolderId, one.timeline.replace(masterFolderId, subFolderId))));
  swappedOwners.addFile(sub, Buffer.from(folderXml(subFolderId, two.timeline)));
  await assert.rejects(changeProject(swappedOwners.toBuffer(), opts));
});

test('verify media pool ownership, unique folder IDs and empty inline track vectors', async () => {
  const one = sequence(fixture(['bus']), 1, 'One');
  const opts = { target: 'bus', expectedCeilingDbtp: -6, ceilingDbtp: -3, dryRun: false };
  const badPool = '<MediaPool><Sm2MediaPool DbId="' + poolId + '"/></MediaPool>';
  for (const replacement of [
    '',
    '<MediaPool/>',
    '<MediaPool><Sm2MediaPool DbId="' + poolId + '"/><Sm2MediaPool DbId="' + id(901) + '"/></MediaPool>',
    '<MediaPool><Sm2MediaPool DbId="not-a-uuid"/></MediaPool>',
    '<MediaPool><Sm2MediaPool DbId="' + masterFolderId + '"/></MediaPool>',
    '<MediaPool><Sm2MediaPool DbId="' + id(1) + '"/></MediaPool>',
  ]) {
    const zip = archive(one);
    zip.updateFile('project.xml', Buffer.from(zip.readAsText('project.xml').replace(badPool, replacement)));
    await assert.rejects(changeProject(zip.toBuffer(), opts));
  }
  const sub = 'MediaPool/Master/000_Empty/MpFolder.xml';
  for (const [folderId, mediaPool] of [
    [id(1), poolId],
    ['', poolId],
    ['not-a-uuid', poolId],
    [poolId, poolId],
    [masterFolderId, id(901)],
    [masterFolderId, ''],
  ]) {
    const zip = archive(one);
    const body = folderId === masterFolderId ? one.timeline : one.timeline.replace(masterFolderId, folderId);
    zip.updateFile(master, Buffer.from(folderXml(folderId, body, mediaPool)));
    await assert.rejects(changeProject(zip.toBuffer(), opts));
  }
  for (const extraFolder of [
    folderXml(masterFolderId, ''),
    folderXml(id(1), ''),
    folderXml(id(802), '', id(901)),
    folderXml(id(802), '').replace('<MediaPool>' + poolId + '</MediaPool>', '<MediaPool>' + poolId + '</MediaPool><MediaPool>' + poolId + '</MediaPool>'),
  ]) {
    const zip = archive(one);
    zip.addFile(sub, Buffer.from(extraFolder));
    await assert.rejects(changeProject(zip.toBuffer(), opts));
  }
  const emptyBin = archive(one);
  emptyBin.addFile(sub, Buffer.from(folderXml(id(802), '')));
  assert.equal((await inspectProject(emptyBin.toBuffer())).limiters[0].ceilingDbtp, -6);

  const inlineTrack = (type, trackId) => '<Element><Sm2TiTrack DbId="' + trackId + '"><Type>' + type +
    '</Type><SubType>0</SubType><Sequence>' + id(101) + '</Sequence></Sm2TiTrack></Element>';
  for (const [target, replacement] of [
    ['<MpFolder>' + masterFolderId + '</MpFolder>', ''],
    ['<MpFolder>' + masterFolderId + '</MpFolder>', '<MpFolder>' + masterFolderId + '</MpFolder><MpFolder>' + masterFolderId + '</MpFolder>'],
    ['<MpFolder>' + masterFolderId + '</MpFolder>', '<MpFolder>' + id(899) + '</MpFolder>'],
    ['<AudioTrackVec/>', '<AudioTrackVec>' + inlineTrack(1, id(510)) + '</AudioTrackVec>'],
    ['<VideoTrackVec/>', '<VideoTrackVec>' + inlineTrack(0, id(511)) + '</VideoTrackVec>'],
    ['<AudioTrackVec/>', '<SubtitleTrackVec>' + inlineTrack(2, id(512)) + '</SubtitleTrackVec>'],
    ['<AudioTrackVec/>', '<AudioTrackVec><Element/></AudioTrackVec>'],
    ['<AudioTrackVec/>', '<AudioTrackVec> </AudioTrackVec>'],
    ['<AudioTrackVec/>', '<AudioTrackVec/><AudioTrackVec/>'],
    ['<Parent>', inlineTrack(1, id(513)) + '<Parent>'],
  ]) {
    const zip = archive(one);
    zip.updateFile(master, Buffer.from(zip.readAsText(master).replace(target, replacement)));
    await assert.rejects(inspectProject(zip.toBuffer()));
    await assert.rejects(changeProject(zip.toBuffer(), opts));
  }
});

test('refuse duplicate timeline definitions outside the media pool', async () => {
  const one = sequence(fixture(['bus']), 1, 'One');
  const copy = one.timeline.match(/<Sm2Timeline .*?<\/Sm2Timeline>/)[0];
  for (const [file, tag] of [['project.xml', 'TimelineVec'], [one.path, 'Extra']]) {
    const zip = archive(one);
    const xml = zip.readAsText(file);
    const embedded = '<' + tag + '><Element>' + copy + '</Element></' + tag + '>';
    zip.updateFile(file, Buffer.from(xml.replace(/(<\/[^>]+>)$/, embedded + '$1')));
    const input = zip.toBuffer();
    await assert.rejects(changeProject(input, { target: 'bus', expectedCeilingDbtp: -6,
      ceilingDbtp: -3, dryRun: false }), /unambiguous timeline/);
  }
});

test('refuse a bus that shares a track strip or has no strip', () => {
  for (const badId of [0, 0xffffffff]) {
    const model = fixture();
    const bus = recordRuns(model, 1, mixerLayout(model).table).find((r) => r.length === 313);
    model.writeUInt32LE(badId, bus.find((r) => r.id === 0x458).dataStart);
    assert.throws(() => setCeiling(model, 'bus', -6, -3), /layout/);
  }
});

test('refuse duplicate container or track records outside the expected sequence', async () => {
  const one = sequence(fixture(['bus']), 1, 'One');
  for (const file of ['project.xml', master, one.path]) {
    const zip = archive(one);
    const xml = zip.readAsText(file);
    zip.updateFile(file, Buffer.from(xml.replace(/(<\/[^>]+>)$/, one.xml.slice(header.length) + '$1')));
    await assert.rejects(inspectProject(zip.toBuffer()), /unambiguous timeline/);
  }
});

test('a different mixer strip may not claim the limiter bus', () => {
  const model = fixture();
  const runs = recordRuns(model, 1, mixerLayout(model).table);
  const strip = (length) => runs.find((r) => r.length === length).find((r) => r.id === 0x458).dataStart;
  model.writeUInt32LE(model.readUInt32LE(strip(313)), strip(33));
  assert.throws(() => setCeiling(model, 'bus', -6, -3), /layout/);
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
  await assert.rejects(inspectProject(project(fixture(), 2)), /single stereo track/);

  const pair = path.join(dir, 'with backup.drp');
  const copy = path.join(dir, 'edited copy.drp');
  const archived = sequence(fixture(['bus']), 2, 'Mix_archived_v01');
  fs.writeFileSync(pair, archive(archived, sequence(fixture(['bus']), 1, 'Mix')).toBuffer());
  const inspect = (file, timelineId) => fairlightTool.handler({
    action: 'inspect_limiters', args: { inputPath: file, timelineId },
  });
  const menu = await inspect(pair);
  assert.equal(menu.selectionRequired, true);
  const edit = { inputPath: pair, outputPath: copy, dryRun: false };
  await assert.rejects(change(edit), /timelineId/);
  assert.equal(fs.existsSync(copy), false);
  const { timelineId } = menu.timelines.find((t) => t.name === 'Mix');
  assert.equal((await change({ ...edit, timelineId })).timelineId, timelineId);
  assert.equal((await inspect(copy, timelineId)).limiters[0].ceilingDbtp, -1);
  assert.equal((await inspect(copy, archived.timelineId)).limiters[0].ceilingDbtp, -6);
});
