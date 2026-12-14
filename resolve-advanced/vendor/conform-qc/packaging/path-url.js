'use strict';

/**
 * packaging/path-url.js — the one place a path becomes an XMEML <pathurl> and
 * back. Each folder name is percent-encoded on its own, so separators survive
 * and a '#', '?' or '%' in a name cannot change what the URL means.
 *
 * A path is read by its own form, not by the machine this runs on: a turnover
 * made on Windows is opened on a Mac. A drive letter or a UNC prefix makes `\` a
 * separator; in any other path `\` is an ordinary character.
 */

const WINDOWS_PATH = /^(?:[a-z]:[\\/]|\\\\)/i;

/** Percent-decode, leaving any '%' that is not an escape as it is. */
function decodePercent(text) {
  return String(text).replace(/(?:%[0-9a-f]{2})+/gi, (run) => {
    try {
      return decodeURIComponent(run);
    } catch (e) {
      return run; // not UTF-8
    }
  });
}

/** The folders and file name of an absolute path. */
function segments(p) {
  return String(p).split(WINDOWS_PATH.test(p) ? /[\\/]/ : '/');
}

/** The last component of an absolute path, whichever system wrote it. */
function pathBasename(p) {
  return segments(p).pop();
}

/** An absolute path -> `file://localhost/…`; `\\server\share` -> `file://server/share`.
 *  Something that already is a file URL is returned unchanged. */
function pathToUrl(p) {
  if (!p) return '';
  const s = String(p);
  if (/^file:\/\//i.test(s)) return s;
  const encoded = segments(s).map(encodeURIComponent);
  if (s.startsWith('\\\\')) return `file://${encoded.slice(2).join('/')}`;
  return `file://localhost${/^[a-z]:/i.test(s) ? '/' : ''}${encoded.join('/')}`;
}

/** The path inside a file URL, or null for anything else. */
function urlToPath(url) {
  const m = String(url || '').match(/^file:\/\/([^/]*)(\/.*)$/i);
  if (!m) return null;
  const host = m[1].toLowerCase();
  const local = decodePercent(m[2]);
  if (host && host !== 'localhost') return `//${m[1]}${local}`;
  return /^\/[a-z]:[\\/]/i.test(local) ? local.slice(1) : local;
}

/** The file name at the end of a (possibly percent-encoded) pathurl. */
function urlBasename(url) {
  const p = urlToPath(url);
  return p == null ? decodePercent(url).split('/').pop() : pathBasename(p);
}

const XML_ENTITIES = { amp: '&', lt: '<', gt: '>', quot: '"', apos: "'" };

const escapeXml = (s) => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');

const unescapeXml = (s) =>
  String(s).replace(/&(?:#x([0-9a-f]+)|#(\d+)|(amp|lt|gt|quot|apos));/gi, (whole, hex, dec, name) => {
    if (name) return XML_ENTITIES[name.toLowerCase()];
    const code = parseInt(hex || dec, hex ? 16 : 10);
    return code <= 0x10ffff ? String.fromCodePoint(code) : whole;
  });

module.exports = { pathToUrl, urlToPath, urlBasename, pathBasename, decodePercent, escapeXml, unescapeXml };
