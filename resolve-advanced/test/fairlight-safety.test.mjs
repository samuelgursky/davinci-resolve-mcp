/**
 * A Fairlight write lands on the timeline that was named, with data that was checked.
 *
 * The blobs are a real 19.1.3.7 one-bus model and a real compound sequence.
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createRequire } from 'node:module';
import { loadSqlite } from '../server/db-patch.mjs';

const require = createRequire(import.meta.url);
const fl = require('../vendor/fairlight/index.js');
const { decodeKeyedDict, encodeKeyedDict } = require('../vendor/drp-format/keyed-dict.js');

const hex = (name) => Buffer.from(fs.readFileSync(new URL(name, import.meta.url), 'utf8').trim(), 'hex');
const modelBlob = hex('./fixtures-r19-flmodel-seq-blob.hex');
const compoundBlob = hex('./fixtures-r19-compound-seq-blob.hex');

/** The same sequence blob under another SeqRef and thumbnail: a second timeline. */
function blobFor(seqRef, marker) {
  const dict = decodeKeyedDict(modelBlob);
  dict.entries.find((e) => e.key === 'SeqRef').value = seqRef;
  dict.entries.find((e) => e.key === 'Thumbnail').value = marker;
  return encodeKeyedDict(dict);
}
const blobA = blobFor('aaaaaaaa-0000-4000-8000-000000000001', 'aa');
const blobB = blobFor('bbbbbbbb-0000-4000-8000-000000000002', 'bb');
const modelOf = (blob) => fl.decompressFLModel(fl.parseFieldsBlob(blob).entries.find((e) => e.key === 'FLStudioModelBA').rawValue.subarray(4));

function withDb(t, rows = [['seq-a', 't-a', 'A', blobA], ['seq-b', 't-b', 'B', blobB]]) {
  const Database = loadSqlite();
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'fl-safety-'));
  const db = new Database(path.join(dir, 'Project.db'));
  t.after(() => { db.close(); fs.rmSync(dir, { recursive: true, force: true }); });
  db.exec('CREATE TABLE Sm2Timeline (Sm2Timeline_id TEXT, Name TEXT); CREATE TABLE Sm2Sequence (Sm2Sequence_id TEXT, Sm2Timeline_id TEXT, FieldsBlob BLOB);');
  for (const [seq, tl, name, blob] of rows) {
    db.prepare('INSERT INTO Sm2Timeline VALUES (?,?)').run(tl, name);
    db.prepare('INSERT INTO Sm2Sequence VALUES (?,?,?)').run(seq, tl, blob);
  }
  const blob = (id) => Buffer.from(db.prepare('SELECT FieldsBlob FROM Sm2Sequence WHERE Sm2Sequence_id = ?').get(id).FieldsBlob);
  return { db, dir, blob };
}
const othersOf = (blob) => fl.parseFieldsBlob(blob).entries
  .filter((e) => !['FLStudioModelBA', 'FirstMainBusFormat'].includes(e.key))
  .map((e) => [e.key, e.rawValue.toString('hex')]);

test('a template written to a named sequence keeps that sequence\'s own data', (t) => {
  const { db, blob } = withDb(t);
  fl.applyTemplate(db, modelOf(blobA), { sequenceId: 'seq-b' });
  assert.deepEqual(othersOf(blob('seq-b')), othersOf(blobB));
  assert.ok(blob('seq-a').equals(blobA));
});

test('a template for a sequence that is missing, or has no mixer, is refused', (t) => {
  const { db, blob } = withDb(t, [['seq-a', 't-a', 'A', blobA], ['cmp', 't-c', 'C', compoundBlob]]);
  assert.throws(() => fl.applyTemplate(db, modelOf(blobA), { sequenceId: 'nope' }), /nope/);
  assert.throws(() => fl.applyTemplate(db, modelOf(blobA), { sequenceId: 'cmp' }), /no Fairlight model/);
  assert.ok(blob('cmp').equals(compoundBlob));
});

test('export and import name their timeline when a project has several', (t) => {
  const { db, blob } = withDb(t);
  assert.throws(() => fl.exportTemplate(db), /2 sequences/);
  const template = fl.exportTemplate(db, { timeline: 'B' });
  assert.throws(() => fl.importTemplate(db, template), /2 sequences/);
  assert.equal(fl.importTemplate(db, template, { timeline: 'B' }).success, true);
  assert.deepEqual(othersOf(blob('seq-b')), othersOf(blobB));
  assert.ok(blob('seq-a').equals(blobA));
});

test('a damaged template is refused before anything is written', (t) => {
  const { db, blob } = withDb(t, [['seq-a', 't-a', 'A', blobA]]);
  const good = fl.exportTemplate(db);
  const cut = Buffer.from(good.blob, 'base64').subarray(0, 300000);
  const bad = [
    [{ ...good, blob: cut.toString('base64'), blobSize: cut.length }, /truncated|size/],
    [{ ...good, blob: Buffer.alloc(435590).toString('base64') }, /not a Fairlight model/],
    [{ ...good, blob: undefined }, /blob/],
    [{ ...good, buses: [...good.buses, { name: 'Ghost' }] }, /2 bus names.*1 bus/],
    [{ ...good, buses: [{ ...good.buses[0], name: '' }] }, /name/],
    [{ ...good, buses: [{ ...good.buses[0], name: 'Dialogé' }] }, /name/],
    [{ ...good, buses: [{ ...good.buses[0], name: 'x'.repeat(200) }] }, /name/],
  ];
  for (const [template, message] of bad) assert.throws(() => fl.importTemplate(db, template), message);
  assert.ok(blob('seq-a').equals(blobA));
  fl.importTemplate(db, { ...good, buses: [{ ...good.buses[0], name: 'Dialogue' }] });
  assert.equal(fl.readBusConfig(modelOf(blob('seq-a'))).buses[0].name, 'Dialogue');
});

test('bus expansion widens the bus records and no others', () => {
  const source = modelOf(modelBlob);
  const { data, stats } = fl.expandBuses(source, [{ name: 'Bus 1', channels: 2 }, { name: 'DX', channels: 6 }]);
  assert.equal(stats.busZoneTotal, 303);
  // 128 track values of 1 under property 1190 read as one-bus records to a plain scan.
  const track = source.subarray(320102, 320102 + 12 + 128 * 4);
  assert.deepEqual([track.readUInt32LE(0), track.readUInt32LE(4), track.readUInt32LE(8)], [1, 1190, 128]);
  assert.ok(data.includes(track), 'the per-track array was rewritten');
  // So do the one-element records of the class that follows the buses.
  const next = source.subarray(394679, 397311);
  assert.ok(data.includes(next), 'the records after the buses were rewritten');
  assert.equal(data.length - source.length, 8 + 302 * 4 + 6);
});

test('buses shrink by any number and come back byte-identical', () => {
  const source = modelOf(modelBlob);
  const many = Array.from({ length: 20 }, (_, i) => ({ name: `Bus ${i + 1}`, channels: 2 }));
  const wide = fl.expandBuses(source, many).data;
  assert.deepEqual(fl.readBusConfig(wide).buses.map((b) => b.name), many.map((b) => b.name));
  const back = fl.expandBuses(wide, many.slice(0, 1)).data;
  assert.ok(back.equals(source));
});

test('a model whose bus records cannot be told apart is refused', () => {
  const source = Buffer.from(modelOf(modelBlob));
  source.writeUInt32LE(7, 390114); // breaks the first record of the bus run
  assert.throws(() => fl.expandBuses(source, [{ name: 'A', channels: 2 }]), /303/);
});

test('bus specs take a format or a channel count, and nothing else', () => {
  const source = modelOf(modelBlob);
  const { data } = fl.expandBuses(source, [{ name: 'Main', format: 'stereo' }, { name: 'SUR', format: '5.1' }]);
  assert.deepEqual(fl.readBusConfig(data).buses.map((b) => b.channels), [2, 6]);
  for (const bad of [{ name: 'X' }, { name: 'X', format: 'octo' }, { name: 'X', format: 'constructor' }, { name: 'X', channels: 0 },
    { name: 'X', format: 'mono', channels: 2 }, { format: 'mono' }, { name: '', format: 'mono' }]) {
    assert.throws(() => fl.expandBuses(source, [bad]), /targetBuses\[0\]/, JSON.stringify(bad));
  }
  assert.throws(() => fl.expandBuses(source, Array.from({ length: 33 }, () => ({ name: 'A', channels: 2 }))), /32/);
});

test('expansion from another timeline does not silently replace the target\'s mixer', (t) => {
  const mixed = Buffer.from(modelOf(blobA));
  mixed.writeUInt32LE(42, 391099); // one bus property of B's own mix
  const entries = fl.parseFieldsBlob(blobB).entries.map((e) => {
    if (e.key !== 'FLStudioModelBA') return e;
    const raw = fl.compressFLModel(mixed);
    const size = Buffer.alloc(4); size.writeUInt32BE(raw.length, 0);
    return { ...e, rawValue: Buffer.concat([size, raw]) };
  });
  const own = fl.encodeFieldsBlob(entries);
  const { db, blob } = withDb(t, [['seq-a', 't-a', 'A', blobA], ['seq-b', 't-b', 'B', own]]);
  const buses = [{ name: 'Main', format: 'stereo' }, { name: 'DX', format: 'mono' }];
  assert.throws(() => fl.applyBusExpansion(db, 'A', 'B', buses), /replaceTargetMixer/);
  assert.ok(blob('seq-b').equals(own));
  assert.equal(fl.applyBusExpansion(db, 'B', 'B', buses).success, true);
  assert.equal(fl.applyBusExpansion(db, 'A', 'B', buses, { replaceTargetMixer: true }).success, true);
  assert.deepEqual(othersOf(blob('seq-b')), othersOf(blobB));
});

test('restore takes only a whole backup of the same timeline', (t) => {
  const { db, dir, blob } = withDb(t);
  const backupA = fl.backupFieldsBlob(db, 'A');
  assert.throws(() => fl.restoreFieldsBlob(db, backupA, 'B'), /another timeline/);
  const file = (name, data) => { const p = path.join(dir, name); fs.writeFileSync(p, data); return p; };
  assert.throws(() => fl.restoreFieldsBlob(db, file('junk.blob', 'not a blob'), 'A'), /not a/);
  assert.throws(() => fl.restoreFieldsBlob(db, file('cut.blob', blobA.subarray(0, blobA.length - 40)), 'A'), /not a/);
  assert.throws(() => fl.restoreFieldsBlob(db, file('empty.blob', ''), 'A'), /not a/);
  assert.ok(blob('seq-a').equals(blobA) && blob('seq-b').equals(blobB));
  fl.applyBusExpansion(db, 'A', 'A', [{ name: 'Only', format: 'mono' }]);
  assert.equal(fl.restoreFieldsBlob(db, backupA, 'A').success, true);
  assert.ok(blob('seq-a').equals(blobA));
});

test('the fields reader keeps empty values and refuses bytes it cannot account for', () => {
  const dict = decodeKeyedDict(modelBlob);
  dict.entries.push({ key: 'Null', type: 0x0c, subType: 0, value: null }, { key: 'Rate', type: 0x03, subType: 0, value: 48000 },
    { key: 'Made', type: 0x10, subType: 0, value: '001122334455667788' });
  const blob = encodeKeyedDict(dict);
  assert.ok(fl.encodeFieldsBlob(fl.parseFieldsBlob(blob).entries).equals(blob));
  assert.throws(() => fl.parseFieldsBlob(Buffer.concat([modelBlob, Buffer.from([1])])), /FieldsBlob/);
  assert.throws(() => fl.parseFieldsBlob(modelBlob.subarray(0, modelBlob.length - 2)), /FieldsBlob/);
  const v2 = Buffer.from(modelBlob); v2.writeUInt32BE(2, 0);
  assert.throws(() => fl.parseFieldsBlob(v2), /version 2/);
});
