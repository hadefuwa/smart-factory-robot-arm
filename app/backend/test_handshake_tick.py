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
        app.plc_auto_backend_state['hs_latched'] = None
        # The older tests cover the original behaviour (clearing the bit aborts); the
        # run-to-completion tests call self.rtc() to switch the flag on.
        CFG['robot_arm']['handshake_run_to_completion'] = False
        self.addCleanup(CFG['robot_arm'].pop, 'handshake_run_to_completion', None)
        self.cache = make_cache()
        self.ik = mock.MagicMock(return_value={'type': 'moving'})
        self.torque_off = mock.MagicMock()
        self.events = []                                   # ordered record of ik calls and aborts
        self.ik.side_effect = lambda *a, **k: (self.events.append('move'), {'type': 'moving'})[1]
        self.abort = mock.MagicMock(side_effect=lambda reason: (
            self.events.append('abort'), app.plc_auto_backend_state.__setitem__('abort_path', False)))
        self.qit = mock.MagicMock()                        # queue_invalid_target
        app.plc_auto_backend_state['bridge_busy_since'] = 0.0
        patches = [
            mock.patch.object(app, '_abort_arm_path', self.abort),
            mock.patch.object(app, 'get_plc_cache', side_effect=lambda: self.cache),
            mock.patch.object(app, 'load_config', side_effect=lambda: CFG),
            mock.patch.object(app, 'log_event'),
            mock.patch.object(app, 'queue_invalid_target', self.qit),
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

    def xyz_home(self):
        """Use the XYZ route for Home (the joint-zero Home switched off), for tests of that route."""
        CFG['robot_arm']['handshake_home_joint_zero'] = False
        self.addCleanup(CFG['robot_arm'].pop, 'handshake_home_joint_zero', None)

    def test_arm_already_there_is_done_without_moving(self):
        self.xyz_home()
        self.first_look()
        self.put_arm_at_home()
        snap = self.command(2, 'home')
        self.assertEqual((snap['ack_id'], snap['move_state']), (2, hs.MOVE_DONE))
        self.assertFalse(self.ik.called)

    def test_done_is_latched_and_a_held_bit_does_not_restart_it(self):
        self.xyz_home()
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

    # ---- plain XYZ move: Execute_Move with no station bit goes straight to the PLC's XYZ ----
    def xyz_command(self, cmd_id, x=150, y=40, z=200):
        for s in STATIONS:
            self.cache[f'db125_{s}_command'] = False
        self.cache.update(db125_execute_move=True, db125_target_x=x, db125_target_y=y, db125_target_z=z)
        return self.tick(db125_hs_cmd_id=cmd_id)

    def test_xyz_command_goes_straight_to_the_plc_xyz_with_no_route(self):
        self.first_look()
        snap = self.xyz_command(1)
        self.assertEqual((snap['ack_id'], snap['move_state']), (1, hs.MOVE_MOVING))
        self.assertEqual(app.plc_auto_backend_state['route']['waypoints'], [(150.0, 40.0, 200.0)])
        self.assertEqual(tuple(self.ik.call_args[0][:3]), (150.0, 40.0, 200.0))

    def test_xyz_move_turns_the_toolhead_to_the_plc_rotation(self):
        self.first_look()
        self.cache['db125_hs_tool_rotation'] = 55
        self.xyz_command(1)
        self.assertEqual(self.ik.call_args.kwargs.get('end_j6'), 55.0)

    def test_xyz_move_rotation_is_limited_and_missing_means_no_rotation(self):
        self.first_look()
        self.cache['db125_hs_tool_rotation'] = 400
        self.xyz_command(1)
        self.assertEqual(self.ik.call_args.kwargs.get('end_j6'), app.HS_TOOL_ROTATION_LIMIT_DEG)
        app.plc_handshake_machine.disarm()
        app.plc_auto_backend_state['route'] = None
        self.cache.pop('db125_hs_tool_rotation')
        self.first_look()
        self.xyz_command(3, 160, 40, 200)
        self.assertIsNone(self.ik.call_args.kwargs.get('end_j6'))

    def test_a_station_move_does_not_pass_a_rotation(self):
        self.first_look()
        self.cache['db125_hs_tool_rotation'] = 55
        self.command(1, 'pickup')
        self.assertIsNone(self.ik.call_args.kwargs.get('end_j6'))

    # ---- PLC routing / XYZ-only: the Pi refuses station commands and only executes XYZ (and Home) ----
    def test_xyz_only_refuses_a_station_command(self):
        self.first_look()
        self.cache['db125_hs_plc_routing'] = True
        snap = self.command(1, 'pickup')
        self.assertEqual((snap['move_state'], snap['fail_reason']), (hs.MOVE_FAILED, hs.FAIL_INVALID_TARGET))
        self.assertFalse(self.ik.called)

    def test_xyz_only_refuses_pallet_and_quarantine_too(self):
        self.first_look()
        self.cache['db125_hs_plc_routing'] = True
        for n, station in ((1, 'pallet'), (2, 'quarantine')):
            snap = self.command(n, station)
            self.assertEqual(snap['fail_reason'], hs.FAIL_INVALID_TARGET)
        self.assertFalse(self.ik.called)

    def test_xyz_only_still_executes_xyz_moves(self):
        self.first_look()
        self.cache['db125_hs_plc_routing'] = True
        snap = self.xyz_command(1)
        self.assertEqual((snap['ack_id'], snap['move_state']), (1, hs.MOVE_MOVING))
        self.assertEqual(tuple(self.ik.call_args[0][:3]), (150.0, 40.0, 200.0))

    def test_xyz_only_still_runs_the_joint_zero_home(self):
        self.cache['db125_hs_plc_routing'] = True
        sent = self.start_joint_home()
        self.assertEqual(app.plc_handshake_machine.state, hs.MOVE_MOVING)
        self.assertTrue(any(c['command'] == 'moveJoint' for c in sent))

    def test_config_flag_forces_xyz_only(self):
        CFG['robot_arm']['handshake_xyz_only'] = True
        self.addCleanup(CFG['robot_arm'].pop, 'handshake_xyz_only', None)
        self.first_look()
        snap = self.command(1, 'pickup')
        self.assertEqual(snap['fail_reason'], hs.FAIL_INVALID_TARGET)

    def test_stations_still_work_when_the_plc_does_not_say_routing(self):
        self.first_look()
        snap = self.command(1, 'pickup')
        self.assertEqual((snap['move_state'], snap['fail_reason']), (hs.MOVE_MOVING, 0))

    # ---- one odd read (new job number, no command visible) must not reject a move ----
    def test_a_one_read_dip_in_execute_move_does_not_reject_the_move(self):
        clock = [100.0]
        with mock.patch.object(app, '_hs_now', lambda: clock[0]):
            self.first_look()
            for s_ in STATIONS:
                self.cache[f'db125_{s_}_command'] = False
            self.cache.update(db125_execute_move=False, db125_target_x=150, db125_target_y=40, db125_target_z=200)
            snap = self.tick(db125_hs_cmd_id=7)                  # the odd read: new id, nothing visible
            self.assertEqual((snap['ack_id'], snap['move_state']), (0, hs.MOVE_IDLE))
            clock[0] += 0.1
            self.cache['db125_execute_move'] = True               # the next read shows the real command
            snap = self.tick(db125_hs_cmd_id=7)
            self.assertEqual((snap['ack_id'], snap['move_state']), (7, hs.MOVE_MOVING))
            self.assertEqual(app.plc_auto_backend_state['route']['waypoints'], [(150.0, 40.0, 200.0)])

    def test_a_new_job_number_that_stays_empty_is_rejected_after_the_grace(self):
        clock = [100.0]
        with mock.patch.object(app, '_hs_now', lambda: clock[0]):
            self.first_look()
            for s_ in STATIONS:
                self.cache[f'db125_{s_}_command'] = False
            self.cache['db125_execute_move'] = False
            self.tick(db125_hs_cmd_id=7)
            clock[0] += 0.3
            snap = self.tick(db125_hs_cmd_id=7)
            self.assertEqual(snap['move_state'], hs.MOVE_IDLE)     # still waiting
            clock[0] += 0.5
            snap = self.tick(db125_hs_cmd_id=7)
            self.assertEqual((snap['move_state'], snap['fail_reason']), (hs.MOVE_FAILED, hs.FAIL_INVALID_TARGET))

    def test_the_odd_read_does_not_cancel_a_move_in_progress(self):
        clock = [100.0]
        with mock.patch.object(app, '_hs_now', lambda: clock[0]):
            self.first_look()
            self.command(1, 'pickup')
            self.abort.reset_mock()
            self.cache['db125_pickup_command'] = False
            self.tick(db125_hs_cmd_id=2)                           # odd empty read with a new id
            self.assertFalse(self.abort.called)
            self.assertEqual(app.plc_handshake_machine.snapshot()['ack_id'], 1)

    def test_xyz_command_to_the_origin_is_rejected_as_invalid_target(self):
        self.first_look()
        snap = self.xyz_command(1, 0, 0, 0)
        self.assertEqual((snap['move_state'], snap['fail_reason']), (hs.MOVE_FAILED, hs.FAIL_INVALID_TARGET))
        self.assertFalse(self.ik.called)

    def test_a_station_bit_wins_over_execute_move(self):
        self.first_look()
        self.cache['db125_execute_move'] = True
        self.command(1, 'pickup')
        t = app._taught_point('pickup')
        self.assertEqual(app.plc_auto_backend_state['route']['waypoints'][-1], (t['x'], t['y'], t['z']))

    def test_xyz_move_finishes_even_if_execute_move_drops(self):
        self.rtc()
        self.first_look()
        self.xyz_command(1)
        self.cache['db125_execute_move'] = False
        self.cache.update(db125_target_x=0, db125_target_y=0, db125_target_z=0)
        snap = self.tick(db125_hs_cmd_id=0)
        self.assertEqual((snap['ack_id'], snap['move_state']), (1, hs.MOVE_MOVING))
        self.assertEqual(app.plc_auto_backend_state['route']['waypoints'], [(150.0, 40.0, 200.0)])

    def test_execute_move_alone_is_ignored_in_legacy_mode(self):
        self.cache['db125_hs_use_handshake'] = False
        self.cache.update(db125_execute_move=True, db125_target_x=150, db125_target_y=40, db125_target_z=200)
        app.plc_auto_backend_tick()
        self.assertFalse(self.ik.called)

    def test_two_xyz_moves_in_a_row_each_get_their_own_job_number(self):
        self.first_look()
        self.xyz_command(1)
        app.plc_handshake_machine.complete()
        self.cache['db125_execute_move'] = False
        self.tick(db125_hs_cmd_id=0)                        # PLC clears the command between moves
        snap = self.xyz_command(2, 90, -137, 88)
        self.assertEqual((snap['ack_id'], snap['move_state']), (2, hs.MOVE_MOVING))
        self.assertEqual(app.plc_auto_backend_state['route']['waypoints'], [(90.0, -137.0, 88.0)])

    # ---- bridge busy / invalid target (2026-11-25, Fault 13 raised by a busy bridge) ----
    BUSY = {'type': 'error', 'message': 'A linear path is already running. Abort it first.'}

    def test_a_busy_bridge_is_retried_not_failed_and_not_an_invalid_target(self):
        self.first_look()
        self.ik.side_effect = None
        self.ik.return_value = dict(self.BUSY)
        snap = self.command(6, 'pickup')
        self.assertEqual((snap['ack_id'], snap['move_state']), (6, hs.MOVE_MOVING))
        self.assertFalse(any(c.args and c.args[0] for c in self.qit.call_args_list))   # never TRUE
        self.assertEqual(app.plc_auto_backend_state['consecutive_errors'], 0)
        # a moment later the bridge is free: the same leg is sent again and the move goes on
        self.ik.return_value = {'type': 'linearPathStarted'}
        app.plc_auto_backend_state['error_backoff_until'] = 0.0
        calls = self.ik.call_count
        snap = self.tick()
        self.assertEqual(snap['move_state'], hs.MOVE_MOVING)
        self.assertEqual(self.ik.call_count, calls + 1)

    def test_a_bridge_that_stays_busy_eventually_fails(self):
        self.first_look()
        self.ik.side_effect = None
        self.ik.return_value = dict(self.BUSY)
        self.command(6, 'pickup')
        app.plc_auto_backend_state['bridge_busy_since'] -= app.BRIDGE_BUSY_GIVE_UP_S + 1
        app.plc_auto_backend_state['error_backoff_until'] = 0.0
        snap = self.tick()
        self.assertEqual((snap['move_state'], snap['fail_reason']), (hs.MOVE_FAILED, hs.FAIL_BRIDGE_ERROR))

    def test_other_bridge_errors_fail_but_do_not_raise_invalid_target_in_handshake_mode(self):
        self.first_look()
        self.ik.side_effect = None
        self.ik.return_value = {'type': 'error', 'message': 'serial port closed'}
        snap = self.command(6, 'pickup')
        self.assertEqual((snap['move_state'], snap['fail_reason']), (hs.MOVE_FAILED, hs.FAIL_BRIDGE_ERROR))
        self.assertFalse(any(c.args and c.args[0] for c in self.qit.call_args_list))

    def test_a_real_ik_failure_still_raises_invalid_target(self):
        self.first_look()
        self.ik.side_effect = None
        self.ik.return_value = {'type': 'ikFailed'}
        self.command(6, 'pickup')
        self.qit.assert_any_call(True)

    def test_legacy_mode_keeps_raising_invalid_target_for_a_bridge_error(self):
        self.cache['db125_hs_use_handshake'] = False
        self.cache['db125_pickup_command'] = True
        self.ik.side_effect = None
        self.ik.return_value = {'type': 'error', 'message': 'serial port closed'}
        app.plc_auto_backend_tick()
        self.qit.assert_any_call(True)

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
        self.xyz_home()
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

    # ---- Home = every joint to 0 deg (a joint-space move, no XYZ) ----
    def joints_at(self, angles, moving=False):
        app.robot_arm_bridge_state['last_status'] = {
            'joints': [{'joint': n, 'available': True, 'torqueEnabled': True, 'angleDegrees': a, 'isMoving': moving}
                       for n, a in enumerate(angles, 1)],
            'currentXYZ': {'x': 300.0, 'y': 300.0, 'z': 100.0}}

    def start_joint_home(self, sent=None, reply=None):
        """first look, then a Home command with the bridge faked; returns the list of bridge commands."""
        sent = [] if sent is None else sent

        def fake(payload):
            sent.append(payload)
            return reply(payload) if reply else {'type': 'success'}
        p1 = mock.patch.object(app, 'send_robot_arm_command', side_effect=fake)
        p2 = mock.patch.object(app, '_refresh_bridge_status', return_value=True)
        p1.start(); p2.start()
        self.addCleanup(p1.stop); self.addCleanup(p2.stop)
        self.first_look()
        self.command(1, 'home')
        return sent

    def poll_joint_home(self):
        app.plc_auto_backend_state['joint_home']['last_poll'] = 0.0      # make the next tick poll
        app.plc_auto_backend_tick()
        return app.plc_handshake_machine.snapshot()

    def test_home_command_sends_every_joint_to_zero_and_no_xyz_move(self):
        sent = self.start_joint_home()
        moves = [c for c in sent if c['command'] == 'moveJoint']
        self.assertEqual([(m['joint'], m['angle'], m['speed']) for m in moves],
                         [(n, 0.0, app.HOME_JOINT_SPEED_STEPS_PER_SEC) for n in range(1, 7)])
        self.assertEqual(app.plc_handshake_machine.state, hs.MOVE_MOVING)
        self.assertFalse(self.ik.called)

    def test_home_is_done_when_every_joint_is_within_tolerance(self):
        self.start_joint_home()
        self.joints_at([1.0, -2.0, 0.5, 0.0, 2.9, -1.0], moving=True)
        snap = self.poll_joint_home()
        self.assertEqual(snap['move_state'], hs.MOVE_DONE)
        self.assertFalse(self.ik.called)

    def test_home_is_not_done_while_one_joint_is_still_far(self):
        self.start_joint_home()
        self.joints_at([0.0, 0.0, 0.0, 0.0, 0.0, 40.0], moving=True)
        self.assertEqual(self.poll_joint_home()['move_state'], hs.MOVE_MOVING)

    def test_home_can_leave_j6_alone_by_config(self):
        CFG['robot_arm']['handshake_home_include_j6'] = False
        self.addCleanup(CFG['robot_arm'].pop, 'handshake_home_include_j6', None)
        sent = self.start_joint_home()
        self.assertEqual([c['joint'] for c in sent if c['command'] == 'moveJoint'], [1, 2, 3, 4, 5])
        self.joints_at([0.0, 0.0, 0.0, 0.0, 0.0, 40.0], moving=True)
        self.assertEqual(self.poll_joint_home()['move_state'], hs.MOVE_DONE)

    def test_home_that_stops_short_fails_as_stalled(self):
        self.start_joint_home()
        self.joints_at([0.0, 0.0, 10.0, 0.0, 0.0, 0.0], moving=False)
        app.plc_auto_backend_state['joint_home']['t0'] -= 5.0                # past the 1.5 s settle time
        snaps = [self.poll_joint_home() for _ in range(3)]
        self.assertEqual((snaps[-1]['move_state'], snaps[-1]['fail_reason']), (hs.MOVE_FAILED, hs.FAIL_STALLED))
        self.assertEqual(snaps[0]['move_state'], hs.MOVE_MOVING)             # needed 3 idle polls in a row

    def test_home_that_takes_too_long_fails_as_timeout(self):
        self.start_joint_home()
        self.joints_at([0.0, 0.0, 30.0, 0.0, 0.0, 0.0], moving=True)
        app.plc_auto_backend_state['joint_home']['t0'] -= app.HOME_JOINT_TIMEOUT_S + 1
        snap = self.poll_joint_home()
        self.assertEqual((snap['move_state'], snap['fail_reason']), (hs.MOVE_FAILED, hs.FAIL_TIMEOUT))

    def test_home_refused_by_the_bridge_fails_with_bridge_error(self):
        sent = self.start_joint_home(reply=lambda p: {'type': 'error', 'message': 'no'} if p['joint'] == 2 else {'type': 'success'})
        snap = app.plc_handshake_machine.snapshot()
        self.assertEqual((snap['move_state'], snap['fail_reason']), (hs.MOVE_FAILED, hs.FAIL_BRIDGE_ERROR))

    def test_clearing_the_home_bit_mid_move_aborts_and_goes_idle(self):
        self.start_joint_home()
        snap = self.command(0)
        self.assertEqual(snap['move_state'], hs.MOVE_IDLE)
        self.assertEqual(self.abort.call_count, 1)
        self.assertIsNone(app.plc_auto_backend_state['joint_home'])

    def test_a_second_home_command_starts_a_fresh_joint_move(self):
        sent = self.start_joint_home()
        self.command(0)
        sent.clear()
        self.command(2, 'home')
        self.assertEqual(len([c for c in sent if c['command'] == 'moveJoint']), 6)

    def test_joint_zero_home_can_be_switched_off_for_the_xyz_route(self):
        self.xyz_home()
        self.first_look()
        with mock.patch.object(app, 'send_robot_arm_command') as send:
            self.command(1, 'home')
        self.assertFalse(send.called)                      # no joint moves
        self.assertTrue(self.ik.called)                    # the XYZ route ran instead

    # ---- other stations use the Pi's taught positions, not the PLC's XYZ ----
    def test_taught_final_for_each_station(self):
        taught = app._taught_point
        for station, name in (('pickup', 'pickup'), ('quarantine', 'inspection'), ('home', 'home')):
            cache = make_cache()
            cache[f'db125_{station}_command'] = True
            self.assertEqual(app._hs_taught_final(cache),
                             (taught(name)['x'], taught(name)['y'], taught(name)['z']))

    def test_pallet_cell_offset_is_added_to_the_taught_pallet_point(self):
        cache = make_cache()
        cache.update({'db125_pallet_command': True, 'pallet_home_x': 200, 'pallet_home_y': 20, 'pallet_home_z': 100,
                      'db125_target_x': 240, 'db125_target_y': 60, 'db125_target_z': 100})    # 3rd column, 3rd row
        t = app._taught_point('pallet')
        self.assertEqual(app._hs_taught_final(cache), (t['x'] + 40, t['y'] + 40, t['z'] + 0))

    def test_first_pallet_cell_is_exactly_the_taught_point(self):
        cache = make_cache()
        cache.update({'db125_pallet_command': True, 'pallet_home_x': 200, 'pallet_home_y': 20, 'pallet_home_z': 100,
                      'db125_target_x': 200, 'db125_target_y': 20, 'db125_target_z': 100})
        t = app._taught_point('pallet')
        self.assertEqual(app._hs_taught_final(cache), (t['x'], t['y'], t['z']))

    def test_a_huge_pallet_offset_is_ignored(self):
        cache = make_cache()
        cache.update({'db125_pallet_command': True, 'pallet_home_x': 1, 'pallet_home_y': 1, 'pallet_home_z': 1,
                      'db125_target_x': 900, 'db125_target_y': 1, 'db125_target_z': 1})
        t = app._taught_point('pallet')
        self.assertEqual(app._hs_taught_final(cache), (t['x'], t['y'], t['z']))

    def test_no_station_or_two_stations_gives_no_taught_final(self):
        self.assertIsNone(app._hs_taught_final(make_cache()))
        cache = make_cache(); cache['db125_pickup_command'] = cache['db125_pallet_command'] = True
        self.assertIsNone(app._hs_taught_final(cache))

    def test_taught_positions_can_be_switched_off_in_config(self):
        CFG['robot_arm']['handshake_use_taught_positions'] = False
        self.addCleanup(CFG['robot_arm'].pop, 'handshake_use_taught_positions', None)
        cache = make_cache(); cache['db125_pickup_command'] = True
        self.assertIsNone(app._hs_taught_final(cache))

    def test_a_pickup_move_is_planned_to_the_taught_pickup_not_the_plc_xyz(self):
        self.first_look()
        self.command(1, 'pickup')                           # PLC target in make_cache is (206, 4, 237)
        wps = app.plc_auto_backend_state['route']['waypoints']
        t = app._taught_point('pickup')
        self.assertEqual(wps[-1], (t['x'], t['y'], t['z']))
        self.assertNotEqual(wps[-1], (206, 4, 237))

    # ---- run to completion: a momentary HMI button must not cancel an accepted move ----
    def rtc(self):
        CFG['robot_arm']['handshake_run_to_completion'] = True

    def test_rtc_dropping_the_bit_mid_move_keeps_moving_to_the_taught_station(self):
        self.rtc()
        self.first_look()
        self.command(1, 'pickup')
        self.abort.reset_mock()
        self.command(0)                                    # bit released
        self.cache.update(db125_target_x=0, db125_target_y=0, db125_target_z=0)   # FB8 stops loading XYZ
        snap = self.tick()
        self.assertEqual((snap['ack_id'], snap['move_state']), (1, hs.MOVE_MOVING))
        self.assertFalse(self.abort.called)
        t = app._taught_point('pickup')
        self.assertEqual(app.plc_auto_backend_state['route']['waypoints'][-1], (t['x'], t['y'], t['z']))

    def test_rtc_done_stays_visible_then_goes_idle(self):
        self.rtc()
        self.first_look()
        self.command(1, 'pickup')
        app.plc_handshake_machine.complete()
        snap = self.command(0)
        self.assertEqual((snap['ack_id'], snap['move_state']), (1, hs.MOVE_DONE))
        app.plc_handshake_machine._zero_since -= hs.DONE_HOLD_S + 1
        snap = self.tick()
        self.assertEqual((snap['ack_id'], snap['move_state']), (0, hs.MOVE_IDLE))
        self.assertFalse(self.abort.called)

    def test_rtc_a_new_command_still_supersedes_the_running_move(self):
        self.rtc()
        self.first_look()
        self.command(1, 'pickup')
        self.command(0)
        self.events.clear()
        snap = self.command(2, 'pallet')
        self.assertEqual((snap['ack_id'], snap['move_state']), (2, hs.MOVE_MOVING))
        self.assertEqual(self.events[:2], ['abort', 'move'])

    def test_rtc_estop_still_stops_a_released_move(self):
        self.rtc()
        self.first_look()
        self.command(1, 'pickup')
        self.command(0)
        snap = self.tick(system_safety_ok=False)
        self.assertEqual((snap['move_state'], snap['fail_reason']), (hs.MOVE_FAILED, hs.FAIL_SAFETY))
        self.assertTrue(self.torque_off.called)

    def test_rtc_a_stale_id_at_startup_is_still_ignored(self):
        self.rtc()
        snap = self.command(7, 'pickup')
        self.assertEqual(snap['ack_id'], 0)
        self.assertFalse(self.ik.called)

    def test_rtc_a_released_home_still_finishes_as_joint_zero_home(self):
        self.rtc()
        sent = self.start_joint_home()
        self.command(0)                                    # button released straight away
        self.assertEqual(app.plc_handshake_machine.state, hs.MOVE_MOVING)
        self.assertFalse(self.abort.called)
        self.assertIsNotNone(app.plc_auto_backend_state['joint_home'])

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
