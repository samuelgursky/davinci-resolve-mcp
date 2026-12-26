/** Native Limiter inserts observed in Resolve Studio 21.2.2.9 on Windows.
 * Never treat an arbitrary occurrence of "Limiter" (e.g. an AutoMix
 * template) as a live insert. Work only on an exported mixer in memory.
 */
const { inspectBuses, mixerLayout } = require('./mixer-layout');
const { recordRuns } = require('./bus-records');

function check(ok) {
  if (!ok) throw new Error('Unsupported Fairlight limiter layout. Leave the original mix unchanged.');
}

const params = ['INPUT_GAIN', 'THRESHOLD', 'RELEASE', 'SOFT'];
const targets = new Map([[0, 'track'], [7, 'bus']]);

function readInserts(model) {
  const { sections, table } = mixerLayout(model);
  const { buses } = inspectBuses(model);
  check(buses.length === 1 && buses[0].channels === 2);
  const context = sections.get('EffectContext');
  const presets = sections.get('EffectPresets');
  check(context.version === 1 && context.end - context.start >= 44);
  const contextCount = model.readUInt32LE(context.start);
  for (let i = 0; i < 5; i++) {
    check(model.readUInt32LE(context.start + 4 + 8 * i) === 27 + i &&
      model.readUInt32LE(context.start + 8 + 8 * i) === 0);
  }
  const runs = recordRuns(model, 1, table);
  // The named sections can be intact even if the mixer's trailing
  // property data is incomplete. Check the end of this layout too.
  const tail = runs.at(-1);
  check(tail?.length === 3 && tail.every((r, i) => r.count === 100 && r.id === [1112, 1324, 1326][i]) &&
    tail[2].end === model.length - 8 && model.readBigUInt64LE(tail[2].end) === 2n);
  if (!presets) {
    // A preset transfer can archive a dry timeline with the sixth
    // context already registered, but with no parameter assignments.
    const size = context.end - context.start;
    check((contextCount === 5 && size === 44) ||
      (contextCount === 6 && size === 52 && model.readUInt32LE(context.start + 44) === 32 &&
        model.readUInt32LE(context.start + 48) === 0));
    checkPlacement(model, runs, []);
    return [];
  }
  check(presets?.version === 2 && contextCount === 6 && context.end - context.start === 76);
  check(model.readUInt32LE(context.start + 44) === 32 && model.readUInt32LE(context.start + 48) === 6);
  // The observed context assigns six consecutive controls to this insert.
  for (let i = 0; i < 6; i++) check(model.readUInt32LE(context.start + 52 + i * 4) === 1412 + i);
  const { start, end } = presets;
  check(end - start >= 8 && model.readUInt32LE(start) === 5);
  const count = model.readUInt32LE(start + 4);
  check(count === 1 || count === 2);

  let at = start + 8;
  const inserts = [];
  for (let i = 0; i < count; i++) {
    check(at + 8 <= end);
    const target = targets.get(model.readUInt32LE(at));
    const size = model.readUInt32LE(at + 4);
    // Both placement flags are set in a dual-insert mix, so the flags alone
    // cannot distinguish swapped labels. Accept the observed order only.
    check(target && (count === 1 || target === (i === 0 ? 'track' : 'bus')));
    // The header through the name takes 424 bytes. The size word covers
    // the parameter state after that header. Two observed sizes differ
    // in their trailing data, which is copied verbatim.
    const next = at + 424 + size;
    check(size === (i === 0 ? 484 : 480) && next <= end);
    const name = (offset, width) => model.toString('latin1', at + offset, at + offset + width).replace(/\0+$/, '');
    check(model.readUInt32LE(at + 8) === 2 && name(12, 256) === 'bmd:Limiter:1112362098');
    check(name(384, 40) === 'Limiter' && model.readUInt32LE(at + 424) === 3 &&
      model.readUInt32LE(at + 428) === params.length);
    const flags = model.readUInt32LE(at + 284);
    check(flags === 0 || flags === 2);
    let offset;
    for (const [j, key] of params.entries()) {
      const field = 496 + j * 68;
      check(name(field, 64) === 'BMDLimiter::' + key);
      const value = model.readFloatLE(at + field + 64);
      check(value >= 0 && value <= 1);
      if (key === 'THRESHOLD') offset = at + field + 64;
    }
    // The UI labels this parameter Ceiling. 0, -6 and -12 dBTP stored
    // 1, .75 and .5 respectively, and -1 stored the float32 nearest 23/24.
    const stored = model.readFloatLE(offset);
    const ceilingDbtp = Math.round((stored - 1) * 240) / 10;
    check(Math.abs(stored - (1 + ceilingDbtp / 24)) < 1e-6);
    inserts.push({ target, bypassed: flags === 2, ceilingDbtp, offset });
    at = next;
  }
  check(at === end);
  checkPlacement(model, runs, inserts);
  return inserts;
}

function checkPlacement(model, runs, inserts) {
  // Independent placement evidence on the one-track stereo layout.
  // A track insert sets property 0x1d on both channels. A bus insert
  // sets it on the bus only. Reject a stale preset or a mismatched owner.
  // A VCA or folder can also have a strip. An assigned ID must have
  // exactly one owner in the model. 0xffffffff means unassigned.
  const owners = new Map();
  for (const run of runs) {
    for (const r of run) {
      if (r.id !== 0x458) continue;
      for (let i = 0; i < r.count; i++) {
        const id = model.readUInt32LE(r.dataStart + 4 * i);
        if (id !== 0xffffffff) owners.set(id, (owners.get(id) || 0) + 1);
      }
    }
  }
  for (const [target, length, channels] of [['track', 494, 2], ['bus', 313, 1]]) {
    const matches = runs.filter((r) => r.length === length && r[0].count === channels);
    check(matches.length === 1);
    const props = matches[0].filter((r) => r.id === 0x1d && r.count === channels);
    const strips = matches[0].filter((r) => r.id === 0x458);
    check(props.length === 1 && strips.length === 1 && strips[0].count === channels);
    // One active strip per stereo track or bus. Ignore unassigned slots.
    const active = Array.from({ length: channels }, (_, i) => model.readUInt32LE(strips[0].dataStart + 4 * i))
      .filter((id) => id !== 0xffffffff);
    check(active.length === 1 && owners.get(active[0]) === 1);
    const expected = inserts.some((x) => x.target === target) ? 1 : 0;
    for (let i = 0; i < channels; i++) check(model.readUInt32LE(props[0].dataStart + i * 4) === expected);
  }
}

function inspectLimiters(model) {
  return readInserts(model).map(({ target, bypassed, ceilingDbtp }) => ({ target, bypassed, ceilingDbtp }));
}

function setCeiling(model, target, expectedCeilingDbtp, ceilingDbtp) {
  const entry = readInserts(model).find((x) => x.target === target);
  if (!entry) throw new Error('No native Limiter on the requested target.');
  if (entry.bypassed) throw new Error('The requested Limiter is bypassed.');
  if (entry.ceilingDbtp !== expectedCeilingDbtp) throw new Error('Ceiling changed. Inspect this export again.');
  if (ceilingDbtp < -24 || ceilingDbtp > 0 || typeof ceilingDbtp !== 'number' || !Number.isInteger(ceilingDbtp * 10)) {
    throw new Error('Use a ceiling from -24 to 0 dBTP in steps of 0.1.');
  }
  if (ceilingDbtp === entry.ceilingDbtp) throw new Error('The ceiling is already set to this value.');
  const copy = Buffer.from(model);
  copy.writeFloatLE(1 + ceilingDbtp / 24, entry.offset);
  check(readInserts(copy).find((x) => x.target === target)?.ceilingDbtp === ceilingDbtp);
  return copy;
}

module.exports = { inspectLimiters, setCeiling };
