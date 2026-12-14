'use strict';

/** A repair counts as done only after the repaired cut was looked at again. */

const test = require('node:test');
const assert = require('node:assert/strict');

const { makeRepairLadder, strategies } = require('../repair');
const { ConformKnowledge } = require('../knowledge');

const CTX = { ticksPerFrame: 10584000000, sequenceWidth: 3840, sequenceHeight: 2160 };
const subclip = { cutId: 'c', is_subclip: true, subclip_startoffset: 100, xml_in: 5, pproTicksIn: 5 * CTX.ticksPerFrame, scale_premiere: 100, srcW: 3840, srcH: 2160 };

test('without a re-check a fix is a proposal, and nothing is recorded as a success', async () => {
  const knowledge = new ConformKnowledge();
  const r = await makeRepairLadder({ knowledge }).repair(subclip, CTX);
  assert.equal(r.klass, 'subclip-offset');
  assert.equal(r.proposal.fix.sourceFrame, 105);
  assert.equal(r.accepted, false);
  assert.equal(r.verified, false);
  assert.equal(r.mode, 'propose-only');
  assert.equal(knowledge.query({ class: 'subclip-offset' }), null);
});

test('a re-check that passes applies the fix and records it', async () => {
  const knowledge = new ConformKnowledge();
  const seen = [];
  const r = await makeRepairLadder({ knowledge, reverify: async (cut, proposal) => { seen.push(proposal.fix); return { ok: true, confidence: 0.97 }; } }).repair(subclip, CTX);
  assert.deepEqual(seen, [{ sourceFrame: 105 }]);
  assert.equal(r.accepted, true);
  assert.equal(r.mode, 'auto-apply');
  assert.equal(knowledge.query({ class: 'subclip-offset' }).successes, 1);
});

test('a re-check that fails, is unsure, or gives no answer does not', async () => {
  for (const answer of [{ ok: false, confidence: 0.2 }, { ok: true, confidence: 0.5 }, { ok: true }, null, undefined]) {
    const knowledge = new ConformKnowledge();
    const r = await makeRepairLadder({ knowledge, reverify: async () => answer }).repair(subclip, CTX);
    assert.equal(r.accepted, false, JSON.stringify(answer));
    assert.equal(r.mode, 'auto-rejected');
    const seen = knowledge.query({ class: 'subclip-offset' });
    assert.ok(!seen || seen.successes === 0, JSON.stringify(answer));
  }
});

test('scale: a clip whose source already fills the sequence at its own size is not "repaired"', () => {
  // 130% on a source as large as the sequence is a push-in, not a double count.
  const pushIn = { scale_premiere: 130, srcW: 3840, srcH: 2160 };
  assert.equal(strategies.scaleDoubleCount.detect(pushIn, CTX), false);
  const half = { scale_premiere: 200, srcW: 1920, srcH: 1080 };
  assert.equal(strategies.scaleDoubleCount.detect(half, CTX), true);
  assert.equal(strategies.scaleDoubleCount.propose(half, CTX).fix.scale, 100);
  // A source narrower than the sequence is fitted by its height.
  const narrow = { scale_premiere: 150, srcW: 1440, srcH: 1080 };
  assert.equal(strategies.scaleDoubleCount.propose(narrow, CTX).fix.scale, 75);
});
