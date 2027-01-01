/**
 * CDL Exporter - ASC Color Decision List Generation
 *
 * Generates CDL (ASC Color Decision List) files from grade parameters.
 * CDL is an industry-standard format for exchanging color correction data
 * between different color grading systems and software.
 *
 * CDL Format Reference:
 * - Slope: Multiplier applied to each color channel (equivalent to Gain in DaVinci Resolve)
 * - Offset: Value added to each color channel after slope
 * - Power: Exponent applied to each channel (power = 1 / (1 + stored gamma))
 * - Saturation: Global saturation multiplier
 *
 * Supports both CDL and CCC (Color Correction Collection) formats.
 *
 * @module drx/cdl-exporter
 */

const { checkXml } = require('../bounded-read');
const { unescapeXml } = require('../drp-format/xml-builder');
const { neutralStored, OFFSET_STORED_PER_NORM } = require('../drx-parameters/parameter-units');

/** A neutral CDL; a new object each time so no caller can edit another's. */
const neutralCDL = () => ({
  slope: { r: 1.0, g: 1.0, b: 1.0 },
  offset: { r: 0.0, g: 0.0, b: 0.0 },
  power: { r: 1.0, g: 1.0, b: 1.0 },
  saturation: 1.0,
});

/**
 * Convert DRX/Resolve parameters to CDL SOP+Sat values
 *
 * `params` holds STORED values, as drx-parser hands them out (not panel values):
 * - Gain R/G/B x Master -> Slope
 * - Offset -> Offset: stored 1.0 moves the picture by 0.2 of full scale
 * - Gamma -> Power: 1 / (1 + gamma)
 * - Saturation -> Saturation: the stored value is already the multiplier
 * A missing or null value is neutral.
 *
 * Lift has no CDL equivalent: it is added to the offset number as it stands, which is an
 * approximation. describeCDLLoss() says so, and names everything else a CDL cannot carry.
 *
 * @param {Object} params - stored grade parameters
 * @returns {Object} - CDL SOP+Sat values
 */
function drxToCDL(params) {
  const cdl = neutralCDL();
  if (!params) return cdl;

  const { gain, offset, lift, gamma } = params;
  for (const ch of ['r', 'g', 'b']) {
    cdl.slope[ch] = (gain?.[ch] ?? 1) * (gain?.master ?? 1);
    cdl.offset[ch] = (offset?.[ch] ?? 0) / OFFSET_STORED_PER_NORM + (lift?.[ch] ?? 0) + (lift?.master ?? 0);
    cdl.power[ch] = gammaToPower((gamma?.[ch] ?? 0) + (gamma?.master ?? 0));
  }
  cdl.saturation = params.saturation ?? 1;
  return cdl;
}

// Parameters a CDL carries, and the mode flag Resolve writes beside every plain grade.
const CDL_PARAMS = /^(gain|gamma|offset|lift|lumMixSlider)\.|^saturation\.primary$|^qualifier\.mode$/;

/**
 * What a CDL made from this node leaves out or only approximates, in words.
 * @param {Object} node - a node from drx-parser
 * @param {number} [nodeCount] - nodes in the grade the node came from
 * @returns {string[]}
 */
function describeCDLLoss(node, nodeCount = 1) {
  const out = [];
  if (nodeCount > 1) out.push(`The grade has ${nodeCount} nodes; the CDL holds the first one only.`);
  if (!node) return out;
  if (node.enabled === false) out.push('The exported node is switched off in the grade; the CDL applies its correction anyway.');
  if (node.keyframed) out.push('The exported node is keyframed; the CDL holds its first value only.');

  const params = (node.correctors || []).filter((c) => c.enabled !== false).flatMap((c) => c.parameters || []);
  const value = (name) => params.find((p) => p.name === name)?.value ?? neutralStored(name);
  const moved = (name) => Math.abs(value(name) - neutralStored(name)) > 1e-6;
  const perChannel = (wheel) => ['r', 'g', 'b'].some((ch) => moved(`${wheel}.${ch}`));

  if (perChannel('lift') || moved('lift.master')) {
    out.push('Lift has no CDL equivalent; it was added to the CDL offset, which is only an approximation.');
  }
  const lumMix = value('lumMixSlider.master');
  const wheels = ['lift', 'gamma', 'gain'].filter(perChannel);
  if (lumMix > 0 && wheels.length) {
    out.push(`Lum Mix is ${Math.round(lumMix * 100)}: Resolve holds back luma when ${wheels.join('/')} R/G/B move. A CDL has no such control, so it will look brighter or darker than the grade.`);
  }
  if (perChannel('gamma') && moved('gamma.master')) {
    out.push('Gamma R/G/B and Gamma Master are both set; the CDL power adds them, which has not been measured against Resolve.');
  }
  const dropped = new Set();
  for (const p of params) {
    if (CDL_PARAMS.test(p.name)) continue;
    if (typeof p.value === 'number' && neutralStored(p.name) !== undefined && Math.abs(p.value - neutralStored(p.name)) <= 1e-6) continue;
    dropped.add(String(p.name).split('.')[0]);
  }
  if (dropped.size) out.push(`Not in the CDL: ${[...dropped].join(', ')}.`);
  return out;
}

/**
 * Convert a stored Resolve gamma to CDL power. 0 is neutral; below -1 there is no power.
 */
function gammaToPower(gamma) {
  return 1.0 / (1.0 + Math.max(-0.99, gamma));
}

/**
 * Convert CDL power to Resolve gamma value
 *
 * @param {number} power - CDL power value
 * @returns {number} - Resolve gamma value
 */
function powerToGamma(power) {
  // gamma = (1 / power) - 1
  if (!(power > 0)) throw new Error(`CDL power must be greater than 0, got ${power}`);
  return (1.0 / power) - 1.0;
}

/**
 * Generate a single CDL XML ColorCorrection element
 *
 * @param {Object} cdlValues - CDL SOP+Sat values from drxToCDL()
 * @param {Object} options - Generation options
 * @param {string} options.id - Correction ID (e.g., "shot_001")
 * @param {string} options.description - Optional description
 * @returns {string} - CDL XML ColorCorrection element
 */
function generateColorCorrection(cdlValues, options = {}) {
  const {
    id = 'correction_001',
    description = '',
  } = options;

  const cdl = cdlValues || neutralCDL();

  // Format numbers to 6 decimal places for precision
  const fmt = (n) => n.toFixed(6);

  const slopeStr = `${fmt(cdl.slope.r)} ${fmt(cdl.slope.g)} ${fmt(cdl.slope.b)}`;
  const offsetStr = `${fmt(cdl.offset.r)} ${fmt(cdl.offset.g)} ${fmt(cdl.offset.b)}`;
  const powerStr = `${fmt(cdl.power.r)} ${fmt(cdl.power.g)} ${fmt(cdl.power.b)}`;
  const satStr = fmt(cdl.saturation);

  let xml = `    <ColorCorrection id="${escapeXml(id)}">`;

  if (description) {
    xml += `\n      <Description>${escapeXml(description)}</Description>`;
  }

  xml += `
      <SOPNode>
        <Slope>${slopeStr}</Slope>
        <Offset>${offsetStr}</Offset>
        <Power>${powerStr}</Power>
      </SOPNode>
      <SatNode>
        <Saturation>${satStr}</Saturation>
      </SatNode>
    </ColorCorrection>`;

  return xml;
}

/**
 * Generate a complete CDL file from grade parameters
 *
 * @param {Object} params - DRX/Resolve grade parameters
 * @param {Object} options - Generation options
 * @param {string} options.id - Correction ID
 * @param {string} options.description - Description
 * @param {string} options.inputDescription - Input color space description
 * @param {string} options.viewingDescription - Viewing color space description
 * @returns {string} - Complete CDL XML file content
 */
function generateCDL(params, options = {}) {
  const {
    id = 'grade_001',
    description = '',
    inputDescription = '',
    viewingDescription = '',
  } = options;

  const cdlValues = drxToCDL(params);
  const colorCorrection = generateColorCorrection(cdlValues, { id, description });

  let xml = `<?xml version="1.0" encoding="UTF-8"?>
<ColorDecisionList xmlns="urn:ASC:CDL:v1.2">`;

  if (inputDescription) {
    xml += `\n  <InputDescription>${escapeXml(inputDescription)}</InputDescription>`;
  }

  if (viewingDescription) {
    xml += `\n  <ViewingDescription>${escapeXml(viewingDescription)}</ViewingDescription>`;
  }

  xml += `
  <ColorDecision>
${colorCorrection}
  </ColorDecision>
</ColorDecisionList>
`;

  return xml;
}

/**
 * Generate a CCC (Color Correction Collection) file with multiple corrections
 *
 * @param {Array} corrections - Array of { params, id, description } objects
 * @param {Object} options - Generation options
 * @param {string} options.inputDescription - Input color space description
 * @param {string} options.viewingDescription - Viewing color space description
 * @returns {string} - Complete CCC XML file content
 */
function generateCCC(corrections, options = {}) {
  const {
    inputDescription = '',
    viewingDescription = '',
  } = options;

  const colorCorrectionElements = corrections.map((corr, index) => {
    const cdlValues = drxToCDL(corr.params);
    return generateColorCorrection(cdlValues, {
      id: corr.id || `correction_${String(index + 1).padStart(3, '0')}`,
      description: corr.description || '',
    });
  });

  let xml = `<?xml version="1.0" encoding="UTF-8"?>
<ColorCorrectionCollection xmlns="urn:ASC:CDL:v1.2">`;

  if (inputDescription) {
    xml += `\n  <InputDescription>${escapeXml(inputDescription)}</InputDescription>`;
  }

  if (viewingDescription) {
    xml += `\n  <ViewingDescription>${escapeXml(viewingDescription)}</ViewingDescription>`;
  }

  for (const cc of colorCorrectionElements) {
    xml += `\n${cc}`;
  }

  xml += `
</ColorCorrectionCollection>
`;

  return xml;
}

/**
 * Generate CDL from a version in the VersionStore
 *
 * @param {Object} version - Version object from VersionStore
 * @param {Object} options - Generation options
 * @param {string} options.clipName - Clip name for ID generation
 * @returns {string} - CDL XML content
 */
function generateCDLFromVersion(version, options = {}) {
  const {
    clipName = 'clip',
  } = options;

  // Generate ID from clip name and version number
  const id = `${sanitizeId(clipName)}_v${version.number.replace(/\./g, '_')}`;

  return generateCDL(version.params, {
    id,
    description: version.description || version.label || `Version ${version.number}`,
  });
}

/**
 * Generate a CCC collection from multiple versions
 *
 * @param {Array} versions - Array of version objects from VersionStore
 * @param {Object} options - Generation options
 * @param {string} options.clipName - Clip name for ID generation
 * @returns {string} - CCC XML content
 */
function generateCCCFromVersions(versions, options = {}) {
  const {
    clipName = 'clip',
  } = options;

  const corrections = versions.map(version => ({
    params: version.params,
    id: `${sanitizeId(clipName)}_v${version.number.replace(/\./g, '_')}`,
    description: version.description || version.label || `Version ${version.number}`,
  }));

  return generateCCC(corrections, options);
}

/** The numbers of one CDL element, or null when the element is absent or empty (= neutral). */
function readNumbers(content, tag, count, id) {
  const m = content.match(new RegExp(`<${tag}>([^<]+)</${tag}>`, 'i'));
  if (!m || !m[1].trim()) return null;
  const numbers = m[1].trim().split(/\s+/).map(Number);
  if (numbers.length !== count || !numbers.every(Number.isFinite)) {
    throw new Error(`CDL correction '${id}': ${tag} must hold ${count} number${count > 1 ? 's' : ''}, got "${m[1].trim()}"`);
  }
  return numbers;
}

/**
 * Parse a CDL file and extract SOP+Sat values
 *
 * @param {string} cdlContent - CDL XML content
 * @returns {Array} - Array of { id, cdlValues } objects
 */
function parseCDL(cdlContent) {
  checkXml(cdlContent, 'the CDL document');
  // A commented-out correction or value is not part of the look. CDATA and processing
  // instructions are matched first and kept, since a `<!--` inside them opens nothing.
  cdlContent = cdlContent.replace(/(<!\[CDATA\[[\s\S]*?\]\]>|<\?[\s\S]*?\?>)|<!--[\s\S]*?-->/g, (all, keep) => keep || '');
  // Elements may carry a prefix bound to the CDL namespace (<cdl:Slope>); read them as unprefixed.
  for (const [, prefix] of cdlContent.matchAll(/\sxmlns:([\w.-]+)\s*=\s*["']urn:ASC:CDL:/g)) {
    cdlContent = cdlContent.split(`<${prefix}:`).join('<').split(`</${prefix}:`).join('</');
  }
  const results = [];

  // Simple XML parsing for CDL (avoid external dependencies)
  // The id attribute may be empty or absent; such corrections are still looks.
  const correctionRegex = /<ColorCorrection(\s[^>]*?)?(?<!\/)>([\s\S]*?)<\/ColorCorrection>/gi;
  let match;

  while ((match = correctionRegex.exec(cdlContent)) !== null) {
    const idMatch = (match[1] || '').match(/(?:^|\s)id\s*=\s*(["'])(.*?)\1/);
    const id = idMatch ? unescapeXml(idMatch[2]) : '';
    const content = match[2];

    const cdlValues = neutralCDL();
    for (const [tag, key] of [['Slope', 'slope'], ['Offset', 'offset'], ['Power', 'power']]) {
      const numbers = readNumbers(content, tag, 3, id);
      if (numbers) [cdlValues[key].r, cdlValues[key].g, cdlValues[key].b] = numbers;
    }
    const sat = readNumbers(content, 'Saturation', 1, id);
    if (sat) [cdlValues.saturation] = sat;

    results.push({ id, cdlValues });
  }

  return results;
}

/**
 * Convert CDL values to DRX/Resolve parameters in STORED units (the reverse of drxToCDL).
 *
 * @param {Object} cdlValues - CDL SOP+Sat values; missing or null = neutral
 * @returns {Object} - stored grade parameters
 */
function cdlToDRX(cdlValues) {
  const { slope, offset, power, saturation } = cdlValues || {};
  const rgb = (read) => ({ r: read('r'), g: read('g'), b: read('b') });
  const params = {
    lift: { r: 0, g: 0, b: 0, master: 0 },
    gamma: { ...rgb((ch) => powerToGamma(power?.[ch] ?? 1)), master: 0 },
    gain: { ...rgb((ch) => slope?.[ch] ?? 1), master: 1 },
    offset: rgb((ch) => (offset?.[ch] ?? 0) * OFFSET_STORED_PER_NORM),
    saturation: saturation ?? 1,
  };
  // A CDL acts on each channel by itself. Resolve's own SetCDL writes Lum Mix 0 beside the gain
  // for that; at the default Lum Mix the channels would be luma-compensated.
  const perChannel = ['r', 'g', 'b'].some((ch) => params.gain[ch] !== 1 || params.gamma[ch] !== 0);
  if (perChannel) params.lumMixSlider = 0;
  return params;
}

/**
 * Escape XML special characters
 * @private
 */
function escapeXml(str) {
  if (!str) return '';
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&apos;');
}

/**
 * Sanitize a string to be used as an XML ID
 * @private
 */
function sanitizeId(str) {
  if (!str) return 'unknown';
  return String(str)
    .replace(/[^a-zA-Z0-9_-]/g, '_')
    .replace(/^[^a-zA-Z_]/, '_')
    .substring(0, 64);
}

module.exports = {
  // Main generation functions
  generateCDL,
  generateCCC,
  generateColorCorrection,

  // Version-aware generation
  generateCDLFromVersion,
  generateCCCFromVersions,

  // Conversion utilities
  drxToCDL,
  cdlToDRX,
  describeCDLLoss,
  gammaToPower,
  powerToGamma,

  // Parsing
  parseCDL,

  // Constants
  CDL_DEFAULTS: neutralCDL(),
};
