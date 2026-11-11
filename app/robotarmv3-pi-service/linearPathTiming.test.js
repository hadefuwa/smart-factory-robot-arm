'use strict';
// LOCAL (SF2): offline tests for the linear-path timing maths and the one-packet servo write.
// Run: node linearPathTiming.test.js   (no arm, no serial port needed)
const assert = require('assert');
const T = require('./linearPathTiming');
const { ServoController } = require('./robotArmST3215');

let passed = 0;
function test(name, fn) { fn(); passed++; console.log('ok  - ' + name); }

// ---- planWaypointTiming ------------------------------------------------------------------
test('steps that already fit keep the nominal interval', () => {
    const start = [0, 0, 0, 0, 0, 0];
    const steps = [[1, 0, 0, 0, 0, 0], [2, 0, 0, 0, 0, 0], [3, 0, 0, 0, 0, 0]];   // 1 deg per 33 ms = 30 deg/s
    const p = T.planWaypointTiming(start, steps, 33, { maxJointDegPerSec: 110 });
    assert.deepStrictEqual(p.dtMs, [33, 33, 33]);
    assert.strictEqual(p.slowedSteps, 0);
});

test('only the step with a big joint jump is stretched', () => {
    const start = [0, 0, 0, 0, 0, 0];
    const steps = [[1, 0, 0, 0, 0, 0], [1, 0, 22, 0, 0, 0], [2, 0, 22, 0, 0, 0]];  // J3 jumps 22 deg in one step
    const p = T.planWaypointTiming(start, steps, 33, { maxJointDegPerSec: 110 });
    assert.strictEqual(p.dtMs[0], 33);
    assert.strictEqual(p.dtMs[1], 200);                 // ceil(22 / 110 * 1000)
    assert.strictEqual(p.dtMs[2], 33);
    assert.strictEqual(p.slowedSteps, 1);
    assert.ok(p.peakJointDegPerSec <= 110.01, 'no step may exceed the cap, got ' + p.peakJointDegPerSec);
    assert.strictEqual(p.totalMs, 33 + 200 + 33);
});

test('no step exceeds the cap on a hard path (replay-style numbers)', () => {
    const start = [-4.5, -49.0, 53.8, 0, -2.0, -0.8];
    const steps = [];
    for (let i = 1; i <= 9; i++) steps.push([start[0], start[1] - 4.5 * i, start[2] - 2.1 * i, 0, start[4] + 6.3 * i, start[5]]);
    const p = T.planWaypointTiming(start, steps, 33, { maxJointDegPerSec: 110 });
    assert.ok(p.peakJointDegPerSec <= 110.01);
    assert.ok(p.totalMs > 9 * 33, 'the path must have been slowed');
});

// ---- jointSpeedStepsPerSec ---------------------------------------------------------------
test('speed follows the REAL distance over the real time, not a one-step distance', () => {
    // A waypoint delivered 4 steps late (132 ms) that is 4 degrees ahead needs ~4x the speed of a 1 degree step.
    const oneStep  = T.jointSpeedStepsPerSec(1, 33, 1.25);
    const fourAway = T.jointSpeedStepsPerSec(4, 33, 1.25);
    assert.ok(Math.abs(fourAway / oneStep - 4) < 0.1);
    // ...and the same 4 degrees given 4x the time needs the same speed as the one-step case.
    assert.ok(Math.abs(T.jointSpeedStepsPerSec(4, 132, 1.25) - oneStep) <= 1);
});

test('speed is clamped to the servo range', () => {
    assert.strictEqual(T.jointSpeedStepsPerSec(0, 33, 1.25), 50);
    assert.strictEqual(T.jointSpeedStepsPerSec(80, 20, 1.25), 3400);
});

// ---- settleSpeeds ------------------------------------------------------------------------
test('settle brings every joint home together', () => {
    const remaining = [0.4, 41, 19, 0, 52, 1];                    // the J2 / J3 / J5 pattern recorded on the arm
    const { seconds, speeds } = T.settleSpeeds(remaining, { settleDegPerSec: 60 });
    assert.ok(seconds >= 0.3 && seconds <= 4.0);
    for (let j = 0; j < remaining.length; j++) {
        if (remaining[j] < 5) continue;                             // tiny ones sit on the 50 steps/s floor
        const t = (remaining[j] * T.STEPS_PER_DEG) / speeds[j];
        assert.ok(Math.abs(t - seconds) < 0.05 * seconds + 0.02, `joint ${j} would take ${t.toFixed(2)} s, expected ${seconds.toFixed(2)} s`);
    }
    // the furthest joint (J5, 52 deg) gets the highest speed, never the crawl of the old code
    assert.strictEqual(Math.max(...speeds), speeds[4]);
    assert.ok(speeds[4] > 600, 'J5 should be finishing at about 60 deg/s, got ' + speeds[4]);
});

// ---- the one-packet servo write ----------------------------------------------------------
test('moveToAngle writes position, time and speed in ONE packet (registers 42-47)', async () => {
    const calls = [];
    const servo = Object.create(ServoController.prototype);
    servo.servoId = 5; servo.currentSpeed = 1500; servo.zeroTrimSteps = 0;
    servo.writeData = async (address, data) => { calls.push({ address, data }); return true; };
    servo.logServoCommandError = () => {};
    await servo.moveToAngle(30, 300);
    assert.strictEqual(calls.length, 1, 'exactly one bus write (was: a speed write, a 15 ms pause, then a position write)');
    assert.strictEqual(calls[0].address, 42);
    assert.strictEqual(calls[0].data.length, 6);
    const pos = calls[0].data[0] | (calls[0].data[1] << 8);
    assert.strictEqual(pos, servo.angleToSteps(30));
    assert.deepStrictEqual(calls[0].data.slice(2, 4), [0, 0]);              // goal time 0 = use speed
    assert.strictEqual(calls[0].data[4] | (calls[0].data[5] << 8), 300);    // goal speed
    assert.strictEqual(servo.currentSpeed, 300);
});

test('a failed write is an error for the speed too, and the speed is NOT recorded as applied', async () => {
    const servo = Object.create(ServoController.prototype);
    servo.servoId = 3; servo.currentSpeed = 1500; servo.zeroTrimSteps = 0;
    servo.writeData = async () => { throw new Error('Write timeout'); };
    servo.logServoCommandError = () => {};
    await assert.rejects(() => servo.moveToAngle(10, 400), /Write timeout/);
    assert.strictEqual(servo.currentSpeed, 1500, 'currentSpeed must not claim a speed the servo never acknowledged');
});

test('speed is clamped and rounded before it is written', async () => {
    const calls = [];
    const servo = Object.create(ServoController.prototype);
    servo.servoId = 1; servo.currentSpeed = 100; servo.zeroTrimSteps = 0;
    servo.writeData = async (a, d) => { calls.push(d); return true; };
    servo.logServoCommandError = () => {};
    await servo.moveToAngle(0, 99999);
    assert.strictEqual(calls[0][4] | (calls[0][5] << 8), 3400);
    await servo.moveToAngle(0, 123.6);
    assert.strictEqual(calls[1][4] | (calls[1][5] << 8), 124);
});

// async tests are queued by test(); wait for them, then report
process.on('beforeExit', () => { console.log(`\n${passed} tests passed`); });
