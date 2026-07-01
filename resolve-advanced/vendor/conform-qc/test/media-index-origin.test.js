'use strict';

/**
 * MediaIndex IDF weighting + origin separation (§10.5) — regression for the real
 * false-match found on a production volume: a TEST roll (…Test…0404a) scored 0.75
 * against a production scan (…0101…) on shared boilerplate tokens.
 *
 * Fix: IDF-weighted token overlap — distinctive roll/date tokens decide the
 * match, boilerplate (Studio/Sample/S16mm/4K) weighs ~nothing, so a
 * generic-only overlap stays well under threshold. Origin separation (excluding
 * the Tests tree for a finishing relink) is done by INDEX COMPOSITION, not a
 * name heuristic — because not every test source carries a "test" token
 * (LowCn / Normal / Reversal Dev do not).
 */

const test = require('node:test');
const assert = require('node:assert/strict');
const { MediaIndex } = require('../repair/media-index');

const PROD_A04 = { path: '/vol/FilmLab Sample/ProRes4444XQ/Studio Sample of Light S16mm 9R MNO 4K 0101 SC A04 A05 A06.mov', basename: 'Studio Sample of Light S16mm 9R MNO 4K 0101 SC A04 A05 A06.mov' };
const PROD_A07 = { path: '/vol/FilmLab Sample/ProRes4444XQ/Studio Sample of Light S16mm 9R MNO 4K 0101 SC A07 A08 A09.mov', basename: 'Studio Sample of Light S16mm 9R MNO 4K 0101 SC A07 A08 A09.mov' };
const TEST_0404 = { path: '/vol/FilmLab Sample/Tests/Studio Sample Test S16mm 9R MNO 4K 0404a.mov', basename: 'Studio Sample Test S16mm 9R MNO 4K 0404a.mov' };

const full = new MediaIndex([PROD_A04, PROD_A07, TEST_0404]);

test('IDF: a TEST source resolves to the test scan, not the production scan (the 0.75 false-match)', () => {
  const t = full.findTrueSource('Studio Sample Test S16mm 9R MNO 4K 0404a.mov', { minScore: 0.55 });
  assert.ok(t, 'the test source resolves');
  assert.match(t.path, /\/Tests\//, `test source must match the test scan, not production: ${JSON.stringify(t)}`);
});

test('IDF: distinctive roll tokens decide the match, not shared boilerplate', () => {
  // A04-A06 proxy must pick the A04-A06 scan over the A07-A09 scan, despite all
  // the shared "Studio Sample of Light S16mm 9R MNO 4K 0101" boilerplate.
  const p = full.findTrueSource('Studio Sample of Light S16mm 9R MNO 4K-2K 0101 SC A04 A05 A06.mov', { minScore: 0.55 });
  assert.ok(p, 'the production proxy resolves');
  assert.match(p.path, /ProRes4444XQ/, `production proxy must match the 4K scan: ${JSON.stringify(p)}`);
  assert.ok(p.basename.includes('A04 A05 A06') && !p.basename.includes('A07'), 'matches the right roll');
});

test('origin separation by index composition: a finishing-only index gives a test source no false production match', () => {
  // A finishing relink builds the index from the finishing trees only (the Tests
  // tree is excluded at composition). The test source then shares only generic
  // tokens with the production scans, so IDF keeps it under threshold → null.
  const finishing = new MediaIndex([PROD_A04, PROD_A07]);
  const t = finishing.findTrueSource('Studio Sample Test S16mm 9R MNO 4K 0404a.mov', { minScore: 0.55 });
  assert.equal(t, null, `test source must NOT false-match production in a finishing-only index: ${JSON.stringify(t)}`);
});

test('opts.excludePathContains drops a tree inline (caller convenience)', () => {
  const t = full.findTrueSource('Studio Sample Test S16mm 9R MNO 4K 0404a.mov', { minScore: 0.55, excludePathContains: ['/Tests/'] });
  assert.equal(t, null, 'excluding /Tests/ inline leaves no production false-match');
});
