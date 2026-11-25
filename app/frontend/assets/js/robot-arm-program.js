/**
 * Robot Arm "Program" tab — drag-and-drop sequence builder.
 *
 * A program is a tree of blocks. Loop blocks hold a child list. The runner
 * walks the tree one block at a time and awaits each backend call, so a move
 * finishes before the next block starts.
 *
 * Backend endpoints used (all already exist):
 *   POST /api/robot-arm/home            -> go to the PLC home waypoint
 *   POST /api/robot-arm/move-xyz        -> straight-line move (blocks until done)
 *   POST /api/robot-arm/move            -> single joint { joint, angle }
 *   POST /api/robot-arm/command         -> passthrough (end-tool commands)
 *   POST /api/robot-arm/stop            -> stop all joints
 *   POST /api/robot-arm/manual-override -> pause PLC auto-move while we run
 */
(function () {
  'use strict';

  var STORAGE_KEY = 'sf2.robotArm.program.v1';

  // ── block catalogue ──────────────────────────────────────────────────────
  // fields: { key, label, type:'number'|'select', def, min, max, step, options }
  var BLOCKS = {
    home: {
      label: 'Home', icon: 'home', cat: 'motion',
      fields: [{ key: 'speed', label: 'Speed mm/s', def: 20, min: 1, max: 200, step: 1 }],
      summary: function (p) { return 'Go to home position @ ' + p.speed + ' mm/s'; }
    },
    moveTo: {
      label: 'Move To XYZ', icon: 'open_with', cat: 'motion',
      fields: [
        { key: 'x', label: 'X mm', def: 0, step: 0.1 },
        { key: 'y', label: 'Y mm', def: -100, step: 0.1 },
        { key: 'z', label: 'Z mm', def: 90, step: 0.1 },
        { key: 'speed', label: 'Speed mm/s', def: 20, min: 1, max: 200, step: 1 }
      ],
      summary: function (p) { return 'X ' + p.x + '  Y ' + p.y + '  Z ' + p.z + '  @ ' + p.speed + ' mm/s'; }
    },
    moveToPos: {
      label: 'Move To Position', icon: 'pin_drop', cat: 'motion',
      fields: [
        { key: 'name', label: 'Position', type: 'select', def: 'pickup', options: function () { return positionOptions(); } },
        { key: 'speed', label: 'Speed mm/s', def: 20, min: 1, max: 200, step: 1 }
      ],
      summary: function (p) { return 'Routed move to ' + positionLabel(p.name) + ' @ ' + p.speed + ' mm/s'; }
    },
    moveJoint: {
      label: 'Move Joint', icon: 'rotate_right', cat: 'motion',
      fields: [
        { key: 'joint', label: 'Joint', def: 1, min: 1, max: 6, step: 1 },
        { key: 'angle', label: 'Angle °', def: 0, min: -180, max: 180, step: 1 }
      ],
      summary: function (p) { return 'Joint ' + p.joint + ' → ' + p.angle + '°'; }
    },
    gripperOpen: {
      label: 'Gripper Open', icon: 'back_hand', cat: 'tool',
      fields: [],
      summary: function () { return 'Open to the calibrated Open angle (Gripper section)'; }
    },
    gripperClose: {
      label: 'Gripper Close', icon: 'pan_tool', cat: 'tool',
      fields: [],
      summary: function () { return 'Close to the calibrated Closed angle (Gripper section)'; }
    },
    wait: {
      label: 'Wait', icon: 'timer', cat: 'flow',
      fields: [{ key: 'seconds', label: 'Seconds', def: 1, min: 0, max: 600, step: 0.1 }],
      summary: function (p) { return 'Pause ' + p.seconds + ' s'; }
    },
    repeat: {
      label: 'Repeat', icon: 'repeat', cat: 'flow', container: true,
      fields: [{ key: 'times', label: 'Times', def: 3, min: 1, max: 9999, step: 1 }],
      summary: function (p) { return 'Run the blocks inside ' + p.times + ' times'; }
    },
    forever: {
      label: 'Repeat Forever', icon: 'all_inclusive', cat: 'flow', container: true,
      fields: [],
      summary: function () { return 'Loop until you press Stop'; }
    },
    comment: {
      label: 'Comment', icon: 'notes', cat: 'flow',
      fields: [{ key: 'text', label: 'Note', def: '', type: 'text' }],
      summary: function (p) { return p.text || 'Note (does nothing)'; }
    }
  };

  var PALETTE_GROUPS = [
    { title: 'Motion', cat: 'motion' },
    { title: 'Gripper / Tool', cat: 'tool' },
    { title: 'Timing & Loops', cat: 'flow' }
  ];

  // ── state ────────────────────────────────────────────────────────────────
  var program = [];            // root list of blocks
  var nextId = 1;
  var running = false;
  var stopRequested = false;
  var activeId = null;
  var dragInfo = null;         // { kind:'new', type } | { kind:'move', id }
  var runLogLines = [];

  function el(id) { return document.getElementById(id); }

  // Gripper calibration is saved on the Pi by the Gripper section of this page.
  // Read it at run time so the blocks follow any recalibration.
  async function getGripCal() {
    try {
      var r = await fetch('/api/robot-arm/gripper-config');
      var d = await r.json();
      var g = d && d.gripper;
      if (g && isFinite(g.open) && isFinite(g.closed)) return { open: Number(g.open), closed: Number(g.closed) };
    } catch (_) {}
    log('Could not read gripper calibration — using defaults (open 120°, closed 60°)', 'warn');
    return { open: 120, closed: 60 };
  }

  // Predefined (taught) positions live on the Pi; the page's Positions tab edits them.
  var POS_LABELS = {
    home: 'Home', pickup_above: 'Pickup (above)', pickup: 'Pickup',
    pallet_above: 'Pallet (above)', pallet: 'Pallet',
    inspection_above: 'Inspection (above)', inspection: 'Inspection'
  };
  var positionNames = ['home', 'pickup_above', 'pickup', 'pallet_above', 'pallet', 'inspection_above', 'inspection'];

  function positionLabel(n) { return POS_LABELS[n] || n; }
  function positionOptions() {
    return positionNames.map(function (n) { return { value: n, label: positionLabel(n) }; });
  }

  // 'Route via Home' is stored on the Pi and shared with the Positions tab's own checkbox.
  function setViaHomeUi(on) {
    ['progViaHome', 'taughtViaHome'].forEach(function (id) { var c = el(id); if (c) c.checked = !!on; });
  }

  function bindViaHome() {
    var c = el('progViaHome');
    if (!c) return;
    c.addEventListener('change', function () {
      var want = c.checked;
      if (running) { c.checked = !want; log('Stop the program before changing Route via Home', 'warn'); return; }
      post('/api/robot-arm/route-via-home', { enabled: want }).then(function () {
        setViaHomeUi(want);
        log(want ? 'Route via Home: ON (routes hop through Home between stations)' : 'Route via Home: OFF (routes go straight between stations)');
      }).catch(function (e) {
        c.checked = !want;
        log('Route via Home not changed: ' + e.message, 'error');
      });
    });
    // Keep in step when the Positions tab's checkbox is used.
    var other = el('taughtViaHome');
    if (other) other.addEventListener('change', function () { c.checked = other.checked; });
  }

  function loadPositions() {
    return fetch('/api/robot-arm/taught-positions').then(function (r) { return r.json(); }).then(function (d) {
      if (d && Array.isArray(d.order) && d.order.length) { positionNames = d.order.slice(); render(); }
      if (d) setViaHomeUi(d.route_via_home !== false);
    }).catch(function () {});
  }

  function defaults(type) {
    var p = {};
    BLOCKS[type].fields.forEach(function (f) { p[f.key] = f.def; });
    return p;
  }

  function makeBlock(type, params) {
    var b = { id: nextId++, type: type, params: Object.assign(defaults(type), params || {}) };
    if (BLOCKS[type].container) b.children = [];
    return b;
  }

  // ── tree helpers ─────────────────────────────────────────────────────────
  // Returns { list, index, block } for a block id, or null.
  function locate(id, list) {
    list = list || program;
    for (var i = 0; i < list.length; i++) {
      if (list[i].id === id) return { list: list, index: i, block: list[i] };
      if (list[i].children) {
        var r = locate(id, list[i].children);
        if (r) return r;
      }
    }
    return null;
  }

  function containsId(block, id) {
    if (!block.children) return false;
    return block.children.some(function (c) { return c.id === id || containsId(c, id); });
  }

  function reId(blocks) {
    blocks.forEach(function (b) {
      b.id = nextId++;
      if (b.children) reId(b.children);
    });
  }

  function cloneBlocks(blocks) {
    return JSON.parse(JSON.stringify(blocks));
  }

  function countBlocks(list) {
    var n = 0;
    list.forEach(function (b) { n += 1 + (b.children ? countBlocks(b.children) : 0); });
    return n;
  }

  // ── persistence ──────────────────────────────────────────────────────────
  function save() {
    try { localStorage.setItem(STORAGE_KEY, JSON.stringify(program)); } catch (_) {}
    var c = el('progCount');
    if (c) c.textContent = countBlocks(program) + ' block' + (countBlocks(program) === 1 ? '' : 's');
  }

  // Drops anything malformed/unknown so a bad import can't crash the editor.
  function sanitize(list, depth) {
    if (!Array.isArray(list) || depth > 8) return [];
    var out = [];
    list.forEach(function (raw) {
      if (!raw || !BLOCKS[raw.type]) return;
      var b = makeBlock(raw.type, {});
      BLOCKS[raw.type].fields.forEach(function (f) {
        var v = raw.params && raw.params[f.key];
        if (f.type === 'select') b.params[f.key] = String(v == null ? f.def : v).slice(0, 60);
        else if (f.type === 'text') b.params[f.key] = String(v == null ? '' : v).slice(0, 200);
        else if (v !== undefined && isFinite(Number(v))) b.params[f.key] = Number(v);
      });
      if (b.children) b.children = sanitize(raw.children, depth + 1);
      out.push(b);
    });
    return out;
  }

  function load() {
    try {
      var raw = localStorage.getItem(STORAGE_KEY);
      if (raw) program = sanitize(JSON.parse(raw), 0);
    } catch (_) { program = []; }
  }

  // ── rendering ────────────────────────────────────────────────────────────
  function esc(s) {
    return String(s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function renderPalette() {
    var host = el('progPalette');
    if (!host) return;
    var html = '';
    PALETTE_GROUPS.forEach(function (g) {
      html += '<div class="prog-pal-title">' + g.title + '</div>';
      Object.keys(BLOCKS).forEach(function (type) {
        var d = BLOCKS[type];
        if (d.cat !== g.cat) return;
        html += '<div class="prog-pal-item cat-' + d.cat + '" draggable="true" data-type="' + type + '" title="Drag into the program, or click to add to the end">' +
          '<i class="material-icons">' + d.icon + '</i><span>' + d.label + '</span></div>';
      });
    });
    host.innerHTML = html;
  }

  function renderBlock(b) {
    var d = BLOCKS[b.type];
    var h = '<div class="prog-block cat-' + d.cat + (b.id === activeId ? ' running' : '') + '" draggable="true" data-id="' + b.id + '">';
    h += '<div class="prog-block-head">';
    h += '<i class="material-icons prog-grip">drag_indicator</i>';
    h += '<i class="material-icons prog-ico">' + d.icon + '</i>';
    h += '<span class="prog-name">' + d.label + '</span>';
    d.fields.forEach(function (f) {
      var v = b.params[f.key];
      if (f.type === 'select') {
        var opts = f.options();
        if (!opts.some(function (o) { return o.value === v; })) opts = opts.concat([{ value: v, label: String(v) }]);
        h += '<label class="prog-f"><span>' + f.label + '</span><select class="prog-in prog-in-select" data-id="' + b.id + '" data-key="' + f.key + '">' +
          opts.map(function (o) { return '<option value="' + esc(o.value) + '"' + (o.value === v ? ' selected' : '') + '>' + esc(o.label) + '</option>'; }).join('') +
          '</select></label>';
      } else if (f.type === 'text') {
        h += '<input class="prog-in prog-in-text" data-id="' + b.id + '" data-key="' + f.key + '" type="text" maxlength="200" placeholder="note…" value="' + esc(v) + '">';
      } else {
        h += '<label class="prog-f"><span>' + f.label + '</span><input class="prog-in" data-id="' + b.id + '" data-key="' + f.key + '" type="number" value="' + esc(v) + '"' +
          (f.min !== undefined ? ' min="' + f.min + '"' : '') + (f.max !== undefined ? ' max="' + f.max + '"' : '') +
          (f.step !== undefined ? ' step="' + f.step + '"' : '') + '></label>';
      }
    });
    h += '<span class="prog-spacer"></span>';
    h += '<button class="prog-mini" data-act="dup" data-id="' + b.id + '" title="Duplicate"><i class="material-icons">content_copy</i></button>';
    h += '<button class="prog-mini" data-act="del" data-id="' + b.id + '" title="Delete"><i class="material-icons">close</i></button>';
    h += '</div>';
    if (d.container) {
      h += '<div class="prog-children">' + renderList(b.children, b.id) + '</div>';
    }
    h += '</div>';
    return h;
  }

  // Every list is a drop target. Slots between blocks are where drops land.
  function renderList(list, parentId) {
    var pid = parentId === undefined ? '' : parentId;
    var h = '<div class="prog-list" data-parent="' + pid + '">';
    list.forEach(function (b, i) {
      h += '<div class="prog-slot" data-parent="' + pid + '" data-index="' + i + '"></div>';
      h += renderBlock(b);
    });
    h += '<div class="prog-slot prog-slot-end' + (list.length === 0 ? ' empty' : '') + '" data-parent="' + pid + '" data-index="' + list.length + '">' +
      (list.length === 0 ? (pid === '' ? 'Drag blocks here to build your program' : 'Drop blocks here') : '') + '</div>';
    h += '</div>';
    return h;
  }

  function render() {
    var host = el('progCanvas');
    if (!host) return;
    host.innerHTML = renderList(program, undefined);
    save();
  }

  // ── drag & drop ──────────────────────────────────────────────────────────
  function clearHighlights() {
    document.querySelectorAll('.prog-slot.hot').forEach(function (s) { s.classList.remove('hot'); });
  }

  function listFor(parentId) {
    if (parentId === '') return program;
    var loc = locate(Number(parentId));
    return loc && loc.block.children ? loc.block.children : null;
  }

  function handleDrop(slot) {
    if (!dragInfo || running) return;
    var parentId = slot.getAttribute('data-parent');
    var index = Number(slot.getAttribute('data-index'));
    var target = listFor(parentId);
    if (!target) return;

    if (dragInfo.kind === 'new') {
      target.splice(index, 0, makeBlock(dragInfo.type));
    } else if (dragInfo.kind === 'move') {
      var from = locate(dragInfo.id);
      if (!from) return;
      // Can't drop a loop inside itself.
      if (parentId !== '' && (Number(parentId) === from.block.id || containsId(from.block, Number(parentId)))) return;
      // Removing first shifts later indices when staying in the same list.
      if (from.list === target && index > from.index) index -= 1;
      from.list.splice(from.index, 1);
      target.splice(index, 0, from.block);
    }
    render();
  }

  function bindCanvas() {
    var pal = el('progPalette');
    var cv = el('progCanvas');
    if (!pal || !cv) return;

    pal.addEventListener('dragstart', function (e) {
      var it = e.target.closest('.prog-pal-item');
      if (!it) return;
      dragInfo = { kind: 'new', type: it.getAttribute('data-type') };
      e.dataTransfer.effectAllowed = 'copy';
      try { e.dataTransfer.setData('text/plain', dragInfo.type); } catch (_) {}
    });
    pal.addEventListener('dragend', function () { dragInfo = null; clearHighlights(); });
    pal.addEventListener('click', function (e) {
      var it = e.target.closest('.prog-pal-item');
      if (!it || running) return;
      program.push(makeBlock(it.getAttribute('data-type')));
      render();
    });

    cv.addEventListener('dragstart', function (e) {
      var blk = e.target.closest ? e.target.closest('.prog-block') : null;
      // Don't start a drag from inside an input (lets you select text).
      if (!blk || (e.target.tagName === 'INPUT' || e.target.tagName === 'SELECT')) return;
      e.stopPropagation();
      dragInfo = { kind: 'move', id: Number(blk.getAttribute('data-id')) };
      e.dataTransfer.effectAllowed = 'move';
      try { e.dataTransfer.setData('text/plain', 'move'); } catch (_) {}
      blk.classList.add('dragging');
    });
    cv.addEventListener('dragend', function () {
      dragInfo = null;
      clearHighlights();
      cv.querySelectorAll('.dragging').forEach(function (n) { n.classList.remove('dragging'); });
    });

    // Highlight the nearest slot to the pointer within the list being hovered.
    cv.addEventListener('dragover', function (e) {
      if (!dragInfo || running) return;
      var list = e.target.closest('.prog-list');
      if (!list) return;
      e.preventDefault();
      e.dataTransfer.dropEffect = dragInfo.kind === 'new' ? 'copy' : 'move';
      clearHighlights();
      var best = null, bestDist = Infinity;
      list.querySelectorAll(':scope > .prog-slot').forEach(function (s) {
        var r = s.getBoundingClientRect();
        var d = Math.abs(e.clientY - (r.top + r.height / 2));
        if (d < bestDist) { bestDist = d; best = s; }
      });
      if (best) best.classList.add('hot');
    });
    cv.addEventListener('drop', function (e) {
      var hot = cv.querySelector('.prog-slot.hot');
      if (!hot) return;
      e.preventDefault();
      e.stopPropagation();
      var slot = hot;
      clearHighlights();
      handleDrop(slot);
      dragInfo = null;
    });

    // Parameter edits (no re-render, so focus is kept while typing).
    cv.addEventListener('input', function (e) {
      var inp = e.target;
      if (!inp.classList || !inp.classList.contains('prog-in')) return;
      var loc = locate(Number(inp.getAttribute('data-id')));
      if (!loc) return;
      var key = inp.getAttribute('data-key');
      if (inp.type === 'text' || inp.tagName === 'SELECT') loc.block.params[key] = inp.value;
      else if (inp.value !== '' && isFinite(Number(inp.value))) loc.block.params[key] = Number(inp.value);
      save();
    });

    cv.addEventListener('click', function (e) {
      var btn = e.target.closest('.prog-mini');
      if (!btn || running) return;
      var loc = locate(Number(btn.getAttribute('data-id')));
      if (!loc) return;
      if (btn.getAttribute('data-act') === 'del') {
        loc.list.splice(loc.index, 1);
      } else {
        var copy = cloneBlocks([loc.block]);
        reId(copy);
        loc.list.splice(loc.index + 1, 0, copy[0]);
      }
      render();
    });
  }

  // ── run log ──────────────────────────────────────────────────────────────
  function log(msg, kind) {
    var t = new Date().toLocaleTimeString();
    runLogLines.push({ t: t, msg: msg, kind: kind || 'info' });
    if (runLogLines.length > 300) runLogLines.shift();
    var host = el('progLog');
    if (!host) return;
    host.innerHTML = runLogLines.map(function (l) {
      return '<div class="prog-log-' + l.kind + '">[' + l.t + '] ' + esc(l.msg) + '</div>';
    }).join('');
    host.scrollTop = host.scrollHeight;
  }

  // ── runner ───────────────────────────────────────────────────────────────
  function post(url, body) {
    return fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {})
    }).then(function (r) {
      return r.text().then(function (t) {
        var data = {};
        try { data = t ? JSON.parse(t) : {}; } catch (_) {}
        if (!r.ok) {
          var msg = data.error || (data.bridge_response && data.bridge_response.message) || ('HTTP ' + r.status);
          var err = new Error(msg);
          err.data = data;
          throw err;
        }
        return data;
      });
    });
  }

  function sleep(ms) {
    // Sleeps in short slices so Stop takes effect quickly.
    return new Promise(function (resolve) {
      var end = Date.now() + ms;
      (function tick() {
        if (stopRequested || Date.now() >= end) return resolve();
        setTimeout(tick, Math.min(100, end - Date.now()));
      })();
    });
  }

  function toolCmd(payload) {
    return post('/api/robot-arm/command', payload).then(function (d) {
      var r = d.bridge_response || {};
      if (r.type === 'error') throw new Error(r.message || 'End tool error');
      return d;
    });
  }

  function checkMove(d) {
    if (d.stalled || (d.bridge_response && d.bridge_response.type === 'stall')) {
      throw new Error('Arm stalled — motors stopped');
    }
  }

  // The bridge answers a linear move with 'linearPathStarted' at once and then runs the path in
  // the background, so the HTTP call returns long before the arm arrives. The reply carries the
  // step count and interval, which gives the path's exact duration: wait that out so the next
  // block doesn't start while the bridge still has a path running.
  async function waitForLinearMove(d) {
    var r = (d && d.bridge_response) || {};
    var ms = Number(r.durationMs) || ((Number(r.totalSteps) || 0) * (Number(r.intervalMs) || 0));   // durationMs: real planned time (bridge slows steps with big joint jumps)
    if (!(ms > 0)) { log('Move reply had no duration — waiting 3 s', 'warn'); ms = 3000; }
    await sleep(ms + 2000);   // +2 s: the bridge finishes the last goal with a coordinated settle
  }

  // Retries a block the bridge refuses only because the previous path is still finishing
  // (e.g. the Pi reports a routed move 'arrived' a few mm before its last path ends).
  async function execBlock(b) {
    for (var attempt = 0; ; attempt++) {
      try { return await execBlockOnce(b); }
      catch (e) {
        if (stopRequested || attempt >= 20 || !/already running/i.test(String(e && e.message))) throw e;
        if (attempt === 0) log('Previous move still finishing — retrying…', 'warn');
        await sleep(700);
      }
    }
  }

  async function execBlockOnce(b) {
    var p = b.params;
    switch (b.type) {
      case 'home':
        var homeResp = await post('/api/robot-arm/home', { speed: p.speed });
        checkMove(homeResp);
        await waitForLinearMove(homeResp);
        break;
      case 'moveTo':
        var moveResp = await post('/api/robot-arm/move-xyz', { x: p.x, y: p.y, z: p.z, speed: p.speed });
        checkMove(moveResp);
        await waitForLinearMove(moveResp);
        break;
      case 'moveToPos': {
        if (positionNames.indexOf(p.name) < 0) throw new Error('Unknown position: ' + p.name);
        await post('/api/robot-arm/goto-taught', { name: p.name, speed: p.speed });
        var t0 = Date.now();
        while (!stopRequested) {
          await sleep(500);
          var r = await fetch('/api/robot-arm/taught-positions').then(function (x) { return x.json(); });
          var route = (r && r.route) || {};
          if (!route.running) {
            if (route.error) throw new Error(route.error);
            break;
          }
          if (Date.now() - t0 > 180000) throw new Error('Move to ' + positionLabel(p.name) + ' timed out');
        }
        break;
      }
      case 'moveJoint':
        await post('/api/robot-arm/move', { joint: p.joint, angle: p.angle });
        // moveJoint returns immediately — give the servo a moment to travel.
        await sleep(800);
        break;
      case 'gripperOpen':
      case 'gripperClose':
        var cal = await getGripCal();
        await toolCmd({ command: 'toolSetServoEnabledAndAngle', angle: Math.round(b.type === 'gripperOpen' ? cal.open : cal.closed) });
        await sleep(600);
        break;
      case 'wait':
        await sleep(p.seconds * 1000);
        break;
      case 'comment':
        break;
    }
  }

  async function runList(list) {
    for (var i = 0; i < list.length; i++) {
      if (stopRequested) return;
      var b = list[i];
      var d = BLOCKS[b.type];
      if (b.type === 'repeat' || b.type === 'forever') {
        var total = b.type === 'forever' ? Infinity : b.params.times;
        for (var n = 1; n <= total && !stopRequested; n++) {
          setActive(b.id);
          log(d.label + (total === Infinity ? ' — pass ' + n : ' — ' + n + ' of ' + total));
          if (!b.children.length && b.type === 'forever') { log('Empty forever loop — stopping to avoid a hot spin', 'warn'); return; }
          await runList(b.children);
        }
        continue;
      }
      setActive(b.id);
      if (b.type !== 'comment') log(d.label + ': ' + d.summary(b.params));
      await execBlock(b);
    }
  }

  function setActive(id) {
    activeId = id;
    document.querySelectorAll('.prog-block.running').forEach(function (n) { n.classList.remove('running'); });
    if (id !== null) {
      var n = document.querySelector('.prog-block[data-id="' + id + '"]');
      if (n) {
        n.classList.add('running');
        if (n.scrollIntoView) n.scrollIntoView({ block: 'nearest' });
      }
    }
  }

  function setRunUi(on) {
    running = on;
    var runBtn = el('progRunBtn'), stopBtn = el('progStopBtn');
    if (runBtn) runBtn.disabled = on || mode !== 'program';
    if (stopBtn) stopBtn.disabled = !on;
    var cv = el('progCanvas');
    if (cv) cv.classList.toggle('locked', on);
    var st = el('progState');
    if (st) {
      st.textContent = on ? 'Running' : 'Idle';
      st.className = 'prog-state' + (on ? ' on' : '');
    }
  }

  async function runProgram() {
    if (running) return;
    if (mode !== 'program') { log('Switch to Programmed mode to run a program', 'warn'); return; }
    if (!program.length) { log('Nothing to run — add some blocks first', 'warn'); return; }
    stopRequested = false;
    setRunUi(true);
    log('Program started (' + countBlocks(program) + ' blocks)');
    try {
      await runList(program);
      log(stopRequested ? 'Program stopped' : 'Program finished', stopRequested ? 'warn' : 'ok');
    } catch (e) {
      // A move that was aborted by Stop throws; that is a stop, not an error.
      log(stopRequested ? 'Program stopped' : 'Error: ' + e.message + ' — program halted', stopRequested ? 'warn' : 'error');
      try { await post('/api/robot-arm/stop'); } catch (_) {}
    } finally {
      setActive(null);
      // The PLC stays paused until the operator switches back to PLC Auto.
      setRunUi(false);
    }
  }

  // ── control mode: plc (default) | manual | program ──────────────────────
  // PLC Auto: override off, web motion controls locked.
  // Manual: override on, Joint Control jog enabled.
  // Programmed: override on, jog locked, Program tab Run enabled.
  // While not in PLC mode a heartbeat renews the backend override; if the page
  // closes the heartbeat stops and the PLC takes over again within ~5 min.
  var mode = 'plc';
  var heartbeat = null;
  var modeBusy = false;
  var NOTES = {
    plc: 'PLC is in control — web motion controls are locked',
    manual: 'PLC paused — jog the arm from the Joint Control tab',
    program: 'PLC paused — build and run sequences in the Program tab'
  };

  // The page's 12 tabs are merged into a few groups. Each group shows its member panels one under the other;
  // the original tab buttons stay in the page (hidden) so their handlers keep working. Edit here to regroup.
  var GROUPS = {
    joints:    { label: 'Joint Control',       icon: 'tune',         members: ['joint-control'] },
    program:   { label: 'Program',             icon: 'account_tree', members: ['program'] },
    positions: { label: 'Positions & Gripper', icon: 'place',        members: ['positions', 'gripper'] },
    status:    { label: 'Status',              icon: 'monitor_heart', members: ['status'] },
    monitor:   { label: 'Monitor',             icon: 'show_chart',    members: ['monitor', 'graphs'] },
    setup:     { label: 'Setup',               icon: 'settings',     members: ['settings', 'dimensions', 'protection'] },
    diag:      { label: 'Faults & Diagnostics', icon: 'bug_report',  members: ['faults', 'debug', 'commslog'] }
  };
  var MODE_GROUPS = {                       // which groups each control mode shows, first one opens by default
    plc:     ['status', 'setup', 'diag'],
    manual:  ['joints', 'positions', 'status', 'monitor', 'setup', 'diag'],
    program: ['program', 'positions', 'status', 'setup', 'diag']
  };
  var currentGroup = null;

  function groupOfTab(tabName) {
    for (var k in GROUPS) if (GROUPS[k].members.indexOf(tabName) >= 0) return k;
    return null;
  }

  function openGroup(key) {
    var g = GROUPS[key];
    if (!g) return;
    currentGroup = key;
    // Click each member's (hidden) tab so its own on-open code runs, then show them all together.
    g.members.forEach(function (m) {
      var t = document.querySelector('.ra-tab[data-tab="' + m + '"]');
      if (t) t.click();
    });
    g.members.forEach(function (m) {
      var t = document.querySelector('.ra-tab[data-tab="' + m + '"]');
      var p = el('tab-' + m);
      if (t) t.classList.add('active');
      if (p) {
        p.classList.add('active');
        p.classList.toggle('grouped', g.members.length > 1);
        if (t) p.setAttribute('data-gtitle', (t.textContent || '').trim().replace(/^[a-z_]+\s+/, ''));
      }
    });
    document.querySelectorAll('#raGroups .ra-gtab').forEach(function (b) {
      b.classList.toggle('active', b.getAttribute('data-group') === key);
    });
  }

  function applyModeTabs() {
    var host = el('raGroups');
    if (!host) {
      var orig = el('raTabs');
      if (!orig) return;
      orig.style.display = 'none';
      host = document.createElement('div');
      host.className = 'ra-tabs';
      host.id = 'raGroups';
      orig.parentNode.insertBefore(host, orig);
      var st = document.createElement('style');
      st.textContent = '.ra-panel.grouped.active{margin-bottom:1.6rem;padding-bottom:1.2rem;border-bottom:1px solid var(--border)}' +
        '.ra-panel.grouped.active:last-of-type{border-bottom:none}' +
        '.ra-panel.grouped.active::before{content:attr(data-gtitle);display:block;font-size:0.8rem;font-weight:700;text-transform:uppercase;letter-spacing:0.08em;color:var(--text-muted);margin-bottom:0.8rem}';
      document.head.appendChild(st);
      host.addEventListener('click', function (ev) {
        var b = ev.target.closest('.ra-gtab');
        if (b) openGroup(b.getAttribute('data-group'));
      });
    }
    var keys = MODE_GROUPS[mode] || MODE_GROUPS.plc;
    host.innerHTML = keys.map(function (k) {
      return '<button class="ra-tab ra-gtab" data-group="' + k + '"><i class="material-icons" style="font-size:16px">' +
        GROUPS[k].icon + '</i> ' + GROUPS[k].label + '</button>';
    }).join('');
    if (keys.indexOf(currentGroup) >= 0) openGroup(currentGroup); else openGroup(keys[0]);
  }
  window.addEventListener('load', applyModeTabs);

  function paintMode() {
    window.sf2ArmMode = mode;
    applyModeTabs();
    document.body.classList.toggle('mode-program', mode === 'program');
    document.querySelectorAll('.mode-btn').forEach(function (b) {
      b.classList.toggle('active', b.getAttribute('data-mode') === mode);
    });
    var note = el('modeNote');
    if (note) note.textContent = NOTES[mode];
    var runBtn = el('progRunBtn');
    if (runBtn) runBtn.disabled = running || mode !== 'program';
  }

  function startHeartbeat() {
    stopHeartbeat();
    heartbeat = setInterval(function () {
      post('/api/robot-arm/manual-override', { enabled: true, duration_sec: 300 }).catch(function () {});
    }, 60000);
  }
  function stopHeartbeat() { if (heartbeat) { clearInterval(heartbeat); heartbeat = null; } }

  function gotoTab(name) {
    var k = groupOfTab(name);
    if (k && (MODE_GROUPS[mode] || []).indexOf(k) >= 0) openGroup(k);
  }

  async function setMode(next) {
    if (modeBusy || next === mode) return;
    if (running) { log('Stop the program before changing mode', 'warn'); return; }
    var api = window.sf2Arm;
    if (!api) { log('Page controls not ready', 'error'); return; }
    var prev = mode;
    modeBusy = true;
    try {
      if (next === 'plc') {
        stopHeartbeat();
        mode = 'plc';
        await api.disableOverride();
      } else {
        mode = next;                       // set first so the countdown doesn't hand back to the PLC
        await api.enableOverride();
        api.setManualMoveEnabled(next === 'manual');
        ['manualOverrideToggle', 'manualOverrideToggle2'].forEach(function (id) {
          var t = el(id); if (t) t.checked = true;
        });
        startHeartbeat();
        gotoTab(next === 'manual' ? 'joint-control' : 'program');
      }
    } catch (e) {
      mode = prev;
      log('Mode change failed: ' + e.message, 'error');
      if (prev === 'plc') stopHeartbeat();
    } finally {
      modeBusy = false;
      paintMode();
    }
  }

  function bindModeBar() {
    document.querySelectorAll('.mode-btn').forEach(function (b) {
      b.addEventListener('click', function () { setMode(b.getAttribute('data-mode')); });
    });
    // The existing Manual Override switch on the Joint Control tab: keep the bar in step with it.
    ['manualOverrideToggle', 'manualOverrideToggle2'].forEach(function (id) {
      var tog = el(id);
      if (!tog) return;
      tog.addEventListener('change', function () {
        if (running) return;
        if (tog.checked && mode === 'plc') { mode = 'manual'; startHeartbeat(); }
        else if (!tog.checked && mode !== 'plc') { mode = 'plc'; stopHeartbeat(); }
        paintMode();
      });
    });
    paintMode();
  }

  // Called by the Stop buttons on the other tabs (Positions, Stop All): cancel the loop right now,
  // synchronously, so no further block starts. The caller sends the arm stop and cuts torque itself.
  window.sf2CancelProgram = function () {
    if (!running) return false;
    stopRequested = true;
    log('Program cancelled by Stop', 'warn');
    return true;
  };

  async function stopProgram() {
    if (!running) return;
    stopRequested = true;
    log('Stop requested…', 'warn');
    try { await post('/api/robot-arm/stop'); } catch (e) { log('Stop command error: ' + e.message, 'error'); }
  }

  // ── toolbar actions ──────────────────────────────────────────────────────
  function exportProgram() {
    var blob = new Blob([JSON.stringify({ version: 1, program: program }, null, 2)], { type: 'application/json' });
    var a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = 'robot-program.json';
    document.body.appendChild(a);
    a.click();
    setTimeout(function () { URL.revokeObjectURL(a.href); a.remove(); }, 0);
  }

  function importProgram(file) {
    var rd = new FileReader();
    rd.onload = function () {
      try {
        var parsed = JSON.parse(rd.result);
        var list = sanitize(Array.isArray(parsed) ? parsed : parsed.program, 0);
        if (!list.length) throw new Error('no valid blocks found');
        program = list;
        render();
        log('Imported ' + countBlocks(list) + ' blocks from ' + file.name);
      } catch (e) {
        log('Import failed: ' + e.message, 'error');
      }
    };
    rd.readAsText(file);
  }

  function loadExample() {
    var h = function (t, p, kids) { var b = makeBlock(t, p); if (kids) b.children = kids; return b; };
    program = [
      h('home'),
      h('gripperOpen'),
      h('repeat', { times: 3 }, [
        h('moveTo', { x: 40, y: -100, z: 60, speed: 20 }),
        h('gripperClose'),
        h('wait', { seconds: 1 }),
        h('moveTo', { x: 6.8, y: -99.1, z: 94.1, speed: 20 }),
        h('gripperOpen'),
        h('wait', { seconds: 0.5 })
      ]),
      h('home')
    ];
    render();
  }

  function bindToolbar() {
    var b;
    if ((b = el('progRunBtn')))   b.addEventListener('click', runProgram);
    if ((b = el('progStopBtn')))  b.addEventListener('click', stopProgram);
    if ((b = el('progClearBtn'))) b.addEventListener('click', function () {
      if (running) return;
      if (program.length && !window.confirm('Clear the whole program?')) return;
      program = [];
      render();
    });
    if ((b = el('progExampleBtn'))) b.addEventListener('click', function () { if (!running) loadExample(); });
    if ((b = el('progExportBtn')))  b.addEventListener('click', exportProgram);
    var imp = el('progImportFile');
    if ((b = el('progImportBtn')) && imp) {
      b.addEventListener('click', function () { if (!running) imp.click(); });
      imp.addEventListener('change', function () {
        if (imp.files && imp.files[0]) importProgram(imp.files[0]);
        imp.value = '';
      });
    }
    if ((b = el('progLogClear'))) b.addEventListener('click', function () { runLogLines = []; log('Log cleared'); });
  }

  function init() {
    if (!el('tab-program')) return;
    load();
    renderPalette();
    loadPositions();
    render();
    bindCanvas();
    bindToolbar();
    bindModeBar();
    bindViaHome();
    setRunUi(false);
    // If the backend is already paused (e.g. page reload mid-session), reflect that as Manual.
    fetch('/api/robot-arm/manual-override').then(function (r) { return r.json(); }).then(function (d) {
      if (d && d.enabled && mode === 'plc') setMode('manual');
    }).catch(function () {});
    log('Ready. Drag blocks from the left into the program.');
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
