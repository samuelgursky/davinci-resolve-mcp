/**
 * The custom curve writer stores what Resolve stores: marker, then knot, handle, handle, knot per segment.
 *
 * Why this exists: before 2026-12 the writer stored the caller's points one after another. Resolve's Color page
 * asserts splinePoints == 3·ctrlPoints − 2 when it draws a curve and aborts otherwise, so most of those curves
 * made a project that would not open on the Color page, while every rendered frame still looked right.
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const { generateDRX, curveKnots, curveBezierPath, encodeCurveSpline } = require('../drx-generator');
const { parseDRXContent } = require('../drx-parser');
const { extractCustomCurves, _internals } = require('../extract-custom-curves');

/** Stored entries of an encoded spline, marker included, as [x, y] code values. */
function entriesOf(buf) {
  const outer = _internals.readAllFields(buf).find((f) => f.fieldNum === 8);
  return _internals.readAllFields(outer.value).map((f) => {
    if (f.value.length === 0) return [0, 0];
    const p = _internals.decodePoint(f.value);
    return [p.x, p.y];
  });
}
/** The count Resolve asserts, in stored terms: entries % 3 == 2 and at least 5. */
const resolveAccepts = (entries) => entries.length >= 5 && entries.length % 3 === 2;

/** What the writer stored before the fix: marker, separator, the points, end. */
function oldLayoutCount(n) { return n + 3; }

test('every point count from 1 to 40 gives a list Resolve accepts; the old layout did not', () => {
  let oldBad = 0;
  for (let n = 1; n <= 40; n++) {
    const pts = Array.from({ length: n }, (_, i) => ({ x: (i + 1) / (n + 1), y: Math.pow((i + 1) / (n + 1), 0.8) }));
    const e = entriesOf(encodeCurveSpline(pts));
    assert.ok(resolveAccepts(e), `${n} points gave ${e.length} entries`);
    assert.equal(e.length, 3 * (n + 2) - 2 + 1);
    assert.deepEqual(e[0], [-1024, -1024]);
    // CONTROL: the rule can say no. The old layout failed it for two counts in every three.
    if (!(oldLayoutCount(n) >= 5 && oldLayoutCount(n) % 3 === 2)) oldBad++;
  }
  assert.equal(oldBad, 27);
});

test('the untouched curve is stored exactly as Resolve stores it', () => {
  assert.deepEqual(entriesOf(encodeCurveSpline([])), [[-1024, -1024], [0, 0], [0, 0], [1023, 1023], [1023, 1023]]);
});

test('a curve Resolve saved is reproduced from its knots alone, every handle within 0.001 of a code value', async () => {
  // custom-curve-y.drx: captured from Resolve with one knot added to the Y curve and dragged up.
  const content = fs.readFileSync(path.join(__dirname, '..', '..', '..', 'test', 'fixtures', 'custom-curve-y.drx'), 'utf8');
  const parsed = await parseDRXContent(content);
  let saved = null;
  for (const node of parsed.nodes) for (const c of node.correctors) {
    const p = (c.parameters || []).find((q) => q.id === _internals.SPLINE_IDS.y);
    if (p && !saved) saved = p.value;
  }
  assert.ok(saved, 'the fixture has a Y curve');
  const inner = saved.F8._fields.filter((f) => f.fieldNum === 1).map((f) => {
    const empty = Buffer.isBuffer(f.value) ? f.value.length === 0 : !f.value || !f.value._fields || !f.value._fields.length;
    if (empty) return [0, 0];
    const p = _internals.decodePoint(f.value);
    return [p.x, p.y];
  });
  assert.equal(inner.length, 8, 'marker + 7 path points (3 knots)');
  assert.ok(resolveAccepts(inner));
  const middle = { x: inner[4][0] / 1023, y: inner[4][1] / 1023 };
  const ours = entriesOf(encodeCurveSpline([middle]));
  assert.equal(ours.length, inner.length);
  for (let i = 0; i < inner.length; i++) {
    assert.ok(Math.abs(ours[i][0] - inner[i][0]) < 0.001 && Math.abs(ours[i][1] - inner[i][1]) < 0.001, `entry ${i}: ours ${ours[i]} saved ${inner[i]}`);
  }
  // CONTROL: the comparison can fail. A plain neighbour-to-neighbour tangent misses the saved handles.
  const k = curveKnots([middle]).map((p) => ({ x: p.x * 1023, y: p.y * 1023 }));
  const third = Math.hypot(k[1].x - k[0].x, k[1].y - k[0].y) / 3;
  const plain = Math.atan2(k[2].y - k[0].y, k[2].x - k[0].x);
  assert.ok(Math.abs(k[1].x - Math.cos(plain) * third - inner[3][0]) > 0.1);
  // and the reader gives back that one knot
  const back = extractCustomCurves([{ id: _internals.SPLINE_IDS.y, value: saved }]);
  assert.equal(back.y.length, 1);
  assert.ok(Math.abs(back.y[0].x - middle.x) < 1e-6 && Math.abs(back.y[0].y - middle.y) < 1e-6);
});

test('the path passes through every knot, handles sit a third of the segment away, x never runs backwards for an even ramp', () => {
  const knots = curveKnots([{ x: 0.25, y: 0.15 }, { x: 0.5, y: 0.5 }, { x: 0.75, y: 0.85 }]);
  const p = curveBezierPath(knots);
  assert.equal(p.length, 3 * knots.length - 2);
  knots.forEach((k, i) => assert.deepEqual(p[i * 3], k));
  for (let i = 0; i < knots.length - 1; i++) {
    const third = Math.hypot(knots[i + 1].x - knots[i].x, knots[i + 1].y - knots[i].y) / 3;
    assert.ok(Math.abs(Math.hypot(p[i * 3 + 1].x - knots[i].x, p[i * 3 + 1].y - knots[i].y) - third) < 1e-12);
    assert.ok(Math.abs(Math.hypot(p[i * 3 + 2].x - knots[i + 1].x, p[i * 3 + 2].y - knots[i + 1].y) - third) < 1e-12);
  }
  for (let i = 1; i < p.length; i++) assert.ok(p[i].x >= p[i - 1].x - 1e-12, `x runs backwards at ${i}`);
});

test('ends: (0,0) and (1,1) are added unless the caller moves them; one x cannot have two values', () => {
  assert.deepEqual(curveKnots([{ x: 0.5, y: 0.6 }]), [{ x: 0, y: 0 }, { x: 0.5, y: 0.6 }, { x: 1, y: 1 }]);
  assert.deepEqual(curveKnots([{ x: 1, y: 0.9 }, { x: 0, y: 0.02 }]), [{ x: 0, y: 0.02 }, { x: 1, y: 0.9 }]);
  assert.deepEqual(curveKnots([{ x: 0, y: 0 }, { x: 0, y: 0 }, { x: 0.5, y: 0.5 }]).length, 3, 'an exact repeat is one point');
  assert.throws(() => curveKnots([{ x: 0.5, y: 0.4 }, { x: 0.5, y: 0.6 }]), /two points at x/);
  assert.throws(() => curveKnots([{ x: NaN, y: 0.4 }]), /finite/);
});

test('a generated grade round-trips: a lowered ceiling and repeated start points come back as the knots given', async () => {
  // The shape that broke a project: a dense list starting with (0,0) twice and ending below (1,1).
  const given = [{ x: 0, y: 0 }, { x: 0, y: 0 }, { x: 0.1, y: 0.1 }, { x: 0.3, y: 0.31 }, { x: 0.55, y: 0.54 }, { x: 0.8, y: 0.7 }, { x: 1, y: 0.92 }];
  const xml = await generateDRX({ customCurves: { y: given } }, { label: 'ceiling' });
  const parsed = await parseDRXContent(xml);
  let curves = null;
  let stored = null;
  for (const node of parsed.nodes) for (const c of node.correctors) {
    const got = extractCustomCurves(c.parameters);
    if (got && !curves) {
      curves = got;
      stored = c.parameters.find((q) => q.id === _internals.SPLINE_IDS.y).value.F8._fields.filter((f) => f.fieldNum === 1).length;
    }
  }
  assert.ok(curves);
  assert.ok(stored >= 5 && stored % 3 === 2, `stored ${stored} entries`);
  const want = [{ x: 0.1, y: 0.1 }, { x: 0.3, y: 0.31 }, { x: 0.55, y: 0.54 }, { x: 0.8, y: 0.7 }, { x: 1, y: 0.92 }];
  assert.equal(curves.y.length, want.length);
  curves.y.forEach((p, i) => assert.ok(Math.abs(p.x - want[i].x) < 0.002 && Math.abs(p.y - want[i].y) < 0.002, `knot ${i}: ${JSON.stringify(p)}`));
  assert.deepEqual(curves.r, []);
});

test('a list in the old layout is read as the points it was given, and flagged as not Resolve-shaped', () => {
  // marker, separator, three points, end: 6 entries, which Resolve would abort on.
  const old = [{ x: -1024, y: -1024 }, { x: 0, y: 0 }, { x: 100, y: 120 }, { x: 500, y: 520 }, { x: 900, y: 880 }, { x: 1023, y: 1023 }];
  const k = _internals.knotsOf(_internals.storedPath(old));
  assert.equal(k.malformed, true);
  assert.deepEqual(k.knots.map((p) => p.x), [100, 500, 900, 1023]);
  // CONTROL: a Resolve-shaped list is not flagged.
  assert.equal(_internals.knotsOf(_internals.storedPath([{ x: -1024, y: -1024 }, { x: 0, y: 0 }, { x: 0, y: 0 }, { x: 1023, y: 1023 }, { x: 1023, y: 1023 }])).malformed, false);
});
