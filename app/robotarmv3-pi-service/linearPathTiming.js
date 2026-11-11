'use strict';
/**
 * LOCAL (SF2): timing maths for server-side linear paths. Pure functions, no I/O,
 * so they can be unit-tested without the arm (see linearPathTiming.test.js).
 *
 * Background. `executeLinearMove` turns a Cartesian line into waypoints and streams one
 * all-joint batch per waypoint. Two things went wrong on the arm:
 *
 *  1. The plan could ask for more joint speed than the servos can deliver (a 200 mm move at
 *     500+ mm/s is planned to take 0.3 s). The joints then fall out of step: the big joints
 *     arrive at once, the small ones crawl, and the tip swings off the line.
 *  2. The worker keeps only the newest waypoint when the bus is behind, but each waypoint's
 *     speed was computed from a ONE-step travel. A delivered waypoint that is several steps
 *     ahead of the servo's previous goal was therefore written with a speed that is several
 *     times too low. Position is absolute (always right); speed was relative (wrong).
 *
 * planWaypointTiming() fixes (1) by stretching only the steps that need it.
 * jointSpeedStepsPerSec() and settleSpeeds() fix (2): the speed comes from the real distance
 * to the new goal over the real time available, and the last goal is finished together.
 */

const STEPS_PER_DEG = 11.37;      // ST3215: 4096 steps / 360 deg
const SERVO_MAX_STEPS_PER_SEC = 3400;
const SERVO_MIN_STEPS_PER_SEC = 50;

/**
 * Per-waypoint delays so that no joint has to exceed maxJointDegPerSec.
 * Steps that already fit keep the nominal interval; only steps with a big joint jump are
 * stretched. Returns the delay AFTER each waypoint is sent (ms).
 *
 * @param {number[]} startAngles   joint angles (deg) at the start of the path
 * @param {number[][]} steps       waypoint joint angles (deg)
 * @param {number} intervalMs      nominal interval from the requested Cartesian speed
 * @param {{maxJointDegPerSec?: number}} [opts]
 */
function planWaypointTiming(startAngles, steps, intervalMs, opts) {
    const maxRate = (opts && opts.maxJointDegPerSec > 0) ? opts.maxJointDegPerSec : 110;
    const dtMs = [];
    let prev = startAngles;
    let totalMs = 0;
    let slowedSteps = 0;
    let peakJointDegPerSec = 0;
    for (let i = 0; i < steps.length; i++) {
        const a = steps[i];
        let maxTravel = 0;
        for (let j = 0; j < a.length; j++) {
            maxTravel = Math.max(maxTravel, Math.abs(a[j] - (prev[j] || 0)));
        }
        const needMs = Math.ceil((maxTravel / maxRate) * 1000);
        const dt = Math.max(intervalMs, needMs);
        if (dt > intervalMs) slowedSteps++;
        dtMs.push(dt);
        totalMs += dt;
        peakJointDegPerSec = Math.max(peakJointDegPerSec, maxTravel / (dt / 1000));
        prev = a;
    }
    return { dtMs, totalMs, slowedSteps, peakJointDegPerSec };
}

/**
 * Speed (steps/s) to write with a goal so the servo covers travelDeg in about dtMs, with a
 * margin for its acceleration ramp.
 */
function jointSpeedStepsPerSec(travelDeg, dtMs, margin) {
    const m = margin > 0 ? margin : 1.25;
    const seconds = Math.max(dtMs, 1) / 1000;
    const raw = Math.round(m * Math.abs(travelDeg) * STEPS_PER_DEG / seconds);
    return Math.min(SERVO_MAX_STEPS_PER_SEC, Math.max(SERVO_MIN_STEPS_PER_SEC, raw));
}

/**
 * Coordinated finish. Given the remaining distance of each joint to the final goal, choose one
 * common time T so every joint arrives together, never faster than settleDegPerSec for the
 * joint that has furthest to go.
 *
 * @param {number[]} remainingDeg  absolute remaining distance per joint (deg)
 * @param {{settleDegPerSec?: number, minSeconds?: number, maxSeconds?: number}} [opts]
 * @returns {{seconds: number, speeds: number[]}}
 */
function settleSpeeds(remainingDeg, opts) {
    const rate = (opts && opts.settleDegPerSec > 0) ? opts.settleDegPerSec : 60;
    const minS = (opts && opts.minSeconds > 0) ? opts.minSeconds : 0.3;
    const maxS = (opts && opts.maxSeconds > 0) ? opts.maxSeconds : 4.0;
    const furthest = Math.max(0, ...remainingDeg.map(Math.abs));
    const seconds = Math.min(maxS, Math.max(minS, furthest / rate));
    const speeds = remainingDeg.map(d => jointSpeedStepsPerSec(d, seconds * 1000, 1.0));
    return { seconds, speeds };
}

module.exports = {
    STEPS_PER_DEG,
    SERVO_MAX_STEPS_PER_SEC,
    SERVO_MIN_STEPS_PER_SEC,
    planWaypointTiming,
    jointSpeedStepsPerSec,
    settleSpeeds
};
