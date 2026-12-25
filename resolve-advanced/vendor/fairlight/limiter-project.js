/** Limited to the one-timeline, one-track export shape verified in Studio 21.2.2.9. */
const { readFileBounded, openArchive, openArchiveSync, inflate } = require('../bounded-read');
const { parseFieldsBlob, encodeFieldsBlob, compressFLModel } = require('./index');
const { inspectLimiters, setCeiling } = require('./limiter');

const MASTER = 'MediaPool/Master/MpFolder.xml';

function check(ok) {
  if (!ok) throw new Error('Expected a single-timeline Resolve 21.2.2.9 export with one stereo track and one stereo bus.');
}

function only(items) {
  check(items.length === 1);
  return items[0];
}

function checkBuild(xml) {
  const header = /^<\?xml [^>]*\?>\s*<!--DbAppVer="21\.2\.2\.0009" DbPrjVer="17"-->/.exec(xml);
  // No other declarations were present in the observed layout. A tag
  // inside a comment or CDATA could otherwise be mistaken for a mixer.
  check(header && !/<[!?]/.test(xml.slice(header[0].length)));
}

async function readProject(input) {
  const bytes = typeof input === 'string' ? await readFileBounded(input) : input;
  const zip = await openArchive(bytes, 'Fairlight project');
  // JSZip indexes by name and can silently drop an earlier duplicate.
  const names = openArchiveSync(bytes, 'Fairlight project').entries.map((entry) => entry.entryName);
  const distinct = new Set(names.map((name) => name.normalize('NFC').toLowerCase()));
  if (names.length !== Object.keys(zip.files).length || distinct.size !== names.length ||
      !names.every((n) => Object.hasOwn(zip.files, n))) {
    throw new Error('Duplicate or ambiguous Fairlight project archive entry.');
  }
  const files = Object.values(zip.files).filter((f) => !f.dir);
  check(files.every((f) => f.name === f.unsafeOriginalName && !f.name.includes('\\') && !f.name.startsWith('/')));
  check(zip.file('project.xml') && only(files.filter((f) => f.name.startsWith('MediaPool/'))).name === MASTER);
  const container = only(files.filter((f) => f.name.startsWith('SeqContainer/')));
  checkBuild(await zip.file('project.xml').async('string'));
  const sequence = await container.async('string');
  checkBuild(sequence);
  const audio = only([...sequence.matchAll(/<AudioTrackVec>([\s\S]*?)<\/AudioTrackVec>/g)])[1];
  only([...audio.matchAll(/<Sm2TiTrack\b/g)]);
  check(audio.includes('<SubType>0</SubType>') && audio.includes('<Type>1</Type>'));

  // Resolve emits qualified names that aren't valid XML (e.g. ListMgt::).
  // Keep the original bytes, including whitespace and non-ASCII names.
  const master = (await zip.file(MASTER).async('nodebuffer')).toString('latin1');
  checkBuild(master);
  only([...master.matchAll(/<Sm2Timeline\b/g)]);
  only([...master.matchAll(/<Sm2Sequence\b/g)]);
  const match = only([...master.matchAll(/<Sm2Sequence DbId="([a-f0-9-]+)">\s*<FieldsBlob>([a-f0-9]+)<\/FieldsBlob>/gi)]);
  check(audio.includes('<Sequence>' + match[1] + '</Sequence>') && match[2].length % 2 === 0);
  const original = Buffer.from(match[2], 'hex');
  const fields = parseFieldsBlob(original);
  check(encodeFieldsBlob(fields.entries).equals(original));
  const entry = only(fields.entries.filter((e) => e.key === 'FLStudioModelBA'));
  check(entry.typeCode === 12 && entry.rawValue.length > 8 && entry.rawValue.readUInt32BE() === entry.rawValue.length - 4);
  const raw = entry.rawValue.subarray(8);
  const { buffer: model, engine } = inflate(raw, 'FLStudioModelBA', { info: true });
  if (model.length !== entry.rawValue.readUInt32BE(4) || engine.bytesWritten !== raw.length) {
    throw new Error('Unexpected length or trailing data in the compressed Fairlight model.');
  }
  const offset = match.index + match[0].indexOf('<FieldsBlob>') + '<FieldsBlob>'.length;
  return { zip, master, entry, fields, model, offset, hexLength: match[2].length };
}

async function inspectProject(input) {
  const { model } = await readProject(input);
  return { limiters: inspectLimiters(model) };
}

async function changeProject(input, { target, expectedCeilingDbtp, ceilingDbtp, dryRun }) {
  const { zip, master, entry, fields, model, offset, hexLength } = await readProject(input);
  const changed = setCeiling(model, target, expectedCeilingDbtp, ceilingDbtp);
  const report = { target, expectedCeilingDbtp, ceilingDbtp };
  if (dryRun !== false) return { report };
  const compressed = compressFLModel(changed);
  const length = Buffer.alloc(4);
  length.writeUInt32BE(compressed.length);
  entry.rawValue = Buffer.concat([length, compressed]);
  const xml = master.slice(0, offset) + encodeFieldsBlob(fields.entries).toString('hex') + master.slice(offset + hexLength);

  // Validate the size of every entry before packaging. Keep the other
  // entries intact, and check the final archive before writing a new file.
  for (const file of Object.values(zip.files)) if (!file.dir) await file.async('nodebuffer');
  zip.file(MASTER, Buffer.from(xml, 'latin1'), { createFolders: false });
  const buffer = await zip.generateAsync({ type: 'nodebuffer', compression: 'DEFLATE' });
  const after = await readProject(buffer);
  check(after.model.equals(changed) && after.master === xml);
  check(Object.keys(after.zip.files).length === Object.keys(zip.files).length);
  for (const file of Object.values(zip.files)) {
    if (file.dir || file.name === MASTER) continue;
    const copy = after.zip.file(file.name);
    check(copy && (await copy.async('nodebuffer')).equals(await file.async('nodebuffer')));
  }
  return { buffer, report };
}

module.exports = { inspectProject, changeProject };
