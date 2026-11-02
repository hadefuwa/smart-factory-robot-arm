# Local changes to Ben's code

This folder is `BenMatrixTSL/RobotArmv3` `raspberry-pi-control-st3215/` (pristine copy in
`/raspberry-pi-control-st3215/`, see its UPSTREAM.md for the commit) plus the following.
To update: copy his files over, then re-apply these two edits and the collision stop patch below.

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

## Locked joints in IK (added 2026-11-02)

The solvers can hold a joint at a fixed angle (used to keep J4 at 0, because with the tool free to tilt
the null-space drift let J4 wander to about -28 degrees). Search for `LOCAL PATCH (SF2)`:

- `kinematicsService.js`: `lockedJoints` + `setLockedJoints()`; honoured in `inverseKinematics`
  (seed, Jacobian column zeroed, update skipped) and in the fast solver inside `computeLinearPath`.
- `server.js`: command `kinematicsSetLockedJoints {joints: {"4": 0}}` (no control session needed).
  The bridge forgets it on restart; the backend re-sends `robot_arm.locked_joints` (default `{"4": 0}`)
  on every connect. Change it at runtime with POST `/api/robot-arm/locked-joints`.
