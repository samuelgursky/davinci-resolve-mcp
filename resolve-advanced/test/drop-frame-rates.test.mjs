/** Drop-frame exists only at the 30-based rates; a semicolon elsewhere drops nothing. */
import test from 'node:test';
import assert from 'node:assert/strict';
import { tcToFrames as editorialTc } from '../server/editorial.mjs';
import { tcToFrames as inventoryTc } from '../server/media-inventory.mjs';

for (const [name, tcToFrames] of [['editorial', editorialTc], ['media-inventory', inventoryTc]]) {
  test(`${name} tcToFrames drops frames only where drop-frame is defined`, () => {
    for (const [fps, frames] of [[23.976, 86400], [24, 86400], [25, 90000], [50, 180000], [29.97, 107892], [59.94, 215784], [119.88, 431568]]) {
      assert.equal(tcToFrames('01:00:00;00', fps), frames, `${fps} fps`);
    }
  });
}
