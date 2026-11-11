# Our robot arm software vs Ben's RobotArmv3

Date: 2026-11-11 (first written 2026-11-04; this revision re-measures everything against Ben's current `main`)
Scope: the Raspberry Pi side of Smart Factory 2 (`Software\RaspberryPi Software`).
Reference: `BenMatrixTSL/RobotArmv3`, folder `raspberry-pi-control-st3215`, and its
`STANDALONE_SERVER_GUIDE.md`. Everything in the "Ben" columns comes from that repo and guide.
Measured against a fresh clone of his `main` at `5ef0f4f` (2026-11-11). Section 10 says how each number was obtained.

## How much do we differ? (the short answer)

| Part | Size | Against Ben |
|---|---|---|
| **Bridge** (`app/robotarmv3-pi-service/`, 6,428 lines in the four main JS files) | our patches are **+269 / -43 lines in three files, plus a 97-line new module** (about 5%, tests excluded); everything else is byte-identical | **Close, but no longer tiny.** `servoWorker.js` +163 / -8, `server.js` +85 / -11, `robotArmST3215.js` +21 / -24 against the copy we took on 2026-11-04. The 2026-11-11 linear-path fix is most of it |
| **Behind him** | 2 commits on this folder (`503a43c`, `52c1674`), both end-tool firmware related | Small; the rest of his folder is already merged |
| **Flask backend** (`app/backend/app.py`, 8,568 lines) | ours entirely | **Different design.** Ben has no equivalent; his counterpart is the Electron pendant, which we have not compared |
| **Web page** (`robot-arm.html` 1,521 lines, `robot-arm-v3-page.js` 3,363 lines) | ours entirely | Different, and a lot bigger than his pendant cards |

So the arm bridge is Ben's code; what makes us different is everything above it.

## Priority asks for Ben

1. **Each joint's final approach runs at the speed of the path's last step (top priority; recorded on the arm 2026-11-11).**
   The bridge writes each joint's speed from that joint's own travel in the current waypoint
   (`1.25 x travel x 11.37 / interval`). The last steps of a path are small, so a joint that is still behind finishes
   its leftover distance at a tiny speed: J5's last-step speed is 94 to 243 steps/s (8 to 21 deg/s) for 100 to 700 mm/s,
   against 421 to 3,400 for J2 (replay with his own kinematics). Recorded on the Pi during Cycle All (bridge status stream, about 22 updates a second): on the descent to
   Inspection J2 went from -49 to -86 deg in 0.5 s at about 1,400 steps/s, the tip fell from z=83 to z=-91 mm in about
   0.4 s (about 600 mm/s) and was 107 mm off the straight line, then J5 crawled the last 50 deg at a steady 300 to 350 steps/s
   while the tip crept out to x=271 over 1.5 s. J3 does the same on an earlier waypoint (100 to 200 steps/s for 1.7 s). The result is
   joints out of step, a drop, then a slow crawl, and not a straight line. Ask: should the last goal be written with a speed that
   covers the remaining distance in the remaining time, or should the path wait for the joints to arrive?
2. **Waypoint pacing outruns the servos.** At 500 to 700 mm/s the path is planned to finish in 0.3 to 0.4 s and the per-joint
   speeds hit the 3,400 steps/s driver cap, so the joints cannot follow the plan. Separately, the per-waypoint writes go one joint at
   a time (speed, a 15 ms pause, position), at least 90 ms for six joints against a 33 ms interval, and the servo supports a single
   sync-write packet. That timing is read from the code and not measured; the recording shows item 1 is the larger effect.
3. **Tool-down IK near a joint limit.** With his exact tool-down solver (`bb4035c`, now in our bridge)
   our taught Inspection point (273.2, 21.4, -112.7) needs J2 = -89.5 deg against a limit of -90 deg. The
   straight-down path from Inspection (above) also jumps J3 by +21 deg in one waypoint about four steps in.
   Replayed offline with his own code; see section 7. Ask how he expects positions at the edge of reach to be handled.
4. **Arrival check and acceleration** are still our change to make (section 5).

**Update 2026-11-11 (later the same day):** our side of asks 1 and 2 is now patched and deployed (one-packet servo write,
speeds from the real distance and cadence, a coordinated finish, a per-joint speed cap). First results on the arm: the tip's
worst distance from the straight line on the Inspection descent went from 107 mm to 52 to 64 mm, no servo write failures
in 39 paths. It is not fully fixed: only 39% of waypoints reach the servos. The change, the numbers and the questions for Ben
are in `FOR_BEN_linear-path-speed-fix.md`, with the patch in `for-ben-linear-path-speed-fix.patch`.

Done since the first revision: the bridge is on his `main` (batched moves, exact tool-down IK, J5 limit -60 deg),
our experimental solvers were removed, and servo protection is partly applied (section 1, point 4).

## 1. Summary

1. **The bridge is Ben's code with four small local patches** (section 3), **2 commits behind**. It was
   merged with his `main` on 2026-11-04 (`b9b5402`) and again for `2d7fdb1` and `bb4035c` the same day.
   `robotArmST3215.js`, `kinematicsService.js` and `kinematics.urdf` are now identical to his.
2. **Batched linear moves are in.** We no longer send six separate `moveJoint` commands per waypoint; the
   all-joint batch (`5fa281b8`) is deployed. The bus-level behaviour inside that batch is the new top ask above.
3. **The real differences are in our Flask backend (`app/backend/app.py`) and page.** Routes, taught
   positions, the PLC auto-move, collision auto-restart and the Program tab are ours. Move completion
   is still decided by tip XYZ against a tolerance for route legs; only the joint-space Home uses the guide's
   `isMoving` x3 test.
4. **The servos are partly on a commissioning profile.** Recorded in `LOCAL_PATCHES.md` on 2026-11-04 and not
   re-read from the servos for this revision: J5 minimum angle limit -60 deg (raw 1365), overload torque 80% on J1 to J5
   and 40% on J6, protective torque 10%, protection time raw 50. Our earlier text said overload 40%; the later
   record says 80%, so confirm by reading the registers. Still at factory values: P=32, D=32, I=0 (Ben: P=20, I=2;
   `servo-pid-config.json` is marked `factory-defaults`), protection current, and the acceleration register (his pendant writes 30 on connect).
5. **J5's limit is settled.** Ben's URDF now has J5 from -60 to +90 deg (`2d7fdb1`), matching the arm and the servo
   limit we set. The old question about -5 deg is closed.
6. **The Pi runs what is in the repo.** On 2026-11-11 every code file under `app/` on the Pi matched `HEAD`
   (line endings ignored), including the J6 and Program tab changes. The Pi also holds untracked extras
   (`ws_xyz_tour.js`, `.bak` files, backup folders) that are not in git.

## 2. What runs where

| Part | Location on the Pi | Source in this repo | Based on Ben? |
|---|---|---|---|
| Bridge (WebSocket :8090, servo worker) | `/home/pi/sf2/app/robotarmv3-pi-service/`, service `robotarmv3-pi` | `app/robotarmv3-pi-service/` | Yes, `bb4035c` plus patches |
| Pristine copy of Ben's folder | not deployed | `raspberry-pi-control-st3215/` (see its `UPSTREAM.md`, commit `bb4035c`) | Yes, unmodified |
| Flask backend (HTTPS :8080), PLC link, routing, cameras | `/home/pi/sf2/app/backend/`, service `smart-factory` | `app/backend/app.py` | No, ours |
| Robot arm web page | `/home/pi/sf2/app/frontend/robot-arm.html` + `assets/js/robot-arm-v3-page.js` + `robot-arm-program.js` | same | No, ours |
| Servo settings (EEPROM) | inside each servo | none | Partly applied, see section 1 |

Repo against Pi (line endings ignored): identical on every tracked code file as of 2026-11-11.
Bridge service environment: `PORT=8090`, `SERIAL_PORT=/dev/serial0`, `SERIAL_BAUDRATE=1000000`.

## 3. Our patches to Ben's bridge (all marked `LOCAL PATCH (SF2)`)

| # | File | What we changed | Size | Why | Upstream candidate? |
|---|---|---|---|---|---|
| 1 | `server.js` | `PORT` from env, default 8090 (was 8080) | 1 line | 8080 is the Flask backend | Yes, trivial |
| 2 | `servoWorker.js` | `SERIAL_BAUDRATE` from env | 1 line | one variable instead of a code edit | Yes, trivial |
| 3 | `servoWorker.js`, `server.js` | **Collision stop** and its detail: a servo overload cuts torque on all joints, aborts the linear path and latches until `clearCollision`. Commands `clearCollision`, `simulateCollision`; `collision` (with the last load and 3 s peak) in every status | about 110 lines | the servo's own protection only drops to about 20% torque and the arm sags while a path keeps running | Worth offering to Ben |
| 4 | `server.js` | **Gripper rotation during a linear move**: optional `endJoint6` and `joint6DegPerSec` turn J6 inside the path | about 30 lines | the path re-commands all six joints every waypoint, so a separate J6 move is overwritten | Optional |
| - | `server.js` | `kinematicsSetLockedJoints` stub: replies "no locked joints" | few lines | our backend sends it on connect | No |

Added 2026-11-11 (offered to Ben, see `FOR_BEN_linear-path-speed-fix.md`): `moveToAngle` writes position, time and speed in one packet and no
longer swallows speed errors; `moveJointsBatch` works the speed out from the real distance and cadence; `settleLinearPath` finishes the last
goal with all joints together; `executeLinearMove` stretches only the waypoints that need it (`LINEAR_MAX_JOINT_DEG_PER_SEC`, default 110);
new `linearPathTiming.js` with tests. About 240 lines.

Removed since the first revision: the locked-joint IK and the stacked position-plus-tool-direction solver (patches 4 and 5), and the widened J5 URDF limit (patch 6). They remain in git history.

Bridge-folder differences that are not code changes: `servo-pid-config.json` (generated, factory P/D/I values),
`robotarmv3-pi.service` (our systemd unit, replacing his `st3215-server.service`), `package-lock.json`, and
`LOCAL_PATCHES.md`. Not copied on purpose: `install-service.sh`, `uninstall-service.sh`, `st3215-server.service`
(his installer edits the Pi boot config, and this Pi uses a different Bluetooth overlay).

## 4. Where we are behind Ben

2 upstream commits on `raspberry-pi-control-st3215` since our copy (`bb4035c`); 4 in the whole repo.

| Commit | Date | Change | Effect for us |
|---|---|---|---|
| `503a43c` | 2026-11-09 | End-tool servo powers on when moved and off after 2 s still (firmware minor 5); Enable/Disable buttons removed from his pendant; register 48 becomes read-only "powered" | Our Gripper tab "Release" button and `toolSetServoEnabled` calls become redundant. Needs the end-tool firmware flashed from his Flowcode project |
| `52c1674` | 2026-11-06 | End-tool firmware saves pulse range, slew rate and current limit to EEPROM and applies the pulse range (minor 4); `servoWorker.js` write ranges for registers 51 and 53 now 1000 to 2500 us | Small `servoWorker.js` change; our copy takes it cleanly |

Not checked: which firmware minor our end-tool ESP32 runs. Pulling both commits is safe for the bridge code, but the behaviour change only appears once the firmware is flashed.
The commits that made us "24 behind" in the first revision (`5fa281b8`, `0421e66b`, `832f3e54`, `7865a526`, `1f8f5225`) are all taken.

His guide still uses a control password read from `/etc/robot-arm-st3215/control-password`; our Pi has that file, and the raw servo EEPROM write works.

## 5. Where our backend departs from the Standalone Server Guide

| Topic | Guide (section) | What we do now | Effect | Suggested change |
|---|---|---|---|---|
| Deciding a move is done | Wait until no joint has `isMoving` for **3 consecutive status pushes**, with a timeout (section 5) | Joint-space Home uses exactly that. Route legs poll tip XYZ against a tolerance: constants 5 mm, and the Positions tab "Tolerance" box, which is **20 mm** on the Pi | Servos can sag short of a tight tolerance, so legs time out; a loose one lets the next leg start while the path is still running (the bridge then refuses with "A linear path is already running") | Use the guide's method for route legs too; our Program tab now waits out the path duration and retries that refusal |
| Move type | Point-to-point: IK seeded from current angles, `moveJoint` per joint with coordinated speeds. `executeLinearMove` is for straight lines, keep `stepMm` at 2 or more (sections 6, 7) | `executeLinearMove` for every XYZ move, including long repositioning moves; `stepMm` grows with speed (about speed x 0.033, so 16 to 23 mm at 500 to 700 mm/s) | Few, large waypoints at high speed; big joint jumps near the edge of reach | Joint-space moves for repositioning; linear only where a straight line matters |
| Acceleration | The server does not set it; the pendant writes **30** on connect; low values make `speed` have no effect (section 6) | The backend never sends it. The page has a per-joint Accel control in Settings. The register value was 0 when last read (J3) | Speed behaviour differs from his | Send `setAcceleration` 30 on connect, then test |
| Joint limits | `moveJoint` does not enforce them; clamp in the client (sections 7, 8) | The page's Joint Dimensions defaults (J2 -90..90, J3 +-100, J4 +-180, J5 -90..90) differ from the URDF (J2 -90..40, J3 +-90, J4 +-90, J5 -60..90); nothing clamps raw `moveJoint` calls. J2 was seen at -91.7 deg, past its limit | Limits disagree between the page and bridge | Use the URDF set, clamp in the client |
| Overload protection | Registers are a commissioning decision, not a runtime client action (sections 8, 12) | Protection tab writes them with the control password; **plus our own collision latch and a 3 s auto-restart** (see section 6) | Works; the auto-restart re-enables torque 3 s after a trip, so the arm drops during those 3 s | Decide whether the arm should be held or allowed to drop on a trip |
| Tool direction | Optional `orientation` in IK; position is prioritised over direction (section 7) | **On by default** (`tool_down` default true; on the Pi now). Changed from "off" because his exact tool-down solver replaced ours | Smooth where reachable; near the edge of reach the straight-down path jumps and J2 hits its limit (section 7) | Re-teach points with margin, or turn it off for those moves |
| Tool-tip speed | Cap joint speed at about 120 deg/s (section 6) | Speed limit 1000 mm/s (config and hard maximum). Runs at 500 to 700 mm/s were used on 2026-11-11 | Per-joint demands above the 3,400 steps/s driver cap even at 50 mm/s on one path | Return the limit to a sane value; he suggests moderate speeds near full reach |
| Link dimensions | The bridge takes a whole URDF with `kinematicsLoadURDF`; there is no `setKinematicsConfig` | The backend still sends `setKinematicsConfig` on connect and from the Joint Dimensions tab; `server.js` has no such command | The bridge rejects it, so that tab cannot change the solver; the bridge runs `kinematics.urdf` | Remove the call, or send a URDF with `kinematicsLoadURDF` |
| Zeros | Do not change joint zero positions; 0 deg on every joint is the home pose with the tool pointing down (section 8) | Routes to Home end in a joint move to all zeros (done). The `/api/robot-arm/home` endpoint (Home All, and the Program tab's Home block) still drives to the taught Home XYZ in a straight line | Two different "Home" behaviours | Make the endpoint use the joint-zero Home too |

## 6. Our additions in the backend and page

Not part of Ben's design; each is a candidate to simplify or remove.

| Feature | Setting | State now |
|---|---|---|
| Routes with a lift, hop through Home, "above" approach points | `route_via_home`, `cycle_disabled` (Positions tab ticks; also a checkbox on the Program tab) | Via Home **off** on the Pi when last read (2026-11-11); all above points in use |
| Minimum lift of 60 mm | `LIFT_MIN_RISE_MM` | On |
| Arrival tolerance | `PLC_AUTO_TARGET_TOLERANCE_MM`, `PLC_AUTO_HOME_WAYPOINT_TOLERANCE_MM`; Positions tab box | 5 mm constants, 20 mm box on the Pi |
| Taught gripper (J6) angle per position, rotated during the move | `taught_positions` (J6 field) | On |
| Tool-down orientation | `robot_arm.tool_down` | **On** (default) |
| Locked IK joints | `robot_arm.locked_joints` | No effect: the bridge stub replies none |
| Manual Override, PLC auto-move master switch | `robot_arm.plc_auto_move_enabled` | Auto-move on, gated until the PLC asserts a command; override survives a restart |
| Collision auto-restart | `collision_auto_restart_*` | On: torque back 3 s after a trip, locks out after 3 in 20 s, reset input I0.2 |
| E-stop | page | Ends Manual Override, aborts the running route and cuts torque |
| Gripper tab (calibration saved on the Pi), live angle and current charts | page + `gripper-config` | On |
| Commissioning banners ("not for classroom use") | page | On |
| Control mode bar (PLC Auto / Manual / Programmed) and **Program tab** (drag-and-drop sequences: Home, Move To XYZ, Move To Position, Move Joint, Gripper, Wait, Repeat) | page only; mode uses the Manual Override endpoint with a renewing heartbeat | On, added 2026-11-11 |
| Protection tab, Cycle All, Edit Positions | page only | On |

## 7. Symptoms and the most likely cause

| Symptom | Most likely cause | Evidence |
|---|---|---|
| "Timed out before reaching waypoint N" with the arm a few mm short | XYZ arrival test is tighter than servo sag | Home reached to 7.9 mm and timed out at 5 mm (2026-11-04) |
| "A linear path is already running" on the next move | The bridge acknowledges `executeLinearMove` at once and runs the path in the background, so a caller that treats the acknowledgement as "done" starts the next move early | Seen 2026-11-11 from the Program tab (fixed there by waiting the path duration); the backend's own route legs can hit it too |
| Servo overload trips on the descent to Inspection (3 on 2026-11-11: J2 12:56:50, J5 12:57:19, J5 13:14:36), arm then drops for 3 s until auto-restart | The taught Inspection point needs J2 at -89.5 deg against a -90 deg limit, and the tool-down path has a +21 deg J3 jump about four steps in; speeds of 500 to 700 mm/s were in use | Offline replay with Ben's own kinematics: Inspection (above) joints (-3, -37, 33, -2, 10, 0), Inspection (-4, -89, 34, 0, 55, 0); position-only paths stay smooth (about 2 deg per step). Not yet measured on the arm |
| J5 and J3 arrive seconds after J2 during a straight-line move; the tip drops, then creeps | Each joint finishes its leftover distance at the speed of the last, small path step (ask 1); J2 front-loads | Recorded 2026-11-11: J5 steady 300 to 350 steps/s for 1.9 s after J2 had arrived; tip fell about 174 mm in 0.4 s and was 107 mm off the line. The status was also blind for 1.5 to 5 s during moves |
| Joints reaching targets unevenly during linear moves | Mostly fixed by Ben's `5fa281b8`; the sequential writes inside the batch remain | Ask 1 |
| Home not a repeatable pose | The `/home` endpoint is an XYZ target, not joint angles | 19 mm from the all-zero pose (2026-11-04) |
| A 22 mm lift never completes | Servos on factory P with no I term do not act on a small error against gravity | J3 +1 to +4 deg commands: no movement (measured before the 2026-11-04 protection changes; not re-tested) |
| Collisions: some caught, some not | Overload flag only fires at high load | A J5 stall at -44 deg at only 19% load went unnoticed (2026-11-04) |

## 8. Suggested order to converge on Ben's code

One change at a time, each tested on the arm before the next.

1. **Done:** bridge on Ben's `main`, our solver changes removed, patches re-applied.
2. **Pull his two newer commits** (`52c1674`, `503a43c`), then flash the end-tool firmware if the gripper behaviour should follow.
3. **Fix the Inspection point and speed first** (it is causing real trips): re-teach Inspection so J2 stays at least 10 deg from -90, or turn tool-down off for those moves, and run at about 100 mm/s or less until the bridge changes below.
4. **Bridge: write the six joints in one sync-write packet and stretch the waypoint time so no joint exceeds a safe speed.** Raise it with Ben first (ask 1 and 2); it touches `robotArmST3215.js`, which is identical to his today.
5. **Replace XYZ-tolerance arrival on route legs with the guide's `isMoving` check**, keeping a generous timeout.
6. **Send `setAcceleration` 30 on connect** and retest speeds.
7. **Finish the servo profile:** P=20, I=2, protection time 500 ms, protection current 650 mA, then re-read the registers (and settle whether overload is 40% or 80%).
8. **Make `/api/robot-arm/home` the all-zero joint pose**, and store joint angles beside XYZ for each taught point.
9. Decide whether to keep tool direction, the Protection tab, the auto-restart and the extra route options, or remove them.

## 9. Open questions for Ben

- Would he take a sync-write batch (or tell us why the per-joint speed-then-position writes are needed)?
- Should the waypoint time stretch so no joint exceeds a safe speed, instead of capping each joint at 3,400 steps/s on its own?
- Is the commissioning profile (P=20, I=2, overload 40%, protective 10%, 500 ms, 650 mA) the intended setting for every joint? Is "Position correction" (80 steps in the table) per joint?
- Which pendant call sets acceleration 30 on connect, and is 30 right for this arm with a gripper fitted?
- Would he take the collision-stop patch, and what should the arm do after one: hold, or drop?
- With the exact tool-down solver, what should happen when the point is reachable but needs a joint within a degree of its limit?

## 10. What this comparison did and did not cover

**Method (2026-11-11).** Cloned `BenMatrixTSL/RobotArmv3` at `5ef0f4f` into a scratch folder and diffed `raspberry-pi-control-st3215/`
against `app/robotarmv3-pi-service/` and against our pristine mirror, ignoring line endings (lines added and removed per file).
Counted upstream commits with `git log bb4035c..HEAD`. Compared every tracked code file under `app/` with the Pi by hash.
Read the Pi's journal for the collision times. Replayed the Inspection descent offline by loading `kinematics.urdf` and
`kinematicsService.js` (tool id 2, 105 mm servo tool) in Node; nothing was sent to the arm.

**Not covered.** Ben's `electron-app/` (the pendant) and anything outside `raspberry-pi-control-st3215/`; his `End Tool API ESP32` firmware
against ours; the servo registers (not re-read for this revision); whether the end-tool firmware version matches his minor 4 or 5.
The Standalone Server Guide text comes from the pristine mirror at `bb4035c`, which is two commits behind his `main` (it differs in three
doc files). Claims about what the pendant does come from the guide text; I have not read the pendant code. The bus-timing finding is read from the code. The J5 and tip-path findings come from a recording of the bridge's own status stream
(joint angle, speed and load) turned into tip positions with a forward-kinematics model; there was no camera or independent sensor.
