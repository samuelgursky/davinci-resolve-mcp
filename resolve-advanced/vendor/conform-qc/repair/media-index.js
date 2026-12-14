'use strict';

/**
 * repair/media-index.js — a media index for re-resolving sources (spec §3.2 /
 * §9 true-source search). Pure: built from a list of media descriptors; no IO.
 *
 * Resolves by exact basename, by reel+TC, and by naming-variant (proxy↔original,
 * e.g. a "…4K-2K…" proxy → its "…4K…" scan) — the proxy/scan naming relationship.
 *
 * The rule every lookup keeps: only words that describe the ENCODING (extension,
 * proxy/codec words, the "-2K" marker) may differ between a name and its match.
 * A number, a take letter or any other word that differs means a different clip,
 * and two files that answer equally well are a question for a person. Both come
 * back from suggest(), never as a match.
 */

/** Words that describe the encoding, so a proxy and its original may differ in them. */
const VARIANT_NOISE = new Set(['2k', 'proxy', 'prores', 'h264', 'dnx']);

const SUGGESTION_MIN_SCORE = 0.3;
const MAX_SUGGESTIONS = 3;

/** Lower-cased, composed (macOS hands out decomposed names), without the extension. A
 *  purely numeric ending ("plate.0012") is a frame or clip number, not an extension. */
function stem(name) {
  return String(name || '')
    .normalize('NFC')
    .toLowerCase()
    .replace(/\.(?=[a-z0-9]*[a-z])[a-z0-9]+$/, '');
}

function allTokens(name) {
  return stem(name)
    .split(/[^\p{L}\p{N}\p{M}]+/u)
    .filter(Boolean);
}

/** Word tokens of two or more characters. */
function normTokens(name) {
  return allTokens(name).filter((t) => t.length >= 2);
}

/** The ordered tokens that say WHICH clip this is: everything but the encoding words. */
function identityTokens(name) {
  return allTokens(name).filter((t) => !VARIANT_NOISE.has(t));
}

const identityKey = (name) => identityTokens(name).join(' ');

/**
 * A normalized basename key for proxy↔original matching. Erases only the
 * extension, the proxy resolution marker "4k-2k" → "4k" and repeated whitespace.
 * Take markers (#2), roll ids and trailing numbers survive.
 */
function normalizedKey(name) {
  return stem(name)
    .replace(/4k-2k/g, '4k')
    .replace(/\s+/g, ' ')
    .trim();
}

function addTo(map, key, path) {
  if (!map.has(key)) map.set(key, new Set());
  map.get(key).add(path);
}

const onlyOne = (paths) => (paths && paths.size === 1 ? [...paths][0] : null);

class MediaIndex {
  /** @param {object[]} media  [{ path, basename, reel?, startTc?, role? }] */
  constructor(media = []) {
    this.media = media.map((m) => ({ ...m, _tokens: new Set(identityTokens(m.basename)) }));
    // Each map holds every path for a key: a key with more than one path is
    // ambiguous and answers null rather than whichever file was listed last.
    this.byBasenameMap = new Map();
    this.byNormalizedMap = new Map();
    this.byIdentityMap = new Map();
    for (const m of this.media) {
      addTo(this.byBasenameMap, m.basename, m.path);
      addTo(this.byNormalizedMap, normalizedKey(m.basename), m.path);
      addTo(this.byIdentityMap, identityKey(m.basename), m.path);
    }
    // Document frequency per token, for ranking suggestions: words common to
    // nearly every name weigh ~nothing; distinctive ones (the roll/date) carry it.
    this.N = this.media.length;
    this.df = new Map();
    for (const m of this.media) for (const t of m._tokens) this.df.set(t, (this.df.get(t) || 0) + 1);
  }

  /** Inverse document frequency (smoothed): rare/distinctive tokens weigh more. */
  idf(token) {
    return Math.log((this.N + 1) / ((this.df.get(token) || 0) + 1)) + 1;
  }

  /** The one file with exactly this name; null when none, or several in different folders. */
  byBasename(basename) {
    return onlyOne(this.byBasenameMap.get(basename));
  }

  /** The one file whose normalized key is the same; null when none or ambiguous. */
  byNormalized(basename) {
    return onlyOne(this.byNormalizedMap.get(normalizedKey(basename)));
  }

  /** The one file on this reel (at this start timecode, when given); null when none or ambiguous. */
  byReelTc(reel, startTc) {
    return onlyOne(new Set(this.media.filter((x) => x.reel === reel && (startTc == null || x.startTc === startTc)).map((x) => x.path)));
  }

  /**
   * The one file that is the same clip under a differently decorated name: same
   * numbers, letters and words in the same order, ignoring separators and
   * encoding words. Returns { path, basename, score: 1 } or null. Anything
   * weaker is in suggest().
   *
   * Origin separation (test vs production) is the CALLER's job: index only the
   * finishing trees, or pass opts.excludePathContains.
   */
  findTrueSource(name, opts = {}) {
    const key = identityKey(name);
    if (!key) return null;
    const excluded = opts.excludePathContains || [];
    const paths = [...(this.byIdentityMap.get(key) || [])].filter((p) => !excluded.some((x) => String(p || '').includes(x)));
    if (paths.length !== 1) return null;
    return { path: paths[0], basename: this.media.find((m) => m.path === paths[0]).basename, score: 1 };
  }

  /**
   * Near matches for a person to choose from, best first: [{ path, basename, score }].
   * A suggestion shares at least one word that not every file has.
   */
  suggest(name, opts = {}) {
    const want = [...new Set(identityTokens(name))];
    const total = want.reduce((s, t) => s + this.idf(t), 0);
    if (!total) return [];
    const min = opts.minScore != null ? opts.minScore : SUGGESTION_MIN_SCORE;
    const found = new Map();
    for (const m of this.media) {
      const shared = want.filter((t) => m._tokens.has(t));
      if (this.N > 1 && !shared.some((t) => this.df.get(t) < this.N) && identityKey(name) !== identityKey(m.basename)) continue;
      const score = Math.round((shared.reduce((s, t) => s + this.idf(t), 0) / total) * 1000) / 1000;
      if (score >= min && !found.has(m.path)) found.set(m.path, { path: m.path, basename: m.basename, score });
    }
    return [...found.values()].sort((a, b) => b.score - a.score).slice(0, opts.limit || MAX_SUGGESTIONS);
  }
}

module.exports = { MediaIndex, normTokens, normalizedKey };
