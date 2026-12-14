/**
 * Which bundled template generation (21 or 19) serves a Resolve version. Accepts 21, '19',
 * '19.1.3'; nothing given means 21. A word is refused: the wrong generation imports and renders black.
 */
function templateGeneration(version) {
  if (version === undefined || version === null || version === '') return 21;
  const major = Number((String(version).match(/^\s*(\d+)(\.\d+)*\s*$/) || [])[1]);
  if (!Number.isInteger(major)) throw new TypeError(`templateVersion must be a Resolve version such as 21 or "19.1.3", not ${JSON.stringify(version)}`);
  return major >= 21 ? 21 : 19;
}

module.exports = { templateGeneration };
