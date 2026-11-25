"""
PLC <-> Pi handshake block in DB125 ("Robot_DB".HS, bytes 32..64).

Layout (all Int are big-endian S7 INT; offsets confirmed in TIA, 2026-11-16):

    32  cmd_id         PLC -> Pi   1..32767, 0 = no command / stop
    34  ack_id         Pi  -> PLC  cmd_id the Pi has accepted
    36  move_state     Pi  -> PLC  0 IDLE, 1 MOVING, 2 DONE, 3 FAILED
    38  fail_reason    Pi  -> PLC  non-zero only while FAILED
    40  speed_used     Pi  -> PLC  mm/s actually sent to the arm
    42  heartbeat      Pi  -> PLC  +1 every HEARTBEAT_INTERVAL_S, wraps
    44  if_version     Pi  -> PLC  interface version (IF_VERSION)
    46  plc_heartbeat  PLC -> Pi   +1 each PLC scan
    48.0 use_handshake PLC         TRUE = PLC takes arrival from the Pi
    50  tool_rotation  PLC         Toolhead (J6) rotation in degrees for plain XYZ moves
    52.0 plc_routing   PLC         TRUE = the PLC plans every move: the Pi only executes XYZ (and Home)

The Pi owns bytes 34..45 and writes them in ONE write so the PLC can never see
a new ack_id with an old state. The Pi never writes bytes 32-33 or 46..48 (PLC
owned). This module is pure (no snap7, no I/O) so it can be unit tested.

PHASE 1: heartbeat + if_version are always published (HandshakeStatusPublisher).
PHASE 2: HandshakeMachine turns cmd_id into ack_id / move_state / fail_reason.
It is only used when the PLC's use_handshake bit is TRUE; otherwise ack_id stays 0
and the motion loop stays level-triggered on the station bits, as before.
See docs/robot_arm_db125_plan.md.
"""

import struct
import time
from typing import Callable, Dict, Optional

IF_VERSION = 1

HS_OFFSET = 32                 # first byte of the HS block
HS_READ_LEN = 22               # bytes 32..53 (cmd_id .. use_handshake, tool_rotation at 50, plc_routing at 52.0)
STATUS_OFFSET = 34             # first Pi-owned byte (ack_id)
STATUS_LEN = 12                # bytes 34..45 (ack_id .. if_version)

HEARTBEAT_INTERVAL_S = 0.5
HEARTBEAT_MAX = 32767
DONE_HOLD_S = 2.0              # run-to-completion: how long DONE / FAILED stays visible after cmd_id drops to 0

MOVE_IDLE = 0
MOVE_MOVING = 1
MOVE_DONE = 2
MOVE_FAILED = 3

FAIL_NONE = 0
FAIL_INVALID_TARGET = 1
FAIL_TIMEOUT = 2
FAIL_COLLISION = 3
FAIL_LOCKED_OUT = 4
FAIL_SAFETY = 5
FAIL_ARM_OFFLINE = 6
FAIL_NOT_ENABLED = 7
FAIL_STALLED = 8
FAIL_BRIDGE_ERROR = 9


def _int16(value: int) -> int:
    """Clamp to the signed 16-bit range an S7 INT can hold."""
    return max(-32768, min(32767, int(value)))


def pack_status(ack_id: int, move_state: int, fail_reason: int,
                speed_used: int, heartbeat: int, if_version: int = IF_VERSION) -> bytes:
    """Pack bytes 34..45 (6 big-endian INTs) for a single db_write."""
    return struct.pack('>6h', _int16(ack_id), _int16(move_state), _int16(fail_reason),
                       _int16(speed_used), _int16(heartbeat), _int16(if_version))


def parse_block(data: bytes) -> Dict[str, object]:
    """Decode bytes 32..48 read from the PLC into a dict."""
    if len(data) < HS_READ_LEN:
        raise ValueError(f'HS block needs {HS_READ_LEN} bytes, got {len(data)}')
    tool_rotation = struct.unpack('>h', bytes(data[18:20]))[0]
    cmd_id, ack_id, move_state, fail_reason, speed_used, heartbeat, if_version, plc_heartbeat = \
        struct.unpack('>8h', bytes(data[:16]))
    return {
        'cmd_id': cmd_id,
        'ack_id': ack_id,
        'move_state': move_state,
        'fail_reason': fail_reason,
        'speed_used': speed_used,
        'heartbeat': heartbeat,
        'if_version': if_version,
        'plc_heartbeat': plc_heartbeat,
        'use_handshake': bool(data[16] & 0x01),
        'tool_rotation': tool_rotation,
        'plc_routing': bool(data[20] & 0x01),
    }


class HandshakeStatusPublisher:
    """Decides when the Pi-owned status bytes must be (re)written.

    A write is due when the heartbeat interval has elapsed, or when any other
    field differs from what was last written. Fields are rewritten even if
    unchanged once per interval, so a PLC restart (which re-initialises the DB
    to zeros, wiping if_version) is repaired within HEARTBEAT_INTERVAL_S.
    """

    def __init__(self, interval_s: float = HEARTBEAT_INTERVAL_S,
                 clock: Callable[[], float] = time.monotonic):
        self.interval_s = interval_s
        self._clock = clock
        self.heartbeat = 0
        self._last_tick: Optional[float] = None
        self._last_fields = None

    def next_block(self, move_state: int = MOVE_IDLE, fail_reason: int = FAIL_NONE,
                   speed_used: int = 0, ack_id: int = 0) -> Optional[bytes]:
        """Return the 12 bytes to write now, or None if nothing is due."""
        now = self._clock()
        fields = (ack_id, move_state, fail_reason, speed_used)
        tick_due = self._last_tick is None or (now - self._last_tick) >= self.interval_s
        if not tick_due and fields == self._last_fields:
            return None
        if tick_due:
            self.heartbeat = 1 if self.heartbeat >= HEARTBEAT_MAX else self.heartbeat + 1
            self._last_tick = now
        self._last_fields = fields
        return pack_status(ack_id, move_state, fail_reason, speed_used, self.heartbeat)


class HandshakeMachine:
    """Pure state machine for the cmd_id / ack_id handshake (no I/O).

    The caller feeds it the PLC's cmd_id every tick (on_cmd) and reports events
    (complete / fail) while a move runs. snapshot() is what gets published to the
    PLC. States: IDLE -> MOVING -> DONE | FAILED; DONE / FAILED are latched until
    the PLC changes or clears cmd_id.

    A cmd_id already present when the machine is (re)armed, e.g. after a Pi restart
    or the moment the PLC switches use_handshake on, is ignored until it changes
    or returns to 0, so the Pi never acts on a stale command.
    """

    def __init__(self):
        self.disarm()

    def disarm(self):
        """Mode off (or just starting): forget everything and distrust the next cmd_id."""
        self.ack_id = 0
        self.state = MOVE_IDLE
        self.reason = FAIL_NONE
        self.speed_used = 0
        self._first_look = True
        self._ignore_id = None
        self._zero_since = None

    def snapshot(self) -> Dict[str, int]:
        return {'ack_id': self.ack_id, 'move_state': self.state,
                'fail_reason': self.reason, 'speed_used': self.speed_used}

    def on_cmd(self, cmd_id: int, station_bits: int, blocker: int = FAIL_NONE,
               run_to_completion: bool = False, now: Optional[float] = None) -> str:
        """Process the PLC's current command. Returns one of:
        'idle' (cmd_id 0, reset), 'ignored' (stale id), 'active' (moving the known id),
        'latched' (known id already DONE / FAILED), 'accepted' (new id, move may start),
        'rejected' (new id, failed at once; see .reason).

        run_to_completion: an accepted command is finished even if the PLC drops cmd_id to 0
        (e.g. a momentary HMI button). While MOVING, cmd_id 0 is ignored. After DONE / FAILED
        the result stays visible for DONE_HOLD_S with cmd_id 0, then the machine goes IDLE.
        A different (new) cmd_id still supersedes the running move."""
        cmd_id = int(cmd_id or 0)
        if now is None:
            now = time.monotonic()
        if cmd_id == 0:
            if run_to_completion and self.ack_id and not self._first_look:
                if self.state == MOVE_MOVING:
                    return 'active'
                if self.state in (MOVE_DONE, MOVE_FAILED):
                    if self._zero_since is None:
                        self._zero_since = now
                    if now - self._zero_since < DONE_HOLD_S:
                        return 'latched'
            self.ack_id, self.state, self.reason, self.speed_used = 0, MOVE_IDLE, FAIL_NONE, 0
            self._first_look = False
            self._ignore_id = None
            self._zero_since = None
            return 'idle'
        self._zero_since = None
        if self._first_look:
            self._first_look = False
            self._ignore_id = cmd_id
            return 'ignored'
        if self._ignore_id is not None:
            if cmd_id == self._ignore_id:
                return 'ignored'
            self._ignore_id = None
        if cmd_id == self.ack_id:
            return 'active' if self.state == MOVE_MOVING else 'latched'

        # A new command.
        self.ack_id = cmd_id
        self.speed_used = 0
        if station_bits != 1:
            self.state, self.reason = MOVE_FAILED, FAIL_INVALID_TARGET
            return 'rejected'
        if blocker:
            self.state, self.reason = MOVE_FAILED, int(blocker)
            return 'rejected'
        self.state, self.reason = MOVE_MOVING, FAIL_NONE
        return 'accepted'

    @property
    def moving(self) -> bool:
        return self.state == MOVE_MOVING

    def complete(self) -> bool:
        """Mark the current move DONE. Returns False if nothing was moving."""
        if self.state != MOVE_MOVING:
            return False
        self.state, self.reason = MOVE_DONE, FAIL_NONE
        return True

    def fail(self, reason: int) -> bool:
        """Mark the current move FAILED with `reason`. Returns False if nothing was moving."""
        if self.state != MOVE_MOVING:
            return False
        self.state, self.reason = MOVE_FAILED, int(reason) or FAIL_BRIDGE_ERROR
        return True
