'use strict';

/**
 * Normalized-key relink tier (proxy↔original exact match). Regression for the
 * production-reel conform bug where the IDF tokenizer dropped the single-char take marker
 * and collapsed "…#2" onto "…#1" (a DIFFERENT rescan of the same shot).
 */

const test = require('node:test');
const assert = require('node:assert/strict');

const { MediaIndex, normalizedKey } = require('../repair/media-index');

const HIGHRES = [
  { path: '/hr/ProRes4444XQ/Studio Sample of Light S16mm 9R MNO 4K 0101 SC A01 A02 A03.mov' },
  { path: '/hr/Pickups/Sample S16mm 9R 4K 0202 SC B01-B03 A08-A012 #1.mov' },
  { path: '/hr/Pickups/Sample S16mm 9R 4K 0202 SC B01-B03 A08-A012 #2.mov' },
  { path: '/hr/Pickups/Sample S16mm 9R 4K 0202 SC A07 A04-A06.mov' },
  { path: '/hr/Tests/Studio S16mm 4412 LowCn 4K 0303a.mov' },
].map((m) => ({ ...m, basename: m.path.split('/').pop() }));

const idx = new MediaIndex(HIGHRES);

test('normalizedKey: erases proxy decoration but preserves the take marker', () => {
  assert.equal(
    normalizedKey('Sample S16mm 9R 4K 0202 SC B01-B03 A08-A012 #2.mp4'),
    normalizedKey('Sample S16mm 9R 4K 0202 SC B01-B03 A08-A012 #2.mov'),
  );
  assert.notEqual(
    normalizedKey('Sample S16mm 9R 4K 0202 SC B01-B03 A08-A012 #2.mp4'),
    normalizedKey('Sample S16mm 9R 4K 0202 SC B01-B03 A08-A012 #1.mov'),
  );
  // The 4K-2K proxy marker is erased; a trailing number never is.
  assert.equal(
    normalizedKey('Studio Sample of Light S16mm 9R MNO 4K-2K 0101 SC A01 A02 A03.mov'),
    normalizedKey('Studio Sample of Light S16mm 9R MNO 4K 0101 SC A01 A02 A03.mov'),
  );
  assert.notEqual(normalizedKey('Studio S16mm 4412 LowCn 4K 0303a_1.mov'), normalizedKey('Studio S16mm 4412 LowCn 4K 0303a.mov'));
});

test('byNormalized: #2 proxy resolves to the #2 original, not #1', () => {
  const hit = idx.byNormalized('Sample S16mm 9R 4K 0202 SC B01-B03 A08-A012 #2.mp4');
  assert.equal(hit, '/hr/Pickups/Sample S16mm 9R 4K 0202 SC B01-B03 A08-A012 #2.mov');
  const hit1 = idx.byNormalized('Sample S16mm 9R 4K 0202 SC B01-B03 A08-A012 #1.mp4');
  assert.equal(hit1, '/hr/Pickups/Sample S16mm 9R 4K 0202 SC B01-B03 A08-A012 #1.mov');
});

test('byNormalized: a 4K-2K proxy resolves to the original scan; a _1 copy is only suggested', () => {
  assert.equal(
    idx.byNormalized('Studio Sample of Light S16mm 9R MNO 4K-2K 0101 SC A01 A02 A03.mov'),
    '/hr/ProRes4444XQ/Studio Sample of Light S16mm 9R MNO 4K 0101 SC A01 A02 A03.mov',
  );
  assert.equal(idx.byNormalized('Studio S16mm 4412 LowCn 4K 0303a_1.mov'), null);
  assert.equal(idx.suggest('Studio S16mm 4412 LowCn 4K 0303a_1.mov')[0].path, '/hr/Tests/Studio S16mm 4412 LowCn 4K 0303a.mov');
});

test('byNormalized: refuses to guess when the key is ambiguous', () => {
  const dup = new MediaIndex([
    { path: '/a/Shot 4K 0508.mov', basename: 'Shot 4K 0508.mov' },
    { path: '/b/Shot 4K-2K 0508.mov', basename: 'Shot 4K-2K 0508.mov' },
  ]);
  assert.equal(dup.byNormalized('Shot 4K 0508.mp4'), null);
});
