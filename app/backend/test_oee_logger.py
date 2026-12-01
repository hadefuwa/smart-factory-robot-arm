"""Unit tests for oee_logger (no PLC needed):  python -m unittest test_oee_logger -v"""

import json
import os
import shutil
import tempfile
import time
import unittest
from datetime import datetime

import oee_logger as oee


def base_sample(**kw):
    s = {'connected': True, 'system_state': 2, 'system_startup_completed': True,
         'system_safety_ok': True, 'system_no_faults': True, 'system_active_fault': False,
         'pallet_full': False, 'inspection_result': 0, 'reject_output': False,
         'defect_detected': False, 'steel_count': 0, 'aluminum_count': 0,
         'yellow_count': 0, 'white_count': 0}
    s.update(kw)
    return s


class Rig:
    """Drives an OEELogger with synthetic PLC samples at 0.1 s steps."""

    def __init__(self, log, t0):
        self.log, self.t, self.s = log, t0, base_sample()

    def run(self, seconds, **changes):
        self.s.update(changes)
        end = self.t + seconds
        while self.t < end:
            self.log.process_sample(dict(self.s), self.t)
            self.log.rollups.credit(self.t)
            self.t += 0.1

    def cube(self, counter, quarantine=None, reject_first=False):
        self.run(2, system_state=2)
        self.run(3, system_state=3)
        if reject_first:
            self.run(0.5, reject_output=True)
            self.run(1, reject_output=False)
        for st in (4, 5, 6, 7):
            self.run(1, system_state=st)
        self.s[counter] += 1
        self.run(1, system_state=8)
        # Sequence_V2 (FB21) numbering: 9 inspect/sort, 10 robot to pickup, 11 grip, then
        # 12 to pallet, 13 drop, 14 finished; or 15 to quarantine, 16 wait for inspection,
        # 17 pass (re-grip -> 12, 13, 14) / 18 fail (re-grip -> 20 hopper, 21 drop, 14).
        for st in (9, 10, 11):
            self.run(1, system_state=st)
        if quarantine:
            self.run(1, system_state=15)
            self.run(2, system_state=16, inspection_result=1 if quarantine == 'pass' else 2)
            if quarantine == 'pass':
                for st in (17, 12):
                    self.run(1, system_state=st)
                self.run(0.5, system_state=13)
            else:
                for st in (18, 20):
                    self.run(1, system_state=st)
                self.run(0.5, system_state=21)
            self.run(0.3, system_state=14)
            self.s['inspection_result'] = 0
        else:
            self.run(1, system_state=12)
            self.run(0.5, system_state=13)
            self.run(0.3, system_state=14)


class OEETest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.t0 = time.time() - 3600

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def new_log(self):
        return oee.OEELogger(self.dir)

    def test_cycles_counts_and_figures(self):
        log = self.new_log()
        log.record({'type': 'service_start', 'ts': self.t0})
        rig = Rig(log, self.t0)
        rig.cube('steel_count')
        rig.cube('yellow_count', reject_first=True)
        rig.cube('white_count', quarantine='fail')
        rig.cube('aluminum_count', quarantine='pass')
        s = log.summary('today')
        self.assertEqual(s['total_cubes'], 5)            # 4 placed/quarantined + 1 camera reject
        self.assertEqual(s['good_cubes'], 3)
        self.assertEqual(s['rejected_cubes'], 2)
        self.assertEqual(s['camera_rejects'], 1)
        self.assertEqual((s['quarantine_pass'], s['quarantine_fail']), (1, 1))
        self.assertEqual(s['material_mix']['steel'], 1)
        self.assertEqual(s['material_mix']['purple'], 1)
        self.assertEqual(s['material_mix']['unknown'], 1)
        self.assertAlmostEqual(s['quality'], 3 / 5)
        self.assertTrue(13 <= s['avg_cycle_time_s'] <= 18, s['avg_cycle_time_s'])
        self.assertEqual(s['availability'], 1.0)
        self.assertGreater(s['run_time_s'], 50)
        self.assertAlmostEqual(s['performance'], min(1.0, 50 / s['run_time_s']), places=3)

    def test_restart_keeps_totals_without_double_count(self):
        log = self.new_log()
        log.record({'type': 'service_start', 'ts': self.t0})
        rig = Rig(log, self.t0)
        rig.cube('steel_count')
        rig.cube('yellow_count')
        log.save()
        before = log.summary('all')
        # restart from the same directory
        log2 = self.new_log()
        after = log2.summary('all')
        self.assertEqual(after['total_cubes'], before['total_cubes'])
        self.assertAlmostEqual(after['run_time_s'], before['run_time_s'], delta=0.2)
        # rollups older than the log (crash after event write, before save) -> replayed, not lost
        rig2 = Rig(log2, rig.t + 5)
        rig2.s.update(rig.s)
        log2.record({'type': 'service_start', 'ts': rig2.t})
        rig2.cube('white_count')
        # no save(): the cube event itself saved; simulate stale rollups by removing nothing
        log3 = self.new_log()
        self.assertEqual(log3.summary('all')['total_cubes'], 3)

    def test_rebuild_from_raw_when_rollups_missing_or_corrupt(self):
        log = self.new_log()
        log.record({'type': 'service_start', 'ts': self.t0})
        rig = Rig(log, self.t0)
        rig.cube('steel_count')
        rig.cube('aluminum_count', quarantine='pass')
        log.save()
        want = log.summary('all')
        with open(os.path.join(self.dir, 'rollups.json'), 'w') as f:
            f.write('{"trunc')
        got = self.new_log().summary('all')
        self.assertEqual(got['total_cubes'], want['total_cubes'])
        os.remove(os.path.join(self.dir, 'rollups.json'))
        got = self.new_log().summary('all')
        self.assertEqual(got['good_cubes'], want['good_cubes'])
        # rebuild credits time up to the last event only (heartbeat granularity)
        self.assertLessEqual(got['run_time_s'], want['run_time_s'] + 0.1)

    def test_torn_last_line_is_skipped(self):
        log = self.new_log()
        log.record({'type': 'service_start', 'ts': self.t0})
        with open(log.store.active_path, 'a') as f:
            f.write('{"type":"cube","ts":')
        log2 = self.new_log()
        log2.record({'type': 'heartbeat', 'ts': self.t0 + 1})
        evs = log2.events()
        self.assertEqual([e['type'] for e in evs], ['service_start', 'heartbeat'])
        self.assertEqual(evs[-1]['seq'], 2)

    def test_states_fault_idle_stopped_offline(self):
        log = self.new_log()
        log.record({'type': 'service_start', 'ts': self.t0})
        rig = Rig(log, self.t0)
        rig.run(10, system_state=5)                        # running
        rig.run(20, system_state=5, system_safety_ok=False)  # e-stop -> fault
        rig.run(10, system_state=0, system_safety_ok=True)   # stopped
        rig.run(40, system_state=3)                          # 30 s running, then idle
        rig.run(10, connected=False)                         # offline
        st = log.summary('today')['state_time_s']
        self.assertAlmostEqual(st['fault'], 20, delta=0.5)
        self.assertAlmostEqual(st['stopped'], 10, delta=0.5)
        self.assertAlmostEqual(st['idle'], 10, delta=1.0)
        self.assertAlmostEqual(st['running'], 40, delta=2.0)
        self.assertGreaterEqual(st['offline'], 9.5)   # open state runs on to now
        tr = log.trend(minutes=60, points=10)
        self.assertEqual(len(tr['series']), 10)
        self.assertIn('fault', [x['state'] for x in tr['timeline']])

    def test_batch_complete_is_idle_and_pass_not_double_counted(self):
        log = self.new_log()
        log.record({'type': 'service_start', 'ts': self.t0})
        rig = Rig(log, self.t0)
        rig.cube('steel_count', quarantine='pass')    # 16 -> 17 counts it; the later 13 -> 14 must not
        rig.run(20, system_state=19, pallet_full=True)   # Sequence_V2 batch complete
        rig.run(5, system_state=0, pallet_full=False)    # close the idle segment (stopped)
        s = log.summary('today')
        self.assertEqual(s['total_cubes'], 1)
        self.assertEqual(s['quarantine_pass'], 1)
        self.assertAlmostEqual(s['state_time_s']['idle'], 20, delta=1.5)

    def test_service_gap_not_credited(self):
        log = self.new_log()
        log.record({'type': 'service_start', 'ts': self.t0})
        rig = Rig(log, self.t0)
        rig.run(10, system_state=5)
        log.save()
        log2 = self.new_log()
        log2.record({'type': 'service_start', 'ts': rig.t + 300})   # 5 min down
        log2.rollups.credit(rig.t + 310)
        st = log2.summary('all')['state_time_s']
        self.assertLess(sum(st.values()), 12)

    def test_midnight_split(self):
        r = oee.Rollups()
        d = datetime(2026, 11, 26, 23, 59, 0).timestamp()
        r.apply({'type': 'state', 'ts': d, 'state': 'running', 'seq': 1})
        r.apply({'type': 'heartbeat', 'ts': d + 120, 'seq': 2})
        self.assertAlmostEqual(r.days['2026-11-26']['state_s']['running'], 60, delta=0.01)
        self.assertAlmostEqual(r.days['2026-11-27']['state_s']['running'], 60, delta=0.01)

    def test_rotation_and_file_cap(self):
        old = (oee.ROTATE_BYTES, oee.MAX_FILES)
        oee.ROTATE_BYTES, oee.MAX_FILES = 2000, 5
        try:
            log = self.new_log()
            for i in range(200):
                log.record({'type': 'heartbeat', 'ts': self.t0 + i, 'pad': 'x' * 40})
            files = os.listdir(os.path.join(self.dir, 'events'))
            self.assertLessEqual(len(files), 5)
            seqs = [e['seq'] for e in log.events(limit=10000)]
            self.assertEqual(seqs, sorted(seqs))
            self.assertEqual(seqs[-1], 200)
        finally:
            oee.ROTATE_BYTES, oee.MAX_FILES = old


if __name__ == '__main__':
    unittest.main()
