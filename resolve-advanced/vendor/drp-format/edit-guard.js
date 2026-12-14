/**
 * Every timeline edit ends here: the archive is written, read back, and compared with the one it
 * came from. Only what the edit declared may differ.
 */

const { openArchive } = require('../bounded-read');
const { splitTrackElements, splitTrackItems, getItemsInner, setItemsInner, itemDbId } = require('./seq-surgery');

const TRACK_VECS = ['VideoTrackVec', 'AudioTrackVec', 'SubtitleTrackVec'];
const squeeze = (xml) => xml.replace(/>\s+/g, '>').replace(/\s+</g, '<');
const withoutStart = (xml) => squeeze(xml).replace(/<Start>[^<]*<\/Start>/, '<Start/>');

/** { items: id → {track, xml}, tracks: id → xml without its items, rest: everything else }. */
function describe(xml) {
  const items = new Map();
  const tracks = new Map();
  let rest = xml;
  for (const tag of TRACK_VECS) {
    const vec = rest.match(new RegExp(`<${tag}>([\\s\\S]*?)</${tag}>`));
    if (!vec) continue;
    for (const track of splitTrackElements(vec[1])) {
      const id = (track.match(/<Sm2TiTrack\b[^>]*\bDbId="([^"]+)"/) || [])[1];
      for (const item of splitTrackItems(getItemsInner(track))) items.set(itemDbId(item), { track: id, xml: withoutStart(item) });
      tracks.set(id, squeeze(setItemsInner(track, '')));
    }
    rest = rest.replace(vec[0], () => `<${tag}/>`);
  }
  return { items, tracks, rest: squeeze(rest) };
}

/**
 * Throw unless `after` differs from `before` only as declared.
 *
 * Items may change their <Start> (a ripple moves them), and new items and tracks may appear; an
 * existing item may change, move track or disappear only when it is named.
 *
 * @param {Buffer|object} before - archive bytes, or the opened archive
 * @param {Buffer} after
 * @param {object} allowed
 * @param {string} allowed.entry       - the one container that was edited
 * @param {string[]} [allowed.changed] - item ids that may change or change track
 * @param {string[]} [allowed.removed] - item ids that may disappear
 */
async function assertOnlyEdited(before, after, { entry, changed = [], removed = [] }) {
  const fail = (what) => { throw new Error(`edit check: ${what}. Nothing was written.`); };
  const [a, b] = [Buffer.isBuffer(before) ? await openArchive(before) : before, await openArchive(after)];
  const names = (zip) => Object.keys(zip.files).filter((n) => !zip.files[n].dir).sort();
  if (names(a).join('\n') !== names(b).join('\n')) fail('the archive does not hold the same files');
  for (const name of names(a)) {
    if (name === entry) continue;
    const [x, y] = [await a.file(name).async('nodebuffer'), await b.file(name).async('nodebuffer')];
    if (!x.equals(y)) fail(`${name} changed, and only ${entry} was to be edited`);
  }
  const [was, is] = [describe(await a.file(entry).async('string')), describe(await b.file(entry).async('string'))];
  if (was.rest !== is.rest) fail(`${entry} changed outside its tracks`);
  for (const [id, xml] of was.tracks) {
    if (is.tracks.get(id) !== xml) fail(`track ${id} changed outside its items`);
  }
  for (const [id, item] of was.items) {
    const now = is.items.get(id);
    if (!now) {
      if (!removed.includes(id)) fail(`item ${id} disappeared`);
    } else if (!changed.includes(id) && (now.xml !== item.xml || now.track !== item.track)) {
      fail(`item ${id} changed`);
    }
  }
}

/** Put `xml` in `entry`, write the archive and check it. Returns the checked bytes. */
async function finishEdit(zip, entry, xml, allowed = {}) {
  const source = await openArchiveView(zip, entry);
  zip.file(entry, xml);
  const buffer = await zip.generateAsync({ type: 'nodebuffer', compression: 'DEFLATE' });
  await assertOnlyEdited(source, buffer, { entry, ...allowed });
  return buffer;
}

/** The opened archive as it was before `entry` is replaced in it. */
async function openArchiveView(zip, entry) {
  const original = { async: zip.file(entry).async.bind(zip.file(entry)) };
  return { files: { ...zip.files }, file: (name) => (name === entry ? original : zip.file(name)) };
}

module.exports = { assertOnlyEdited, finishEdit };
