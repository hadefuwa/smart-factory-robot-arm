"""
OEE / production logger for Smart Factory 2.

Watches the PLC worker's cache (DB123/DB124) and raw I/O snapshot from its own
thread (never the 100 ms worker thread), turns PLC edges into OEE events, and
keeps rollups for today / this month / all time.

Storage (OEE_DIR, default /home/pi/sf2/oee):
  events/oee-active.jsonl         raw events, one JSON object per line, append + fsync
  events/oee-<date>-<seq>.jsonl   rotated at 1 MB; keep at most 100 files, none older than 12 months
  rollups.json                    per-day totals + detector checkpoint, written temp + rename

The raw events are the source of truth. rollups.json records the last event seq it
includes; at start-up any later events are replayed into it, and if it is missing or
unreadable it is rebuilt from all raw events. So a power cut can't lose or double count.

Signals (all from DB123 "IO", which is non-optimised, so snap7 reads them):
  System.State (DBW40)       sequence state, numbered as in the PLC's Sequence_V2 (FB21, 2026-12-01):
                             2/3 = new cube cycle, 8 -> 9 = material counted, 13 -> 14 = placed
                             in the pallet, 16 -> 17 (pass) / 18 (fail) = quarantine decided,
                             19 = batch complete (pallet full), 0 = reset.
                             (The old FB19 numbering was 9/10 -> 12 placed, 11 -> 12 quarantine,
                             12 + Pallet_Full idle. Event logs recorded before the switch-over use it.)
  Cubes.Steel/Alluminium/Yellow/Purple_Count   +1 in State 8 gives the cube class
  System.Active_Fault, No_Faults, Safety_OK    fault
  Startup_Completed, Pallet.Pallet_Full        stopped / idle (blocked)
  Inspection_Result (DBW44)  1 pass, 2 fail when State 16 is left
  %Q0.6 Reject and DB124 defect_detected       camera reject (counted only around State 3)

Machine states: running, idle, fault, stopped, offline (PLC not reachable).
  scheduled = running + idle + fault;  downtime = idle + fault
"""

import json
import logging
import os
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, Iterable, List, Optional

logger = logging.getLogger(__name__)

OEE_DIR = os.environ.get('SF2_OEE_DIR', '/home/pi/sf2/oee')

IDEAL_CYCLE_S = 10.0
SAMPLE_PERIOD_S = 0.1
HEARTBEAT_S = 60.0
ROLLUP_SAVE_S = 10.0
ROTATE_BYTES = 1_000_000
MAX_FILES = 100
MAX_AGE_DAYS = 365
STATE_DEBOUNCE_S = 1.0
IDLE_AFTER_S = 30.0          # waiting in State 2/3 (no cube) longer than this = idle
REJECT_MERGE_S = 2.0         # Q0.6 + DB124 defect edges within this window = one reject
REJECT_STATE_GRACE_S = 1.0   # reject edge counts if State was 3 within this long
RECENT_KEEP_S = 25 * 3600    # in-memory history for /trend and cubes/min
STALE_CACHE_S = 3.0
CHECKPOINT_MAX_AGE_S = 600.0

MACHINE_STATES = ('running', 'idle', 'fault', 'stopped', 'offline')
CLASS_COUNTERS = {            # PLC cache key -> cube class
    'steel_count': 'steel',
    'aluminum_count': 'aluminium',
    'yellow_count': 'yellow',
    'white_count': 'purple',   # DB123 Cubes.Purple_Count (old Pi name 'white_count')
}
CLASSES = ('steel', 'aluminium', 'yellow', 'purple', 'metal', 'unknown')
# Sequence_V2 (FB21) state numbers used by the detector.
WAITING_STATES = (2, 3)            # gantry home / camera: waiting for a cube
CAMERA_STATE = 3
MATERIAL_STATE = 8                 # cube counted (class counter +1)
INSPECT_OR_SORT_STATE = 9          # first state after the count
DROP_IN_PALLET_STATE = 13          # 13 -> 14 = cube placed in its bay
CUBE_FINISHED_STATE = 14
WAIT_FOR_INSPECTION_STATE = 16     # operator inspects; Inspection_Result set here
INSPECTION_DONE_STATES = (17, 18)  # 17 pass (re-grip -> pallet), 18 fail (re-grip -> hopper)
BATCH_COMPLETE_STATE = 19          # pallet full, waiting for Confirm_Reset


# ---------------------------------------------------------------------------
# Raw event store
# ---------------------------------------------------------------------------

class EventStore:
    ACTIVE = 'oee-active.jsonl'

    def __init__(self, directory: str):
        self.dir = directory
        os.makedirs(self.dir, exist_ok=True)
        self.lock = threading.Lock()
        self.active_path = os.path.join(self.dir, self.ACTIVE)
        self.last_seq = self._find_last_seq()
        self._last_prune = 0.0

    def _files(self) -> List[str]:
        """Rotated files oldest-first, then the active file."""
        names = sorted(n for n in os.listdir(self.dir)
                       if n.startswith('oee-') and n.endswith('.jsonl') and n != self.ACTIVE)
        out = [os.path.join(self.dir, n) for n in names]
        if os.path.exists(self.active_path):
            out.append(self.active_path)
        return out

    @staticmethod
    def _read_lines(path: str) -> Iterable[Dict[str, Any]]:
        try:
            with open(path, 'r', encoding='utf-8') as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        yield json.loads(line)
                    except ValueError:
                        continue   # torn line from a power cut
        except FileNotFoundError:
            return

    def _find_last_seq(self) -> int:
        for path in reversed(self._files()):
            last = 0
            for ev in self._read_lines(path):
                last = max(last, int(ev.get('seq', 0)))
            if last:
                return last
        return 0

    def append(self, event: Dict[str, Any]) -> Dict[str, Any]:
        with self.lock:
            self.last_seq += 1
            event = dict(event, seq=self.last_seq)
            line = json.dumps(event, separators=(',', ':')) + '\n'
            needs_nl = False
            if os.path.exists(self.active_path) and os.path.getsize(self.active_path) > 0:
                with open(self.active_path, 'rb') as f:
                    f.seek(-1, os.SEEK_END)
                    needs_nl = f.read(1) != b'\n'
            with open(self.active_path, 'a', encoding='utf-8') as f:
                if needs_nl:
                    f.write('\n')
                f.write(line)
                f.flush()
                os.fsync(f.fileno())
            if os.path.getsize(self.active_path) >= ROTATE_BYTES:
                self._rotate()
            if time.time() - self._last_prune > 3600:
                self._prune()
            return event

    def _rotate(self):
        stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
        dst = os.path.join(self.dir, f'oee-{stamp}-{self.last_seq:09d}.jsonl')
        os.replace(self.active_path, dst)
        self._prune()

    def _prune(self):
        self._last_prune = time.time()
        rotated = [p for p in self._files() if p != self.active_path]
        cutoff = time.time() - MAX_AGE_DAYS * 86400
        for p in rotated:
            try:
                if os.path.getmtime(p) < cutoff:
                    os.remove(p)
            except OSError:
                pass
        rotated = [p for p in self._files() if p != self.active_path]
        # MAX_FILES counts the active file too.
        for p in rotated[:max(0, len(rotated) - (MAX_FILES - 1))]:
            try:
                os.remove(p)
            except OSError:
                pass

    def iter_events(self, after_seq: int = 0, since_ts: Optional[float] = None) -> Iterable[Dict[str, Any]]:
        for path in self._files():
            if since_ts is not None and path != self.active_path:
                try:
                    if os.path.getmtime(path) < since_ts:
                        continue   # whole file is older than since_ts
                except OSError:
                    continue
            for ev in self._read_lines(path):
                if int(ev.get('seq', 0)) <= after_seq:
                    continue
                if since_ts is not None and float(ev.get('ts', 0)) < since_ts:
                    continue
                yield ev


# ---------------------------------------------------------------------------
# Rollups (pure function of the event stream)
# ---------------------------------------------------------------------------

def _empty_day() -> Dict[str, Any]:
    return {
        'state_s': {s: 0.0 for s in MACHINE_STATES},
        'total': 0, 'good': 0, 'rejected': 0,
        'camera_rejects': 0, 'quarantine_pass': 0, 'quarantine_fail': 0, 'aborted': 0,
        'cycle_time_sum_s': 0.0, 'cycle_count': 0,
        'classes': {c: {'total': 0, 'good': 0, 'rejected': 0} for c in CLASSES},
    }


def _day_key(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime('%Y-%m-%d')


def _next_midnight(ts: float) -> float:
    d = datetime.fromtimestamp(ts).date() + timedelta(days=1)
    return datetime(d.year, d.month, d.day).timestamp()


class Rollups:
    def __init__(self):
        self.days: Dict[str, Dict[str, Any]] = {}
        self.last_seq = 0
        self.open_state: Optional[str] = None
        self.open_since: Optional[float] = None
        self.credited_until: Optional[float] = None
        self.detector: Dict[str, Any] = {}
        # in-memory only (rebuilt from the tail of the raw log at start-up)
        self.segments: deque = deque()   # (start, end, state)
        self.cubes: deque = deque()      # (ts, good, cycle_time_s)

    # -- persistence -------------------------------------------------------
    def to_json(self) -> Dict[str, Any]:
        return {'version': 1, 'last_seq': self.last_seq, 'open_state': self.open_state,
                'open_since': self.open_since, 'credited_until': self.credited_until,
                'detector': self.detector, 'days': self.days, 'saved_at': time.time()}

    @classmethod
    def from_json(cls, data: Dict[str, Any]) -> 'Rollups':
        r = cls()
        r.days = data.get('days') or {}
        for d in r.days.values():           # tolerate files from older layouts
            base = _empty_day()
            for k, v in base.items():
                d.setdefault(k, v)
            for c in CLASSES:
                d['classes'].setdefault(c, {'total': 0, 'good': 0, 'rejected': 0})
            for s in MACHINE_STATES:
                d['state_s'].setdefault(s, 0.0)
        r.last_seq = int(data.get('last_seq', 0))
        r.open_state = data.get('open_state')
        r.open_since = data.get('open_since')
        r.credited_until = data.get('credited_until')
        r.detector = data.get('detector') or {}
        return r

    # -- accounting --------------------------------------------------------
    def _day(self, ts: float) -> Dict[str, Any]:
        k = _day_key(ts)
        if k not in self.days:
            self.days[k] = _empty_day()
        return self.days[k]

    def _add_state_time(self, state: str, t0: float, t1: float):
        while t1 > t0:
            cut = min(t1, _next_midnight(t0))
            self._day(t0)['state_s'][state] += cut - t0
            t0 = cut

    def credit(self, now: float):
        """Credit the open state up to `now` (no-op if time went backwards)."""
        if self.open_state and self.credited_until is not None and now > self.credited_until:
            self._add_state_time(self.open_state, self.credited_until, now)
        if self.credited_until is None or now > self.credited_until:
            self.credited_until = now

    def _close_segment(self, end: float):
        if self.open_state and self.open_since is not None and end > self.open_since:
            self.segments.append((self.open_since, end, self.open_state))

    def apply(self, ev: Dict[str, Any]):
        seq = int(ev.get('seq', 0))
        if seq and seq <= self.last_seq:
            return
        ts = float(ev['ts'])
        etype = ev.get('type')
        if etype in ('service_start', 'clock_jump'):
            # Time between the last credit and now was not observed: don't credit it.
            self._close_segment(self.credited_until or ts)
            self.open_state = None
            self.open_since = None
            self.credited_until = ts
        else:
            self.credit(ts)
        if etype == 'state':
            self._close_segment(ts)
            self.open_state = ev['state']
            self.open_since = ts
            self.credited_until = max(self.credited_until or ts, ts)
        elif etype == 'cube':
            d = self._day(ts)
            cls = ev.get('class') or 'unknown'
            if cls not in d['classes']:
                cls = 'unknown'
            good = bool(ev.get('good'))
            d['total'] += 1
            d['good' if good else 'rejected'] += 1
            d['classes'][cls]['total'] += 1
            d['classes'][cls]['good' if good else 'rejected'] += 1
            if ev.get('reason') == 'camera_reject':
                d['camera_rejects'] += 1
            if ev.get('quarantine') == 'pass':
                d['quarantine_pass'] += 1
            elif ev.get('quarantine') == 'fail':
                d['quarantine_fail'] += 1
            ct = ev.get('cycle_time_s')
            if ct is not None and ct > 0:
                d['cycle_time_sum_s'] += float(ct)
                d['cycle_count'] += 1
            self.cubes.append((ts, good, ct))
        elif etype == 'cube_aborted':
            self._day(ts)['aborted'] += 1
        if seq:
            self.last_seq = seq
        self._trim(ts)

    def _trim(self, now: float):
        cutoff = now - RECENT_KEEP_S
        while self.segments and self.segments[0][1] < cutoff:
            self.segments.popleft()
        while self.cubes and self.cubes[0][0] < cutoff:
            self.cubes.popleft()


# ---------------------------------------------------------------------------
# Figures
# ---------------------------------------------------------------------------

def _ratio(n: float, d: float) -> Optional[float]:
    return (n / d) if d > 0 else None


def compute_figures(state_s: Dict[str, float], total: int, good: int,
                    cycle_sum: float = 0.0, cycle_count: int = 0) -> Dict[str, Any]:
    run = state_s.get('running', 0.0)
    scheduled = run + state_s.get('idle', 0.0) + state_s.get('fault', 0.0)
    a = _ratio(run, scheduled)
    p = _ratio(IDEAL_CYCLE_S * total, run)
    if p is not None:
        p = min(p, 1.0)
    q = _ratio(good, total)
    oee = a * p * q if None not in (a, p, q) else None
    return {
        'availability': a, 'performance': p, 'quality': q, 'oee': oee,
        'run_time_s': round(run, 1),
        'downtime_s': round(state_s.get('idle', 0.0) + state_s.get('fault', 0.0), 1),
        'scheduled_time_s': round(scheduled, 1),
        'avg_cycle_time_s': round(cycle_sum / cycle_count, 2) if cycle_count else None,
    }


# ---------------------------------------------------------------------------
# Detector: PLC samples -> events
# ---------------------------------------------------------------------------

class Detector:
    """Turns successive PLC cache samples into OEE events. Pure logic, no I/O:
    feed(sample, ts) returns the events produced by that sample."""

    def __init__(self, checkpoint: Optional[Dict[str, Any]] = None, now: Optional[float] = None):
        self.machine_state: Optional[str] = None
        self.candidate: Optional[str] = None
        self.candidate_since: Optional[float] = None
        self.plc_state: Optional[int] = None
        self.waiting_since: Optional[float] = None
        self.last_state3_ts: Optional[float] = None
        self.prev_reject_q = False
        self.prev_reject_db = False
        self.last_reject_ts: Optional[float] = None
        self.counters: Optional[Dict[str, int]] = None
        self.pending: Optional[Dict[str, Any]] = None   # cube in progress
        self.cycle_start: Optional[float] = None
        self.camera_class: Optional[str] = None
        self.last_inspection = 0
        if checkpoint and now is not None and now - float(checkpoint.get('ts', 0)) < CHECKPOINT_MAX_AGE_S:
            self.counters = checkpoint.get('counters')
            self.pending = checkpoint.get('pending')
            self.cycle_start = checkpoint.get('cycle_start')
            self.camera_class = checkpoint.get('camera_class')
            self.last_inspection = int(checkpoint.get('last_inspection') or 0)
            self.plc_state = checkpoint.get('plc_state')

    def checkpoint(self, ts: float) -> Dict[str, Any]:
        return {'ts': ts, 'counters': self.counters, 'pending': self.pending,
                'cycle_start': self.cycle_start, 'camera_class': self.camera_class,
                'last_inspection': self.last_inspection, 'plc_state': self.plc_state}

    # -- machine state ---------------------------------------------------
    def _classify(self, s: Dict[str, Any], ts: float) -> str:
        if not s.get('connected'):
            return 'offline'
        if s.get('system_active_fault') or not s.get('system_no_faults', True) \
                or not s.get('system_safety_ok', True):
            return 'fault'
        state = int(s.get('system_state') or 0)
        if state == 0 or not s.get('system_startup_completed'):
            return 'stopped'
        if state == BATCH_COMPLETE_STATE and s.get('pallet_full'):
            return 'idle'
        if state in WAITING_STATES and self.waiting_since is not None \
                and ts - self.waiting_since >= IDLE_AFTER_S:
            return 'idle'
        return 'running'

    def _machine_events(self, s, ts) -> List[Dict[str, Any]]:
        want = self._classify(s, ts)
        if self.machine_state is None:
            self.machine_state = want
            return [{'type': 'state', 'ts': ts, 'state': want, 'plc_state': s.get('system_state')}]
        if want == self.machine_state:
            self.candidate = None
            return []
        if want != self.candidate:
            self.candidate, self.candidate_since = want, ts
        # Offline is immediate (no data to debounce); others must hold STATE_DEBOUNCE_S.
        if want == 'offline' or ts - self.candidate_since >= STATE_DEBOUNCE_S:
            start = ts if want == 'offline' else self.candidate_since
            self.machine_state, self.candidate = want, None
            return [{'type': 'state', 'ts': start, 'state': want, 'plc_state': s.get('system_state')}]
        return []

    # -- cubes ----------------------------------------------------------
    def _cube(self, ts, cls, good, reason=None, quarantine=None, cycle_time=None):
        return {'type': 'cube', 'ts': ts, 'class': cls, 'good': good,
                'result': 'good' if good else 'rejected', 'reason': reason,
                'quarantine': quarantine,
                'cycle_time_s': round(cycle_time, 2) if cycle_time else None}

    def _finalize(self, ts, how: str, s) -> List[Dict[str, Any]]:
        p = self.pending
        self.pending = None
        if not p:
            return []
        ct = ts - p['cycle_start'] if p.get('cycle_start') else None
        if how == 'placed':
            return [self._cube(ts, p['class'], True, cycle_time=ct)]
        if how == 'quarantine':
            res = int(s.get('inspection_result') or 0) or self.last_inspection
            if res == 2:
                return [self._cube(ts, p['class'], False, 'quarantine_fail', 'fail', ct)]
            return [self._cube(ts, p['class'], True, None, 'pass' if res == 1 else 'unknown', ct)]
        return [{'type': 'cube_aborted', 'ts': ts, 'class': p['class'],
                 'plc_state': s.get('system_state')}]

    def _new_pending(self, ts, cls):
        self.pending = {'class': cls, 'cycle_start': self.cycle_start, 'classified_at': ts}

    def _cube_events(self, s, ts) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        state = int(s.get('system_state') or 0)
        prev = self.plc_state

        # 1. counter deltas -> class (State 8 one-shot increments)
        counts = {k: int(s.get(k) or 0) for k in CLASS_COUNTERS}
        if self.counters is None:
            self.counters = counts
        else:
            for key, cls in CLASS_COUNTERS.items():
                delta = counts[key] - int(self.counters.get(key, 0))
                if delta < 0:
                    continue               # PLC reset (FB10/OB100): re-baseline below
                for _ in range(delta):
                    if self.pending and self.pending.get('class_from') == 'counter':
                        out += self._finalize(ts, 'placed', s)   # missed a placement
                    if self.pending:
                        self.pending['class'] = cls
                    else:
                        self._new_pending(ts, cls)
                    self.pending['class_from'] = 'counter'
            self.counters = counts

        # 2. latch the camera class while the PLC waits on the camera
        if state == CAMERA_STATE:
            self.last_state3_ts = ts
            if s.get('yellow_cube_detected'):
                self.camera_class = 'yellow'
            elif s.get('purple_cube_detected'):
                self.camera_class = 'purple'
            elif s.get('metal_cube_detected'):
                self.camera_class = 'metal'
        if state == WAIT_FOR_INSPECTION_STATE:
            r = int(s.get('inspection_result') or 0)
            if r:
                self.last_inspection = r

        # 3. sequence transitions
        if prev is not None and state != prev:
            if prev == MATERIAL_STATE and state == INSPECT_OR_SORT_STATE and not self.pending:
                self._new_pending(ts, self.camera_class or 'unknown')
                self.pending['class_from'] = 'camera'
            # A passed cube is finalised at 16 -> 17, so its later 13 -> 14 finds no pending cube.
            if prev == DROP_IN_PALLET_STATE and state == CUBE_FINISHED_STATE:
                out += self._finalize(ts, 'placed', s)
            elif prev == WAIT_FOR_INSPECTION_STATE and state in INSPECTION_DONE_STATES:
                out += self._finalize(ts, 'quarantine', s)
            elif state == 0 and self.pending:
                out += self._finalize(ts, 'aborted', s)
            if state in WAITING_STATES and prev not in WAITING_STATES:
                self.cycle_start = ts
                self.camera_class = None
                self.last_inspection = 0
        if state in WAITING_STATES:
            if self.waiting_since is None or (prev is not None and prev not in WAITING_STATES):
                self.waiting_since = ts
            if prev is None and self.cycle_start is None:
                self.cycle_start = ts      # first sample after start-up is already waiting
        else:
            self.waiting_since = None
        self.plc_state = state

        # 4. camera rejects: rising edge of %Q0.6 or DB124 defect_detected near State 3
        q = bool(s.get('reject_output'))
        db = bool(s.get('defect_detected'))
        edge = (q and not self.prev_reject_q) or (db and not self.prev_reject_db)
        self.prev_reject_q, self.prev_reject_db = q, db
        near3 = self.last_state3_ts is not None and ts - self.last_state3_ts <= REJECT_STATE_GRACE_S
        if edge and near3 and (self.last_reject_ts is None or ts - self.last_reject_ts > REJECT_MERGE_S):
            self.last_reject_ts = ts
            out.append(self._cube(ts, 'unknown', False, 'camera_reject'))
        return out

    def feed(self, s: Dict[str, Any], ts: float) -> List[Dict[str, Any]]:
        events = self._machine_events(s, ts)
        if s.get('connected'):
            events += self._cube_events(s, ts)
        return events


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------

class OEELogger:
    def __init__(self, directory: str = OEE_DIR,
                 sample_fn: Optional[Callable[[], Dict[str, Any]]] = None):
        self.dir = directory
        os.makedirs(self.dir, exist_ok=True)
        self.store = EventStore(os.path.join(self.dir, 'events'))
        self.rollup_path = os.path.join(self.dir, 'rollups.json')
        self.sample_fn = sample_fn
        self.lock = threading.RLock()
        self.rollups = self._load_rollups()
        self.detector = Detector(self.rollups.detector, time.time())
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_save = 0.0
        self._last_heartbeat = 0.0
        self._dirty = False

    # -- start-up -------------------------------------------------------
    def _load_rollups(self) -> Rollups:
        r = None
        try:
            with open(self.rollup_path, 'r', encoding='utf-8') as f:
                r = Rollups.from_json(json.load(f))
        except FileNotFoundError:
            logger.info('OEE: no rollups.json, rebuilding from raw events')
        except Exception as e:
            logger.warning(f'OEE: rollups.json unreadable ({e}), rebuilding from raw events')
        if r is None or r.last_seq > self.store.last_seq:
            r = Rollups()     # rollups claim events we don't have: trust the log
        # Replay events the rollups don't include yet, then rebuild the in-memory history.
        for ev in self.store.iter_events(after_seq=r.last_seq):
            r.apply(ev)
        self._rebuild_recent(r)
        return r

    def _rebuild_recent(self, r: Rollups):
        now = time.time()
        tmp = Rollups()
        for ev in self.store.iter_events(since_ts=now - RECENT_KEEP_S - 86400):
            tmp.apply(ev)
        # segments/cubes from tmp, but keep r's open state (identical by construction)
        r.segments, r.cubes = tmp.segments, tmp.cubes

    def save(self):
        with self.lock:
            self.rollups.detector = self.detector.checkpoint(time.time())
            data = json.dumps(self.rollups.to_json(), separators=(',', ':'))
        tmp = self.rollup_path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.rollup_path)
        try:
            fd = os.open(self.dir, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except (OSError, AttributeError):
            pass   # Windows can't fsync a directory
        self._last_save = time.time()
        self._dirty = False

    # -- event intake -----------------------------------------------------
    def record(self, ev: Dict[str, Any]):
        ev = self.store.append(ev)
        with self.lock:
            self.rollups.apply(ev)
        self._dirty = True
        if ev['type'] in ('cube', 'cube_aborted'):
            self.save()

    def process_sample(self, sample: Dict[str, Any], ts: float):
        for ev in self.detector.feed(sample, ts):
            self.record(ev)

    def tick(self, now: float):
        if now - self._last_heartbeat >= HEARTBEAT_S:
            self._last_heartbeat = now
            self.record({'type': 'heartbeat', 'ts': now, 'state': self.detector.machine_state})
        with self.lock:
            self.rollups.credit(now)
        if now - self._last_save >= ROLLUP_SAVE_S:
            self.save()

    # -- thread -------------------------------------------------------------
    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, daemon=True, name='oee-logger')
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
        self.save()

    def _run(self):
        # Wait for a sane wall clock (the Pi has no RTC; time comes from the PLC via NTP).
        while not self._stop.is_set() and datetime.now().year < 2025:
            self._stop.wait(5)
        now = time.time()
        self.record({'type': 'service_start', 'ts': now})
        self._last_heartbeat = now
        last_wall, last_mono = now, time.monotonic()
        while not self._stop.is_set():
            try:
                wall, mono = time.time(), time.monotonic()
                if abs((wall - last_wall) - (mono - last_mono)) > 5.0:
                    self.record({'type': 'clock_jump', 'ts': wall, 'from': last_wall})
                    self.detector.machine_state = None   # re-announce the state
                last_wall, last_mono = wall, mono
                sample = self.sample_fn() if self.sample_fn else {'connected': False}
                self.process_sample(sample, wall)
                self.tick(wall)
            except Exception as e:
                logger.error(f'OEE logger loop error: {e}', exc_info=True)
            self._stop.wait(SAMPLE_PERIOD_S)

    # -- queries ------------------------------------------------------------
    def summary(self, period: str = 'today', include_days: bool = False) -> Dict[str, Any]:
        now = time.time()
        with self.lock:
            self.rollups.credit(now)
            today = _day_key(now)
            month = today[:7]
            if period == 'today':
                keys = [today] if today in self.rollups.days else []
            elif period == 'month':
                keys = sorted(k for k in self.rollups.days if k.startswith(month))
            elif period == 'all':
                keys = sorted(self.rollups.days)
            else:
                raise ValueError('period must be today, month or all')
            agg = _empty_day()
            for k in keys:
                d = self.rollups.days[k]
                for s in MACHINE_STATES:
                    agg['state_s'][s] += d['state_s'].get(s, 0.0)
                for f in ('total', 'good', 'rejected', 'camera_rejects', 'quarantine_pass',
                          'quarantine_fail', 'aborted', 'cycle_time_sum_s', 'cycle_count'):
                    agg[f] += d.get(f, 0)
                for c in CLASSES:
                    for f in ('total', 'good', 'rejected'):
                        agg['classes'][c][f] += d['classes'][c][f]
            per_min = sum(1 for ts, _, _ in self.rollups.cubes if now - ts <= 60)
            days = {k: self._day_out(self.rollups.days[k]) for k in keys} if include_days else None
            cur_state, since = self.rollups.open_state, self.rollups.open_since
        out = compute_figures(agg['state_s'], agg['total'], agg['good'],
                              agg['cycle_time_sum_s'], agg['cycle_count'])
        out.update({
            'period': period, 'generated_at': now,
            'from_day': keys[0] if keys else today, 'to_day': today,
            'ideal_cycle_s': IDEAL_CYCLE_S,
            'state_time_s': {s: round(v, 1) for s, v in agg['state_s'].items()},
            'total_cubes': agg['total'], 'good_cubes': agg['good'], 'rejected_cubes': agg['rejected'],
            'camera_rejects': agg['camera_rejects'],
            'quarantine_pass': agg['quarantine_pass'], 'quarantine_fail': agg['quarantine_fail'],
            'aborted_cubes': agg['aborted'],
            'cubes_per_minute': per_min,
            'material_mix': {c: agg['classes'][c]['total'] for c in CLASSES},
            'by_class': agg['classes'],
            'current_state': cur_state, 'current_state_since': since,
        })
        if days is not None:
            out['days'] = days
        return out

    @staticmethod
    def _day_out(d):
        f = compute_figures(d['state_s'], d['total'], d['good'], d['cycle_time_sum_s'], d['cycle_count'])
        f.update({'total_cubes': d['total'], 'good_cubes': d['good'], 'rejected_cubes': d['rejected'],
                  'state_time_s': {s: round(v, 1) for s, v in d['state_s'].items()},
                  'material_mix': {c: d['classes'][c]['total'] for c in CLASSES}})
        return f

    def trend(self, minutes: float = 5, points: int = 60, window_s: Optional[float] = None) -> Dict[str, Any]:
        minutes = max(1.0, min(float(minutes), 1440.0))
        points = max(2, min(int(points), 500))
        now = time.time()
        start = now - minutes * 60
        window = float(window_s) if window_s else min(minutes * 60, 300.0)
        with self.lock:
            segs = list(self.rollups.segments)
            if self.rollups.open_state and self.rollups.open_since is not None:
                segs.append((self.rollups.open_since, now, self.rollups.open_state))
            cubes = list(self.rollups.cubes)

        def figures_between(t0, t1):
            st = {s: 0.0 for s in MACHINE_STATES}
            for a, b, s in segs:
                lo, hi = max(a, t0), min(b, t1)
                if hi > lo:
                    st[s] += hi - lo
            tot = good = 0
            csum, ccount = 0.0, 0
            for ts, g, ct in cubes:
                if t0 < ts <= t1:
                    tot += 1
                    good += 1 if g else 0
                    if ct:
                        csum += ct
                        ccount += 1
            return compute_figures(st, tot, good, csum, ccount), tot

        step = (now - start) / (points - 1)
        series = []
        for i in range(points):
            t = start + i * step
            f, tot = figures_between(t - window, t)
            series.append({'t': round(t, 1), 'oee': f['oee'], 'availability': f['availability'],
                           'performance': f['performance'], 'quality': f['quality'], 'cubes': tot})
        timeline = [{'state': s, 'start': round(max(a, start), 1), 'end': round(min(b, now), 1)}
                    for a, b, s in segs if b > start]
        return {'minutes': minutes, 'window_s': window, 'from': start, 'to': now,
                'series': series, 'timeline': timeline}

    def events(self, since: Optional[float] = None, after_seq: int = 0, limit: int = 1000,
               types: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        out = []
        for ev in self.store.iter_events(after_seq=after_seq, since_ts=since):
            if types and ev.get('type') not in types:
                continue
            out.append(ev)
            if len(out) >= limit:
                break
        return out


# ---------------------------------------------------------------------------
# Wiring into the Flask app
# ---------------------------------------------------------------------------

_instance: Optional[OEELogger] = None


def make_sample_fn(worker) -> Callable[[], Dict[str, Any]]:
    """Reads the PLC worker's cache + raw I/O snapshot (copies under its lock; no snap7 calls)."""
    def sample():
        if worker is None:
            return {'connected': False}
        s = worker.get_cache_snapshot()
        fresh = time.time() - float(s.get('last_update') or 0) <= STALE_CACHE_S
        s['connected'] = bool(s.get('connected')) and fresh
        io = getattr(worker, 'io_cache', None) or {}
        s['reject_output'] = bool((io.get('outputs') or {}).get('Q0.6'))
        return s
    return sample


def start(worker, directory: str = OEE_DIR) -> OEELogger:
    global _instance
    if _instance is None:
        _instance = OEELogger(directory, make_sample_fn(worker))
        _instance.start()
        logger.info(f'OEE logger started ({directory})')
    return _instance


def get() -> Optional[OEELogger]:
    return _instance


def register_routes(app):
    from flask import jsonify, request

    def _need():
        if _instance is None:
            return None, (jsonify({'success': False, 'error': 'OEE logger not running'}), 503)
        return _instance, None

    @app.route('/api/oee/summary', methods=['GET'])
    def oee_summary():
        inst, err = _need()
        if err:
            return err
        period = request.args.get('period', 'today')
        try:
            data = inst.summary(period, include_days=request.args.get('days') in ('1', 'true'))
        except ValueError as e:
            return jsonify({'success': False, 'error': str(e)}), 400
        return jsonify(dict(data, success=True))

    @app.route('/api/oee/trend', methods=['GET'])
    def oee_trend():
        inst, err = _need()
        if err:
            return err
        try:
            minutes = float(request.args.get('minutes', 5))
            points = int(request.args.get('points', 60))
            window = request.args.get('window')
            window = float(window) if window else None
        except ValueError:
            return jsonify({'success': False, 'error': 'bad number'}), 400
        return jsonify(dict(inst.trend(minutes, points, window), success=True))

    @app.route('/api/oee/events', methods=['GET'])
    def oee_events():
        inst, err = _need()
        if err:
            return err
        since_raw = request.args.get('since')
        since = None
        if since_raw:
            try:
                since = float(since_raw)
            except ValueError:
                try:
                    since = datetime.fromisoformat(since_raw).timestamp()
                except ValueError:
                    return jsonify({'success': False, 'error': 'since must be epoch seconds or ISO time'}), 400
        try:
            after_seq = int(request.args.get('after_seq', 0))
            limit = max(1, min(int(request.args.get('limit', 1000)), 10000))
        except ValueError:
            return jsonify({'success': False, 'error': 'bad number'}), 400
        types = [t for t in (request.args.get('type') or '').split(',') if t] or None
        evs = inst.events(since, after_seq, limit, types)
        return jsonify({'success': True, 'count': len(evs), 'events': evs,
                        'last_seq': evs[-1]['seq'] if evs else after_seq})
