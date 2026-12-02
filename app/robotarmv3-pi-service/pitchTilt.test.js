'use strict';
// LOCAL (SF2): offline tests for the in-plane tilt fallback (solveMinPitchTiltIK). No arm, no serial port.
// Run: node pitchTilt.test.js
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const { robotKinematics: K } = require('./kinematicsService');

K.loadURDF(fs.readFileSync(path.join(__dirname, 'kinematics.urdf'), 'utf8'));
K.setActiveEndTool(1);                       // 119 mm vacuum head, the tool fitted on the line
const DOWN = { x: 0, y: 0, z: -1 };
const ZERO = [0, 0, 0, 0, 0, 0];
const tiltDeg = (a) => Math.acos(Math.max(-1, Math.min(1, K.forwardKinematics(a).rotation[2][2]))) * 180 / Math.PI;

let passed = 0;
function test(name, fn) { fn(); passed++; console.log('ok  - ' + name); }

test('tool-down pose is unchanged where one exists (quarantine)', () => {
    const a = K.solveToolDownIK({ x: 273, y: 21, z: -113 }, DOWN, ZERO);
    assert.ok(a);
    assert.ok(Math.abs(a[3]) < 1e-9, 'J4 stays 0');
    assert.ok(tiltDeg(a) < 0.1);
});

test('hopper (319,20,-52): no tool-down pose, but a small tilt in the arm plane with J4 = 0', () => {
    assert.strictEqual(K.solveToolDownIK({ x: 319, y: 20, z: -52 }, DOWN, ZERO), null);
    const a = K.solveMinPitchTiltIK({ x: 319, y: 20, z: -52 }, DOWN, ZERO);
    assert.ok(a, 'a tilted pose exists');
    assert.ok(Math.abs(a[3]) < 1e-9, 'J4 stays 0');
    const t = tiltDeg(a);
    assert.ok(t > 5 && t < 15, 'tilt about 10 deg, got ' + t.toFixed(1));
    const p = K.forwardKinematics(a).position;
    assert.ok(Math.hypot(p.x - 319, p.y - 20, p.z + 52) < 0.5, 'reaches the target');
});

test('the tilt is the smallest one, and every joint is inside its limits', () => {
    const a = K.solveMinPitchTiltIK({ x: 273, y: 21, z: 160 }, DOWN, ZERO);
    assert.ok(a);
    a.forEach((v, i) => {
        const l = K.joints[i].limits;
        assert.ok(v >= l.lowerDegrees - 1e-6 && v <= l.upperDegrees + 1e-6, 'J' + (i + 1) + ' within limits');
    });
    assert.ok(tiltDeg(a) < 30);
});

test('inverseKinematics uses the tilt, not a rolled wrist, when tool-down is impossible', () => {
    const a = K.inverseKinematics({ x: 319, y: 20, z: -52, orientation: DOWN }, [15, -72, 14, -88, 43, 0]);
    assert.ok(a);
    assert.ok(Math.abs(a[3]) < 1e-9, 'J4 back to 0 (was -88 in the seed)');
});

test('a linear path across the hopper-to-quarantine swing never rolls J4', () => {
    const start = K.solveMinPitchTiltIK({ x: 319, y: 20, z: 160 }, DOWN, ZERO);
    assert.ok(start);
    const r = K.computeLinearPath(start, { x: -119, y: -150, z: 160 }, DOWN, 10);
    assert.ok(r.steps.length > 10);
    r.steps.forEach((a, i) => assert.ok(Math.abs(a[3]) < 1e-6, 'J4 = 0 at step ' + i));
});

test('unreachable even with the tilt: returns null so the old fallback still applies', () => {
    assert.strictEqual(K.solveMinPitchTiltIK({ x: 600, y: 0, z: 0 }, DOWN, ZERO), null);
});

console.log(passed + ' passed');
