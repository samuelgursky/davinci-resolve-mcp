import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import { createRequire } from 'node:module';
import AdmZip from 'adm-zip';
import { fairlightTool } from '../server/tools/fairlight.mjs';

const require = createRequire(import.meta.url);
const fl = require('../vendor/fairlight');
const { inspectBuses, mixerLayout } = require('../vendor/fairlight/mixer-layout');
const bytes = Buffer.from(fs.readFileSync(new URL('./fixtures-r19-flmodel-seq-blob.hex', import.meta.url), 'utf8').trim(), 'hex');
const raw = fl.parseFieldsBlob(bytes).entries.find((e) => e.key === 'FLStudioModelBA').rawValue.subarray(4);
const original = fl.decompressFLModel(raw);

test('read the actual variable-length views in the shipped Resolve project templates', () => {
  for (const file of ['empty-project.drp', 'empty-project-r19.drp', 'media-clip-h264.drp', 'media-clip-r19.drp']) {
    const archive = new AdmZip(fs.readFileSync(new URL('../vendor/drp-format/templates/' + file, import.meta.url)));
    const xml = archive.readAsText('MediaPool/Master/MpFolder.xml');
    const field = xml.match(/<Sm2Sequence [^>]*>\s*<FieldsBlob>([a-f0-9]+)<\/FieldsBlob>/i);
    assert.ok(field, file);
    const { entries } = fl.parseFieldsBlob(Buffer.from(field[1], 'hex'));
    const model = fl.decompressFLModel(entries.find((e) => e.key === 'FLStudioModelBA').rawValue.subarray(4));
    assert.deepEqual(inspectBuses(model).buses, [{ id: 0, type: 7, channels: 2, name: 'Bus 1' }], file);
  }
});

// Resolve 21.2.2.9 put the bus table at 199963 on a new one-track timeline.
// Vary the view data on a copy of the existing fixture so no exported project is needed.
function resizeView(data, delta) {
  const { start, end } = mixerLayout(data).sections.get('TimelineViews');
  const changed = Buffer.concat([data.subarray(0, start), Buffer.alloc(end - start + delta), data.subarray(end)]);
  changed.writeUInt32LE(changed.length - 12, 8);
  changed.writeUInt32LE(end - start + delta, start - 4);
  return changed;
}

test('the offline mixer reader agrees with the original reader on single and multiple buses', () => {
  const { data } = fl.expandBuses(original, [{ name: 'Program', channels: 2 }, { name: 'FX', channels: 6 }]);
  for (const model of [original, data]) {
    assert.deepEqual(inspectBuses(model), fl.readBusConfig(model));
    assert.deepEqual(inspectBuses(resizeView(model, 27)).buses, fl.readBusConfig(model).buses);
  }
});

test('read_buses_from_blob follows section lengths and does not enable database expansion', async () => {
  const shifted = resizeView(original, 199963 - fl.BUS_TABLE_OFFSET);
  const originalBytes = Buffer.from(shifted);
  const result = await fairlightTool.handler({
    action: 'read_buses_from_blob', args: { blobHex: fl.compressFLModel(shifted).toString('hex') },
  });
  assert.deepEqual(result.buses.buses, [{ id: 0, type: 7, channels: 2, name: 'Bus 1' }]);
  assert.throws(() => fl.expandBuses(shifted, [{ name: 'X', channels: 2 }]));
  assert.deepEqual(shifted, originalBytes);
});

test('rejects malformed boundaries, invalid bus tables and conflicting channel counts', () => {
  for (const [offset, value] of [[0, 0], [8, 100], [56, 1], [64, 0xffffffff],
    [fl.BUS_TABLE_OFFSET - 16, 0], [fl.BUS_TABLE_OFFSET, 33], [fl.BUS_TABLE_OFFSET + 8, 6]]) {
    const bad = Buffer.from(original);
    bad.writeUInt32LE(value, offset);
    assert.throws(() => inspectBuses(bad), /layout/);
  }
  for (const len of [0, 19, 63, fl.BUS_TABLE_OFFSET, fl.BUS_TABLE_OFFSET + 4, 390450]) {
    const bad = Buffer.from(original.subarray(0, len));
    if (len >= 12) bad.writeUInt32LE(len - 12, 8);
    assert.throws(() => inspectBuses(bad), /layout|table/);
  }
});
