"""Unit tests for plc_handshake (pure logic, no PLC or snap7 needed).

Run:  python -m unittest test_plc_handshake      (from app/backend)
"""

import struct
import unittest

import plc_handshake as hs


class FakeClock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


class PackTests(unittest.TestCase):
    def test_pack_is_12_big_endian_bytes_in_layout_order(self):
        block = hs.pack_status(ack_id=0, move_state=1, fail_reason=0, speed_used=100, heartbeat=7)
        self.assertEqual(len(block), hs.STATUS_LEN)
        self.assertEqual(struct.unpack('>6h', block), (0, 1, 0, 100, 7, hs.IF_VERSION))
        # move_state=1 lands at bytes 2..3 of the block (DB byte 36)
        self.assertEqual(block[2:4], b'\x00\x01')

    def test_values_clamp_to_int16(self):
        block = hs.pack_status(0, 0, 0, 99999, 0)
        self.assertEqual(struct.unpack('>6h', block)[3], 32767)

    def test_status_block_does_not_touch_plc_owned_bytes(self):
        # Pi writes DB bytes 34..45; cmd_id is 32..33, plc_heartbeat 46..47.
        self.assertEqual(hs.STATUS_OFFSET, 34)
        self.assertEqual(hs.STATUS_OFFSET + hs.STATUS_LEN, 46)


class ParseTests(unittest.TestCase):
    def test_round_trip_of_read_block(self):
        raw = struct.pack('>8h', 5, 5, 2, 0, 100, 42, 1, 16994) + b'\x01' + b'\x00' + struct.pack('>h', -55) + b'\x01\x00'
        got = hs.parse_block(raw)
        self.assertEqual(got['tool_rotation'], -55)
        self.assertTrue(got['plc_routing'])
        self.assertEqual(got['cmd_id'], 5)
        self.assertEqual(got['move_state'], hs.MOVE_DONE)
        self.assertEqual(got['plc_heartbeat'], 16994)
        self.assertTrue(got['use_handshake'])

    def test_short_read_rejected(self):
        with self.assertRaises(ValueError):
            hs.parse_block(b'\x00' * 16)


class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.pub = hs.HandshakeStatusPublisher(clock=self.clock)

    def hb(self, block):
        return struct.unpack('>6h', block)[4]

    def test_first_call_writes_heartbeat_1(self):
        block = self.pub.next_block()
        self.assertIsNotNone(block)
        self.assertEqual(self.hb(block), 1)
        self.assertEqual(struct.unpack('>6h', block)[5], hs.IF_VERSION)

    def test_nothing_due_inside_interval(self):
        self.pub.next_block()
        self.clock.t += 0.2
        self.assertIsNone(self.pub.next_block())

    def test_heartbeat_increments_each_interval(self):
        seen = []
        for _ in range(4):
            seen.append(self.hb(self.pub.next_block()))
            self.clock.t += 0.5
        self.assertEqual(seen, [1, 2, 3, 4])

    def test_field_change_writes_immediately_without_new_heartbeat(self):
        first = self.hb(self.pub.next_block())
        self.clock.t += 0.1
        block = self.pub.next_block(move_state=hs.MOVE_MOVING)
        self.assertIsNotNone(block)
        self.assertEqual(self.hb(block), first)          # still the same tick
        self.assertEqual(struct.unpack('>6h', block)[1], hs.MOVE_MOVING)

    def test_heartbeat_wraps_to_1_not_0(self):
        self.pub.heartbeat = hs.HEARTBEAT_MAX
        self.assertEqual(self.hb(self.pub.next_block()), 1)

    def test_unchanged_fields_still_rewritten_every_interval(self):
        # repairs a PLC restart that zeroed if_version
        self.pub.next_block()
        self.clock.t += 0.5
        self.assertIsNotNone(self.pub.next_block())


class FakeClient:
    """Records db_write calls; db_read serves a canned HS block or raises."""

    def __init__(self, hs_bytes=None, fail_read=False):
        self.hs_bytes = hs_bytes if hs_bytes is not None else bytearray(22)
        self.fail_read = fail_read
        self.writes = []

    def db_read(self, db, offset, size):
        if self.fail_read:
            raise RuntimeError('CLI : Address out of range')
        return bytearray(self.hs_bytes[:size])

    def db_write(self, db, offset, data):
        self.writes.append((db, offset, bytes(data)))


class WorkerIntegrationTests(unittest.TestCase):
    def make_worker(self, client):
        from plc_worker import PLCWorker
        w = PLCWorker('127.0.0.1')
        w.client = client
        w._hs_publisher = hs.HandshakeStatusPublisher(clock=FakeClock())
        return w

    def test_publishes_heartbeat_and_version_to_db125_byte_34_only(self):
        client = FakeClient(hs_bytes=struct.pack('>8h', 3, 0, 0, 0, 0, 0, 0, 555) + b'\x00\x00\x00\x00\x00\x00')
        w = self.make_worker(client)
        w._update_handshake()
        w._process_write_queue()
        self.assertEqual(len(client.writes), 1)
        db, offset, data = client.writes[0]
        self.assertEqual((db, offset, len(data)), (125, 34, 12))
        self.assertEqual(struct.unpack('>6h', data), (0, 0, 0, 0, 1, hs.IF_VERSION))
        # PLC-owned fields are mirrored into the cache, never written
        self.assertEqual(w.get_cache_value('db125_hs_cmd_id'), 3)
        self.assertEqual(w.get_cache_value('db125_hs_plc_heartbeat'), 555)

    def test_never_acks_in_phase_1_even_if_plc_has_a_command(self):
        client = FakeClient(hs_bytes=struct.pack('>8h', 9, 0, 0, 0, 0, 0, 0, 0) + b'\x01\x00\x00\x00\x00\x00')
        w = self.make_worker(client)
        w.handshake_status_provider = lambda: {'move_state': hs.MOVE_FAILED, 'fail_reason': 1, 'speed_used': 50}
        w._update_handshake()
        w._process_write_queue()
        ack_id = struct.unpack('>6h', client.writes[0][2])[0]
        self.assertEqual(ack_id, 0)

    def test_old_32_byte_db_is_left_alone_and_retried_later(self):
        client = FakeClient(fail_read=True)
        w = self.make_worker(client)
        w._update_handshake()
        w._process_write_queue()
        self.assertEqual(client.writes, [])
        self.assertFalse(w._hs_available)
        self.assertGreater(w._hs_next_probe, 0.0)

    def test_hs_fields_are_decoded_from_the_main_49_byte_read(self):
        w = self.make_worker(FakeClient())
        w._hs_available = True
        data = bytearray(32) + bytearray(struct.pack('>8h', 11, 0, 0, 0, 0, 0, 0, 5)) + bytearray(b'\x01\x00\x00\x00\x00\x00')
        data[22] |= 0x04                                 # pickup station bit in byte 22
        w._decode_robot_db(data)
        self.assertEqual(w.get_cache_value('db125_hs_cmd_id'), 11)
        self.assertTrue(w.get_cache_value('db125_hs_use_handshake'))
        self.assertTrue(w.get_cache_value('db125_pickup_command'))   # same read, consistent

    def test_a_32_byte_read_leaves_hs_cache_alone(self):
        w = self.make_worker(FakeClient())
        w._hs_available = True
        w._decode_robot_db(bytearray(32))
        self.assertIsNone(w.get_cache_value('db125_hs_cmd_id'))

    def test_ack_id_comes_from_the_provider(self):
        client = FakeClient()
        w = self.make_worker(client)
        w.handshake_status_provider = lambda: {'ack_id': 7, 'move_state': hs.MOVE_MOVING}
        w._update_handshake()
        w._process_write_queue()
        self.assertEqual(struct.unpack('>6h', client.writes[0][2])[:2], (7, hs.MOVE_MOVING))

    def test_provider_error_does_not_stop_the_heartbeat(self):
        client = FakeClient()
        w = self.make_worker(client)

        def boom():
            raise RuntimeError('x')
        w.handshake_status_provider = boom
        w._update_handshake()
        w._process_write_queue()
        self.assertEqual(len(client.writes), 1)


class MachineTests(unittest.TestCase):
    def armed(self):
        """A machine that has already had its first look (cmd_id 0 seen)."""
        m = hs.HandshakeMachine()
        self.assertEqual(m.on_cmd(0, 0), 'idle')
        return m

    def test_new_command_is_accepted_and_acked(self):
        m = self.armed()
        self.assertEqual(m.on_cmd(5, 1), 'accepted')
        self.assertEqual(m.snapshot(), {'ack_id': 5, 'move_state': hs.MOVE_MOVING,
                                        'fail_reason': 0, 'speed_used': 0})

    def test_done_is_latched_and_not_restarted_while_id_unchanged(self):
        m = self.armed()
        m.on_cmd(5, 1)
        self.assertTrue(m.complete())
        for _ in range(3):
            self.assertEqual(m.on_cmd(5, 1), 'latched')
        self.assertEqual(m.state, hs.MOVE_DONE)
        self.assertEqual(m.ack_id, 5)

    def test_failed_is_latched_no_retry(self):
        m = self.armed()
        m.on_cmd(7, 1)
        self.assertTrue(m.fail(hs.FAIL_TIMEOUT))
        self.assertEqual(m.on_cmd(7, 1), 'latched')
        self.assertEqual((m.state, m.reason), (hs.MOVE_FAILED, hs.FAIL_TIMEOUT))

    def test_cmd_zero_aborts_and_clears_everything(self):
        m = self.armed()
        m.on_cmd(5, 1)
        self.assertEqual(m.on_cmd(0, 0), 'idle')
        self.assertEqual(m.snapshot(), {'ack_id': 0, 'move_state': hs.MOVE_IDLE,
                                        'fail_reason': 0, 'speed_used': 0})

    def test_new_id_mid_move_supersedes(self):
        m = self.armed()
        m.on_cmd(5, 1)
        self.assertEqual(m.on_cmd(6, 1), 'accepted')
        self.assertEqual((m.ack_id, m.state), (6, hs.MOVE_MOVING))

    def test_zero_or_several_station_bits_fail_invalid_target(self):
        for bits in (0, 2, 4):
            m = self.armed()
            self.assertEqual(m.on_cmd(5, bits), 'rejected')
            self.assertEqual((m.ack_id, m.state, m.reason),
                             (5, hs.MOVE_FAILED, hs.FAIL_INVALID_TARGET))

    def test_blocker_fails_new_command_with_its_reason(self):
        m = self.armed()
        self.assertEqual(m.on_cmd(5, 1, blocker=hs.FAIL_SAFETY), 'rejected')
        self.assertEqual((m.ack_id, m.reason), (5, hs.FAIL_SAFETY))

    def test_stale_command_at_boot_is_ignored_until_it_changes_or_clears(self):
        m = hs.HandshakeMachine()                 # fresh: first look sees cmd_id 9 already held
        self.assertEqual(m.on_cmd(9, 1), 'ignored')
        self.assertEqual(m.ack_id, 0)             # never acked
        self.assertEqual(m.on_cmd(9, 1), 'ignored')
        self.assertEqual(m.on_cmd(10, 1), 'accepted')   # a genuinely new command is honoured

    def test_stale_command_then_cleared_then_same_number_is_new(self):
        m = hs.HandshakeMachine()
        m.on_cmd(9, 1)
        m.on_cmd(0, 0)
        self.assertEqual(m.on_cmd(9, 1), 'accepted')

    def test_disarm_distrusts_next_command(self):
        m = self.armed()
        m.on_cmd(5, 1)
        m.disarm()
        self.assertEqual(m.snapshot()['ack_id'], 0)
        self.assertEqual(m.on_cmd(5, 1), 'ignored')

    def test_complete_and_fail_do_nothing_unless_moving(self):
        m = self.armed()
        self.assertFalse(m.complete())
        self.assertFalse(m.fail(hs.FAIL_TIMEOUT))
        m.on_cmd(5, 1)
        m.complete()
        self.assertFalse(m.fail(hs.FAIL_TIMEOUT))     # already DONE: stays DONE
        self.assertEqual(m.state, hs.MOVE_DONE)

    def test_run_to_completion_ignores_cmd_zero_while_moving(self):
        m = self.armed()
        m.on_cmd(5, 1, run_to_completion=True, now=0.0)
        self.assertEqual(m.on_cmd(0, 0, run_to_completion=True, now=0.1), 'active')
        self.assertEqual((m.ack_id, m.state), (5, hs.MOVE_MOVING))

    def test_run_to_completion_holds_done_then_goes_idle(self):
        m = self.armed()
        m.on_cmd(5, 1, run_to_completion=True, now=0.0)
        m.complete()
        self.assertEqual(m.on_cmd(0, 0, run_to_completion=True, now=1.0), 'latched')
        self.assertEqual(m.on_cmd(0, 0, run_to_completion=True, now=1.0 + hs.DONE_HOLD_S - 0.1), 'latched')
        self.assertEqual(m.on_cmd(0, 0, run_to_completion=True, now=1.0 + hs.DONE_HOLD_S + 0.1), 'idle')
        self.assertEqual(m.snapshot()['ack_id'], 0)

    def test_run_to_completion_off_still_resets_on_cmd_zero(self):
        m = self.armed()
        m.on_cmd(5, 1)
        self.assertEqual(m.on_cmd(0, 0), 'idle')
        self.assertEqual(m.state, hs.MOVE_IDLE)

    def test_run_to_completion_new_id_supersedes_while_moving(self):
        m = self.armed()
        m.on_cmd(5, 1, run_to_completion=True, now=0.0)
        m.on_cmd(0, 0, run_to_completion=True, now=0.1)
        self.assertEqual(m.on_cmd(6, 1, run_to_completion=True, now=0.2), 'accepted')
        self.assertEqual(m.ack_id, 6)

    def test_fail_with_zero_reason_still_reports_a_reason(self):
        m = self.armed()
        m.on_cmd(5, 1)
        m.fail(0)
        self.assertEqual(m.reason, hs.FAIL_BRIDGE_ERROR)


if __name__ == '__main__':
    unittest.main()
