# Local changes to Ben's code

This folder is `BenMatrixTSL/RobotArmv3` `raspberry-pi-control-st3215/` (pristine copy in
`/raspberry-pi-control-st3215/`, see its UPSTREAM.md for the commit) plus the following.
To update: copy his files over, then re-apply these two edits and the collision stop patch below (see the 2026-11-04 section at the end for the last merge).

| File | Upstream line | Ours |
|---|---|---|
| `server.js` | `const PORT = 8080;` | `const PORT = process.env.PORT \|\| 8090;` (8080 is the Flask HTTPS backend) |
| `servoWorker.js` | `const SERIAL_BAUDRATE = 1000000;` | `const SERIAL_BAUDRATE = Number(process.env.SERIAL_BAUDRATE) \|\| 1000000;` |

## Collision stop (added 2026-10-29)

A servo reporting overload (error byte 0x20) cuts torque on all joints, aborts any linear path and
**latches**: `moveJoint` and `setTorqueAll(true)` are refused until `clearCollision`. Without the
latch, `moveJoint` re-enables torque by itself and the rest of a path keeps running. Search for
`LOCAL PATCH (SF2)` / `collision`:

- `servoWorker.js`: `collisionLatch` + `collisionStop()` (next to `servoTorqueEnabled`); calls in the
  two status-read failure paths and the `moveJoint` catch; latch checks at the top of `moveJoint`
  and `setTorqueAll`; new commands `clearCollision` and `simulateCollision` (test hook, before `default:`).
- `server.js`: `collisionState`, handlers for the worker messages `collisionStop` / `collisionCleared`
  (also stops `linearPathRunning`), `collision` field on every status payload, and
  `clearCollision` / `simulateCollision` in `BUS_WRITE_COMMANDS` (control session required).

Our own files: `robotarmv3-pi.service` (systemd unit, port 8090) and `servo-pid-config.json`
(output of `servo-tuner.js`, applied by servoWorker at startup).

Not copied on purpose: `install-service.sh`, `uninstall-service.sh`, `st3215-server.service`. His
installer edits the Pi's boot config (`dtoverlay=miniuart-bt`); this Pi uses `dtoverlay=disable-bt`.
Deploy with scp (the Pi has no internet) and build `node_modules` on Windows (`npm install --omit=dev`,
serialport 13 ships linux-arm64 prebuilds).

## Updated to Ben's latest (2026-11-04)

Merged with a 3-way merge (old mirror = base, this folder = ours, his current main = theirs), no conflicts.
This brings 5fa281b (linear moves sent as one all-joint batch), 0421e66, 832f3e5, 7865a52 and 1f8f522.
The three patches above (PORT, baud, collision stop) were re-applied by the merge and checked.

Later the same day his `2d7fdb1` (J5 lower limit -60 deg; servo tool TCP offset 105 mm) was applied to `kinematics.urdf` unchanged.

`kinematicsService.js` and `kinematics.urdf` are now **identical to Ben's**. Our locked-joint IK, the
stacked position-plus-tool-direction solver and the widened J5 limit were removed so the solver matches
his (they remain in git history: commits 0b9d1ce and earlier). One small remaining stub in `server.js`:
the `kinematicsSetLockedJoints` command still exists but replies with no locked joints, because our
backend sends it on connect.

## Collision detail (2026-11-04)

The collision latch now carries `detail` ({lastLoad, lastLoadAgeMs, peakLoad3s, angleDegrees, voltage, temperature}) from a 3 s per-joint load history kept in `servoWorker.js` (`recordLoad`, `collisionDetail`), passed through `server.js` in `status.collision` and the `collisionStop` alert. The load is the last polled reading before the trip; the trip itself can fall between two polls, so it can be lower than the servo's overload threshold.

Ben's `bb4035c` (2026-11-04 17:18, exact closed-form tool-straight-down IK in `kinematicsService.js`, J5 limit -60 deg in the guide) was taken unchanged; `kinematicsService.js` is again identical to his.

## Gripper rotation during a linear move (2026-11-11)

`server.js`, `executeLinearMove`: optional `endJoint6` (degrees) and `joint6DegPerSec` (default 35). The
solver keeps joint 6 at its starting angle and every waypoint batch re-commands all six joints, so a
separate J6 move sent while a path runs gets overwritten by the next waypoint. With `endJoint6` set, the
path turns J6 toward it, never faster than `joint6DegPerSec`, so the gripper rotates while the arm travels.
If the path ends first J6 is left part-way. The backend (`_manual_route_worker`, `_ik_and_move_to_xyz` in
`app.py`) sends it on every leg of a route to a taught position that has a J6 angle, and still waits for J6
to reach the taught angle after the last leg. Search for `endJoint6`. Re-apply after merging Ben's `server.js`.

## Servo EEPROM changes made on this arm (not code)

- 2026-11-04: J5 minimum angle limit (register 0x09) set from -5 deg to -60 deg (raw 1365) to match Ben's URDF (`2d7fdb1`). The servo's own limit had stayed at -5 deg, so J5 stopped there and every move needing more wrist travel timed out short. After the fix all seven taught positions were reached within 1 to 10 mm.
- 2026-11-04: overload torque (0x24) 80% on J2, J3, J5 (J1 and J4 also read 80, J6 40); protective torque 10%; protection time raw 50.

## Joint speeds in linear paths, and the one-packet servo write (2026-11-11)

Found by recording the bridge's status stream on the arm during Cycle All (see `docs/FOR_BEN_linear-path-speed-fix.md`):
on the descent to Inspection the big joint (J2) arrived in 0.5 s while J5 and J3 crawled at 100 to 350 steps/s for
2 s more, and the tip dropped about 170 mm and swung 107 mm off the straight line. Four changes:

| File | Change |
|---|---|
| `robotArmST3215.js` `moveToAngle` | Goal position, goal time and goal speed (registers 42 to 47) are written in **one packet** (as Feetech's `WritePosEx` does) instead of a speed write, a 15 ms pause and a position write. The old code swallowed speed-write errors; now a failed write is an error, and `currentSpeed` is only recorded after the servo acknowledges. |
| `servoWorker.js` `moveJointsBatch` | The worker keeps only the newest waypoint when the bus is behind, but the speed it was sent assumed a one-step move. Speed is now worked out here from the distance to the goal **last written** and the real time since the last delivery. The first-waypoint flag survives coalescing. Nothing is written while a collision is latched. Per-path counters are logged: `[LINEAR] path done: N of M waypoints delivered, K skipped by the bus, batch avg/max ms, write failures`. |
| `servoWorker.js` `settleLinearPath` | After the last waypoint the present angle of each joint is read and the final goal is rewritten with speeds that bring **all joints home together** (at most `LINEAR_SETTLE_DEG_PER_SEC`, default 60 deg/s), instead of each joint finishing at the speed of the path's last tiny step. Logged as `[LINEAR] settle: ...`. |
| `server.js` `executeLinearMove` | Each waypoint gets its own delay so no joint is asked for more than `LINEAR_MAX_JOINT_DEG_PER_SEC` (default 110 deg/s, about the guide's 120 with margin). Only steps with a big joint jump are stretched. The `linearPathStarted` reply gains `durationMs` (the real planned time), `slowedSteps` and `peakJointDegPerSec`; `intervalMs` is unchanged. Waypoints now carry `seq`, `total`, `first`, `final`, `dtMs`, `prevAngles`. |
| `linearPathTiming.js` (new) | The timing maths as pure functions, with `linearPathTiming.test.js` (run `node linearPathTiming.test.js`; no arm needed). |

Both limits can be changed without editing code: set `LINEAR_MAX_JOINT_DEG_PER_SEC` / `LINEAR_SETTLE_DEG_PER_SEC` in the service environment.
Re-apply after merging Ben's `server.js`, `servoWorker.js` and `robotArmST3215.js`. First live results (2026-11-11, same day) are in `docs/FOR_BEN_linear-path-speed-fix.md`.

## abortLinearPath also drops the queued path waypoint (2026-11-16)

The PLC handshake can abort a running move (`cmd_id` 0). `abortLinearPath` used to set only `linearPathRunning = false`, so the
newest waypoint still waiting in the worker's `pendingImmediateMoves` was written afterwards and the arm ran on to it
(133 mm measured). A hold written with `moveJoint` could not stop that, because the drain order lists the per-joint slots
(`'1'`..`'6'`) before `LINEAR_BATCH_KEY`, so the stale waypoint was processed last and overwrote the hold.

| File | Change |
|---|---|
| `server.js` `abortLinearPath` | Also sends the worker `{ type: 'immediateBusCommand', command: 'dropLinearBatch' }`. |
| `servoWorker.js` `scheduleImmediateCommand` | New `dropLinearBatch`: `delete pendingImmediateMoves[LINEAR_BATCH_KEY]`, nothing else (no torque change, no joint writes). |

The Flask backend (`app.py`, `_abort_arm_path` / `_hold_arm_in_place`) then writes each joint's present angle as its goal.
Re-apply after merging Ben's `server.js` and `servoWorker.js`. Restarting `robotarmv3-pi.service` drops an unsupported arm
(the torque heartbeat stops and the servos self-disable after about 1 s): support or park the arm first.

## Tool tilts in the arm's own plane instead of rolling J4 (2026-12-02)

Found on the rig: going from the Hopper (-119, -150, 100) to Quarantine (319, 20, -52) the arm twisted itself up. At Quarantine the
Pi reported J4 = -88.6 deg and the tool tilted **54 deg sideways** (offline FK of the live joint angles, vacuum head = tool 1).
Cause: with the 119 mm vacuum head and J5's -60 deg limit there is **no exact tool-straight-down pose** at Quarantine (radius 320 mm)
or at most travel heights. `solveToolDownIK` returned null, and the fallback (Jacobian solver) is free to roll J4, which swings the
tool sideways. J4 is a roll joint (axis X), not a pitch joint: only J2, J3 and J5 pitch, and tool-down needs J4 = 0, J5 = -(J2 + J3).

| File | Change |
|---|---|
| `kinematicsService.js` `solveToolDownIK` | New optional 4th argument `pitchTiltDeg` (default 0 = the original exact solve, unchanged). It tilts the tool forward/back in the arm's vertical plane: J5 is offset by the tilt and the tool offset is rotated by it. J4 stays 0. Verified with FK. |
| `kinematicsService.js` `solveMinPitchTiltIK` (new) | Tries 1, 2, 3 ... 45 deg (both directions) and returns the smallest tilt that is reachable and inside every joint limit, nearest the seed. `null` if even 45 deg is not enough. |
| `inverseKinematics`, `computeLinearPath` | When the exact tool-down solve fails, try `solveMinPitchTiltIK` before the numerical / Jacobian fallback (which is still there for the rest). |

Result (vacuum head, offline): Quarantine needs about 10 deg of tilt with J4 = 0, instead of 54 deg with J4 = -88. Travel at Z = 200 needs
up to about 44 deg at full reach (radius 320), about 26 deg at mid reach. Highest Z by radius, tool exactly down / within 15 deg / within 30 deg:
r120 152/180/212, r160 136/174/214, r200 110/162/208, r240 70/138/194, r280 -6/102/172, r320 none/38/136. To tilt less, lower the lift
height (`Robot_Positions.Clearance_Z`) or move the taught points nearer the base.
Tests: `node pitchTilt.test.js` (no arm). Re-apply after merging Ben's `kinematicsService.js`. Not yet seen on the arm.
