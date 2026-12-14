/**
 * list_sequences — ONE offline enumeration entry point for the app's "which sequence?" picker.
 *
 * Works across xml/edl/otio/drt/drp/aaf/prproj and returns a uniform
 *   [{ id, name, eventCount, index }]
 * so the Conform surface can drive a single selector regardless of the turnover format.
 * FCPXML (Final Cut Pro X) is refused by name. AAF goes through pyaaf2 (aaf.mjs); drt/drp reuse the DRT parser.
 *
 * Detection is by file extension unless an explicit `format` is passed.
 */
import fs from 'node:fs/promises';
import path from 'node:path';

import { parseInterchangeSequences } from './editorial.mjs';
import { listAafSequences } from './aaf.mjs';
import { listPrprojSequences } from './prproj.mjs';
import { drt } from './libs.mjs';

const EXT_FORMAT = {
  '.edl': 'edl',
  '.otio': 'otio',
  '.xml': 'xml',
  '.fcpxml': 'xml',
  '.xmeml': 'xml',
  '.drt': 'drt',
  '.drp': 'drp',
  '.aaf': 'aaf',
  '.prproj': 'prproj',
};

/** Normalize a format string / file extension to a canonical parser key. */
export function detectFormat(filePath, explicit) {
  if (explicit) {
    const f = String(explicit).toLowerCase();
    if (['xmeml', 'fcp7', 'fcpxml'].includes(f)) return 'xml';
    return f;
  }
  const ext = path.extname(String(filePath || '')).toLowerCase();
  const fmt = EXT_FORMAT[ext];
  if (!fmt) {
    throw new Error(`list_sequences: unknown extension '${ext || '(none)'}' — pass an explicit format (edl|otio|xml|drt|drp|aaf).`);
  }
  return fmt;
}

/** Map a parseDRT() result → uniform [{id,name,eventCount,index}]. Shared with the drt tool. */
export function summarizeDrtTimelines(parsed) {
  const tls = parsed.timelines || [];
  // E127: a compound container is NESTED in every timeline/compound whose
  // tracks place a clip named after it — the picker should offer the parent.
  const nestedIn = new Map();
  for (const tl of tls) {
    for (const t of tl.videoTracks || []) {
      for (const c of t.clips || []) {
        if (c.compound) {
          if (!nestedIn.has(c.compound)) nestedIn.set(c.compound, []);
          if (!nestedIn.get(c.compound).includes(tl.name)) nestedIn.get(c.compound).push(tl.name);
        }
      }
    }
  }
  return tls.map((tl, index) => {
    const vids = (tl.videoTracks || []).reduce((n, t) => n + (t.clips ? t.clips.length : 0), 0);
    const auds = (tl.audioTracks || []).reduce((n, t) => n + (t.clips ? t.clips.length : 0), 0);
    return {
      id: parsed.seqContainers && parsed.seqContainers[index] ? parsed.seqContainers[index] : tl.name || `seq${index + 1}`,
      name: tl.name || `Sequence ${index + 1}`,
      eventCount: vids + auds,
      index,
      ...(tl.kind ? { kind: tl.kind } : {}),
      nestedIn: nestedIn.get(tl.name) || [],
    };
  });
}

/**
 * Enumerate sequences in a turnover file.
 * @param {string} filePath absolute path to the interchange/project file
 * @param {{format?:string, fps?:number}} [opts]
 * @returns {Promise<Array<{id:string,name:string,eventCount:number,index:number}>>}
 */
export async function listSequences(filePath, opts = {}) {
  const fmt = detectFormat(filePath, opts.format);

  if (fmt === 'prproj') return listPrprojSequences(filePath);

  if (fmt === 'aaf') {
    const seqs = await listAafSequences(filePath);
    return seqs.map((s, index) => ({ ...s, index }));
  }

  if (fmt === 'drt' || fmt === 'drp') {
    const parsed = await drt().parseDRT(filePath);
    return summarizeDrtTimelines(parsed);
  }

  // Text interchange. One sequence keeps the file's name, as it always had; several need their own.
  const sequences = parseInterchangeSequences(fmt, await fs.readFile(filePath, 'utf8'), { fps: opts.fps });
  if (sequences.length === 1) {
    const name = path.basename(filePath);
    return [{ id: name, name, eventCount: sequences[0].events.length, index: 0 }];
  }
  return sequences.map((s, index) => ({ id: `${index}`, name: s.name, eventCount: s.events.length, index }));
}
