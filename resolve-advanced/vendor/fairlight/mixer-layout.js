/**
 * Inspect the Fairlight model without assuming a fixed size for the editor's
 * view presets. The DB writer has its own, narrower layout checks.
 */
const { MODEL_MARKER, recordRuns } = require('./bus-records');

function requireLayout(ok) {
  if (!ok) throw new Error('Unrecognized or incomplete Fairlight mixer layout');
}

// The AdrDatabase header covers the entire decompressed model. The named
// sections that follow each have a 32-byte name, version and sized payload.
// A matching word inside a preset is not a section boundary.
function mixerLayout(data) {
  requireLayout(Buffer.isBuffer(data) && data.length >= 20 &&
    data.readUInt32LE(0) === MODEL_MARKER && data.readUInt32LE(4) === 1 &&
    data.readUInt32LE(8) + 12 === data.length && data.readUInt32LE(12) === 0x98745612 &&
    data.readUInt32LE(16) === 1);
  const sections = new Map();
  let pos = 20;
  while (pos + 52 <= data.length && sections.size < 64) {
    const name = data.toString('latin1', pos, pos + 32).replace(/\0+$/, '');
    requireLayout(/^[A-Za-z0-9_]+$/.test(name) && !sections.has(name));
    if (pos === 20) requireLayout(name === 'AdrDatabase');
    if (name === 'LastClient') {
      requireLayout(data.readUInt32LE(pos + 32) === 0 && data.readUInt32LE(pos + 36) === 0x11223344 &&
        sections.has('UserViews') && sections.has('EffectContext'));
      return { sections, table: pos + 52 };
    }
    requireLayout(data.readUInt32LE(pos + 36) === MODEL_MARKER && data.readUInt32LE(pos + 40) === 1);
    const start = pos + 48;
    const end = start + data.readUInt32LE(pos + 44);
    requireLayout(end <= data.length);
    sections.set(name, { start, end, version: data.readUInt32LE(pos + 32) });
    pos = end;
  }
  throw new Error('No Fairlight mixer table after the named sections');
}

function inspectBuses(data) {
  const { table } = mixerLayout(data);
  requireLayout(table + 4 <= data.length);
  const busCount = data.readUInt32LE(table);
  requireLayout(busCount > 0 && busCount <= 32 && table + 4 + busCount * 8 <= data.length);
  const buses = Array.from({ length: busCount }, (_, i) => {
    const p = table + 4 + 8 * i;
    const id = data.readUInt16LE(p);
    const type = data.readUInt16LE(p + 2);
    const channels = data.readUInt32LE(p + 4);
    requireLayout(id === i && type === 7 && channels > 0 && channels <= 32);
    return { id, type, channels };
  });
  // Other arrays (tracks, VCAs, folders) can have the same count and names ID.
  // Check the whole bus property run and cross-check its channel counts.
  const candidates = recordRuns(data, busCount, table).filter((run) =>
    run[0].id === 0x1d && run[1]?.id === 0x1f && run.every((r) => r.count === busCount) &&
    run.some((r) => r.isNames) && run.some((r) => r.id === 0x458));
  requireLayout(candidates.length === 1);
  const names = candidates[0].filter((r) => r.isNames);
  const widths = candidates[0].filter((r) => r.id === 0x1b4);
  requireLayout(names.length === 1 && widths.length === 1);
  let cursor = names[0].dataStart;
  for (const bus of buses) {
    requireLayout(data.readUInt32LE(widths[0].dataStart + 4 * bus.id) === bus.channels);
    const n = data.readUInt32LE(cursor);
    cursor += 4;
    bus.name = data.toString('utf8', cursor, cursor + n).replace(/\0+$/, '');
    cursor += n;
  }
  return { buses, busCount, busNameOffset: names[0].offset };
}

module.exports = { mixerLayout, inspectBuses };
