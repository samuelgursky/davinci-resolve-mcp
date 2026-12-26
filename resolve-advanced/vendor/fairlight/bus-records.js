/**
 * Bus records inside a decompressed FLStudioModelBA: find them, resize them, check the result.
 *
 * Section 6 after the bus table is a list of property records, `u32 1, u32 id, u32 count,
 * count x u32`, grouped in runs: one run per class of object (strips, tracks, buses, ...),
 * every record of a class carrying that class's count. Id 0xBC holds names instead of values
 * (`u32 length` + ASCII each). Measured on a 19.1.3.7 one-bus model, the bus class is the run
 * holding its 0xBC record plus the closest earlier run of the same count: 285 + 18 = 303
 * records, the number the multi-bus projects also showed. Matching on the count alone is not
 * enough: with one bus, values of a per-track array and the records of the class that follows
 * the buses have the same shape.
 */

const SECTION_6_OFFSET = 281839;
const BUS_TABLE_OFFSET = 281907; // section 6 + 68
const MODEL_MARKER = 0x77668866;
const BUS_TYPE_AUDIO = 7;
const NAME_ID = 0xbc;
const CHANNELS_ID = 0x01b4;
const STRIP_ID = 0x0458;
const BUS_RECORDS = 303; // 302 properties + the names
const MAX_BUSES = 32;
const MAX_NAME = 199;
const MAX_ARRAY = 4096;

const FORMAT_CHANNELS = {
  mono: 1,
  stereo: 2,
  '5.1': 6,
  '5.1film': 6,
  '7.1': 8,
  '7.1.4': 16,
};

/** End offset of a names record, or -1 when the bytes at `offset` are not one. */
function namesEnd(data, offset, count) {
  let off = offset + 12;
  for (let i = 0; i < count; i++) {
    if (off + 4 > data.length) return -1;
    const len = data.readUInt32LE(off);
    if (len > 200 || off + 4 + len > data.length) return -1;
    off += 4 + len;
  }
  return off;
}

/** Every record after the bus table, whole, as runs of adjacent records. */
function recordRuns(data, busCount, table = BUS_TABLE_OFFSET) {
  const runs = [];
  let end = -1;
  let at = table + 4 + busCount * 8;
  while (at + 12 <= data.length) {
    const id = data.readUInt32LE(at + 4);
    const count = data.readUInt32LE(at + 8);
    let next = -1;
    let isNames = false;
    if (data.readUInt32LE(at) === 1 && id > 0 && id < 0x2000 && count > 0 && count <= MAX_ARRAY) {
      if (id === NAME_ID) {
        next = namesEnd(data, at, count);
        isNames = next >= 0;
      }
      if (next < 0 && at + 12 + count * 4 <= data.length) next = at + 12 + count * 4;
    }
    if (next < 0) { at += 1; continue; }
    const record = { offset: at, end: next, id, count, dataStart: at + 12, isNames };
    if (at === end) runs[runs.length - 1].push(record);
    else runs.push([record]);
    end = next;
    at = next;
  }
  return runs;
}

/** The bus class's records, names included, or null when no run fits. */
function findBusRecords(data, busCount) {
  const runs = recordRuns(data, busCount).map((run) => run.filter((r) => r.count === busCount)).filter((run) => run.length);
  for (let i = runs.length - 1; i > 0; i--) {
    if (runs[i].filter((r) => r.isNames).length !== 1) continue;
    const records = [...runs[i - 1], ...runs[i]];
    if (records.length === BUS_RECORDS && records.filter((r) => r.isNames).length === 1) {
      return records.map((r) => ({
        ...r,
        values: r.isNames ? [] : Array.from({ length: r.count }, (_, k) => data.readUInt32LE(r.dataStart + k * 4)),
      }));
    }
  }
  return null;
}

/** A bus name the model's own reader can read back: 1 to 199 printable ASCII characters. */
function busName(name, label) {
  if (typeof name !== 'string' || !/^[\x20-\x7e]+$/.test(name) || name.length > MAX_NAME) {
    throw new Error(`${label}: a bus name must be 1 to ${MAX_NAME} plain ASCII characters, got ${JSON.stringify(name)}`);
  }
  return name;
}

/** [{ name, format | channels }] -> [{ name, channels }]. */
function resolveBusSpecs(targetBuses) {
  if (!Array.isArray(targetBuses) || !targetBuses.length) throw new Error('targetBuses must not be empty');
  if (targetBuses.length > MAX_BUSES) throw new Error(`targetBuses: at most ${MAX_BUSES} buses, got ${targetBuses.length}`);
  const known = [...new Set(Object.values(FORMAT_CHANNELS))];
  return targetBuses.map((bus, i) => {
    const label = `targetBuses[${i}]`;
    const { name, format, channels } = bus || {};
    busName(name, label);
    if (format !== undefined && !Object.hasOwn(FORMAT_CHANNELS, String(format))) {
      throw new Error(`${label}: unknown format ${JSON.stringify(format)}; use one of ${Object.keys(FORMAT_CHANNELS).join(', ')}`);
    }
    const fromFormat = format === undefined ? undefined : FORMAT_CHANNELS[String(format)];
    const count = channels === undefined ? fromFormat : channels;
    if (!known.includes(count)) throw new Error(`${label}: give a format, or channels as one of ${known.join(', ')}`);
    if (fromFormat !== undefined && fromFormat !== count) throw new Error(`${label}: format ${format} has ${fromFormat} channels, not ${count}`);
    return { name, channels: count };
  });
}

function encodeNames(names) {
  return Buffer.concat(names.flatMap((name) => {
    const text = Buffer.from(name, 'ascii');
    const len = Buffer.alloc(4);
    len.writeUInt32LE(text.length, 0);
    return [len, text];
  }));
}

/** Copy `data` with each {start, end, bytes} replaced; every other byte is carried over. */
function splice(data, edits) {
  const parts = [];
  let at = 0;
  for (const { start, end, bytes } of [...edits].sort((a, b) => a.start - b.start)) {
    parts.push(data.subarray(at, start), bytes);
    at = end;
  }
  const out = Buffer.concat([...parts, data.subarray(at)]);
  out.writeUInt32LE(out.length - 12, 8); // AdrDatabase size field
  return out;
}

/** Resize the bus class of a model to `targetBuses`. */
function expandBuses(sourceData, targetBuses) {
  const buses = resolveBusSpecs(targetBuses);
  assertModel(sourceData);
  const oldCount = sourceData.readUInt32LE(BUS_TABLE_OFFSET);
  const newCount = buses.length;
  const records = findBusRecords(sourceData, oldCount);
  if (!records) {
    throw new Error(
      `The ${oldCount}-bus layout of this Fairlight model is not the known one (${BUS_RECORDS} bus records), ` +
      'so its buses cannot be changed without damaging other mixer data. Nothing was written.',
    );
  }

  const table = Buffer.alloc(4 + newCount * 8);
  table.writeUInt32LE(newCount, 0);
  buses.forEach((bus, i) => {
    table.writeUInt16LE(i, 4 + i * 8);
    table.writeUInt16LE(BUS_TYPE_AUDIO, 6 + i * 8);
    table.writeUInt32LE(bus.channels, 8 + i * 8);
  });
  const edits = [{ start: BUS_TABLE_OFFSET, end: BUS_TABLE_OFFSET + 4 + oldCount * 8, bytes: table }];

  for (const rec of records) {
    const head = Buffer.from(sourceData.subarray(rec.offset, rec.dataStart));
    head.writeUInt32LE(newCount, 8);
    let body;
    if (rec.isNames) {
      body = encodeNames(buses.map((b) => b.name));
    } else {
      body = Buffer.alloc(newCount * 4);
      for (let i = 0; i < newCount; i++) {
        let value;
        if (rec.id === CHANNELS_ID) value = buses[i].channels;
        else if (i < rec.count) value = rec.values[i];
        else if (rec.id === STRIP_ID) value = rec.values[rec.count - 1] + (i - rec.count + 1); // strip ids run on
        else value = rec.values[0];
        body.writeUInt32LE(value, i * 4);
      }
    }
    edits.push({ start: rec.offset, end: rec.end, bytes: Buffer.concat([head, body]) });
  }

  const data = splice(sourceData, edits);
  const written = findBusRecords(data, newCount);
  if (!written) throw new Error('The resized Fairlight model does not read back with the requested buses. Nothing was written.');
  return {
    data,
    stats: {
      oldBusCount: oldCount,
      newBusCount: newCount,
      recordsExpanded: records.length - 1,
      busZoneTotal: records.length,
      oldSize: sourceData.length,
      newSize: data.length,
    },
  };
}

/** Throw unless `data` is a whole Fairlight model with a readable bus table. */
function assertModel(data) {
  if (!Buffer.isBuffer(data) || data.length < BUS_TABLE_OFFSET + 12
    || data.readUInt32LE(0) !== MODEL_MARKER || data.readUInt32LE(SECTION_6_OFFSET) !== MODEL_MARKER) {
    throw new Error('not a Fairlight model (FLStudioModelBA), or a truncated one');
  }
  const stated = data.readUInt32LE(8) + 12;
  if (stated !== data.length) throw new Error(`the Fairlight model is truncated or padded: it states a size of ${stated} bytes and has ${data.length}`);
  const count = data.readUInt32LE(BUS_TABLE_OFFSET);
  if (count < 1 || count > MAX_BUSES) throw new Error(`the Fairlight model states ${count} buses`);
}

module.exports = {
  SECTION_6_OFFSET, BUS_TABLE_OFFSET, FORMAT_CHANNELS, MODEL_MARKER,
  assertModel, busName, encodeNames, expandBuses, findBusRecords, recordRuns, resolveBusSpecs, splice,
};
