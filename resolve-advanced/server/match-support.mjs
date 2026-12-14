/** What every matcher has to settle before it does its sums: which clips can be used, and which one leads. */

const CHANNELS = ['r', 'g', 'b'];

/**
 * A gain multiplies, so it can do nothing for a channel that holds no signal. Why these levels
 * (0..255) cannot be matched, or null when they can.
 */
export function noSignal(rgb) {
  const dead = CHANNELS.filter((k) => !(rgb[k] >= 1));
  if (!dead.length) return null;
  return dead.length === 3 ? 'the frame is black, so there is nothing to match' : `the ${dead.join(' and ')} channel is black, so no gain can match it`;
}

/**
 * The clip the others follow: the one asked for, else the first usable one. A clip that was asked
 * for and cannot lead is never replaced by another.
 * @returns {{hero?:object, refused?:string}}
 */
export function pickHero(clips, usable, heroId, skipped = []) {
  if (heroId == null) return { hero: usable[0] };
  const same = (c) => String(c.id) === String(heroId);
  const hero = usable.find(same);
  if (hero) return { hero };
  if (!clips.some(same)) return { refused: `heroId ${heroId} is not here` };
  const why = skipped.find(same);
  return { refused: `heroId ${heroId} cannot lead: ${why ? why.reason : 'it could not be measured'}` };
}
