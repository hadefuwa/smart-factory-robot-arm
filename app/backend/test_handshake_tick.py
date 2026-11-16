"""Tests for the cmd_id handshake hooks in app.plc_auto_backend_tick.

No PLC, arm or bridge needed: app.py is imported with the `websocket` package
stubbed (only when it is not installed), and the cache, config and arm movement
are faked. Run from app/backend:

    python -m unittest test_handshake_tick
"""

import sys
import unittest
from unittest import mock

try:
    import websocket  # noqa: F401  (real package present on the Pi)
except ModuleNotFoundError:
    _stub = mock.MagicMock()
    _stub.__path__ = []
    sys.modules['websocket'] = _stub

import app  # noqa: E402
import plc_handshake as hs  # noqa: E402

ORIG_ABORT_ARM_PATH = app._abort_arm_path      # the real function, kept for its own tests
CFG = {'robot_arm': {'plc_auto_move_enabled': True, 'plc_handshake_enabled': True}}
STATIONS = ('home', 'pickup', 'pallet', 'quarantine')


def make_cache(cmd_id=0, use_handshake=True, safety_ok=True):
    cache = {
        'connected': True, 'system_safety_ok': safety_ok, 'last_update': 1.0,
        'db125_target_x': 206, 'db125_target_y': 4, 'db125_target_z': 237,
        'db125_speed': 100,
        'db125_hs_available': True, 'db125_hs_use_handshake': use_handshake,
        'db125_hs_cmd_id': cmd_id,
    }
    for s in STATIONS:
        cache[f'db125_{s}_command'] = False
    return cache


class TickTests(unittest.TestCase):
    def setUp(self):
        app.plc_handshake_machine.disarm()
        app.plc_auto_backend_state.update({
            'last_sent_target_key': None, 'move_in_flight': False, 'last_sent_at': 0.0,
            'active_target_key': None, 'active_target_set_at': 0.0, 'consecutive_errors': 0,
            'error_backoff_until': 0.0, 'gated_reason': None, 'no_command_since': 0.0, 'route': None,
            'abort_path': False})
        app.robot_arm_bridge_state.update({
            'connected': True, 'ws': mock.MagicMock(),
            'last_status': {'joints': [{'joint': 1, 'available': True, 'angleDegrees': 0.0}],
                            'currentXYZ': {'x': 300.0, 'y': 300.0, 'z': 100.0}}})
        app.plc_manual_override_state['until'] = 0.0
        self.cache = make_cache()
        self.ik = mock.MagicMock(return_value={'type': 'moving'})
        self.torque_off = mock.MagicMock()
        self.events = []                                   # ordered record of ik calls and aborts
        self.ik.side_effect = lambda *a, **k: (self.events.append('move'), {'type': 'moving'})[1]
        self.abort = mock.MagicMock(side_effect=lambda reason: (
            self.events.append('abort'), app.plc_auto_backend_state.__setitem__('abort_path', False)))
        patches = [
            mock.patch.object(app, '_abort_arm_path', self.abort),
            mock.patch.object(app, 'get_plc_cache', side_effect=lambda: self.cache),
            mock.patch.object(app, 'load_config', side_effect=lambda: CFG),
            mock.patch.object(app, 'log_event'),
            mock.patch.object(app, 'queue_invalid_target'),
            mock.patch.object(app, '_ik_and_move_to_xyz', self.ik),
            mock.patch.object(app, '_send_safety_torque_off', self.torque_off),
            mock.patch.object(app, '_target_position_reached', return_value=False),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def tick(self, **cache_changes):
        self.cache.update(cache_changes)
        app.plc_auto_backend_tick()
        return app.plc_handshake_machine.snapshot()

    def first_look(self):
        """The Pi has seen cmd_id 0 once, so later commands are trusted."""
        return self.tick()

    def command(self, cmd_id, *stations):
        """The PLC issues a command: station bit(s) and cmd_id appear together."""
        for s in STATIONS:
            self.cache[f'db125_{s}_command'] = s in stations
        return self.tick(db125_hs_cmd_id=cmd_id)

    def put_arm_at_home(self):
        home = app._taught_point('home')
        app.robot_arm_bridge_state['last_status']['currentXYZ'] = {
            'x': home['x'], 'y': home['y'], 'z': home['z']}

    # ---- legacy mode is untouched ----
    def test_handshake_switch_off_never_acks(self):
        self.cache['db125_hs_use_handshake'] = False
        self.tick()
        snap = self.command(5, 'pickup')
        self.assertEqual(snap['ack_id'], 0)

    def test_config_kill_switch_forces_legacy(self):
        CFG['robot_arm']['plc_handshake_enabled'] = False
        self.addCleanup(CFG['robot_arm'].__setitem__, 'plc_handshake_enabled', True)
        self.tick()
        snap = self.command(5, 'pickup')
        self.assertEqual(snap['ack_id'], 0)

    # ---- handshake mode ----
    def test_new_command_acked_moving_and_a_move_is_sent(self):
        self.first_look()
        snap = self.command(1, 'pickup')
        self.assertEqual((snap['ack_id'], snap['move_state']), (1, hs.MOVE_MOVING))
        self.assertTrue(self.ik.called)
        self.assertEqual(snap['speed_used'], 100)

    def test_arm_already_there_is_done_without_moving(self):
        self.first_look()
        self.put_arm_at_home()
        snap = self.command(2, 'home')
        self.assertEqual((snap['ack_id'], snap['move_state']), (2, hs.MOVE_DONE))
        self.assertFalse(self.ik.called)

    def test_done_is_latched_and_a_held_bit_does_not_restart_it(self):
        self.first_look()
        self.put_arm_at_home()
        self.command(2, 'home')
        self.ik.reset_mock()
        for _ in range(3):
            snap = self.tick()
        self.assertEqual(snap['move_state'], hs.MOVE_DONE)
        self.assertFalse(self.ik.called)

    def test_cmd_zero_aborts_and_clears_the_route(self):
        self.first_look()
        self.command(1, 'pickup')
        self.assertIsNotNone(app.plc_auto_backend_state['route'])
        snap = self.command(0)          # all station bits off, cmd_id 0
        self.assertEqual(snap, {'ack_id': 0, 'move_state': hs.MOVE_IDLE,
                                'fail_reason': 0, 'speed_used': 0})
        self.assertIsNone(app.plc_auto_backend_state['route'])

    def test_manual_override_gives_an_acknowledged_not_enabled_failure(self):
        self.first_look()
        app.plc_manual_override_state['until'] = 1e12
        self.addCleanup(app.plc_manual_override_state.__setitem__, 'until', 0.0)
        snap = self.command(3, 'pickup')
        self.assertEqual((snap['ack_id'], snap['move_state'], snap['fail_reason']),
                         (3, hs.MOVE_FAILED, hs.FAIL_NOT_ENABLED))
        self.assertFalse(self.ik.called)

    def test_estop_mid_move_fails_with_safety_and_still_cuts_torque(self):
        self.first_look()
        self.command(4, 'pallet')
        self.assertEqual(app.plc_handshake_machine.state, hs.MOVE_MOVING)
        snap = self.tick(system_safety_ok=False)
        self.assertEqual((snap['move_state'], snap['fail_reason']), (hs.MOVE_FAILED, hs.FAIL_SAFETY))
        self.assertTrue(self.torque_off.called)       # the legacy safety behaviour is preserved

    def test_new_command_while_estopped_is_rejected_with_safety(self):
        self.first_look()
        self.cache['system_safety_ok'] = False
        snap = self.command(4, 'pallet')
        self.assertEqual((snap['move_state'], snap['fail_reason']), (hs.MOVE_FAILED, hs.FAIL_SAFETY))
        self.assertFalse(self.ik.called)

    def test_ik_failure_fails_with_invalid_target_and_is_not_retried(self):
        self.first_look()
        self.ik.side_effect = None
        self.ik.return_value = {'type': 'ikFailed'}
        snap = self.command(5, 'pickup')
        self.assertEqual((snap['move_state'], snap['fail_reason']),
                         (hs.MOVE_FAILED, hs.FAIL_INVALID_TARGET))
        self.ik.reset_mock()
        for _ in range(3):
            self.tick()
        self.assertFalse(self.ik.called)

    def test_bridge_exception_fails_with_bridge_error(self):
        self.first_look()
        self.ik.side_effect = RuntimeError('serial down')
        snap = self.command(6, 'pickup')
        self.assertEqual((snap['move_state'], snap['fail_reason']),
                         (hs.MOVE_FAILED, hs.FAIL_BRIDGE_ERROR))

    def test_stall_response_fails_with_stalled(self):
        self.first_look()
        self.ik.side_effect = None
        self.ik.return_value = {'type': 'stall'}
        snap = self.command(7, 'pickup')
        self.assertEqual(snap['fail_reason'], hs.FAIL_STALLED)

    def test_two_station_bits_rejected_as_invalid_target(self):
        self.first_look()
        snap = self.command(8, 'pickup', 'pallet')
        self.assertEqual((snap['move_state'], snap['fail_reason']),
                         (hs.MOVE_FAILED, hs.FAIL_INVALID_TARGET))
        self.assertFalse(self.ik.called)

    def test_stale_command_at_startup_is_ignored_and_never_moves(self):
        snap = self.command(9, 'pickup')      # very first thing the Pi sees
        self.assertEqual(snap['ack_id'], 0)
        self.assertFalse(self.ik.called)

    def test_blocker_codes(self):
        self.cache['system_safety_ok'] = False
        self.assertEqual(app._hs_blocker(self.cache), hs.FAIL_SAFETY)
        self.cache['system_safety_ok'] = True
        app.robot_arm_bridge_state['connected'] = False
        self.assertEqual(app._hs_blocker(self.cache), hs.FAIL_ARM_OFFLINE)
        app.robot_arm_bridge_state['connected'] = True
        app.robot_arm_bridge_state['last_status']['collision'] = {'joint': 2}
        self.assertEqual(app._hs_blocker(self.cache), hs.FAIL_COLLISION)
        with mock.patch.dict(app.collision_auto_restart_state, {'locked_out': True}):
            self.assertEqual(app._hs_blocker(self.cache), hs.FAIL_LOCKED_OUT)
        app.robot_arm_bridge_state['last_status'].pop('collision')
        self.assertEqual(app._hs_blocker(self.cache), hs.FAIL_NONE)

    def test_status_provider_follows_the_mode(self):
        self.first_look()
        self.command(1, 'pickup')
        self.assertEqual(app._plc_handshake_status()['ack_id'], 1)
        self.cache['db125_hs_use_handshake'] = False
        self.assertEqual(app._plc_handshake_status()['ack_id'], 0)

    # ---- abort: cmd_id 0 / failure must stop the path in flight, not just the route ----
    def test_clearing_the_bit_mid_move_aborts_the_path(self):
        self.first_look()
        self.command(1, 'pickup')
        self.assertFalse(self.abort.called)
        snap = self.command(0)
        self.assertEqual(snap['move_state'], hs.MOVE_IDLE)
        self.assertEqual(self.abort.call_count, 1)

    def test_idle_ticks_never_abort(self):
        for _ in range(5):
            self.tick()
        self.assertFalse(self.abort.called)

    def test_a_finished_move_is_not_aborted_when_the_bit_clears(self):
        self.first_look()
        self.put_arm_at_home()
        self.command(2, 'home')                       # DONE at once
        self.command(0)
        self.assertFalse(self.abort.called)

    def test_a_superseding_command_aborts_the_old_path_before_the_new_move(self):
        self.first_look()
        self.command(1, 'pickup')
        self.events.clear()
        self.command(2, 'pallet')
        self.assertEqual(self.events[:2], ['abort', 'move'])

    def test_a_failure_flags_an_abort_that_the_next_tick_sends(self):
        self.first_look()
        self.ik.side_effect = None
        self.ik.return_value = {'type': 'ikFailed'}
        self.command(5, 'pickup')
        self.assertTrue(app.plc_auto_backend_state['abort_path'])    # flagged (may be inside the lock)
        self.assertFalse(self.abort.called)
        self.tick()
        self.assertEqual(self.abort.call_count, 1)
        self.assertFalse(app.plc_auto_backend_state['abort_path'])

    def test_legacy_mode_never_aborts(self):
        self.cache['db125_hs_use_handshake'] = False
        self.cache['db125_pickup_command'] = True
        app.plc_auto_backend_tick()
        self.cache['db125_pickup_command'] = False
        app.plc_auto_backend_tick()
        self.assertFalse(self.abort.called)

    # ---- hold in place after an abort ----
    def bridge(self, joints=None, collision=None, move_reply=None):
        """A fake bridge: records every command; getStatus returns `joints`."""
        sent = []
        joints = joints if joints is not None else [
            {'joint': n, 'available': True, 'torqueEnabled': True, 'angleDegrees': 10.0 * n} for n in range(1, 7)]

        def fake(payload):
            sent.append(payload)
            cmd = payload['command']
            if cmd == 'getStatus':
                return {'type': 'status', 'joints': joints, 'collision': collision}
            if cmd == 'moveJoint' and move_reply:
                return move_reply(payload)
            return {'type': 'success'}
        return sent, fake

    def test_abort_stops_the_path_then_holds_every_joint_at_its_present_angle(self):
        sent, fake = self.bridge()
        with mock.patch.object(app, 'send_robot_arm_command', side_effect=fake):
            ORIG_ABORT_ARM_PATH('test')
        self.assertEqual([c['command'] for c in sent],
                         ['abortLinearPath', 'getStatus'] + ['moveJoint'] * 6)
        moves = [c for c in sent if c['command'] == 'moveJoint']
        self.assertEqual([(m['joint'], m['angle']) for m in moves], [(n, 10.0 * n) for n in range(1, 7)])
        self.assertTrue(all(m['speed'] == 300 for m in moves))
        self.assertFalse(self.torque_off.called)            # torque is never switched off

    def test_hold_skips_unavailable_and_torque_off_joints(self):
        joints = [{'joint': 1, 'available': True, 'torqueEnabled': True, 'angleDegrees': 5.0},
                  {'joint': 2, 'available': False, 'torqueEnabled': True, 'angleDegrees': 6.0},
                  {'joint': 3, 'available': True, 'torqueEnabled': False, 'angleDegrees': 7.0}]
        sent, fake = self.bridge(joints=joints)
        with mock.patch.object(app, 'send_robot_arm_command', side_effect=fake):
            ORIG_ABORT_ARM_PATH('test')
        self.assertEqual([c['joint'] for c in sent if c['command'] == 'moveJoint'], [1])

    def test_hold_writes_nothing_while_a_collision_latch_is_set(self):
        sent, fake = self.bridge(collision={'joint': 3, 'reason': 'overload'})
        with mock.patch.object(app, 'send_robot_arm_command', side_effect=fake):
            ORIG_ABORT_ARM_PATH('test')
        self.assertFalse(any(c['command'] == 'moveJoint' for c in sent))

    def test_hold_can_be_switched_off_in_config(self):
        CFG['robot_arm']['abort_hold_enabled'] = False
        self.addCleanup(CFG['robot_arm'].pop, 'abort_hold_enabled', None)
        sent, fake = self.bridge()
        with mock.patch.object(app, 'send_robot_arm_command', side_effect=fake):
            ORIG_ABORT_ARM_PATH('test')
        self.assertEqual([c['command'] for c in sent], ['abortLinearPath'])

    def test_hold_speed_comes_from_config_and_is_limited(self):
        CFG['robot_arm']['abort_hold_speed_steps_per_sec'] = 99999
        self.addCleanup(CFG['robot_arm'].pop, 'abort_hold_speed_steps_per_sec', None)
        sent, fake = self.bridge()
        with mock.patch.object(app, 'send_robot_arm_command', side_effect=fake):
            ORIG_ABORT_ARM_PATH('test')
        self.assertTrue(all(c['speed'] == 1500 for c in sent if c['command'] == 'moveJoint'))

    def test_one_joint_failing_does_not_stop_the_others(self):
        def reply(p):
            return {'type': 'error', 'message': 'x'} if p['joint'] == 2 else {'type': 'success'}
        sent, fake = self.bridge(move_reply=reply)
        with mock.patch.object(app, 'send_robot_arm_command', side_effect=fake):
            ORIG_ABORT_ARM_PATH('test')
        self.assertEqual(len([c for c in sent if c['command'] == 'moveJoint']), 6)

    def test_a_failed_status_read_is_swallowed_after_the_abort_was_sent(self):
        sent = []

        def fake(payload):
            sent.append(payload['command'])
            if payload['command'] == 'getStatus':
                raise RuntimeError('lost')
            return {'type': 'success'}
        with mock.patch.object(app, 'send_robot_arm_command', side_effect=fake):
            ORIG_ABORT_ARM_PATH('test')                     # must not raise into the control loop
        self.assertEqual(sent, ['abortLinearPath', 'getStatus'])

    def test_abort_with_the_bridge_down_does_not_raise(self):
        app.robot_arm_bridge_state['connected'] = False
        with mock.patch.object(app, 'send_robot_arm_command') as send:
            ORIG_ABORT_ARM_PATH('test')
        self.assertFalse(send.called)

    def test_abort_swallows_a_bridge_error(self):
        with mock.patch.object(app, 'send_robot_arm_command', side_effect=RuntimeError('lost')):
            ORIG_ABORT_ARM_PATH('test')              # must not raise into the control loop

    # ---- startup: the cache defaults must never cut torque or move the arm (2026-11-16) ----
    def test_startup_cache_defaults_do_not_cut_torque(self):
        # worker has marked the PLC connected but has not completed a read yet:
        # safety_ok is still its default False and last_update is 0
        self.cache.update({'last_update': 0.0, 'system_safety_ok': False})
        for _ in range(5):
            app.plc_auto_backend_tick()
        self.assertFalse(self.torque_off.called)
        self.assertFalse(self.ik.called)

    def test_a_real_estop_after_the_first_read_still_cuts_torque(self):
        self.cache.update({'last_update': 5.0, 'system_safety_ok': False})
        app.plc_auto_backend_tick()
        self.assertTrue(self.torque_off.called)

    def test_cache_ready_only_after_a_completed_read(self):
        self.assertFalse(app._plc_cache_ready({'last_update': 0.0}))
        self.assertFalse(app._plc_cache_ready({}))
        self.assertFalse(app._plc_cache_ready(None))
        self.assertTrue(app._plc_cache_ready({'last_update': 123.4}))

    # ---- startup: a stale target in DB125 must never move the arm (2026-11-16 bug) ----
    def test_no_station_bit_after_startup_never_moves_even_inside_the_grace_window(self):
        self.cache['db125_hs_use_handshake'] = False        # legacy mode, as in production today
        for _ in range(5):                                  # several ticks, all inside the 1 s grace
            app.plc_auto_backend_tick()
        self.assertFalse(self.ik.called)
        self.assertEqual(app._auto_move_gate_reason(self.cache), 'no_command')

    def test_a_held_station_bit_still_moves_in_legacy_mode(self):
        self.cache['db125_hs_use_handshake'] = False
        self.cache['db125_pickup_command'] = True
        app.plc_auto_backend_tick()
        self.assertTrue(self.ik.called)

    def test_grace_still_protects_a_move_in_flight_from_a_momentary_gap(self):
        self.cache['db125_hs_use_handshake'] = False
        self.cache['db125_pickup_command'] = True
        app.plc_auto_backend_tick()                          # move sent, route + last target now set
        self.assertIsNotNone(app.plc_auto_backend_state['route'])
        self.cache['db125_pickup_command'] = False           # PLC clears one bit before setting the next
        self.assertIsNone(app._auto_move_gate_reason(self.cache))          # within grace: stay active
        app.plc_auto_backend_state['no_command_since'] -= 5.0              # grace over
        self.assertEqual(app._auto_move_gate_reason(self.cache), 'no_command')

    def test_response_reason_mapping(self):
        self.assertEqual(app._hs_reason_for_response('ikFailed'), hs.FAIL_INVALID_TARGET)
        self.assertEqual(app._hs_reason_for_response('stall'), hs.FAIL_STALLED)
        self.assertEqual(app._hs_reason_for_response('collisionDetected'), hs.FAIL_COLLISION)
        self.assertEqual(app._hs_reason_for_response('error'), hs.FAIL_BRIDGE_ERROR)


if __name__ == '__main__':
    unittest.main()
