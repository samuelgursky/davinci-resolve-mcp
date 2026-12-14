/**
 * Read one sequence out of any turnover file, with what the reader left out. The one entry the
 * editorial and drt tools share, so every path chooses a sequence, uses a frame rate and reports
 * losses the same way.
 */
import fs from 'node:fs/promises';

import { parseInterchangeSequences } from './editorial.mjs';
import { parseAafDocument } from './aaf.mjs';
import { parsePrprojDoc } from './prproj.mjs';
import { pickSequence } from './interchange-common.mjs';

/**
 * @param {{format:string, path?:string, content?:string|object, fps?:number, sequenceName?:string, sequenceIndex?:number}} from
 *   aaf and prproj need a path; the text formats take either
 * @returns {Promise<{events:Array, dropped:Array, sequence?:string, sequences?:Array, fpsAssumed?:number, picked:object|null, document:object}>}
 */
export async function readTurnover({ format, path, content, fps, sequenceName, sequenceIndex }) {
  let document = {};
  let sequences;
  if (format === 'aaf') {
    document = await parseAafDocument(path ?? content);
    sequences = document.sequences;
  } else if (format === 'prproj') {
    document = parsePrprojDoc(path ?? content);
    sequences = document.sequences;
  } else {
    sequences = parseInterchangeSequences(format, content ?? await fs.readFile(path, 'utf8'), { fps });
  }
  const picked = pickSequence(sequences, { sequenceName, sequenceIndex });
  return {
    events: picked?.events ?? [],
    dropped: picked?.dropped ?? [],
    ...(picked ? { sequence: picked.name } : {}),
    ...(picked?.fpsAssumed ? { fpsAssumed: picked.fpsAssumed } : {}),
    picked,
    document,
  };
}
