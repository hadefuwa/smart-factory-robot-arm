/* Smart Factory 2 – line overview (index.html).
 *
 * Read-only polling of the Pi backend plus five operator writes:
 *   HMI Start / Stop / Fault reset / System reset / Confirm reset -> 400 ms pulse on the DB123 bit
 *                                                (as the HMI does; System reset asks to confirm)
 *   Robot arm stop                            -> POST /api/robot-arm/stop (stopAll, no motion)
 *   Conveyor / linear overrides               -> DB123 write-bit, locked while the line is running
 *
 * Production figures come only from the OEE logger (/api/oee/*). /api/smart-factory is
 * not used: its efficiency / uptime / quality numbers are placeholders.
 */
(() => {
  const $ = (id) => document.getElementById(id);
  const PULSE_MS = 400;

  // Sequence_V2 (FB21) states, since 2026-12-01 (Software/PLC Programming/FB19 - Sequence.md).
  // Main path 0–14, then 19 at the end of a batch; side branches: 15–18 quarantine / inspection,
  // 20–21 a failed cube back to the hopper.
  const SEQ = [
    ['Reset', 'Clean slate – waiting for Start'],
    ['Dump hopper', 'Linear actuator tips a batch onto conveyor 1'],
    ['Gantry home', 'Gantry to position 1, waiting for a cube'],
    ['Camera', 'Classifying the cube: yellow, purple or metal'],
    ['Vacuum on', 'Plunger down, vacuum on'],
    ['Pick cube', 'Plunger raising the gripped cube'],
    ['Gantry to conveyor 2', 'Carrying the cube to conveyor 2'],
    ['Drop on conveyor 2', 'Releasing onto conveyor 2'],
    ['Material detect', 'IO-Link inductive sensor: steel or aluminium'],
    ['Inspect or sort?', '5th / 10th cube or camera fault goes for inspection'],
    ['Robot to pickup', 'Robot goes to the end of conveyor 2'],
    ['Grip cube', 'End effector on, cube held'],
    ['Robot to pallet', 'Carrying the cube to its pallet bay'],
    ['Drop in pallet bay', 'End effector off, cube in its bay'],
    ['Cube finished', 'Flags cleared, robot home – next cube or batch complete'],
    ['Robot to quarantine', 'Carrying the cube to the quarantine zone'],
    ['Wait for inspection', 'Waiting for the operator pass / fail on the HMI'],
    ['Pass: re-grip', 'Passed – picking the cube up again for its pallet bay'],
    ['Fail: re-grip', 'Failed – picking the cube up again for the hopper'],
    ['Batch complete', 'Pallet full – press Confirm reset to start a new batch'],
    ['Robot to hopper', 'Carrying the failed cube back to the hopper'],
    ['Drop in hopper', 'End effector off, cube back in the hopper'],
  ];
  const SIDE = [15, 16, 17, 18, 20, 21];   // drawn as side branches (not part of the main run)
  const BRANCH_FROM = 11;                  // the branches leave the main path after Grip cube
  const STATE_META = {
    running: { label: 'Running', icon: 'play_circle' },
    idle: { label: 'Idle', icon: 'hourglass_empty' },
    fault: { label: 'Fault', icon: 'error' },
    stopped: { label: 'Stopped', icon: 'pause_circle' },
    offline: { label: 'Offline', icon: 'cloud_off' },
  };
  const CLASSES = [
    ['steel', 'Steel', '--steel'], ['aluminium', 'Aluminium', '--alu'],
    ['yellow', 'Yellow plastic', '--yellow'], ['purple', 'Purple plastic', '--purple'],
    ['metal', 'Metal (unsplit)', '--metal'], ['unknown', 'Unclassified', '--unknown'],
  ];
  const CLASS_BY_KEY = Object.fromEntries(CLASSES.map((c) => [c[0], c]));

  const S = {
    period: 'today', db: null, io: null, oee: null, plc: null, cam: null, arm: null, armPose: null,
    edge: null, iol: null, trend: null, lastSeq: 0, feed: [], fails: 0, skew: 0,
  };

  // ---------------------------------------------------------------- helpers
  async function getJSON(url, opts) {
    const r = await fetch(url, Object.assign({ cache: 'no-store' }, opts));
    if (!r.ok) throw new Error(`${url}: ${r.status}`);
    return r.json();
  }
  const post = (url, body) => getJSON(url, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}),
  });
  // Pi time (s). The browser's clock may differ from the Pi's (PLC-synced) clock.
  const piNow = () => Date.now() / 1000 + S.skew;
  const pct = (v) => (v == null ? '–' : `${(v * 100).toFixed(1)}%`);
  const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
  const clock = (ts) => new Date(ts * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
  function dur(s) {
    if (s == null || !isFinite(s)) return '–';
    s = Math.max(0, Math.round(s));
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
    if (h) return `${h}h ${String(m).padStart(2, '0')}m`;
    if (m) return `${m}m ${String(sec).padStart(2, '0')}s`;
    return `${sec}s`;
  }
  function setText(id, v) { const el = $(id); if (el && el.textContent !== String(v)) el.textContent = v; }
  function toast(msg, bad) {
    const t = document.createElement('div');
    t.className = `toast${bad ? ' bad' : ''}`;
    t.innerHTML = `<i class="mi">${bad ? 'error' : 'check_circle'}</i><span>${esc(msg)}</span>`;
    $('toasts').appendChild(t);
    setTimeout(() => t.remove(), 3200);
  }

  window.addEventListener('sf2-theme', () => renderChart());

  // ---------------------------------------------------------------- static scaffolding
  $('track').innerHTML = SEQ.map((s, i) => `<i data-i="${i}" title="State ${i}: ${s[0]}"${SIDE.includes(i) ? ' class="q"' : ''}></i>`).join('');
  $('trackLbls').innerHTML = SEQ.map((_, i) => `<span>${i}</span>`).join('');

  // ---------------------------------------------------------------- line status
  function renderStatus() {
    const db = S.db && S.db.tags, oee = S.oee;
    const st = oee ? oee.current_state || 'offline' : 'offline';
    const meta = STATE_META[st] || STATE_META.offline;
    $('stateTile').dataset.s = st;
    setText('stateIcon', meta.icon);
    setText('stateName', meta.label);
    if (oee && oee.current_state_since) {
      setText('stateSince', `for ${dur(piNow() - oee.current_state_since)} · since ${clock(oee.current_state_since)}`);
    }

    let why = '';
    if (!S.plc || !S.plc.connected) why = 'PLC not reachable';
    else if (db && !db.system_safety_ok) why = 'E-stop pressed or safety circuit open';
    else if (db && db.pallet_full) why = 'Pallet full – press Confirm reset to start a new batch';
    else if (db && db.system_active_fault) why = 'PLC reports an active fault';
    else if (db && db.gantry_home_error) why = 'Gantry homing error';
    setText('stateWhy', st === 'running' ? '' : why);

    const cur = db ? Number(db.system_state) : null;
    if (cur != null && SEQ[cur]) {
      setText('seqNo', `State ${cur}`);
      setText('seqName', SEQ[cur][0]);
      setText('seqDesc', SEQ[cur][1]);
    } else {
      setText('seqNo', 'State –'); setText('seqName', db ? `Unknown state ${db.system_state}` : '—'); setText('seqDesc', '');
    }
    const inBranch = cur != null && SIDE.includes(cur);
    $('track').querySelectorAll('i').forEach((el) => {
      const i = Number(el.dataset.i);
      let done = false;
      if (cur != null && cur > 0) {
        if (inBranch) {
          // main path done up to Grip cube; earlier branch steps done
          done = SIDE.includes(i) ? SIDE.indexOf(i) < SIDE.indexOf(cur) : i <= BRANCH_FROM;
          if ((cur === 18 || cur > 19) && i === 17) done = false;   // fail path skips Pass: re-grip
        } else {
          done = !SIDE.includes(i) && i < cur;
        }
      }
      el.classList.toggle('done', done);
      el.classList.toggle('now', i === cur);
    });

    const flags = [];
    if (db) {
      flags.push([db.system_startup_completed, 'Start-up complete', 'Start-up not complete']);
      flags.push([db.system_safety_ok, 'Safety OK', 'Safety circuit open']);
      flags.push([!db.system_active_fault, 'No PLC faults', 'PLC fault active']);
      flags.push([db.robot_enable, 'Robot arm enabled', 'Robot arm disabled (manual placing)']);
      if (db.cube_in_quarantine) flags.push([false, 'Cube in quarantine', 'Cube in quarantine – inspect on HMI']);
    }
    $('flags').innerHTML = flags.map(([ok, a, b]) => `<span class="flag ${ok ? 'ok' : 'bad'}"><i class="dot"></i>${esc(ok ? a : b)}</span>`).join('');
  }

  // ---------------------------------------------------------------- subsystems
  const SUB_LINK = {
    'Robot arm': '/robot-arm.html', Vision: '/vision.html', PLC: '/plc-setup.html', Gantry: '/plc-diagnostics.html',
    Conveyors: '/plc-diagnostics.html', Safety: '/plc-diagnostics.html', 'IO-Link': '/io-link.html', 'Edge Pi': '/edge-device-stats.html',
  };
  function sub(icon, name, level, value, detail) {
    return `<a class="sub" href="${SUB_LINK[name] || '#'}" data-l="${level}"><div class="h"><i class="mi">${icon}</i>${esc(name)}</div>
      <div class="v">${esc(value)}</div><div class="d" title="${esc(detail)}">${esc(detail)}</div><i class="mi chev">chevron_right</i></a>`;
  }
  function renderSubs() {
    const db = S.db && S.db.tags, io = S.io, cards = [];

    // Robot arm (RB3, via the bridge)
    if (!S.arm) cards.push(sub('precision_manufacturing', 'Robot arm', 'off', 'NO DATA', '—'));
    else {
      const col = S.arm.plc_auto && S.arm.plc_auto.collision;
      const p = S.armPose;
      const pose = p ? `(${(+p.x).toFixed(1)}, ${(+p.y).toFixed(1)}, ${(+p.z).toFixed(1)})` : '—';
      if (!S.arm.connected) cards.push(sub('precision_manufacturing', 'Robot arm', 'bad', 'OFFLINE', 'bridge not connected'));
      else if (col) cards.push(sub('precision_manufacturing', 'Robot arm', 'bad', 'COLLISION', pose));
      else if (db && !db.robot_enable) cards.push(sub('precision_manufacturing', 'Robot arm', 'warn', 'DISABLED', pose));
      else cards.push(sub('precision_manufacturing', 'Robot arm', 'ok', 'READY', pose));
    }

    // Vision (camera)
    const cam = S.cam;
    if (!cam) cards.push(sub('visibility', 'Vision', 'off', 'NO DATA', '—'));
    else {
      const age = cam.last_frame_time ? piNow() - cam.last_frame_time : null;
      const res = cam.resolution ? `${cam.resolution.width}×${cam.resolution.height}` : '';
      if (!cam.connected) cards.push(sub('visibility', 'Vision', 'bad', 'NO CAMERA', 'camera not connected'));
      else if (age == null || age > 5) cards.push(sub('visibility', 'Vision', 'warn', 'NO FRAMES', `${res} · last frame ${age == null ? 'never' : dur(age) + ' ago'}`));
      else cards.push(sub('visibility', 'Vision', 'ok', 'ACTIVE', `${res} · frame ${age.toFixed(1)} s ago`));
    }

    // PLC
    if (!S.plc) cards.push(sub('memory', 'PLC', 'off', 'NO DATA', '—'));
    else cards.push(sub('memory', 'PLC', S.plc.connected ? 'ok' : 'bad', S.plc.connected ? 'CONNECTED' : 'DISCONNECTED',
      `${S.plc.ip || ''}${S.plc.last_error ? ' · ' + S.plc.last_error : ''}`));

    // Gantry
    if (!db) cards.push(sub('open_with', 'Gantry', 'off', 'NO DATA', '—'));
    else {
      const pos = `pos ${(+db.gantry_current_position).toFixed(1)} → ${(+db.gantry_target_position).toFixed(1)}`;
      if (!db.gantry_power_ok) cards.push(sub('open_with', 'Gantry', 'bad', 'NO POWER', pos));
      else if (db.gantry_home_error) cards.push(sub('open_with', 'Gantry', 'bad', 'HOME ERROR', pos));
      else if (db.gantry_busy) cards.push(sub('open_with', 'Gantry', 'ok', 'MOVING', pos));
      else cards.push(sub('open_with', 'Gantry', 'ok', 'READY', pos));
    }

    // Conveyors (Q1.0 / Q1.1)
    if (!io || !io.outputs) cards.push(sub('conveyor_belt', 'Conveyors', 'off', 'NO DATA', '—'));
    else {
      const c1 = !!io.outputs['Q1.0'], c2 = !!io.outputs['Q1.1'];
      cards.push(sub('conveyor_belt', 'Conveyors', c1 || c2 ? 'ok' : 'warn', c1 || c2 ? 'RUNNING' : 'STOPPED',
        `C1 ${c1 ? 'on' : 'off'} · C2 ${c2 ? 'on' : 'off'}`));
    }

    // Safety
    if (!io || !io.inputs || !db) cards.push(sub('health_and_safety', 'Safety', 'off', 'NO DATA', '—'));
    else {
      const a = !!io.inputs['I0.0'], b = !!io.inputs['I0.1'], ok = a && b && db.system_safety_ok;
      cards.push(sub('health_and_safety', 'Safety', ok ? 'ok' : 'bad', ok ? 'OK' : 'E-STOP',
        `E-stop ch1 ${a ? 'closed' : 'OPEN'} · ch2 ${b ? 'closed' : 'OPEN'}`));
    }

    // IO-Link master
    if (!S.iol) cards.push(sub('settings_input_component', 'IO-Link', 'off', 'NO DATA', '—'));
    else {
      const act = (S.iol.ports || []).filter((p) => p.mode === 'IO-Link');
      cards.push(sub('settings_input_component', 'IO-Link', act.length ? 'ok' : 'warn',
        `${act.length} DEVICE${act.length === 1 ? '' : 'S'}`, act.map((p) => `P${p.port} ${p.name}`).join(' · ') || 'no devices'));
    }

    // Edge Pi
    const e = S.edge;
    if (!e) cards.push(sub('developer_board', 'Edge Pi', 'off', 'NO DATA', '—'));
    else {
      const t = e.temperatureCelsius, lvl = t >= 80 ? 'bad' : t >= 75 ? 'warn' : 'ok';
      const mem = e.memory ? Math.round(100 * e.memory.usedMB / e.memory.totalMB) : null;
      cards.push(sub('developer_board', 'Edge Pi', lvl, t != null ? `${t.toFixed(1)} °C` : 'OK',
        `load ${e.cpu ? e.cpu.load1.toFixed(2) : '–'} · mem ${mem}% · up ${dur(e.uptimeSeconds)}`));
    }
    $('subs').innerHTML = cards.join('');
  }

  // ---------------------------------------------------------------- OEE + production
  function setBar(id, v) { $(id).style.width = `${v == null ? 0 : Math.max(0, Math.min(1, v)) * 100}%`; }
  function renderOEE() {
    const o = S.oee;
    if (!o) return;
    setText('oeeVal', o.oee == null ? '–' : `${Math.round(o.oee * 100)}%`);
    const C = 2 * Math.PI * 52;
    $('ringArc').setAttribute('stroke-dasharray', `${(o.oee || 0) * C} ${C}`);
    $('ringArc').style.opacity = o.oee ? 1 : 0;
    setText('fA', pct(o.availability)); setBar('bA', o.availability);
    setText('fP', pct(o.performance)); setBar('bP', o.performance);
    setText('fQ', pct(o.quality)); setBar('bQ', o.quality);
    setText('perfHint', `ideal ${o.ideal_cycle_s || 10} s per cube`);

    setText('kTotal', o.total_cubes);
    setText('kTotalS', `run time ${dur(o.run_time_s)}`);
    setText('kGood', o.good_cubes);
    setText('kGoodS', o.total_cubes ? `${Math.round(100 * o.good_cubes / o.total_cubes)}% of cubes` : ' ');
    setText('kRej', o.rejected_cubes);
    setText('kRejS', `${o.camera_rejects} camera · ${o.quarantine_fail} quarantine`);
    setText('kRate', o.cubes_per_minute != null ? (+o.cubes_per_minute).toFixed(1) : '–');
    $('kCycle').innerHTML = o.avg_cycle_time_s == null ? '–' : `${(+o.avg_cycle_time_s).toFixed(1)}<small>s</small>`;

    const label = { today: 'today', month: 'this month', all: 'all time' }[S.period];
    setText('mixPeriod', label); setText('fqPeriod', label);

    // material mix
    const bc = o.by_class || {};
    const shown = CLASSES.filter(([k], i) => i < 4 || (bc[k] && bc[k].total));
    const total = shown.reduce((n, [k]) => n + ((bc[k] && bc[k].total) || 0), 0);
    $('mixBar').innerHTML = total ? shown.filter(([k]) => bc[k] && bc[k].total)
      .map(([k, name, v]) => `<i style="flex-grow:${bc[k].total};background:var(${v})" title="${esc(name)}: ${bc[k].total}"></i>`).join('') : '';
    $('mixLegend').innerHTML = shown.map(([k, name, v]) => {
      const c = bc[k] || { total: 0, rejected: 0 };
      return `<div class="mix-item"><i class="sw" style="background:var(${v})"></i><span>${esc(name)}${c.rejected ? ` <span class="r">${c.rejected} rej.</span>` : ''}</span>
        <b class="n num">${c.total}</b><span class="p num">${total ? Math.round(100 * c.total / total) + '%' : ''}</span></div>`;
    }).join('') + (total ? '' : '<div class="empty-note">No cubes finished in this period yet.</div>');

    // state time
    const t = o.state_time_s || {};
    $('times').innerHTML = ['running', 'idle', 'fault', 'stopped', 'offline'].map((k) =>
      `<div><small><i class="st-${k}" style="width:8px;height:8px;border-radius:2px;display:inline-block"></i>${STATE_META[k].label}</small><b class="num">${dur(t[k] || 0)}</b></div>`).join('');

    // faults & quality
    const db = S.db && S.db.tags;
    const fault = db && (db.system_active_fault || !db.system_safety_ok);
    $('fq').innerHTML = `
      <div class="wide ${fault ? 'bad' : 'ok'}"><i class="mi">${fault ? 'error' : 'verified'}</i><b style="font-size:14px">${
        !db ? 'PLC data unavailable' : !db.system_safety_ok ? 'Safety circuit open' : db.system_active_fault ? 'PLC fault active' : 'No active faults'}</b></div>
      <div><small>Quality</small><b>${pct(o.quality)}</b></div>
      <div><small>Fault time</small><b>${dur(t.fault || 0)}</b></div>
      <div><small>Camera rejects</small><b>${o.camera_rejects}</b></div>
      <div><small>Aborted cycles</small><b>${o.aborted_cubes || 0}</b></div>
      <div><small>Quarantine pass</small><b>${o.quarantine_pass}</b></div>
      <div><small>Quarantine fail</small><b>${o.quarantine_fail}</b></div>`;
  }

  // ---------------------------------------------------------------- pallet + overrides
  function renderPallet() {
    const db = S.db && S.db.tags;
    if (!db) return;
    const cells = [];
    let n = 0;
    for (let r = 1; r <= 4; r++) (db[`pallet_row${r}`] || []).forEach((v, c) => {
      if (v) n++;
      cells.push(`<i class="${v ? 'full' : ''}" title="Row ${r}, bay ${c + 1}: ${v ? 'occupied' : 'empty'}">${r}.${c + 1}</i>`);
    });
    $('pallet').innerHTML = cells.join('');
    setText('palletCount', `${n} / ${cells.length} filled`);
    setText('palletState', db.pallet_full ? 'Pallet full – confirm reset' : 'Pallet has space');
    setText('quarState', db.cube_in_quarantine ? 'Cube in quarantine' : `${db.quarantined_count || 0} quarantined`);
  }

  function renderOverrides() {
    const db = S.db && S.db.tags;
    const running = S.oee && S.oee.current_state === 'running';
    $('ovrLock').innerHTML = '<i class="mi" style="font-size:14px">lock</i>Locked: line running';
    $('ovrLock').classList.toggle('show', !!running);
    setText('ovrNote', running
      ? 'Stop the line to use the overrides, so nothing is jogged mid-cycle.'
      : 'Writes straight to DB123. Switches follow the PLC, so they also show changes made from the HMI.');
    document.querySelectorAll('[data-override]').forEach((el) => {
      if (el.dataset.busy) return;
      if (db && el.dataset.override in db) el.checked = !!db[el.dataset.override];
      el.disabled = !db || (running && !el.checked);   // can always switch an active override OFF
    });
  }
  document.querySelectorAll('[data-override]').forEach((el) => el.addEventListener('change', async () => {
    const tag = el.dataset.override, val = el.checked;
    el.dataset.busy = '1'; el.disabled = true;
    try {
      await post('/api/plc/db123/write-bit', { tag, value: val });
      toast(`${el.closest('.ovr').firstElementChild.textContent} override ${val ? 'on' : 'off'}`);
    } catch (e) {
      el.checked = !val;
      toast('Override write failed – check the PLC connection', true);
    } finally {
      delete el.dataset.busy; el.disabled = false;
    }
  }));

  // ---------------------------------------------------------------- controls
  document.querySelectorAll('[data-pulse]').forEach((btn) => btn.addEventListener('click', async () => {
    const tag = btn.dataset.pulse;
    if (btn.dataset.confirm && !window.confirm(btn.dataset.confirm)) return;
    btn.disabled = true;
    try {
      await post('/api/plc/db123/write-bit', { tag, value: true });
      toast(`${btn.dataset.label} sent`);
      setTimeout(() => post('/api/plc/db123/write-bit', { tag, value: false }).catch(() => toast(`Failed to release ${tag}`, true)), PULSE_MS);
    } catch (e) {
      toast(`${btn.dataset.label} failed – check the PLC connection`, true);
    } finally {
      setTimeout(() => { btn.disabled = false; }, PULSE_MS + 100);
    }
  }));
  $('estopBtn').addEventListener('click', async () => {
    try {
      const r = await post('/api/robot-arm/stop');
      toast(r.success ? 'Robot arm stopped' : 'Robot arm stop not confirmed', !r.success);
    } catch (e) {
      toast('Robot arm stop failed – use the physical E-stop', true);
    }
  });

  // ---------------------------------------------------------------- trend chart
  function renderChart() {
    const tr = S.trend, svg = $('chartSvg');
    if (!tr || !tr.series) return;
    const W = svg.clientWidth || 600, H = 170, padL = 26, padB = 20, padT = 8;
    const series = tr.series.slice(1);          // point i = cubes in the minute before t
    const n = series.length;
    const max = Math.max(2, ...series.map((p) => p.cubes));
    const yMax = max <= 4 ? max : Math.ceil(max / 2) * 2;
    const cw = (W - padL) / n, bw = Math.max(2, cw - 2);
    const y = (v) => padT + (H - padT - padB) * (1 - v / yMax);
    let g = '<g class="grid">';
    [0, yMax / 2, yMax].forEach((v) => { g += `<line x1="${padL}" x2="${W}" y1="${y(v)}" y2="${y(v)}"/>`; });
    g += '</g><g class="axis">';
    [0, yMax / 2, yMax].forEach((v) => { g += `<text x="${padL - 6}" y="${y(v) + 3.5}" text-anchor="end">${Number.isInteger(v) ? v : v.toFixed(1)}</text>`; });
    [[0, '-60m'], [0.25, '-45m'], [0.5, '-30m'], [0.75, '-15m'], [1, 'now']].forEach(([f, l]) => {
      g += `<text x="${padL + f * (W - padL)}" y="${H - 4}" text-anchor="${f === 0 ? 'start' : f === 1 ? 'end' : 'middle'}">${l}</text>`;
    });
    g += '</g>';
    series.forEach((p, i) => {
      const x = padL + i * cw + (cw - bw) / 2, h = y(0) - y(p.cubes);
      g += `<g class="col" data-i="${i}"><rect class="hit" x="${padL + i * cw}" y="${padT}" width="${cw}" height="${H - padT - padB}"/>`;
      if (p.cubes > 0) g += `<rect class="b" x="${x}" y="${y(p.cubes)}" width="${bw}" height="${h}" rx="${Math.min(3, bw / 2)}"/>`;
      g += '</g>';
    });
    svg.innerHTML = g;
    const total = series.reduce((a, p) => a + p.cubes, 0);
    setText('trendNote', `cubes finished per minute · ${total} in the last hour`);

    const tip = $('tip');
    svg.querySelectorAll('g.col').forEach((el) => {
      el.addEventListener('mouseenter', () => {
        const p = series[+el.dataset.i];
        const from = new Date((p.t - 60) * 1000), to = new Date(p.t * 1000);
        const f = (d) => d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
        tip.innerHTML = `<b>${p.cubes}</b> cube${p.cubes === 1 ? '' : 's'} · ${f(from)}–${f(to)}`;
        const x = padL + (+el.dataset.i + 0.5) * cw;
        tip.style.left = `${Math.min(Math.max(x, 70), W - 70)}px`;
        tip.style.top = `${y(p.cubes) - 6}px`;
        tip.style.opacity = 1;
      });
      el.addEventListener('mouseleave', () => { tip.style.opacity = 0; });
    });

    // state strip
    const span = tr.to - tr.from;
    let html = '', cursor = tr.from;
    (tr.timeline || []).forEach((s) => {
      if (s.start > cursor + 1) html += `<i style="flex-grow:${s.start - cursor}" title="no data"></i>`;
      html += `<i class="st-${s.state}" style="flex-grow:${Math.max(0.001, s.end - s.start)}" title="${STATE_META[s.state] ? STATE_META[s.state].label : s.state}: ${clock(s.start)}–${clock(s.end)} (${dur(s.end - s.start)})"></i>`;
      cursor = Math.max(cursor, s.end);
    });
    if (tr.to > cursor + 1) html += `<i style="flex-grow:${tr.to - cursor}"></i>`;
    $('strip').innerHTML = span > 0 ? html : '';
  }
  window.addEventListener('resize', () => { clearTimeout(renderChart.t); renderChart.t = setTimeout(renderChart, 120); });

  // ---------------------------------------------------------------- activity feed
  function feedLine(ev) {
    const t = `<time>${clock(ev.ts).slice(0, 5)}</time>`;
    if (ev.type === 'cube') {
      const c = CLASS_BY_KEY[ev.class] || CLASS_BY_KEY.unknown;
      let txt = `${esc(c[1])} cube`;
      if (ev.good) txt += ev.quarantine === 'pass' ? ' · <span class="x">quarantine pass</span>' : ' · good';
      else txt += ` · <span class="rej">${ev.reason === 'camera_reject' ? 'camera reject' : ev.reason === 'quarantine_fail' ? 'quarantine fail' : 'rejected'}</span>`;
      if (ev.cycle_time_s) txt += ` <span class="x">${(+ev.cycle_time_s).toFixed(1)} s</span>`;
      return `<li>${t}<i class="sw" style="background:var(${c[2]})"></i><span>${txt}</span></li>`;
    }
    if (ev.type === 'state') {
      const m = STATE_META[ev.state] || { label: ev.state };
      return `<li>${t}<i class="sw st-${esc(ev.state)}"></i><span>Line ${esc(m.label.toLowerCase())}${ev.plc_state != null ? ` <span class="x">(State ${ev.plc_state})</span>` : ''}</span></li>`;
    }
    if (ev.type === 'cube_aborted') return `<li>${t}<i class="mi" style="font-size:14px;color:var(--ink-3)">undo</i><span>Cycle aborted <span class="x">(State ${ev.plc_state})</span></span></li>`;
    if (ev.type === 'service_start') return `<li>${t}<i class="mi" style="font-size:14px;color:var(--ink-3)">power_settings_new</i><span class="x">Pi service started</span></li>`;
    if (ev.type === 'clock_jump') return `<li>${t}<i class="mi" style="font-size:14px;color:var(--warn-ink)">update</i><span class="x">Clock adjusted</span></li>`;
    return '';
  }
  async function pollEvents() {
    const types = 'type=state,cube,cube_aborted,service_start,clock_jump';
    const url = S.lastSeq
      ? `/api/oee/events?after_seq=${S.lastSeq}&limit=500&${types}`
      : `/api/oee/events?since=${Date.now() / 1000 - 24 * 3600}&limit=10000&${types}`;
    const r = await getJSON(url);
    if (r.events && r.events.length) {
      S.feed = S.feed.concat(r.events).slice(-30);
      $('feed').innerHTML = S.feed.slice().reverse().map(feedLine).join('');
    } else if (!S.lastSeq) {
      $('feed').innerHTML = '<li><span></span><span></span><span class="x">Nothing logged in the last 24 h.</span></li>';
    }
    if (r.last_seq) S.lastSeq = Math.max(S.lastSeq, r.last_seq);
  }

  // ---------------------------------------------------------------- polling
  function online(ok) {
    S.fails = ok ? 0 : S.fails + 1;
    const bad = S.fails >= 2;
    $('banner').classList.toggle('show', bad);
    setText('bannerText', 'Lost contact with the Raspberry Pi backend – values below are stale.');
  }
  const keep = (p, f) => p.then(f).catch(() => {});

  async function fast() {          // 1 s: PLC tags & I/O
    const res = await Promise.allSettled([
      getJSON('/api/plc/db123/read').then((d) => { S.db = d.success && d.tags ? d : null; }),
      getJSON('/api/plc/io/read').then((d) => { S.io = d.success === false ? null : d; }),
    ]);
    online(res.some((r) => r.status === 'fulfilled'));
    renderStatus(); renderSubs(); renderPallet(); renderOverrides();
  }
  async function medium() {        // 2 s: OEE + subsystems
    await Promise.allSettled([
      keep(getJSON(`/api/oee/summary?period=${S.period}`), (d) => { if (d.success) { S.oee = d; S.skew = d.generated_at - Date.now() / 1000; } }),
      keep(getJSON('/api/plc/status'), (d) => { S.plc = d; }),
      keep(getJSON('/api/camera/status'), (d) => { S.cam = d; }),
      keep(getJSON('/api/robot-arm/status'), (d) => { S.arm = d; }),
      keep(getJSON('/api/data'), (d) => { S.armPose = d.robot && d.robot.pose; }),
      keep(getJSON('/api/edge-device-stats'), (d) => { S.edge = d; }),
    ]);
    renderOEE(); renderStatus(); renderSubs(); renderOverrides();
  }
  async function slow() {          // 15 s: trend + IO-Link
    await Promise.allSettled([
      keep(getJSON('/api/oee/trend?minutes=61&points=62&window=60'), (d) => { if (d.success) S.trend = d; }),
      keep(getJSON('/api/io-link/status'), (d) => { S.iol = d; }),
    ]);
    renderChart(); renderSubs();
  }
  function loop(fn, ms) {
    const run = async () => { if (!document.hidden) { try { await fn(); } catch (e) { /* shown via link badge */ } } setTimeout(run, ms); };
    run();
  }

  $('periodSeg').addEventListener('click', (e) => {
    const b = e.target.closest('button[data-period]');
    if (!b || b.dataset.period === S.period) return;
    S.period = b.dataset.period;
    $('periodSeg').querySelectorAll('button').forEach((x) => x.classList.toggle('on', x === b));
    S.oee = null;
    medium();
  });

  loop(fast, 1000);
  loop(medium, 2000);
  loop(slow, 15000);
  loop(pollEvents, 3000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) { fast(); medium(); slow(); } });

  if ('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js').catch(() => {});
})();
