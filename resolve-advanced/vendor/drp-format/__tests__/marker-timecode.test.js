const test = require('node:test');
const assert = require('node:assert/strict');
const { createMarker, timecodeToFrame, frameToTimecode } = require('../marker-encoder');

test('marker timecode counts on the nominal rate', () => {
  for (const [fps, label, frame] of [
    [23.976, '01:00:00:00', 86400],
    [24, '01:00:00:05', 86405],
    [25, '01:00:00:00', 90000],
    [29.97, '01:00:00:00', 108000],
    [59.94, '00:01:00:30', 3630],
  ]) {
    assert.equal(timecodeToFrame(label, fps), frame, `${label} @ ${fps}`);
    assert.equal(frameToTimecode(frame, fps), label, `${frame} @ ${fps}`);
  }
  assert.equal(timecodeToFrame('01:00:00;00', 29.97), 107892);
});

test('every frame of two minutes comes back', () => {
  for (const fps of [23.976, 24, 29.97]) {
    for (let frame = 0; frame < 3600; frame += 1) assert.equal(timecodeToFrame(frameToTimecode(frame, fps), fps), frame);
  }
});

test('a marker placed by timecode uses the same count', () => {
  assert.equal(createMarker({ position: '00:10:00:00' }).frame, 14400);
  assert.equal(createMarker({ position: 250 }).frame, 250);
  assert.throws(() => createMarker({ position: '10:00' }), /HH:MM:SS:FF/);
});
