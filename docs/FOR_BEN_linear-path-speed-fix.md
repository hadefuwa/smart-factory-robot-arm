# Linear paths: joints arrive at different times. Findings and a patch for your bridge

For: Ben (RobotArmv3, `raspberry-pi-control-st3215`). From: the Smart Factory 2 team.
Date: 2026-11-11. Built on your `bb4035c`; applies cleanly to your `main` at `5ef0f4f` (checked, see section 6).
Companion files: `for-ben-linear-path-speed-fix.patch` (the change, 513 lines), `ROBOTARMV3_COMPARISON.md` (how our code differs from yours).

## 1. Summary

On our arm, `executeLinearMove` does not draw a straight line. The big joint (J2) races to its end position while the small
joints (J3, J5) crawl for seconds, so the tip drops, swings off the line, then creeps to the target. We recorded it, traced it
to four causes in the bridge, and patched them. The patch is 343 lines added and 38 removed across `robotArmST3215.js`,
`servoWorker.js`, `server.js` and one new pure-function module with offline tests. First results on the arm are better but not
fully fixed (section 5). Nothing here needs new hardware or firmware.

## 2. What we saw

We recorded your bridge's own status stream (joint angle, speed, load, about 22 updates a second) while our page ran a
Cycle All (pickup, inspection, pallet, home). Tip positions are your forward kinematics applied to the reported joint angles.
No camera or other sensor, so treat the tip numbers as derived.

The descent Inspection (above) to Inspection (200 mm straight down), before any change:

| Time | J2 | J3 | J5 | Tip |
|---|---|---|---|---|
| start | -49 deg | 54 deg | -2 deg | z = 83 mm |
| +0.5 s | **-86 deg** (about 1,400 steps/s) | 35 deg | 3 deg, moving at 350 steps/s | **z = -91 mm** (about 550 mm/s), **107 mm off the line** |
| end (about 2.3 s) | -89 deg | 34 deg | 54 deg, after **1.9 s at a steady 300 to 350 steps/s** | creeping out to x = 271 |

J3 did the same on an earlier waypoint (100 to 200 steps/s for 1.7 s while 28 deg remained). The operator described it as
"J5 arrives 5 seconds after" and "it drops down".

## 3. Causes

1. **Speed is relative, position is absolute.** Each waypoint's goal is a full target, so a late or skipped write corrects itself.
   The speed is `1.25 x travel x 11.37 / interval`, computed from the travel since the previous *waypoint*. `servoWorker.js`
   keeps only the newest pending `moveJointsBatch` when the bus is behind, so the delivered waypoint can be several steps ahead
   of the servo's last goal while carrying the speed for a one-step move.
2. **The last step sets the finishing speed.** After the final waypoint nothing rewrites the speed, so a joint that is behind
   finishes at the speed of the path's last, tiny step. For this path that is 94 to 243 steps/s for J5 at 100 to 700 mm/s
   (offline replay with your kinematics), against 421 to 3,400 for J2.
3. **The plan can ask for more than the servos can do.** At 500 to 700 mm/s a 200 mm path is planned to take 0.3 to 0.4 s and the
   per-joint speeds hit the 3,400 steps/s cap. One IK step on this path moves J3 by 21 deg. A capped joint does not slow the others.
4. **Speed and position are two separate writes, and speed errors vanish.** `moveToAngle` wrote the speed (registers 46 to 47),
   waited 15 ms, then wrote the position (42 to 43), inside `try { await this.setSpeed(...) } catch (_) {}` ("Ack lost; servo very
   likely received the write anyway"). A failed position write is thrown and logged; a failed speed write is invisible. Your own
   comment in that function records the symptom ("intermittent too slow moves"). Registers 42 to 47 are contiguous, so the
   servo can take position, time and speed in one packet, as the Feetech `WritePosEx` does.

## 4. The change

| File and function | Change | Why |
|---|---|---|
| `robotArmST3215.js` `moveToAngle` | One `writeData(42, [posL, posH, 0, 0, speedL, speedH])` instead of speed write, 15 ms pause, position write. Speed clamped and rounded. `currentSpeed` set only after the servo acknowledged. Acceleration (41) untouched. | Cause 4. Speed and position take effect together; errors surface for both; one bus transaction per joint. Also affects single `moveJoint`. |
| `servoWorker.js` `moveJointsBatch` | Speed = `1.25 x |goal - lastWrittenGoal| x 11.37 / dtEff`, where `dtEff = max(planned dt, time since the last delivery)`. Tracks the last written goal per joint. First-waypoint flag survives coalescing. No writes while a collision is latched (guarded, harmless without our collision patch). Logs one line per path. | Cause 1. |
| `servoWorker.js` `settleLinearPath` (new) | After the last waypoint: wait 120 ms, read each joint's present angle, rewrite the final goal with one common time so all joints arrive together (at most 60 deg/s, `LINEAR_SETTLE_DEG_PER_SEC`). Skipped if every joint is within 1.5 deg. | Cause 2. |
| `server.js` `executeLinearMove` | Per-waypoint delay, stretched only where a joint jump needs more than `LINEAR_MAX_JOINT_DEG_PER_SEC` (default 110). Waypoints carry `seq`, `total`, `first`, `final`, `dtMs`, `prevAngles`. `linearPathStarted` adds `durationMs`, `slowedSteps`, `peakJointDegPerSec`; `intervalMs` is unchanged. | Cause 3. Straight stretches keep their speed; only the big jumps slow. |
| `linearPathTiming.js` (new), `linearPathTiming.test.js` (new) | The timing maths as pure functions, and 9 offline tests including the exact bytes written to the servo. | Testable without the arm. |

Log lines to look for in the bridge journal: `[LINEAR] path done: N of M waypoints delivered, K skipped by the bus, batch avg/max ms, F write failures`
and `[LINEAR] settle: furthest joint X deg from goal, finishing together in T s (remaining deg J1:.. J2:..)`.

## 5. Results so far

**Offline, the same path replayed through your kinematics** (start angles as measured on the arm, descent of 200 mm):

| Commanded | Old plan: time, peak joint speed | New plan: time, peak joint speed, steps slowed | J5 final speed, old (last step) vs new (settle) |
|---|---|---|---|
| 100 mm/s | 1.98 s, 184 deg/s | 2.01 s, 108 deg/s, 2 of 60 | 128 vs 682 steps/s |
| 150 mm/s | 1.32 s, 251 deg/s | 1.38 s, 109 deg/s, 3 of 40 | 173 vs 682 |
| 500 mm/s | 0.40 s, 493 deg/s | 0.80 s, 110 deg/s, 11 of 12 | 211 vs 682 |
| 700 mm/s | 0.30 s, 588 deg/s | 0.77 s, 110 deg/s, 9 of 9 | 94 vs 682 |

**On the arm, first minutes after deploying** (same Cycle All; 39 paths):

| | Before | After |
|---|---|---|
| Descent: furthest distance from the straight line | 107 mm | **52 mm and 64 mm** (two descents) |
| Descent: peak tip speed | about 550 mm/s | **330 and 337 mm/s** |
| Descent: time | 1.7 s | 2.2 and 2.5 s |
| Servo write failures | not counted (speed failures were invisible) | **0 in 39 paths** |
| Batch time (all joints) | est. 90 ms or more (six speed-gap-position writes) | **10 to 25 ms** |
| Joints finished together by the settle | n/a | 35 times, e.g. J3 24.7 deg and J5 20.7 deg short at the end, home in 0.4 s |
| Collisions or overloads | 3 earlier the same day (12:56 to 13:14, at 500 to 700 mm/s) | **none** |

**Not fixed, and not yet understood:**

- The tip is still 52 to 64 mm off the line on the descent.
- Only **39% of waypoints reach the servos** (777 of 1,987; 5 of the 39 paths delivered just 2 or 3, i.e. essentially start and end goals).
  Each batch takes only 10 to 25 ms, so the time is lost somewhere else. We suspect `runImmediateCommand`: after every command it
  resumes the status tick (`scheduleNextBusTick`), and the next waypoint then waits in `waitForBusTickToFinish` (up to 2 s), plus the
  heartbeat broadcast and the quiet gaps. We have not measured this. See question 1.
- Behaviour at 500 to 700 mm/s on the arm is untested; the plan now caps joint speed there, so the path takes about 0.8 s instead of 0.3 to 0.4 s.
- The arm's speed numbers come from the status stream; the stream can lag a joint read by tens of ms.

## 6. Applying and testing

```bash
cd raspberry-pi-control-st3215
patch -p3 < for-ben-linear-path-speed-fix.patch          # -p3 strips a/app/robotarmv3-pi-service/
NODE_PATH=node_modules node linearPathTiming.test.js     # 9 tests, no arm needed
```

Checked on a copy of your `main` at `5ef0f4f` with `patch -p3`: all hunks apply (offsets of 49 to 52 lines, fuzz 2 on one hunk in
`server.js`), all four files pass `node --check`, all 9 tests pass. Not run against a real arm from your side. Tunables, in the service environment:
`LINEAR_MAX_JOINT_DEG_PER_SEC` (default 110) and `LINEAR_SETTLE_DEG_PER_SEC` (default 60). Setting the first very high switches off the stretching only; the other changes stay.

## 7. Questions

1. **Status tick versus waypoints.** Would you keep the status tick paused for the whole of a linear path (not only per command)?
   Our guess is that the resumed tick is what drops 60% of the waypoints. The cost is no status reads during the path; the page
   already gets almost none then.
2. **Goal time instead of speed.** Registers 44 to 45 (goal time) are written as 0 now. Writing a time per joint would make all joints
   arrive together by construction. Have you used it on the ST3215, and does it behave with the acceleration register?
3. **The 1.25 margin and the caps.** 110 deg/s and 60 deg/s are our choices, from your guide's 120 deg/s and from how the arm behaved. Happy to change them.
4. **Surfacing speed errors.** `moveToAngle` now throws on any failed write. A single `moveJoint` that used to survive a lost speed
   acknowledgement will now report an error (after the existing retries). Is that what you want?
5. **Would you take it?** We would rather carry less patch. Anything you want split out (for example just the one-packet write) is fine.
