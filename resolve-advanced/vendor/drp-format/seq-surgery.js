/**
 * seq-surgery — shared primitives for editing a DaVinci Resolve timeline's
 * VideoTrackVec inside a real `.drp`/.drt SeqContainer, in place.
 *
 * A clip's track is encoded purely by which <Sm2TiTrack> it sits under, so all
 * track-targeting / move operations are string surgery on the SeqContainer XML.
 * Everything here is clone-based and identity-preserving: we never synthesize the
 * complex clip/track elements (Fusion comp blobs, media refs, grade bodies), we
 * relocate or clone real ones and only rewrite DbId / Start / Duration.
 *
 * Used by place-fusion-title.js (#74 title placement) and splice-clips.js
 * (general in-place clip moves). See
 * docs/design/drp-drx-drt-closeout-harness/knowledge/resolve21-schema-reconciliation.md
 *
 * @module drp-format/seq-surgery
 */

const { openArchive, readFileBounded } = require('../bounded-read');
const { generateUUID, unescapeXml } = require('./xml-builder');
const { MP_FOLDER } = require('./archive-shape');

// SeqContainer entry, both conventions: SeqContainer/<uuid>.xml and <folder>/SeqContainer<N>.xml.
const SEQ_ENTRY_RE = /(^|\/)SeqContainer(\d*\.xml|\/[^/]+\.xml)$/;

function listSeqEntries(zip) {
  const out = [];
  zip.forEach((p, e) => {
    if (e.dir) return;
    if (SEQ_ENTRY_RE.test(p)) out.push(p);
  });
  return out.sort();
}

async function loadDrpZip(drpInput) {
  const buf = Buffer.isBuffer(drpInput) ? drpInput : await readFileBounded(drpInput);
  return openArchive(buf);
}

/** Timelines and compounds the media pool names: [{ name, kind, sequenceId, ids }], ids = every id the pool knows it by. */
async function poolSequences(zip) {
  const out = [];
  for (const name of Object.keys(zip.files).filter((n) => MP_FOLDER.test(n))) {
    const xml = await zip.file(name).async('string');
    for (const m of xml.matchAll(/<(Sm2MpTimelineClip|Sm2MpCompoundClip) DbId="([^"]+)"[\s\S]*?<\/\1>/g)) {
      const sequenceId = (m[0].match(/<Sm2Sequence\b[^>]*\bDbId="([^"]+)"/) || [])[1] || null;
      const timelineId = (m[0].match(/<Sm2Timeline\b[^>]*\bDbId="([^"]+)"/) || [])[1];
      out.push({ name: unescapeXml((m[0].match(/<Name>([^<]*)<\/Name>/) || [, ''])[1]), kind: m[1] === 'Sm2MpTimelineClip' ? 'timeline' : 'compound', sequenceId, ids: [m[2], sequenceId, timelineId].filter(Boolean) });
    }
  }
  return out;
}

/**
 * Pick the target SeqContainer entry + xml. `timelineUuid` is the container's DbId, or any id the
 * media pool knows the timeline by. Without it the archive must hold exactly one timeline
 * (compounds do not count): entries sort by id, so "the first one" is an arbitrary timeline.
 * @returns {Promise<{entry:string, xml:string, seqId:string|null}>}
 */
async function selectTargetSeq(zip, timelineUuid) {
  const entries = listSeqEntries(zip);
  if (entries.length === 0) throw new Error('seq-surgery: no SeqContainer entries — not a .drp/.drt?');
  const found = [];
  for (const e of entries) {
    const xml = await zip.file(e).async('string');
    const id = (xml.match(/<Sm2SequenceContainer DbId="([^"]+)"/) || [])[1] || null;
    if (timelineUuid && id === timelineUuid) return { entry: e, xml, seqId: id };
    if (timelineUuid || /<VideoTrackVec>/.test(xml)) found.push({ entry: e, xml, seqId: id });
  }
  if (!timelineUuid && !found.length) throw new Error('seq-surgery: no timeline with a VideoTrackVec found');
  if (!timelineUuid && found.length === 1) return found[0];

  const pool = await poolSequences(zip);
  const sequenceOf = (f) => (f.xml.match(/<Sequence>\s*([^<\s]+)/) || [])[1];
  const named = found.map((f) => ({ ...f, known: pool.find((q) => q.sequenceId && q.sequenceId === sequenceOf(f)) }));
  const hits = named.filter((f) => (timelineUuid ? f.known && f.known.ids.includes(timelineUuid) : !f.known || f.known.kind === 'timeline'));
  if (hits.length === 1) return { entry: hits[0].entry, xml: hits[0].xml, seqId: hits[0].seqId };
  const list = named.map((f) => `${f.seqId}${f.known ? ` (${JSON.stringify(f.known.name)})` : ''}`).join(', ');
  throw new Error(timelineUuid
    ? `seq-surgery: timeline ${timelineUuid} not found. Timelines: ${list}`
    : `seq-surgery: the archive holds ${found.length} timelines; name one with timelineUuid: ${list}`);
}

// Top-level track <Element> blocks within a VideoTrackVec/AudioTrackVec body.
// Sm2TiTrack never nests another Sm2TiTrack, so a non-greedy match per track is safe.
function splitTrackElements(vecInner) {
  return vecInner.match(/<Element>\s*<Sm2TiTrack\b[\s\S]*?<\/Sm2TiTrack>\s*<\/Element>/g) || [];
}

// Clip <Element> blocks within a track's <Items>. A clip element never nests another
// clip element of the same tag, so non-greedy per clip is safe.
function splitClipElements(itemsInner) {
  return itemsInner.match(/<Element>\s*<Sm2Ti(?:Video|Audio)Clip\b[\s\S]*?<\/Sm2Ti(?:Video|Audio)Clip>\s*<\/Element>/g) || [];
}

// Every item on a track: clips, generators, transitions, subtitles, and kinds not known yet.
function splitTrackItems(itemsInner) {
  return (itemsInner.match(/<Element>\s*<(Sm2Ti\w+)\b[\s\S]*?<\/\1>\s*<\/Element>/g) || []);
}

function itemDbId(itemXml) {
  return (itemXml.match(/<Sm2Ti\w+\b[^>]*\bDbId="([^"]+)"/) || [])[1] || null;
}

// New ids for an element and everything in it. Text that names one of the replaced ids (a version
// table's <pActive>, a child's <Parent>) follows it; left alone it would point into the original.
function freshDbIds(xml) {
  const fresh = new Map();
  const out = xml.replace(/DbId="([0-9a-fA-F-]+)"/g, (m, id) => {
    if (!fresh.has(id)) fresh.set(id, generateUUID());
    return `DbId="${fresh.get(id)}"`;
  });
  return out.replace(/>([0-9a-fA-F-]+)</g, (m, id) => (fresh.has(id) ? `>${fresh.get(id)}<` : m));
}

/**
 * First frame of the timeline a container holds, or null when the archive does not say. The pool
 * keeps it as MediaExtents [start seconds, length seconds] beside the frame rate. An item that
 * already sits earlier means the reading does not apply, so nothing is refused on it.
 */
async function timelineOrigin(zip, seqXml) {
  const sequenceId = (seqXml.match(/<Sequence>\s*([^<\s]+)/) || [])[1];
  if (!sequenceId) return null;
  for (const name of Object.keys(zip.files).filter((n) => MP_FOLDER.test(n))) {
    const xml = await zip.file(name).async('string');
    const at = xml.indexOf(`<Sm2Sequence DbId="${sequenceId}"`);
    if (at < 0) continue;
    const own = xml.slice(at, xml.indexOf('</Sm2Sequence>', at));
    const double = (tag) => {
      const hex = (own.match(new RegExp(`<${tag}>([0-9a-fA-F]{16})`)) || [])[1];
      return hex ? Buffer.from(hex, 'hex').readDoubleLE(0) : NaN;
    };
    const origin = Math.round(double('MediaExtents') * double('FrameRate'));
    const starts = [...seqXml.matchAll(/<Start>(\d+)/g)].map((m) => Number(m[1]));
    return Number.isFinite(origin) && starts.every((s) => s >= origin) ? origin : null;
  }
  return null;
}

/** Throw when `frame` is before the timeline starts: Resolve drops such an item on import. */
async function assertAfterOrigin(what, zip, seqXml, frame, originFrame) {
  const origin = originFrame ?? await timelineOrigin(zip, seqXml);
  if (origin !== null && frame < origin) throw new RangeError(`${what} ${frame} is before the timeline starts (${origin}); Resolve drops it on import`);
}

function emptyTrackClone(trackElement) {
  return freshDbIds(trackElement).replace(/<Items>[\s\S]*?<\/Items>/, '<Items/>');
}

function getItemsInner(trackElement) {
  if (/<Items\s*\/>/.test(trackElement)) return '';
  const m = trackElement.match(/<Items>([\s\S]*?)<\/Items>/);
  return m ? m[1] : '';
}

function setItemsInner(trackElement, inner) {
  const body = inner && inner.trim() ? inner : null;
  if (/<Items\s*\/>/.test(trackElement)) {
    return body ? trackElement.replace(/<Items\s*\/>/, () => `<Items>${body}</Items>`) : trackElement;
  }
  return trackElement.replace(/<Items>[\s\S]*?<\/Items>/, () => (body ? `<Items>${body}</Items>` : '<Items/>'));
}

function insertClipIntoTrack(trackElement, clipElement) {
  const inner = getItemsInner(trackElement);
  return setItemsInner(trackElement, `${inner}${clipElement}`);
}

// Replace the VideoTrackVec body in a SeqContainer xml with a new ordered set of track elements.
function replaceVideoTrackVec(xml, trackElements) {
  const vtv = xml.match(/<VideoTrackVec>([\s\S]*?)<\/VideoTrackVec>/);
  if (!vtv) throw new Error('seq-surgery: target timeline has no VideoTrackVec');
  const body = `<VideoTrackVec>\n  ${trackElements.join('\n  ')}\n </VideoTrackVec>`;
  return xml.slice(0, vtv.index) + body + xml.slice(vtv.index + vtv[0].length);
}

function getVideoTracks(xml) {
  const vtv = xml.match(/<VideoTrackVec>([\s\S]*?)<\/VideoTrackVec>/);
  if (!vtv) throw new Error('seq-surgery: target timeline has no VideoTrackVec');
  return splitTrackElements(vtv[1]);
}

// Generic over track type. Audio tracks are also <Sm2TiTrack> (Type 1) inside <AudioTrackVec>.
const TRACK_VEC_TAG = { video: 'VideoTrackVec', audio: 'AudioTrackVec', subtitle: 'SubtitleTrackVec' };

function vecTagFor(trackType) {
  const tag = TRACK_VEC_TAG[trackType || 'video'];
  if (!tag) throw new Error(`seq-surgery: unknown trackType "${trackType}"`);
  return tag;
}

// Returns { match, inner, tracks } for the requested vec, or throws if absent.
function getTrackVec(xml, trackType) {
  const tag = vecTagFor(trackType);
  const m = xml.match(new RegExp(`<${tag}>([\\s\\S]*?)</${tag}>`));
  if (!m) throw new Error(`seq-surgery: target timeline has no ${tag}`);
  return { match: m, inner: m[1], tracks: splitTrackElements(m[1]) };
}

function replaceTrackVec(xml, trackType, vecMatch, trackElements) {
  const tag = vecTagFor(trackType);
  const body = `<${tag}>\n  ${trackElements.join('\n  ')}\n </${tag}>`;
  return xml.slice(0, vecMatch.index) + body + xml.slice(vecMatch.index + vecMatch[0].length);
}

module.exports = {
  SEQ_ENTRY_RE,
  listSeqEntries,
  loadDrpZip,
  selectTargetSeq,
  splitTrackElements,
  splitClipElements,
  splitTrackItems,
  itemDbId,
  poolSequences,
  freshDbIds,
  emptyTrackClone,
  timelineOrigin,
  assertAfterOrigin,
  getItemsInner,
  setItemsInner,
  insertClipIntoTrack,
  replaceVideoTrackVec,
  getVideoTracks,
  getTrackVec,
  replaceTrackVec,
};
