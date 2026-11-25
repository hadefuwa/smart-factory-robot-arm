(function () {
  'use strict';

  var POLL_INTERVAL_MS = 500;

  var state = {
    pollTimer: null,
    lastJoints: [],
    bridgeConnected: false
  };

  var xyzGraph = {
    maxPoints: 60,
    labels: [],
    xSeries: [],
    ySeries: [],
    zSeries: [],
    canvas: null
  };

  var jointGraph = {
    maxPoints: 60,
    labels: [],
    joint1: [],
    joint2: [],
    joint3: [],
    joint4: [],
    joint5: [],
    joint6: [],
    canvas: null
  };

  // PLC auto-move is owned by the backend. The page only reflects status and
  // can request a temporary backend manual override for manual jogging.
  var plcAuto = {
    intervalMs: 300,
    timer: null,
    manualOverride: false,
    overrideSecsLeft: 0,
    overrideCountdownTimer: null,
    latestPlcData: null,
    backend: null   // plc_auto block from /api/robot-arm/status (config switch, gate reason, route progress)
  };

  // Groups: 'Robot State' = robot→PLC status flags, 'Position' = live XYZ readback,
  //         'PLC Commands' = PLC→robot command bits and target coordinates
  var PLC_DB125_FIELDS = [
    { key: 'connected',             label: 'Connected',       type: 'bool', group: 'Robot State' },
    { key: 'busy',                  label: 'Busy',            type: 'bool', group: 'Robot State' },
    { key: 'move_complete',         label: 'Move Complete',   type: 'bool', group: 'Robot State' },
    { key: 'at_home',               label: 'At Home',         type: 'bool', group: 'Robot State' },
    { key: 'at_pickup_position',    label: 'At Pickup',       type: 'bool', group: 'Robot State' },
    { key: 'at_pallet_position',    label: 'At Pallet',       type: 'bool', group: 'Robot State' },
    { key: 'at_quarantine_position',label: 'At Quarantine',   type: 'bool', group: 'Robot State' },
    { key: 'gripper_active',        label: 'Gripper Active',  type: 'bool', group: 'Robot State' },
    { key: 'cycle_complete',        label: 'Cycle Complete',  type: 'bool', group: 'Robot State' },
    { key: 'invalid_target',        label: 'Invalid Target',  type: 'bool', group: 'Robot State' },
    { key: 'any_moving',            label: 'Any Moving',      type: 'bool', group: 'Servo Faults' },
    { key: 'any_overload',          label: 'Any Overload',    type: 'bool', group: 'Servo Faults' },
    { key: 'any_undervoltage',      label: 'Any Undervoltage',type: 'bool', group: 'Servo Faults' },
    { key: 'any_overtemp',          label: 'Any Overtemp',    type: 'bool', group: 'Servo Faults' },
    { key: 'max_temperature',       label: 'Max Temp',        type: 'real', unit: 'C', group: 'Servo Faults' },
    { key: 'min_voltage',           label: 'Min Volt',        type: 'real', unit: 'V', group: 'Servo Faults' },
    { key: 'max_load_pct',          label: 'Max Load',        type: 'real', unit: '%', group: 'Servo Faults' },
    { key: 'x_position',            label: 'X Position',      type: 'int',  unit: 'mm', group: 'Position' },
    { key: 'y_position',            label: 'Y Position',      type: 'int',  unit: 'mm', group: 'Position' },
    { key: 'z_position',            label: 'Z Position',      type: 'int',  unit: 'mm', group: 'Position' },
    { key: 'execute_move',          label: 'Execute Move',    type: 'bool', group: 'PLC Commands' },
    { key: 'home_command',          label: 'Home Cmd',        type: 'bool', group: 'PLC Commands' },
    { key: 'pickup_command',        label: 'Pickup Cmd',      type: 'bool', group: 'PLC Commands' },
    { key: 'pallet_command',        label: 'Pallet Cmd',      type: 'bool', group: 'PLC Commands' },
    { key: 'quarantine_command',    label: 'Quarantine Cmd',  type: 'bool', group: 'PLC Commands' },
    { key: 'end_effector_command',  label: 'End Effector Cmd',type: 'bool', group: 'PLC Commands' },
    { key: 'speed',                 label: 'Speed',           type: 'int',  group: 'PLC Commands' },
    { key: 'target_x',              label: 'Target X',        type: 'int',  unit: 'mm', group: 'PLC Commands' },
    { key: 'target_y',              label: 'Target Y',        type: 'int',  unit: 'mm', group: 'PLC Commands' },
    { key: 'target_z',              label: 'Target Z',        type: 'int',  unit: 'mm', group: 'PLC Commands' }
  ];

  var DEFAULT_DIMENSIONS_CONFIG = {
    joints: [
      { joint: 1, name: 'joint1_base_yaw', originMm: { x: 0, y: 0, z: 122 }, rpyDeg: { roll: 0, pitch: 0, yaw: 0 }, axis: { x: 0, y: 0, z: 1 }, zeroOffsetDegrees: 0, limits: { lowerDegrees: -180, upperDegrees: 180, effort: 10, velocity: 2 } },
      { joint: 2, name: 'joint2_shoulder_pitch', originMm: { x: 0, y: 0, z: 0 }, rpyDeg: { roll: 0, pitch: 0, yaw: 0 }, axis: { x: 0, y: 1, z: 0 }, zeroOffsetDegrees: -90, limits: { lowerDegrees: -90, upperDegrees: 90, effort: 10, velocity: 2 } },
      { joint: 3, name: 'joint3_elbow_pitch', originMm: { x: 161.78, y: 0, z: 0 }, rpyDeg: { roll: 0, pitch: 0, yaw: 0 }, axis: { x: 0, y: -1, z: 0 }, zeroOffsetDegrees: 0, limits: { lowerDegrees: -100, upperDegrees: 100, effort: 10, velocity: 2 } },
      { joint: 4, name: 'joint4_wrist_roll', originMm: { x: 148.2, y: 0, z: 0 }, rpyDeg: { roll: 0, pitch: 0, yaw: 0 }, axis: { x: 1, y: 0, z: 0 }, zeroOffsetDegrees: 0, limits: { lowerDegrees: -180, upperDegrees: 180, effort: 5, velocity: 3 } },
      { joint: 5, name: 'joint5_wrist_pitch', originMm: { x: 30, y: 0, z: 0 }, rpyDeg: { roll: 0, pitch: 0, yaw: 0 }, axis: { x: 0, y: 1, z: 0 }, zeroOffsetDegrees: 0, limits: { lowerDegrees: -90, upperDegrees: 90, effort: 5, velocity: 3 } },
      { joint: 6, name: 'joint6_wrist_yaw', originMm: { x: 42, y: 0, z: 0 }, rpyDeg: { roll: 0, pitch: 0, yaw: 0 }, axis: { x: 0, y: 0, z: 1 }, zeroOffsetDegrees: 0, limits: { lowerDegrees: -180, upperDegrees: 180, effort: 5, velocity: 3 } }
    ],
    tcp: {
      offsetMm: { x: 83, y: 0, z: 0 },
      toolAxisLocal: { x: 1, y: 0, z: 0 }
    }
  };

  var dimensionsConfig = null;

  // ── Comms log ─────────────────────────────────────────────────────────────
  var COMMS_LOG_MAX = 500;
  var commsEntries = [];
  var commsSeq = 0;
  var commsFilter = 'all';   // 'all' | 'plc' | 'robot' | 'cmd' | 'err'
  var commsHidePolls = false;
  var commsGroupRepeats = true;
  var commsPaused = false;

  // Per-joint offline/online transition tracker. Lets us push a synthetic
  // comms-log row the moment a joint flips state, with the precise reason
  // surfaced by the bridge. Keyed by joint number.
  var jointStateTracker = {};

  // ── helpers ──────────────────────────────────────────────────────────────

  function el(id) { return document.getElementById(id); }

  async function apiRequest(url, options) {
    var t0 = Date.now();
    var method = (options && options.method) || 'GET';
    var reqBody = null;
    try { if (options && options.body) reqBody = JSON.parse(options.body); } catch (_) {}

    var entry = { seq: ++commsSeq, ts: new Date(), method: method, url: url, reqBody: reqBody, status: null, ok: null, latencyMs: null, resBody: null, error: null };

    var response, rawText, data;
    try {
      response = await fetch(url, options || {});
      rawText = await response.text();
      entry.status = response.status;
      entry.latencyMs = Date.now() - t0;
      try {
        data = rawText ? JSON.parse(rawText) : {};
      } catch (_) {
        var snippet = (rawText || '').trim().slice(0, 200);
        entry.ok = false;
        entry.error = !response.ok
          ? ('HTTP ' + response.status + ': ' + (snippet || 'non-JSON response'))
          : ('Invalid JSON: ' + (snippet || 'empty response'));
        entry.resBody = { _raw: snippet };
        pushCommsEntry(entry);
        if (!response.ok) throw new Error('HTTP ' + response.status + ' from ' + url + ': ' + (snippet || 'non-JSON response'));
        throw new Error('Invalid JSON response from ' + url + ': ' + (snippet || 'empty response'));
      }
      if (!response.ok) {
        var msg = 'Request failed';
        if (data) {
          if (data.error) msg = data.error;
          else if (data.bridge_response && data.bridge_response.message) msg = data.bridge_response.message;
        }
        entry.ok = false;
        entry.error = msg;
        entry.resBody = data;
        pushCommsEntry(entry);
        throw new Error(msg);
      }
      entry.ok = true;
      entry.resBody = data;
      pushCommsEntry(entry);
      return data;
    } catch (e) {
      if (entry.latencyMs === null) {
        entry.latencyMs = Date.now() - t0;
        entry.ok = false;
        entry.error = e.message;
        pushCommsEntry(entry);
      }
      throw e;
    }
  }

  async function cmd(payload, recvTimeout) {
    var body = Object.assign({}, payload);
    if (recvTimeout) body._recvTimeout = recvTimeout;
    return apiRequest('/api/robot-arm/command', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    });
  }

  function dbgOut(elId, data) {
    var e = el(elId);
    if (e) e.textContent = typeof data === 'string' ? data : JSON.stringify(data, null, 2);
  }

  function formatPlcValue(field, value, plcConnected) {
    if (!plcConnected || value === null || value === undefined) return '—';
    if (field.type === 'bool') return value ? 'TRUE' : 'FALSE';
    return String(value) + (field.unit ? ' ' + field.unit : '');
  }

  function renderPlcDb125(payload) {
    var grid = el('plcVarGrid');
    var badge = el('plcDb125Badge');
    if (!grid) return;

    var tags = (payload && payload.tags) || {};
    var mapping = (payload && payload.mapping) || {};
    var dbNumber = (payload && payload.db_number) || 125;
    var plcConnected = !!(payload && payload.plc_connected);

    if (badge) {
      badge.textContent = 'DB' + dbNumber + (plcConnected ? ' \u2022 Online' : ' \u2022 Offline');
      badge.className = 'plc-pill' + (plcConnected ? ' online' : '');
    }

    // Build grouped output
    var groupOrder = ['Robot State', 'Position', 'PLC Commands'];
    var grouped = {};
    PLC_DB125_FIELDS.forEach(function (f) {
      var g = f.group || 'Other';
      if (!grouped[g]) grouped[g] = [];
      grouped[g].push(f);
    });

    var html = '';
    groupOrder.forEach(function (groupName) {
      var fields = grouped[groupName];
      if (!fields || !fields.length) return;
      html += '<div class="plc-group">';
      html += '<div class="plc-group-title">' + groupName + '</div>';
      html += '<div class="plc-var-grid">';
      fields.forEach(function (field) {
        var value = tags[field.key];
        var mappingInfo = mapping[field.key] || {};
        var address = field.type === 'bool'
          ? ('DB' + dbNumber + '.DBX' + (mappingInfo.byte !== undefined ? mappingInfo.byte : 0) + '.' + (mappingInfo.bit !== undefined ? mappingInfo.bit : 0))
          : ('DB' + dbNumber + '.DBW' + (mappingInfo.byte !== undefined ? mappingInfo.byte : 0));
        var displayVal = formatPlcValue(field, value, plcConnected);
        // Booleans show as an indicator circle (green = TRUE), like the HMI; numbers show their value.
        var right = field.type === 'bool'
          ? '<span class="plc-led' + (plcConnected && value ? ' on' : '') + '"></span>'
          : '<span class="plc-var-value' + (plcConnected ? '' : ' offline') + '">' + displayVal + '</span>';
        html +=
          '<div class="plc-var-card" title="' + address + '">' +
            '<span class="plc-var-label">' + field.label + '</span>' + right +
          '</div>';
      });
      html += '</div></div>';
    });

    grid.innerHTML = '<div class="plc-groups">' + html + '</div>';
  }

  async function withBtn(btn, fn) {
    if (!btn) return;
    var orig = btn.textContent;
    btn.disabled = true;
    btn.textContent = '…';
    try { await fn(); } catch (_) {}
    btn.textContent = orig;
    btn.disabled = false;
  }

  function showMsg(msg, isError) {
    ['jointCtrlMsg', 'posToolsMsg'].forEach(function (id) {
      var e = el(id);
      if (!e) return;
      e.textContent = msg;
      e.style.color = isError ? 'var(--status-danger)' : 'var(--status-success)';
      clearTimeout(e._t);
      e._t = setTimeout(function () { e.textContent = ''; }, 4000);
    });
  }

  // ── connection badge ──────────────────────────────────────────────────────

  function setConnected(online, text) {
    var badge = el('connBadge');
    var dot   = el('connDot');
    var txt   = el('connText');
    if (badge) { badge.className = 'ra-conn-badge ' + (online ? 'online' : 'offline'); }
    if (dot)   { dot.className = 'ra-dot' + (online ? ' pulse' : ''); }
    if (txt)   { txt.textContent = text || (online ? 'Online' : 'Offline'); }
  }

  // ── joint grid ────────────────────────────────────────────────────────────

  function renderJointGrid(joints) {
    var grid = el('jointGrid');
    if (!grid) return;

    joints.forEach(function (j) {
      var cardId = 'jcard-' + j.joint;
      var card = el(cardId);
      if (!card) {
        card = document.createElement('div');
        card.className = 'joint-card';
        card.id = cardId;
        card.innerHTML =
          '<div class="joint-card-header">' +
            '<span class="joint-num">Joint ' + j.joint + '</span>' +
            '<span class="joint-avail" id="javail-' + j.joint + '"></span>' +
          '</div>' +
          '<div class="joint-angle" id="jangle-' + j.joint + '">—<span>°</span></div>' +
          '<div class="joint-pos-row">' +
            '<span>Steps: <b id="jsteps-' + j.joint + '">—</b></span>' +
            '<span id="jmoving-' + j.joint + '"></span>' +
          '</div>' +
          '<div class="joint-move-bar">' +
            '<input type="range" min="-180" max="180" value="0" id="jslider-' + j.joint + '">' +
            '<input type="number" class="joint-angle-input" min="-180" max="180" value="0" id="jinput-' + j.joint + '">' +
            '<button class="joint-btn-go" id="jgo-' + j.joint + '">Go</button>' +
          '</div>';
        grid.appendChild(card);

        // Sync slider → input
        var slider = el('jslider-' + j.joint);
        var input  = el('jinput-' + j.joint);
        slider.disabled = !plcAuto.manualOverride;
        input.disabled = !plcAuto.manualOverride;
        el('jgo-' + j.joint).disabled = !plcAuto.manualOverride;
        slider.addEventListener('input', function () { input.value = slider.value; });
        input.addEventListener('input', function () { slider.value = input.value; });

        // Go button
        (function (jointNum, sliderEl, inputEl) {
          el('jgo-' + jointNum).addEventListener('click', function () {
            var angle = Number(inputEl.value) || 0;
            apiRequest('/api/robot-arm/move', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ joint: jointNum, angle: angle, speed: 1500 })
            }).then(function () {
              showMsg('Joint ' + jointNum + ' moving to ' + angle + '°');
            }).catch(function (e) {
              showMsg('Move error: ' + e.message, true);
            });
          });
        })(j.joint, slider, input);
      }

      var avail = j.available;
      var degraded = avail && j.degraded === true;
      var faulted = avail && j.faulted === true;
      var eavail = el('javail-' + j.joint);
      if (eavail) {
        if (faulted) {
          eavail.textContent = 'Fault: ' + (j.faultDescription || ('0x' + (j.faultByte || 0).toString(16)));
          eavail.className = 'joint-avail fail';
          eavail.title = 'Servo reported fault byte 0x' + (j.faultByte || 0).toString(16).padStart(2, '0')
            + ' (' + (j.faultDescription || 'unknown') + '). Joint is responsive but in a fault state — the bridge is auto-clearing the latched bit. If it persists, check load, voltage, or temperature.';
        } else if (degraded) {
          eavail.textContent = 'Degraded';
          eavail.className = 'joint-avail warn';
          eavail.title = 'Transient bus errors: ' + (j.degradedReason || '?')
            + ' (' + (j.degradedConsecutivePolls || '?') + '/' + (j.degradedThreshold || '?') + ' failed polls before offline)';
        } else {
          eavail.textContent = avail ? 'Online' : 'Offline';
          eavail.className = 'joint-avail ' + (avail ? 'ok' : 'fail');
          eavail.title = !avail && j.offlineReason ? ('Offline reason: ' + j.offlineReason + (j.error ? ' — ' + j.error : '')) : '';
        }
      }
      var eangle = el('jangle-' + j.joint);
      if (eangle && avail) {
        eangle.innerHTML = (j.angleDegrees !== undefined ? j.angleDegrees.toFixed(1) : '—') + '<span>°</span>';
      }
      var esteps = el('jsteps-' + j.joint);
      if (esteps) esteps.textContent = avail ? (j.stepPosition || j.position || 0) : '—';
      var emov = el('jmoving-' + j.joint);
      if (emov) emov.textContent = j.isMoving ? 'Moving…' : '';
    });

    state.lastJoints = joints;
  }

  // ── API calls ─────────────────────────────────────────────────────────────

  async function connectRobotArm() {
    try {
      var host = (el('piHost') && el('piHost').value.trim()) || 'localhost';
      var port = Number((el('piPort') && el('piPort').value) || 8090);
      var data = await apiRequest('/api/robot-arm/connect', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ host: host, port: port })
      });
      var txt = el('connectionText');
      if (txt) txt.textContent = data.success ? ('Connected to ' + host + ':' + port) : 'Connect failed';
    } catch (e) {
      var txt2 = el('connectionText');
      if (txt2) txt2.textContent = 'Error: ' + e.message;
    }
  }

  async function disconnectRobotArm() {
    try {
      await apiRequest('/api/robot-arm/disconnect', { method: 'POST' });
      var txt = el('connectionText');
      if (txt) txt.textContent = 'Disconnected';
    } catch (e) {
      var txt2 = el('connectionText');
      if (txt2) txt2.textContent = 'Error: ' + e.message;
    }
  }

  async function moveJoint() {
    try {
      var joint = Number((el('jointNumber') && el('jointNumber').value) || 1);
      var angle = Number((el('jointAngle')  && el('jointAngle').value)  || 0);
      var speed = Number((el('moveSpeed')   && el('moveSpeed').value)   || 1500);
      var data = await apiRequest('/api/robot-arm/move', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ joint: joint, angle: angle, speed: speed })
      });
      showMsg(data.success ? ('Joint ' + joint + ' moving to ' + angle + '°') : 'Move failed');
    } catch (e) {
      showMsg('Move error: ' + e.message, true);
    }
  }

  function showStallAlert(show) {
    var alertEl = el('stallAlert');
    if (!alertEl) return;
    alertEl.style.display = show ? 'flex' : 'none';
  }

  // ── Event log (torque / stall debug) ─────────────────────────────────────
  var eventLog = [];
  var MAX_EVENT_LOG = 200;

  function logEvent(level, msg) {
    var ts = new Date().toLocaleTimeString('en-GB', { hour12: false, hour: '2-digit', minute: '2-digit', second: '2-digit' });
    var ms = String(new Date().getMilliseconds()).padStart(3, '0');
    var entry = '[' + ts + '.' + ms + '] [' + level.toUpperCase() + '] ' + msg;
    eventLog.push(entry);
    if (eventLog.length > MAX_EVENT_LOG) eventLog.shift();
    var box = el('eventLogOut');
    if (box) {
      box.textContent = eventLog.slice().reverse().join('\n');
    }
  }

  function clearEventLog() {
    eventLog = [];
    var box = el('eventLogOut');
    if (box) box.textContent = 'Log cleared.';
  }

  // ── Comms log functions ───────────────────────────────────────────────────

  function pushCommsEntry(entry) {
    if (commsPaused) return;
    commsEntries.push(entry);
    if (commsEntries.length > COMMS_LOG_MAX) commsEntries.shift();
    var countEl = el('commsCount');
    if (countEl) countEl.textContent = commsEntries.length + ' / ' + COMMS_LOG_MAX;
    var panel = el('tab-commslog');
    if (panel && panel.classList.contains('active')) renderCommsLog();
  }

  function commsEntryCategory(entry) {
    var url = entry.url || '';
    if (url.indexOf('/api/plc/db125/read') === 0) return 'poll-plc';
    if (url === '/api/robot-arm/status') return 'poll-arm';
    if (url.indexOf('/api/plc/') === 0) return 'plc';
    if (url.indexOf('/api/robot-arm/') === 0) return 'robot';
    if (url === 'evt:joint-state') return 'robot';
    return 'other';
  }

  function commsEntryMatchesFilter(entry) {
    var cat = commsEntryCategory(entry);
    if (commsHidePolls && (cat === 'poll-plc' || cat === 'poll-arm')) return false;
    if (commsFilter === 'all') return true;
    if (commsFilter === 'plc') return cat === 'plc' || cat === 'poll-plc';
    if (commsFilter === 'robot') return cat === 'robot' || cat === 'poll-arm';
    if (commsFilter === 'cmd') return entry.method === 'POST';
    if (commsFilter === 'err') return !entry.ok;
    return true;
  }

  function commsEntrySummary(entry) {
    if (!entry.ok && entry.error) {
      // Special case: /api/robot-arm/status returns 503 when all servos are
      // unavailable, with per-joint offlineReason inside the body. Enrich the
      // ERR row with those reasons so the comms log shows WHY, not just THAT.
      if (entry.url === '/api/robot-arm/status' && entry.resBody && entry.resBody.status && Array.isArray(entry.resBody.status.joints)) {
        var offlineJoints = entry.resBody.status.joints
          .filter(function (j) { return j && j.available === false; })
          .map(function (j) { return 'J' + j.joint + ':' + (j.offlineReason || 'unknown'); });
        if (offlineJoints.length) {
          return 'ERR: ' + entry.error.slice(0, 80) + '  [' + offlineJoints.join(', ') + ']';
        }
      }
      return 'ERR: ' + entry.error.slice(0, 120);
    }
    var url = entry.url || '';
    var res = entry.resBody || {};

    if (url.indexOf('/api/plc/db125/read') >= 0) {
      var tags = res.tags || {};
      var parts = [];
      if (tags.target_x !== undefined) parts.push('X:' + tags.target_x);
      if (tags.target_y !== undefined) parts.push('Y:' + tags.target_y);
      if (tags.target_z !== undefined) parts.push('Z:' + tags.target_z);
      if (tags.home_command)      parts.push('HOME');
      if (tags.pickup_command)    parts.push('PICKUP');
      if (tags.pallet_command)    parts.push('PALLET');
      if (tags.quarantine_command) parts.push('QUARAN');
      if (tags.busy)              parts.push('BUSY');
      if (tags.move_complete)     parts.push('MOVE_DONE');
      return (res.plc_connected ? 'PLC-ON' : 'PLC-OFF') + (parts.length ? '  ' + parts.join(' ') : '');
    }

    if (url === '/api/robot-arm/status') {
      if (!res.connected) return 'Bridge offline';
      var joints = (res.status && res.status.joints) || [];
      var xyz = res.status && res.status.currentXYZ;
      var xyzStr = xyz ? ('XYZ:(' + (xyz.x||0).toFixed(0) + ',' + (xyz.y||0).toFixed(0) + ',' + (xyz.z||0).toFixed(0) + ')') : '';
      var moving = joints.filter(function(j) { return j.isMoving; });
      var offlineList = joints
        .filter(function (j) { return j && j.available === false; })
        .map(function (j) {
          // Bridge now populates offlineReason/offlineSource/error for unavailable joints.
          // Fall back to 'unknown' if a status came from an older bridge build.
          return 'J' + j.joint + ':' + (j.offlineReason || 'unknown');
        });
      var degradedList = joints
        .filter(function (j) { return j && j.available === true && j.degraded === true; })
        .map(function (j) {
          return 'J' + j.joint + ':' + (j.degradedReason || 'transient')
            + '(' + (j.degradedConsecutivePolls || '?') + '/' + (j.degradedThreshold || '?') + ')';
        });
      var faultedList = joints
        .filter(function (j) { return j && j.available === true && j.faulted === true; })
        .map(function (j) {
          return 'J' + j.joint + ':' + (j.faultDescription || ('0x' + (j.faultByte || 0).toString(16)));
        });
      var offlineStr  = offlineList.length  ? '  OFFLINE: '  + offlineList.join(', ')  : '';
      var degradedStr = degradedList.length ? '  DEGRADED: ' + degradedList.join(', ') : '';
      var faultedStr  = faultedList.length  ? '  FAULT: '    + faultedList.join(', ')  : '';
      return joints.length + ' joints'
        + (moving.length ? ' (' + moving.length + ' moving)' : '')
        + offlineStr
        + degradedStr
        + faultedStr
        + (xyzStr ? '  ' + xyzStr : '');
    }

    if (entry.url === 'evt:joint-state') {
      var ev = res || {};
      if (ev.kind === 'offline') {
        return 'JOINT OFFLINE J' + ev.joint
          + ' reason=' + (ev.reason || 'unknown')
          + (ev.source ? ' source=' + ev.source : '')
          + (ev.error ? '  msg: ' + String(ev.error).slice(0, 80) : '');
      }
      if (ev.kind === 'online') {
        return 'JOINT RECOVERED J' + ev.joint
          + (ev.downMs !== null && ev.downMs !== undefined ? ' (was offline ' + (ev.downMs / 1000).toFixed(1) + 's)' : '')
          + (ev.previousReason ? ', last reason: ' + ev.previousReason : '');
      }
      if (ev.kind === 'degraded') {
        return 'JOINT DEGRADED J' + ev.joint
          + ' reason=' + (ev.reason || 'transient')
          + (ev.consecutivePolls !== undefined ? ' polls=' + ev.consecutivePolls + '/' + (ev.threshold || '?') : '')
          + (ev.error ? '  msg: ' + String(ev.error).slice(0, 80) : '');
      }
      if (ev.kind === 'recovered') {
        return 'JOINT BUS-OK J' + ev.joint
          + (ev.previousReason ? ' (was degraded: ' + ev.previousReason + ')' : '');
      }
      if (ev.kind === 'faulted') {
        return 'JOINT FAULT J' + ev.joint
          + ' byte=0x' + (ev.faultByte || 0).toString(16).padStart(2, '0')
          + ' (' + (ev.faultDescription || 'unknown') + ')'
          + (ev.previousFaultByte ? ' [was 0x' + ev.previousFaultByte.toString(16).padStart(2, '0') + ']' : '');
      }
      if (ev.kind === 'fault-cleared') {
        return 'JOINT FAULT CLEARED J' + ev.joint
          + (ev.previousFaultDescription ? ' (was ' + ev.previousFaultDescription + ')' : '');
      }
      return 'JOINT EVENT J' + ev.joint;
    }

    if (url === '/api/robot-arm/command') {
      var cmdName = (entry.reqBody && entry.reqBody.command) || '?';
      var br = res.bridge_response || {};
      return 'CMD:' + cmdName + (br.message ? '  \u2192 ' + br.message.slice(0, 70) : (res.success !== false ? '  \u2192 OK' : '  \u2192 FAIL'));
    }

    if (url.indexOf('/api/robot-arm/move-xyz') >= 0) {
      var req = entry.reqBody || {};
      var br2 = res.bridge_response || {};
      var pfx = 'MOVE-XYZ x=' + req.x + ' y=' + req.y + ' z=' + req.z + ' spd=' + req.speed;
      if (res.stalled || (br2.type === 'stall')) return pfx + '  \u2192 STALL' + (br2.cause ? ': ' + br2.cause : '');
      if (res.success) {
        var angles = (br2.angles || []).map(function(a) { return a.toFixed(1) + '\u00b0'; }).join(',');
        var suffix = '';
        if (br2.wristLockReleased) suffix += '  [WRIST-LOCK RELEASED]';
        return pfx + '  \u2192 OK [' + angles + ']' + suffix;
      }
      // IK failure \u2014 surface the closest position the solver reached.
      var errSuffix = '';
      if (br2.positionErrorMm !== undefined && br2.positionErrorMm !== null) {
        errSuffix = '  (closest=' + Number(br2.positionErrorMm).toFixed(1) + 'mm)';
      }
      return pfx + '  \u2192 ' + (br2.message || 'FAIL') + errSuffix;
    }

    if (url.indexOf('/api/robot-arm/move') >= 0) {
      var req2 = entry.reqBody || {};
      return 'MOVE J' + req2.joint + ' ' + req2.angle + '\u00b0 spd=' + req2.speed + (res.success ? '  \u2192 OK' : '  \u2192 FAIL');
    }

    if (url.indexOf('/api/plc/positions/write') >= 0) {
      var req3 = entry.reqBody || {};
      return 'POS-WRITE: ' + JSON.stringify(req3).slice(0, 80) + (res.success ? '  \u2192 OK' : '  \u2192 FAIL');
    }

    if (url.indexOf('/api/plc/positions/read') >= 0) return 'POS-READ' + (res.plc_connected ? ' OK' : ' PLC-OFF');

    if (url.indexOf('/api/robot-arm/connect') >= 0) return 'CONNECT' + (res.success ? ' OK' : ' FAIL');
    if (url.indexOf('/api/robot-arm/disconnect') >= 0) return 'DISCONNECT';
    if (url.indexOf('/api/robot-arm/stop') >= 0) return 'STOP' + (res.success ? ' OK' : ' FAIL');
    if (url.indexOf('/api/robot-arm/fault-config') >= 0) return 'FAULT-CONFIG' + (entry.method === 'POST' ? ' SAVE' : ' READ') + (res.success ? ' OK' : '');

    return url.split('/').pop() + (res.success !== undefined ? (res.success ? ' OK' : ' FAIL') : '');
  }

  function buildCommsDisplayRows(filtered) {
    if (!commsGroupRepeats) return filtered.slice();

    var groupsByKey = {};
    var order = [];

    filtered.forEach(function (entry) {
      var summary = commsEntrySummary(entry);
      var key = [
        entry.method || '',
        entry.url || '',
        entry.status || '',
        entry.ok === true ? 'ok' : (entry.ok === false ? 'err' : 'na'),
        summary
      ].join('|');

      var group = groupsByKey[key];
      if (!group) {
        group = {
          entry: entry,
          count: 1,
          firstTs: entry.ts,
          lastTs: entry.ts,
          firstSeq: entry.seq,
          lastSeq: entry.seq
        };
        groupsByKey[key] = group;
        order.push(group);
      } else {
        group.count += 1;
        if (entry.ts < group.firstTs) group.firstTs = entry.ts;
        if (entry.ts > group.lastTs) {
          group.lastTs = entry.ts;
          group.entry = entry; // representative entry = newest in group
          group.lastSeq = entry.seq;
        }
        if (entry.seq < group.firstSeq) group.firstSeq = entry.seq;
      }
    });

    // Show newest groups first, same as non-grouped log ordering.
    order.sort(function (a, b) { return b.lastTs - a.lastTs; });
    return order;
  }

  function renderCommsLog() {
    var tbody = el('commsTbody');
    if (!tbody) return;
    var filtered = commsEntries.filter(commsEntryMatchesFilter);
    var displayRows = buildCommsDisplayRows(filtered);
    var countEl = el('commsCount');
    if (countEl) {
      if (commsGroupRepeats) {
        countEl.textContent = displayRows.length + ' grouped rows / ' + filtered.length + ' shown / ' + commsEntries.length + ' total (max ' + COMMS_LOG_MAX + ')';
      } else {
        countEl.textContent = filtered.length + ' shown / ' + commsEntries.length + ' total (max ' + COMMS_LOG_MAX + ')';
      }
    }

    if (!displayRows.length) {
      tbody.innerHTML = '<tr><td colspan="7" style="color:var(--text-muted);text-align:center;padding:2rem">No entries match current filter…</td></tr>';
      return;
    }

    var rows = [];
    for (var i = 0; i < displayRows.length; i++) {
      var rowInfo = displayRows[i];
      var e = rowInfo.entry || rowInfo;
      var repeatCount = rowInfo.count || 1;
      var cat = commsEntryCategory(e);
      var rowClass = !e.ok ? 'comms-row-err' : (cat === 'poll-plc' || cat === 'poll-arm') ? 'comms-row-poll' : cat === 'plc' ? 'comms-row-plc' : 'comms-row-ok';
      var ts = e.ts;
      var timeStr = String(ts.getHours()).padStart(2, '0') + ':' + String(ts.getMinutes()).padStart(2, '0') + ':' + String(ts.getSeconds()).padStart(2, '0') + '.' + String(ts.getMilliseconds()).padStart(3, '0');
      var urlShort = (e.url || '').replace('/api/robot-arm/', 'ARM/').replace('/api/plc/', 'PLC/');
      var statusStr = e.status ? String(e.status) : (e.ok === false ? 'ERR' : '—');
      var statusClass = e.ok ? 'comms-status-ok' : 'comms-status-err';
      var latStr = e.latencyMs !== null ? e.latencyMs + 'ms' : '—';
      var summary = commsEntrySummary(e);
      if (repeatCount > 1) summary += '  (x' + repeatCount + ')';
      rows.push(
        '<tr class="' + rowClass + '" data-comms-seq="' + e.seq + '" data-group-count="' + repeatCount + '">' +
        '<td>' + e.seq + '</td>' +
        '<td>' + timeStr + '</td>' +
        '<td>' + e.method + '</td>' +
        '<td>' + urlShort + '</td>' +
        '<td><span class="' + statusClass + '">' + statusStr + '</span></td>' +
        '<td>' + latStr + '</td>' +
        '<td><span class="comms-summary" title="' + summary.replace(/&/g,'&amp;').replace(/"/g, '&quot;') + '">' + summary.replace(/&/g,'&amp;').replace(/</g,'&lt;') + '</span></td>' +
        '</tr>'
      );
    }
    tbody.innerHTML = rows.join('');

    tbody.querySelectorAll('tr[data-comms-seq]').forEach(function (row) {
      row.addEventListener('click', function () {
        var seq = Number(row.getAttribute('data-comms-seq'));
        var groupCount = Number(row.getAttribute('data-group-count')) || 1;
        for (var j = 0; j < commsEntries.length; j++) {
          if (commsEntries[j].seq === seq) { showCommsDetail(commsEntries[j], groupCount); break; }
        }
      });
    });
  }

  function showCommsDetail(entry, groupCount) {
    var detail = el('commsDetail');
    var title  = el('commsDetailTitle');
    var reqEl  = el('commsDetailReq');
    var resEl  = el('commsDetailRes');
    if (!detail) return;
    var ts = entry.ts;
    var timeStr = ts.toISOString().slice(11, 23);
    if (title) title.textContent = '#' + entry.seq + '  ' + entry.method + ' ' + entry.url + '  at ' + timeStr + '  (' + (entry.latencyMs !== null ? entry.latencyMs + 'ms' : '—') + ')';
    if (reqEl) reqEl.textContent = entry.reqBody ? JSON.stringify(entry.reqBody, null, 2) : '(no request body)';
    if (resEl) {
      var txt = '';
      if ((groupCount || 1) > 1) txt += 'Grouped repeats: ' + groupCount + ' similar entries\n\n';
      if (entry.error) txt += 'ERROR: ' + entry.error + '\n\n';
      txt += entry.resBody ? JSON.stringify(entry.resBody, null, 2) : (entry.status ? '(empty response)' : '(no response received — network error)');
      resEl.textContent = txt;
    }
    detail.style.display = '';
    detail.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  }

  function clearCommsLog() {
    commsEntries = [];
    commsSeq = 0;
    var tbody = el('commsTbody');
    if (tbody) tbody.innerHTML = '<tr><td colspan="7" style="color:var(--text-muted);text-align:center;padding:2rem">Log cleared.</td></tr>';
    var countEl = el('commsCount');
    if (countEl) countEl.textContent = '0 entries';
    var detail = el('commsDetail');
    if (detail) detail.style.display = 'none';
  }

  function exportCommsCsv() {
    if (!commsEntries.length) { showMsg('No comms data to export', true); return; }
    var rows = ['seq,time_iso,method,url,http_status,ok,latency_ms,error,request_body,response_body'];
    commsEntries.forEach(function (e) {
      function q(v) { return '"' + String(v === null || v === undefined ? '' : v).replace(/"/g, '""') + '"'; }
      rows.push([
        e.seq,
        e.ts.toISOString(),
        e.method,
        q(e.url),
        e.status || '',
        e.ok ? 'true' : 'false',
        e.latencyMs !== null ? e.latencyMs : '',
        q(e.error || ''),
        q(e.reqBody ? JSON.stringify(e.reqBody).slice(0, 300) : ''),
        q(e.resBody ? JSON.stringify(e.resBody).slice(0, 300) : '')
      ].join(','));
    });
    var blob = new Blob([rows.join('\n')], { type: 'text/csv;charset=utf-8;' });
    var csvUrl = URL.createObjectURL(blob);
    var link = document.createElement('a');
    link.href = csvUrl;
    link.download = 'robot-arm-comms-' + new Date().toISOString().slice(0, 19).replace(/:/g, '-') + '.csv';
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
    URL.revokeObjectURL(csvUrl);
    showMsg('Comms CSV exported (' + commsEntries.length + ' entries)');
  }

  function setCommsPaused(paused) {
    commsPaused = !!paused;
    var pauseBtn = el('commsPauseBtn');
    if (!pauseBtn) return;

    var icon = commsPaused ? 'play_arrow' : 'pause';
    var label = commsPaused ? 'Resume' : 'Pause';
    pauseBtn.setAttribute('aria-pressed', commsPaused ? 'true' : 'false');
    pauseBtn.title = commsPaused ? 'Resume comms log updates' : 'Pause comms log updates';
    pauseBtn.innerHTML = '<i class="material-icons" style="font-size:14px">' + icon + '</i> ' + label;
  }

  async function moveXYZ() {
    var x = Number((el('targetX') && el('targetX').value) || 0);
    var y = Number((el('targetY') && el('targetY').value) || 0);
    var z = Number((el('targetZ') && el('targetZ').value) || 0);
    var speed = Number((el('xyzSpeed') && el('xyzSpeed').value) || getSharedSpeed());
    var msgEl = el('xyzMsg');
    showStallAlert(false);
    logEvent('info', 'moveXYZ → X=' + x + ' Y=' + y + ' Z=' + z + ' spd=' + speed);
    try {
      var data = await apiRequest('/api/robot-arm/move-xyz', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ x: x, y: y, z: z, speed: speed })
      });
      var resp = data.bridge_response || {};
      if (data.stalled || resp.type === 'stall') {
        var cause = resp.cause ? (' | ' + resp.cause) : '';
        logEvent('error', 'STALL DETECTED' + cause);
        showStallAlert(true);
        if (msgEl) { msgEl.textContent = resp.message || 'Stall detected — motors stopped'; msgEl.style.color = 'var(--status-danger)'; }
      } else if (data.success) {
        var angles = (resp.angles || []).map(function (a) { return a.toFixed(1) + '\u00b0'; }).join(', ');
        logEvent('info', 'Move done → [' + angles + ']');
        if (msgEl) { msgEl.textContent = 'Done \u2192 [' + angles + ']'; msgEl.style.color = 'var(--status-success)'; }
      } else {
        logEvent('warn', 'Move failed: ' + (resp.message || JSON.stringify(resp)));
        if (msgEl) { msgEl.textContent = resp.message || 'Move failed'; msgEl.style.color = 'var(--status-danger)'; }
      }
    } catch (e) {
      logEvent('error', 'moveXYZ exception: ' + e.message);
      if (msgEl) { msgEl.textContent = 'Error: ' + e.message; msgEl.style.color = 'var(--status-danger)'; }
    }
  }

  // ── XYZ jog: step the tip by a fixed distance from where it is now ──
  var JOG_STEPS = [-25, -10, -5, 5, 10, 25];
  var jogBusy = false;
  function initJog() {
    var rows = el('jogRows');
    if (!rows) return;
    rows.innerHTML = ['X', 'Y', 'Z'].map(function (axis) {
      return '<div style="display:flex;align-items:center;gap:0.35rem;margin-bottom:0.4rem">' +
        '<b style="width:1.2rem">' + axis + '</b>' +
        JOG_STEPS.map(function (s) {
          return '<button class="ra-btn ra-btn-ghost ra-btn-sm jog-btn" data-axis="' + axis.toLowerCase() + '" data-step="' + s +
            '" style="min-width:3.4rem" disabled>' + (s > 0 ? '+' : '−') + Math.abs(s) + '</button>';
        }).join('') + '<span style="font-size:0.75rem;color:var(--text-muted)">mm</span></div>';
    }).join('');
    rows.addEventListener('click', function (ev) {
      var b = ev.target.closest('.jog-btn');
      if (b && !b.disabled) jogXYZ(b.dataset.axis, Number(b.dataset.step));
    });
    var mv = el('moveXYZBtn');
    setJogEnabled(!!mv && !mv.disabled);   // follow Manual Override if it is already on
  }
  function setJogEnabled(enabled) {
    document.querySelectorAll('.jog-btn').forEach(function (b) { b.disabled = !enabled; });
  }
  async function jogXYZ(axis, step) {
    var msgEl = el('jogMsg');
    function say(t, bad) { if (msgEl) { msgEl.textContent = t; msgEl.style.color = bad ? 'var(--status-danger)' : 'var(--status-success)'; } }
    if (jogBusy) { say('Wait for the current jog to finish', true); return; }
    if (!latestXyz) { say('No position reading yet', true); return; }
    var target = { x: latestXyz.x, y: latestXyz.y, z: latestXyz.z };
    target[axis] += step;
    var speed = Number((el('xyzSpeed') && el('xyzSpeed').value) || getSharedSpeed());
    jogBusy = true;
    setJogEnabled(false);
    say('Jogging ' + axis.toUpperCase() + ' ' + (step > 0 ? '+' : '') + step + ' mm…');
    showStallAlert(false);
    logEvent('info', 'jog ' + axis.toUpperCase() + ' ' + step + ' mm → X=' + target.x.toFixed(1) + ' Y=' + target.y.toFixed(1) + ' Z=' + target.z.toFixed(1));
    try {
      var data = await apiRequest('/api/robot-arm/move-xyz', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ x: target.x, y: target.y, z: target.z, speed: speed })
      });
      var resp = data.bridge_response || {};
      if (data.stalled || resp.type === 'stall') { showStallAlert(true); say(resp.message || 'Stall detected — motors stopped', true); }
      else if (data.success) say('Done: ' + axis.toUpperCase() + ' ' + (step > 0 ? '+' : '') + step + ' mm');
      else say(resp.message || 'Jog failed (target may be out of reach)', true);
    } catch (e) {
      say('Error: ' + e.message, true);
    } finally {
      jogBusy = false;
      var ov = el('moveXYZBtn');
      setJogEnabled(!!ov && !ov.disabled);
    }
  }

  function renderCurrentXYZ(xyz) {
    function setVal(id, v) {
      var e = el(id);
      if (!e) return;
      if (v === null || v === undefined) { e.innerHTML = '—<span>mm</span>'; return; }
      e.innerHTML = v.toFixed(1) + '<span>mm</span>';
    }
    setVal('curX', xyz ? xyz.x : null);
    setVal('curY', xyz ? xyz.y : null);
    setVal('curZ', xyz ? xyz.z : null);
    setVal('posCurX', xyz ? xyz.x : null);
    setVal('posCurY', xyz ? xyz.y : null);
    setVal('posCurZ', xyz ? xyz.z : null);
    // Keep the latest reading around for the "Use Current" buttons on the
    // Positions tab. Each tab refresh updates it.
    latestXyz = xyz || null;
  }

  function initXyzGraphCanvas() {
    xyzGraph.canvas = el('xyzGraphCanvas');
    renderXyzGraphCanvas();
    jointGraph.canvas = el('jointGraphCanvas');
    renderJointGraphCanvas();
  }

  function addXyzPointToGraph(xyz) {
    if (!xyz) return;
    var xVal = Number(xyz.x);
    var yVal = Number(xyz.y);
    var zVal = Number(xyz.z);
    if (!Number.isFinite(xVal) || !Number.isFinite(yVal) || !Number.isFinite(zVal)) return;

    var now = new Date();
    var label = now.getHours() + ':' + String(now.getMinutes()).padStart(2, '0') + ':' + String(now.getSeconds()).padStart(2, '0');

    xyzGraph.labels.push(label);
    xyzGraph.xSeries.push(xVal);
    xyzGraph.ySeries.push(yVal);
    xyzGraph.zSeries.push(zVal);

    while (xyzGraph.labels.length > xyzGraph.maxPoints) xyzGraph.labels.shift();
    while (xyzGraph.xSeries.length > xyzGraph.maxPoints) xyzGraph.xSeries.shift();
    while (xyzGraph.ySeries.length > xyzGraph.maxPoints) xyzGraph.ySeries.shift();
    while (xyzGraph.zSeries.length > xyzGraph.maxPoints) xyzGraph.zSeries.shift();
  }

  function clearXyzGraphData() {
    xyzGraph.labels = [];
    xyzGraph.xSeries = [];
    xyzGraph.ySeries = [];
    xyzGraph.zSeries = [];
    setGraphXyzReadout(null);
    renderXyzGraphCanvas();
  }

  function clearJointGraphData() {
    jointGraph.labels = [];
    jointGraph.joint1 = [];
    jointGraph.joint2 = [];
    jointGraph.joint3 = [];
    jointGraph.joint4 = [];
    jointGraph.joint5 = [];
    jointGraph.joint6 = [];
    setGraphJointReadout(null);
    renderJointGraphCanvas();
  }

  function clearAllGraphData() {
    clearXyzGraphData();
    clearJointGraphData();
  }

  function exportXyzGraphCsv() {
    if (!xyzGraph.labels.length) {
      showMsg('No graph data to export', true);
      return;
    }

    var rows = ['time,x_mm,y_mm,z_mm'];
    for (var i = 0; i < xyzGraph.labels.length; i++) {
      var row = [
        xyzGraph.labels[i],
        xyzGraph.xSeries[i],
        xyzGraph.ySeries[i],
        xyzGraph.zSeries[i]
      ];
      rows.push(row.join(','));
    }

    var csvText = rows.join('\n');
    var csvBlob = new Blob([csvText], { type: 'text/csv;charset=utf-8;' });
    var csvUrl = URL.createObjectURL(csvBlob);
    var link = document.createElement('a');
    link.href = csvUrl;
    link.download = 'robot-arm-xyz-graph.csv';
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
    URL.revokeObjectURL(csvUrl);

    showMsg('CSV exported (' + xyzGraph.labels.length + ' points)');
  }

  function renderXyzGraphCanvas() {
    var canvas = xyzGraph.canvas || el('xyzGraphCanvas');
    if (!canvas) return;
    xyzGraph.canvas = canvas;

    var ctx = canvas.getContext('2d');
    if (!ctx) return;

    var width = canvas.width;
    var height = canvas.height;
    ctx.clearRect(0, 0, width, height);

    // Chart area with margins for labels.
    var left = 56;
    var right = width - 16;
    var top = 16;
    var bottom = height - 30;
    var chartWidth = right - left;
    var chartHeight = bottom - top;

    ctx.fillStyle = 'rgba(5, 12, 28, 0.65)';
    ctx.fillRect(left, top, chartWidth, chartHeight);
    ctx.strokeStyle = 'rgba(140, 170, 210, 0.35)';
    ctx.strokeRect(left, top, chartWidth, chartHeight);

    var allValues = xyzGraph.xSeries.concat(xyzGraph.ySeries, xyzGraph.zSeries);
    if (!allValues.length) {
      ctx.fillStyle = '#a8b7d1';
      ctx.font = '14px sans-serif';
      ctx.fillText('Waiting for XYZ samples...', left + 14, top + 24);
      return;
    }

    var minVal = Math.min.apply(null, allValues);
    var maxVal = Math.max.apply(null, allValues);
    if (minVal === maxVal) {
      minVal = minVal - 1;
      maxVal = maxVal + 1;
    }

    function valueToY(v) {
      var ratio = (v - minVal) / (maxVal - minVal);
      return bottom - (ratio * chartHeight);
    }

    function indexToX(index, total) {
      if (total <= 1) return left;
      return left + (index * chartWidth / (total - 1));
    }

    // Y axis labels.
    ctx.fillStyle = '#c8d5ea';
    ctx.font = '12px monospace';
    var yTopLabel = maxVal.toFixed(1) + ' mm';
    var yMidLabel = ((maxVal + minVal) / 2).toFixed(1) + ' mm';
    var yBotLabel = minVal.toFixed(1) + ' mm';
    ctx.fillText(yTopLabel, 6, top + 4);
    ctx.fillText(yMidLabel, 6, top + chartHeight / 2 + 4);
    ctx.fillText(yBotLabel, 6, bottom + 4);

    // Guide lines.
    ctx.strokeStyle = 'rgba(180, 200, 230, 0.2)';
    ctx.beginPath();
    ctx.moveTo(left, top);
    ctx.lineTo(right, top);
    ctx.moveTo(left, top + chartHeight / 2);
    ctx.lineTo(right, top + chartHeight / 2);
    ctx.moveTo(left, bottom);
    ctx.lineTo(right, bottom);
    ctx.stroke();

    function drawSeries(values, color) {
      if (!values.length) return;
      ctx.beginPath();
      for (var i = 0; i < values.length; i++) {
        var x = indexToX(i, values.length);
        var y = valueToY(values[i]);
        if (i === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      }
      ctx.strokeStyle = color;
      ctx.lineWidth = 2;
      ctx.stroke();
    }

    drawSeries(xyzGraph.xSeries, '#42a5f5');
    drawSeries(xyzGraph.ySeries, '#66bb6a');
    drawSeries(xyzGraph.zSeries, '#ef5350');

    // Simple legend.
    ctx.font = '12px sans-serif';
    ctx.fillStyle = '#42a5f5';
    ctx.fillText('X', right - 86, top + 14);
    ctx.fillStyle = '#66bb6a';
    ctx.fillText('Y', right - 64, top + 14);
    ctx.fillStyle = '#ef5350';
    ctx.fillText('Z', right - 42, top + 14);

    // Time labels for first and latest point.
    var firstLabel = xyzGraph.labels[0] || '';
    var lastLabel = xyzGraph.labels[xyzGraph.labels.length - 1] || '';
    ctx.fillStyle = '#a8b7d1';
    ctx.font = '11px monospace';
    ctx.fillText(firstLabel, left, height - 8);
    var lastWidth = ctx.measureText(lastLabel).width;
    ctx.fillText(lastLabel, right - lastWidth, height - 8);
  }

  function updateXyzGraph(xyz) {
    addXyzPointToGraph(xyz);
    setGraphXyzReadout(xyz);
    renderXyzGraphCanvas();
  }

  function setGraphXyzReadout(xyz) {
    function setValue(id, value, unit) {
      var node = el(id);
      if (!node) return;
      if (!Number.isFinite(value)) {
        node.textContent = '— ' + unit;
        return;
      }
      node.textContent = value.toFixed(1) + ' ' + unit;
    }

    var xVal = xyz ? Number(xyz.x) : NaN;
    var yVal = xyz ? Number(xyz.y) : NaN;
    var zVal = xyz ? Number(xyz.z) : NaN;
    setValue('graphXValue', xVal, 'mm');
    setValue('graphYValue', yVal, 'mm');
    setValue('graphZValue', zVal, 'mm');
  }

  function addJointPointToGraph(joints) {
    if (!joints || !joints.length) return;

    var byJoint = {};
    joints.forEach(function (j) {
      byJoint[j.joint] = j;
    });

    var now = new Date();
    var label = now.getHours() + ':' + String(now.getMinutes()).padStart(2, '0') + ':' + String(now.getSeconds()).padStart(2, '0');
    jointGraph.labels.push(label);

    function pushJointValue(jointNumber, seriesKey) {
      var jointData = byJoint[jointNumber];
      var angle = jointData ? Number(jointData.angleDegrees) : NaN;
      jointGraph[seriesKey].push(Number.isFinite(angle) ? angle : NaN);
    }

    pushJointValue(1, 'joint1');
    pushJointValue(2, 'joint2');
    pushJointValue(3, 'joint3');
    pushJointValue(4, 'joint4');
    pushJointValue(5, 'joint5');
    pushJointValue(6, 'joint6');

    while (jointGraph.labels.length > jointGraph.maxPoints) jointGraph.labels.shift();
    while (jointGraph.joint1.length > jointGraph.maxPoints) jointGraph.joint1.shift();
    while (jointGraph.joint2.length > jointGraph.maxPoints) jointGraph.joint2.shift();
    while (jointGraph.joint3.length > jointGraph.maxPoints) jointGraph.joint3.shift();
    while (jointGraph.joint4.length > jointGraph.maxPoints) jointGraph.joint4.shift();
    while (jointGraph.joint5.length > jointGraph.maxPoints) jointGraph.joint5.shift();
    while (jointGraph.joint6.length > jointGraph.maxPoints) jointGraph.joint6.shift();
  }

  function renderJointGraphCanvas() {
    var canvas = jointGraph.canvas || el('jointGraphCanvas');
    if (!canvas) return;
    jointGraph.canvas = canvas;

    var ctx = canvas.getContext('2d');
    if (!ctx) return;

    var width = canvas.width;
    var height = canvas.height;
    ctx.clearRect(0, 0, width, height);

    var left = 56;
    var right = width - 16;
    var top = 16;
    var bottom = height - 30;
    var chartWidth = right - left;
    var chartHeight = bottom - top;

    ctx.fillStyle = 'rgba(5, 12, 28, 0.65)';
    ctx.fillRect(left, top, chartWidth, chartHeight);
    ctx.strokeStyle = 'rgba(140, 170, 210, 0.35)';
    ctx.strokeRect(left, top, chartWidth, chartHeight);

    var allSeries = [
      jointGraph.joint1, jointGraph.joint2, jointGraph.joint3,
      jointGraph.joint4, jointGraph.joint5, jointGraph.joint6
    ];
    var allValues = [];
    allSeries.forEach(function (series) {
      series.forEach(function (val) {
        if (Number.isFinite(val)) allValues.push(val);
      });
    });

    if (!allValues.length) {
      ctx.fillStyle = '#a8b7d1';
      ctx.font = '14px sans-serif';
      ctx.fillText('Waiting for joint samples...', left + 14, top + 24);
      return;
    }

    var minVal = Math.min.apply(null, allValues);
    var maxVal = Math.max.apply(null, allValues);
    if (minVal === maxVal) {
      minVal = minVal - 1;
      maxVal = maxVal + 1;
    }

    function valueToY(v) {
      var ratio = (v - minVal) / (maxVal - minVal);
      return bottom - (ratio * chartHeight);
    }

    function indexToX(index, total) {
      if (total <= 1) return left;
      return left + (index * chartWidth / (total - 1));
    }

    ctx.fillStyle = '#c8d5ea';
    ctx.font = '12px monospace';
    ctx.fillText(maxVal.toFixed(1) + ' deg', 6, top + 4);
    ctx.fillText(((maxVal + minVal) / 2).toFixed(1) + ' deg', 6, top + chartHeight / 2 + 4);
    ctx.fillText(minVal.toFixed(1) + ' deg', 6, bottom + 4);

    ctx.strokeStyle = 'rgba(180, 200, 230, 0.2)';
    ctx.beginPath();
    ctx.moveTo(left, top);
    ctx.lineTo(right, top);
    ctx.moveTo(left, top + chartHeight / 2);
    ctx.lineTo(right, top + chartHeight / 2);
    ctx.moveTo(left, bottom);
    ctx.lineTo(right, bottom);
    ctx.stroke();

    function drawSeries(values, color) {
      if (!values.length) return;
      ctx.beginPath();
      var started = false;
      for (var i = 0; i < values.length; i++) {
        var value = values[i];
        if (!Number.isFinite(value)) {
          started = false;
          continue;
        }
        var x = indexToX(i, values.length);
        var y = valueToY(value);
        if (!started) {
          ctx.moveTo(x, y);
          started = true;
        } else {
          ctx.lineTo(x, y);
        }
      }
      ctx.strokeStyle = color;
      ctx.lineWidth = 1.6;
      ctx.stroke();
    }

    drawSeries(jointGraph.joint1, '#42a5f5');
    drawSeries(jointGraph.joint2, '#66bb6a');
    drawSeries(jointGraph.joint3, '#ef5350');
    drawSeries(jointGraph.joint4, '#ffca28');
    drawSeries(jointGraph.joint5, '#ab47bc');
    drawSeries(jointGraph.joint6, '#26c6da');

    ctx.font = '11px sans-serif';
    var legend = [
      { label: 'J1', color: '#42a5f5' },
      { label: 'J2', color: '#66bb6a' },
      { label: 'J3', color: '#ef5350' },
      { label: 'J4', color: '#ffca28' },
      { label: 'J5', color: '#ab47bc' },
      { label: 'J6', color: '#26c6da' }
    ];
    var legendX = right - 168;
    var legendY = top + 12;
    legend.forEach(function (item, index) {
      var col = index % 3;
      var row = Math.floor(index / 3);
      ctx.fillStyle = item.color;
      ctx.fillText(item.label, legendX + (col * 56), legendY + (row * 14));
    });

    var firstLabel = jointGraph.labels[0] || '';
    var lastLabel = jointGraph.labels[jointGraph.labels.length - 1] || '';
    ctx.fillStyle = '#a8b7d1';
    ctx.font = '11px monospace';
    ctx.fillText(firstLabel, left, height - 8);
    var lastWidth = ctx.measureText(lastLabel).width;
    ctx.fillText(lastLabel, right - lastWidth, height - 8);
  }

  function updateJointGraph(joints) {
    addJointPointToGraph(joints);
    setGraphJointReadout(joints);
    renderJointGraphCanvas();
  }

  function setGraphJointReadout(joints) {
    var byJoint = {};
    (joints || []).forEach(function (joint) {
      byJoint[joint.joint] = joint;
    });

    function setJointValue(id, jointNumber) {
      var node = el(id);
      if (!node) return;
      var jointData = byJoint[jointNumber];
      var angle = jointData ? Number(jointData.angleDegrees) : NaN;
      if (!Number.isFinite(angle)) {
        node.textContent = '— deg';
        return;
      }
      node.textContent = angle.toFixed(1) + ' deg';
    }

    setJointValue('graphJ1Value', 1);
    setJointValue('graphJ2Value', 2);
    setJointValue('graphJ3Value', 3);
    setJointValue('graphJ4Value', 4);
    setJointValue('graphJ5Value', 5);
    setJointValue('graphJ6Value', 6);
  }

  // ── PLC auto-move ─────────────────────────────────────────────────────────

  function renderPlcTargetXYZ(tags, plcConnected) {
    function setTargetVal(id, v, unit) {
      var e = el(id);
      if (!e) return;
      if (!plcConnected || v === null || v === undefined) { e.innerHTML = '—<span>' + unit + '</span>'; return; }
      e.innerHTML = v + '<span>' + unit + '</span>';
    }
    setTargetVal('plcTargetX',     tags ? tags.target_x : null, 'mm');
    setTargetVal('plcTargetY',     tags ? tags.target_y : null, 'mm');
    setTargetVal('plcTargetZ',     tags ? tags.target_z : null, 'mm');
    setTargetVal('plcTargetSpeed', tags ? tags.speed    : null, 'mm/s');
  }

  async function plcAutoTick() {
    if (plcAuto.manualOverride) return;
    if (plcAuto.moveRequestInFlight) return;
    var plcData = plcAuto.latestPlcData;
    if (!plcData || !plcData.plc_connected) return;
    if (!state.bridgeConnected) return;
    var tags = plcData.tags || {};
    var x = tags.target_x, y = tags.target_y, z = tags.target_z;
    var speed = tags.speed || 1500;
    if (x === undefined || y === undefined || z === undefined) return;
    var targetKey = [x, y, z, speed].join('|');
    if (plcAuto.lastSentTargetKey === targetKey) return;
    plcAuto.moveRequestInFlight = true;
    try {
      await apiRequest('/api/robot-arm/move-xyz', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ x: x, y: y, z: z, speed: speed })
      });
      plcAuto.lastSentTargetKey = targetKey;
    } catch (_) {}
    plcAuto.moveRequestInFlight = false;
  }

  function startPlcAutoMove() {
    if (plcAuto.timer) window.clearInterval(plcAuto.timer);
    plcAuto.timer = window.setInterval(plcAutoTick, plcAuto.intervalMs);
  }

  function stopPlcAutoMove() {
    if (plcAuto.timer) { window.clearInterval(plcAuto.timer); plcAuto.timer = null; }
  }

  // The Manual Override switch also appears on the Positions tab
  // (manualOverrideToggle2); keep both switches and countdowns showing the same state.
  function syncOverrideMirror() {
    var on = !!plcAuto.manualOverride;
    ['manualOverrideToggle', 'manualOverrideToggle2'].forEach(function (id) {
      var t = el(id);
      if (t) t.checked = on;
    });
    var c1 = el('overrideCountdown'), c2 = el('overrideCountdown2');
    if (c1 && c2) { c2.textContent = c1.textContent; c2.style.display = c1.style.display; }
  }

  // The backend owns the Manual Override (it survives service restarts and
  // page reloads), so the page follows it instead of trusting its own toggle state.
  function syncOverrideFromBackend(active, remaining) {
    var cd = el('overrideCountdown');
    if (active) {
      var wasOn = plcAuto.manualOverride;
      plcAuto.manualOverride = true;
      plcAuto.overrideSecsLeft = remaining;
      if (!plcAuto.overrideCountdownTimer) plcAuto.overrideCountdownTimer = window.setInterval(tickOverrideCountdown, 1000);
      if (cd) {
        cd.textContent = Math.floor(remaining / 60) + ':' + (remaining % 60 < 10 ? '0' : '') + (remaining % 60);
        cd.style.display = '';
      }
      if (!wasOn) setManualMoveEnabled(true);
    } else if (plcAuto.manualOverride) {
      plcAuto.manualOverride = false;
      plcAuto.overrideSecsLeft = 0;
      if (plcAuto.overrideCountdownTimer) { window.clearInterval(plcAuto.overrideCountdownTimer); plcAuto.overrideCountdownTimer = null; }
      if (cd) cd.style.display = 'none';
      setManualMoveEnabled(false);
    }
    syncOverrideMirror();
  }

  function tickOverrideCountdown() {
    plcAuto.overrideSecsLeft -= 1;
    var cdEl = el('overrideCountdown');
    // In Manual / Web Program mode the mode bar owns the override (it renews
    // it with a heartbeat), so the 10-minute countdown must not hand control
    // back to the PLC mid-session.
    if (plcAuto.overrideSecsLeft <= 0 && window.sf2ArmMode && window.sf2ArmMode !== 'plc') {
      plcAuto.overrideSecsLeft = 600;
    }
    if (plcAuto.overrideSecsLeft <= 0) {
      disableManualOverride();
    } else {
      var m = Math.floor(plcAuto.overrideSecsLeft / 60);
      var s = plcAuto.overrideSecsLeft % 60;
      if (cdEl) cdEl.textContent = m + ':' + (s < 10 ? '0' : '') + s;
      syncOverrideMirror();
    }
  }

  function setManualMoveEnabled(enabled) {
    ['targetX', 'targetY', 'targetZ', 'xyzSpeed', 'moveXYZBtn'].forEach(function (id) {
      var e = el(id);
      if (e) e.disabled = !enabled;
    });
    for (var joint = 1; joint <= 6; joint++) {
      ['jslider-', 'jinput-', 'jgo-'].forEach(function (prefix) {
        var ctrl = el(prefix + joint);
        if (ctrl) ctrl.disabled = !enabled;
      });
    }
    if (!jogBusy) setJogEnabled(enabled);
    var lock = el('manualMoveLock');
    if (lock) lock.style.display = enabled ? 'none' : '';
    applyTaughtButtonState(!!taughtPollTimer);
    syncOverrideMirror();
  }

  function enableManualOverride() {
    plcAuto.manualOverride = true;
    plcAuto.overrideSecsLeft = 600; // 10 min
    if (plcAuto.overrideCountdownTimer) window.clearInterval(plcAuto.overrideCountdownTimer);
    plcAuto.overrideCountdownTimer = window.setInterval(tickOverrideCountdown, 1000);
    var cdEl = el('overrideCountdown');
    if (cdEl) { cdEl.textContent = '10:00'; cdEl.style.display = ''; }
    setManualMoveEnabled(true);
    updatePlcAutoBadge();
    showMsg('Manual override ON — PLC auto-move paused for 10 min');
  }

  function disableManualOverride() {
    plcAuto.manualOverride = false;
    plcAuto.overrideSecsLeft = 0;
    if (plcAuto.overrideCountdownTimer) { window.clearInterval(plcAuto.overrideCountdownTimer); plcAuto.overrideCountdownTimer = null; }
    var cdEl = el('overrideCountdown');
    if (cdEl) cdEl.style.display = 'none';
    var tog = el('manualOverrideToggle');
    if (tog) tog.checked = false;
    setManualMoveEnabled(false);
    updatePlcAutoBadge();
    showMsg('Manual override OFF — PLC auto-move resumed');
  }

  // Stop everything: cancel the Program tab loop, Cycle All and the gripper loop first (so nothing
  // restarts the moment the arm halts), then stop the arm and switch torque off.
  async function stopAll() {
    taughtCycleRunning = false;
    gripLoopRunning = false;
    var progWasRunning = false;
    try { progWasRunning = !!(window.sf2CancelProgram && window.sf2CancelProgram()); } catch (_) {}
    try {
      await apiRequest('/api/robot-arm/stop', { method: 'POST' });
    } catch (e) {
      showMsg('Stop error: ' + e.message, true);
    }
    try {
      await cmd({ command: 'setTorqueAll', enabled: false });
      logEvent('warn', 'Stop: all runs cancelled, torque OFF' + (progWasRunning ? ' (program loop cancelled)' : ''));
      showMsg('Stopped: all runs cancelled, torque off');
    } catch (e) {
      showMsg('Stopped, but torque could not be turned off: ' + e.message, true);
    }
  }

  async function eStop() {
    logEvent('warn', 'E-STOP triggered — user action');
    try {
      await cmd({ command: 'stopAllJoints' });
      logEvent('warn', 'E-STOP: stopAllJoints sent OK');
      showMsg('E-STOP sent');
    } catch (e) {
      try {
        await apiRequest('/api/robot-arm/stop', { method: 'POST' });
        logEvent('warn', 'E-STOP: fallback REST stop sent OK');
        showMsg('E-STOP sent');
      } catch (e2) {
        logEvent('error', 'E-STOP failed: ' + e2.message);
        showMsg('E-STOP error: ' + e2.message, true);
      }
    }
  }

  async function homeAll() {
    try {
      // No bridge-side homeAll command on this arm — the backend drives a
      // straight-line move to its known PLC_AUTO_HOME_WAYPOINT instead.
      await apiRequest('/api/robot-arm/home', { method: 'POST' });
      showMsg('Homing…');
    } catch (e) {
      showMsg('Home error: ' + e.message, true);
    }
  }

  async function setTorqueAll(enabled) {
    logEvent('info', 'setTorqueAll(' + (enabled ? 'ON' : 'OFF') + ') — user action');
    try {
      await cmd({ command: 'setTorqueAll', enabled: enabled });
      logEvent(enabled ? 'info' : 'warn', 'Torque ' + (enabled ? 'ON — all joints holding' : 'OFF — all joints free'));
      showMsg(enabled ? 'Torque enabled — joints holding position' : 'Torque disabled — joints free to move');
    } catch (e) {
      logEvent('error', 'setTorqueAll error: ' + e.message);
      showMsg('Torque error: ' + e.message, true);
    }
  }

  async function setSpeed() {
    try {
      var joint = Number((el('speedJoint') && el('speedJoint').value) || 1);
      var speed = Number((el('speedValue') && el('speedValue').value) || 1500);
      await cmd({ command: 'setSpeed', joint: joint, speed: speed });
      showMsg('Speed set for joint ' + joint);
    } catch (e) {
      showMsg('Speed error: ' + e.message, true);
    }
  }

  async function setAccel() {
    try {
      var joint = Number((el('speedJoint') && el('speedJoint').value) || 1);
      var accel = Number((el('accelValue') && el('accelValue').value) || 50);
      await cmd({ command: 'setAcceleration', joint: joint, acceleration: accel });
      showMsg('Acceleration set for joint ' + joint);
    } catch (e) {
      showMsg('Accel error: ' + e.message, true);
    }
  }

  async function scanServos(maxId) {
    var outId = maxId > 20 ? 'dbgScanOut' : 'scanOut';
    dbgOut(outId, 'Scanning IDs 1-' + maxId + '…');
    try {
      var timeout = maxId > 20 ? 180 : 15;
      var d = await cmd({ command: 'scanServos', maxId: maxId, baudRates: [1000000], timeout: 100, _recvTimeout: timeout }, timeout);
      dbgOut(outId, d.bridge_response || d);
    } catch (e) {
      dbgOut(outId, { error: e.message });
    }
  }

  async function copyStatusToClipboard() {
    var box = el('statusBox');
    if (!box || !box.textContent) return;
    try { await navigator.clipboard.writeText(box.textContent); } catch (_) {
      var ta = document.createElement('textarea');
      ta.value = box.textContent;
      document.body.appendChild(ta); ta.select(); document.execCommand('copy'); document.body.removeChild(ta);
    }
    showMsg('Status JSON copied');
  }

  // ── polling ───────────────────────────────────────────────────────────────

  function pushJointStateEvent(joint, kind, payload) {
    // Status codes are chosen to drive the row styling in renderCommsLog():
    //   503  → !ok → comms-row-err (red row): offline
    //   207  → !ok → comms-row-err (red row): degraded (still serving, but glitching)
    //   200  →  ok → normal row: online / recovered
    // We intentionally leave `error` null so the summary's top "ERR:" short
    // circuit doesn't fire and the evt:joint-state branch takes over.
    var status, ok;
    if (kind === 'offline') { status = 503; ok = false; }
    else if (kind === 'degraded') { status = 207; ok = false; }
    else if (kind === 'faulted')  { status = 409; ok = false; }
    else { status = 200; ok = true; }
    var entry = {
      seq: ++commsSeq,
      ts: new Date(),
      method: 'EVT',
      url: 'evt:joint-state',
      reqBody: null,
      status: status,
      ok: ok,
      latencyMs: 0,
      resBody: Object.assign({ joint: joint, kind: kind }, payload || {}),
      error: null
    };
    pushCommsEntry(entry);
  }

  function detectJointTransitions(joints) {
    if (!Array.isArray(joints)) return;
    joints.forEach(function (j) {
      if (!j || typeof j.joint !== 'number') return;
      var prev = jointStateTracker[j.joint];
      var nowAvail = j.available === true;
      var nowDegraded = nowAvail && j.degraded === true;
      var nowFaulted = nowAvail && j.faulted === true;
      var nowFaultByte = j.faultByte || 0;
      var nowReason = j.offlineReason || null;
      var nowDegReason = j.degradedReason || null;

      if (!prev) {
        // First sighting — seed without emitting unless it's already offline/degraded/faulted.
        // We capture the page-local timestamp as `localSince` whenever the
        // joint first appears in an offline state. The bridge's offlineSince
        // is *sticky* across its revive cycles (it remembers the original
        // offline moment within a single bridge run), so we can't rely on it
        // to compute "how long was J5 offline this time" — that would yield
        // 2+ day durations on a long-running bridge. Local timestamps give
        // sane, recent durations.
        jointStateTracker[j.joint] = {
          available: nowAvail, degraded: nowDegraded, faulted: nowFaulted,
          faultByte: nowFaultByte, reason: nowReason, degReason: nowDegReason,
          localSince: nowAvail ? null : (j._nowTs || Date.now())
        };
        if (nowFaulted) {
          pushJointStateEvent(j.joint, 'faulted', {
            faultByte: nowFaultByte,
            faultDescription: j.faultDescription || null
          });
        }
        if (!nowAvail) {
          pushJointStateEvent(j.joint, 'offline', {
            reason: nowReason || 'unknown',
            source: j.offlineSource || null,
            error: j.error || null
          });
        } else if (nowDegraded) {
          pushJointStateEvent(j.joint, 'degraded', {
            reason: nowDegReason || 'transient',
            consecutivePolls: j.degradedConsecutivePolls,
            threshold: j.degradedThreshold,
            error: j.error || null
          });
        }
        return;
      }

      // Maintain the page-local "since this transition" timestamp.
      var nowTsLocal = j._nowTs || Date.now();
      var localSince = prev.localSince || null;
      if (prev.available && !nowAvail) {
        localSince = nowTsLocal;   // fresh offline start
      } else if (nowAvail) {
        localSince = null;         // joint is up — no down-clock running
      }

      if (prev.available && !nowAvail) {
        // Online → offline transition.
        pushJointStateEvent(j.joint, 'offline', {
          reason: nowReason || 'unknown',
          source: j.offlineSource || null,
          error: j.error || null
        });
      } else if (!prev.available && nowAvail) {
        // Offline → online recovery. Use the page-local down-clock.
        var downMs = (prev.localSince && nowTsLocal) ? (nowTsLocal - prev.localSince) : null;
        pushJointStateEvent(j.joint, 'online', {
          previousReason: prev.reason || null,
          downMs: downMs
        });
      } else if (!nowAvail && nowReason && prev.reason && nowReason !== prev.reason) {
        // Still offline but the underlying reason changed — surface that too.
        pushJointStateEvent(j.joint, 'offline', {
          reason: nowReason,
          source: j.offlineSource || null,
          error: j.error || null,
          since: j.offlineSince || null,
          previousReason: prev.reason
        });
      } else if (nowAvail && !prev.degraded && nowDegraded) {
        // Healthy → degraded transition (bus glitches, not yet enough to nuke the slot).
        pushJointStateEvent(j.joint, 'degraded', {
          reason: nowDegReason || 'transient',
          consecutivePolls: j.degradedConsecutivePolls,
          threshold: j.degradedThreshold,
          error: j.error || null
        });
      } else if (nowAvail && prev.degraded && !nowDegraded) {
        // Degraded → healthy recovery.
        pushJointStateEvent(j.joint, 'recovered', {
          previousReason: prev.degReason || null
        });
      }

      // Servo fault byte transitions (separate axis — a joint can be online
      // and faulted, online and clean, or change which fault bits are set).
      if (nowAvail && nowFaulted && (!prev.faulted || prev.faultByte !== nowFaultByte)) {
        pushJointStateEvent(j.joint, 'faulted', {
          faultByte: nowFaultByte,
          faultDescription: j.faultDescription || null,
          previousFaultByte: prev.faultByte || 0
        });
      } else if (nowAvail && prev.faulted && !nowFaulted) {
        pushJointStateEvent(j.joint, 'fault-cleared', {
          previousFaultByte: prev.faultByte || 0,
          previousFaultDescription: prev.faultDescription || null
        });
      }

      jointStateTracker[j.joint] = {
        available: nowAvail,
        degraded: nowDegraded,
        faulted: nowFaulted,
        faultByte: nowFaultByte,
        faultDescription: j.faultDescription || null,
        reason: nowReason,
        degReason: nowDegReason,
        localSince: localSince
      };
    });
  }

  async function pollStatus() {
    // Poll arm bridge and PLC data independently so a bridge failure
    // never wipes the PLC target display.
    var armData = null;
    var plcDb125 = null;

    try {
      armData = await apiRequest('/api/robot-arm/status');
    } catch (_) {
      // 503 "all servos unavailable" comes through here. The body was already
      // parsed into the latest comms entry; mine it for per-joint offline
      // reasons so the transition detector can still emit JOINT OFFLINE rows.
      try {
        for (var k = commsEntries.length - 1; k >= 0; k--) {
          var ce = commsEntries[k];
          if (ce && ce.url === '/api/robot-arm/status' && ce.resBody && ce.resBody.status && Array.isArray(ce.resBody.status.joints)) {
            var jts = ce.resBody.status.joints;
            var nowT = Date.now();
            jts.forEach(function (j) { if (j) j._nowTs = nowT; });
            detectJointTransitions(jts);
            break;
          }
        }
      } catch (__) {}
    }

    try {
      plcDb125 = await apiRequest('/api/plc/db125/read');
    } catch (_) {}

    // Backend auto-move and Manual Override state ride along on every status reply, including the 503 ones.
    var statusBody = armData;
    if (!statusBody) {
      for (var m = commsEntries.length - 1; m >= 0; m--) {
        var me = commsEntries[m];
        if (me && me.url === '/api/robot-arm/status' && me.resBody) { statusBody = me.resBody; break; }
      }
    }
    if (statusBody) {
      if (statusBody.plc_auto) plcAuto.backend = statusBody.plc_auto;
      if (typeof statusBody.manual_override_active === 'boolean') {
        syncOverrideFromBackend(statusBody.manual_override_active, Number(statusBody.manual_override_remaining_seconds || 0));
      }
    }

    // ── PLC data (always update, regardless of bridge state) ──
    plcAuto.latestPlcData = plcDb125;
    var plcConnected = !!(plcDb125 && plcDb125.plc_connected);
    var db125Tags = plcDb125 ? plcDb125.tags : null;

    // Seed lastSentTargetKey on the first poll so we don't immediately re-move
    // to the current PLC target just because the page was opened or navigated back to.
    // Only fire a move when the PLC *changes* the target after page load.
    if (plcAuto.lastSentTargetKey === null && plcConnected && db125Tags) {
      var _ix = db125Tags.target_x, _iy = db125Tags.target_y, _iz = db125Tags.target_z;
      var _ispd = db125Tags.speed || 1500;
      if (_ix !== undefined && _iy !== undefined && _iz !== undefined) {
        plcAuto.lastSentTargetKey = [_ix, _iy, _iz, _ispd].join('|');
      }
    }

    renderPlcDb125(plcDb125);
    renderPlcTargetXYZ(db125Tags, plcConnected);

    // Update at-position badges on the Positions tab
    if (db125Tags) {
      POSITIONS.forEach(function (p) {
        var atEl = el(p.atId);
        if (atEl) atEl.classList.toggle('visible', !!(db125Tags[p.atKey]));
      });
    }

    // ── Live status box ──
    var tEl = el('lastPollTime');
    if (tEl) tEl.textContent = 'Last: ' + new Date().toLocaleTimeString();

    // ── Robot arm bridge ──
    if (armData) {
      var box = el('statusBox');
      if (box) box.textContent = JSON.stringify(armData, null, 2);
      if (armData.connected) {
        state.bridgeConnected = true;
        setConnected(true, 'Online');
        var joints = (armData.status && armData.status.joints) || [];
        // Surface offline/online transitions into the comms log with reason.
        var nowTs = Date.now();
        joints.forEach(function (j) { if (j) j._nowTs = nowTs; });
        try { detectJointTransitions(joints); } catch (_) {}
        if (joints.length) renderJointGrid(joints);
        updateJointGraph(joints);
        var currentXYZ = (armData.status && armData.status.currentXYZ) || null;
        renderCurrentXYZ(currentXYZ);
        updateXyzGraph(currentXYZ);
        renderFaults(joints);
      } else {
        state.bridgeConnected = false;
        setConnected(false, 'Offline');
        renderCurrentXYZ(null);
        setGraphXyzReadout(null);
        setGraphJointReadout(null);
        renderFaults([]);
      }
    } else {
      state.bridgeConnected = false;
      setConnected(false, 'Error');
      renderCurrentXYZ(null);
      setGraphXyzReadout(null);
      setGraphJointReadout(null);
      renderFaults(null);
    }

    updatePlcAutoBadge();
  }

  function startPolling() {
    stopPolling();
    state.pollTimer = window.setInterval(pollStatus, POLL_INTERVAL_MS);
    pollStatus();
  }

  function stopPolling() {
    if (state.pollTimer) { window.clearInterval(state.pollTimer); state.pollTimer = null; }
  }

  // ── debug handlers ────────────────────────────────────────────────────────

  async function dbgEcho() {
    try { dbgOut('dbgEchoOut', (await cmd({ command: 'echo' })).bridge_response); }
    catch (e) { dbgOut('dbgEchoOut', { error: e.message }); }
  }

  async function dbgPortInfo() {
    try { dbgOut('dbgPortOut', (await cmd({ command: 'getPortInfo' })).bridge_response); }
    catch (e) { dbgOut('dbgPortOut', { error: e.message }); }
  }

  async function dbgGetLogs() {
    try {
      var d = await cmd({ command: 'getLogs', count: 60 });
      var r = d.bridge_response || d;
      var entries = r.entries || [];
      var text = entries.map(function (e) {
        return '[' + (e.level || 'LOG').toUpperCase() + '] ' + new Date(e.t).toISOString().slice(11, 23) + ' ' + e.msg;
      }).join('\n');
      dbgOut('dbgLogsOut', text || '(no logs)');
    } catch (e) { dbgOut('dbgLogsOut', { error: e.message }); }
  }

  async function dbgSetDebug(enabled) {
    try { dbgOut('dbgEchoOut', (await cmd({ command: 'setDebug', enabled: enabled })).bridge_response); }
    catch (e) { dbgOut('dbgEchoOut', { error: e.message }); }
  }

  async function dbgRawPing() {
    try {
      var id = Number((el('pingId') && el('pingId').value) || 1);
      dbgOut('dbgPingOut', (await cmd({ command: 'rawPing', id: id })).bridge_response);
    } catch (e) { dbgOut('dbgPingOut', { error: e.message }); }
  }

  async function dbgReadRegister() {
    try {
      var id   = Number((el('regId')   && el('regId').value)   || 1);
      var addr = Number((el('regAddr') && el('regAddr').value) || 56);
      var len  = Number((el('regLen')  && el('regLen').value)  || 2);
      var d = await cmd({ command: 'readRegister', id: id, register: addr, length: len });
      var r = d.bridge_response || d;
      if (r.success && r.bytes) {
        var extra = '';
        if (addr === 56 && len >= 2) {
          var pos = r.bytes[0] | (r.bytes[1] << 8);
          extra = '\n→ pos=' + pos + ' (' + ((pos - 2048) / (2048 / 180)).toFixed(1) + '°)';
        }
        dbgOut('dbgRegOut', JSON.stringify(r, null, 2) + extra);
      } else {
        dbgOut('dbgRegOut', r);
      }
    } catch (e) { dbgOut('dbgRegOut', { error: e.message }); }
  }

  function dbgClearAll() {
    ['dbgEchoOut','dbgPortOut','dbgLogsOut','dbgPingOut','dbgRegOut','dbgScanOut','scanOut'].forEach(function (id) {
      var e = el(id); if (e) e.textContent = '—';
    });
  }

  // ── Named positions ───────────────────────────────────────────────────────

  var POSITIONS = [
    { id: 'pickup',     label: 'Pickup',    xId: 'posPickupX',     yId: 'posPickupY',     zId: 'posPickupZ',     msgId: 'posPickupMsg',     atId: 'posAtPickup',     atKey: 'at_pickup_position',     saveBtn: 'posSavePickupBtn',     moveBtn: 'posMovePickupBtn',     useBtn: 'posUsePickupBtn',     wX: 'pickup_x',     wY: 'pickup_y',     wZ: 'pickup_z' },
    { id: 'quarantine', label: 'Quarantine',xId: 'posQuarantineX', yId: 'posQuarantineY', zId: 'posQuarantineZ', msgId: 'posQuarantineMsg', atId: 'posAtQuarantine', atKey: 'at_quarantine_position',  saveBtn: 'posSaveQuarantineBtn', moveBtn: 'posMoveQuarantineBtn', useBtn: 'posUseQuarantineBtn', wX: 'quarantine_x', wY: 'quarantine_y', wZ: 'quarantine_z' },
    { id: 'pallet',     label: 'Pallet',    xId: 'posPalletX',     yId: 'posPalletY',     zId: 'posPalletZ',     msgId: 'posPalletMsg',     atId: 'posAtPallet',     atKey: 'at_pallet_position',     saveBtn: 'posSavePalletBtn',     moveBtn: 'posMovePalletBtn',     useBtn: 'posUsePalletBtn',     wX: 'pallet_x',     wY: 'pallet_y',     wZ: 'pallet_z' }
  ];

  // Latest current TCP — updated by renderCurrentXYZ — so "Use Current"
  // buttons can copy it into a position's input fields.
  var latestXyz = null;

  function posMsg(msgId, text, isError) {
    var e = el(msgId);
    if (!e) return;
    e.textContent = text;
    e.style.color = isError ? 'var(--status-danger)' : 'var(--status-success)';
    clearTimeout(e._t);
    e._t = setTimeout(function () { e.textContent = ''; }, 4000);
  }

  function renderPositions(posData, db125Tags) {
    var badge = el('posBadge');
    var plcConn = !!(posData && posData.plc_connected);
    if (badge) {
      badge.textContent = plcConn ? 'PLC Online' : 'PLC Offline';
      badge.className = 'plc-pill' + (plcConn ? ' online' : '');
    }
    if (!posData || !posData.positions) return;
    var pos = posData.positions;
    var db125 = db125Tags || {};
    POSITIONS.forEach(function (p) {
      var coord = pos[p.id] || {};
      // Fill inputs only when user is not focused on them
      ['x','y','z'].forEach(function (ax) {
        var inp = el(p[ax + 'Id']);
        if (inp && document.activeElement !== inp) inp.value = coord[ax] !== undefined ? coord[ax] : '';
      });
      // At-position badge
      var atEl = el(p.atId);
      if (atEl) atEl.classList.toggle('visible', !!(db125[p.atKey]));
    });
  }

  async function loadPositions() {
    try {
      var d = await apiRequest('/api/plc/positions/read');
      renderPositions(d, plcAuto.latestPlcData ? plcAuto.latestPlcData.tags : null);
    } catch (e) {
      var badge = el('posBadge');
      if (badge) { badge.textContent = 'Load Error'; badge.className = 'plc-pill'; }
    }
  }

  // Copy the latest current TCP reading into a position's input fields.
  // This is for "teach by hand": move arm with torque off, click Use Current,
  // then Save to PLC.
  function useCurrentPosition(pos) {
    if (!latestXyz || typeof latestXyz.x !== 'number' || typeof latestXyz.y !== 'number' || typeof latestXyz.z !== 'number') {
      posMsg(pos.msgId, 'Current position not available yet', true);
      return;
    }
    var fX = el(pos.xId), fY = el(pos.yId), fZ = el(pos.zId);
    if (fX) fX.value = Math.round(latestXyz.x);
    if (fY) fY.value = Math.round(latestXyz.y);
    if (fZ) fZ.value = Math.round(latestXyz.z);
    posMsg(pos.msgId, 'Copied current position (' + Math.round(latestXyz.x) + ', ' + Math.round(latestXyz.y) + ', ' + Math.round(latestXyz.z) + ')', false);
  }

  async function savePosition(pos) {
    var x = Number(el(pos.xId) && el(pos.xId).value);
    var y = Number(el(pos.yId) && el(pos.yId).value);
    var z = Number(el(pos.zId) && el(pos.zId).value);
    var payload = {};
    payload[pos.wX] = x; payload[pos.wY] = y; payload[pos.wZ] = z;
    try {
      var d = await apiRequest('/api/plc/positions/write', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      });
      if (d.success) {
        posMsg(pos.msgId, 'Saved to PLC', false);
        // PLC DB values are runtime-only; on PLC reboot they revert to the
        // start values defined in TIA Portal. Remind the operator.
        window.alert(
          'The values have been moved to the PLC values however you will need to manually change the PLC start values in TIA Portal else these values will be lost on reboot.'
        );
      } else {
        posMsg(pos.msgId, (d.errors || ['Write failed']).join(', '), true);
      }
    } catch (e) {
      posMsg(pos.msgId, 'Error: ' + e.message, true);
    }
  }

  async function moveToPosition(pos) {
    var x = Number(el(pos.xId) && el(pos.xId).value);
    var y = Number(el(pos.yId) && el(pos.yId).value);
    var z = Number(el(pos.zId) && el(pos.zId).value);
    try {
      var d = await apiRequest('/api/robot-arm/move-xyz', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ x: x, y: y, z: z, speed: getSharedSpeed() })
      });
      var resp = d.bridge_response || {};
      if (d.success) {
        posMsg(pos.msgId, 'Moving to ' + pos.label + ' position', false);
      } else {
        posMsg(pos.msgId, resp.message || 'Move failed', true);
      }
    } catch (e) {
      posMsg(pos.msgId, 'Error: ' + e.message, true);
    }
  }

  // ── Shared Cartesian speed (mm/s) ────────────────────────────────────────
  // One value drives the XYZ jog box, the Taught Positions box and the PLC
  // position cards' Move Here. It is remembered per browser; the top limit is
  // a backend setting (Limit box) shared with PLC auto-move.
  var SPEED_IDS = ['xyzSpeed', 'taughtSpeed'];
  var speedLimitMax = 1000;   // hard ceiling until the Pi reports the real limit; 100 here clamped a saved speed on every page load

  function getSharedSpeed() {
    for (var i = 0; i < SPEED_IDS.length; i++) {
      var v = Number(el(SPEED_IDS[i]) && el(SPEED_IDS[i]).value);
      if (v > 0) return Math.min(v, speedLimitMax);
    }
    return 20;
  }

  function setSharedSpeed(v, fromId) {
    v = Math.max(2, Math.min(speedLimitMax, Number(v) || 20));
    SPEED_IDS.forEach(function (id) {
      var e = el(id);
      if (e && id !== fromId) e.value = v;
    });
    try { window.localStorage.setItem('sf2.cartesianSpeed', String(v)); } catch (_) {}
  }

  function applySpeedLimit(max) {
    max = Number(max);
    if (!(max > 0)) return;
    speedLimitMax = max;
    SPEED_IDS.forEach(function (id) { var e = el(id); if (e) e.max = max; });
    var lim = el('speedLimit');
    if (lim && document.activeElement !== lim) lim.value = max;
    SPEED_IDS.forEach(function (id) {
      var e = el(id);
      if (e && Number(e.value) > max) e.value = max;
    });
  }

  function initSharedSpeed() {
    var saved = null;
    try { saved = window.localStorage.getItem('sf2.cartesianSpeed'); } catch (_) {}
    if (saved) setSharedSpeed(saved, null);
    SPEED_IDS.forEach(function (id) {
      var e = el(id);
      if (e) e.addEventListener('input', function () { setSharedSpeed(e.value, id); });
    });
    var lim = el('speedLimit');
    if (lim) {
      lim.addEventListener('change', async function () {
        var want = Number(lim.value);
        if (!(want >= 2 && want <= 1000)) { lim.value = speedLimitMax; showMsg('Limit must be 2 to 1000 mm/s', true); return; }
        if (want > speedLimitMax && !window.confirm('Raise the speed limit to ' + want + ' mm/s?\n\nThis applies to web moves and PLC auto-move. Keep the E-stop within reach.')) {
          lim.value = speedLimitMax;
          return;
        }
        try {
          var r = await apiRequest('/api/robot-arm/speed-limit', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ max_mm_per_sec: want })
          });
          applySpeedLimit(r.speed_max);
          showMsg('Speed limit set to ' + r.speed_max + ' mm/s');
        } catch (e) {
          lim.value = speedLimitMax;
          showMsg('Could not set speed limit: ' + e.message, true);
        }
      });
    }
  }

  // ── Taught positions (routed moves) ──────────────────────────────────────

  var TAUGHT_LABELS = {
    home: 'Home', pickup_above: 'Pickup (above)', pickup: 'Pickup',
    pallet_above: 'Pallet (above)', pallet: 'Pallet',
    inspection_above: 'Inspection (above)', inspection: 'Inspection'
  };
  var taughtPollTimer = null;

  function taughtMsg(text, isError) {
    var e = el('taughtMsg');
    if (!e) return;
    e.textContent = text || '';
    e.style.color = isError ? 'var(--status-danger)' : 'var(--status-success)';
  }

  function applyTaughtButtonState(running) {
    var btns = document.querySelectorAll('.taught-move-btn');
    for (var i = 0; i < btns.length; i++) btns[i].disabled = !plcAuto.manualOverride || !!running;
    var m = el('taughtMsg');
    if (m && !running) {
      if (!plcAuto.manualOverride) {
        taughtMsg('Buttons are locked: turn on Manual Override (PLC Auto-Move section) to enable them.', true);
        m._hint = true;
      } else if (m._hint) {
        taughtMsg('', false);
        m._hint = false;
      }
    }
  }

  var taughtEditMode = false;

  function taughtCardInputs(name) {
    var card = document.querySelector('#taughtGrid [data-card="' + name + '"]');
    return card ? { x: card.querySelector('.taught-edit-x'), y: card.querySelector('.taught-edit-y'), z: card.querySelector('.taught-edit-z'), j6: card.querySelector('.taught-edit-j6') } : null;
  }

  async function fillTaughtFromArm(name) {
    var ins = taughtCardInputs(name);
    if (!ins) return;
    try {
      var s = await apiRequest('/api/robot-arm/status');
      var xyz = s && s.status && s.status.currentXYZ;
      if (!xyz) throw new Error('arm position not available');
      ins.x.value = xyz.x.toFixed(1); ins.y.value = xyz.y.toFixed(1); ins.z.value = xyz.z.toFixed(1);
      var j6s = ((s.status && s.status.joints) || []).filter(function (j) { return j.joint === 6; })[0];
      if (ins.j6 && j6s && j6s.angleDegrees != null) ins.j6.value = Number(j6s.angleDegrees).toFixed(1);
      taughtMsg('Filled ' + TAUGHT_LABELS[name] + ' from the arm. Press Save to keep it.', false);
    } catch (e) { taughtMsg('Could not read the arm: ' + e.message, true); }
  }

  async function saveTaughtEdit(name) {
    var ins = taughtCardInputs(name);
    if (!ins) return;
    try {
      await apiRequest('/api/robot-arm/taught-positions', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name: name, x: Number(ins.x.value), y: Number(ins.y.value), z: Number(ins.z.value), j6: ins.j6 && ins.j6.value !== '' ? Number(ins.j6.value) : null })
      });
      taughtMsg(TAUGHT_LABELS[name] + ' saved', false);
      await loadTaughtPositions();
    } catch (e) { taughtMsg('Not saved: ' + e.message, true); }
  }

  async function loadTaughtPositions() {
    var grid = el('taughtGrid');
    if (!grid) return;
    try {
      var d = await apiRequest('/api/robot-arm/taught-positions');
      grid.innerHTML = '';
      d.order.forEach(function (name) {
        var p = d.positions[name];
        var card = document.createElement('div');
        card.className = 'pos-card';
        var body;
        if (name === 'home') {
          body = '<div style="font-size:0.78rem;color:var(--text-muted);margin-bottom:0.45rem">All joints at 0&deg; (zero pose)</div>' +
            (taughtEditMode ? '' :
              '<div class="pos-actions"><button class="ra-btn ra-btn-primary ra-btn-sm taught-move-btn" data-name="' + name + '">' +
              '<i class="material-icons" style="font-size:14px">send</i> Move Here</button></div>');
        } else if (taughtEditMode) {
          var inp = function (axis, label, unit, extra) {
            var v = p[axis] != null ? p[axis] : '';
            return '<label style="display:flex;flex-direction:column;gap:0.15rem;min-width:0;font-size:0.7rem;color:var(--text-muted)"' + (extra || '') + '>' +
              '<span>' + label + ' <span style="opacity:.7">' + unit + '</span></span>' +
              '<input class="ra-input taught-edit-' + axis + '" type="number" step="0.1" value="' + v + '" style="width:100%;min-width:0;padding:0.3rem 0.4rem"' + (axis === 'j6' ? ' placeholder="none" min="-180" max="180"' : '') + '></label>';
          };
          body = '<div style="display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:0.4rem;margin-bottom:0.55rem">' +
            inp('x', 'X', 'mm') + inp('y', 'Y', 'mm') + inp('z', 'Z', 'mm') +
            inp('j6', 'J6', '&deg;', ' title="Gripper rotation (joint 6) when the arm arrives here. Leave empty to not rotate it."') + '</div>' +
            '<div class="pos-actions" style="gap:0.4rem">' +
            '<button class="ra-btn ra-btn-ghost ra-btn-sm taught-usearm-btn" data-name="' + name + '" title="Fill with where the arm is now">Use Arm</button>' +
            '<button class="ra-btn ra-btn-primary ra-btn-sm taught-save-btn" data-name="' + name + '">Save</button></div>';
        } else {
          body = '<div style="font-size:0.78rem;color:var(--text-muted);margin-bottom:0.45rem">' +
            'X ' + p.x + ' &nbsp; Y ' + p.y + ' &nbsp; Z ' + p.z + ' mm' + (p.j6 != null ? ' &nbsp; J6 ' + p.j6 + '&deg;' : '') + '</div>' +
            '<div class="pos-actions"><button class="ra-btn ra-btn-primary ra-btn-sm taught-move-btn" data-name="' + name + '">' +
            '<i class="material-icons" style="font-size:14px">send</i> Move Here</button></div>';
        }
        card.setAttribute('data-card', name);
        var isAbove = /_above$/.test(name);
        var inCycle = (TAUGHT_CYCLE.indexOf(name) !== -1 || isAbove)
          ? '<label style="font-size:0.75rem;color:var(--text-muted);display:flex;align-items:center;gap:0.3rem;margin-left:auto" title="' +
            (isAbove ? 'Untick to leave this approach point out of every route (the arm goes straight to the target)' : 'Untick to skip this position in Cycle All') + '">' +
            '<input type="checkbox" class="taught-cycle-chk" data-name="' + name + '"' +
            ((d.cycle_disabled || []).indexOf(name) === -1 ? ' checked' : '') + '> ' + (isAbove ? 'Use in route' : 'In cycle') + '</label>'
          : '';
        card.innerHTML = '<div class="pos-card-header" style="display:flex;align-items:center"><span class="pos-card-title">' + TAUGHT_LABELS[name] + '</span>' + inCycle + '</div>' + body;
        grid.appendChild(card);
      });
      var pauseBox = el('taughtPause');
      if (pauseBox && !pauseBox.getAttribute('data-bound')) {
        pauseBox.setAttribute('data-bound', '1');
        try { var sp = window.localStorage.getItem('sf2.cyclePause'); if (sp != null) pauseBox.value = sp; } catch (_) {}
        pauseBox.addEventListener('change', function () {
          var v = Math.max(0, Math.min(600, Number(pauseBox.value) || 0));
          pauseBox.value = v;
          try { window.localStorage.setItem('sf2.cyclePause', String(v)); } catch (_) {}
        });
      }
      var gripCycleBox = el('taughtGripCycle');
      if (gripCycleBox && !gripCycleBox.getAttribute('data-bound')) {
        gripCycleBox.setAttribute('data-bound', '1');
        try { gripCycleBox.checked = window.localStorage.getItem('sf2.cycleGripper') === '1'; } catch (_) {}
        gripCycleBox.addEventListener('change', function () {
          try { window.localStorage.setItem('sf2.cycleGripper', gripCycleBox.checked ? '1' : '0'); } catch (_) {}
        });
      }
      var tdBox = el('taughtToolDown');
      if (tdBox) {
        tdBox.checked = !!d.tool_down;
        if (!tdBox.getAttribute('data-bound')) {
          tdBox.setAttribute('data-bound', '1');
          tdBox.addEventListener('change', async function () {
            try {
              await apiRequest('/api/robot-arm/tool-down', {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ enabled: tdBox.checked })
              });
              taughtMsg(tdBox.checked ? 'Tool down on: moves ask for the tool pointing straight down' : 'Tool down off', false);
              loadTaughtPositions();
            } catch (e) { tdBox.checked = !tdBox.checked; taughtMsg('Not changed: ' + e.message, true); }
          });
        }
      }
      var tolBox = el('taughtTol');
      if (tolBox) {
        if (d.arrival_tolerance_mm != null && document.activeElement !== tolBox) tolBox.value = d.arrival_tolerance_mm;
        if (!tolBox.getAttribute('data-bound')) {
          tolBox.setAttribute('data-bound', '1');
          tolBox.addEventListener('change', async function () {
            var want = Number(tolBox.value);
            if (!(want >= 1 && want <= 50)) { taughtMsg('Tolerance must be 1 to 50 mm', true); return; }
            try {
              var r = await apiRequest('/api/robot-arm/arrival-tolerance', {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ mm: want })
              });
              tolBox.value = r.arrival_tolerance_mm;
              taughtMsg('Arrival tolerance set to ' + r.arrival_tolerance_mm + ' mm', false);
            } catch (e) { taughtMsg('Tolerance not changed: ' + e.message, true); }
          });
        }
      }
      var viaHome = el('taughtViaHome');
      if (viaHome) {
        viaHome.checked = d.route_via_home !== false;
        if (!viaHome.getAttribute('data-bound')) {
          viaHome.setAttribute('data-bound', '1');
          viaHome.addEventListener('change', async function () {
            try {
              await apiRequest('/api/robot-arm/route-via-home', {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ enabled: viaHome.checked })
              });
              taughtMsg(viaHome.checked ? 'Routes go via Home between stations' : 'Routes skip Home - straight from station to station', false);
            } catch (e) { viaHome.checked = !viaHome.checked; taughtMsg('Not changed: ' + e.message, true); }
          });
        }
      }
      var chks = grid.querySelectorAll('.taught-cycle-chk');
      for (var c = 0; c < chks.length; c++) {
        chks[c].addEventListener('change', async function (ev) {
          var box = ev.currentTarget, nm = box.getAttribute('data-name');
          try {
            await apiRequest('/api/robot-arm/taught-cycle', {
              method: 'POST', headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ name: nm, enabled: box.checked })
            });
            taughtMsg(TAUGHT_LABELS[nm] + (/_above$/.test(nm) ? (box.checked ? ' is used in routes' : ' is left out of routes - the arm goes straight to the target') : (box.checked ? ' is in the cycle' : ' will be skipped by Cycle All')), false);
          } catch (e) { box.checked = !box.checked; taughtMsg('Not changed: ' + e.message, true); }
        });
      }
      var saves = grid.querySelectorAll('.taught-save-btn');
      for (var s = 0; s < saves.length; s++) {
        saves[s].addEventListener('click', function (ev) { saveTaughtEdit(ev.currentTarget.getAttribute('data-name')); });
      }
      var useArm = grid.querySelectorAll('.taught-usearm-btn');
      for (var u = 0; u < useArm.length; u++) {
        useArm[u].addEventListener('click', function (ev) { fillTaughtFromArm(ev.currentTarget.getAttribute('data-name')); });
      }
      var btns = grid.querySelectorAll('.taught-move-btn');
      for (var i = 0; i < btns.length; i++) {
        btns[i].addEventListener('click', function (ev) { moveToTaught(ev.currentTarget.getAttribute('data-name')); });
      }
      applyTaughtButtonState(d.route && d.route.running);
      if (d.route && d.route.running) pollTaughtRoute();
    } catch (e) {
      taughtMsg('Could not load taught positions: ' + e.message, true);
    }
  }

  async function moveToTaught(name) {
    if (!plcAuto.manualOverride) { taughtMsg('Turn on Manual Override first', true); return; }
    var speed = getSharedSpeed();
    try {
      await apiRequest('/api/robot-arm/goto-taught', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name: name, speed: speed })
      });
      taughtMsg('Moving to ' + TAUGHT_LABELS[name] + '...', false);
      applyTaughtButtonState(true);
      pollTaughtRoute();
    } catch (e) {
      taughtMsg(e.message, true);
    }
  }

  // Loop Pickup -> Inspection -> Pallet -> Home until stopped. Driven from the page on
  // purpose: closing the page or pressing Stop ends it. Each leg is the same safe route
  // as the single buttons; the override is topped up each leg so it can't expire mid-loop.
  var TAUGHT_CYCLE = ['pickup', 'inspection', 'pallet', 'home'];
  var GRIPPER_STATIONS = ['pickup', 'inspection', 'pallet'];   // where Cycle All can pause and cycle the gripper
  var taughtCycleRunning = false;

  function setTaughtCycleUi(running) {
    taughtCycleRunning = running;
    var l = el('taughtCycleLabel');
    if (l) l.textContent = running ? 'Stop Cycle' : 'Cycle All';
    var b = el('taughtCycleBtn');
    if (b) b.disabled = !running && !plcAuto.manualOverride;
    applyTaughtButtonState(running);
  }

  async function runTaughtCycle() {
    if (taughtCycleRunning) { taughtCycleRunning = false; taughtMsg('Cycle stopping after this move...', false); return; }
    if (!plcAuto.manualOverride) { taughtMsg('Turn on Manual Override first', true); return; }
    setTaughtCycleUi(true);
    var lap = 0;
    try {
      while (taughtCycleRunning) {
        lap++;
        var skip = ((await apiRequest('/api/robot-arm/taught-positions')).cycle_disabled) || [];
        var stops = TAUGHT_CYCLE.filter(function (n) { return skip.indexOf(n) === -1; });
        if (!stops.length) throw new Error('Every cycle position is switched off - tick at least one "In cycle"');
        for (var i = 0; i < stops.length && taughtCycleRunning; i++) {
          var name = stops[i];
          var collisionTries = 0;
          for (;;) {
            await apiRequest('/api/robot-arm/manual-override', {
              method: 'POST', headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ enabled: true, duration_sec: 600 })
            });
            await apiRequest('/api/robot-arm/goto-taught', {
              method: 'POST', headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ name: name, speed: getSharedSpeed() })
            });
            taughtMsg('Cycle lap ' + lap + ': moving to ' + TAUGHT_LABELS[name] + (collisionTries ? ' (retry ' + collisionTries + ' after a collision)' : '') + '...', false);
            var done = false, routeErr = null;
            while (!done) {
              await new Promise(function (r) { setTimeout(r, 500); });
              var d = await apiRequest('/api/robot-arm/taught-positions');
              var r = d.route || {};
              if (!r.running) { done = true; routeErr = r.error || null; }
            }
            if (!routeErr) break;
            // A collision stop: if auto-restart is on (and has not locked out), wait for the backend to clear it
            // and turn torque back on, then carry on with this same stop instead of ending the cycle.
            if (!/collision stop/i.test(routeErr) || !taughtCycleRunning) throw new Error(routeErr);
            var st = await apiRequest('/api/robot-arm/status');
            var ar = st.plc_auto && st.plc_auto.collision_auto_restart;
            if (!ar || !ar.enabled) throw new Error(routeErr + ' - auto-restart is off, so the cycle stopped');
            if (ar.locked_out) throw new Error(routeErr + ' - locked out after repeated collisions; reset it, then start the cycle again');
            if (++collisionTries > 10) throw new Error(routeErr + ' - too many collisions at ' + TAUGHT_LABELS[name]);
            taughtMsg('Collision at ' + TAUGHT_LABELS[name] + ': waiting for auto-restart, then retrying...', true);
            var cleared = false;
            for (var w = 0; w < 60 && taughtCycleRunning; w++) {
              await new Promise(function (r) { setTimeout(r, 500); });
              var st2 = await apiRequest('/api/robot-arm/status');
              var arNow = st2.plc_auto && st2.plc_auto.collision_auto_restart;
              if (arNow && arNow.locked_out) throw new Error(routeErr + ' - locked out after repeated collisions; reset it, then start the cycle again');
              var js = (st2.status && st2.status.joints) || [];
              if (!(st2.status && st2.status.collision) && js.length && js.every(function (j) { return j.torqueEnabled; })) { cleared = true; break; }
            }
            if (!cleared) throw new Error(routeErr + ' - the collision did not clear in time');
            await new Promise(function (r) { setTimeout(r, 1000); });   // let the arm settle before retrying
          }
          // Pause at every stop, then (stations only) cycle the gripper.
          var pauseS = Math.max(0, Math.min(600, Number((el('taughtPause') || {}).value) || 0));
          for (var left = pauseS; left > 0 && taughtCycleRunning; left -= 0.25) {
            taughtMsg('Cycle lap ' + lap + ': pausing at ' + TAUGHT_LABELS[name] + ' (' + Math.ceil(left) + ' s)', false);
            await new Promise(function (r) { setTimeout(r, Math.min(250, left * 1000)); });
          }
          // At a station (not the above points or Home): cycle the gripper once.
          var gripBox = el('taughtGripCycle');
          if (gripBox && gripBox.checked && GRIPPER_STATIONS.indexOf(name) !== -1 && taughtCycleRunning) {
            if (!gripperCycleOnceFn) throw new Error('Gripper is not available on this page');
            taughtMsg('Cycle lap ' + lap + ': at ' + TAUGHT_LABELS[name] + ', cycling the gripper...', false);
            var gripOk = await gripperCycleOnceFn();
            if (!gripOk) throw new Error('the gripper did not respond at ' + TAUGHT_LABELS[name] + ' (see the Gripper tab)');
          }
        }
      }
      taughtMsg('Cycle stopped', false);
    } catch (e) {
      taughtMsg('Cycle stopped: ' + e.message, true);
    } finally {
      setTaughtCycleUi(false);
    }
  }

  function pollTaughtRoute() {
    if (taughtPollTimer) return;
    taughtPollTimer = window.setInterval(async function () {
      try {
        var d = await apiRequest('/api/robot-arm/taught-positions');
        var r = d.route || {};
        taughtMsg(r.message || '', !!r.error);
        if (!r.running) {
          window.clearInterval(taughtPollTimer); taughtPollTimer = null;
          applyTaughtButtonState(false);
        }
      } catch (_) {}
    }, 1000);
  }

  // ── fault thresholds (loaded once, updated on save) ──────────────────────
  function cloneConfig(config) {
    return JSON.parse(JSON.stringify(config || DEFAULT_DIMENSIONS_CONFIG));
  }

  function numberInputValue(id, fallback) {
    var input = el(id);
    var value = Number(input && input.value);
    return Number.isFinite(value) ? value : fallback;
  }

  function setInputValue(id, value) {
    var input = el(id);
    if (input) input.value = Number.isFinite(Number(value)) ? value : 0;
  }

  function setDimsMsg(message, isError) {
    var msg = el('dimsConfigMsg');
    if (!msg) return;
    msg.textContent = message || '';
    msg.style.color = isError ? 'var(--status-danger)' : 'var(--status-success)';
    clearTimeout(msg._t);
    if (message) msg._t = setTimeout(function () { msg.textContent = ''; }, 4500);
  }

  function dimField(id, label, step) {
    return '<div class="dimension-field"><label>' + label + '</label><input type="number" step="' + step + '" id="' + id + '"></div>';
  }

  function renderDimensionsConfig(config) {
    dimensionsConfig = cloneConfig(config);
    var grid = el('jointDimensionsGrid');
    if (!grid) return;
    grid.innerHTML = '';

    (dimensionsConfig.joints || []).forEach(function (joint) {
      var n = joint.joint;
      var card = document.createElement('div');
      card.className = 'dimension-card';
      card.innerHTML =
        '<h4><span>Joint ' + n + '</span><span class="dimension-joint-name">' + (joint.name || '') + '</span></h4>' +
        '<div class="dimension-subtitle">Origin (mm)</div><div class="dimension-fields">' +
          dimField('dimJ' + n + 'OriginX', 'X', 0.1) + dimField('dimJ' + n + 'OriginY', 'Y', 0.1) + dimField('dimJ' + n + 'OriginZ', 'Z', 0.1) +
        '</div><div class="dimension-subtitle">RPY (deg)</div><div class="dimension-fields">' +
          dimField('dimJ' + n + 'Roll', 'Roll', 0.1) + dimField('dimJ' + n + 'Pitch', 'Pitch', 0.1) + dimField('dimJ' + n + 'Yaw', 'Yaw', 0.1) +
        '</div><div class="dimension-subtitle">Rotation Axis</div><div class="dimension-fields">' +
          dimField('dimJ' + n + 'AxisX', 'X', 0.01) + dimField('dimJ' + n + 'AxisY', 'Y', 0.01) + dimField('dimJ' + n + 'AxisZ', 'Z', 0.01) +
        '</div><div class="dimension-subtitle">Calibration and Limits</div><div class="dimension-fields dimension-wide">' +
          dimField('dimJ' + n + 'Zero', 'Zero', 0.1) + dimField('dimJ' + n + 'Lower', 'Min', 0.1) + dimField('dimJ' + n + 'Upper', 'Max', 0.1) + dimField('dimJ' + n + 'Effort', 'Effort', 0.1) +
        '</div>';
      grid.appendChild(card);

      setInputValue('dimJ' + n + 'OriginX', joint.originMm && joint.originMm.x);
      setInputValue('dimJ' + n + 'OriginY', joint.originMm && joint.originMm.y);
      setInputValue('dimJ' + n + 'OriginZ', joint.originMm && joint.originMm.z);
      setInputValue('dimJ' + n + 'Roll', joint.rpyDeg && joint.rpyDeg.roll);
      setInputValue('dimJ' + n + 'Pitch', joint.rpyDeg && joint.rpyDeg.pitch);
      setInputValue('dimJ' + n + 'Yaw', joint.rpyDeg && joint.rpyDeg.yaw);
      setInputValue('dimJ' + n + 'AxisX', joint.axis && joint.axis.x);
      setInputValue('dimJ' + n + 'AxisY', joint.axis && joint.axis.y);
      setInputValue('dimJ' + n + 'AxisZ', joint.axis && joint.axis.z);
      setInputValue('dimJ' + n + 'Zero', joint.zeroOffsetDegrees);
      setInputValue('dimJ' + n + 'Lower', joint.limits && joint.limits.lowerDegrees);
      setInputValue('dimJ' + n + 'Upper', joint.limits && joint.limits.upperDegrees);
      setInputValue('dimJ' + n + 'Effort', joint.limits && joint.limits.effort);
    });

    var tcp = dimensionsConfig.tcp || {};
    var offset = tcp.offsetMm || tcp.overrideOffsetMm || { x: 83, y: 0, z: 0 };
    var axis = tcp.toolAxisLocal || { x: 1, y: 0, z: 0 };
    setInputValue('dimTcpOffsetX', offset.x);
    setInputValue('dimTcpOffsetY', offset.y);
    setInputValue('dimTcpOffsetZ', offset.z);
    setInputValue('dimTcpAxisX', axis.x);
    setInputValue('dimTcpAxisY', axis.y);
    setInputValue('dimTcpAxisZ', axis.z);
  }

  function collectDimensionsConfig() {
    var base = cloneConfig(dimensionsConfig || DEFAULT_DIMENSIONS_CONFIG);
    return {
      joints: (base.joints || []).map(function (joint) {
        var n = joint.joint;
        return {
          joint: n,
          name: joint.name || ('Joint ' + n),
          originMm: { x: numberInputValue('dimJ' + n + 'OriginX', 0), y: numberInputValue('dimJ' + n + 'OriginY', 0), z: numberInputValue('dimJ' + n + 'OriginZ', 0) },
          rpyDeg: { roll: numberInputValue('dimJ' + n + 'Roll', 0), pitch: numberInputValue('dimJ' + n + 'Pitch', 0), yaw: numberInputValue('dimJ' + n + 'Yaw', 0) },
          axis: { x: numberInputValue('dimJ' + n + 'AxisX', 0), y: numberInputValue('dimJ' + n + 'AxisY', 0), z: numberInputValue('dimJ' + n + 'AxisZ', 1) },
          zeroOffsetDegrees: numberInputValue('dimJ' + n + 'Zero', 0),
          limits: { lowerDegrees: numberInputValue('dimJ' + n + 'Lower', -180), upperDegrees: numberInputValue('dimJ' + n + 'Upper', 180), effort: numberInputValue('dimJ' + n + 'Effort', 5), velocity: joint.limits && Number.isFinite(Number(joint.limits.velocity)) ? Number(joint.limits.velocity) : 3 }
        };
      }),
      tcp: {
        offsetMm: { x: numberInputValue('dimTcpOffsetX', 42), y: numberInputValue('dimTcpOffsetY', 0), z: numberInputValue('dimTcpOffsetZ', 0) },
        toolAxisLocal: { x: numberInputValue('dimTcpAxisX', 1), y: numberInputValue('dimTcpAxisY', 0), z: numberInputValue('dimTcpAxisZ', 0) }
      }
    };
  }

  async function loadDimensionsConfig() {
    try {
      var d = await apiRequest('/api/robot-arm/dimensions-config');
      renderDimensionsConfig((d && d.config) || DEFAULT_DIMENSIONS_CONFIG);
      setDimsMsg('Dimensions loaded');
    } catch (e) {
      renderDimensionsConfig(DEFAULT_DIMENSIONS_CONFIG);
      setDimsMsg('Loaded defaults: ' + e.message, true);
    }
  }

  async function saveDimensionsConfig() {
    var config = collectDimensionsConfig();
    try {
      var d = await apiRequest('/api/robot-arm/dimensions-config', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ config: config })
      });
      dimensionsConfig = cloneConfig(config);
      setDimsMsg('Dimensions saved' + (d.applied_to_bridge ? ' and applied to bridge' : ' (saved; bridge not connected)'));
    } catch (e) {
      setDimsMsg('Save error: ' + e.message, true);
    }
  }

  var faultThresholds = { temp_max_c: 60, voltage_min_v: 7.0, load_max_pct: 80 };

  async function loadFaultConfig() {
    try {
      var d = await apiRequest('/api/robot-arm/fault-config');
      if (d.success) {
        faultThresholds = { temp_max_c: d.temp_max_c, voltage_min_v: d.voltage_min_v, load_max_pct: d.load_max_pct };
        var ti = el('faultCfgTemp'); if (ti) ti.value = d.temp_max_c;
        var vi = el('faultCfgVolt'); if (vi) vi.value = d.voltage_min_v;
        var li = el('faultCfgLoad'); if (li) li.value = d.load_max_pct;
      }
    } catch (_) {}
  }

  async function saveFaultConfig() {
    var tempVal = parseFloat((el('faultCfgTemp') && el('faultCfgTemp').value) || faultThresholds.temp_max_c);
    var voltVal = parseFloat((el('faultCfgVolt') && el('faultCfgVolt').value) || faultThresholds.voltage_min_v);
    var loadVal = parseFloat((el('faultCfgLoad') && el('faultCfgLoad').value) || faultThresholds.load_max_pct);
    var msgEl = el('faultCfgMsg');
    try {
      var d = await apiRequest('/api/robot-arm/fault-config', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ temp_max_c: tempVal, voltage_min_v: voltVal, load_max_pct: loadVal })
      });
      if (d.success) {
        faultThresholds = { temp_max_c: tempVal, voltage_min_v: voltVal, load_max_pct: loadVal };
        if (msgEl) { msgEl.textContent = 'Saved'; msgEl.style.color = 'var(--status-success)'; setTimeout(function () { msgEl.textContent = ''; }, 2500); }
      } else {
        if (msgEl) { msgEl.textContent = 'Error: ' + (d.error || 'failed'); msgEl.style.color = 'var(--status-danger)'; }
      }
    } catch (e) {
      if (msgEl) { msgEl.textContent = 'Error: ' + e.message; msgEl.style.color = 'var(--status-danger)'; }
    }
  }

  // ── Fault log: every fault the Pi has recorded (event log, category 'fault' plus the collision restart/lockout/reset entries) ──
  var faultLogRows = [];
  var faultLogTimer = null;
  var FAULT_LOG_LABELS = {
    collision: 'Collision stop', servo_fault: 'Servo fault', over_temp: 'Over-temperature',
    under_voltage: 'Under-voltage', high_load: 'High load',
    collision_cleared: 'Collision cleared', collision_auto_restart: 'Auto-restart',
    collision_auto_restart_failed: 'Auto-restart failed', collision_lockout: 'Collision lock-out',
    collision_reset_plc: 'Reset from PLC'
  };
  function faultLogLabel(ev) {
    if (FAULT_LOG_LABELS[ev.event]) return FAULT_LOG_LABELS[ev.event];
    var m = /^(.*)_cleared$/.exec(ev.event);
    return m ? ((FAULT_LOG_LABELS[m[1]] || m[1]) + ' cleared') : ev.event;
  }
  function faultLogIsCleared(ev) { return /_cleared$|auto_restart|reset_plc/.test(ev.event); }
  function faultLogJoint(ev) {
    var f = ev.fields || {};
    return f.joint != null ? 'J' + f.joint : '—';
  }
  function faultLogDetails(ev) {
    var f = ev.fields || {}, bits = [];
    if (f.lastLoad != null) bits.push('load at trip ' + f.lastLoad + '%' + (f.lastLoadAgeMs != null ? ' (' + f.lastLoadAgeMs + ' ms old)' : ''));
    if (f.peakLoad3s != null) bits.push('peak 3 s ' + f.peakLoad3s + '%');
    if (f.angleDegrees != null) bits.push('angle ' + Number(f.angleDegrees).toFixed(1) + '°');
    if (f.voltage != null) bits.push(Number(f.voltage).toFixed(1) + ' V');
    if (f.temperature != null) bits.push(f.temperature + ' °C');
    return (ev.message || '') + (bits.length ? '  [' + bits.join(', ') + ']' : '');
  }
  function renderFaultLog() {
    var body = el('faultLogBody');
    if (!body) return;
    var showCleared = !el('faultLogCleared') || el('faultLogCleared').checked;
    var rows = faultLogRows.filter(function (ev) { return showCleared || !faultLogIsCleared(ev); });
    var cnt = el('faultLogCount');
    if (cnt) cnt.textContent = '(' + faultLogRows.filter(function (ev) { return !faultLogIsCleared(ev); }).length + ' faults)';
    if (!rows.length) {
      body.innerHTML = '<tr><td colspan="4" style="color:var(--text-muted);text-align:center;padding:1rem">No faults recorded in this period</td></tr>';
      return;
    }
    function esc(s) { return String(s).replace(/[&<>"]/g, function (c) { return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]; }); }
    body.innerHTML = rows.map(function (ev) {
      var cleared = faultLogIsCleared(ev);
      var colour = cleared ? 'var(--text-muted)' : (ev.severity === 'error' ? 'var(--status-danger)' : 'var(--status-warning)');
      return '<tr' + (cleared ? '' : ' class="fault-row"') + '>' +
        '<td style="white-space:nowrap">' + esc((ev.ts || '').replace('T', ' ').slice(0, 19)) + '</td>' +
        '<td><b>' + faultLogJoint(ev) + '</b></td>' +
        '<td style="color:' + colour + ';font-weight:700;white-space:nowrap">' + esc(faultLogLabel(ev)) + '</td>' +
        '<td style="font-size:0.78rem">' + esc(faultLogDetails(ev)) + '</td></tr>';
    }).join('');
  }
  async function loadFaultLog() {
    var days = (el('faultLogDays') && el('faultLogDays').value) || '7';
    var msg = el('faultLogMsg');
    try {
      var d = await apiRequest('/api/events?limit=1000&days=' + encodeURIComponent(days));
      faultLogRows = ((d && d.events) || []).filter(function (ev) {
        return ev.category === 'fault' || (ev.category === 'safety' && /^collision/.test(ev.event));
      });
      renderFaultLog();
      if (msg) msg.textContent = 'Updated ' + new Date().toLocaleTimeString();
    } catch (e) {
      if (msg) msg.textContent = 'Could not load the log: ' + e.message;
    }
  }
  function downloadFaultLogCsv() {
    var q = function (s) { return '"' + String(s == null ? '' : s).replace(/"/g, '""') + '"'; };
    var lines = ['time,joint,fault,details'].concat(faultLogRows.map(function (ev) {
      return [q(ev.ts), q(faultLogJoint(ev)), q(faultLogLabel(ev)), q(faultLogDetails(ev))].join(',');
    }));
    var a = document.createElement('a');
    a.href = URL.createObjectURL(new Blob([lines.join('\r\n')], { type: 'text/csv' }));
    a.download = 'robot-arm-fault-log.csv';
    document.body.appendChild(a); a.click(); a.remove();
  }
  function initFaultLog() {
    var tab = document.querySelector('.ra-tab[data-tab="faults"]');
    if (!tab || !el('faultLogBody')) return;
    // Refresh every 3 s while the Faults tab is open; the log itself lives on the Pi, so nothing is lost when it is closed.
    function sync() {
      var open = el('tab-faults') && el('tab-faults').classList.contains('active');
      if (open && !faultLogTimer) { loadFaultLog(); faultLogTimer = setInterval(loadFaultLog, 3000); }
      if (!open && faultLogTimer) { clearInterval(faultLogTimer); faultLogTimer = null; }
    }
    document.querySelectorAll('.ra-tab').forEach(function (t) { t.addEventListener('click', function () { setTimeout(sync, 0); }); });
    if (el('faultLogDays')) el('faultLogDays').addEventListener('change', loadFaultLog);
    if (el('faultLogCleared')) el('faultLogCleared').addEventListener('change', renderFaultLog);
    if (el('faultLogCsvBtn')) el('faultLogCsvBtn').addEventListener('click', downloadFaultLogCsv);
    sync();
  }

  function renderFaults(joints) {
    var t = faultThresholds;
    var available = (joints || []).filter(function (j) { return j.available; });
    var anyMoving    = available.some(function (j) { return j.isMoving; });
    var anyOvertemp  = available.some(function (j) { return j.temperature > t.temp_max_c; });
    var anyUnderVolt = available.some(function (j) { return j.voltage < t.voltage_min_v; });
    var anyOverload  = available.some(function (j) { return j.load > t.load_max_pct; });
    var offline      = available.length === 0;

    function setBadge(id, active, offlineState) {
      var el2 = el(id);
      if (!el2) return;
      el2.className = 'fault-badge ' + (offlineState ? 'offline' : active ? 'fault' : 'ok');
    }
    setBadge('faultBadgeMoving',    anyMoving,    offline);
    setBadge('faultBadgeOverload',  anyOverload,  offline);
    setBadge('faultBadgeUnderVolt', anyUnderVolt, offline);
    setBadge('faultBadgeOvertemp',  anyOvertemp,  offline);

    // Per-servo table
    var tbody = el('faultServoBody');
    if (!tbody) return;
    if (!joints || joints.length === 0) {
      tbody.innerHTML = '<tr><td colspan="8" style="color:var(--text-muted);text-align:center;padding:1.5rem">No data — arm not connected</td></tr>';
      return;
    }

    var rows = joints.map(function (j) {
      var avail = j.available;
      var tempHi   = avail && j.temperature > t.temp_max_c;
      var voltLow  = avail && j.voltage < t.voltage_min_v;
      var loadHi   = avail && j.load > t.load_max_pct;
      var hasFault = tempHi || voltLow || loadHi;

      function fmt(val, decimals) {
        return (typeof val === 'number' && Number.isFinite(val)) ? val.toFixed(decimals) : '—';
      }

      function fval(val, isBad, unit) {
        if (!avail) return '<span class="fval na">—</span>';
        var cls = isBad ? 'fval hi' : 'fval ok';
        return '<span class="' + cls + '">' + val + (unit || '') + '</span>';
      }

      return '<tr class="' + (hasFault ? 'fault-row' : '') + '">' +
        '<td><b>J' + j.joint + '</b></td>' +
        '<td>' + (avail ? '<span style="color:var(--status-success);font-size:0.75rem;font-weight:700">OK</span>' : '<span style="color:var(--status-danger);font-size:0.75rem;font-weight:700">N/A</span>') + '</td>' +
        '<td>' + (avail ? (j.isMoving ? '<span class="fval warn">YES</span>' : '<span class="fval ok">No</span>') : '<span class="fval na">—</span>') + '</td>' +
        '<td><span class="fval' + (avail ? '' : ' na') + '">' + (avail ? fmt(j.angleDegrees, 1) : '—') + '</span></td>' +
        '<td>' + fval(fmt(j.temperature, 1) + ' °C', tempHi) + '</td>' +
        '<td>' + fval(fmt(j.voltage, 1) + ' V', voltLow) + '</td>' +
        '<td>' + fval(fmt(j.load, 1) + '%', loadHi) + '</td>' +
        '<td>' + (avail ? (j.torqueEnabled ? '<span class="fval ok">ON</span>' : '<span class="fval na">OFF</span>') : '<span class="fval na">—</span>') + '</td>' +
        '</tr>';
    });
    tbody.innerHTML = rows.join('');
  }

  // ── tab system ────────────────────────────────────────────────────────────

  function initTabs() {
    var tabs = document.querySelectorAll('.ra-tab');
    tabs.forEach(function (tab) {
      tab.addEventListener('click', function () {
        var target = tab.getAttribute('data-tab');
        tabs.forEach(function (t) { t.classList.remove('active'); });
        document.querySelectorAll('.ra-panel').forEach(function (p) { p.classList.remove('active'); });
        tab.classList.add('active');
        var panel = el('tab-' + target);
        if (panel) panel.classList.add('active');
        if (target === 'commslog') renderCommsLog();
      });
    });
  }

  // ── event bindings ────────────────────────────────────────────────────────

  function bindEvents() {
    // Settings tab — connection
    var b;
    if ((b = el('connectBtn')))    b.addEventListener('click', function () { withBtn(b, connectRobotArm); });
    if ((b = el('disconnectBtn'))) b.addEventListener('click', function () { withBtn(b, disconnectRobotArm); });

    // Settings tab — scan
    if ((b = el('scanBtn')))     b.addEventListener('click', function () { withBtn(b, function () { return scanServos(6); }); });
    if ((b = el('scanFullBtn'))) b.addEventListener('click', function () { withBtn(b, function () { return scanServos(253); }); });

    // Settings tab — poll interval
    if ((b = el('setPollBtn'))) {
      b.addEventListener('click', function () {
        var v = Number((el('pollInterval') && el('pollInterval').value) || 500);
        POLL_INTERVAL_MS = Math.max(200, Math.min(5000, v));
        startPolling();
        showMsg('Poll interval set to ' + POLL_INTERVAL_MS + 'ms');
      });
    }

    // Settings tab — torque limit slider live display
    var sliderEl = el('torqueLimitSlider');
    if (sliderEl) {
      sliderEl.addEventListener('input', function () {
        var disp = el('torqueLimitDisplay');
        if (disp) disp.textContent = sliderEl.value + '%';
      });
    }

    // Settings tab — apply torque limit
    if ((b = el('applyTorqueLimitBtn'))) {
      b.addEventListener('click', function () {
        withBtn(b, async function () {
          var pct = Number((el('torqueLimitSlider') && el('torqueLimitSlider').value) || 50);
          var msgEl = el('torqueLimitMsg');
          try {
            await cmd({ command: 'setTorqueLimit', percent: pct });
            logEvent('info', 'Torque limit set to ' + pct + '%');
            if (msgEl) { msgEl.style.color = 'var(--status-success)'; msgEl.textContent = 'Applied — all motors limited to ' + pct + '%'; }
          } catch (e) {
            logEvent('error', 'setTorqueLimit error: ' + e.message);
            if (msgEl) { msgEl.style.color = 'var(--status-danger)'; msgEl.textContent = 'Error: ' + e.message; }
          }
        });
      });
    }

    // Settings tab — stall detection config (client-side storage only; updates summary text)
    function updateStallSummary() {
      var polls   = Number((el('stallPolls')      && el('stallPolls').value)      || 4);
      var pollMs  = Number((el('stallPollMs')      && el('stallPollMs').value)      || 200);
      var timeout = Number((el('stallTimeoutSec') && el('stallTimeoutSec').value) || 8);
      var sumEl   = el('stallTimeSummary');
      var toEl    = el('stallTimeoutSummary');
      if (sumEl) sumEl.textContent = polls + ' \u00d7 ' + pollMs + 'ms = ' + (polls * pollMs) + 'ms';
      if (toEl)  toEl.textContent  = timeout + 's';
    }
    ['stallPolls', 'stallPollMs', 'stallTimeoutSec', 'stallDelta'].forEach(function (id) {
      var inp = el(id);
      if (inp) inp.addEventListener('input', updateStallSummary);
    });
    updateStallSummary();

    if ((b = el('applyStallConfigBtn'))) {
      b.addEventListener('click', function () {
        withBtn(b, async function () {
          var cfg = {
            delta:      Number((el('stallDelta')      && el('stallDelta').value)      || 5),
            polls:      Number((el('stallPolls')      && el('stallPolls').value)      || 4),
            pollMs:     Number((el('stallPollMs')      && el('stallPollMs').value)      || 200),
            timeoutSec: Number((el('stallTimeoutSec') && el('stallTimeoutSec').value) || 8)
          };
          var msgEl = el('stallConfigMsg');
          try {
            await cmd({ command: 'setStallConfig', config: cfg });
            logEvent('info', 'Stall config: delta=' + cfg.delta + ' polls=' + cfg.polls + ' pollMs=' + cfg.pollMs + ' timeout=' + cfg.timeoutSec + 's');
            if (msgEl) { msgEl.style.color = 'var(--status-success)'; msgEl.textContent = 'Stall config applied'; }
            updateStallSummary();
          } catch (e) {
            // Server may not support this command yet — show the values locally
            if (msgEl) { msgEl.style.color = 'var(--status-warning)'; msgEl.textContent = 'Saved locally (server restart needed to persist)'; }
            updateStallSummary();
          }
        });
      });
    }

    // Joint dimensions tab
    if ((b = el('dimsReloadBtn'))) b.addEventListener('click', function () { withBtn(b, loadDimensionsConfig); });
    if ((b = el('dimsDefaultsBtn'))) b.addEventListener('click', function () {
      renderDimensionsConfig(DEFAULT_DIMENSIONS_CONFIG);
      setDimsMsg('Defaults loaded into the form');
    });
    if ((b = el('dimsSaveBtn'))) b.addEventListener('click', function () { withBtn(b, saveDimensionsConfig); });

    // Joint control tab — quick actions
    if ((b = el('homeAllBtn')))   b.addEventListener('click', function () { withBtn(b, homeAll); });
    if ((b = el('torqueOnBtn')))  b.addEventListener('click', function () { withBtn(b, function () { return setTorqueAll(true); }); });
    if ((b = el('torqueOffBtn'))) b.addEventListener('click', function () { withBtn(b, function () { return setTorqueAll(false); }); });
    if ((b = el('stopAllBtn')))   b.addEventListener('click', function () { withBtn(b, stopAll); });

    // Joint control tab — XYZ move
    if ((b = el('moveXYZBtn')))     b.addEventListener('click', function () { withBtn(b, moveXYZ); });
    if ((b = el('dismissStallBtn'))) b.addEventListener('click', function () { showStallAlert(false); });

    // Joint control tab — manual move
    if ((b = el('moveBtn')))      b.addEventListener('click', function () { withBtn(b, moveJoint); });
    if ((b = el('setSpeedBtn')))  b.addEventListener('click', function () { withBtn(b, setSpeed); });
    if ((b = el('setAccelBtn')))  b.addEventListener('click', function () { withBtn(b, setAccel); });

    // Header
    if ((b = el('eStopBtn')))     b.addEventListener('click', function () { withBtn(b, eStop); });

    // Live status tab
    if ((b = el('copyStatusBtn')))    b.addEventListener('click', copyStatusToClipboard);
    if ((b = el('refreshStatusBtn'))) b.addEventListener('click', pollStatus);
    if ((b = el('clearGraphBtn'))) b.addEventListener('click', clearAllGraphData);
    if ((b = el('exportGraphCsvBtn'))) b.addEventListener('click', exportXyzGraphCsv);

    // Debug tab
    if ((b = el('dbgEchoBtn')))      b.addEventListener('click', function () { withBtn(b, dbgEcho); });
    if ((b = el('dbgPortInfoBtn')))  b.addEventListener('click', function () { withBtn(b, dbgPortInfo); });
    if ((b = el('dbgLogsBtn')))      b.addEventListener('click', function () { withBtn(b, dbgGetLogs); });
    if ((b = el('dbgDebugOnBtn')))   b.addEventListener('click', function () { withBtn(b, function () { return dbgSetDebug(true); }); });
    if ((b = el('dbgDebugOffBtn')))  b.addEventListener('click', function () { withBtn(b, function () { return dbgSetDebug(false); }); });
    if ((b = el('dbgPingBtn')))      b.addEventListener('click', function () { withBtn(b, dbgRawPing); });
    if ((b = el('dbgRegBtn')))       b.addEventListener('click', function () { withBtn(b, dbgReadRegister); });
    if ((b = el('dbgClearBtn')))     b.addEventListener('click', dbgClearAll);
    if ((b = el('clearEventLogBtn'))) b.addEventListener('click', clearEventLog);

    // Faults tab
    if ((b = el('faultCfgSaveBtn'))) b.addEventListener('click', function () { withBtn(b, saveFaultConfig); });

    // Positions tab
    if ((b = el('taughtStopBtn')))   b.addEventListener('click', function () { taughtCycleRunning = false; withBtn(b, stopAll); });
    if ((b = el('taughtCycleBtn')))  b.addEventListener('click', runTaughtCycle);
    if ((b = el('taughtEditBtn')))   b.addEventListener('click', function () {
      taughtEditMode = !taughtEditMode;
      var l = el('taughtEditLabel'); if (l) l.textContent = taughtEditMode ? 'Done Editing' : 'Edit Positions';
      loadTaughtPositions();
    });
    if ((b = el('posRefreshBtn')))   b.addEventListener('click', function () { withBtn(b, loadPositions); });
    if ((b = el('posTorqueOnBtn')))  b.addEventListener('click', function () { withBtn(b, function () { return setTorqueAll(true); }); });
    if ((b = el('posTorqueOffBtn'))) b.addEventListener('click', function () { withBtn(b, function () { return setTorqueAll(false); }); });
    POSITIONS.forEach(function (pos) {
      var sb = el(pos.saveBtn);
      var mb = el(pos.moveBtn);
      var ub = el(pos.useBtn);
      if (sb) sb.addEventListener('click', (function (p) { return function () { withBtn(sb, function () { return savePosition(p); }); }; })(pos));
      if (mb) mb.addEventListener('click', (function (p) { return function () { withBtn(mb, function () { return moveToPosition(p); }); }; })(pos));
      if (ub) ub.addEventListener('click', (function (p) { return function () { useCurrentPosition(p); }; })(pos));
    });

    // PLC auto-move — interval input (apply on change, no button needed)
    var intervalInput = el('plcMoveInterval');
    if (intervalInput) {
      intervalInput.disabled = true;
      intervalInput.title = 'PLC auto-move is now handled by the backend';
      intervalInput.addEventListener('change', function () {
        var v = Math.max(50, Math.min(5000, Number(intervalInput.value) || 300));
        intervalInput.value = v;
        plcAuto.intervalMs = v;
        updatePlcAutoBadge();
        showMsg('PLC auto-move timing is handled by the backend');
      });
    }

    function saveCollisionAutoRestart() {
      var on = el('collAutoEnabled'), delay = el('collAutoDelay'), msg = el('collAutoMsg');
      var maxC = el('collAutoMax'), win = el('collAutoWindow');
      if (!on || !delay || !maxC || !win) return;
      apiRequest('/api/robot-arm/collision-auto-restart', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled: on.checked, delay_s: Number(delay.value), max_collisions: Number(maxC.value), window_s: Number(win.value) })
      }).then(function (r) {
        if (msg) { msg.textContent = r.collision_auto_restart.enabled ? 'Saved: restarts after ' + r.collision_auto_restart.delay_s + ' s; locks out at ' + r.collision_auto_restart.max_collisions + ' collisions in ' + r.collision_auto_restart.window_s + ' s' : 'Saved: auto-restart off'; msg.style.color = 'var(--status-success)'; }
      }).catch(function (e) {
        if (msg) { msg.textContent = 'Not saved: ' + e.message; msg.style.color = 'var(--status-danger)'; }
      });
    }
    if (el('collAutoEnabled')) el('collAutoEnabled').addEventListener('change', saveCollisionAutoRestart);
    ['collAutoDelay', 'collAutoMax', 'collAutoWindow'].forEach(function (id) { if (el(id)) el(id).addEventListener('change', saveCollisionAutoRestart); });

    function bindClearCollision(clrBtn) {
      if (!clrBtn) return;
      clrBtn.addEventListener('click', async function () {
        if (!window.confirm('Clear the collision stop?\n\nCheck the arm is clear of whatever it hit. Torque stays OFF until you turn it on.')) return;
        try {
          var r = await apiRequest('/api/robot-arm/clear-collision', { method: 'POST' });
          plcAuto.backend = r.plc_auto;
          showMsg('Collision cleared. Torque is off; enable it when the arm is clear.');
        } catch (e) {
          showMsg('Could not clear collision: ' + e.message, true);
        }
        updatePlcAutoBadge();
      });
    }
    bindClearCollision(el('clearCollisionBtnHdr'));

    // Auto-move master switch (persisted on the Pi, see /api/robot-arm/auto-move-enabled)
    var autoTog = el('autoMoveEnabledToggle');
    if (autoTog) {
      autoTog.addEventListener('change', async function () {
        var want = autoTog.checked;
        if (want && !window.confirm('Enable PLC auto-move?\n\nThe arm will move on its own whenever the PLC commands it. Make sure the area is clear and the E-stop is within reach.')) {
          autoTog.checked = false;
          return;
        }
        try {
          var resp = await apiRequest('/api/robot-arm/auto-move-enabled', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ enabled: want })
          });
          plcAuto.backend = resp.plc_auto;
          showMsg('PLC auto-move ' + (want ? 'ENABLED' : 'DISABLED'));
        } catch (e) {
          autoTog.checked = !want;
          showMsg('Could not change auto-move setting: ' + e.message, true);
        }
        updatePlcAutoBadge();
      });
    }

    // Manual override toggles (PLC Auto-Move section and Positions tab share one handler)
    ['manualOverrideToggle', 'manualOverrideToggle2'].forEach(function (id) {
      var tog = el(id);
      if (!tog) return;
      tog.addEventListener('change', async function () {
        var want = tog.checked;
        try {
          if (want) await enableManualOverride(); else await disableManualOverride();
        } catch (e) {
          plcAuto.manualOverride = !want;
          showMsg('Manual override error: ' + e.message, true);
        }
        syncOverrideMirror();
      });
    });

    // Comms log tab
    document.querySelectorAll('.comms-filter-btn').forEach(function (btn) {
      btn.addEventListener('click', function () {
        commsFilter = btn.getAttribute('data-filter');
        document.querySelectorAll('.comms-filter-btn').forEach(function (b) { b.classList.remove('active'); });
        btn.classList.add('active');
        renderCommsLog();
      });
    });
    var hidePollsChk = el('commsHidePolls');
    if (hidePollsChk) {
      hidePollsChk.addEventListener('change', function () {
        commsHidePolls = hidePollsChk.checked;
        renderCommsLog();
      });
    }
    var groupRepeatsChk = el('commsGroupRepeats');
    if (groupRepeatsChk) {
      groupRepeatsChk.checked = commsGroupRepeats;
      groupRepeatsChk.addEventListener('change', function () {
        commsGroupRepeats = groupRepeatsChk.checked;
        renderCommsLog();
      });
    }
    if ((b = el('commsClearBtn')))    b.addEventListener('click', clearCommsLog);
    if ((b = el('commsExportBtn')))   b.addEventListener('click', exportCommsCsv);
    if ((b = el('commsPauseBtn'))) {
      b.addEventListener('click', function () {
        setCommsPaused(!commsPaused);
      });
    }
    if ((b = el('commsDetailClose'))) b.addEventListener('click', function () {
      var d = el('commsDetail'); if (d) d.style.display = 'none';
    });
  }

  async function setBackendManualOverride(enabled) {
    var resp = await apiRequest('/api/robot-arm/manual-override', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled: !!enabled, duration_sec: 600 })
    });
    plcAuto.manualOverride = !!resp.enabled;
    plcAuto.overrideSecsLeft = Number(resp.remaining_seconds || 0);
    return resp;
  }

  // One-line explanation of a collision latch: which joint, when, how hard it was working.
  function describeCollision(coll, ar) {
    var t = coll.at ? new Date(coll.at) : null;
    var when = '';
    if (t && !isNaN(t.getTime())) {
      var ago = Math.max(0, Math.round((Date.now() - t.getTime()) / 1000));
      when = ' at ' + t.toLocaleTimeString() + (ago < 3600 ? ' (' + (ago < 60 ? ago + ' s' : Math.round(ago / 60) + ' min') + ' ago)' : '');
    }
    var d = coll.detail || {};
    var bits = [];
    if (d.lastLoad != null) {
      var age = d.lastLoadAgeMs != null ? ', ' + (d.lastLoadAgeMs / 1000).toFixed(1) + ' s before the trip' : '';
      bits.push('last load reading ' + Math.abs(Math.round(d.lastLoad)) + '%' + age);
    }
    if (d.peakLoad3s != null) bits.push('peak ' + Math.round(d.peakLoad3s) + '% in the 3 s before');
    if (d.angleDegrees != null) bits.push('J' + coll.joint + ' at ' + d.angleDegrees.toFixed(0) + '°');
    if (d.voltage != null) bits.push(d.voltage.toFixed(1) + ' V');
    if (d.temperature != null) bits.push(d.temperature + '°C');
    return 'COLLISION STOP - joint ' + coll.joint + ' ' + coll.reason + when + '. ' +
      (bits.length ? bits.join(', ') + '. ' : 'No load reading was captured. ') +
      'Torque cut on all joints. ' + (
        ar && ar.enabled && ar.remaining_s != null ? 'Auto-restart in ' + Math.ceil(ar.remaining_s) + ' s.'
        : ar && ar.locked_out ? 'LOCKED OUT: ' + ar.max_collisions + ' collisions within ' + ar.window_s + ' s. Reset with Clear Collision here or the PLC reset button (' + (ar.reset_input || 'I0.2') + '), then re-enable torque.'
        : ar && ar.enabled ? 'Auto-restarting...'
        : 'Clear it, then re-enable torque.');
  }

  function updatePlcAutoBadge() {
    var badge = el('plcAutoBadge');
    if (!badge) return;
    var autoTog = el('autoMoveEnabledToggle');
    if (autoTog && plcAuto.backend) autoTog.checked = !!plcAuto.backend.enabled;
    if (plcAuto.backend && plcAuto.backend.speed_max) applySpeedLimit(plcAuto.backend.speed_max);
    var plcData = plcAuto.latestPlcData;
    var plcConn = !!(plcData && plcData.plc_connected);
    var coll = plcAuto.backend && plcAuto.backend.collision;
    var carCfg = plcAuto.backend && plcAuto.backend.collision_auto_restart;
    if (carCfg) {
      var carOn = el('collAutoEnabled'), carDelay = el('collAutoDelay'), carMax = el('collAutoMax'), carWin = el('collAutoWindow');
      if (carOn && document.activeElement !== carOn) carOn.checked = !!carCfg.enabled;
      if (carDelay && document.activeElement !== carDelay) carDelay.value = carCfg.delay_s;
      if (carMax && document.activeElement !== carMax) carMax.value = carCfg.max_collisions;
      if (carWin && document.activeElement !== carWin) carWin.value = carCfg.window_s;
    }
    var hdrAlert = el('collisionAlert');
    if (hdrAlert) hdrAlert.style.display = coll ? 'flex' : 'none';
    if (coll) {
      var cText = describeCollision(coll, plcAuto.backend && plcAuto.backend.collision_auto_restart);
      var hdrText = el('collisionAlertText');
      if (hdrText) hdrText.textContent = cText;
      badge.textContent = 'Collision stop';   // full text and the Clear button live in the tab header
      badge.className = 'plc-auto-badge offline';
      if (!taughtPollTimer) taughtMsg(cText, true);
      return;
    }
    if (!plcConn) {
      badge.textContent = 'PLC Offline';
      badge.className = 'plc-auto-badge offline';
    } else if (plcAuto.manualOverride) {
      badge.textContent = 'Paused - Manual Override';
      badge.className = 'plc-auto-badge paused';
    } else if (!state.bridgeConnected) {
      badge.textContent = 'Bridge Offline';
      badge.className = 'plc-auto-badge offline';
    } else {
      var pa = plcAuto.backend;
      var gateText = {
        no_command: 'Idle - no PLC command',
        dead_bus: 'Gated - servo bus not responding'
      };
      if (!pa) {
        badge.textContent = 'Backend Auto';
        badge.className = 'plc-auto-badge active';
      } else if (pa.gate === 'disabled') {
        badge.textContent = 'DISABLED (config: plc_auto_move_enabled = false)';
        badge.className = 'plc-auto-badge offline';
      } else if (pa.gate) {
        badge.textContent = gateText[pa.gate] || ('Gated: ' + pa.gate);
        badge.className = 'plc-auto-badge ' + (pa.gate === 'no_command' ? 'paused' : 'offline');
      } else if (pa.station) {
        badge.textContent = 'Active - ' + pa.station + ' step ' + pa.step + '/' + pa.steps;
        badge.className = 'plc-auto-badge active';
      } else {
        badge.textContent = 'Active - waiting for PLC command';
        badge.className = 'plc-auto-badge active';
      }
    }
  }

  async function plcAutoTick() {
    updatePlcAutoBadge();
  }

  function startPlcAutoMove() {
    stopPlcAutoMove();
    updatePlcAutoBadge();
  }

  function stopPlcAutoMove() {
    if (plcAuto.timer) { window.clearInterval(plcAuto.timer); plcAuto.timer = null; }
  }

  async function enableManualOverride() {
    await setBackendManualOverride(true);
    if (plcAuto.overrideCountdownTimer) window.clearInterval(plcAuto.overrideCountdownTimer);
    plcAuto.overrideCountdownTimer = window.setInterval(tickOverrideCountdown, 1000);
    var cdEl = el('overrideCountdown');
    if (cdEl) { cdEl.textContent = '10:00'; cdEl.style.display = ''; }
    setManualMoveEnabled(true);
    updatePlcAutoBadge();
    showMsg('Manual override ON - PLC auto-move paused for 10 min');
  }

  async function disableManualOverride() {
    await setBackendManualOverride(false);
    if (plcAuto.overrideCountdownTimer) { window.clearInterval(plcAuto.overrideCountdownTimer); plcAuto.overrideCountdownTimer = null; }
    plcAuto.overrideSecsLeft = 0;
    var cdEl = el('overrideCountdown');
    if (cdEl) cdEl.style.display = 'none';
    var tog = el('manualOverrideToggle');
    if (tog) tog.checked = false;
    setManualMoveEnabled(false);
    updatePlcAutoBadge();
    showMsg('Manual override OFF - PLC auto-move resumed');
  }

  // ── Gripper (end-tool hobby servo) ─────────────────────────────────────────
  var gripLoopRunning = false;
  var gripperCycleOnceFn = null;   // set by initGripper: open, hold, close, hold; resolves true if the gripper answered

  function initJ6Speed() {
    var slider = el('j6SpeedSlider'), label = el('j6SpeedLabel'), msg = el('j6SpeedMsg');
    if (!slider) return;
    slider.addEventListener('input', function () { label.textContent = slider.value; });
    slider.addEventListener('change', function () {
      msg.textContent = 'Saving…';
      apiRequest('/api/robot-arm/j6-speed', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ deg_per_sec: Number(slider.value) })
      }).then(function (r) { msg.textContent = 'Saved on the Pi: ' + r.deg_per_sec + ' °/s'; })
        .catch(function (e) { msg.textContent = 'Not saved: ' + e.message; });
    });
    apiRequest('/api/robot-arm/j6-speed').then(function (r) {
      slider.min = r.min; slider.max = r.max; slider.value = r.deg_per_sec; label.textContent = r.deg_per_sec;
    }).catch(function () { label.textContent = '35'; msg.textContent = 'Could not read the saved speed'; });
  }

  function initGripper() {
    initJ6Speed();
    if (!el('gripSlider')) return;
    var closedIn = el('gripClosedAngle'), openIn = el('gripOpenAngle');
    try {
      var saved = JSON.parse(localStorage.getItem('sf2.gripper') || 'null');
      if (saved && isFinite(saved.closed) && isFinite(saved.open)) { closedIn.value = saved.closed; openIn.value = saved.open; }
    } catch (_) {}
    // The Pi holds the real calibration so every browser and Cycle All agree, whichever
    // way the gripper was assembled. Local storage above is only a fallback if the Pi is unreachable.
    apiRequest('/api/robot-arm/gripper-config').then(function (r) {
      if (r && r.gripper) {
        closedIn.value = r.gripper.closed; openIn.value = r.gripper.open;
        showPct(Number(el('gripSlider').value));
      }
    }).catch(function () {});

    function angles() {
      var c = Math.max(0, Math.min(180, Number(closedIn.value)));
      var o = Math.max(0, Math.min(180, Number(openIn.value)));
      return { closed: isFinite(c) ? c : 60, open: isFinite(o) ? o : 120 };
    }
    function msg(t, err) {
      var m = el('gripMsg');
      if (m) { m.textContent = t; m.style.color = err ? 'var(--status-error, #e55)' : 'var(--text-muted)'; }
    }
    function pctToAngle(p) { var a = angles(); return a.closed + (a.open - a.closed) * (p / 100); }
    function showPct(p) {
      el('gripPctLabel').textContent = Math.round(p) + '%';
      el('gripAngleLabel').textContent = pctToAngle(p).toFixed(0) + '°';
      el('gripSlider').value = p;
      el('gripPctInput').value = Math.round(p);
    }
    async function setPct(p) {
      p = Math.max(0, Math.min(100, Number(p)));
      if (!isFinite(p)) return false;
      showPct(p);
      try {
        var r = await cmd({ command: 'toolSetServoEnabledAndAngle', angle: Math.round(pctToAngle(p)) });
        var b = (r && r.bridge_response) || r || {};
        if (b.type === 'error') { msg(b.message || 'Gripper command failed', true); return false; }
        msg('');
        return true;
      } catch (e) {
        msg('Gripper command failed: ' + e.message, true);
        return false;
      }
    }
    var sleep = function (ms) { return new Promise(function (r) { setTimeout(r, ms); }); };
    function setLoopUi(running, text) {
      gripLoopRunning = running;
      el('gripLoopStartBtn').disabled = running;
      el('gripLoopStatus').textContent = text || '';
    }

    function saveCal() {
      var a = angles();
      try { localStorage.setItem('sf2.gripper', JSON.stringify(a)); } catch (_) {}
      showPct(Number(el('gripSlider').value));
      apiRequest('/api/robot-arm/gripper-config', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(a)
      }).then(function () { msg('Calibration saved on the Pi'); })
        .catch(function (e) { msg('Not saved on the Pi: ' + e.message, true); });
    }
    closedIn.addEventListener('change', saveCal);
    openIn.addEventListener('change', saveCal);
    el('gripSwapBtn').addEventListener('click', function () {
      var t = closedIn.value; closedIn.value = openIn.value; openIn.value = t; saveCal();
    });

    el('gripOpenBtn').addEventListener('click', function () { setPct(100); });
    el('gripCloseBtn').addEventListener('click', function () { setPct(0); });
    el('gripGoBtn').addEventListener('click', function () { setPct(el('gripPctInput').value); });
    el('gripPctInput').addEventListener('keydown', function (ev) { if (ev.key === 'Enter') setPct(el('gripPctInput').value); });
    el('gripSlider').addEventListener('input', function () { showPct(Number(el('gripSlider').value)); });
    el('gripSlider').addEventListener('change', function () { setPct(el('gripSlider').value); });
    el('gripReleaseBtn').addEventListener('click', async function () {
      gripLoopRunning = false;
      try { await cmd({ command: 'toolSetServoEnabled', enabled: false }); msg('Gripper servo off'); }
      catch (e) { msg('Failed: ' + e.message, true); }
    });

    gripperCycleOnceFn = async function () {
      var hold = Math.max(0.2, Number(el('gripLoopHold').value) || 1.5) * 1000;
      if (!(await setPct(100))) return false;
      await sleep(hold);
      if (!(await setPct(0))) return false;
      await sleep(hold);
      return true;
    };

    // Live current graph: polls only while the Gripper tab is showing and the Live box is ticked.
    (function () {
      var canvas = el('gripLiveCanvas'), box = el('gripLiveOn'), nowEl = el('gripLiveNow');
      if (!canvas || !box) return;
      var WINDOW_S = 30, YMAX = 2000, samples = [], angle = null, tick = 0, busy = false;
      function css(n, fb) { var v = getComputedStyle(document.documentElement).getPropertyValue(n).trim(); return v || fb; }
      var angleCanvas = el('gripLiveAngleCanvas');
      // One chart: canvas, which sample field, y max, grid lines, optional dashed reference, red dots above a threshold.
      function drawChart(cv, key, ymax, gridVals, ref, hot) {
        if (!cv) return;
        var dpr = window.devicePixelRatio || 1, w = cv.clientWidth, h = cv.clientHeight;
        if (!w || !h) return;
        if (cv.width !== Math.round(w * dpr)) { cv.width = Math.round(w * dpr); cv.height = Math.round(h * dpr); }
        var c = cv.getContext('2d'); c.setTransform(dpr, 0, 0, dpr, 0, 0); c.clearRect(0, 0, w, h);
        var L = 40, R = 8, T = 8, B = 20, muted = css('--text-muted', '#8899a6'), grid = 'rgba(128,140,150,0.25)';
        var X = function (age) { return L + (1 - age / WINDOW_S) * (w - L - R); };
        var Y = function (v) { return T + (1 - Math.max(0, Math.min(v, ymax)) / ymax) * (h - T - B); };
        c.font = '11px monospace'; c.textAlign = 'right'; c.fillStyle = muted; c.lineWidth = 1;
        gridVals.forEach(function (g) {
          c.strokeStyle = grid; c.beginPath(); c.moveTo(L, Y(g) + 0.5); c.lineTo(w - R, Y(g) + 0.5); c.stroke();
          c.fillText(String(g), L - 5, Y(g) + 4);
        });
        c.textAlign = 'center';
        [0, 10, 20, 30].forEach(function (a) { c.fillText(a === 0 ? 'now' : '-' + a + ' s', X(a), h - 5); });
        if (ref != null) {
          c.strokeStyle = css('--status-success', '#3fb27f'); c.setLineDash([4, 3]); c.beginPath(); c.moveTo(L, Y(ref) + 0.5); c.lineTo(w - R, Y(ref) + 0.5); c.stroke(); c.setLineDash([]);
        }
        var now = Date.now() / 1000, pts = samples.filter(function (p) { return now - p.t <= WINDOW_S && p[key] != null; });
        if (!pts.length) return;
        c.strokeStyle = css('--accent-start', '#4f8cff'); c.lineWidth = 2; c.lineJoin = 'round'; c.beginPath();
        pts.forEach(function (p, i) { var x = X(now - p.t), y = Y(p[key]); if (i) c.lineTo(x, y); else c.moveTo(x, y); });
        c.stroke();
        if (hot != null) {
          c.fillStyle = css('--status-danger', '#e5534b');
          pts.forEach(function (p) { if (p[key] > hot) { c.beginPath(); c.arc(X(now - p.t), Y(p[key]), 3, 0, 6.283); c.fill(); } });
        }
      }
      function draw() {
        drawChart(canvas, 'v', YMAX, [0, 500, 1000, 1500, 2000], 95, 500);
        drawChart(angleCanvas, 'a', 180, [0, 45, 90, 135, 180], null, null);
      }
      function active() { var p = el('tab-gripper'); return p && p.classList.contains('active') && !document.hidden && box.checked; }
      async function poll() {
        if (busy) return;
        busy = true;
        try {
          var r = await cmd({ command: 'toolReadCurrents' });
          var b = (r && r.bridge_response) || r || {};
          if (b.type === 'error') throw new Error(b.message || 'read failed');
          var v = Number(b.servoCurrentRaw);
          var st = await cmd({ command: 'toolGetServoState' });
          var sb = (st && st.bridge_response) || st || {};
          angle = sb.type === 'toolServoState' ? sb : null;
          samples.push({ t: Date.now() / 1000, v: isFinite(v) ? v : null, a: angle && isFinite(Number(angle.currentAngle)) ? Number(angle.currentAngle) : null });
          var cutoff = Date.now() / 1000 - WINDOW_S - 2;
          while (samples.length && samples[0].t < cutoff) samples.shift();
          nowEl.textContent = 'Current ' + (isFinite(v) ? v : '?') + (angle ? '   Commanded ' + angle.currentAngle + '\u00b0   Servo ' + (angle.enabled ? 'on' : 'off') : '');
        } catch (e) {
          nowEl.textContent = 'Live read failed: ' + e.message;
        } finally { busy = false; draw(); }
      }
      setInterval(function () { if (active()) poll(); }, 400);
      window.addEventListener('resize', draw);
      box.addEventListener('change', function () { if (!box.checked) nowEl.textContent = 'Paused'; });
    })();

    el('gripLoopStopBtn').addEventListener('click', function () { gripLoopRunning = false; });
    el('gripLoopStartBtn').addEventListener('click', async function () {
      var n = Math.max(1, Math.min(1000, parseInt(el('gripLoopCount').value, 10) || 1));
      var hold = Math.max(0.2, Number(el('gripLoopHold').value) || 1.5) * 1000;
      setLoopUi(true, 'Starting...');
      for (var i = 1; i <= n && gripLoopRunning; i++) {
        el('gripLoopStatus').textContent = 'Cycle ' + i + ' / ' + n + ' - opening';
        if (!(await setPct(100))) break;
        await sleep(hold);
        if (!gripLoopRunning) break;
        el('gripLoopStatus').textContent = 'Cycle ' + i + ' / ' + n + ' - closing';
        if (!(await setPct(0))) break;
        await sleep(hold);
      }
      setLoopUi(false, gripLoopRunning ? 'Done' : 'Stopped');
    });

    // Show the servo's real position when the tab is first used.
    cmd({ command: 'toolGetServoState' }).then(function (r) {
      var b = (r && r.bridge_response) || r || {};
      if (b.type === 'toolServoState' && isFinite(b.currentAngle)) {
        var a = angles();
        var p = a.open === a.closed ? 50 : (b.currentAngle - a.closed) / (a.open - a.closed) * 100;
        showPct(Math.max(0, Math.min(100, p)));
      } else { showPct(50); }
    }).catch(function () { showPct(50); });
  }

  // ── Protection tab: per-joint servo overload torque (0x24) / protective torque (0x22) ──
  var PROT_ADDR_PROTECTIVE = 34;   // 0x22
  var PROT_ADDR_OVERLOAD = 36;     // 0x24
  var protServo = {};              // joint -> {overload, protective} as last read from the servo
  var protPeak = [0, 0, 0, 0, 0, 0];
  var protTimer = null;

  function initProtection() {
    var body = el('protRows');
    if (!body) return;
    var html = '';
    for (var j = 1; j <= 6; j++) {
      html += '<tr data-j="' + j + '">' +
        '<td>J' + j + '</td>' +
        '<td id="protLoad' + j + '">--</td>' +
        '<td id="protPeak' + j + '">--</td>' +
        '<td><input class="ra-input" id="protOver' + j + '" type="number" min="1" max="100" step="1" style="width:80px"></td>' +
        '<td><input class="ra-input" id="protProt' + j + '" type="number" min="0" max="100" step="1" style="width:80px"></td>' +
        '<td id="protCur' + j + '" style="color:var(--text-muted)">--</td>' +
        '<td><button class="ra-btn ra-btn-ghost" data-apply="' + j + '">Apply</button></td>' +
        '</tr>';
    }
    body.innerHTML = html;

    function msg(t, err) {
      var m = el('protMsg');
      if (m) { m.textContent = t; m.style.color = err ? 'var(--status-error, #e55)' : 'var(--text-muted)'; }
    }
    function bridge(r) { return (r && r.bridge_response) || r || {}; }

    async function readJoint(j) {
      var b = bridge(await cmd({ command: 'readServoEepromRaw', joint: j }));
      if (b.type !== 'servoEepromRaw' || !b.eepromBytes) throw new Error(b.message || ('J' + j + ' read failed'));
      protServo[j] = { overload: b.eepromBytes[PROT_ADDR_OVERLOAD], protective: b.eepromBytes[PROT_ADDR_PROTECTIVE] };
      el('protCur' + j).textContent = protServo[j].overload + ' / ' + protServo[j].protective;
      return protServo[j];
    }
    async function readAll(fillInputs) {
      msg('Reading…');
      try {
        for (var j = 1; j <= 6; j++) {
          var v = await readJoint(j);
          if (fillInputs) { el('protOver' + j).value = v.overload; el('protProt' + j).value = v.protective; }
        }
        msg('Read OK.');
      } catch (e) { msg('Read failed: ' + e.message, true); }
    }
    async function writeReg(j, address, value) {
      // Backend adds the control password itself (only for these two registers).
      var r = await apiRequest('/api/robot-arm/protection-write', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ joint: j, address: address, rawValue: value })
      });
      var b = bridge(r);
      if (r && r.success === false) throw new Error(r.error || 'write failed');
      if (b.type === 'error') throw new Error(b.message || 'write failed');
    }
    async function applyJoints(list) {
      var plan = [], warn = [];
      for (var k = 0; k < list.length; k++) {
        var j = list[k];
        var over = Math.round(Number(el('protOver' + j).value));
        var prot = Math.round(Number(el('protProt' + j).value));
        if (!(over >= 1 && over <= 100) || !(prot >= 0 && prot <= 100)) { msg('J' + j + ': overload 1-100, protective 0-100.', true); return; }
        var cur = protServo[j] || {};
        if (over !== cur.overload || prot !== cur.protective) plan.push({ j: j, over: over, prot: prot, cur: cur });
        if (over <= protPeak[j - 1]) warn.push('J' + j + ' (' + over + '% vs peak load ' + protPeak[j - 1].toFixed(0) + '%)');
      }
      if (!plan.length) { msg('Nothing to change.'); return; }
      if (warn.length && !window.confirm('Overload torque is at or below the load already seen on: ' + warn.join(', ') +
          '.\n\nThe servo can trip while holding still, and the collision stop will then cut torque on ALL joints and the arm will drop.\n\nSupport the arm and continue?')) {
        msg('Cancelled.'); return;
      }
      try {
        for (var i = 0; i < plan.length; i++) {
          var p = plan[i];
          // Raise the protective torque first when raising, lower the threshold last, so the pair is never briefly worse than either end state.
          await writeReg(p.j, PROT_ADDR_PROTECTIVE, p.prot);
          await writeReg(p.j, PROT_ADDR_OVERLOAD, p.over);
          await readJoint(p.j);
        }
        msg('Applied to ' + plan.map(function (p) { return 'J' + p.j; }).join(', ') + '.');
      } catch (e) { msg('Write failed: ' + e.message, true); }
    }

    body.addEventListener('click', function (ev) {
      var t = ev.target.closest('[data-apply]');
      if (t) applyJoints([Number(t.getAttribute('data-apply'))]);
    });
    el('protReadBtn').addEventListener('click', function () { readAll(true); });
    el('protApplyAllBtn').addEventListener('click', function () { applyJoints([1, 2, 3, 4, 5, 6]); });
    el('protDefaultsBtn').addEventListener('click', function () {
      for (var j = 1; j <= 6; j++) { el('protOver' + j).value = 40; el('protProt' + j).value = 10; }
    });
    el('protResetPeakBtn').addEventListener('click', function () { protPeak = [0, 0, 0, 0, 0, 0]; });

    // Live load: only polled while the tab is showing.
    async function pollLoad() {
      var panel = el('tab-protection');
      if (!panel || !panel.classList.contains('active')) return;
      try {
        var res = await fetch('/api/robot-arm/status', { cache: 'no-store' });
        var d = await res.json();
        var joints = (d.status && d.status.joints) || [];
        joints.forEach(function (jt) {
          var i = jt.joint - 1;
          if (i < 0 || i > 5 || typeof jt.load !== 'number') return;
          var l = Math.abs(jt.load);
          protPeak[i] = Math.max(protPeak[i], l);
          el('protLoad' + jt.joint).textContent = l.toFixed(1) + '%';
          el('protPeak' + jt.joint).textContent = protPeak[i].toFixed(1) + '%';
        });
      } catch (_) {}
    }
    protTimer = window.setInterval(pollLoad, 500);
    document.querySelector('.ra-tab[data-tab="protection"]').addEventListener('click', function () { readAll(true); });
  }

  function init() {
    initProtection();
    initGripper();
    initTabs();
    bindEvents();
    initXyzGraphCanvas();
    startPolling();
    startPlcAutoMove();
    initSharedSpeed();
    loadPositions();
    loadTaughtPositions();
    loadFaultConfig();
    initFaultLog();
    initJog();
    loadDimensionsConfig();
    setCommsPaused(false);
  }

  // Hook used by the Program tab's mode bar (robot-arm-program.js).
  window.sf2Arm = {
    enableOverride: function () { return enableManualOverride(); },
    disableOverride: function () { return disableManualOverride(); },
    setManualMoveEnabled: function (on) { setManualMoveEnabled(on); }
  };

  window.addEventListener('beforeunload', function () {
    stopPolling();
    stopPlcAutoMove();
    if (plcAuto.overrideCountdownTimer) window.clearInterval(plcAuto.overrideCountdownTimer);
  });
  document.addEventListener('DOMContentLoaded', init);
})();
