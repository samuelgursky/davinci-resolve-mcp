/**
 * DaVinci Resolve Project (.drp) Validator
 *
 * Validates DRP files to ensure they will load correctly in DaVinci Resolve.
 * Checks archive structure, XML validity, binary blob integrity, and cross-references.
 *
 * @module drp-validator
 */

const fs = require('fs');
const path = require('path');
const { openArchiveSync, readFileBoundedSync } = require('../bounded-read');
const { isSafeArchiveEntryName } = require('./utils/safe-archive');
const { XMLParser } = require('fast-xml-parser');
const { archiveShapeProblems } = require('./archive-shape');
const { checkGradeBody } = require('./clip-grade');
const { decodeKeyedDict } = require('./keyed-dict');
const { decodeTimemap } = require('./media-timemap');

/**
 * Validation result levels
 */
const SEVERITY = {
  ERROR: 'error',     // Will prevent loading
  WARNING: 'warning', // May cause issues
  INFO: 'info',       // Informational only
};

/**
 * Known valid frame rates
 */
const VALID_FRAME_RATES = [
  23.976, 23.98, 24, 25, 29.97, 30, 48, 50, 59.94, 60, 120
];

/**
 * Main validation result class
 */
class ValidationResult {
  constructor() {
    this.valid = true;
    this.errors = [];
    this.warnings = [];
    this.info = [];
    this.stats = {
      filesChecked: 0,
      blobsValidated: 0,
      clipsFound: 0,
      groupsFound: 0,
    };
  }

  addIssue(severity, category, message, details = null) {
    const issue = { category, message, details };

    switch (severity) {
      case SEVERITY.ERROR:
        this.valid = false;
        this.errors.push(issue);
        break;
      case SEVERITY.WARNING:
        this.warnings.push(issue);
        break;
      case SEVERITY.INFO:
        this.info.push(issue);
        break;
    }
  }

  isValid() {
    return this.valid;
  }

  getSummary() {
    return {
      valid: this.valid,
      errorCount: this.errors.length,
      warningCount: this.warnings.length,
      infoCount: this.info.length,
      stats: this.stats,
    };
  }

  toJSON() {
    return {
      valid: this.valid,
      summary: this.getSummary(),
      errors: this.errors,
      warnings: this.warnings,
      info: this.info,
    };
  }
}

/**
 * Validate a DRP file
 * @param {string|Buffer} input - File path or buffer
 * @param {Object} options - Validation options
 * @returns {ValidationResult} Validation result
 */
function validateDRP(input, options = {}) {
  const result = new ValidationResult();
  const opts = {
    checkBlobs: true,
    checkReferences: true,
    checkTiming: true,
    verbose: false,
    ...options,
  };

  let archive;
  let files = {};

  // Step 1: Archive Integrity
  try {
    let zipBuffer;
    if (typeof input === 'string') {
      if (!fs.existsSync(input)) {
        result.addIssue(SEVERITY.ERROR, 'archive', `File not found: ${input}`);
        return result;
      }
      zipBuffer = readFileBoundedSync(input);
    } else if (Buffer.isBuffer(input)) {
      zipBuffer = input;
    } else {
      result.addIssue(SEVERITY.ERROR, 'archive', 'Invalid input: expected file path or buffer');
      return result;
    }

    // Check ZIP magic bytes
    if (zipBuffer[0] !== 0x50 || zipBuffer[1] !== 0x4b ||
        zipBuffer[2] !== 0x03 || zipBuffer[3] !== 0x04) {
      result.addIssue(SEVERITY.ERROR, 'archive', 'Invalid ZIP magic bytes (expected PK..)');
      return result;
    }

    archive = openArchiveSync(zipBuffer, typeof input === 'string' ? input : undefined);
    result.addIssue(SEVERITY.INFO, 'archive', 'ZIP archive structure valid');

  } catch (err) {
    result.addIssue(SEVERITY.ERROR, 'archive', `Failed to open archive: ${err.message}`);
    return result;
  }

  // Step 2: Extract and check required files
  try {
    const { entries } = archive;
    result.stats.filesChecked = entries.length;

    for (const entry of entries) {
      if (!entry.isDirectory) {
        // SECURITY: reject path-traversal entries and entries that would land on
        // JS prototype keys (__proto__, constructor). Even though files[] is
        // memory-only here, these names propagate into downstream Map/Object lookups.
        const name = entry.entryName;
        if (!isSafeArchiveEntryName(name)) {
          result.addIssue(SEVERITY.ERROR, 'archive', `Unsafe archive entry rejected: ${name}`);
          continue;
        }
        try {
          files[name] = archive.read(entry);
        } catch (err) {
          result.addIssue(SEVERITY.ERROR, 'archive', `Failed to extract: ${name}`, err.message);
        }
      }
    }

    const xmlFiles = Object.entries(files).filter(([n]) => n.endsWith('.xml')).map(([n, data]) => [n, data.toString('utf-8')]);
    for (const problem of archiveShapeProblems(Object.fromEntries(xmlFiles))) {
      result.addIssue(SEVERITY.ERROR, 'archive', problem.path ? `${problem.path}: ${problem.message}` : problem.message);
    }

    result.addIssue(SEVERITY.INFO, 'archive', `Extracted ${Object.keys(files).length} files`);

  } catch (err) {
    result.addIssue(SEVERITY.ERROR, 'archive', `Archive extraction failed: ${err.message}`);
    return result;
  }

  // Step 3: Parse and validate XML files
  const xmlParser = new XMLParser({
    ignoreAttributes: false,
    attributeNamePrefix: '@_',
    allowBooleanAttributes: true,
    parseTagValue: false, // a blob or id made only of digits must stay text
  });

  const parsedXml = {};
  const dbIds = new Set();
  const linkedGroups = new Set();
  const groupDbIds = new Set();
  const mediaPoolIds = new Set();
  const clipMediaRefs = new Set();

  for (const [filename, content] of Object.entries(files)) {
    if (filename.endsWith('.xml')) {
      try {
        const xmlString = content.toString('utf-8');
        const parsed = xmlParser.parse(xmlString);
        parsedXml[filename] = parsed;

        // Extract DbIds, groups, and references
        extractReferences(parsed, dbIds, linkedGroups, groupDbIds, mediaPoolIds, clipMediaRefs, result);

        result.addIssue(SEVERITY.INFO, 'xml', `Parsed: ${filename}`);

      } catch (err) {
        result.addIssue(SEVERITY.ERROR, 'xml', `Failed to parse ${filename}`, err.message);
      }
    }
  }

  // Step 4: Validate binary blobs
  if (opts.checkBlobs) {
    validateBlobs(parsedXml, result, opts.verbose);
  }

  // Step 5: Check reference integrity
  if (opts.checkReferences) {
    validateReferences(linkedGroups, groupDbIds, clipMediaRefs, mediaPoolIds, result);
  }

  // Step 6: Check timing values
  if (opts.checkTiming) {
    validateTiming(parsedXml, result);
  }

  return result;
}

/**
 * Extract references from parsed XML
 */
function extractReferences(obj, dbIds, linkedGroups, groupDbIds, mediaPoolIds, clipMediaRefs, result) {
  if (!obj || typeof obj !== 'object') return;

  // Handle DbId attributes
  if (obj['@_DbId']) {
    if (dbIds.has(obj['@_DbId'])) {
      result.addIssue(SEVERITY.WARNING, 'reference', `Duplicate DbId found`, obj['@_DbId']);
    }
    dbIds.add(obj['@_DbId']);
  }

  // Track Sm2Group DbIds
  if (obj['Sm2Group']) {
    const groups = Array.isArray(obj['Sm2Group']) ? obj['Sm2Group'] : [obj['Sm2Group']];
    for (const group of groups) {
      if (group['@_DbId']) {
        groupDbIds.add(group['@_DbId']);
        result.stats.groupsFound++;
      }
    }
  }

  // Track LinkedGroup references
  if (obj['LinkedGroup']) {
    const refs = Array.isArray(obj['LinkedGroup']) ? obj['LinkedGroup'] : [obj['LinkedGroup']];
    for (const ref of refs) {
      if (typeof ref === 'string') {
        linkedGroups.add(ref);
      }
    }
  }

  for (const key of Object.keys(obj)) {
    const children = Array.isArray(obj[key]) ? obj[key] : [obj[key]];
    // A clip can stand for a media file, a compound clip or a timeline: every pool item counts.
    if (/^Sm2(Mp\w+|SourceClip)$/.test(key)) {
      for (const item of children) if (item && item['@_DbId']) mediaPoolIds.add(item['@_DbId']);
    }
    if (/^Sm2(Ti)?(Video|Audio)Clip$/.test(key)) {
      for (const clip of children) {
        result.stats.clipsFound++;
        if (clip && clip['MediaRef']) clipMediaRefs.add(clip['MediaRef']);
      }
    }
  }

  // Recurse
  for (const key of Object.keys(obj)) {
    if (key.startsWith('@_')) continue;
    extractReferences(obj[key], dbIds, linkedGroups, groupDbIds, mediaPoolIds, clipMediaRefs, result);
  }
}

/**
 * Validate binary blob fields
 */
function validateBlobs(parsedXml, result, verbose) {
  const blobFields = [
    'FieldsBlob', 'EffectFiltersBA', 'MediaTimemapBA', 'Body',
    'MediaFrameRate', 'ImportExportMetadataBA', 'TracksBA',
    'VirtualAudioTrackBA', 'Clip', 'Radiometry', 'PreConformMediaExtents'
  ];

  function findBlobs(obj, path = '') {
    if (!obj || typeof obj !== 'object') return;

    for (const key of Object.keys(obj)) {
      if (key.startsWith('@_')) continue;

      const currentPath = path ? `${path}.${key}` : key;

      if (blobFields.includes(key)) {
        for (const value of [obj[key]].flat()) {
          if (typeof value !== 'string' || !value.length) continue;
          validateBlobHex(key, value.replace(/\s+/g, ''), currentPath, result, verbose);
          result.stats.blobsValidated++;
        }
      }

      if (typeof obj[key] === 'object') {
        findBlobs(obj[key], currentPath);
      }
    }
  }

  for (const [filename, parsed] of Object.entries(parsedXml)) {
    findBlobs(parsed, filename);
  }
}

/**
 * Validate a hex-encoded blob
 */
function validateBlobHex(blobType, hexString, path, result, verbose) {
  // Check hex validity
  if (!/^[0-9a-fA-F]*$/.test(hexString)) {
    result.addIssue(SEVERITY.ERROR, 'blob', `Invalid hex characters in ${blobType}`, path);
    return;
  }

  if (hexString.length % 2 !== 0) {
    result.addIssue(SEVERITY.ERROR, 'blob', `Odd hex length in ${blobType}`, path);
    return;
  }

  const buffer = Buffer.from(hexString, 'hex');

  switch (blobType) {
    case 'FieldsBlob':
      validateFieldsBlob(buffer, path, result, verbose);
      break;

    case 'EffectFiltersBA':
      validateEffectFiltersBA(buffer, path, result, verbose);
      break;

    case 'MediaFrameRate':
      validateMediaFrameRate(buffer, path, result, verbose);
      break;

    case 'MediaTimemapBA':
      validateMediaTimemapBA(buffer, path, result, verbose);
      break;

    case 'Body':
      validateBody(buffer, path, result, verbose);
      break;

    case 'ImportExportMetadataBA':
      validateFieldsBlob(buffer, path, result, verbose); // Same format
      break;

    default:
      if (verbose) {
        result.addIssue(SEVERITY.INFO, 'blob', `${blobType}: ${buffer.length} bytes`, path);
      }
  }
}

/**
 * Validate FieldsBlob structure
 */
function validateFieldsBlob(buffer, path, result, verbose) {
  if (buffer.length < 8) {
    result.addIssue(SEVERITY.ERROR, 'blob', 'FieldsBlob too short (< 8 bytes)', path);
    return;
  }

  const type = buffer.readUInt32BE(0);
  const say = (severity, message) => result.addIssue(severity, 'blob', `FieldsBlob ${message}`, path);
  if (type === 1) {
    try {
      const { entries } = decodeKeyedDict(buffer);
      if (verbose) say(SEVERITY.INFO, `Type 1: ${entries.length} fields`);
    } catch (err) {
      // Not an error: a newer Resolve may write a value type this reader does not know.
      say(SEVERITY.WARNING, `does not read to its end: ${err.message}`);
    }
  } else if (type === 2) {
    const payloadSize = buffer.readUInt32BE(4);
    if (payloadSize !== buffer.length - 8) say(SEVERITY.WARNING, `Type 2 size mismatch: header=${payloadSize}, actual=${buffer.length - 8}`);
    else if (verbose) say(SEVERITY.INFO, `Type 2: ${payloadSize} bytes payload`);
  } else if (buffer[0] === 0x78 && buffer[1] === 0x9c) {
    if (verbose) say(SEVERITY.INFO, 'Zlib compressed');
  } else {
    say(SEVERITY.WARNING, `unknown type: 0x${type.toString(16)}`);
  }
}

/**
 * Validate EffectFiltersBA structure
 */
function validateEffectFiltersBA(buffer, path, result, verbose) {
  if (buffer.length < 9) {
    result.addIssue(SEVERITY.ERROR, 'blob', 'EffectFiltersBA too short (< 9 bytes)', path);
    return;
  }

  const version = buffer.readUInt32BE(0);
  if (version !== 2) {
    result.addIssue(SEVERITY.WARNING, 'blob', `EffectFiltersBA unexpected version: ${version}`, path);
  }

  const payloadSize = buffer.readUInt32BE(4);
  const compressionMarker = buffer[8];
  if (payloadSize !== buffer.length - 8) {
    result.addIssue(SEVERITY.WARNING, 'blob', `EffectFiltersBA size mismatch: header=${payloadSize}, actual=${buffer.length - 8}`, path);
  }

  if (compressionMarker !== 0x80 && compressionMarker !== 0x81) {
    result.addIssue(SEVERITY.WARNING, 'blob',
      `EffectFiltersBA unknown compression marker: 0x${compressionMarker.toString(16)}`, path);
  }

  // Check for ZSTD if compressed
  if (compressionMarker === 0x81) {
    if (buffer.length < 13 ||
        buffer[9] !== 0x28 || buffer[10] !== 0xb5 ||
        buffer[11] !== 0x2f || buffer[12] !== 0xfd) {
      result.addIssue(SEVERITY.WARNING, 'blob', 'EffectFiltersBA marked compressed but no ZSTD magic', path);
    }
  }

  if (verbose) {
    result.addIssue(SEVERITY.INFO, 'blob',
      `EffectFiltersBA: v${version}, ${compressionMarker === 0x81 ? 'compressed' : 'raw'}, ${payloadSize} bytes`, path);
  }
}

/**
 * Validate MediaFrameRate structure
 */
function validateMediaFrameRate(buffer, path, result, verbose) {
  if (buffer.length !== 16) {
    result.addIssue(SEVERITY.ERROR, 'blob', `MediaFrameRate wrong size: ${buffer.length} (expected 16)`, path);
    return;
  }

  const fps = buffer.readDoubleLE(0);
  const reserved = buffer.readDoubleLE(8);

  if (reserved !== 0) {
    result.addIssue(SEVERITY.WARNING, 'blob', `MediaFrameRate reserved bytes non-zero`, path);
  }

  // Check for valid frame rate (within tolerance)
  const isValidFps = VALID_FRAME_RATES.some(valid => Math.abs(fps - valid) < 0.01);
  if (!isValidFps && fps > 0) {
    result.addIssue(SEVERITY.WARNING, 'blob', `MediaFrameRate unusual value: ${fps.toFixed(6)} fps`, path);
  }

  if (!(fps > 0 && fps <= 240)) {
    result.addIssue(SEVERITY.ERROR, 'blob', `MediaFrameRate invalid: ${fps}`, path);
  }

  if (verbose) {
    result.addIssue(SEVERITY.INFO, 'blob', `MediaFrameRate: ${fps.toFixed(6)} fps`, path);
  }
}

/**
 * Validate MediaTimemapBA structure
 */
function validateMediaTimemapBA(buffer, path, result, verbose) {
  // Empty timemap (no retime effects) - valid
  if (buffer.length === 0) {
    if (verbose) {
      result.addIssue(SEVERITY.INFO, 'blob', 'MediaTimemapBA: empty (no retime)', path);
    }
    return;
  }

  // Very short blobs with 0x00 marker indicate no retime - valid
  if (buffer.length < 9) {
    if (buffer[0] === 0x00) {
      if (verbose) {
        result.addIssue(SEVERITY.INFO, 'blob', 'MediaTimemapBA: none/default', path);
      }
      return;
    }
    result.addIssue(SEVERITY.WARNING, 'blob', `MediaTimemapBA unusual size: ${buffer.length} bytes`, path);
    return;
  }

  try {
    const map = decodeTimemap(buffer);
    if (verbose) {
      const what = map.form === 'retimed' ? `retimed, ${map.variable ? 'variable speed' : `speed ${map.speed.toFixed(4)}`}` : 'no retime';
      result.addIssue(SEVERITY.INFO, 'blob', `MediaTimemapBA: ${what}`, path);
    }
  } catch (err) {
    result.addIssue(SEVERITY.WARNING, 'blob', `MediaTimemapBA is not a map this version knows: ${err.message}`, path);
  }
}

/**
 * Validate Body (grade) structure
 */
function validateBody(buffer, path, result, verbose) {
  try {
    checkGradeBody(buffer.toString('hex'));
    if (verbose) result.addIssue(SEVERITY.INFO, 'blob', `Body readable (${buffer.length} bytes)`, path);
  } catch (err) {
    result.addIssue(SEVERITY.ERROR, 'blob', `Body: ${err.message}`, path);
  }
}

/**
 * Validate cross-references
 */
function validateReferences(linkedGroups, groupDbIds, clipMediaRefs, mediaPoolIds, result) {
  // Check LinkedGroup references
  for (const linkedGroup of linkedGroups) {
    if (!groupDbIds.has(linkedGroup)) {
      result.addIssue(SEVERITY.ERROR, 'reference',
        `LinkedGroup references non-existent group`, linkedGroup);
    }
  }

  // Check clip media references (if we have any)
  // Note: This is a simplified check; full validation would need more context
  if (clipMediaRefs.size > 0) {
    let orphanedRefs = 0;
    for (const ref of clipMediaRefs) {
      if (!mediaPoolIds.has(ref)) {
        orphanedRefs++;
      }
    }
    if (orphanedRefs > 0) {
      result.addIssue(SEVERITY.WARNING, 'reference',
        `${orphanedRefs} clip(s) reference missing media pool entries`);
    }
  }

  result.addIssue(SEVERITY.INFO, 'reference',
    `Checked: ${linkedGroups.size} LinkedGroup refs, ${groupDbIds.size} groups, ${mediaPoolIds.size} media pool items`);
}

/**
 * Validate timing values in XML
 */
function validateTiming(parsedXml, result) {
  function checkTiming(obj, path = '') {
    if (!obj || typeof obj !== 'object') return;

    // Check StartFrame/EndFrame
    if (obj['StartFrame'] !== undefined && obj['EndFrame'] !== undefined) {
      const start = parseInt(obj['StartFrame'], 10);
      const end = parseInt(obj['EndFrame'], 10);

      if (isNaN(start) || isNaN(end)) {
        result.addIssue(SEVERITY.ERROR, 'timing', `Invalid frame values at ${path}`);
      } else if (start > end) {
        result.addIssue(SEVERITY.ERROR, 'timing', `StartFrame > EndFrame at ${path}`, { start, end });
      } else if (end - start > 1000000) {
        result.addIssue(SEVERITY.WARNING, 'timing', `Unusually long clip (${end - start} frames) at ${path}`);
      }
    }

    // A timeline item's position: whole frames, with Resolve 21's `|<part of a frame>` tail on audio.
    if (/(^|\.)Sm2Ti\w+(\.\d+)?$/.test(path) && obj['Start'] !== undefined && obj['Duration'] !== undefined) {
      for (const field of ['Start', 'Duration']) {
        if (!/^\d+(\|[0-9a-fA-F]{16})?$/.test(String(obj[field]))) {
          result.addIssue(SEVERITY.ERROR, 'timing', `Invalid ${field} "${obj[field]}" at ${path}`);
        }
      }
    }

    // Recurse
    for (const key of Object.keys(obj)) {
      if (key.startsWith('@_')) continue;
      if (typeof obj[key] === 'object') {
        checkTiming(obj[key], path ? `${path}.${key}` : key);
      }
    }
  }

  for (const [filename, parsed] of Object.entries(parsedXml)) {
    checkTiming(parsed, filename);
  }
}

/**
 * Validate a DRP file and print results
 * @param {string} filePath - Path to DRP file
 * @param {Object} options - Validation options
 */
function validateAndPrint(filePath, options = {}) {
  console.log(`\nValidating: ${filePath}\n`);
  console.log('='.repeat(60));

  const result = validateDRP(filePath, options);
  const summary = result.getSummary();

  // Print summary
  console.log(`\nSUMMARY:`);
  console.log(`  Status: ${result.valid ? '✓ VALID' : '✗ INVALID'}`);
  console.log(`  Files checked: ${summary.stats.filesChecked}`);
  console.log(`  Blobs validated: ${summary.stats.blobsValidated}`);
  console.log(`  Clips found: ${summary.stats.clipsFound}`);
  console.log(`  Groups found: ${summary.stats.groupsFound}`);
  console.log(`  Errors: ${summary.errorCount}`);
  console.log(`  Warnings: ${summary.warningCount}`);

  // Print errors
  if (result.errors.length > 0) {
    console.log(`\nERRORS (${result.errors.length}):`);
    for (const err of result.errors) {
      console.log(`  ✗ [${err.category}] ${err.message}`);
      if (err.details) console.log(`    → ${err.details}`);
    }
  }

  // Print warnings
  if (result.warnings.length > 0) {
    console.log(`\nWARNINGS (${result.warnings.length}):`);
    for (const warn of result.warnings) {
      console.log(`  ⚠ [${warn.category}] ${warn.message}`);
      if (warn.details) console.log(`    → ${warn.details}`);
    }
  }

  // Print info if verbose
  if (options.verbose && result.info.length > 0) {
    console.log(`\nINFO (${result.info.length}):`);
    for (const info of result.info) {
      console.log(`  ℹ [${info.category}] ${info.message}`);
    }
  }

  console.log('\n' + '='.repeat(60));
  console.log(`Validation ${result.valid ? 'PASSED' : 'FAILED'}`);

  return result;
}

// CLI support
if (require.main === module) {
  const args = process.argv.slice(2);

  if (args.length === 0) {
    console.log('Usage: node drp-validator.js <file.drp> [--verbose]');
    process.exit(1);
  }

  const filePath = args[0];
  const verbose = args.includes('--verbose') || args.includes('-v');

  const result = validateAndPrint(filePath, { verbose });
  process.exit(result.valid ? 0 : 1);
}

module.exports = {
  validateDRP,
  validateAndPrint,
  ValidationResult,
  SEVERITY,
};
