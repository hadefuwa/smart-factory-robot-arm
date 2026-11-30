"""Tests for the PLC End_Effector -> gripper / vacuum plunger feature.

Pure logic (plc_end_effector) plus the loop in app.py with a faked bridge. No arm needed.
Run from app/backend:   python -m unittest test_plc_end_effector
"""

import sys
import unittest
from unittest import mock

try:
    import websocket  # noqa: F401
except ModuleNotFoundError:
    _stub = mock.MagicMock()
    _stub.__path__ = []
    sys.modules['websocket'] = _stub

import app  # noqa: E402
import plc_end_effector as ee  # noqa: E402


class PlanTests(unittest.TestCase):
    def test_vacuum_hold_is_pump_and_valve_on(self):
        c, = ee.plan_commands(ee.TOOL_VACUUM, True)
        self.assertEqual((c['command'], c['pwm1Duty'], c['pwm2Duty'], c['enable1'], c['enable2']),
                         ('toolSetPwm', 255, 255, True, True))

    def test_vacuum_release_is_everything_off(self):
        c, = ee.plan_commands(ee.TOOL_VACUUM, False)
        self.assertEqual((c['pwm1Duty'], c['pwm2Duty'], c['enable1'], c['enable2']), (0, 0, False, False))

    def test_gripper_closed_on_hold_open_on_release(self):
        cfg = {'closed': 40.0, 'open': 150.0}
        self.assertEqual(ee.plan_commands(ee.TOOL_GRIPPER, True, cfg),
                         [{'command': 'toolSetServoEnabledAndAngle', 'angle': 40}])
        self.assertEqual(ee.plan_commands(ee.TOOL_GRIPPER, False, cfg),
                         [{'command': 'toolSetServoEnabledAndAngle', 'angle': 150}])

    def test_inverted_gripper_calibration_is_respected(self):
        cfg = {'closed': 170.0, 'open': 20.0}          # closed may be the larger angle
        self.assertEqual(ee.plan_commands(ee.TOOL_GRIPPER, True, cfg)[0]['angle'], 170)

    def test_other_tools_cannot_be_driven(self):
        for t in (ee.TOOL_UNASSIGNED, ee.TOOL_PEN, 9):
            self.assertIsNone(ee.plan_commands(t, True))


class WatcherTests(unittest.TestCase):
    def test_first_sample_only_syncs(self):
        w = ee.EndEffectorWatcher()
        self.assertIsNone(w.sample(True))
        self.assertIsNone(w.sample(True))

    def test_a_change_fires_once_then_waits_for_done(self):
        w = ee.EndEffectorWatcher()
        w.sample(False)
        self.assertTrue(w.sample(True))                 # 0 -> 1: HOLD
        w.done(True)
        self.assertIsNone(w.sample(True))
        self.assertFalse(w.sample(False))               # 1 -> 0: RELEASE

    def test_failed_attempts_are_retried_a_limited_number_of_times(self):
        w = ee.EndEffectorWatcher()
        w.sample(False)
        fired = [w.sample(True) for _ in range(6)]       # never reported done
        self.assertEqual(fired, [True, True, True, None, None, None])
        self.assertTrue(w.gave_up)

    def test_a_new_change_after_giving_up_starts_fresh(self):
        w = ee.EndEffectorWatcher()
        w.sample(False)
        for _ in range(5):
            w.sample(True)
        self.assertFalse(w.sample(False))                # the PLC changed its mind: fires again
        self.assertFalse(w.gave_up)

    def test_reset_resyncs_without_firing(self):
        w = ee.EndEffectorWatcher()
        w.sample(False)
        w.reset()
        self.assertIsNone(w.sample(True))                # first sample after a reset: no fire


class LoopTests(unittest.TestCase):
    def setUp(self):
        app.plc_end_effector_watcher.reset()
        app._end_effector_state['drivable'] = True
        app.plc_manual_override_state['until'] = 0.0
        app.robot_arm_bridge_state.update({'connected': True, 'ws': mock.MagicMock()})
        self.cfg = {'robot_arm': {'gripper': {'closed': 60, 'open': 120}}}
        self.cache = {'connected': True, 'last_update': 1.0, 'db125_end_effector_command': False}
        self.tool_type = ee.TOOL_GRIPPER
        self.sent = []
        self.bridge_ok = True
        self.plunger = []

        def fake_send(payload):
            self.sent.append(payload)
            if payload['command'] == 'getEndTool':
                return {'type': 'endTool', 'present': True, 'toolTypeId': self.tool_type}
            return {'type': 'success'} if self.bridge_ok else {'type': 'error', 'message': 'no'}
        patches = [
            mock.patch.object(app, 'get_plc_cache', side_effect=lambda: self.cache),
            mock.patch.object(app, 'load_config', side_effect=lambda: self.cfg),
            mock.patch.object(app, 'log_event'),
            mock.patch.object(app, 'send_robot_arm_command', side_effect=fake_send),
            mock.patch.object(app, 'queue_plunger_active', side_effect=lambda v: self.plunger.append(v)),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def tick(self, bit=None, **cache):
        if bit is not None:
            self.cache['db125_end_effector_command'] = bit
        self.cache.update(cache)
        app.plc_end_effector_tick()

    def tool_commands(self):
        return [c for c in self.sent if c['command'] != 'getEndTool']

    def test_start_up_only_synchronises_and_never_fires(self):
        self.tick(True)                                    # PLC already says HOLD when the Pi starts
        self.assertEqual(self.tool_commands(), [])
        self.assertEqual(self.plunger, [True])             # but the status bit mirrors it

    def test_gripper_closes_on_1_and_opens_on_0(self):
        self.tick(False)                                   # sync
        self.tick(True)
        self.assertEqual(self.tool_commands(), [{'command': 'toolSetServoEnabledAndAngle', 'angle': 60}])
        self.sent.clear()
        self.tick(False)
        self.assertEqual(self.tool_commands(), [{'command': 'toolSetServoEnabledAndAngle', 'angle': 120}])
        self.assertEqual(self.plunger[-2:], [True, False])

    def test_vacuum_head_is_on_for_1_and_off_for_0(self):
        self.tool_type = ee.TOOL_VACUUM
        self.tick(False)
        self.tick(True)
        c = self.tool_commands()[0]
        self.assertEqual((c['command'], c['enable1'], c['enable2']), ('toolSetPwm', True, True))
        self.sent.clear()
        self.tick(False)
        c = self.tool_commands()[0]
        self.assertEqual((c['pwm1Duty'], c['pwm2Duty'], c['enable1'], c['enable2']), (0, 0, False, False))

    def test_the_same_bit_value_never_fires_again(self):
        self.tick(False)
        self.tick(True)
        self.sent.clear()
        for _ in range(5):
            self.tick(True)
        self.assertEqual(self.tool_commands(), [])

    def test_an_unsupported_tool_is_ignored_without_retries(self):
        self.tool_type = ee.TOOL_PEN
        self.tick(False)
        self.tick(True)
        for _ in range(5):
            self.tick(True)
        self.assertEqual(self.tool_commands(), [])
        self.assertEqual(self.plunger[-1], False)

    def test_manual_override_stops_it_and_the_next_sample_resyncs(self):
        self.tick(False)
        app.plc_manual_override_state['until'] = 1e12
        self.addCleanup(app.plc_manual_override_state.__setitem__, 'until', 0.0)
        self.tick(True)                                    # PLC changes while the operator has control
        self.assertEqual(self.tool_commands(), [])
        app.plc_manual_override_state['until'] = 0.0
        self.tick(True)                                    # control returned: sync only, no surprise move
        self.assertEqual(self.tool_commands(), [])

    def test_refused_commands_are_retried_three_times_then_dropped(self):
        self.tick(False)
        self.bridge_ok = False
        for _ in range(8):
            self.tick(True)
        self.assertEqual(len(self.tool_commands()), 3)
        self.assertNotIn(True, self.plunger[1:])            # never claims the tool is holding

    def test_kill_switch_in_config(self):
        self.cfg['robot_arm']['plc_end_effector_enabled'] = False
        self.tick(False)
        self.tick(True)
        self.assertEqual(self.sent, [])

    def test_nothing_happens_before_the_plc_has_been_read(self):
        self.tick(False, last_update=0.0)
        self.tick(True)
        self.assertEqual(self.sent, [])

    def test_bridge_down_waits_and_fires_when_it_comes_back(self):
        self.tick(False)
        app.robot_arm_bridge_state['connected'] = False
        self.tick(True)
        self.assertEqual(self.sent, [])
        app.robot_arm_bridge_state['connected'] = True
        self.tick(True)
        self.assertEqual(len(self.tool_commands()), 1)


if __name__ == '__main__':
    unittest.main()

