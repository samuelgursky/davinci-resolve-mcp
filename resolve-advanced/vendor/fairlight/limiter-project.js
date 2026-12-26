/** Only the selected timeline's one-track, one-bus mixer is edited. */
const { XMLParser, XMLValidator } = require('fast-xml-parser');
const crc32 = require('jszip/lib/crc32'); // node:zlib.crc32 is not available on Node 20.
const { readFileBounded, openArchive, openArchiveSync, inflate } = require('../bounded-read');
const { parseFieldsBlob, encodeFieldsBlob, compressFLModel } = require('./index');
const { inspectLimiters, setCeiling } = require('./limiter');
const { unescapeXml } = require('../drp-format/xml-builder');

const MASTER = 'MediaPool/Master/MpFolder.xml';

function check(ok) {
  if (!ok) throw new Error('Expected a Resolve 21.2.2.9 export with unambiguous timeline links and a single stereo track and bus on the selected timeline.');
}

function only(items) {
  check(items.length === 1);
  return items[0];
}

const utf8 = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true });
const invalidChar = /[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]/u;

function parseXml(xml) {
  const header = /^<\?xml version="1\.0" encoding="UTF-8"\?>\s*<!--DbAppVer="21\.2\.2\.0009" DbPrjVer="17"-->/.exec(xml);
  check(header && !/<[!?]/.test(xml.slice(header[0].length)) && !invalidChar.test(xml) &&
    !/&(?!amp;|lt;|gt;|quot;|apos;|#\d+;|#x[\da-fA-F]+;)/.test(xml) && XMLValidator.validate(xml) === true);
  for (const [ref] of xml.matchAll(/&#(?:\d+|x[\da-fA-F]+);/g)) {
    const value = unescapeXml(ref);
    check(value !== ref && !invalidChar.test(value));
  }
  const parsed = new XMLParser({
    ignoreAttributes: false, processEntities: false, parseTagValue: false, trimValues: false,
  }).parse(xml.slice(header[0].length));
  check(!Array.isArray(only(Object.values(parsed))));
  return parsed;
}

const list = (v) => v === undefined ? [] : Array.isArray(v) ? v : [v];
const UUID = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/;

const embeddedTrack = /<(?:Sm2TiTrack|Sm2SequenceContainer)\b/;

function claimId(ids, id) {
  check(typeof id === 'string' && UUID.test(id) && !ids.has(id));
  ids.add(id);
}

// The server's automatic backup can put two timelines with the same
// settings in one export. Use the project's IDs, never name or order.
function collectFolder(xml, file, index) {
  const folder = parseXml(xml).Sm2MpFolder;
  const folderId = folder?.['@_DbId'];
  check(folder && folder.MediaPool === index.mediaPoolId);
  claimId(index.ids, folderId);
  const clips = list(folder.MediaVec?.Element).map((item) => item.Sm2MpTimelineClip).filter(Boolean);
  // The parsed structure identifies the mixer. Locate that same blob in
  // the original UTF-8 text to avoid reserializing any surrounding XML.
  const blobs = [...xml.matchAll(/<Sm2Sequence DbId="([^"]+)">\s*<FieldsBlob>([a-f0-9]+)<\/FieldsBlob>/g)];
  check(blobs.length === clips.length);
  for (const tag of [/<Sm2MpTimelineClip\b/g, /<Sm2Timeline\b/g, /<Sm2Sequence\b/g]) {
    check(clips.length === [...xml.matchAll(tag)].length);
  }
  check(!embeddedTrack.test(xml));
  for (const [i, clip] of clips.entries()) {
    check(clip.MpFolder === folderId);
    const timeline = clip.TimelineSharedHandle?.Sm2Timeline;
    const seq = timeline?.Sequence?.Sm2Sequence;
    const timelineId = timeline?.['@_DbId'];
    const sequenceId = seq?.['@_DbId'];
    const clipId = clip['@_DbId'];
    const match = blobs[i];
    check(seq && sequenceId === match[1] && seq.FieldsBlob === match[2] && seq.Parent === timelineId);
    for (const [key, value] of Object.entries(seq)) {
      if (key.endsWith('TrackVec')) check(value === '');
    }
    check(timeline.MpTimelineClip === clipId && typeof timeline.Name === 'string' && timeline.Name === clip.Name);
    const name = unescapeXml(timeline.Name);

    // SeqRef points to the container. Require the tracks to point back
    // to this sequence before offering the timeline for selection.
    const hexLength = seq.FieldsBlob.length;
    check(hexLength % 2 === 0);
    const { entries } = parseFieldsBlob(Buffer.from(seq.FieldsBlob, 'hex'));
    const ref = only(entries.filter((e) => e.key === 'SeqRef'));
    check(ref.typeCode === 10 && ref.rawValue.length === 76 && ref.rawValue.readUInt32BE() === 72);
    const containerId = Buffer.from(ref.rawValue.subarray(4)).swap16().toString('utf16le');
    for (const id of [clipId, timelineId, sequenceId, containerId]) {
      claimId(index.ids, id);
    }
    const offset = match.index + match[0].indexOf('<FieldsBlob>') + '<FieldsBlob>'.length;
    const row = { timelineId, name, file, sequenceId, offset, hexLength };
    index.timelines.set(timelineId, row);
    index.containers.set(containerId, row);
  }
}

// Timelines and their mixer blobs must have a single owner in the media pool.
const embeddedTimeline = /<(?:Sm2MpTimelineClip|Sm2Timeline|Sm2Sequence)\b/;

function linkTracks(xml, file, { containers, ids }) {
  check(!embeddedTimeline.test(xml) && [...xml.matchAll(/<Sm2SequenceContainer\b/g)].length === 1);
  const container = parseXml(xml).Sm2SequenceContainer;
  const containerId = container?.['@_DbId'];
  const row = containers.get(containerId);
  check(row && file === 'SeqContainer/' + containerId + '.xml');
  let count = 0;
  for (const [key, vector] of Object.entries(container)) {
    if (!key.endsWith('TrackVec')) continue;
    for (const element of list(vector.Element)) {
      const track = element.Sm2TiTrack;
      const id = track?.['@_DbId'];
      check(track?.Sequence === row.sequenceId);
      claimId(ids, id);
      check((key === 'AudioTrackVec' && track.Type === '1') || (key === 'VideoTrackVec' && track.Type === '0') ||
        (['SubtitleTrackVec', 'GeometryTrackVec'].includes(key) && typeof track.Type === 'string' &&
          /^[1-9]\d*$/.test(track.Type) && track.Type !== '1'));
      count++;
    }
  }
  check(count > 0 && count === [...xml.matchAll(/<Sm2TiTrack\b/g)].length);
  const track = container.AudioTrackVec?.Element?.Sm2TiTrack;
  row.stereo = track?.Type === '1' && track.SubType === '0';
  containers.delete(containerId);
}

async function timelineIndex(files, project) {
  const mediaPoolId = project.SM_Project?.MediaPool?.Sm2MediaPool?.['@_DbId'];
  const index = { mediaPoolId, timelines: new Map(), containers: new Map(), ids: new Set() };
  claimId(index.ids, mediaPoolId);
  const { timelines, containers } = index;
  for (const file of files.filter((f) => f.name.startsWith('MediaPool/'))) {
    check(file.name.endsWith('/MpFolder.xml'));
    const xml = utf8.decode(await file.async('nodebuffer'));
    collectFolder(xml, file.name, index);
  }
  // An unregistered pool clip never materializes as a timeline on import.
  const handles = list(project.SM_Project?.TimelineHandleVec?.Element);
  check(timelines.size > 0 && handles.length === timelines.size && new Set(handles).size === handles.length &&
    handles.every((id) => timelines.has(id)));
  for (const file of files.filter((f) => f.name.startsWith('SeqContainer/'))) {
    linkTracks(utf8.decode(await file.async('nodebuffer')), file.name, index);
  }
  check(containers.size === 0);
  return timelines;
}

async function readProject(input, timelineId) {
  const bytes = typeof input === 'string' ? await readFileBounded(input) : input;
  const zip = await openArchive(bytes, 'Fairlight project');
  // JSZip indexes by name and can silently drop an earlier duplicate.
  const { entries } = openArchiveSync(bytes, 'Fairlight project');
  const names = entries.map((entry) => entry.entryName);
  const distinct = new Set(names.map((name) => name.normalize('NFC').toLowerCase()));
  if (names.length !== Object.keys(zip.files).length || distinct.size !== names.length ||
      !names.every((n) => Object.hasOwn(zip.files, n))) {
    throw new Error('Duplicate or ambiguous Fairlight project archive entry.');
  }
  const files = Object.values(zip.files).filter((f) => !f.dir);
  check(files.every((f) => f.name === f.unsafeOriginalName && !f.name.includes('\\') && !f.name.startsWith('/')));
  check(zip.file('project.xml') && zip.file(MASTER));
  // JSZip can copy a bad CRC verbatim when reusing compressed data.
  // Verify only after bounded inflation. With a data descriptor (bit 3)
  // the local checksum may be absent, as in Resolve's own exports.
  for (const { entryName, header, isDirectory } of entries) {
    if (isDirectory) continue;
    const data = await zip.file(entryName).async('nodebuffer');
    const localCrc = bytes.readUInt32LE(header.offset + 14);
    if ((crc32(data) >>> 0) !== header.crc || (localCrc !== header.crc && !(localCrc === 0 && (header.flags & 8)))) {
      throw new Error('Fairlight project archive CRC mismatch.');
    }
  }
  const projectXml = utf8.decode(await zip.file('project.xml').async('nodebuffer'));
  check(!embeddedTimeline.test(projectXml) && !embeddedTrack.test(projectXml));
  const project = parseXml(projectXml);
  const inline = project.SM_Project?.TimelineVec;
  check(inline === undefined || inline === '');
  const timelines = await timelineIndex(files, project);
  if (timelineId === undefined && timelines.size > 1) {
    return { selectionRequired: true, timelines: Array.from(timelines.values(), (t) => ({
      timelineId: t.timelineId, name: t.name,
    })) };
  }
  const selected = timelineId === undefined ? timelines.values().next().value : timelines.get(timelineId);
  if (!selected) throw new Error('Unknown timelineId. Inspect this export again.');
  check(selected.stereo);
  const { file, offset, hexLength } = selected;
  const poolXml = utf8.decode(await zip.file(file).async('nodebuffer'));
  const original = Buffer.from(poolXml.slice(offset, offset + hexLength), 'hex');
  const fields = parseFieldsBlob(original);
  check(encodeFieldsBlob(fields.entries).equals(original));
  const entry = only(fields.entries.filter((e) => e.key === 'FLStudioModelBA'));
  check(entry.typeCode === 12 && entry.rawValue.length > 8 && entry.rawValue.readUInt32BE() === entry.rawValue.length - 4);
  const raw = entry.rawValue.subarray(8);
  const { buffer: model, engine } = inflate(raw, 'FLStudioModelBA', { info: true });
  if (model.length !== entry.rawValue.readUInt32BE(4) || engine.bytesWritten !== raw.length) {
    throw new Error('Unexpected length or trailing data in the compressed Fairlight model.');
  }
  const timeline = { timelineId: selected.timelineId, name: selected.name };
  return { zip, poolXml, file, entry, fields, model, offset, hexLength, timeline };
}

async function inspectProject(input, timelineId) {
  const project = await readProject(input, timelineId);
  if (project.selectionRequired) return project;
  return { ...project.timeline, limiters: inspectLimiters(project.model) };
}

async function changeProject(input, { timelineId, target, expectedCeilingDbtp, ceilingDbtp, dryRun }) {
  const project = await readProject(input, timelineId);
  if (project.selectionRequired) throw new Error('Multiple timelines. Call inspect_limiters and supply a timelineId.');
  const { zip, poolXml, file: selectedFile, entry, fields, model, offset, hexLength, timeline } = project;
  const changed = setCeiling(model, target, expectedCeilingDbtp, ceilingDbtp);
  const report = { ...timeline, target, expectedCeilingDbtp, ceilingDbtp };
  if (dryRun !== false) return { report };
  const compressed = compressFLModel(changed);
  const length = Buffer.alloc(4);
  length.writeUInt32BE(compressed.length);
  entry.rawValue = Buffer.concat([length, compressed]);
  const xml = poolXml.slice(0, offset) + encodeFieldsBlob(fields.entries).toString('hex') + poolXml.slice(offset + hexLength);

  // Keep other entries intact and check the final archive before writing.
  zip.file(selectedFile, Buffer.from(xml), { createFolders: false });
  const buffer = await zip.generateAsync({ type: 'nodebuffer', compression: 'DEFLATE' });
  const after = await readProject(buffer, timeline.timelineId);
  check(after.file === selectedFile && after.model.equals(changed) && after.poolXml === xml);
  check(Object.keys(after.zip.files).length === Object.keys(zip.files).length);
  for (const file of Object.values(zip.files)) {
    if (file.dir || file.name === selectedFile) continue;
    const copy = after.zip.file(file.name);
    check(copy && (await copy.async('nodebuffer')).equals(await file.async('nodebuffer')));
  }
  return { buffer, report };
}

module.exports = { inspectProject, changeProject };
