/**
 * A pool folder's list of its subfolders. A bin's directory is only seen on import when its
 * parent's FieldsBlob names it: [u32 2][u32 length][0x81][zstd of protobuf{2: keyed dict
 * {"0": binId, …}, …}].
 *
 * @module drp-format/subfolder-registry
 */

const { decodeKeyedDict, encodeKeyedDict } = require('./keyed-dict');
const { zstdRawFrame, lenDelim } = require('./timeline-markers-blob');
const { decodeProtobuf } = require('./protobuf-wire');
const { zstdDecompress } = require('../bounded-read');

const FOLDER_BLOB = /(<Sm2MpFolder DbId="[^"]+">\s*)<FieldsBlob(?:\/>|>([0-9a-fA-F]*)<\/FieldsBlob>)/;

function readSubfolders(hex) {
  const buf = Buffer.from(hex, 'hex');
  if (buf.length < 10 || buf.readUInt32BE(0) !== 2 || buf.readUInt32BE(4) !== buf.length - 8 || buf[8] !== 0x81) {
    throw new Error("this media pool folder stores its list of subfolders in a form that is not known here — a bin cannot be added to it without losing the ones it has");
  }
  const dict = decodeProtobuf(zstdDecompress(buf.subarray(9))).find((f) => f.field === 2);
  return dict ? decodeKeyedDict(Buffer.from(dict.value)).entries.map((e) => e.value) : [];
}

/** MpFolder.xml text whose folder also lists `binIds`; the subfolders it already lists stay. */
function addSubfolders(mpXml, binIds) {
  const m = mpXml.match(FOLDER_BLOB);
  if (!m) throw new Error('media pool folder has no FieldsBlob to register a subfolder in');
  const ids = [...(m[2] ? readSubfolders(m[2]) : []), ...binIds];
  const dict = encodeKeyedDict({ hdr: 1, entries: ids.map((id, i) => ({ key: String(i), type: 0x0a, subType: 0, value: id })) });
  const frame = zstdRawFrame(Buffer.concat([lenDelim(2, dict), Buffer.from('20b6cba6a90d', 'hex')]));
  const head = Buffer.alloc(9);
  head.writeUInt32BE(2, 0);
  head.writeUInt32BE(frame.length + 1, 4);
  head[8] = 0x81;
  const hex = Buffer.concat([head, frame]).toString('hex');
  return mpXml.replace(FOLDER_BLOB, (whole, open) => `${open}<FieldsBlob>${hex}</FieldsBlob>`);
}

module.exports = { addSubfolders, readSubfolders };
