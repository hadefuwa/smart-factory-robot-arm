"""
Replay the PLC sequence recorded in the sf2 events log through the OEE logger.

The events log (/home/pi/sf2/logs/events-YYYY-MM-DD.jsonl) holds every DB123
System.State change and every digital I/O change ('io' category). This script
turns those into PLC cache samples and feeds them to an OEELogger writing to a
separate directory, so the real /home/pi/sf2/oee data is never touched.

The events log does not record the cube counters or the inspection result, so
they are synthesised: each State 8 exit increments the next class counter
(steel, aluminium, yellow, purple in turn) and each quarantine alternates
pass / fail.

State numbers follow Sequence_V2 (see oee_logger). Logs recorded while the old
FB19 sequence ran (before the 2026-12 switch-over) will not replay correctly.

  python oee_replay.py --out /tmp/oee-replay /home/pi/sf2/logs/events-2026-11-26.jsonl
"""

import argparse
import json
import sys

import oee_logger

CLASS_KEYS = ['steel_count', 'aluminum_count', 'yellow_count', 'white_count']


def load_changes(paths):
    out = []
    for path in paths:
        with open(path, encoding='utf-8') as f:
            for line in f:
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if ev.get('category') != 'io':
                    continue
                out.append(ev)
    out.sort(key=lambda e: e['ts_epoch'])
    return out


def build_samples(changes, step=0.1):
    """Yield (ts, sample) at `step` intervals from the first to the last change."""
    if not changes:
        return
    s = {'connected': True, 'system_state': 0, 'system_startup_completed': True,
         'system_safety_ok': True, 'system_no_faults': True, 'system_active_fault': False,
         'pallet_full': False, 'inspection_result': 0, 'reject_output': False,
         'defect_detected': False}
    for k in CLASS_KEYS:
        s[k] = 0
    estop = {'I0.0': True, 'I0.1': True}
    n_class = n_quar = 0
    i, t, end = 0, changes[0]['ts_epoch'], changes[-1]['ts_epoch'] + 5
    while t <= end:
        while i < len(changes) and changes[i]['ts_epoch'] <= t:
            f = changes[i]['fields']
            if changes[i]['event'] == 'state_change':
                prev, new = f['previous'], f['state']
                if prev == 8:
                    s[CLASS_KEYS[n_class % 4]] += 1
                    n_class += 1
                if new == oee_logger.WAIT_FOR_INSPECTION_STATE:
                    n_quar += 1
                    s['inspection_result'] = 1 if n_quar % 2 else 2
                if new == 0:
                    s['inspection_result'] = 0
                s['system_state'] = new
            elif changes[i]['event'] == 'change':
                addr = f.get('address')
                if addr in estop:
                    estop[addr] = bool(f['value'])
                    s['system_safety_ok'] = estop['I0.0'] and estop['I0.1']
                elif addr == 'Q0.6':
                    s['reject_output'] = bool(f['value'])
            i += 1
        yield t, dict(s)
        t += step


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--out', required=True, help='OEE directory to write (never the live one)')
    ap.add_argument('logs', nargs='+')
    a = ap.parse_args(argv)
    if a.out.rstrip('/') == oee_logger.OEE_DIR.rstrip('/'):
        sys.exit('refusing to replay into the live OEE directory')
    changes = load_changes(a.logs)
    log = oee_logger.OEELogger(a.out)
    first = True
    for ts, sample in build_samples(changes):
        if first:
            log.record({'type': 'service_start', 'ts': ts})
            first = False
        log.process_sample(sample, ts)
        log.rollups.credit(ts)
    log.save()
    days = log.summary('all', include_days=True)['days']
    print(json.dumps(days, indent=1))


if __name__ == '__main__':
    main()
