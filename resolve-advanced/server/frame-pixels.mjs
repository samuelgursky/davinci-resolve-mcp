/**
 * The one way a measure reads a frame: 8-bit, three channels, whatever the PNG holds (grey, grey
 * with alpha, 16-bit, palette). Walking raw bytes in threes is only right after that.
 */
import { createRequire } from 'node:module';
import { optionalDepMessage } from './capabilities.mjs';

const require = createRequire(import.meta.url);

function loadSharp(feature) {
  try {
    return require('sharp');
  } catch {
    throw new Error(optionalDepMessage('sharp', feature));
  }
}

/**
 * @param {string} pngPath
 * @param {{feature:string, maxSide?:number|null, rect?:{x?:number,y?:number,w?:number,h?:number}}} opts
 *   maxSide null reads every pixel; rect is in fractions of the frame.
 * @returns {Promise<{data:Buffer, ch:3, width:number, height:number, count:number}|null>}
 *   null when the frame cannot be read or the rect lies outside it.
 */
export async function readFramePixels(pngPath, { feature, maxSide = 480, rect } = {}) {
  const sharp = loadSharp(feature);
  try {
    let img = sharp(pngPath);
    const { width: W, height: H, hasAlpha } = await img.metadata();
    if (hasAlpha) {
      // A resize fades colour by its alpha and rounds on the way back, so the alpha goes first.
      const { data, info } = await img.removeAlpha().toColourspace('srgb').raw({ depth: 'uchar' }).toBuffer({ resolveWithObject: true });
      img = sharp(data, { raw: { width: info.width, height: info.height, channels: info.channels } });
    }
    if (rect) {
      const left = Math.max(0, Math.round((rect.x ?? 0) * W));
      const top = Math.max(0, Math.round((rect.y ?? 0) * H));
      if (left >= W || top >= H) return null;
      const width = Math.max(1, Math.min(W - left, Math.round((rect.w ?? 1) * W)));
      const height = Math.max(1, Math.min(H - top, Math.round((rect.h ?? 1) * H)));
      img = img.extract({ left, top, width, height });
    }
    if (maxSide) img = img.resize(maxSide, maxSide, { fit: 'inside', kernel: 'nearest', withoutEnlargement: true });
    const { data, info } = await img.removeAlpha().toColourspace('srgb').raw({ depth: 'uchar' }).toBuffer({ resolveWithObject: true });
    if (info.channels !== 3 || !data.length) return null;
    return { data, ch: 3, width: info.width, height: info.height, count: info.width * info.height };
  } catch {
    return null;
  }
}

/** Mean of each channel, 0..255. */
export function meanRGB({ data, count }) {
  let r = 0,
    g = 0,
    b = 0;
  for (let i = 0; i < data.length; i += 3) {
    r += data[i];
    g += data[i + 1];
    b += data[i + 2];
  }
  return { r: r / count, g: g / count, b: b / count };
}
