/**
 * Fairlight Bus Routing Patcher
 *
 * Modifies DaVinci Resolve's FLStudioModelBA binary blob to configure
 * Fairlight audio bus routing directly in the project database.
 *
 * This is the database-level companion to fairlight-automation.js (which uses
 * macOS Accessibility API). This module works when Resolve is NOT running,
 * by patching the SQLite database directly.
 *
 * Format Knowledge (reverse-engineered):
 *   - FLStudioModelBA lives in Sm2Sequence.FieldsBlob (KV type-12 blob)
 *   - Raw blob: 4-byte u32BE decompressed size + zlib body
 *   - Decompressed: ~400-550KB AdrDatabase format with 7 sections
 *   - Sections 0-5 are FIXED SIZE across all projects (281,839 bytes total)
 *   - Section 6 (offset 281,839+) contains all bus/track configuration
 *   - Bus definition table at offset 281,907: u32LE count + per-bus records
 *   - Bus names stored as id=0xBC records near end of Section 6
 *   - Per-bus property records surround the bus names; bus-records.js finds and resizes them
 *
 * @module fairlight-bus-patcher
 */

const zlib = require('zlib');
const { inflate } = require('../bounded-read');

const {
  SECTION_6_OFFSET, BUS_TABLE_OFFSET, FORMAT_CHANNELS,
  assertModel, busName, encodeNames, expandBuses, findBusRecords, resolveBusSpecs, splice,
} = require('./bus-records');

const CHANNELS_FORMAT = { 1: 'mono', 2: 'stereo', 6: '5.1', 8: '7.1', 16: '7.1.4' };

// ============================================================
// FieldsBlob KV Codec
// ============================================================

/**
 * Parse FieldsBlob KV binary format into entries array.
 * Each entry: { key, typeCode, rawValue (Buffer) }
 *
 * Format: u32BE(version=1) + u32BE(count) + entries
 * Entry: u32BE(keyLen) + utf16be(key) + u32BE(typeCode) + u8(pad=0) + value
 * Types (the same dictionary drp-format/keyed-dict.js reads): 1=bool(1B), 2/3=int32(4B),
 * 4/5/6=64-bit(8B), 10=string(4+N), 12=bytes(4+N), 16=date(9B). A length of 0xFFFFFFFF is null.
 */
const FIXED_SIZES = { 1: 1, 2: 4, 3: 4, 4: 8, 5: 8, 6: 8, 16: 9 };
function parseFieldsBlob(buf) {
  const need = (end) => {
    if (end > buf.length) throw new Error(`FieldsBlob is cut short: ${buf.length} bytes, needs at least ${end}`);
  };
  need(8);
  const version = buf.readUInt32BE(0);
  if (version !== 1) throw new Error(`FieldsBlob version ${version} is not supported (expected 1)`);
  const count = buf.readUInt32BE(4);
  const entries = [];
  let offset = 8;

  for (let i = 0; i < count; i++) {
    need(offset + 4);
    const keyLen = buf.readUInt32BE(offset); offset += 4;
    need(offset + keyLen + 5);
    let key = '';
    for (let j = 0; j < keyLen; j += 2) {
      key += String.fromCharCode(buf.readUInt16BE(offset + j));
    }
    offset += keyLen;

    const typeCode = buf.readUInt32BE(offset); offset += 4;
    offset += 1; // pad byte

    let valueSize = FIXED_SIZES[typeCode];
    if (typeCode === 10 || typeCode === 12) {
      need(offset + 4);
      const len = buf.readUInt32BE(offset);
      valueSize = 4 + (len === 0xffffffff ? 0 : len);
    } else if (valueSize === undefined) {
      throw new Error(`Unknown FieldsBlob type code: ${typeCode} for key "${key}"`);
    }
    need(offset + valueSize);
    entries.push({ key, typeCode, rawValue: buf.slice(offset, offset + valueSize) });
    offset += valueSize;
  }
  if (offset !== buf.length) throw new Error(`FieldsBlob has ${buf.length - offset} bytes after its last entry`);

  return { version, entries };
}

/**
 * Encode entries array back to FieldsBlob KV binary format.
 */
function encodeFieldsBlob(entries) {
  const parts = [];
  const header = Buffer.alloc(8);
  header.writeUInt32BE(1, 0); // version
  header.writeUInt32BE(entries.length, 4);
  parts.push(header);

  for (const e of entries) {
    const keyBuf = Buffer.alloc(e.key.length * 2);
    for (let i = 0; i < e.key.length; i++) keyBuf.writeUInt16BE(e.key.charCodeAt(i), i * 2);
    const keyLenBuf = Buffer.alloc(4);
    keyLenBuf.writeUInt32BE(keyBuf.length, 0);
    parts.push(keyLenBuf, keyBuf);

    const typeBuf = Buffer.alloc(4);
    typeBuf.writeUInt32BE(e.typeCode, 0);
    parts.push(typeBuf, Buffer.from([0x00])); // type + pad

    parts.push(e.rawValue);
  }

  return Buffer.concat(parts);
}

// ============================================================
// FLStudioModelBA Codec
// ============================================================

/**
 * Decompress FLStudioModelBA raw blob.
 * @param {Buffer} rawBlob - The raw blob (4-byte header + zlib)
 * @returns {Buffer} Decompressed AdrDatabase data
 */
function decompressFLModel(rawBlob) {
  const expectedSize = rawBlob.readUInt32BE(0);
  const data = inflate(rawBlob.subarray(4), 'FLStudioModelBA');
  if (data.length !== expectedSize) {
    throw new Error(`FLStudioModelBA size mismatch: header says ${expectedSize}, got ${data.length}`);
  }
  return data;
}

/**
 * Compress AdrDatabase data into FLStudioModelBA raw blob.
 * @param {Buffer} data - Decompressed AdrDatabase data
 * @returns {Buffer} Raw blob (4-byte header + zlib)
 */
function compressFLModel(data) {
  const header = Buffer.alloc(4);
  header.writeUInt32BE(data.length, 0);
  const compressed = zlib.deflateSync(data);
  return Buffer.concat([header, compressed]);
}

// ============================================================
// Bus Configuration Reader
// ============================================================

/**
 * Read bus configuration from decompressed FLStudioModelBA.
 * @param {Buffer} data - Decompressed AdrDatabase data
 * @returns {{ buses: Array<{id,type,channels,name}>, busNameOffset: number }}
 */
function readBusConfig(data) {
  // Verify Section 6 marker
  const marker = data.readUInt32LE(SECTION_6_OFFSET);
  if (marker !== 0x77668866) {
    throw new Error('Section 6 marker not found at expected offset ' + SECTION_6_OFFSET);
  }

  // Read bus definition table
  const busCount = data.readUInt32LE(BUS_TABLE_OFFSET);
  if (busCount < 0 || busCount > 32) {
    throw new Error('Invalid bus count: ' + busCount);
  }

  const buses = [];
  let off = BUS_TABLE_OFFSET + 4;
  for (let i = 0; i < busCount; i++) {
    buses.push({
      id: data.readUInt16LE(off),
      type: data.readUInt16LE(off + 2),
      channels: data.readUInt32LE(off + 4),
    });
    off += 8;
  }

  const busNameOffset = findBusNameRecord(data, busCount);

  // Read bus names
  if (busNameOffset >= 0) {
    let strOff = busNameOffset + 12;
    for (let i = 0; i < busCount; i++) {
      if (strOff + 4 > data.length) break;
      const len = data.readUInt32LE(strOff);
      if (len <= 0 || len > 200 || strOff + 4 + len > data.length) break;
      buses[i].name = data.slice(strOff + 4, strOff + 4 + len).toString('ascii').replace(/\0/g, '');
      strOff += 4 + len;
    }
  }

  return { buses, busNameOffset, busCount };
}

/** The decompressed model in a FieldsBlob's entries, or null when it carries none. */
function modelIn(entries) {
  const model = entries.find((e) => e.key === 'FLStudioModelBA');
  return model && model.rawValue.length > 8 ? decompressFLModel(model.rawValue.slice(4)) : null;
}

/**
 * Read complete Fairlight model info from a project database.
 *
 * `target` names the sequence by `sequenceId` or by `timeline`; without one the first
 * sequence carrying a model is read. The entries returned always belong to the sequence
 * named in `sequenceId`, so a write based on them cannot carry another timeline's data.
 *
 * @param {Database} db - better-sqlite3 database instance
 * @param {{sequenceId?: string, timeline?: string}} [target]
 * @returns {{ busFormat, buses, data, rawBlob, fieldsBlob, entries }}
 */
function readFromDatabase(db, target = {}) {
  // A COMPOUND CLIP's embedded Sm2Sequence has a FieldsBlob (SeqRef/SequenceSetup/thumbnail)
  // but no FLStudioModelBA, so every row is tried, never just the first.
  const rows = db.prepare('SELECT Sm2Sequence_id, FieldsBlob FROM Sm2Sequence WHERE FieldsBlob IS NOT NULL').all();
  if (!rows.length) throw new Error('No Sm2Sequence with FieldsBlob found');

  let wantedId = target.sequenceId;
  if (target.timeline !== undefined) {
    const row = timelineSequence(db, target.timeline);
    if (!row) throw new Error(`Timeline not found: ${target.timeline}`);
    if (wantedId !== undefined && wantedId !== row.Sm2Sequence_id) throw new Error(`Timeline ${target.timeline} is not sequence ${wantedId}`);
    wantedId = row.Sm2Sequence_id;
  }

  let found = null;
  let modelRowCount = 0;
  for (const row of rows) {
    const wanted = wantedId !== undefined && row.Sm2Sequence_id === wantedId;
    const buf = Buffer.from(row.FieldsBlob);
    let entries;
    try {
      ({ entries } = parseFieldsBlob(buf));
    } catch (err) {
      if (wanted) throw new Error(`Sequence ${wantedId}: ${err.message}`);
      continue; // not a keyed FieldsBlob — not a candidate
    }
    if (!entries.some((e) => e.key === 'FLStudioModelBA')) continue;
    modelRowCount += 1;
    if (wanted && found) throw new Error(`Sequence ${wantedId} is in the project database twice`);
    if (wantedId === undefined ? !found : wanted) found = { buf, entries, sequenceId: row.Sm2Sequence_id };
  }
  if (!found) {
    throw new Error(wantedId === undefined
      ? 'No FLStudioModelBA found in any Sm2Sequence FieldsBlob'
      : `Sequence ${wantedId} does not exist or has no Fairlight model`);
  }

  const { entries } = found;
  const data = modelIn(entries);
  if (!data) throw new Error(`Sequence ${found.sequenceId} has an empty Fairlight model`);
  const fmt = entries.find((e) => e.key === 'FirstMainBusFormat');
  const busConfig = readBusConfig(data);

  return {
    busFormat: fmt ? fmt.rawValue.readUInt32BE(0) : null,
    buses: busConfig.buses,
    data,
    rawBlob: entries.find((e) => e.key === 'FLStudioModelBA').rawValue.slice(4), // skip size prefix
    fieldsBlobBuf: found.buf,
    entries,
    sequenceId: found.sequenceId,
    modelRowCount,
    busNameOffset: busConfig.busNameOffset,
  };
}

/** As readFromDatabase, but a project with several models needs a named target. */
function readNamedModel(db, target, action) {
  const model = readFromDatabase(db, target);
  if (model.modelRowCount > 1 && target.sequenceId === undefined && target.timeline === undefined) {
    throw new Error(
      `${action}: ${model.modelRowCount} sequences carry a Fairlight model (multi-timeline project) — ` +
        'pass options.sequenceId (Sm2Sequence_id) or the timeline name to say which one.',
    );
  }
  return model;
}

/**
 * Put a model into one sequence's entries and write that row. Every other entry must come
 * back byte-identical from the encoded blob, or nothing is written.
 */
function writeModel(db, sequenceId, entries, data, busFormat) {
  if (!entries.some((e) => e.key === 'FLStudioModelBA')) throw new Error(`Sequence ${sequenceId} has no Fairlight model to replace`);
  const raw = compressFLModel(data);
  const rawValue = Buffer.alloc(4 + raw.length);
  rawValue.writeUInt32BE(raw.length, 0);
  raw.copy(rawValue, 4);
  const formatValue = busFormat === undefined || busFormat === null ? null : Buffer.alloc(4);
  if (formatValue) formatValue.writeUInt32BE(busFormat, 0);

  const blob = encodeFieldsBlob(entries.map((e) => {
    if (e.key === 'FLStudioModelBA') return { ...e, rawValue };
    if (e.key === 'FirstMainBusFormat' && formatValue) return { ...e, rawValue: formatValue };
    return e;
  }));
  const after = parseFieldsBlob(blob).entries;
  const intact = after.length === entries.length && after.every((e, i) => e.key === entries[i].key
    && (['FLStudioModelBA', 'FirstMainBusFormat'].includes(e.key) || e.rawValue.equals(entries[i].rawValue)));
  if (!intact || !modelIn(after).equals(data)) throw new Error('The rewritten sequence data does not read back as intended. Nothing was written.');

  const { changes } = db.prepare('UPDATE Sm2Sequence SET FieldsBlob = ? WHERE Sm2Sequence_id = ?').run(blob, sequenceId);
  if (Number(changes) !== 1) throw new Error(`Sequence ${sequenceId}: ${changes} rows changed, expected 1`);
  return { compressedBytes: raw.length };
}

// ============================================================
// Bus Configuration Writer (Template Transplant)
// ============================================================

/**
 * Apply a routing template to a project database.
 *
 * Strategy: transplant the entire decompressed FLStudioModelBA from the
 * template, then patch bus names and track names to match the target config.
 *
 * @param {Database} db - better-sqlite3 database (writable)
 * @param {Buffer} templateData - Decompressed FLStudioModelBA from template project
 * @param {Object} [options]
 * @param {string[]} [options.busNames] - Bus names to set (replaces template names)
 * @param {number} [options.busFormat] - FirstMainBusFormat value to set
 * @param {string} [options.sequenceId] - Sm2Sequence_id to write to
 * @param {string} [options.timeline] - timeline name to write to, in place of sequenceId
 * @returns {{ success: boolean, details: string, sequenceId: string }}
 */
function applyTemplate(db, templateData, options = {}) {
  assertModel(templateData);
  const { sequenceId, timeline } = options;
  const model = readNamedModel(db, { sequenceId, timeline }, 'applyTemplate');

  let patchedData = Buffer.from(templateData);
  if (options.busNames) patchedData = patchBusNames(patchedData, readBusConfig(patchedData), options.busNames);

  const { compressedBytes } = writeModel(db, model.sequenceId, model.entries, patchedData, options.busFormat);
  return {
    success: true,
    sequenceId: model.sequenceId,
    details: `Applied template: ${patchedData.length}B decompressed, ${compressedBytes}B compressed`,
  };
}

/**
 * Patch bus names in a decompressed FLStudioModelBA blob.
 * Because names are variable-length, this may change the blob size.
 *
 * @param {Buffer} data - Decompressed AdrDatabase data
 * @param {{ busNameOffset: number, busCount: number }} config - Current bus config
 * @param {string[]} newNames - New bus names
 * @returns {Buffer} New decompressed data with patched names
 */
function patchBusNames(data, config, newNames) {
  if (newNames.length !== config.busCount) {
    throw new Error(`${newNames.length} bus names for a model with ${config.busCount} bus${config.busCount === 1 ? '' : 'es'}; give one name per bus`);
  }
  newNames.forEach((name, i) => busName(name, `bus name ${i + 1}`));
  if (config.busNameOffset < 0) throw new Error('The bus names of this Fairlight model cannot be located, so they cannot be changed');

  const start = config.busNameOffset + 12; // skip flag(4) + id(4) + count(4)
  let end = start;
  for (let i = 0; i < config.busCount; i++) end += 4 + data.readUInt32LE(end);
  return splice(data, [{ start, end, bytes: encodeNames(newNames) }]);
}

// ============================================================
// Template Management
// ============================================================

/**
 * Export a routing template from a configured project.
 * @param {Database} db - better-sqlite3 database (readonly)
 * @param {{sequenceId?: string, timeline?: string}} [target] - needed when several timelines have a mixer
 * @returns {Object} Template object (JSON-serializable)
 */
function exportTemplate(db, target = {}) {
  const model = readNamedModel(db, target, 'exportTemplate');
  const config = readBusConfig(model.data);

  return {
    version: 1,
    buses: config.buses.map(b => ({
      id: b.id,
      type: b.type,
      channels: b.channels,
      format: CHANNELS_FORMAT[b.channels] || b.channels + 'ch',
      name: b.name || 'Bus ' + (b.id + 1),
    })),
    busFormat: model.busFormat,
    blobSize: model.data.length,
    blob: model.data.toString('base64'),
  };
}

/**
 * Import a routing template from JSON and apply it to a project.
 * @param {Database} db - better-sqlite3 database (writable)
 * @param {Object} template - Template object from exportTemplate()
 * @param {Object} [options]
 * @param {string[]} [options.busNames] - Override bus names
 * @param {string} [options.sequenceId] @param {string} [options.timeline] - which timeline to write
 * @returns {{ success: boolean, details: string }}
 */
function importTemplate(db, template, options = {}) {
  if (!template || typeof template.blob !== 'string' || !Array.isArray(template.buses)) {
    throw new Error('The template needs the blob and buses that export_template writes');
  }
  const templateData = Buffer.from(template.blob, 'base64');
  if (template.blobSize !== undefined && template.blobSize !== templateData.length) {
    throw new Error(`The template is damaged: blob size ${templateData.length}, expected ${template.blobSize}`);
  }
  return applyTemplate(db, templateData, {
    busNames: options.busNames || template.buses.map(b => b && b.name),
    busFormat: template.busFormat,
    sequenceId: options.sequenceId,
    timeline: options.timeline,
  });
}

// ============================================================
// Database Safety — Backup & Restore (Phase 3)
// ============================================================

const fsSafety = require('fs');
const pathSafety = require('path');

/**
 * The sequence row of the one timeline with this name; undefined when there is none.
 * A name that fits several is refused: the first match could be another timeline.
 */
function timelineSequence(db, timelineName) {
  const rows = db.prepare(`
    SELECT s.Sm2Sequence_id, s.FieldsBlob
    FROM Sm2Sequence s JOIN Sm2Timeline t ON s.Sm2Timeline_id = t.Sm2Timeline_id
    WHERE t.Name = ?
  `).all(timelineName);
  if (rows.length > 1) {
    throw new Error(`${rows.length} timelines match the name "${timelineName}"; rename one in Resolve, then retry`);
  }
  return rows[0];
}

/**
 * Backup the FieldsBlob for a timeline before any write operation.
 *
 * Writes the raw FieldsBlob bytes to a timestamped backup file in
 * <dbDir>/.fairlight-backup/<timelineName>_<timestamp>.blob
 *
 * @param {Object} db - better-sqlite3 database instance
 * @param {string} timelineName - Timeline to back up
 * @returns {string} Path to the backup file
 */
function backupFieldsBlob(db, timelineName) {
  const row = timelineSequence(db, timelineName);

  if (!row || !row.FieldsBlob) {
    throw new Error(`Cannot backup: timeline not found or no FieldsBlob: ${timelineName}`);
  }

  // Determine backup directory from database path
  const dbPath = db.name; // better-sqlite3 exposes .name as the file path
  const dbDir = pathSafety.dirname(dbPath);
  const backupDir = pathSafety.join(dbDir, '.fairlight-backup');
  fsSafety.mkdirSync(backupDir, { recursive: true });

  // Sanitize timeline name for filename
  const safeName = timelineName.replace(/[^a-zA-Z0-9_-]/g, '_').slice(0, 80);
  const timestamp = new Date().toISOString().replace(/[:.]/g, '-');
  const backupPath = pathSafety.join(backupDir, `${safeName}_${timestamp}.blob`);

  fsSafety.writeFileSync(backupPath, Buffer.from(row.FieldsBlob), { flag: 'wx' });
  return backupPath;
}

/**
 * Refuse a backup that is not a whole sequence blob, or that was taken from another timeline.
 * SeqRef names the container that holds the timeline's tracks: with another timeline's SeqRef
 * this one would open showing the other one's tracks.
 */
function assertSameSequence(backup, current, timelineName) {
  let entries;
  try {
    ({ entries } = parseFieldsBlob(backup));
    if (entries.some((e) => e.key === 'FLStudioModelBA')) assertModel(modelIn(entries));
  } catch (err) {
    throw new Error(`The backup is not a usable Fairlight backup (${err.message}). Nothing was restored.`);
  }
  const seqRef = (list) => (list.find((e) => e.key === 'SeqRef') || { rawValue: Buffer.alloc(0) }).rawValue;
  if (!seqRef(entries).length) throw new Error('The backup is not a usable Fairlight backup (it names no timeline). Nothing was restored.');
  let now = null;
  try { now = current && parseFieldsBlob(Buffer.from(current)).entries; } catch { /* a damaged blob is what a restore repairs */ }
  if (now && seqRef(now).length && !seqRef(now).equals(seqRef(entries))) {
    throw new Error(`The backup was taken from another timeline, not "${timelineName}". Nothing was restored.`);
  }
}

/**
 * Restore a FieldsBlob from a backup file.
 *
 * @param {Object} db - better-sqlite3 database instance (writable)
 * @param {string} backupPath - Path to the .blob backup file
 * @param {string} timelineName - Timeline to restore to
 * @returns {{ success: boolean, restoredBytes: number }}
 */
function restoreFieldsBlob(db, backupPath, timelineName) {
  if (!fsSafety.existsSync(backupPath)) {
    throw new Error(`Backup file not found: ${backupPath}`);
  }

  const backupData = fsSafety.readFileSync(backupPath);

  const targetRow = timelineSequence(db, timelineName);

  if (!targetRow) {
    throw new Error(`Target timeline not found: ${timelineName}`);
  }

  assertSameSequence(backupData, targetRow.FieldsBlob, timelineName);

  const result = db.prepare('UPDATE Sm2Sequence SET FieldsBlob = ? WHERE Sm2Sequence_id = ?')
    .run(backupData, targetRow.Sm2Sequence_id);

  return {
    success: result.changes > 0,
    restoredBytes: backupData.length,
  };
}

// ============================================================
// Dynamic Bus Expansion Engine
// ============================================================
// Resizes the bus class of a model to a target layout; see bus-records.js.

/**
 * Find the 0xBC bus name record for a given bus count.
 * @param {Buffer} data - Decompressed AdrDatabase
 * @param {number} busCount - Expected bus count
 * @returns {number} Offset of the 0xBC record, or -1 if not found
 */
function findBusNameRecord(data, busCount) {
  // Strips and tracks keep names under the same id, so the count alone can match one of those.
  const exact = findBusRecords(data, busCount);
  if (exact) return exact.find((r) => r.isNames).offset;
  const bcPattern = Buffer.from([0x01, 0x00, 0x00, 0x00, 0xBC, 0x00, 0x00, 0x00]);
  let searchFrom = SECTION_6_OFFSET + 10000;
  while (searchFrom < data.length) {
    const idx = data.indexOf(bcPattern, searchFrom);
    if (idx === -1 || idx + 16 > data.length) return -1;
    const nc = data.readUInt32LE(idx + 8);
    if (nc === busCount) {
      const strLen = data.readUInt32LE(idx + 12);
      if (strLen > 0 && strLen < 200) return idx;
    }
    searchFrom = idx + 8;
  }
  return -1;
}

/**
 * Apply dynamic bus expansion to a specific timeline in a project database.
 *
 * The whole mixer model is written, so taking it from another timeline replaces the target's
 * strips, EQ, dynamics and automation too. That needs options.replaceTargetMixer.
 *
 * @param {Object} db - better-sqlite3 database (writable)
 * @param {string} sourceTimelineName - Timeline to read source blob from
 * @param {string} targetTimelineName - Timeline to write expanded blob to
 * @param {Array<{name: string, format?: string, channels?: number}>} targetBuses - Target bus layout
 * @param {{replaceTargetMixer?: boolean}} [options]
 * @returns {{ success: boolean, stats: Object }}
 */
function applyBusExpansion(db, sourceTimelineName, targetTimelineName, targetBuses, options = {}) {
  const buses = resolveBusSpecs(targetBuses);
  for (const [label, name] of [['Source', sourceTimelineName], ['Target', targetTimelineName]]) {
    if (!timelineSequence(db, name)) throw new Error(`${label} timeline not found: ${name}`);
  }
  const source = readFromDatabase(db, { timeline: sourceTimelineName });
  const target = readFromDatabase(db, { timeline: targetTimelineName });
  if (!source.data.equals(target.data) && options.replaceTargetMixer !== true) {
    throw new Error(
      `Timeline "${targetTimelineName}" has its own mixer. Taking the buses from "${sourceTimelineName}" replaces all of it ` +
      `(strips, EQ, dynamics, automation). To keep it, use "${targetTimelineName}" as the source too; to replace it, pass replaceTargetMixer: true.`,
    );
  }
  const { data: expanded, stats } = expandBuses(source.data, buses);

  // Back up the target FieldsBlob before any write (Phase 3C). A failed backup
  // stops the expansion: the blob is the only copy of the timeline's bus routing.
  const backupPath = backupFieldsBlob(db, targetTimelineName);
  // FirstMainBusFormat matches the first bus.
  writeModel(db, target.sequenceId, target.entries, expanded, buses[0].channels);

  return { success: true, stats, backupPath };
}

// ============================================================
// Exports
// ============================================================

module.exports = {
  // Format constants
  FORMAT_CHANNELS,
  CHANNELS_FORMAT,
  SECTION_6_OFFSET,
  BUS_TABLE_OFFSET,

  // Low-level codec
  parseFieldsBlob,
  encodeFieldsBlob,
  decompressFLModel,
  compressFLModel,

  // Bus config operations
  readBusConfig,
  readFromDatabase,

  // Database safety (Phase 3)
  backupFieldsBlob,
  restoreFieldsBlob,

  // Dynamic bus expansion
  findBusNameRecord,
  findBusRecords,
  expandBuses,
  applyBusExpansion,

  // Template operations (legacy)
  exportTemplate,
  importTemplate,
  applyTemplate,
  patchBusNames,
};
