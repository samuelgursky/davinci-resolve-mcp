'use strict';

/**
 * repair/ — the repair strategy LADDER (spec §9).
 *
 * For a cut that failed verification, try strategies in order; the first that
 * detects proposes a fix. The fix is RE-VERIFIED (re-sample + compare) before
 * acceptance; deterministic strategies that re-verify clean ≥ gate auto-apply
 * (§15), everything else is propose-only (human approves). The diagnosis class +
 * outcome are recorded to ConformKnowledge so confidence improves with use.
 *
 * Unrepairable / low-confidence → flag to the V2 track (one annotated clip).
 */

const { ConformKnowledge } = require('../knowledge');
const strategies = require('./strategies');

const DEFAULT_ORDER = [
  strategies.scaleDoubleCount,
  strategies.subclipOffset,
  strategies.ticksRetime,
  strategies.staleRelink,
];

/**
 * @param {object} opts {
 *   order?            strategy list (default DEFAULT_ORDER)
 *   knowledge?        a ConformKnowledge store (created if absent)
 *   confidenceGate?   default 0.90 (§15 SSIM threshold)
 *   reverify?(cut, proposal, ctx) -> Promise<{ ok:boolean, confidence:number }>  optional re-sample+compare;
 *                     without it every fix stays 'propose-only'
 * }
 */
function makeRepairLadder(opts = {}) {
  const order = opts.order || DEFAULT_ORDER;
  const knowledge = opts.knowledge || new ConformKnowledge();
  const gate = opts.confidenceGate != null ? opts.confidenceGate : 0.9;

  async function repair(cut, ctx = {}) {
    for (const s of order) {
      if (!s.detect(cut, ctx)) continue;
      const proposal = s.propose(cut, ctx);
      const hasFix = proposal && proposal.fix != null;

      // A fix is only a proposal until the repaired cut has been looked at again.
      // The strategy's own confidence says how sure the arithmetic is, not that
      // the picture is right, so it never stands in for the re-check.
      let confidence = proposal && proposal.confidence != null ? proposal.confidence : null;
      let verified = false;
      const rechecked = !!opts.reverify && hasFix;
      if (rechecked) {
        const result = (await opts.reverify(cut, proposal, ctx)) || {};
        confidence = result.confidence != null ? result.confidence : null;
        verified = result.ok === true && confidence != null && confidence >= gate;
      }

      const accepted = verified && s.deterministic;
      const mode = !hasFix ? 'flag-v2' : accepted ? 'auto-apply' : rechecked && s.deterministic ? 'auto-rejected' : 'propose-only';
      // An untested proposal is neither a success nor a failure.
      if (rechecked || !hasFix) {
        knowledge.record({ class: s.klass, scope: proposal.scope }, { strategy: s.id, outcome: verified ? 'success' : 'failure' });
      }

      return {
        strategy: s.id,
        klass: s.klass,
        deterministic: !!s.deterministic,
        proposal,
        accepted,
        verified,
        mode,
        confidence,
        diagnosis: proposal.diagnosis,
      };
    }
    // Nothing matched — irreducible, goes to V2.
    knowledge.record({ class: 'unrepairable', scope: cut.cutId }, { strategy: 'flag-v2', outcome: 'failure' });
    return { strategy: null, klass: 'unrepairable', accepted: false, mode: 'flag-v2', diagnosis: 'no repair strategy matched — flag to V2' };
  }

  return { knowledge, repair, order };
}

module.exports = { makeRepairLadder, DEFAULT_ORDER, strategies };
