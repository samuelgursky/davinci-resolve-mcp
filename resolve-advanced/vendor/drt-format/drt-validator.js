/**
 * DRT validator — structural integrity check.
 *
 * Returns { valid, importable, errors: [{ code, path?, message }] }.
 *
 * Two layouts exist. Resolve's own .drt export is a whole project (project.xml, the media pool and
 * one container per timeline); it is checked as one, and is what Resolve imports. `buildDRT` writes
 * containers alone, with each timeline's name and rate inside them: valid for this package's own
 * readers, but `importable: false`.
 *
 * Codes: zip-open, no-seq, has-project (a project.xml that is not Resolve's), native-shape (see
 * drp-format/archive-shape), seq-schema, orphan-media (an empty <MediaFilePath>; whether a named
 * file exists is not checked).
 *
 * @module drt-format/drt-validator
 */

const { openArchive, readFileBounded } = require('../bounded-read');
const { archiveShapeProblems, rootOf, SEQ_CONTAINER } = require('../drp-format/archive-shape');

async function validateDRT(drtPathOrBuffer) {
  const errors = [];

  let buf;
  if (Buffer.isBuffer(drtPathOrBuffer)) {
    buf = drtPathOrBuffer;
  } else if (typeof drtPathOrBuffer === 'string') {
    try {
      buf = await readFileBounded(drtPathOrBuffer);
    } catch (e) {
      return { valid: false, importable: false, errors: [{ code: 'read-failed', message: e.message }] };
    }
  } else {
    return { valid: false, importable: false, errors: [{ code: 'bad-input', message: 'expected a string path or a Buffer' }] };
  }

  let zip;
  try {
    zip = await openArchive(buf);
  } catch (e) {
    return { valid: false, importable: false, errors: [{ code: 'zip-open', message: `failed to open zip: ${e.message}` }] };
  }

  const seqEntries = [];
  const xmlEntries = [];
  let hasProject = false;
  zip.forEach((p, e) => {
    if (e.dir) return;
    // Match both tool-authored SeqContainer<N>.xml and real Resolve SeqContainer/<uuid>.xml.
    if (SEQ_CONTAINER.test(p)) seqEntries.push(p);
    if (/(^|\/)project\.xml$/.test(p)) hasProject = true;
    if (p.endsWith('.xml')) xmlEntries.push(p);
  });

  if (seqEntries.length === 0) {
    errors.push({ code: 'no-seq', message: 'DRT must contain at least one SeqContainer*.xml' });
  }

  if (hasProject) {
    const files = {};
    for (const p of xmlEntries) files[p] = await zip.file(p).async('string');
    if (files['project.xml'] !== undefined && rootOf(files['project.xml']) === 'SM_Project') {
      for (const problem of archiveShapeProblems(files)) {
        errors.push({ code: 'native-shape', ...(problem.path ? { path: problem.path } : {}), message: problem.message });
      }
      return { valid: errors.length === 0, importable: errors.length === 0, errors };
    }
    errors.push({
      code: 'has-project',
      message: 'project.xml is not a Resolve project (<SM_Project>)',
    });
  }

  for (const p of seqEntries) {
    const xml = await zip.file(p).async('string');
    if (!/<Sm2SequenceContainer\b/.test(xml)) {
      errors.push({ code: 'seq-schema', path: p, message: 'missing <Sm2SequenceContainer> root' });
      continue;
    }
    if (!/<Name>[\s\S]*?<\/Name>/.test(xml)) {
      errors.push({ code: 'seq-schema', path: p, message: 'missing required <Name> field' });
    }
    if (!/<FrameRate>[\s\S]*?<\/FrameRate>/.test(xml)) {
      errors.push({ code: 'seq-schema', path: p, message: 'missing required <FrameRate> field' });
    }
    // Orphan-media: empty MediaFilePath strings.
    const mfpRe = /<MediaFilePath>([\s\S]*?)<\/MediaFilePath>/g;
    let m;
    let emptyCount = 0;
    while ((m = mfpRe.exec(xml)) !== null) {
      if (m[1].trim() === '') emptyCount += 1;
    }
    if (emptyCount > 0) {
      errors.push({
        code: 'orphan-media',
        path: p,
        message: `${emptyCount} clip(s) reference empty MediaFilePath`,
      });
    }
  }

  return { valid: errors.length === 0, importable: false, errors };
}

module.exports = { validateDRT };
