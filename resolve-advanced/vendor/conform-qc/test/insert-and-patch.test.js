'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');

const { resolveLatestVersion } = require('../ops/insert');
const { diffTimelines, rippleUpdate } = require('../ops/patch');

test('a rejected version is never the one to use', () => {
  assert.equal(resolveLatestVersion([{ version: 1, approved: false }, { version: 2, approved: false }]), null);
  assert.equal(resolveLatestVersion([{ version: 1, approved: true }, { version: 2, approved: false }]).version, 1);
  // A version nobody has judged is still usable.
  assert.equal(resolveLatestVersion([{ version: 1 }, { version: 2 }]).version, 2);
});

test('a patched cut plays the revised source, and its neighbours move with it', () => {
  const current = [
    { cutId: 'a', seqstart: 0, seqend: 48, source_basename: 'A.mov', sourceFrame: 10, path: '/m/A.mov' },
    { cutId: 'b', seqstart: 48, seqend: 96, source_basename: 'B.mov', sourceFrame: 20, path: '/m/B.mov' },
  ];
  const revised = [{ seqstart: 0, seqend: 40, source_basename: 'A v2.mov', sourceFrame: 300, path: '/m/A v2.mov' }, { ...current[1] }];
  const { rippled } = rippleUpdate(current, diffTimelines(current, revised));
  assert.deepEqual(
    rippled.map((c) => [c.cutId, c.seqstart, c.seqend, c.source_basename, c.sourceFrame, c.path]),
    [['a', 0, 40, 'A v2.mov', 300, '/m/A v2.mov'], ['b', 40, 88, 'B.mov', 20, '/m/B.mov']],
  );
});
