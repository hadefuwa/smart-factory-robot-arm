// arm_teach.js - hand-guide teaching of arm positions. READ-ONLY: it never moves the arm or writes to the bus.
//
// Run on the Pi with the arm limp (torque off) and PLC auto-move disabled:
//     node /tmp/arm_teach.js
// For each prompt, move the arm by hand to the position and hold it still for ~3 s; the tool records it
// (joint angles + forward-kinematics XYZ from the bridge's loaded URDF) and moves on to the next prompt.
// Results are printed and saved to ~/taught-positions-<timestamp>.json.
const WebSocket = require('/home/pi/sf2/app/robotarmv3-pi-service/node_modules/ws');
const fs = require('fs');
const os = require('os');
const path = require('path');

const STEPS = [
  { key: 'direction_check', kind: 'check', text: 'DIRECTION CHECK: slowly rotate the BASE CLOCKWISE (seen from above) by about 30 degrees, then hold still.' },
  { key: 'home', text: 'HOME waypoint (the safe pose the arm routes through).' },
  { key: 'pickup_above', text: 'PICKUP ABOVE (clear height above the pickup position).' },
  { key: 'pickup', text: 'PICKUP position (where it picks the cube).' },
  { key: 'pallet_above', text: 'PALLET ABOVE (clear height above the pallet position).' },
  { key: 'pallet', text: 'PALLET position (pallet home / where it places).' },
  { key: 'inspection_above', text: 'INSPECTION ABOVE (clear height above the inspection / quarantine position).' },
  { key: 'inspection', text: 'INSPECTION (quarantine) position.' },
];
const ONLY = process.env.ONLY ? process.env.ONLY.split(',') : null;
const STEPS_RUN = ONLY ? STEPS.filter((s) => ONLY.includes(s.key)) : (process.env.SKIP_CHECK ? STEPS.filter((s) => s.kind !== 'check') : STEPS);
const LIMITS = [[-180, 180], [-90, 40], [-90, 90], [-90, 90], [-5, 90], [-90, 90]];
const MOVE_DEG = 4, STILL_DEG = 0.6, STILL_MS = 3000;

const ws = new WebSocket('ws://127.0.0.1:8090');
let last = null, reqId = 500;
const waiting = {};
const results = {};

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const angles = () => last.joints.map((j) => j.angleDegrees);
const maxDelta = (a, b) => Math.max(...a.map((v, i) => Math.abs(v - b[i])));
const f1 = (v) => v.toFixed(1);

ws.on('message', (m) => {
  const d = JSON.parse(m);
  if (d.type === 'status') last = d;
  if (d.requestId && waiting[d.requestId]) { waiting[d.requestId](d); delete waiting[d.requestId]; }
});
function fk(a) {
  return new Promise((resolve, reject) => {
    const id = ++reqId;
    waiting[id] = (d) => { const p = (d.result || d).position; p ? resolve(p) : reject(new Error('no FK result')); };
    ws.send(JSON.stringify({ command: 'kinematicsForwardKinematics', jointAngles: a, requestId: id }));
    setTimeout(() => reject(new Error('FK timeout')), 4000);
  });
}

async function waitStill(refAngles, kind) {
  // 1) wait until the arm has clearly moved away from refAngles; 2) wait until it is still for STILL_MS.
  let moved = false;
  const hist = [];
  const t0 = Date.now();
  while (Date.now() - t0 < 15 * 60 * 1000) {
    await sleep(200);
    if (!last) continue;
    const a = angles(), now = Date.now();
    if (!moved) {
      const delta = kind === 'check' ? Math.abs(a[0] - refAngles[0]) : maxDelta(a, refAngles);
      if (delta > (kind === 'check' ? 15 : MOVE_DEG)) moved = true; else continue;
    }
    hist.push({ t: now, a });
    while (hist.length && now - hist[0].t > STILL_MS) hist.shift();
    if (hist.length > 5 && now - hist[0].t >= STILL_MS - 300) {
      const spread = Math.max(...a.map((_, i) => Math.max(...hist.map((h) => h.a[i])) - Math.min(...hist.map((h) => h.a[i]))));
      if (spread < STILL_DEG) return a;
    }
  }
  throw new Error('timed out waiting for this position');
}

async function main() {
  await new Promise((r) => ws.on('open', r));
  while (!last) await sleep(100);
  console.log('Connected. Arm should be limp (torque off). Nothing here moves the arm.\n');
  let prev = angles();
  const startFk = await fk(prev);
  for (let n = 0; n < STEPS_RUN.length; n++) {
    const s = STEPS_RUN[n];
    console.log('[' + (n + 1) + '/' + STEPS_RUN.length + '] ' + s.text);
    console.log('        Move it there and hold still for 3 seconds...');
    const a = await waitStill(prev, s.kind);
    const p = await fk(a);
    process.stdout.write('\x07');
    if (s.kind === 'check') {
      const before = Math.atan2(startFk.y, startFk.x) * 180 / Math.PI, after = Math.atan2(p.y, p.x) * 180 / Math.PI;
      const dJ1 = a[0] - prev[0];
      let dTool = after - before; if (dTool > 180) dTool -= 360; if (dTool < -180) dTool += 360;
      const ok = dJ1 > 0 && dTool < 0;
      results[s.key] = { j1_before: prev[0], j1_after: a[0], tool_heading_change_deg: dTool, matches_expected: ok };
      console.log('        J1 ' + f1(prev[0]) + ' -> ' + f1(a[0]) + ' (change ' + f1(dJ1) + '), tool heading change ' + f1(dTool) + ' deg');
      console.log(ok ? '        OK: clockwise rotation = J1 up, tool heading down. Matches the new URDF.\n'
                     : '        !! UNEXPECTED: clockwise did not give J1 up / heading down. Tell Claude before continuing.\n');
    } else {
      const warn = a.map((v, i) => (v < LIMITS[i][0] - 2 || v > LIMITS[i][1] + 2) ? 'J' + (i + 1) + ' outside limit' : null).filter(Boolean);
      results[s.key] = { jointAngles: a.map((v) => +v.toFixed(2)), x: +p.x.toFixed(1), y: +p.y.toFixed(1), z: +p.z.toFixed(1), warnings: warn };
      console.log('        RECORDED  XYZ=(' + f1(p.x) + ', ' + f1(p.y) + ', ' + f1(p.z) + ')  J=[' + a.map(f1).join(', ') + ']' + (warn.length ? '   WARNING: ' + warn.join(', ') : '') + '\n');
    }
    prev = a;
  }
  const file = path.join(os.homedir(), 'taught-positions-' + new Date().toISOString().replace(/[:T]/g, '-').slice(0, 16) + '.json');
  fs.writeFileSync(file, JSON.stringify({ taughtAt: new Date().toISOString(), tcp: 'mount face (no end tool detected)', urdf: 'Ben 013a1a9', positions: results }, null, 2));
  console.log('Saved to ' + file + '\nSUMMARY');
  for (const [k, v] of Object.entries(results)) if (v.x !== undefined) console.log('  ' + k.padEnd(18) + 'X=' + String(v.x).padStart(7) + '  Y=' + String(v.y).padStart(7) + '  Z=' + String(v.z).padStart(7));
  process.exit(0);
}
main().catch((e) => { console.log('\nERROR: ' + e.message); process.exit(1); });
