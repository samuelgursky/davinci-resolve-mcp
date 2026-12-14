'use strict';

/**
 * packaging/relink.js — produce a RELINK package: rewrite a turnover's media
 * pathurls to their real resolved locations via the media index (exact basename,
 * then the same clip under a proxy's spelling). This is the §9 true-source
 * search applied to the whole turnover — turns an offline turnover into a
 * grade-ready, relinked timeline. Pure (string rewrite + injected MediaIndex).
 */

const { pathToUrl, urlBasename, unescapeXml } = require('./path-url');

/**
 * @param {string} xml         the turnover XMEML
 * @param {MediaIndex} mediaIndex
 * @param {object} opts        { minScore }
 * @returns {{ xml, resolved:[{base,path,how}], unresolved:string[] }}
 */
function resolvePathurls(xml, mediaIndex, opts = {}) {
  const minScore = opts.minScore != null ? opts.minScore : 0.55;
  const resolved = [];
  const unresolved = [];
  const out = xml.replace(/<pathurl>(file:[^<]+)<\/pathurl>/g, (m, url) => {
    const base = urlBasename(unescapeXml(url));
    let real = mediaIndex.byBasename(base);
    let how = 'exact';
    if (!real) {
      real = mediaIndex.byNormalized(base) || (mediaIndex.findTrueSource(base, { minScore }) || {}).path;
      how = 'renamed';
    }
    if (!real) {
      unresolved.push(base);
      return m;
    }
    resolved.push({ base, path: real, how });
    return `<pathurl>${pathToUrl(real)}</pathurl>`;
  });
  return { xml: out, resolved, unresolved };
}

module.exports = { resolvePathurls };
