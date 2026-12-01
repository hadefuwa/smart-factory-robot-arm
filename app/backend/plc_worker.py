"""
PLC Worker Thread - Clean Architecture

Single dedicated thread that:
1. Reads the main PLC DB and camera PLC DB in batch operations every 50-100ms
2. Updates shared cache (thread-safe)
3. Processes write queue (coalesced at end of cycle)
4. Implements proper vision handshake state machine
5. NO scattered sleep() delays - deterministic cycle timing

All application code reads from cache ONLY, never calls client.db_read() directly.
All writes go through queue_write(), executed in batch at cycle end.
"""

import time
import threading
import logging
from typing import Dict, Any, Optional, List
from dataclasses import dataclass
from enum import Enum

try:
    from event_logger import log_event, SEVERITY_INFO, SEVERITY_WARN
except Exception:  # pragma: no cover — keep worker importable if module missing
    def log_event(*_args, **_kwargs):
        pass
    SEVERITY_INFO = 'info'
    SEVERITY_WARN = 'warn'
import snap7
from snap7.util import get_bool, get_int, get_real, set_bool, set_real
import plc_handshake

logger = logging.getLogger(__name__)

# Raw I/O layout — reads %I and %Q directly from the PE / PA areas so we can
# surface the wired hardware state without round-tripping through a DB. Names
# come from the TIA project IO table — keep these in sync if pinout changes.
PE_DIGITAL_BYTES = 2     # %I0 (byte 0) and %I1 (byte 1) — 8 bits each
PA_DIGITAL_BYTES = 2     # %Q0 (byte 0) and %Q1 (byte 1) — 8 bits each
PE_ANALOG_START  = 64    # %IW64 starts at byte 64 of PE
PE_ANALOG_BYTES  = 4     # %IW64 (bytes 64-65) + %IW66 (bytes 66-67)
IO_READ_INTERVAL_S = 0.2 # raw I/O poll; also feeds the I/O change log (short pulses need a fast poll)
# Outputs left out of the I/O change log: they toggle many times a second and would flood it.
IO_LOG_SKIP = {'Q0.0', 'Q0.1'}

# Friendly names from the TIA project — keep these aligned with the IO table.
RAW_INPUT_NAMES = {
    'I0.0': 'EStop Channel 1',
    'I0.1': 'EStop Channel 2',
    'I0.2': 'Blue Reset Button [NO]',
    'I0.3': 'Green Start Button [NO]',
    'I0.4': 'Red Stop Button [NC]',
    'I0.5': 'Light Sensor 1',
    'I0.6': 'Light Sensor 2',
    'I0.7': 'Light Sensor 3',
    'I1.0': 'Inductive Proxy',
    'I1.1': 'Capacitive Proxy',
    'I1.2': 'Gantry Limit Switch Low',
    'I1.3': 'Gantry Limit Switch High',
    'I1.4': 'Quarantine Switch',
    'I1.5': 'Fault Override',
}
RAW_OUTPUT_NAMES = {
    'Q0.0': 'Stepper Pulse',
    'Q0.1': 'Stepper Direction',
    'Q0.2': 'Plunger Down',
    'Q0.3': 'Plunger Up',
    'Q0.4': 'Pneumatic Vacuum',
    'Q0.5': 'Stepper Enable',
    'Q0.6': 'Reject',
    'Q0.7': 'Reset Linear Actuator',
    'Q1.0': 'Conveyor 1',
    'Q1.1': 'Conveyor 2',
}
RAW_ANALOG_NAMES = {
    'IW64': 'AnalogIn_0',
    'IW66': 'AnalogIn_1',
}

# DB128 "Sequence_Flags" (added to the PLC 2026-12-01, standard access): the cube results the
# sequence (FB21 Sequence_V2) shares with the rest of the machine. Read-only for the Pi.
# Optional: until the PLC download that adds it, the read fails and is retried every
# SEQ_FLAGS_RETRY_S without touching the main DB reads.
SEQ_FLAGS_DB = 128
SEQ_FLAGS_BYTES = 2
SEQ_FLAG_BITS = {                      # name -> (byte, bit), TIA's packing for 9 Bools
    'yellow_cube': (0, 0),
    'purple_cube': (0, 1),
    'metal_cube': (0, 2),
    'skip_camera': (0, 3),
    'steel_cube_detected': (0, 4),
    'alluminium_cube_detected': (0, 5),
    'yellow_cube_detected': (0, 6),
    'purple_cube_detected': (0, 7),
    'cube_dropped': (1, 0),
}
SEQ_FLAGS_READ_INTERVAL_S = 0.5
SEQ_FLAGS_RETRY_S = 10.0

MAIN_DB_DEFAULTS = {
    'hmi_start': {'byte': 0, 'bit': 0, 'kind': 'bool'},
    'hmi_stop': {'byte': 0, 'bit': 1, 'kind': 'bool'},
    'hmi_reset': {'byte': 0, 'bit': 2, 'kind': 'bool'},
    'fault_reset': {'byte': 0, 'bit': 3, 'kind': 'bool'},   # HMI.Buttons.Fault_Reset (2026-12-01): clears faults only
    'material_type': {'byte': 2, 'kind': 'int'},
    'quarantined_count': {'byte': 4, 'kind': 'int'},
    'defect_count': {'byte': 6, 'kind': 'int'},
    'aluminum_count': {'byte': 8, 'kind': 'int'},
    'steel_count': {'byte': 10, 'kind': 'int'},
    'yellow_count': {'byte': 12, 'kind': 'int'},
    'white_count': {'byte': 14, 'kind': 'int'},
    'gantry_home': {'byte': 16, 'bit': 0, 'kind': 'bool'},
    'gantry_busy': {'byte': 16, 'bit': 1, 'kind': 'bool'},
    'gantry_move_done': {'byte': 16, 'bit': 2, 'kind': 'bool'},
    'gantry_pick_up': {'byte': 16, 'bit': 3, 'kind': 'bool'},
    'gantry_place_down': {'byte': 16, 'bit': 4, 'kind': 'bool'},
    'gantry_home_command': {'byte': 16, 'bit': 5, 'kind': 'bool'},
    'gantry_power_ok': {'byte': 16, 'bit': 6, 'kind': 'bool'},
    'gantry_current_position': {'byte': 18, 'kind': 'real'},
    'gantry_target_position': {'byte': 22, 'kind': 'real'},
    'gantry_velocity': {'byte': 26, 'kind': 'real'},
    'gantry_position1': {'byte': 30, 'kind': 'real'},
    'gantry_position2': {'byte': 34, 'kind': 'real'},
    'gantry_home_error': {'byte': 38, 'bit': 0, 'kind': 'bool'},
    'gantry_home_error_fix': {'byte': 38, 'bit': 1, 'kind': 'bool'},
    'system_state': {'byte': 40, 'kind': 'int'},
    'system_enable': {'byte': 42, 'bit': 0, 'kind': 'bool'},
    'system_safety_ok': {'byte': 42, 'bit': 1, 'kind': 'bool'},
    'system_no_faults': {'byte': 42, 'bit': 2, 'kind': 'bool'},
    'system_active_fault': {'byte': 42, 'bit': 3, 'kind': 'bool'},
    'system_startup_completed': {'byte': 42, 'bit': 4, 'kind': 'bool'},
    'quarantine_check': {'byte': 42, 'bit': 5, 'kind': 'bool'},
    'cube_in_quarantine': {'byte': 42, 'bit': 6, 'kind': 'bool'},
    'inspection_result': {'byte': 44, 'kind': 'int'},
    'inspection_done': {'byte': 46, 'bit': 0, 'kind': 'bool'},
    'pickup_location_x': {'byte': 48, 'kind': 'int'},
    'pickup_location_y': {'byte': 50, 'kind': 'int'},
    'pickup_location_z': {'byte': 52, 'kind': 'int'},
    'quarantine_location_x': {'byte': 54, 'kind': 'int'},
    'quarantine_location_y': {'byte': 56, 'kind': 'int'},
    'quarantine_location_z': {'byte': 58, 'kind': 'int'},
    'pallet_home_x': {'byte': 60, 'kind': 'int'},
    'pallet_home_y': {'byte': 62, 'kind': 'int'},
    'pallet_home_z': {'byte': 64, 'kind': 'int'},
    'pallet_row1': {'byte': 66, 'kind': 'row', 'width': 3},
    'pallet_row2': {'byte': 68, 'kind': 'row', 'width': 3},
    'pallet_row3': {'byte': 70, 'kind': 'row', 'width': 3},
    'pallet_row4': {'byte': 72, 'kind': 'row', 'width': 3},
    'pallet_full': {'byte': 74, 'bit': 0, 'kind': 'bool'},
    'conveyor1_override': {'byte': 76, 'bit': 0, 'kind': 'bool'},
    'conveyor2_override': {'byte': 76, 'bit': 1, 'kind': 'bool'},
    'linear_override': {'byte': 76, 'bit': 2, 'kind': 'bool'},
    'confirm_reset': {'byte': 76, 'bit': 3, 'kind': 'bool'},
    'robot_enable': {'byte': 78, 'bit': 0, 'kind': 'bool'},
}

CAMERA_DB_DEFAULTS = {
    'start': {'byte': 0, 'bit': 0, 'kind': 'bool'},
    'connected': {'byte': 0, 'bit': 1, 'kind': 'bool'},
    'busy': {'byte': 0, 'bit': 2, 'kind': 'bool'},
    'completed': {'byte': 0, 'bit': 3, 'kind': 'bool'},
    'defect_detected': {'byte': 0, 'bit': 4, 'kind': 'bool'},
    'reject_command_from_plc': {'byte': 0, 'bit': 5, 'kind': 'bool'},
    'yellow_cube_detected': {'byte': 0, 'bit': 6, 'kind': 'bool'},
    'purple_cube_detected': {'byte': 0, 'bit': 7, 'kind': 'bool'},
    'metal_cube_detected': {'byte': 1, 'bit': 0, 'kind': 'bool'},
}

ROBOT_DB_DEFAULTS = {
    'connected':              {'byte': 0,  'bit': 0, 'kind': 'bool'},
    'busy':                   {'byte': 0,  'bit': 1, 'kind': 'bool'},
    'move_complete':          {'byte': 0,  'bit': 2, 'kind': 'bool'},
    'at_home':                {'byte': 0,  'bit': 3, 'kind': 'bool'},
    'at_pickup_position':     {'byte': 0,  'bit': 4, 'kind': 'bool'},
    'at_pallet_position':     {'byte': 0,  'bit': 5, 'kind': 'bool'},
    'at_quarantine_position': {'byte': 0,  'bit': 6, 'kind': 'bool'},
    'gripper_active':         {'byte': 0,  'bit': 7, 'kind': 'bool'},
    'cycle_complete':         {'byte': 1,  'bit': 0, 'kind': 'bool'},
    'invalid_target':         {'byte': 1,  'bit': 1, 'kind': 'bool'},
    'any_moving':             {'byte': 2,  'bit': 0, 'kind': 'bool'},
    'any_overload':           {'byte': 2,  'bit': 1, 'kind': 'bool'},
    'any_undervoltage':       {'byte': 2,  'bit': 2, 'kind': 'bool'},
    'any_overtemp':           {'byte': 2,  'bit': 3, 'kind': 'bool'},
    'max_temperature':        {'byte': 4,  'kind': 'real'},
    'min_voltage':            {'byte': 8,  'kind': 'real'},
    'max_load_pct':           {'byte': 12, 'kind': 'real'},
    'x_position':             {'byte': 16, 'kind': 'int'},
    'y_position':             {'byte': 18, 'kind': 'int'},
    'z_position':             {'byte': 20, 'kind': 'int'},
    'execute_move':           {'byte': 22, 'bit': 0, 'kind': 'bool'},
    'home_command':           {'byte': 22, 'bit': 1, 'kind': 'bool'},
    'pickup_command':         {'byte': 22, 'bit': 2, 'kind': 'bool'},
    'pallet_command':         {'byte': 22, 'bit': 3, 'kind': 'bool'},
    'quarantine_command':     {'byte': 22, 'bit': 4, 'kind': 'bool'},
    'end_effector_command':   {'byte': 22, 'bit': 5, 'kind': 'bool'},
    'speed':                  {'byte': 24, 'kind': 'int'},
    'target_x':               {'byte': 26, 'kind': 'int'},
    'target_y':               {'byte': 28, 'kind': 'int'},
    'target_z':               {'byte': 30, 'kind': 'int'},
}


# ============================================================================
# Vision Handshake State Machine
# ============================================================================

class VisionState(Enum):
    """Vision system state machine states"""
    IDLE = "idle"                    # Waiting for PLC start signal
    REQUESTED = "requested"          # PLC set start=TRUE, waiting for Pi to acknowledge
    PROCESSING = "processing"        # Pi processing vision (busy=TRUE)
    COMPLETED = "completed"          # Pi finished (completed=TRUE), waiting for PLC to clear start


@dataclass
class VisionHandshakeState:
    """Vision handshake state tracking"""
    state: VisionState = VisionState.IDLE
    last_start_bit: bool = False
    processing_thread: Optional[threading.Thread] = None


# ============================================================================
# Write Queue Entry
# ============================================================================

@dataclass
class PLCWrite:
    """Queued PLC write operation.

    Byte mode (default): `data` is written verbatim to DB.offset.
    Bit mode: when `bit` is not None, the worker reads DB.offset fresh,
    sets only that single bit to `bit_value`, and writes the byte back.
    This keeps the Pi from clobbering bits in the same byte that the PLC
    owns (e.g. DB125.DBX0.2 Move_Complete, which is set by ladder).
    """
    db: int
    offset: int
    data: bytearray
    description: str = ""
    bit: Optional[int] = None
    bit_value: Optional[bool] = None


# ============================================================================
# PLC Worker Class
# ============================================================================

class PLCWorker:
    """
    Single-threaded PLC communication worker with clean architecture.

    Architecture principles:
    - One worker thread, one snap7 client
    - Deterministic cycle time (configurable, default 100ms)
    - Batch reads at cycle start from the main DB and camera DB
    - Batch writes at cycle end (coalesced from queue)
    - All app code reads from cache, never touches snap7 client
    - All app code writes via queue, never touches snap7 client
    """

    def __init__(
        self,
        plc_ip: str = '192.168.7.2',
        rack: int = 0,
        slot: int = 1,
        cycle_time_ms: int = 100,
        main_db_config: Optional[Dict[str, Any]] = None,
        camera_db_config: Optional[Dict[str, Any]] = None,
        robot_db_config: Optional[Dict[str, Any]] = None,
        camera_service=None,
        vision_processor_callback=None
    ):
        """
        Initialize PLC worker.

        Args:
            plc_ip: PLC IP address
            rack: PLC rack (0 for S7-1200)
            slot: PLC slot (1 for S7-1200)
            cycle_time_ms: Target cycle time in milliseconds (50-200ms recommended)
            main_db_config: Runtime main DB mapping config
            camera_db_config: Runtime camera DB mapping config
            camera_service: Camera service instance for connected status
            vision_processor_callback: Callback function(cache_snapshot) to process vision
        """
        self.plc_ip = plc_ip
        self.rack = rack
        self.slot = slot
        self.cycle_time_ms = cycle_time_ms
        self.cycle_time_sec = cycle_time_ms / 1000.0
        self.main_db_number = 123
        self.main_db_total_size = 75
        self.main_db_tags = {}
        self.camera_db_number = 124
        self.camera_db_total_size = 2
        self.camera_db_tags = {}
        self.robot_db_number = 125
        self.robot_db_total_size = 32
        self.robot_db_tags = {}

        self.camera_service = camera_service
        self.vision_processor_callback = vision_processor_callback
        self.update_db_configs(main_db_config or {}, camera_db_config or {}, robot_db_config or {})

        # Snap7 client (owned exclusively by worker thread)
        self.client: Optional[snap7.client.Client] = None
        self.connected = False
        self.last_connection_attempt = 0
        self.connection_retry_interval = 5.0  # seconds

        # Shared cache (read by all, written only by worker)
        self.cache_lock = threading.Lock()
        self.cache: Dict[str, Any] = self._create_empty_cache()

        # Write queue (written by all, read only by worker)
        self.write_queue_lock = threading.Lock()
        self.write_queue: List[PLCWrite] = []

        # Vision handshake state
        self.vision_state = VisionHandshakeState()

        # Worker thread control
        self.worker_thread: Optional[threading.Thread] = None
        self.running = False
        self.stop_event = threading.Event()

        # Called with no args whenever the PLC reconnects after a dropout
        self.on_plc_reconnect = None
        self.robot_connected_provider = None
        # DB125.HS handshake block (bytes 32..64): heartbeat + interface version.
        # Optional callable returning {'move_state', 'fail_reason', 'speed_used'};
        # without one the block publishes IDLE / no fault / speed 0.
        self.handshake_status_provider = None
        self._hs_publisher = plc_handshake.HandshakeStatusPublisher()
        self._hs_available = False          # False until the PLC DB is big enough to hold HS
        self._hs_next_probe = 0.0           # monotonic time of the next probe while unavailable
        self._hs_last_read = 0.0
        # Optional callable: returns True/False for camera reachability.
        # When set, overrides the legacy USB-camera isOpened() check below —
        # the production camera is the PoE CAM-W, not a local USB device.
        self.camera_connected_provider = None

        # Statistics
        self.stats = {
            'cycles': 0,
            'read_errors': 0,
            'write_errors': 0,
            'avg_cycle_time_ms': 0.0,
            'max_cycle_time_ms': 0.0,
        }

        # Raw I/O cache — populated by _refresh_raw_io() at IO_READ_INTERVAL_S
        # cadence during the main cycle. Read-only for callers.
        self.io_cache = {
            'inputs': {},
            'outputs': {},
            'analog_inputs': {},
            'timestamp': 0.0,
            'error': None,
        }

        # DB128 Sequence_Flags cache — populated by _refresh_sequence_flags(). Read-only for callers.
        self.seq_flags_cache = {
            'available': False,
            'flags': {},
            'timestamp': 0.0,
            'error': None,
        }
        self._seq_flags_next = 0.0          # monotonic time of the next DB128 read
        self._io_last_read = 0.0

    def update_db_configs(self, main_db_config: Dict[str, Any], camera_db_config: Dict[str, Any], robot_db_config: Dict[str, Any]):
        """Update runtime DB mappings used by the worker."""
        main_db_config = main_db_config or {}
        camera_db_config = camera_db_config or {}
        robot_db_config = robot_db_config or {}
        self.main_db_number = int(main_db_config.get('db_number', 123))
        self.main_db_total_size = max(1, int(main_db_config.get('total_size', 80)))
        self.main_db_tags = self._build_tag_config(main_db_config.get('tags', {}), MAIN_DB_DEFAULTS)
        self.camera_db_number = int(camera_db_config.get('db_number', 124))
        self.camera_db_total_size = max(1, int(camera_db_config.get('total_size', 2)))
        self.camera_db_tags = self._build_tag_config(camera_db_config.get('tags', {}), CAMERA_DB_DEFAULTS)
        self.robot_db_number = int(robot_db_config.get('db_number', 125))
        self.robot_db_total_size = max(32, int(robot_db_config.get('total_size', 32)))
        self.robot_db_tags = self._build_tag_config(robot_db_config.get('tags', {}), ROBOT_DB_DEFAULTS)
        logger.info(
            "Updated PLC mappings: main DB%s size=%s, camera DB%s size=%s, robot DB%s size=%s",
            self.main_db_number,
            self.main_db_total_size,
            self.camera_db_number,
            self.camera_db_total_size,
            self.robot_db_number,
            self.robot_db_total_size,
        )

    def update_connection_settings(self, plc_ip: str, rack: int, slot: int):
        """Update PLC network settings and force the worker to reconnect."""
        new_ip = str(plc_ip or self.plc_ip)
        new_rack = int(rack)
        new_slot = int(slot)
        changed = (
            new_ip != self.plc_ip or
            new_rack != self.rack or
            new_slot != self.slot
        )

        self.plc_ip = new_ip
        self.rack = new_rack
        self.slot = new_slot

        if not changed:
            return

        logger.info(
            "PLC connection settings updated: ip=%s rack=%s slot=%s",
            self.plc_ip,
            self.rack,
            self.slot,
        )

        if self.client:
            try:
                self.client.disconnect()
            except Exception:
                pass

        self.connected = False
        self.last_connection_attempt = 0

    def update_db123_config(self, db123_config: Dict[str, Any]):
        """Backward-compatible shim: update camera mapping from a DB123-style config."""
        self.update_db_configs(
            {'db_number': self.main_db_number, 'total_size': self.main_db_total_size},
            db123_config,
            {'db_number': self.robot_db_number, 'total_size': self.robot_db_total_size}
        )

    def _build_tag_config(self, tags: Dict[str, Any], defaults: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, int]]:
        """Normalize configured DB tag offsets."""
        normalized = {}
        for tag_name, default in defaults.items():
            raw = tags.get(tag_name, {}) if isinstance(tags.get(tag_name, {}), dict) else {}
            entry = {'byte': int(raw.get('byte', default['byte']))}
            if 'bit' in default:
                entry['bit'] = int(raw.get('bit', default['bit']))
            entry['kind'] = default.get('kind')
            if 'width' in default:
                entry['width'] = int(raw.get('width', default['width']))
            normalized[tag_name] = entry
        return normalized

    def _main_bit(self, data: bytearray, tag_name: str, fallback: bool = False) -> bool:
        tag = self.main_db_tags.get(tag_name)
        if not tag or 'bit' not in tag:
            return fallback
        return get_bool(data, tag['byte'], tag['bit'])

    def _main_int(self, data: bytearray, tag_name: str, fallback: int = 0) -> int:
        tag = self.main_db_tags.get(tag_name)
        if not tag:
            return fallback
        return get_int(data, tag['byte'])

    def _main_real(self, data: bytearray, tag_name: str, fallback: float = 0.0) -> float:
        tag = self.main_db_tags.get(tag_name)
        if not tag:
            return fallback
        return get_real(data, tag['byte'])

    def _main_row(self, data: bytearray, tag_name: str) -> List[bool]:
        tag = self.main_db_tags.get(tag_name)
        if not tag:
            return [False, False, False]
        width = max(1, int(tag.get('width', 3)))
        return [get_bool(data, tag['byte'], i) for i in range(width)]

    def _camera_bit(self, data: bytearray, tag_name: str, fallback: bool = False) -> bool:
        tag = self.camera_db_tags.get(tag_name)
        if not tag or 'bit' not in tag:
            return fallback
        return get_bool(data, tag['byte'], tag['bit'])

    def _camera_int(self, data: bytearray, tag_name: str, fallback: int = 0) -> int:
        tag = self.camera_db_tags.get(tag_name)
        if not tag:
            return fallback
        return get_int(data, tag['byte'])

    def _robot_bit(self, data: bytearray, tag_name: str, fallback: bool = False) -> bool:
        tag = self.robot_db_tags.get(tag_name)
        if not tag or 'bit' not in tag:
            return fallback
        return get_bool(data, tag['byte'], tag['bit'])

    def _robot_int(self, data: bytearray, tag_name: str, fallback: int = 0) -> int:
        tag = self.robot_db_tags.get(tag_name)
        if not tag:
            return fallback
        return get_int(data, tag['byte'])

    def _robot_real(self, data: bytearray, tag_name: str, fallback: float = 0.0) -> float:
        tag = self.robot_db_tags.get(tag_name)
        if not tag:
            return fallback
        return get_real(data, tag['byte'])

    def _create_empty_cache(self) -> Dict[str, Any]:
        """Create empty cache structure matching the combined main/camera PLC layout."""
        return {
            # Meta
            'connected': False,
            'last_update': 0.0,
            'cycle_count': 0,

            # HMI & Buttons (byte 0-1)
            'hmi_start': False,
            'hmi_stop': False,
            'hmi_reset': False,
            'fault_reset': False,

            # Camera & Vision
            'camera_start': False,        # READ-ONLY (PLC → Pi)
            'camera_connected': False,
            'camera_busy': False,
            'camera_completed': False,
            'defect_detected': False,
            'reject_command_from_plc': False,
            'yellow_cube_detected': False,
            'purple_cube_detected': False,
            'metal_cube_detected': False,

            # Robot arm PLC DB125
            'db125_connected': False,
            'db125_busy': False,
            'db125_move_complete': False,
            'db125_at_home': False,
            'db125_at_pickup_position': False,
            'db125_at_pallet_position': False,
            'db125_at_quarantine_position': False,
            'db125_gripper_active': False,
            'db125_cycle_complete': False,
            'db125_invalid_target': False,
            'db125_x_position': 0,
            'db125_y_position': 0,
            'db125_z_position': 0,
            'db125_execute_move': False,
            'db125_home_command': False,
            'db125_pickup_command': False,
            'db125_pallet_command': False,
            'db125_quarantine_command': False,
            'db125_end_effector_command': False,
            'db125_speed': 0,
            'db125_target_x': 0,
            'db125_target_y': 0,
            'db125_target_z': 0,
            'db125_any_moving': False,
            'db125_any_overload': False,
            'db125_any_undervoltage': False,
            'db125_any_overtemp': False,
            'db125_max_temperature': 0.0,
            'db125_min_voltage': 0.0,
            'db125_max_load_pct': 0.0,

            # Objects & Counters (byte 34-47)
            'material_type': 0,
            'quarantined_count': 0,
            'defect_count': 0,
            'aluminum_count': 0,
            'steel_count': 0,
            'yellow_count': 0,
            'white_count': 0,

            # Gantry (byte 48-71)
            'gantry_home': False,
            'gantry_busy': False,
            'gantry_move_done': False,
            'gantry_pick_up': False,       # READ-ONLY (PLC → Pi)
            'gantry_place_down': False,    # READ-ONLY (PLC → Pi)
            'gantry_home_command': False,  # READ-ONLY (PLC → Pi)
            'gantry_power_ok': False,
            'gantry_current_position': 0.0,
            'gantry_target_position': 0.0,
            'gantry_velocity': 0.0,
            'gantry_position1': 0.0,
            'gantry_position2': 0.0,
            'gantry_home_error': False,
            'gantry_home_error_fix': False,  # READ-ONLY (PLC → Pi)

            # System (byte 72-75)
            'system_state': 0,
            'system_enable': False,
            'system_safety_ok': False,
            'system_no_faults': False,
            'system_active_fault': False,
            'system_startup_completed': False,
            'quarantine_check': False,
            'cube_in_quarantine': False,
            'inspection_result': 0,
            'inspection_done': False,
            'pickup_location_x': 0,
            'pickup_location_y': 0,
            'pickup_location_z': 0,
            'quarantine_location_x': 0,
            'quarantine_location_y': 0,
            'quarantine_location_z': 0,
            'pallet_home_x': 0,
            'pallet_home_y': 0,
            'pallet_home_z': 0,

            # Pallet (byte 76-85)
            'pallet_row1': [False] * 3,
            'pallet_row2': [False] * 3,
            'pallet_row3': [False] * 3,
            'pallet_row4': [False] * 3,
            'pallet_full': False,

            # HMI Overrides (byte 86-87)
            'conveyor1_override': False,  # READ-ONLY (PLC → Pi)
            'conveyor2_override': False,  # READ-ONLY (PLC → Pi)
            'linear_override': False,     # READ-ONLY (PLC → Pi)
            'confirm_reset': False,
            'robot_enable': False,        # READ-ONLY (PLC → Pi)
        }

    def start(self):
        """Start the PLC worker thread"""
        if self.running:
            logger.warning("PLC worker already running")
            return

        logger.info(f"Starting PLC worker thread (cycle time: {self.cycle_time_ms}ms)")
        self.running = True
        self.stop_event.clear()
        self.worker_thread = threading.Thread(target=self._worker_loop, daemon=True, name="PLCWorker")
        self.worker_thread.start()

    def stop(self):
        """Stop the PLC worker thread"""
        if not self.running:
            return

        logger.info("Stopping PLC worker thread...")
        self.running = False
        self.stop_event.set()

        if self.worker_thread:
            self.worker_thread.join(timeout=5.0)

        if self.client:
            try:
                self.client.disconnect()
            except:
                pass

        logger.info("PLC worker stopped")

    def queue_write(self, db: int, offset: int, data: bytearray, description: str = ""):
        """
        Queue a write operation to be executed in the next PLC cycle.

        This is the ONLY way application code should write to the PLC.
        Never call snap7 client directly.

        Args:
            db: Data block number (usually 123)
            offset: Byte offset
            data: Data to write (bytearray)
            description: Human-readable description for logging
        """
        write = PLCWrite(db=db, offset=offset, data=data, description=description)
        with self.write_queue_lock:
            self.write_queue.append(write)

    def queue_bit_write(self, db: int, byte: int, bit: int, value: bool, description: str = ""):
        """Queue an atomic single-bit write.

        The worker thread does a fresh RMW of the byte at write time so the
        seven other bits in the byte are preserved as the PLC sees them right
        now — no stale cache, no clobber of PLC-owned bits.
        """
        write = PLCWrite(
            db=db, offset=byte, data=bytearray(1),
            description=description, bit=bit, bit_value=bool(value),
        )
        with self.write_queue_lock:
            self.write_queue.append(write)


    def get_cache_snapshot(self) -> Dict[str, Any]:
        """
        Get a thread-safe copy of the current cache.

        This is the ONLY way application code should read PLC data.
        Never call snap7 client directly.

        Returns:
            Deep copy of cache dict
        """
        with self.cache_lock:
            return self.cache.copy()

    def get_cache_value(self, key: str, default=None):
        """Get a single value from cache (thread-safe)"""
        with self.cache_lock:
            return self.cache.get(key, default)

    def queue_vision_result(
        self,
        defect_detected: bool,
        yellow: bool = False,
        white: bool = False,
        steel: bool = False,
        aluminum: bool = False,
    ):
        """
        Helper method for vision callbacks to write results.

        This is the ONLY way vision callbacks should write to PLC.
        Never access worker.client directly!

        Args:
            defect_detected: Defect/reject detected
            yellow/white/steel/aluminum: Cube color flags
        """
        self._pending_vision_result = {
            'defect_detected': defect_detected,
            'yellow': yellow,
            'white': white,
            'steel': steel,
            'aluminum': aluminum,
        }

    def _finalize_vision_result(self):
        """
        Internal: Finalize pending vision result (called from worker thread only).
        Writes the current 2-byte DB124 status/color layout.
        """
        if not hasattr(self, '_pending_vision_result') or self._pending_vision_result is None:
            return

        result = self._pending_vision_result
        self._pending_vision_result = None

        try:
            status_byte_offset = self.camera_db_tags['busy']['byte']
            current_byte = self.client.db_read(self.camera_db_number, status_byte_offset, 1)
            status_byte = bytearray(current_byte)
            set_bool(status_byte, 0, self.camera_db_tags['busy']['bit'], False)
            set_bool(status_byte, 0, self.camera_db_tags['completed']['bit'], True)
            set_bool(status_byte, 0, self.camera_db_tags['defect_detected']['bit'], result['defect_detected'])
            set_bool(status_byte, 0, self.camera_db_tags['yellow_cube_detected']['bit'], result['yellow'])
            set_bool(status_byte, 0, self.camera_db_tags['purple_cube_detected']['bit'], result['white'])
            self.queue_write(self.camera_db_number, status_byte_offset, status_byte, "Vision status")

            metal_byte_offset = self.camera_db_tags['metal_cube_detected']['byte']
            try:
                metal_byte = bytearray(self.client.db_read(self.camera_db_number, metal_byte_offset, 1))
            except Exception:
                metal_byte = bytearray(1)
            set_bool(
                metal_byte,
                0,
                self.camera_db_tags['metal_cube_detected']['bit'],
                bool(result['steel'] or result['aluminum'])
            )
            self.queue_write(self.camera_db_number, metal_byte_offset, metal_byte, "Vision metal status")

            logger.info(
                "Vision result finalized: defect=%s yellow=%s white=%s metal=%s",
                result['defect_detected'],
                result['yellow'],
                result['white'],
                bool(result['steel'] or result['aluminum'])
            )

        except Exception as e:
            logger.error(f"Error finalizing vision result: {e}", exc_info=True)

    def _connect(self) -> bool:
        """Attempt to connect to PLC (called by worker thread only)"""
        current_time = time.time()

        # Rate limiting
        if (current_time - self.last_connection_attempt) < self.connection_retry_interval:
            return self.connected

        self.last_connection_attempt = current_time

        try:
            # Create client if needed
            if self.client is None:
                self.client = snap7.client.Client()

            # Try to connect
            if not self.client.get_connected():
                logger.info(f"Connecting to PLC at {self.plc_ip}...")
                self.client.connect(self.plc_ip, self.rack, self.slot)

            # Verify connection
            if self.client.get_connected():
                if not self.connected:
                    logger.info(f"✅ Connected to PLC at {self.plc_ip}")
                self.connected = True
                return True
            else:
                self.connected = False
                return False

        except Exception as e:
            if self.connected:
                logger.error(f"PLC connection lost: {e}")
            self.connected = False
            return False

    def _drop_client(self):
        """Force the snap7 client into a clean disconnected state."""
        self.connected = False
        try:
            if self.client is not None:
                self.client.disconnect()
        except Exception:
            pass
        finally:
            self.client = None

    def _worker_loop(self):
        """Main worker loop - runs in dedicated thread"""
        logger.info(f"PLC worker loop started (target cycle: {self.cycle_time_ms}ms)")
        _prev_plc_connected = False

        while self.running and not self.stop_event.is_set():
            cycle_start = time.perf_counter()

            try:
                # 1. Check/establish connection
                if not self._connect():
                    _prev_plc_connected = False
                    with self.cache_lock:
                        self.cache['connected'] = False
                    time.sleep(1.0)  # Wait before retry
                    continue

                with self.cache_lock:
                    self.cache['connected'] = True

                # Fire reconnect callback on False→True transition
                if not _prev_plc_connected:
                    self._hs_next_probe = 0.0   # re-probe DB125.HS right away after a reconnect
                    log_event('plc', 'plc_connected',
                              f'PLC reachable at {self.plc_ip}',
                              severity=SEVERITY_INFO, ip=self.plc_ip, rack=self.rack, slot=self.slot)
                    if callable(self.on_plc_reconnect):
                        try:
                            self.on_plc_reconnect()
                        except Exception as _cb_err:
                            logger.warning(f"on_plc_reconnect callback error: {_cb_err}")
                _prev_plc_connected = True

                # 2. BATCH READS - main DB, camera DB, and robot DB
                _t_reads = time.perf_counter()
                try:
                    main_data = self.client.db_read(self.main_db_number, 0, self.main_db_total_size)
                    camera_data = self.client.db_read(self.camera_db_number, 0, self.camera_db_total_size)
                    # Once DB125.HS is known to exist, read it in the SAME request as the
                    # station bits / target (bytes 0..48) so cmd_id is always consistent
                    # with the bits and XYZ the PLC wrote in that scan.
                    robot_read_len = max(self.robot_db_total_size,
                                         plc_handshake.HS_OFFSET + plc_handshake.HS_READ_LEN) \
                        if self._hs_available else self.robot_db_total_size
                    robot_data = self.client.db_read(self.robot_db_number, 0, robot_read_len)
                    self._decode_main_db(main_data)
                    self._decode_camera_db(camera_data)
                    self._decode_robot_db(robot_data)
                    with self.cache_lock:
                        self.cache['last_update'] = time.time()
                        self.cache['cycle_count'] += 1
                except Exception as e:
                    logger.error(f"PLC DB read error: {e}", exc_info=True)
                    self.stats['read_errors'] += 1
                    self._hs_available = False      # re-probe DB125.HS after the reconnect
                    self._hs_next_probe = 0.0
                    if _prev_plc_connected:
                        log_event('plc', 'plc_disconnected',
                                  f'PLC DB read failed at {self.plc_ip}',
                                  severity=SEVERITY_WARN, ip=self.plc_ip, error=str(e))
                    # Mark as disconnected so the reconnect callback fires when reads recover
                    _prev_plc_connected = False
                    self._drop_client()
                    with self.cache_lock:
                        self.cache['connected'] = False
                    time.sleep(0.5)
                    continue
                _t_reads_done = time.perf_counter()

                # 3. UPDATE CAMERA/ROBOT CONNECTED STATUS
                self._update_camera_connected()
                self._update_robot_connected()
                self._update_handshake()
                _t_connstat_done = time.perf_counter()

                # 3b. RAW I/O snapshot — throttled, just for display.
                if time.time() - self._io_last_read >= IO_READ_INTERVAL_S:
                    self._refresh_raw_io()
                    self._io_last_read = time.time()

                # 3c. DB128 Sequence_Flags — throttled, optional (see SEQ_FLAGS_DB).
                if time.monotonic() >= self._seq_flags_next:
                    self._refresh_sequence_flags()

                # 4. VISION HANDSHAKE STATE MACHINE
                self._process_vision_handshake()

                # 5. FINALIZE PENDING VISION RESULTS (if any)
                self._finalize_vision_result()
                _t_vision_done = time.perf_counter()

                # 6. BATCH WRITE - process all queued writes
                with self.write_queue_lock:
                    _write_qlen = len(self.write_queue)
                    _writes_snapshot = list(self.write_queue)
                self._process_write_queue()
                _t_writes_done = time.perf_counter()

                # 6. UPDATE STATS
                cycle_end = time.perf_counter()
                cycle_time_ms = (cycle_end - cycle_start) * 1000.0
                self.stats['cycles'] += 1
                self.stats['avg_cycle_time_ms'] = (
                    (self.stats['avg_cycle_time_ms'] * (self.stats['cycles'] - 1) + cycle_time_ms)
                    / self.stats['cycles']
                )
                self.stats['max_cycle_time_ms'] = max(self.stats['max_cycle_time_ms'], cycle_time_ms)

                # Per-step breakdown for genuinely slow cycles. Baseline at the
                # current 100ms target settles around 150-180ms (reads dominate);
                # warning at 1.5x flooded the log. Use 3x as the "something is
                # wrong" floor — that's the regime where the write queue is
                # saturating and operator-visible latency starts to appear.
                if cycle_time_ms > (self.cycle_time_ms * 3.0):
                    reads_ms = (_t_reads_done - _t_reads) * 1000.0
                    connstat_ms = (_t_connstat_done - _t_reads_done) * 1000.0
                    vision_ms = (_t_vision_done - _t_connstat_done) * 1000.0
                    writes_ms = (_t_writes_done - _t_vision_done) * 1000.0
                    descs = ''
                    if _write_qlen > 0:
                        descs = ' | ' + ', '.join(getattr(w, 'description', '?') or '?' for w in _writes_snapshot)
                    log_event('plc', 'slow_cycle',
                              f'PLC cycle {cycle_time_ms:.0f}ms (target {self.cycle_time_ms}ms)',
                              severity=SEVERITY_WARN,
                              cycle_time_ms=round(cycle_time_ms, 1),
                              target_ms=self.cycle_time_ms,
                              reads_ms=round(reads_ms, 0),
                              connstat_ms=round(connstat_ms, 0),
                              vision_ms=round(vision_ms, 0),
                              writes_ms=round(writes_ms, 0),
                              write_queue_len=_write_qlen,
                              writes=descs.strip(' |'))

                # 7. SLEEP TO MAINTAIN DETERMINISTIC CYCLE TIME
                sleep_time = self.cycle_time_sec - (cycle_end - cycle_start)
                if sleep_time > 0:
                    time.sleep(sleep_time)
                else:
                    # Cycle overrun - no sleep
                    logger.debug(f"PLC cycle overrun by {-sleep_time*1000:.1f}ms")

            except Exception as e:
                logger.error(f"PLC worker loop error: {e}", exc_info=True)
                _prev_plc_connected = False
                self._drop_client()
                with self.cache_lock:
                    self.cache['connected'] = False
                time.sleep(0.5)  # Brief delay before retry

        logger.info("PLC worker loop exited")

    def _decode_main_db(self, data: bytearray):
        """Decode the main PLC DB into cache (called by worker thread only)."""
        with self.cache_lock:
            self.cache['hmi_start'] = self._main_bit(data, 'hmi_start')
            self.cache['hmi_stop'] = self._main_bit(data, 'hmi_stop')
            hmi_reset = self._main_bit(data, 'hmi_reset')
            self.cache['hmi_reset'] = hmi_reset
            fault_reset = self._main_bit(data, 'fault_reset')
            self.cache['fault_reset'] = fault_reset

        # Notify fault manager of hmi_reset state (rising-edge detection inside)
        try:
            from plc_integration import on_hmi_reset
            on_hmi_reset(hmi_reset or fault_reset)   # either reset clears the Pi's Invalid_Target
        except Exception:
            pass

        with self.cache_lock:

            self.cache['material_type'] = self._main_int(data, 'material_type')
            self.cache['quarantined_count'] = self._main_int(data, 'quarantined_count')
            self.cache['defect_count'] = self._main_int(data, 'defect_count')
            self.cache['aluminum_count'] = self._main_int(data, 'aluminum_count')
            self.cache['steel_count'] = self._main_int(data, 'steel_count')
            self.cache['yellow_count'] = self._main_int(data, 'yellow_count')
            self.cache['white_count'] = self._main_int(data, 'white_count')

            self.cache['gantry_home'] = self._main_bit(data, 'gantry_home')
            self.cache['gantry_busy'] = self._main_bit(data, 'gantry_busy')
            self.cache['gantry_move_done'] = self._main_bit(data, 'gantry_move_done')
            self.cache['gantry_pick_up'] = self._main_bit(data, 'gantry_pick_up')
            self.cache['gantry_place_down'] = self._main_bit(data, 'gantry_place_down')
            self.cache['gantry_home_command'] = self._main_bit(data, 'gantry_home_command')
            self.cache['gantry_power_ok'] = self._main_bit(data, 'gantry_power_ok')
            self.cache['gantry_current_position'] = self._main_real(data, 'gantry_current_position')
            self.cache['gantry_target_position'] = self._main_real(data, 'gantry_target_position')
            self.cache['gantry_velocity'] = self._main_real(data, 'gantry_velocity')
            self.cache['gantry_position1'] = self._main_real(data, 'gantry_position1')
            self.cache['gantry_position2'] = self._main_real(data, 'gantry_position2')
            self.cache['gantry_home_error'] = self._main_bit(data, 'gantry_home_error')
            self.cache['gantry_home_error_fix'] = self._main_bit(data, 'gantry_home_error_fix')

            self.cache['system_state'] = self._main_int(data, 'system_state')
            self.cache['system_enable'] = self._main_bit(data, 'system_enable')
            self.cache['system_safety_ok'] = self._main_bit(data, 'system_safety_ok')
            self.cache['system_no_faults'] = self._main_bit(data, 'system_no_faults')
            self.cache['system_active_fault'] = self._main_bit(data, 'system_active_fault')
            self.cache['system_startup_completed'] = self._main_bit(data, 'system_startup_completed')
            self.cache['quarantine_check'] = self._main_bit(data, 'quarantine_check')
            self.cache['cube_in_quarantine'] = self._main_bit(data, 'cube_in_quarantine')
            self.cache['inspection_result'] = self._main_int(data, 'inspection_result')
            self.cache['inspection_done'] = self._main_bit(data, 'inspection_done')
            self.cache['pickup_location_x'] = self._main_int(data, 'pickup_location_x')
            self.cache['pickup_location_y'] = self._main_int(data, 'pickup_location_y')
            self.cache['pickup_location_z'] = self._main_int(data, 'pickup_location_z')
            self.cache['quarantine_location_x'] = self._main_int(data, 'quarantine_location_x')
            self.cache['quarantine_location_y'] = self._main_int(data, 'quarantine_location_y')
            self.cache['quarantine_location_z'] = self._main_int(data, 'quarantine_location_z')
            self.cache['pallet_home_x'] = self._main_int(data, 'pallet_home_x')
            self.cache['pallet_home_y'] = self._main_int(data, 'pallet_home_y')
            self.cache['pallet_home_z'] = self._main_int(data, 'pallet_home_z')

            self.cache['pallet_row1'] = self._main_row(data, 'pallet_row1')
            self.cache['pallet_row2'] = self._main_row(data, 'pallet_row2')
            self.cache['pallet_row3'] = self._main_row(data, 'pallet_row3')
            self.cache['pallet_row4'] = self._main_row(data, 'pallet_row4')
            self.cache['pallet_full'] = self._main_bit(data, 'pallet_full')

            self.cache['conveyor1_override'] = self._main_bit(data, 'conveyor1_override')
            self.cache['conveyor2_override'] = self._main_bit(data, 'conveyor2_override')
            self.cache['linear_override'] = self._main_bit(data, 'linear_override')
            self.cache['confirm_reset'] = self._main_bit(data, 'confirm_reset')
            self.cache['robot_enable'] = self._main_bit(data, 'robot_enable')

    def _decode_camera_db(self, data: bytearray):
        """Decode the camera PLC DB into cache (called by worker thread only)."""
        with self.cache_lock:
            self.cache['camera_start'] = self._camera_bit(data, 'start')
            self.cache['camera_connected'] = self._camera_bit(data, 'connected')
            self.cache['camera_busy'] = self._camera_bit(data, 'busy')
            self.cache['camera_completed'] = self._camera_bit(data, 'completed')
            self.cache['defect_detected'] = self._camera_bit(data, 'defect_detected')
            self.cache['reject_command_from_plc'] = self._camera_bit(data, 'reject_command_from_plc')
            self.cache['yellow_cube_detected'] = self._camera_bit(data, 'yellow_cube_detected')
            self.cache['purple_cube_detected'] = self._camera_bit(data, 'purple_cube_detected')
            self.cache['metal_cube_detected'] = self._camera_bit(data, 'metal_cube_detected')

    def _decode_robot_db(self, data: bytearray):
        """Decode the robot PLC DB into cache (called by worker thread only)."""
        with self.cache_lock:
            self.cache['db125_connected'] = self._robot_bit(data, 'connected')
            self.cache['db125_busy'] = self._robot_bit(data, 'busy')
            self.cache['db125_move_complete'] = self._robot_bit(data, 'move_complete')
            self.cache['db125_at_home'] = self._robot_bit(data, 'at_home')
            self.cache['db125_at_pickup_position'] = self._robot_bit(data, 'at_pickup_position')
            self.cache['db125_at_pallet_position'] = self._robot_bit(data, 'at_pallet_position')
            self.cache['db125_at_quarantine_position'] = self._robot_bit(data, 'at_quarantine_position')
            self.cache['db125_gripper_active'] = self._robot_bit(data, 'gripper_active')
            self.cache['db125_cycle_complete'] = self._robot_bit(data, 'cycle_complete')
            self.cache['db125_invalid_target'] = self._robot_bit(data, 'invalid_target')
            self.cache['db125_x_position'] = self._robot_int(data, 'x_position')
            self.cache['db125_y_position'] = self._robot_int(data, 'y_position')
            self.cache['db125_z_position'] = self._robot_int(data, 'z_position')
            self.cache['db125_execute_move'] = self._robot_bit(data, 'execute_move')
            self.cache['db125_home_command'] = self._robot_bit(data, 'home_command')
            self.cache['db125_pickup_command'] = self._robot_bit(data, 'pickup_command')
            self.cache['db125_pallet_command'] = self._robot_bit(data, 'pallet_command')
            self.cache['db125_quarantine_command'] = self._robot_bit(data, 'quarantine_command')
            self.cache['db125_end_effector_command'] = self._robot_bit(data, 'end_effector_command')
            self.cache['db125_speed'] = self._robot_int(data, 'speed')
            self.cache['db125_target_x'] = self._robot_int(data, 'target_x')
            self.cache['db125_target_y'] = self._robot_int(data, 'target_y')
            self.cache['db125_target_z'] = self._robot_int(data, 'target_z')
            self.cache['db125_any_moving'] = self._robot_bit(data, 'any_moving')
            self.cache['db125_any_overload'] = self._robot_bit(data, 'any_overload')
            self.cache['db125_any_undervoltage'] = self._robot_bit(data, 'any_undervoltage')
            self.cache['db125_any_overtemp'] = self._robot_bit(data, 'any_overtemp')
            self.cache['db125_max_temperature'] = self._robot_real(data, 'max_temperature')
            self.cache['db125_min_voltage'] = self._robot_real(data, 'min_voltage')
            self.cache['db125_max_load_pct'] = self._robot_real(data, 'max_load_pct')
            # DB125.HS comes from the same read when it is known to exist.
            if self._hs_available and len(data) >= plc_handshake.HS_OFFSET + plc_handshake.HS_READ_LEN:
                hs = plc_handshake.parse_block(bytes(data[plc_handshake.HS_OFFSET:]))
                self.cache['db125_hs_available'] = True
                for key, value in hs.items():
                    self.cache[f'db125_hs_{key}'] = value

    def _update_camera_connected(self):
        """Update camera connected status in PLC"""
        try:
            camera_connected = False
            if callable(self.camera_connected_provider):
                # PoE-camera path (production). The provider does its own
                # throttling so this stays cheap on every PLC cycle.
                try:
                    camera_connected = bool(self.camera_connected_provider())
                except Exception as e:
                    logger.debug(f"camera_connected_provider raised: {e}")
                    camera_connected = False
            elif self.camera_service is not None and hasattr(self.camera_service, 'lock') and hasattr(self.camera_service, 'camera'):
                # Legacy USB-camera fallback (kept for when USB is re-enabled).
                with self.camera_service.lock:
                    camera_connected = (
                        self.camera_service.camera is not None
                        and self.camera_service.camera.isOpened()
                    )

            # Only write if changed
            current_status = self.get_cache_value('camera_connected', False)
            if camera_connected != current_status:
                connected_tag = self.camera_db_tags['connected']
                byte_data = bytearray(1)
                try:
                    current_byte = self.client.db_read(self.camera_db_number, connected_tag['byte'], 1)
                    byte_data = bytearray(current_byte)
                except:
                    pass
                set_bool(byte_data, 0, connected_tag['bit'], camera_connected)
                self.queue_write(self.camera_db_number, connected_tag['byte'], byte_data, f"Camera connected={camera_connected}")

        except Exception as e:
            logger.debug(f"Error updating camera connected status: {e}")

    def _update_robot_connected(self):
        """Update robot bridge connected status in PLC."""
        try:
            provider = self.robot_connected_provider
            if not callable(provider):
                return

            robot_connected = bool(provider())
            current_status = self.get_cache_value('db125_connected', False)
            if robot_connected == current_status:
                return

            connected_tag = self.robot_db_tags.get('connected')
            if not connected_tag:
                return

            byte_data = bytearray(1)
            try:
                current_byte = self.client.db_read(self.robot_db_number, connected_tag['byte'], 1)
                byte_data = bytearray(current_byte)
            except Exception:
                pass

            set_bool(byte_data, 0, connected_tag['bit'], robot_connected)
            self.queue_write(
                self.robot_db_number,
                connected_tag['byte'],
                byte_data,
                f"Robot connected={robot_connected}"
            )

        except Exception as e:
            logger.debug(f"Error updating robot connected status: {e}")

    def _update_handshake(self):
        """Publish the Pi heartbeat and interface version to DB125.HS (bytes 34..45)
        and mirror the HS block into the cache as db125_hs_*.

        While not yet known to exist, probe with a separate read every 30 s (an old
        32-byte DB fails the read and is left alone). Once found, the HS block is
        read together with the rest of DB125 in the main cycle read, so this only
        publishes. The Pi only ever writes bytes 34..45, never the PLC-owned
        cmd_id / plc_heartbeat / use_handshake.
        """
        now = time.monotonic()
        if not self._hs_available:
            if now < self._hs_next_probe:
                return
            try:
                hs = plc_handshake.parse_block(
                    self.client.db_read(self.robot_db_number, plc_handshake.HS_OFFSET, plc_handshake.HS_READ_LEN))
            except Exception:
                self._hs_next_probe = now + 30.0
                with self.cache_lock:
                    self.cache['db125_hs_available'] = False
                return
            logger.info(f"DB{self.robot_db_number}.HS found; publishing heartbeat (interface v{plc_handshake.IF_VERSION})")
            self._hs_available = True
            with self.cache_lock:
                self.cache['db125_hs_available'] = True
                for key, value in hs.items():
                    self.cache[f'db125_hs_{key}'] = value

        status = {}
        provider = self.handshake_status_provider
        if callable(provider):
            try:
                status = provider() or {}
            except Exception as e:
                logger.debug(f"handshake status provider error: {e}")
        block = self._hs_publisher.next_block(
            move_state=int(status.get('move_state', plc_handshake.MOVE_IDLE)),
            fail_reason=int(status.get('fail_reason', plc_handshake.FAIL_NONE)),
            speed_used=int(status.get('speed_used', 0)),
            # ack_id is 0 unless the handshake machine is active (provider supplies it),
            # so the PLC's FAILED / ack-timeout checks stay inert in legacy mode.
            ack_id=int(status.get('ack_id', 0)),
        )
        if block is not None:
            self.queue_write(self.robot_db_number, plc_handshake.STATUS_OFFSET,
                             bytearray(block), f"HS heartbeat={self._hs_publisher.heartbeat}")

    def _process_vision_handshake(self):
        """
        Implement proper vision handshake state machine.

        State transitions:
        IDLE → REQUESTED: PLC sets camera_start=TRUE
        REQUESTED → PROCESSING: Pi sets busy=TRUE, starts vision processing
        PROCESSING → COMPLETED: Pi finishes, sets completed=TRUE, busy=FALSE
        COMPLETED → IDLE: PLC clears camera_start=FALSE, Pi clears completed=FALSE
        """
        current_start = self.get_cache_value('camera_start', False)
        current_busy = self.get_cache_value('camera_busy', False)
        current_completed = self.get_cache_value('camera_completed', False)

        state = self.vision_state.state
        last_start = self.vision_state.last_start_bit

        # State machine
        if state == VisionState.IDLE:
            if current_start and not last_start:
                # Rising edge on start bit - PLC is requesting vision
                logger.info("📸 Vision IDLE → REQUESTED (PLC set start=TRUE)")
                self.vision_state.state = VisionState.REQUESTED

        elif state == VisionState.REQUESTED:
            # Pi should acknowledge and start processing
            if not current_busy:
                logger.info("📸 Vision REQUESTED → PROCESSING (Pi setting busy=True)")
                self._queue_vision_status(busy=True, completed=False)
                self.vision_state.state = VisionState.PROCESSING

                # Launch vision processing in background
                if self.vision_processor_callback:
                    cache_snapshot = self.get_cache_snapshot()
                    self.vision_state.processing_thread = threading.Thread(
                        target=self.vision_processor_callback,
                        args=(cache_snapshot, self),
                        daemon=True,
                        name="VisionProcessor"
                    )
                    self.vision_state.processing_thread.start()

        elif state == VisionState.PROCESSING:
            # Check if vision completed (callback should have set completed=TRUE)
            if current_completed and not current_busy:
                logger.info("📸 Vision PROCESSING → COMPLETED (Pi set completed=TRUE)")
                self.vision_state.state = VisionState.COMPLETED

        elif state == VisionState.COMPLETED:
            # Wait for PLC to clear start bit
            if not current_start and last_start:
                # Falling edge on start bit - PLC acknowledged completion
                logger.info("📸 Vision COMPLETED → IDLE (PLC cleared start=FALSE)")
                self._queue_vision_status(busy=False, completed=False)
                self.vision_state.state = VisionState.IDLE

        self.vision_state.last_start_bit = current_start

    def _queue_vision_status(self, busy: bool, completed: bool):
        """Queue a vision status update (busy/completed bits)"""
        status_tag = self.camera_db_tags['busy']
        try:
            current_byte = self.client.db_read(self.camera_db_number, status_tag['byte'], 1)
            byte_data = bytearray(current_byte)
        except:
            byte_data = bytearray(1)

        set_bool(byte_data, 0, self.camera_db_tags['busy']['bit'], busy)
        set_bool(byte_data, 0, self.camera_db_tags['completed']['bit'], completed)

        self.queue_write(self.camera_db_number, status_tag['byte'], byte_data, f"Vision busy={busy}, completed={completed}")

    def _process_write_queue(self):
        """Process all queued writes in batch (called by worker thread only)"""
        # Get all pending writes
        with self.write_queue_lock:
            writes = self.write_queue.copy()
            self.write_queue.clear()

        if not writes:
            return

        # Execute each write
        for write in writes:
            try:
                if write.bit is not None:
                    # Atomic bit write: read the byte fresh, flip just our bit,
                    # write it back. Preserves any PLC-owned bits in the byte.
                    current = self.client.db_read(write.db, write.offset, 1)
                    buf = bytearray(current)
                    set_bool(buf, 0, write.bit, bool(write.bit_value))
                    self.client.db_write(write.db, write.offset, buf)
                    if write.description:
                        logger.debug(f"✍️ PLC bit write: DB{write.db}.DBX{write.offset}.{write.bit}={write.bit_value} - {write.description}")
                else:
                    self.client.db_write(write.db, write.offset, write.data)
                    if write.description:
                        logger.debug(f"✍️ PLC write: DB{write.db}.{write.offset} - {write.description}")
            except Exception as e:
                logger.error(f"PLC write error DB{write.db}.{write.offset}: {e}")
                self.stats['write_errors'] += 1
                self._drop_client()
                break

    def get_stats(self) -> Dict[str, Any]:
        """Get worker statistics"""
        return self.stats.copy()

    def _refresh_raw_io(self):
        """Read %I and %Q directly from the PE / PA areas and decode into
        named bits + analog words. Lives off the main cycle thread (snap7
        isn't thread-safe), throttled to IO_READ_INTERVAL_S. Errors are
        swallowed and surfaced via io_cache['error'] so a hiccup here
        doesn't stop the DB reads in the same cycle.
        """
        try:
            pe_digital = self.client.read_area(snap7.types.Areas.PE, 0, 0, PE_DIGITAL_BYTES)
            pa_digital = self.client.read_area(snap7.types.Areas.PA, 0, 0, PA_DIGITAL_BYTES)
            pe_analog  = self.client.read_area(snap7.types.Areas.PE, 0, PE_ANALOG_START, PE_ANALOG_BYTES)

            inputs = {}
            for byte_idx in range(PE_DIGITAL_BYTES):
                for bit_idx in range(8):
                    key = f"I{byte_idx}.{bit_idx}"
                    inputs[key] = bool(get_bool(pe_digital, byte_idx, bit_idx))

            outputs = {}
            for byte_idx in range(PA_DIGITAL_BYTES):
                for bit_idx in range(8):
                    key = f"Q{byte_idx}.{bit_idx}"
                    outputs[key] = bool(get_bool(pa_digital, byte_idx, bit_idx))

            analog_inputs = {
                'IW64': int(get_int(pe_analog, 0)),
                'IW66': int(get_int(pe_analog, 2)),
            }

            self._log_io_changes(inputs, outputs)

            self.io_cache = {
                'inputs': inputs,
                'outputs': outputs,
                'analog_inputs': analog_inputs,
                'timestamp': time.time(),
                'error': None,
            }
        except Exception as e:
            self.io_cache['error'] = str(e)
            self.io_cache['timestamp'] = time.time()
            logger.debug(f"raw I/O read failed: {e}")

    def _refresh_sequence_flags(self):
        """Read DB128 Sequence_Flags (worker thread only). A failure (e.g. the DB is not on the
        PLC yet) marks it unavailable and backs off SEQ_FLAGS_RETRY_S; it never drops the
        connection or affects the main DB reads."""
        snap7_log = logging.getLogger('snap7.common')
        was_disabled = snap7_log.disabled
        snap7_log.disabled = True       # snap7 logs every failed read at ERROR; we log once below
        try:
            data = self.client.db_read(SEQ_FLAGS_DB, 0, SEQ_FLAGS_BYTES)
            snap7_log.disabled = was_disabled
            flags = {name: bool(get_bool(data, byte, bit)) for name, (byte, bit) in SEQ_FLAG_BITS.items()}
            if not self.seq_flags_cache.get('available'):
                logger.info(f"DB{SEQ_FLAGS_DB} Sequence_Flags found; reading every {SEQ_FLAGS_READ_INTERVAL_S}s")
            self.seq_flags_cache = {'available': True, 'flags': flags,
                                    'timestamp': time.time(), 'error': None}
            self._seq_flags_next = time.monotonic() + SEQ_FLAGS_READ_INTERVAL_S
        except Exception as e:
            snap7_log.disabled = was_disabled
            if self.seq_flags_cache.get('available') or self.seq_flags_cache.get('error') is None:
                logger.info(f"DB{SEQ_FLAGS_DB} Sequence_Flags not readable ({e}); retrying every {SEQ_FLAGS_RETRY_S:.0f}s")
            self.seq_flags_cache = {'available': False, 'flags': {},
                                    'timestamp': time.time(), 'error': str(e)}
            self._seq_flags_next = time.monotonic() + SEQ_FLAGS_RETRY_S

    def get_sequence_flags(self) -> Dict[str, Any]:
        """Copy of the DB128 Sequence_Flags cache, with the DB number and bit map for display."""
        snap = dict(self.seq_flags_cache)
        snap['flags'] = dict(snap.get('flags') or {})
        snap['db_number'] = SEQ_FLAGS_DB
        snap['layout'] = {name: f"{byte}.{bit}" for name, (byte, bit) in SEQ_FLAG_BITS.items()}
        return snap

    def _log_io_changes(self, inputs: Dict[str, bool], outputs: Dict[str, bool]):
        """Write one 'io' event per digital input/output that changed since the last
        poll, plus one when the sequence state (DB123 System.State) changes. Each event
        carries the current state, so the events log shows e.g. 'I0.7 Light Sensor 3 ON
        (state 9)'. The first poll after (re)connect only records the baseline.
        Polled every IO_READ_INTERVAL_S, so a pulse shorter than that can be missed."""
        state = int(self.get_cache_value('system_state', 0) or 0)
        prev_in = self.io_cache.get('inputs') or {}
        prev_out = self.io_cache.get('outputs') or {}
        prev_state = getattr(self, '_io_log_state', None)
        self._io_log_state = state
        if prev_state is not None and state != prev_state:
            log_event('io', 'state_change', f"sequence state {prev_state} -> {state}",
                      state=state, previous=prev_state)
        for current, previous, names in ((inputs, prev_in, RAW_INPUT_NAMES),
                                         (outputs, prev_out, RAW_OUTPUT_NAMES)):
            if not previous:
                continue
            for key, value in current.items():
                if key in IO_LOG_SKIP or key not in names:
                    continue
                if previous.get(key) is not None and previous.get(key) != value:
                    log_event('io', 'change',
                              f"{key} {names[key]} {'ON' if value else 'OFF'} (state {state})",
                              address=key, name=names[key], value=value, state=state)

    def get_io_snapshot(self) -> Dict[str, Any]:
        """Return a shallow copy of the cached raw I/O snapshot, decorated with
        TIA-project tag names so the HMI can show 'EStop Channel 1' alongside
        '%I0.0' without baking the name table into the frontend.
        """
        snap = {
            'inputs': dict(self.io_cache.get('inputs', {})),
            'outputs': dict(self.io_cache.get('outputs', {})),
            'analog_inputs': dict(self.io_cache.get('analog_inputs', {})),
            'timestamp': self.io_cache.get('timestamp', 0.0),
            'error': self.io_cache.get('error'),
            'input_names': RAW_INPUT_NAMES,
            'output_names': RAW_OUTPUT_NAMES,
            'analog_names': RAW_ANALOG_NAMES,
        }
        return snap
