/**
 * The grade a timeline clip is showing: its version table's `pActive`, and the payload checks a
 * <Body> must pass before it replaces one.
 */

const { zstdDecompress } = require('../bounded-read');
const { decodeProtobuf } = require('./protobuf-wire');

const ZSTD_MAGIC = '28b52ffd';

/** `{ start, end, xml }` of the active <ListMgt::LmVersion> in one clip's XML, or null when it has no version table. */
function activeVersion(clipXml) {
  const versions = [...clipXml.matchAll(/<ListMgt::LmVersion DbId="([^"]+)"[^>]*>[\s\S]*?<\/ListMgt::LmVersion>/g)];
  if (!versions.length) return null;
  const active = (clipXml.match(/<pActive>\s*([^<]*?)\s*<\/pActive>/) || [])[1];
  // Without pActive there is nothing to choose by, unless there is only one version.
  const hits = active ? versions.filter((v) => v[1] === active) : versions;
  if (hits.length !== 1) {
    throw new Error(active
      ? `its active version (${active}) is not one of its ${versions.length} local versions; a remote version may be in use`
      : `it has ${versions.length} versions and does not say which is the active version`);
  }
  return { start: hits[0].index, end: hits[0].index + hits[0][0].length, xml: hits[0][0] };
}

/** Grade hex of the version a clip is showing, or null: no grade, or the version in use is not stored with the clip. */
function shownGradeBody(clipXml) {
  let owner;
  try { owner = activeVersion(clipXml); } catch { return null; }
  const body = (owner ? owner.xml : clipXml).match(/<Body>([0-9a-fA-F\s]*)<\/Body>/);
  return (body && body[1].replace(/\s+/g, '')) || null;
}

/** Throw unless `hex` is a grade body: a 0x80 (stored) or 0x81 (zstd) byte, then protobuf. */
function checkGradeBody(hex) {
  const bytes = Buffer.from(hex, 'hex');
  if (hex.length < 4 || hex.length % 2 || bytes.length * 2 !== hex.length) throw new Error('the grade <Body> is empty or not whole hex bytes');
  if (bytes[0] !== 0x80 && bytes[0] !== 0x81) throw new Error(`the grade <Body> starts with 0x${hex.slice(0, 2)}, not 0x80 or 0x81`);
  if (bytes[0] === 0x81 && hex.slice(2, 10).toLowerCase() !== ZSTD_MAGIC) throw new Error('the grade <Body> is marked compressed but holds no zstd frame');
  try {
    const payload = bytes[0] === 0x81 ? zstdDecompress(bytes.subarray(1), 'grade <Body>') : bytes.subarray(1);
    decodeProtobuf(payload);
  } catch (err) {
    throw new Error(`the grade <Body> cannot be read: ${err.message}`);
  }
}

module.exports = { activeVersion, shownGradeBody, checkGradeBody };
