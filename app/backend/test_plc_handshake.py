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
        raw = struct.pack('>8h', 5, 5, 2, 0, 100, 42, 1, 16994) + b'\x01'
        got = hs.parse_block(raw)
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
        self.hs_bytes = hs_bytes if hs_bytes is not None else bytearray(17)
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
        client = FakeClient(hs_bytes=struct.pack('>8h', 3, 0, 0, 0, 0, 0, 0, 555) + b'\x00')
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
        client = FakeClient(hs_bytes=struct.pack('>8h', 9, 0, 0, 0, 0, 0, 0, 0) + b'\x01')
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

    def test_provider_error_does_not_stop_the_heartbeat(self):
        client = FakeClient()
        w = self.make_worker(client)

        def boom():
            raise RuntimeError('x')
        w.handshake_status_provider = boom
        w._update_handshake()
        w._process_write_queue()
        self.assertEqual(len(client.writes), 1)


if __name__ == '__main__':
    unittest.main()
