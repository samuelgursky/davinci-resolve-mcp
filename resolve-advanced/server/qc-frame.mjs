/**
 * Frame-level QC (Phases 6–7) — the pixel adjudicator on top of the lineage store.
 * Per cut: a sampled conform frame (highres @oracle frame, transform applied) vs a
 * sampled reference frame (@record position, burn-in masked) → brightness-robust SSIM
 * classify → MATCH/OFFSET/WRONG/REF_OFFLINE/UNREADABLE → category (ok / offset /
 * red-conform / yellow-turnover / blue-ref-offline / review). Verdicts cache in the
 * lineage store; the snapshot diff makes re-runs incremental (only changed cuts re-compared).
 *
 * REF_OFFLINE: the reference frame is (near-)black/flat over its non-burn-in area, so the
 * shot was offline/black UPSTREAM (editorial never rendered it). The reference cannot
 * adjudicate — flagged inconclusive (Blue), NOT a false WRONG against a source that does
 * have picture. This is the check that was missing while reversed/offline clips slipped
 * through: a black reference vs a source-with-picture used to score as a conform error.
 *
 * Sampling is INJECTED (ffmpeg adapters in real use; synthetic buffers in tests) — this
 * module is pure comparison + orchestration, like the rest of the conform-qc core.
 */

import { createRequire } from 'node:module';
import * as lineage from './lineage-db.mjs';
import { fileIdentity, qcCacheKey } from './qc-cache-key.mjs';

const require = createRequire(import.meta.url);
const metrics = require('../vendor/conform-qc/compare/metrics.js');

const baseCategory = (v) => (v === 'MATCH' ? 'ok' : v === 'OFFSET' ? 'offset' : v === 'WRONG' ? 'wrong' : v === 'REF_OFFLINE' ? 'ref_offline' : 'review');

/**
 * Is the reference frame (near-)black/flat over its non-burn-in area? Such a frame
 * carries no picture to compare against — the shot was offline/black upstream — so the
 * cut must become REF_OFFLINE rather than be classified (a source WITH picture vs a black
 * reference would otherwise score WRONG). Counts the fraction of non-masked pixels at or
 * below `blackLevel`; burn-in pixels (mask===1) are skipped so a TC slate over black still
 * reads as blank. refGray is Float64 0..1, length width*height.
 */
export function referenceIsBlank(refGray, opts = {}) {
  if (!refGray || !refGray.length) return false;
  const mask = opts.mask || null;
  const blackLevel = opts.blackLevel != null ? opts.blackLevel : 0.06;
  const minFraction = opts.blankFraction != null ? opts.blankFraction : 0.96;
  let used = 0;
  let black = 0;
  for (let i = 0; i < refGray.length; i++) {
    if (mask && mask[i]) continue; // skip burn-in region
    used += 1;
    if (refGray[i] <= blackLevel) black += 1;
  }
  if (used < 16) return false; // too little signal to judge
  return black / used >= minFraction;
}

/**
 * Classify one cut from two grayscale buffers (Float64, 0..1, width*height).
 * opts: { width, height, mask, maxShift, thresholds }.
 */
export function classifyCut(conformGray, refGray, opts = {}) {
  const c = metrics.classify(conformGray, refGray, {
    width: opts.width,
    height: opts.height,
    mask: opts.mask,
    maxShift: opts.maxShift,
    thresholds: opts.thresholds,
  });
  let scaleResidual = null;
  if ((c.verdict === 'OFFSET' || c.verdict === 'WRONG') && opts.width && opts.height) {
    try {
      scaleResidual = metrics.findScale(refGray, conformGray, opts.mask || null, opts.width, opts.height, {}).residual;
    } catch {
      /* ignore */
    }
  }
  return {
    verdict: c.verdict,
    category: baseCategory(c.verdict),
    structure: c.structure != null ? +c.structure.toFixed(4) : null,
    psnr: c.psnrNorm != null && Number.isFinite(c.psnrNorm) ? +c.psnrNorm.toFixed(2) : null,
    dx: c.offset ? c.offset.dx : null,
    dy: c.offset ? c.offset.dy : null,
    scale_residual: scaleResidual,
  };
}

/**
 * Refine a base verdict into the marker color (Phase 7):
 * WRONG/OFFSET + oracle satisfiable (source has the frame, aspect ok) → conform (RED)
 * source can't satisfy intent (offline / missing frame / aspect mismatch) → turnover (YELLOW)
 * UNREADABLE → review (human wipe)
 * `sat` = { sourceOnline, frameInRange, aspectOk } from the cut/media (caller supplies).
 */
export function markerCategory(verdict, sat = {}) {
  if (verdict === 'MATCH') return { category: 'ok', color: null };
  if (verdict === 'REF_OFFLINE') return { category: 'ref_offline', color: 'Blue' };
  if (verdict === 'UNREADABLE') return { category: 'review', color: 'Cyan' };
  const satisfiable = sat.sourceOnline !== false && sat.frameInRange !== false && sat.aspectOk !== false;
  if (!satisfiable) return { category: 'turnover', color: 'Yellow' };
  return { category: 'conform', color: 'Red' };
}


/**
 * Which frame to compare for a cut (E107). A cut whose edge sits under a
 * transition is a BLEND there — or black, for a fade — so its first record
 * frame proves nothing: a fade-in reads REF_OFFLINE, a dissolve reads WRONG,
 * both false. Sample the first frame CLEAR of the incoming window and before
 * the outgoing one; advance the source frame by the same record offset at the
 * cut's speed (reverse walks backward). A cut that lies entirely inside its
 * windows samples its midpoint and says so — the verdict is then a blend
 * compare, reported, never silently trusted.
 * @returns {{recordFrame:number|null, sourceFrame:number|null, offset:number, note:string|null}}
 */
export function pickQcFrame(cut) {
  const rs = cut.record_start;
  if (rs == null) return { recordFrame: null, sourceFrame: cut.oracle_source_frame ?? null, offset: 0, note: null };
  let win = null;
  if (cut.transition) {
    try {
      win = typeof cut.transition === 'string' ? JSON.parse(cut.transition) : cut.transition;
    } catch {
      win = null;
    }
  }
  let rec = rs;
  let note = null;
  if (win && (win.in || win.out)) {
    const last = cut.record_end != null ? cut.record_end - 1 : null;
    let lo = rs;
    let hi = last;
    if (win.in && win.in.end > lo) lo = win.in.end;
    if (win.out && hi != null && win.out.start - 1 < hi) hi = win.out.start - 1;
    if (hi == null || lo <= hi) {
      rec = lo;
      if (rec !== rs) note = `sampled at ${rec}, clear of the transition window (cut starts ${rs})`;
    } else {
      rec = Math.round((rs + (cut.record_end ?? rs)) / 2);
      note = `cut lies entirely inside transition windows — sampled midpoint ${rec} (a blend; verdict is indicative)`;
    }
  }
  const offset = rec - rs;
  let src = cut.oracle_source_frame ?? null;
  if (src != null && offset) {
    let k = 1;
    // A speed of 0 is a freeze: every record frame shows the same source frame.
    if (cut.speed != null && Number.isFinite(Number(cut.speed))) k = Math.abs(Number(cut.speed)) / 100;
    else if (cut.record_end != null && cut.xml_in != null && cut.xml_out != null && cut.record_end > rs) {
      const recSpan = cut.record_end - rs;
      const srcSpan = Math.abs(cut.xml_out - cut.xml_in);
      k = srcSpan / recSpan;
    }
    src = Math.round(src + (cut.reverse ? -1 : 1) * offset * k);
  }
  return { recordFrame: rec, sourceFrame: src, offset, note };
}

/**
 * QC a whole snapshot against a reference. Samplers are injected:
 * opts.sampleConform(cut) -> Float64 gray | null
 * opts.sampleReference(cut) -> Float64 gray | null
 * opts.satisfiability(cut) -> { sourceOnline, frameInRange, aspectOk } (optional → red/yellow split)
 * opts: { referenceRef, referencePath, mediaMap, samplerSettings, width, height, mask, maxShift,
 * incremental(default true), now }
 * Returns { scanned, cached, stale, counts, results }. Verdicts persist in the lineage store
 * with the key of what they compared (qc-cache-key.mjs); `stale` counts the stored ones that
 * were about other files or settings and were replaced. A frame that could not be read is
 * reported but stored without a key, so the next run tries it again.
 */
export async function qcSnapshot(dbPath, snapshotId, opts = {}) {
  const snap = lineage.getSnapshot(dbPath, snapshotId);
  if (!snap) throw new Error(`no snapshot ${snapshotId}`);
  const ref = opts.referenceRef ?? null;
  const results = [];
  let scanned = 0;
  let cached = 0;
  let stale = 0;
  const reference = fileIdentity(opts.referencePath);
  const settings = {
    sampler: opts.samplerSettings, width: opts.width, height: opts.height, mask: opts.mask, maxShift: opts.maxShift,
    thresholds: opts.thresholds, refBlackLevel: opts.refBlackLevel, refBlankFraction: opts.refBlankFraction,
  };
  for (const cut of snap.cuts) {
    // E107: compare a frame CLEAR of the cut's transition windows — samplers
    // read qc_record_frame / qc_source_frame when present.
    const pick = pickQcFrame(cut);
    const sat = opts.satisfiability ? opts.satisfiability(cut) : {};
    const cacheKey = qcCacheKey({
      reference, settings, sat,
      source: fileIdentity((opts.mediaMap && opts.mediaMap[cut.source_basename]) || cut.source_path),
      cut: { name: cut.source_basename, record: pick.recordFrame, source: pick.sourceFrame, scale: cut.scale_corrected, compound: !!cut.is_compound },
    });
    if (opts.incremental !== false) {
      const existing = lineage.getVerdict(dbPath, snapshotId, cut.cut_index, ref);
      if (existing && existing.cache_key === cacheKey) {
        cached += 1;
        results.push(existing);
        continue;
      }
      if (existing && existing.cache_key) stale += 1;
    }
    const cutForSample = { ...cut, qc_record_frame: pick.recordFrame, qc_source_frame: pick.sourceFrame };
    // A flattened COMPOUND cut (E122) has no flat source to sample: the XML
    // writer left only its name. Judging it against the reference could only
    // ever read WRONG — a false red — so it is review, with the reason.
    const isCompoundCut = !!cut.is_compound;
    const conform = isCompoundCut ? null : await opts.sampleConform(cutForSample);
    const referenceFrame = isCompoundCut ? null : await opts.sampleReference(cutForSample);
    const refFrame = pick.recordFrame ?? cut.record_start;
    let v;
    if (isCompoundCut) {
      v = {
        snapshot_id: snapshotId,
        cut_index: cut.cut_index,
        reference_ref: ref,
        reference_frame: refFrame,
        verdict: 'UNREADABLE',
        category: 'review',
        ran_at: opts.now ?? null,
      };
      pick.note = `compound clip "${cut.source_basename || ''}" — no flat source to sample; QC its inner cuts from an OTIO export (nested Stacks flatten)`;
    } else if (!referenceFrame) {
      // can't sample the reference → can't verify → human review
      v = {
        snapshot_id: snapshotId,
        cut_index: cut.cut_index,
        reference_ref: ref,
        reference_frame: refFrame,
        verdict: 'UNREADABLE',
        category: 'review',
        ran_at: opts.now ?? null,
      };
    } else if (referenceIsBlank(referenceFrame, { mask: opts.mask, blackLevel: opts.refBlackLevel, blankFraction: opts.refBlankFraction })) {
      // reference is black/flat → shot was offline upstream → can't adjudicate (NOT a conform error)
      v = {
        snapshot_id: snapshotId,
        cut_index: cut.cut_index,
        reference_ref: ref,
        reference_frame: refFrame,
        verdict: 'REF_OFFLINE',
        category: 'ref_offline',
        ran_at: opts.now ?? null,
      };
    } else if (!conform) {
      // the source couldn't deliver the frame (offline / missing / out of range) → turnover
      v = {
        snapshot_id: snapshotId,
        cut_index: cut.cut_index,
        reference_ref: ref,
        reference_frame: refFrame,
        verdict: 'WRONG',
        category: 'turnover',
        ran_at: opts.now ?? null,
      };
    } else {
      const c = classifyCut(conform, referenceFrame, opts);
      const mc = c.verdict === 'MATCH' ? { category: 'ok' } : markerCategory(c.verdict, sat);
      v = {
        snapshot_id: snapshotId,
        cut_index: cut.cut_index,
        reference_ref: ref,
        reference_frame: refFrame,
        verdict: c.verdict,
        category: mc.category,
        structure: c.structure,
        psnr: c.psnr,
        dx: c.dx,
        dy: c.dy,
        scale_residual: c.scale_residual,
        ran_at: opts.now ?? null,
      };
    }
    const unread = !isCompoundCut && (!referenceFrame || (!conform && v.verdict !== 'REF_OFFLINE'));
    if (unread) {
      const which = !referenceFrame ? 'reference' : 'source';
      pick.note = [pick.note, `no frame could be read from the ${which} (missing file, frame outside it, or a failed decode) — tried again on the next run`].filter(Boolean).join('; ');
    }
    v.cache_key = unread ? null : cacheKey;
    lineage.writeVerdict(dbPath, v);
    // The sampling note rides on the result (not the verdict row): where the
    // frame came from is part of the evidence, not part of the verdict.
    results.push(pick.note ? { ...v, sample_note: pick.note, sample_offset: pick.offset } : v);
    scanned += 1;
  }
  const counts = {};
  for (const r of results) counts[r.verdict] = (counts[r.verdict] || 0) + 1;
  return { snapshotId, referenceRef: ref, scanned, cached, stale, total: results.length, counts, results };
}

/**
 * Incremental payoff: after a fix produced a NEW snapshot, copy verdicts for UNCHANGED
 * cuts from the prior snapshot so only the diff's changed cuts need re-comparing.
 */
export function propagateVerdicts(dbPath, fromId, toId, referenceRef = null) {
  const d = lineage.diffSnapshots(dbPath, fromId, toId);
  const from = lineage.getSnapshot(dbPath, fromId);
  const to = lineage.getSnapshot(dbPath, toId);
  // Several cuts can start at one record frame (one per track), so changed cuts
  // are known by their index, not by where they start.
  const changed = new Set(d.changed.map((c) => c.cut_index));
  let copied = 0;
  for (const { a, b } of lineage.pairCuts(from.cuts, to.cuts).pairs) {
    if (changed.has(b.cut_index)) continue; // must re-QC
    const v = lineage.getVerdict(dbPath, fromId, a.cut_index, referenceRef);
    if (!v) continue;
    lineage.writeVerdict(dbPath, { ...v, snapshot_id: toId, cut_index: b.cut_index });
    copied += 1;
  }
  return { copied, mustReQC: [...new Set(d.changed.map((c) => c.record_start))] };
}

/** Build the marker plan (agent places via timeline_markers) from cached verdicts. */
export function markerPlan(dbPath, snapshotId, referenceRef = null) {
  const verdicts = lineage.listVerdicts(dbPath, snapshotId, referenceRef);
  const COLOR = { conform: 'Red', turnover: 'Yellow', review: 'Cyan', ref_offline: 'Blue' };
  return verdicts
    .filter((v) => v.category && v.category !== 'ok')
    .map((v) => ({
      record_start: v.reference_frame,
      color: COLOR[v.category] || 'Red',
      note:
        `${v.verdict}/${v.category}` +
        (v.structure != null ? ` struct=${v.structure}` : '') +
        (v.dx != null ? ` off=${v.dx},${v.dy}` : '') +
        (v.scale_residual != null ? ` scale=${v.scale_residual}` : ''),
    }));
}
