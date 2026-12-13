/**
 * Units of the decoded grade parameters.
 *
 * A .drx holds STORED values; Resolve's Color page shows PANEL values. The parser hands out
 * stored values only, for every parameter, so anything that reads a parsed grade converts here
 * and nowhere else. The factors are the panel-verified ones in CALIBRATION-STATUS.md; the encoder
 * (drx-generator.js) writes the other direction, and test/grade-units.test.mjs holds the two
 * together parameter by parameter.
 *
 * Keys are the names the parser gives a parameter ("lift.r", "saturation.primary") or the part
 * before the first dot when every channel shares a unit.
 *
 * neutral = the stored value Resolve uses when the parameter is absent from the file. It is left
 * undefined where no measurement in this repository establishes it: "unknown" must not read as 0.
 */

const scale = (factor, neutral) => ({ toStored: (ui) => ui * factor, toPanel: (v) => v / factor, neutral });
const affine = (factor, base, neutral) => ({ toStored: (ui) => ui * factor + base, toPanel: (v) => (v - base) / factor, neutral });
const same = (neutral) => scale(1, neutral);

const centred = affine(1 / 50, -1, 0); // 0-100 slider around 50
const percent = scale(1 / 100);
const windowSoftness = scale(16);
const framePixels = affine(4096 / 50, -4096); // 0-100 around 50, +/-4096 px

const UNITS = {
  // Primaries
  lift: scale(2, 0),
  gamma: scale(4, 0),
  gain: same(1),
  offset: scale(0.04, 0), // panel delta from 25
  saturation: scale(1 / 50, 1),
  contrast: same(1),
  pivot: same(0.435),
  hueRotate: centred,
  temperature: same(0),
  tint: same(0),
  midtoneDetail: same(0),
  colorBoost: same(0),
  highlights: same(0),
  shadows: same(0),
  lumMixSlider: scale(1 / 100, 1),
  hdrBlackOffset: same(0),
  highRange: affine(-1, 1, 0.45), // Resolve stores 1 - panel
  lowRange: same(0.333),
  softClipHigh: same(1),
  softClipLow: same(0),
  softClipHighSoft: scale(1 / 50, 0),
  softClipLowSoft: scale(1 / 50, 0),
  logShadow: same(0),
  logMidtone: same(0),
  logHighlight: same(0),
  'colorSlice.density': same(0),
  'colorSlice.densityDepth': same(0),
  'colorSlice.sat': same(1),
  'colorSlice.satBalance': same(0),
  'colorSlice.satDepth': same(0),
  'colorSlice.hue': scale(-1, 0), // stored negated
  // Palettes
  'key.inputGain': same(1),
  'key.inputOffset': same(0),
  'key.outputGain': same(1),
  'key.outputOffset': same(0),
  matteFinesse: percent,
  'motionEffects.spatialLuma': same(0),
  'motionEffects.spatialChroma': same(0),
  'motionEffects.spatialBlend': same(0),
  'motionEffects.temporalLuma': same(0),
  'motionEffects.temporalChroma': same(0),
  'motionEffects.temporalBlend': same(0),
  'motionEffects.temporalMotion': affine(0.28, 2),
  'motionEffects.motionBlur': scale(0.0099, 0),
  // Windows
  'window.rotate': scale(-1 / 180),
  'window.size': affine(0.08, -3),
  'window.aspect': affine(-1 / 50, 1),
  'window.pan': framePixels,
  'window.tilt': framePixels,
  'window.opacity': percent,
  'window.softRef': windowSoftness,
  'window.soft1': windowSoftness,
  'window.soft2': windowSoftness,
  'window.soft3': windowSoftness,
  'window.soft4': windowSoftness,
  'gradientWindow.rotation': scale(-1 / 180),
  'gradientWindow.handle1Pos': framePixels,
  'gradientWindow.handle2Pos': framePixels,
  'gradientWindow.softness': scale(100),
  'gradientWindow.opacity': percent,
};

for (const ch of ['R', 'G', 'B']) {
  UNITS[`blur.radius${ch}`] = affine(2, -1, 0);
  UNITS[`blur.hvRatio${ch}`] = affine(2, -1, 0);
  UNITS[`blur.scaling${ch}`] = same(0.25);
  for (const q of ['Low', 'High', 'LowSoft', 'HighSoft']) UNITS[`qualifier.rgb${ch}${q}`] = percent;
}
for (const q of [
  'hueCenter', 'hueWidth', 'hueSymmetry', 'hueSoft', 'hueWidthDup', 'hueSoftDup',
  'satLow', 'satHigh', 'satLowSoft', 'satHighSoft', 'lumLow', 'lumHigh', 'lumLowSoft', 'lumHighSoft',
]) UNITS[`qualifier.${q}`] = percent;
for (const a of 'rgb') for (const b of 'rgb') UNITS[`rgbMixer.${a}${b}`] = same(a === b ? 1 : 0);
for (const zone of ['black', 'dark', 'shadow', 'light', 'highlight', 'specular', 'global']) {
  UNITS[`hdrZone.${zone}.exposure`] = same(0);
  UNITS[`hdrZone.${zone}.saturation`] = same(1);
  UNITS[`hdrZone.${zone}.colorBalanceX`] = same(0);
  UNITS[`hdrZone.${zone}.colorBalanceY`] = same(0);
}

const own = (key) => (Object.prototype.hasOwnProperty.call(UNITS, key) ? UNITS[key] : null);

/** Unit record for a decoded parameter name, or null when its unit is not established. */
function unitFor(name) {
  const key = String(name);
  return own(key) || own(key.split('.')[0]);
}

/** Stored value -> Resolve panel value, or undefined when the unit is not established. */
function toPanel(name, stored) {
  const unit = unitFor(name);
  return unit && typeof stored === 'number' ? unit.toPanel(stored) : undefined;
}

/** Resolve panel value -> stored value, or undefined when the unit is not established. */
function toStored(name, panel) {
  const unit = unitFor(name);
  return unit && typeof panel === 'number' ? unit.toStored(panel) : undefined;
}

/** Stored value an absent parameter has, or undefined when that is not established. */
function neutralStored(name) {
  return unitFor(name)?.neutral;
}

/**
 * Stored offset units per 1.0 of normalized output code value, which is what an ASC CDL offset
 * counts. Render-measured on Resolve 19.1.3: stored 1.0 moves the picture by 0.2.
 */
const OFFSET_STORED_PER_NORM = 5;

module.exports = { unitFor, toPanel, toStored, neutralStored, OFFSET_STORED_PER_NORM };
