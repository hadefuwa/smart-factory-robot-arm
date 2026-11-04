# Our robot arm software vs Ben's RobotArmv3

Date: 2026-11-04
Scope: the Raspberry Pi side of Smart Factory 2 (`Software\RaspberryPi Software`).
Reference: `BenMatrixTSL/RobotArmv3`, folder `raspberry-pi-control-st3215`, and its
`STANDALONE_SERVER_GUIDE.md`. Everything in the "Ben" columns comes from that repo and guide.

## 1. Summary

1. **The bridge is Ben's code with five small local patches.** Our `app/robotarmv3-pi-service/`
   is Ben's `raspberry-pi-control-st3215/` at commit `013a1a9` (2026-10-21) plus the changes in
   section 3. His `server.js`, `servoWorker.js`, `robotArmST3215.js` and the guides are otherwise
   unchanged.
2. **We are 24 commits behind, and one of the missing fixes is the one we need.** On 2026-10-30
   Ben changed linear moves so each waypoint is sent as one all-joint batch (`5fa281b8`). His note:
   with separate per-joint commands "the joints fell out of step and the tip bowed off the line".
   We still send six separate `moveJoint` commands per waypoint.
3. **The real differences are in our Flask backend (`app/backend/app.py`), not the bridge.** It
   decides a move has finished by checking the tip XYZ against a tolerance. The guide says to wait
   for no joint to report `isMoving` for three status pushes. This is the main reason routes
   "time out" with the arm a few mm away.
4. **The servos are on factory settings.** Ben's commissioning profile (P=20, I=2, overload 40%,
   protective torque 10%, protection time 500 ms, protection current 650 mA) has not been written to
   them. The acceleration register is also 0 on the joints we read, whereas his pendant writes 30
   on connect.
5. **J5's limit differs from Ben's URDF.** His file says -5° to +90°. On our arm J5 has been
   measured to about -44° and driven to +100°. Worth asking Ben whether this is a different
   mechanical zero or just a conservative limit.
6. **The Pi is not running exactly what is in the repo.** `kinematicsService.js` and
   `kinematics.urdf` in the repo are newer than the deployed ones (see section 2).

## 2. What runs where

| Part | Location on the Pi | Source in this repo | Based on Ben? |
|---|---|---|---|
| Bridge (WebSocket :8090, servo worker) | `/home/pi/sf2/app/robotarmv3-pi-service/`, service `robotarmv3-pi` | `app/robotarmv3-pi-service/` | Yes, `013a1a9` plus patches |
| Pristine copy of Ben's folder | not deployed | `raspberry-pi-control-st3215/` (see its `UPSTREAM.md`) | Yes, unmodified |
| Flask backend (HTTPS :8080), PLC link, routing, cameras | `/home/pi/sf2/app/backend/`, service `smart-factory` | `app/backend/app.py` | No, ours |
| Robot arm web page | `/home/pi/sf2/app/frontend/robot-arm.html` + `assets/js/robot-arm-v3-page.js` | same | No, ours |
| Servo settings (EEPROM) | inside each servo | none | Ben's profile exists but is not applied |

Repo against Pi (line endings ignored):

| File | Repo against Pi |
|---|---|
| `server.js`, `servoWorker.js`, `robotArmST3215.js` | identical |
| `kinematicsService.js` | **different**: the repo has the combined position-and-tool-direction solver, which has not been deployed |
| `kinematics.urdf` | **different**: the repo has J5 widened to -40°..+100°, not deployed |

Bridge service environment: `PORT=8090`, `SERIAL_PORT=/dev/serial0`, `SERIAL_BAUDRATE=1000000`.

## 3. Our patches to Ben's bridge (all marked `LOCAL PATCH (SF2)`)

| # | File | What we changed | Why | Upstream candidate? |
|---|---|---|---|---|
| 1 | `server.js` | `PORT` from env, default 8090 (was 8080) | 8080 is the Flask backend | Yes, trivial |
| 2 | `servoWorker.js` | `SERIAL_BAUDRATE` from env | one variable instead of a code edit | Yes, trivial |
| 3 | `servoWorker.js`, `server.js` | **Collision stop**: a servo overload error cuts torque on all joints, aborts the linear path and latches; `moveJoint` and torque-on are refused until `clearCollision`. New commands `clearCollision`, `simulateCollision`; `collision` field in every status | the servo's own protection only drops to about 20% torque and the arm sags while a path keeps running | Worth offering to Ben |
| 4 | `kinematicsService.js`, `server.js` | **Locked joints** in IK: `kinematicsSetLockedJoints` holds a joint (for example J4) at a fixed angle in both solvers | J4 wandered to about -45° | Optional; currently off |
| 5 | `kinematicsService.js` (repo only) | `_stackedOrientationIK`: solves position and tool direction together | his solver treats tool direction as a weak tiebreaker, so the tool stays tilted | Not deployed; currently unused |
| 6 | `kinematics.urdf` (repo only) | J5 limits -0.698..+1.745 rad | measured travel on our arm | Not deployed |

Other bridge-folder differences that are not code changes: `servo-pid-config.json` (generated, holds
factory P/D/I values), `robotarmv3-pi.service` (our systemd unit, replacing his
`st3215-server.service`), `package-lock.json`, and `LOCAL_PATCHES.md`.

## 4. Where we are behind Ben

24 upstream commits since `013a1a9`; five touch the bridge folder:

| Commit | Date | Change | Effect for us |
|---|---|---|---|
| `5fa281b8` | 2026-10-30 | Linear moves: each waypoint sent as **one batch** (`moveJointsBatch`) with a 1.25 speed margin and wall-clock pacing; only the newest waypoint is kept if the bus falls behind | **Directly relevant** to joints lagging unevenly and missing points |
| `0421e66b` | 2026-10-30 | Control is never granted implicitly; a bus write without `takeControl` is refused | Our backend already takes control explicitly; no change needed |
| `832f3e54` | 2026-10-30 | Every control-gated command renews the 5-minute idle timeout | Fewer "control released" surprises |
| `7865a526` | 2026-10-30 | Consistent read-only message when control is missing | Cosmetic |
| `1f8f5225` | 2026-10-28 | Pendant stops taking control automatically on connect | Not our code |

His guide text also changed: the lock password is no longer `MatrixRA123`. It is a control password
read from `/etc/robot-arm-st3215/control-password`, created with `set-control-password.sh`
(see his `MULTI_CLIENT.md`).

Our Pi has no such file, so the bridge logs "password-protected features are disabled". `lockControl`
and the raw servo EEPROM write are therefore unusable until it is created.

## 5. Where our backend departs from the Standalone Server Guide

| Topic | Guide (section) | What we do | Effect | Suggested change |
|---|---|---|---|---|
| Deciding a move is done | Wait until no joint has `isMoving` for **3 consecutive status pushes**, with a timeout (section 5) | Poll tip XYZ until within a tolerance (now 5 mm; was 20 mm stations and 30 mm Home) | Servos sag a few mm to 25 mm short, so legs time out even though the move finished | Use the guide's method; judge accuracy afterwards rather than blocking on it |
| Move type | Point-to-point: IK seeded from current angles, optional refine, `moveJoint` per joint with coordinated speeds. `executeLinearMove` is for straight lines, keep `stepMm` at 2 or more (sections 6, 7) | `executeLinearMove` for every move, including long repositioning moves | Many small bus writes, the move most exposed to a noisy bus | Use joint-space moves for repositioning and linear only where a straight line matters |
| Acceleration | The server does not set it; the pendant writes **30** on connect; low values make `speed` have no effect (section 6) | Never sent. Register reads 0 on J3 | Speed behaviour is unlike his | Send `setAcceleration` 30 on connect, then test |
| Joint limits | `moveJoint` does not enforce them; clamp in the client (sections 7, 8) | The page carries its own default limits (J2 -90..90, J3 -100..100, J4 -180..180, J5 -90..90) that differ from the URDF (J2 -90..40, J3 and J4 +-90, J5 -5..90); nothing clamps raw `moveJoint` calls | Solver can refuse reachable points; limits disagree between the page and bridge | Use one set (the URDF), clamp in the client, settle J5's real limit with Ben |
| Overload protection | Registers are a commissioning decision, not a runtime client action; the raw EEPROM write needs the control password (sections 8, 12) | The page's Protection tab writes them (needs the password; unset today) | Not usable yet | Treat as commissioning; apply Ben's profile once, then remove or hide the tab |
| Tool direction | Optional `orientation` in IK; position is prioritised over direction (section 7) | Sent on every move for a while (`tool_down`) | Tilt, J4 swings and failed final waypoints | Now **off by default**; keep off |
| Tool-tip speed | Cap joint speed at about 120°/s (section 6) | Speed limit raised to 1000 mm/s | Large joint speeds at long reach | Return the limit to a sane value; he suggests moderate speeds near full reach |
| Link dimensions | The bridge takes a whole URDF with `kinematicsLoadURDF`; there is no `setKinematicsConfig` | The backend sends `setKinematicsConfig` on connect and from the Joint Dimensions tab (`apply_saved_robot_arm_dimensions_to_bridge`) | The bridge rejects it, so that tab cannot change the solver. No dimensions are saved on the Pi, and the bridge runs the `kinematics.urdf` file (log: "Loaded URDF ... maxReach 511.7 mm") | Remove the call, or send a URDF with `kinematicsLoadURDF` |
| Zeros | Do not change joint zero positions; 0° on every joint is the home pose with the tool pointing down (section 8) | Our taught "Home" is an XYZ that is 19 mm from the all-zero pose and is reached through whatever posture the solver picks | Home differs from run to run | Define Home as the all-zero joint pose |

## 6. Our additions in the backend and page

Not part of Ben's design; each is a candidate to simplify or remove.

| Feature | Setting | State now |
|---|---|---|
| Routes with a lift, hop through Home, "above" approach points | `route_via_home`, `cycle_disabled` (Positions tab ticks) | Via Home on; above points switched off by the user |
| Minimum lift of 60 mm | `LIFT_MIN_RISE_MM` | On |
| Arrival tolerance | `PLC_AUTO_TARGET_TOLERANCE_MM`, `PLC_AUTO_HOME_WAYPOINT_TOLERANCE_MM` | 5 mm both |
| Tool-down orientation | `robot_arm.tool_down` | Off |
| Locked IK joints | `robot_arm.locked_joints` | None |
| Manual Override, PLC auto-move master switch | `robot_arm.plc_auto_move_enabled` | Auto-move off |
| Gripper tab, Cycle All, Edit Positions, Protection tab | page only | On |

## 7. Symptoms and the most likely cause

| Symptom | Most likely cause | Evidence |
|---|---|---|
| "Timed out before reaching waypoint N" with the arm a few mm short | XYZ arrival test is tighter than servo sag | Home reached to 7.9 mm and timed out at 5 mm |
| A 22 mm lift never completes | Servos on factory P with no I term do not act on a small error against gravity | J3 +1 to +4° commands: no movement, current 4 to 26 |
| Inspection about 25 mm short, J4 near -45° | Solver chose a different posture from the hand-taught one; J2 stalled 5° short | IK needs J2 -78°, arm stopped at -73° |
| Joints reaching targets unevenly during linear moves | Per-joint `moveJoint` in linear paths; fixed upstream | Ben's `5fa281b8` |
| Home not a repeatable pose | Home is an XYZ target, not joint angles | 19 mm from the all-zero pose |
| Collisions: some caught, some not | Overload flag only fires at high load | Two real stops at Inspection; J5 stall at -44° at only 19% load went unnoticed |

## 8. Suggested order to converge on Ben's code

One change at a time, each tested on the arm before the next.

1. **Update the bridge to upstream `main`.** Copy his folder over, re-apply patches 1 to 3 (and 4 if
   wanted). This brings the batched linear moves.
2. **Replace XYZ-tolerance arrival with the guide's `isMoving` check**, keeping a generous timeout.
3. **Send `setAcceleration` 30 on connect** and retest speeds.
4. **Set the control password** (`set-control-password.sh`) and **apply Ben's servo profile** once,
   as commissioning. Re-read the registers to confirm.
5. **Home as the all-zero joint pose**, reached with a joint-space move. Store joint angles beside
   XYZ for each taught point and drive to those for the final approach.
6. **Ask Ben about J5** (-5° in his URDF against about -44° measured here) and, if his answer is
   "different zero", adopt his number in the URDF.
7. Decide whether to keep tool direction, locked joints, the Protection tab and the extra route
   options, or remove them.

## 9. Open questions for Ben

- Is J5's lower limit of -5° physical, or only conservative? Our arm moves to about -44°.
- Is the commissioning profile (P=20, I=2, overload 40%, protective 10%, 500 ms, 650 mA) the intended
  setting for every joint? Is "Position correction" (80 steps in the table) per joint?
- Which pendant call sets acceleration 30 on connect, and is 30 right for this arm with a gripper fitted?
- Would he take the collision-stop patch?

## 10. What this comparison did not cover

Ben's `electron-app/` and anything outside `raspberry-pi-control-st3215/`. The Standalone Server
Guide comes from the pristine mirror at `013a1a9`; the upstream guide has since changed in two places
(control and password wording). Claims about what the pendant does come from the guide text; I have not
read the pendant code.
