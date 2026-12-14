/**
 * The parts every Resolve .drp and .drt export has: project.xml, the media pool's folders, and one
 * container per timeline, each naming a sequence the pool knows. Nothing here reads a blob.
 */

const { XMLValidator } = require('fast-xml-parser');

const SEQ_CONTAINER = /(^|\/)SeqContainer(\d*\.xml|\/[^/]+\.xml)$/;
const MP_FOLDER = /(^|\/)MpFolder\.xml$/;

const rootOf = (xml) => (xml.replace(/^﻿/, '').match(/^(?:\s+|<\?[\s\S]*?\?>|<!--[\s\S]*?-->)*<([^\s/>]+)/) || [])[1] || null;

/**
 * @param {Object<string,string>} files - entry name → XML text, XML entries only
 * @returns {Array<{path:string|null, message:string}>} empty when the shape is right
 */
function archiveShapeProblems(files) {
  const problems = [];
  const names = Object.keys(files);
  for (const name of names) {
    const ok = XMLValidator.validate(files[name]);
    if (ok !== true) problems.push({ path: name, message: `not well-formed XML: ${ok.err.msg} (line ${ok.err.line})` });
  }
  const root = (name, want) => {
    const got = rootOf(files[name]);
    if (got !== want) problems.push({ path: name, message: `root element is <${got}>, not <${want}>` });
  };
  if (files['project.xml'] === undefined) problems.push({ path: null, message: 'Missing required file: project.xml' });
  else root('project.xml', 'SM_Project');
  const folders = names.filter((n) => MP_FOLDER.test(n));
  if (!folders.length) problems.push({ path: null, message: 'no media pool folder (MediaPool/**/MpFolder.xml)' });
  folders.forEach((n) => root(n, 'Sm2MpFolder'));

  const sequences = new Set(folders.flatMap((n) => [...files[n].matchAll(/<Sm2Sequence\b[^>]*\bDbId="([^"]+)"/g)].map((m) => m[1])));
  for (const name of names.filter((n) => SEQ_CONTAINER.test(n))) {
    root(name, 'Sm2SequenceContainer');
    const used = new Set([...files[name].matchAll(/<Sequence>\s*([^<\s]+)\s*<\/Sequence>/g)].map((m) => m[1]));
    for (const id of used) {
      if (!sequences.has(id)) problems.push({ path: name, message: `its tracks belong to sequence ${id}, which is not in the media pool` });
    }
  }
  return problems;
}

module.exports = { archiveShapeProblems, rootOf, SEQ_CONTAINER, MP_FOLDER };
