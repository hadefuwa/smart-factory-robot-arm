"""
Smart Factory Backend
Flask API with WebSocket support for real-time PLC monitoring
"""

from flask import Flask, jsonify, request, send_from_directory, Response, abort, make_response
from flask_socketio import SocketIO, emit
from flask_cors import CORS
import logging
import math
import os
import time
import socket
import subprocess
import threading
import json
import re
import subprocess
import sys
import cv2
import numpy as np
import requests
import base64
import websocket
from bs4 import BeautifulSoup
from typing import Dict, List, Optional, Any
from datetime import datetime
import struct
import snap7.util
import plc_integration
from plc_integration import queue_plunger_active
import plc_end_effector as _plc_ee
from plc_integration import init_plc_worker, PLCClientCompatWrapper, get_plc_cache, queue_vision_result, queue_invalid_target, queue_robot_status, queue_robot_faults, queue_robot_position, queue_cube_detection_bits, queue_defect_detected, get_plc_io_snapshot, write_main_db_bit
from event_logger import log_event, read_recent_events, SEVERITY_INFO, SEVERITY_WARN, SEVERITY_ERROR
from camera_service import CameraService
import poe_vision_service
import defect_detector
# DISABLED: Digital twin import commented out to reduce CPU usage
# from digital_twin_stream_service import DigitalTwinStreamService, PLAYWRIGHT_AVAILABLE

# Configure logging to both console and file with rotation
from logging.handlers import RotatingFileHandler

log_dir = os.path.dirname(os.path.abspath(__file__))
log_file = os.path.join(log_dir, 'debug.log')

# Create rotating file handler (max 100MB, keep 3 backups)
file_handler = RotatingFileHandler(
    log_file,
    mode='a',
    maxBytes=100*1024*1024,  # 100MB
    backupCount=3
)
file_handler.setLevel(logging.WARNING)  # Reduced from DEBUG to WARNING
file_formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
file_handler.setFormatter(file_formatter)

# Create console handler
console_handler = logging.StreamHandler()
console_handler.setLevel(logging.INFO)
console_formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
console_handler.setFormatter(console_formatter)

# Configure root logger
root_logger = logging.getLogger()
root_logger.setLevel(logging.WARNING)  # Reduced from DEBUG to WARNING
root_logger.addHandler(file_handler)
root_logger.addHandler(console_handler)

# Silence noisy loggers
logging.getLogger('werkzeug').setLevel(logging.WARNING)  # Flask HTTP request logging
logging.getLogger('snap7').setLevel(logging.WARNING)  # Snap7 debug logging
logging.getLogger('snap7.client').setLevel(logging.WARNING)  # Snap7 client debug logging

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)  # Keep main app logger at INFO
logger.info(f"Logging to file: {log_file} (WARNING level, max 100MB, 3 backups)")

# Directory for saving counter images
COUNTER_IMAGES_DIR = os.path.expanduser('~/counter_images')
COUNTER_POSITIONS_FILE = os.path.join(COUNTER_IMAGES_DIR, 'counter_positions.json')
COUNTER_DEFECTS_FILE = os.path.join(COUNTER_IMAGES_DIR, 'counter_defects.json')
BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_CONFIG_PATH = os.path.join(BACKEND_DIR, 'config.json')
LOCAL_CONFIG_DIR = os.path.expanduser('~/.sf2')
LOCAL_CONFIG_PATH = os.path.join(LOCAL_CONFIG_DIR, 'config.local.json')

# Track last save time for each counter (to enforce 15-second interval)
counter_last_save_time = {}  # counter_number -> timestamp

# Create directory if it doesn't exist
os.makedirs(COUNTER_IMAGES_DIR, exist_ok=True)

def cleanup_all_counter_images():
    """Delete all counter images - only call this when 16 counters have been detected"""
    try:
        if os.path.exists(COUNTER_IMAGES_DIR):
            deleted_count = 0
            for filename in os.listdir(COUNTER_IMAGES_DIR):
                if filename.startswith('counter_') and filename.endswith('.jpg'):
                    filepath = os.path.join(COUNTER_IMAGES_DIR, filename)
                    try:
                        os.remove(filepath)
                        deleted_count += 1
                    except Exception as e:
                        logger.warning(f"Failed to delete {filename}: {e}")
            if deleted_count > 0:
                logger.info(f"Cleaned up {deleted_count} counter images (16 counters detected)")
    except Exception as e:
        logger.error(f"Error cleaning up counter images: {e}")

def count_existing_counter_images() -> int:
    """Count how many unique counter images exist"""
    try:
        if not os.path.exists(COUNTER_IMAGES_DIR):
            return 0
        counter_numbers = set()
        for filename in os.listdir(COUNTER_IMAGES_DIR):
            if filename.startswith('counter_') and filename.endswith('.jpg'):
                parts = filename.split('_')
                if len(parts) >= 2:
                    try:
                        counter_numbers.add(int(parts[1]))
                    except ValueError:
                        pass
        return len(counter_numbers)
    except Exception as e:
        logger.error(f"Error counting counter images: {e}")
        return 0

# Delete all counter images on startup for a fresh start
existing_counter_count = count_existing_counter_images()
if existing_counter_count > 0:
    logger.info(f"Found {existing_counter_count} counter images - cleaning up on startup")
    cleanup_all_counter_images()
else:
    logger.info("No counter images found - starting fresh")

# Also clean up counter positions file on startup
try:
    if os.path.exists(COUNTER_POSITIONS_FILE):
        os.remove(COUNTER_POSITIONS_FILE)
        logger.info("Cleaned up counter positions file on startup")
except Exception as e:
    logger.warning(f"Error cleaning up counter positions file: {e}")

logger.info(f"Counter images will be saved to: {COUNTER_IMAGES_DIR}")

# Global counter tracking - tracks the highest counter number ever assigned
# This ensures counters keep their numbers even when they move off-screen
_counter_tracker = {'max_counter_number': 0}

# Reset counter tracker to start fresh (after definition)
_counter_tracker['max_counter_number'] = 0
logger.info("Counter tracker reset to 0 on startup")

def get_next_counter_number() -> int:
    """Get the next available counter number, incrementing sequentially"""
    # Simply increment from the tracker (don't check existing images to avoid jumps)
    _counter_tracker['max_counter_number'] += 1
    
    # Safety cap: reset if somehow we exceed 20 (shouldn't happen with proper cleanup)
    if _counter_tracker['max_counter_number'] > 20:
        logger.warning(f"Counter tracker exceeded 20 ({_counter_tracker['max_counter_number']}), resetting to 0")
        _counter_tracker['max_counter_number'] = 0
        _counter_tracker['max_counter_number'] += 1
    
    return _counter_tracker['max_counter_number']

def get_max_counter_number() -> int:
    """Get the maximum counter number that has been assigned"""
    return _counter_tracker['max_counter_number']

def initialize_counter_tracker():
    """Initialize counter tracker - start fresh since images are deleted on startup"""
    # Don't check existing images - start from 0 since we delete images on startup
    # This ensures sequential numbering: 1, 2, 3, 4, etc.
    _counter_tracker['max_counter_number'] = 0
    logger.info("Initialized counter tracker: starting from 0 (images deleted on startup)")

# Initialize counter tracker on startup
initialize_counter_tracker()

# Initialize Flask app - use absolute path so it works regardless of CWD
_BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
_FRONTEND_DIR = os.path.normpath(os.path.join(_BACKEND_DIR, '..', 'frontend'))
app = Flask(__name__, static_folder=_FRONTEND_DIR)

app.config['SECRET_KEY'] = 'your-secret-key-here'
CORS(app)

# OEE / production logger: /api/oee/summary, /api/oee/trend, /api/oee/events
import oee_logger
oee_logger.register_routes(app)

# Initialize SocketIO
socketio = SocketIO(app, cors_allowed_origins="*", async_mode='threading')

# Initialize clients
plc_client = None  # Will be None if snap7 fails
camera_service = None

# When False, all colour-detection vision cycles are suppressed (e.g. PoE CAM mode active)
vision_detection_enabled = True

# Latest PoE YOLO detection result (held in memory for the annotated-image endpoint)
_poe_latest_result = None
_poe_latest_lock   = threading.Lock()

# Backend YOLO detection loop state — see start_poe_detection_loop().
# The loop owns the M5Stack camera's single-client HTTP slot; all PoE camera
# routes (/api/poe-vision/detect, /api/poe-camera/capture, /api/poe-vision/
# annotated) read from these caches rather than touching the camera directly.
_poe_loop_lock         = threading.Lock()
_poe_loop_result       = None      # JSON-serialisable dict from poe_vision_service.detect_cubes
_poe_loop_raw_jpeg     = None      # bytes — last raw frame from the camera (for /capture)
_poe_loop_anno_jpeg    = None      # bytes — last annotated frame (for /annotated)
_poe_loop_thread       = None
_poe_loop_pause_until  = 0.0       # epoch seconds; loop sleeps while now() < this
POE_LOOP_INTERVAL_S    = 1.0       # one detection every 1 second
POE_DEBOUNCE_CYCLES    = 3         # consecutive cycles required before PLC bits change

# Debounce state — counts consecutive cycles where each class (or None) was
# the loop's dominant. The "confirmed" dominant only updates once a class
# has held that position for POE_DEBOUNCE_CYCLES in a row, which kills the
# single-cycle false-metal blips without slowing down real detections too
# much. None is a valid key — same idea on the way back to "no cube".
_poe_dominant_streak = {'yellow_cube': 0, 'purple_cube': 0, 'metal_cube': 0, None: 0}
_poe_confirmed_dominant = None

# Shared state between the frame-pump thread and the inference thread.
# The pump owns the M5Stack's single-client HTTP slot and pushes the latest
# cropped+unmasked frame here; the inference thread snapshots it, masks +
# runs YOLO, and writes the resulting detections back. The pump then
# overlays those (potentially stale by up to ~POE_LOOP_INTERVAL_S) on every
# fresh raw frame it caches — so the HMI stream visually updates at pump
# cadence (~3-5 Hz) while detection accuracy stays identical to the old
# single-threaded loop.
_poe_frame_lock         = threading.Lock()
_poe_latest_unmasked    = None      # numpy BGR array, cropped, no mask applied
_poe_latest_detections  = []        # last detection list from inference thread
_poe_pump_thread        = None

# Mirrors the exact value _defect_watcher_loop is currently writing to
# DB124.DBX0.4. The pump's on-stream REJECT banner reads this instead of
# re-deriving "sensor present + no detections" itself, so the operator
# never sees a REJECT banner for a frame the debounce already filtered
# out — the banner and the actual PLC bit always agree.
_defect_bit_active      = False

# Rolling defect-% buffer per class. Smooths frame-to-frame flutter
# from the histogram + convex-hull defect detector. Used in
# _poe_detection_loop. 5 frames at the 1 Hz YOLO cycle = a 5-second
# moving average — long enough to absorb single-frame noise without
# masking real contamination that lasts more than 2-3 frames.
DEFECT_SMOOTH_WINDOW    = 5
_defect_pct_history     = {}        # class_name -> list[float]


def _cached_mjpeg_generator(get_jpeg, idle_sleep_s: float = 0.1, keepalive_max_s: float = 5.0):
    """Yield multipart/x-mixed-replace frames from a cached-jpeg getter.

    Used by /api/poe-camera/capture?stream=1 and /api/poe-vision/annotated?
    stream=1 to feed the PLC HMI a continuous stream without competing with
    the detection loop for the M5Stack's single-client HTTP slot — both
    just push whatever the loop has already pulled and cached.

    Pushes only when the cache changes, but emits a keep-alive re-send of
    the last frame at least every keepalive_max_s seconds so Siemens HMI
    iframes don't time out mid-stream when nothing has changed.
    """
    last_id = None
    last_jpeg = None
    last_emit = 0.0
    while True:
        jpeg = get_jpeg()
        now = time.time()
        if jpeg is not None and id(jpeg) != last_id:
            last_id = id(jpeg)
            last_jpeg = jpeg
            last_emit = now
            yield (b'--frame\r\n'
                   b'Content-Type: image/jpeg\r\n'
                   + f'Content-Length: {len(jpeg)}\r\n\r\n'.encode('ascii')
                   + jpeg + b'\r\n')
        elif last_jpeg is not None and (now - last_emit) >= keepalive_max_s:
            last_emit = now
            yield (b'--frame\r\n'
                   b'Content-Type: image/jpeg\r\n'
                   + f'Content-Length: {len(last_jpeg)}\r\n\r\n'.encode('ascii')
                   + last_jpeg + b'\r\n')
        time.sleep(idle_sleep_s)


def _mjpeg_response(generator):
    """Wrap an MJPEG generator with HMI-friendly headers (CORS, no-cache,
    X-Accel-Buffering off, iframe-embeddable). Mirrors the legacy headers."""
    response = Response(generator, mimetype='multipart/x-mixed-replace; boundary=frame')
    response.headers['X-Frame-Options'] = 'ALLOWALL'
    response.headers['Access-Control-Allow-Origin'] = '*'
    response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate, max-age=0'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Expires'] = '0'
    response.headers['X-Accel-Buffering'] = 'no'
    return response

# RobotArmv3 Pi service bridge state (Flask -> Pi WebSocket)
robot_arm_bridge_lock = threading.Lock()
robot_arm_bridge_state = {
    'ws': None,
    'connected': False,
    'host': None,
    'port': None,
    'last_error': None,
    'last_status': None
}
ROBOT_ARM_BRIDGE_DEFAULT_HOST = os.getenv('ROBOT_ARM_BRIDGE_HOST', '127.0.0.1')
ROBOT_ARM_BRIDGE_DEFAULT_PORT = int(os.getenv('ROBOT_ARM_BRIDGE_PORT', '8090'))
DEFAULT_TCP_DOWN_ORIENTATION = {'x': 0.0, 'y': 0.0, 'z': -1.0}  # Available for explicit opt-in only — no longer applied by default (see kinematics opt-in change).
DEFAULT_ROBOT_ARM_DIMENSIONS = {
    'joints': [
        {
            'joint': 1, 'name': 'joint1_base_yaw',
            'originMm': {'x': 0.0, 'y': 0.0, 'z': 122.0},
            'rpyDeg': {'roll': 0.0, 'pitch': 0.0, 'yaw': 0.0},
            'axis': {'x': 0.0, 'y': 0.0, 'z': 1.0},
            'zeroOffsetDegrees': 0.0,
            'limits': {'lowerDegrees': -180.0, 'upperDegrees': 180.0, 'effort': 10.0, 'velocity': 2.0}
        },
        {
            'joint': 2, 'name': 'joint2_shoulder_pitch',
            'originMm': {'x': 0.0, 'y': 0.0, 'z': 0.0},
            'rpyDeg': {'roll': 0.0, 'pitch': 0.0, 'yaw': 0.0},
            'axis': {'x': 0.0, 'y': 1.0, 'z': 0.0},
            'zeroOffsetDegrees': -90.0,
            'limits': {'lowerDegrees': -90.0, 'upperDegrees': 90.0, 'effort': 10.0, 'velocity': 2.0}
        },
        {
            'joint': 3, 'name': 'joint3_elbow_pitch',
            'originMm': {'x': 161.78, 'y': 0.0, 'z': 0.0},
            'rpyDeg': {'roll': 0.0, 'pitch': 0.0, 'yaw': 0.0},
            'axis': {'x': 0.0, 'y': -1.0, 'z': 0.0},
            'zeroOffsetDegrees': 0.0,
            'limits': {'lowerDegrees': -100.0, 'upperDegrees': 100.0, 'effort': 10.0, 'velocity': 2.0}
        },
        {
            'joint': 4, 'name': 'joint4_wrist_roll',
            'originMm': {'x': 148.2, 'y': 0.0, 'z': 0.0},
            'rpyDeg': {'roll': 0.0, 'pitch': 0.0, 'yaw': 0.0},
            'axis': {'x': 1.0, 'y': 0.0, 'z': 0.0},
            'zeroOffsetDegrees': 0.0,
            'limits': {'lowerDegrees': -180.0, 'upperDegrees': 180.0, 'effort': 5.0, 'velocity': 3.0}
        },
        {
            'joint': 5, 'name': 'joint5_wrist_pitch',
            'originMm': {'x': 30.0, 'y': 0.0, 'z': 0.0},
            'rpyDeg': {'roll': 0.0, 'pitch': 0.0, 'yaw': 0.0},
            'axis': {'x': 0.0, 'y': 1.0, 'z': 0.0},
            'zeroOffsetDegrees': 0.0,
            'limits': {'lowerDegrees': -90.0, 'upperDegrees': 90.0, 'effort': 5.0, 'velocity': 3.0}
        },
        {
            'joint': 6, 'name': 'joint6_wrist_yaw',
            'originMm': {'x': 42.0, 'y': 0.0, 'z': 0.0},
            'rpyDeg': {'roll': 0.0, 'pitch': 0.0, 'yaw': 0.0},
            'axis': {'x': 0.0, 'y': 0.0, 'z': 1.0},
            'zeroOffsetDegrees': 0.0,
            'limits': {'lowerDegrees': -180.0, 'upperDegrees': 180.0, 'effort': 5.0, 'velocity': 3.0}
        }
    ],
    'tcp': {
        'offsetMm': {'x': 83.0, 'y': 0.0, 'z': 0.0},
        'toolAxisLocal': {'x': 1.0, 'y': 0.0, 'z': 0.0}
    }
}

# ── PLC Auto-Move Background Thread ──────────────────────────────────────────
# This mirrors the plcAutoTick() JavaScript function in robot-arm-v3-page.js.
# It runs all the time so the arm responds to PLC commands even when nobody
# has robot-arm.html open.
#
# To avoid double-moves when the browser page IS open (the JS handles it too),
# the thread checks robot_arm_ui_last_poll_time. If the browser called
# /api/robot-arm/status recently (within 3 seconds), we stand aside and let
# the JavaScript handle it. When the page is closed the JS stops polling so
# after 3 seconds of silence this thread takes over automatically.
robot_arm_ui_last_poll_time = 0.0   # updated by /api/robot-arm/status handler
plc_auto_backend_state = {
    'last_sent_target_key': None,   # "x|y|z|speed" of the last move we sent
    'move_in_flight': False,        # True while we are waiting for a move reply
    'last_sent_at': 0.0,            # time.time() of the last PLC target send attempt
    'active_target_key': None,      # Same-key motion currently in progress
    'active_target_set_at': 0.0,    # When active_target_key was set (for stale-target timeout)
    'consecutive_errors': 0,        # Count of back-to-back failed sends (reset on success/target change)
    'error_backoff_until': 0.0,     # Skip sends until this timestamp (exponential, capped)
    'gated_reason': None,           # None when loop is active; 'no_command' / 'dead_bus' when skipping
    'no_command_since': 0.0,        # time.time() when we first saw zero command bits (0 = currently commanded)
    'route': None,                  # Planned waypoints for the current PLC target (see _next_route_waypoint)
}
# cmd_id / ack_id handshake with the PLC (DB125.HS). Only used while the PLC's
# use_handshake bit is TRUE; see plc_handshake.py and docs/robot_arm_db125_plan.md.
import plc_handshake as _plc_hs
plc_handshake_machine = _plc_hs.HandshakeMachine()
PLC_AUTO_TARGET_TOLERANCE_MM = 5
PLC_AUTO_RESEND_INTERVAL_S = 2.0
BRIDGE_BUSY_RETRY_S = 0.2                 # bridge says "a linear path is already running": retry this soon
BRIDGE_BUSY_GIVE_UP_S = 10.0              # ...and treat it as a real error after this long
PLC_AUTO_ERROR_BACKOFF_BASE_S = 2.0      # First-failure backoff
PLC_AUTO_ERROR_BACKOFF_MAX_S = 30.0      # Cap so we still recover when the arm comes back
# How long we wait for an in-progress move to reach its target before declaring it stale.
# Must exceed the Node bridge's STALL_TIMEOUT_MS (default 8s) plus some slack, so a
# normal stall response from the bridge reaches us before this timer fires.
PLC_AUTO_ACTIVE_TARGET_TIMEOUT_S = 15.0
# Debounce for the 'no_command' gate: how long every command bit must stay
# FALSE before we actually engage the gate. The PLC ladder often has a brief
# window (a few scan cycles) between clearing one command bit and setting the
# next as it advances through pickup → home → pallet → home → quarantine.
# Without a grace period, that window clears active_target_key mid-motion.
PLC_AUTO_NO_COMMAND_GRACE_S = 1.0

# Obstacle-avoidance home waypoint: route every PLC move through here first,
# unless the arm is already at home or already at the final target. This was
# removed for the old arm once its PLC ladder started sequencing home hops
# itself (commit 513f1ba), but the new RobotArmv3 arm/ladder has no such
# sequencing yet, and a direct point-to-point joint move faulted every servo
# simultaneously going straight from home toward quarantine (2026-09-09) —
# this arm has no collision-free-path guarantee between arbitrary poses, so
# routing via a known-clear waypoint is a real safety requirement, not
# optional tuning. Coordinates are this arm's actual measured home pose
# (hand-positioned, read back via forward kinematics), not the old arm's.
#
# Taught positions, hand-guided on 2026-10-28 on Ben's 013a1a9 URDF (mount-face
# TCP, no end tool; J6 roll does not change them). Override per key in
# config.json -> robot_arm.taught_positions. The stations are approached from
# a clear "above" point and left the same way: lift, home, above, down.
_TAUGHT_POSITIONS_DEFAULT = {
    'home':             {'x': 98.8,  'y': 3.9,    'z': 374.7},
    'pickup_above':     {'x': 161.8, 'y': 101.0,  'z': 316.1},
    'pickup':           {'x': 195.6, 'y': 109.0,  'z': 185.4},
    'pallet_above':     {'x': 195.8, 'y': -12.0,  'z': 329.5},
    'pallet':           {'x': 206.7, 'y': 4.4,    'z': 237.2},
    'inspection_above': {'x': -5.5,  'y': 236.8,  'z': 240.5},
    'inspection':       {'x': -6.2,  'y': 253.0,  'z': 225.6},
}
# PLC station -> (taught "above" point, taught working point) and how far
# (XY, mm) from the working point the arm still counts as being at that
# station. The pallet radius covers the per-cube grid offsets the PLC adds.
_ROUTE_STATIONS = {
    'pickup':     ('pickup_above', 'pickup', 60),
    'pallet':     ('pallet_above', 'pallet', 90),
    'quarantine': ('inspection_above', 'inspection', 60),
}
PLC_AUTO_HOME_WAYPOINT_TOLERANCE_MM = 5


def _route_via_home() -> bool:
    """Whether routes hop through Home between stations: config robot_arm.route_via_home (default true)."""
    try:
        return bool((load_config().get('robot_arm') or {}).get('route_via_home', True))
    except (TypeError, ValueError):
        return True


def _cycle_disabled() -> list:
    """Taught positions the page's Cycle All skips: config robot_arm.cycle_disabled."""
    try:
        v = (load_config().get('robot_arm') or {}).get('cycle_disabled')
        if isinstance(v, list):
            return [str(n) for n in v]
    except (TypeError, ValueError):
        pass
    return []


def _taught_point(name: str) -> Dict[str, float]:
    """Return a taught position as {'x','y','z'}, config overriding defaults."""
    try:
        override = ((load_config().get('robot_arm') or {}).get('taught_positions') or {}).get(name)
        if isinstance(override, dict):
            return {k: float(override[k]) for k in ('x', 'y', 'z')}
    except (TypeError, ValueError, KeyError):
        pass
    return dict(_TAUGHT_POSITIONS_DEFAULT[name])


def _taught_j6(name: str) -> Optional[float]:
    """Taught gripper (J6) rotation in degrees for a position, or None if none was recorded."""
    try:
        override = ((load_config().get('robot_arm') or {}).get('taught_positions') or {}).get(name)
        if isinstance(override, dict) and override.get('j6') is not None:
            return float(override['j6'])
    except (TypeError, ValueError):
        pass
    return None
plc_manual_override_state = {
    'until': 0.0,
    'source': None,
}

# Manual Override is a maintenance mode, so it must survive a service restart:
# a restart (deploy, crash, reboot) must never quietly hand the arm back to the
# PLC while someone is working on it. The deadline is written to disk on every
# change and reloaded at startup; once it has passed it simply expires.
MANUAL_OVERRIDE_STATE_PATH = os.path.join(LOCAL_CONFIG_DIR, 'manual_override.json')


def _save_manual_override_state() -> None:
    try:
        os.makedirs(LOCAL_CONFIG_DIR, exist_ok=True)
        tmp_path = MANUAL_OVERRIDE_STATE_PATH + '.tmp'
        with open(tmp_path, 'w') as f:
            json.dump({'until': plc_manual_override_state.get('until') or 0.0,
                       'source': plc_manual_override_state.get('source')}, f)
        os.replace(tmp_path, MANUAL_OVERRIDE_STATE_PATH)
    except OSError:
        pass  # in-memory state still applies; only restart persistence is lost


def _load_manual_override_state() -> None:
    try:
        with open(MANUAL_OVERRIDE_STATE_PATH, 'r') as f:
            saved = json.load(f)
        until = float(saved.get('until') or 0.0)
        if until > time.time():
            plc_manual_override_state['until'] = until
            plc_manual_override_state['source'] = saved.get('source') or 'web'
    except (OSError, ValueError, TypeError):
        pass


_load_manual_override_state()

# Safety interlock state: tracks whether we have already sent torque-off for the
# current unsafe condition so we don't spam the bridge every 300 ms.
_safety_interlock = {
    'torque_killed': False,   # True after we have sent setTorqueAll(false)
    'last_reason': None,      # Human-readable reason logged on transition
}


def _send_safety_torque_off(reason: str):
    """
    Send setTorqueAll(enabled=False) to the bridge if it is reachable.
    Logs the reason and updates _safety_interlock.
    """
    if _safety_interlock['torque_killed']:
        return  # already killed — don't repeat unless state cleared
    log_event('safety', 'interlock_triggered',
              f'SAFETY INTERLOCK: {reason} — disabling robot arm torque',
              severity=SEVERITY_WARN, reason=reason)
    _safety_interlock['torque_killed'] = True
    _safety_interlock['last_reason'] = reason
    try:
        with robot_arm_bridge_lock:
            ws = robot_arm_bridge_state.get('ws')
            if ws and robot_arm_bridge_state.get('connected'):
                ws.settimeout(2)
                try:
                    ws.send(json.dumps({'command': 'setTorqueAll', 'enabled': False}))
                    ws.recv()  # consume response
                finally:
                    ws.settimeout(3)
    except Exception as e:
        logger.warning('Safety torque-off send failed (bridge may be down): %s', e)


def _current_arm_xyz(cache: Dict[str, Any]):
    """Return the arm's best-known (x, y, z) in mm, or None if neither source
    is available. Prefers the bridge's last getStatus over the PLC cache —
    we publish that PLC cache ourselves from the same bridge reading, and
    routing decisions on our own input shouldn't round-trip through snap7
    just to come back to us. If the writeback path ever drops a beat, the
    auto-move loop keeps working as long as the bridge is reachable.
    """
    try:
        xyz = (robot_arm_bridge_state.get('last_status') or {}).get('currentXYZ') or {}
        bx, by, bz = xyz.get('x'), xyz.get('y'), xyz.get('z')
        if bx is not None and by is not None and bz is not None:
            return float(bx), float(by), float(bz)
    except (TypeError, ValueError, AttributeError):
        pass
    try:
        return (
            float(cache.get('db125_x_position')),
            float(cache.get('db125_y_position')),
            float(cache.get('db125_z_position')),
        )
    except (TypeError, ValueError):
        return None


def _arrival_tolerance_mm() -> float:
    """How close (mm) the tool tip must get to a waypoint to count as arrived: config
    robot_arm.arrival_tolerance_mm (Positions tab 'Tolerance' box), default 15, limited to 1-50."""
    try:
        v = float((load_config().get('robot_arm') or {}).get('arrival_tolerance_mm', 15))
    except (TypeError, ValueError):
        v = 15.0
    return max(1.0, min(50.0, v))


def _target_position_reached(cache: Dict[str, Any], x: Any, y: Any, z: Any,
                             tolerance_mm: Optional[float] = None) -> bool:
    """Return True when the arm's current XYZ is within tolerance_mm
    (Euclidean) of the requested target. Used in two places:
      1. To declare a successful arrival when a "moving" response completes.
      2. To accept a "stall close enough" as success on this weak-joint
         prototype — without that the PLC would retry indefinitely whenever
         J2 stalls a few mm short of the IK target.
    """
    if tolerance_mm is None:
        tolerance_mm = _arrival_tolerance_mm()
    current = _current_arm_xyz(cache)
    if current is None:
        return False
    try:
        target_x = float(x)
        target_y = float(y)
        target_z = float(z)
    except (TypeError, ValueError):
        return False

    dx = current[0] - target_x
    dy = current[1] - target_y
    dz = current[2] - target_z
    return math.sqrt(dx * dx + dy * dy + dz * dz) <= tolerance_mm


def _xyz_tuple(p: Dict[str, float]):
    return (p['x'], p['y'], p['z'])


def _dist3(a, b) -> float:
    return math.sqrt((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2)


def _classify_station(cache: Dict[str, Any], tx: float, ty: float) -> str:
    """Which station is this move for: 'home', 'pickup', 'pallet',
    'quarantine' or 'other' (an XYZ that matches no taught station).

    The PLC holds one DB125 command bit per station; when exactly one is set
    that decides it. With none or several set (the ladder's brief gaps
    between steps) fall back to the taught station nearest the target XY.
    """
    asserted = [s for s, key in (('home', 'db125_home_command'), ('pickup', 'db125_pickup_command'),
                                 ('pallet', 'db125_pallet_command'), ('quarantine', 'db125_quarantine_command'))
                if cache.get(key)]
    if len(asserted) == 1:
        return asserted[0]
    best, best_d = 'other', None
    candidates = [('home', _taught_point('home'), _arrival_tolerance_mm())]
    for st, (_above, low, radius) in _ROUTE_STATIONS.items():
        candidates.append((st, _taught_point(low), radius))
    for st, p, radius in candidates:
        d = math.hypot(tx - p['x'], ty - p['y'])
        if d <= radius and (best_d is None or d < best_d):
            best, best_d = st, d
    return best


# A lift of only a few mm is below what the servos (P=32, no integral term) can act on against
# gravity, so the arm never moves and the route times out. Always lift at least this far.
LIFT_MIN_RISE_MM = 60.0


def _lift_waypoint(current):
    """If the arm is low at a station (inside its XY radius and below its
    'above' height), return the point straight up at that station's 'above'
    height; otherwise None. Leaving a station always starts with this lift."""
    best, best_d = None, None
    off = _cycle_disabled()   # an 'above' point switched off on the Positions tab only lifts the minimum
    for _st, (above, low, radius) in _ROUTE_STATIONS.items():
        a, p = _taught_point(above), _taught_point(low)
        d = math.hypot(current[0] - p['x'], current[1] - p['y'])
        if d <= radius and current[2] < a['z'] - 5 and (best_d is None or d < best_d):
            rise = current[2] + LIFT_MIN_RISE_MM
            if above not in off:
                rise = max(a['z'], rise)
            best, best_d = (current[0], current[1], rise), d
    return best


def _plan_route(current, station: str, final):
    """Waypoints from `current` to `final` for `station`: lift clear of
    whatever station the arm is at, hop via home, come to the station's
    'above' point, then go down onto the target. `final` itself is the last
    entry. For 'home' the PLC's own XYZ is ignored and the taught home used.

    The 'above' point is the taught one shifted by however far the PLC target
    is from the taught working point, so the pallet's per-cube X/Y offsets
    carry over to its approach point.
    """
    home = _xyz_tuple(_taught_point('home'))
    if station == 'home':
        final = home
    wps = []
    lift = _lift_waypoint(current)
    if lift:
        wps.append(lift)
    pos = lift or current

    above = None
    if station in _ROUTE_STATIONS:
        a_name, low_name, _r = _ROUTE_STATIONS[station]
        if a_name not in _cycle_disabled():   # switched off: go straight to the target, no approach point
            a, p = _taught_point(a_name), _taught_point(low_name)
            above = (final[0] + a['x'] - p['x'], final[1] + a['y'] - p['y'], final[2] + a['z'] - p['z'])

    # The home hop is skipped when the arm is already at home, or already at
    # this target's own 'above' point (e.g. moving to the next pallet slot).
    at_home = _dist3(pos, home) <= _arrival_tolerance_mm()
    at_above = above is not None and _dist3(pos, above) <= _arrival_tolerance_mm()
    if station != 'home' and not at_home and not at_above and _route_via_home():
        wps.append(home)
    if above is not None:
        wps.append(above)
    wps.append(tuple(final))

    # Drop consecutive duplicates.
    out = []
    for w in wps:
        if not out or _dist3(out[-1], w) > 5:
            out.append(w)
    return out


def _next_route_waypoint(cache: Dict[str, Any], x: Any, y: Any, z: Any, raw: bool = False):
    """Return the (x, y, z) the arm should move to next on the way to the PLC
    target. A route is planned once per target (and again if the arm has been
    moved away after finishing one), then each call advances past any
    waypoint the arm has already reached.
    """
    try:
        final = (float(x), float(y), float(z))
    except (TypeError, ValueError):
        return x, y, z
    current = _current_arm_xyz(cache)
    station = 'xyz' if raw else _classify_station(cache, final[0], final[1])
    key = (station,) + tuple(round(v) for v in final)

    route = plc_auto_backend_state.get('route')
    if current is None:
        # No position to plan from: head for home, the one pose known to be clear.
        return _xyz_tuple(_taught_point('home'))

    done = route is not None and route['idx'] >= len(route['waypoints'])
    if route is None or route['key'] != key or (done and _dist3(current, route['waypoints'][-1]) > _arrival_tolerance_mm()):
        wps = [final] if raw else _plan_route(current, station, final)
        route = {'key': key, 'waypoints': wps, 'idx': 0}
        plc_auto_backend_state['route'] = route
        log_event('auto_move', 'route_planned',
                  f'{station}: {len(wps)} waypoint(s) from ({current[0]:.0f},{current[1]:.0f},{current[2]:.0f})',
                  severity=SEVERITY_INFO, station=station, waypoints=[[round(v, 1) for v in w] for w in wps])

    wps = route['waypoints']
    while route['idx'] < len(wps) - 1:
        wp = wps[route['idx']]
        tol = _arrival_tolerance_mm() if wp == _xyz_tuple(_taught_point('home')) else _arrival_tolerance_mm()
        if _dist3(current, wp) > tol:
            break
        route['idx'] += 1
    if route['idx'] >= len(wps) - 1 and _dist3(current, wps[-1]) <= _arrival_tolerance_mm():
        route['idx'] = len(wps)
    return wps[min(route['idx'], len(wps) - 1)]


def _seed_joint_angles_from_last_status() -> Optional[List[float]]:
    """Return the arm's last-known joint angles (ordered joint 1..N) to seed
    IK with, or None if we don't have a fresh-enough bridge status yet."""
    last_status = robot_arm_bridge_state.get('last_status') or {}
    joints = last_status.get('joints') if isinstance(last_status, dict) else None
    if not isinstance(joints, list) or not joints:
        return None
    try:
        ordered = sorted(joints, key=lambda j: j.get('joint', 0))
        return [float(j.get('angleDegrees', 0.0)) for j in ordered]
    except (TypeError, ValueError):
        return None


# Cartesian speed bounds for auto-moves, in mm/s. The PLC's db125_speed
# register (DB125.DBW24) now feeds this directly as mm/s — it used to be
# steps/s for the old bridge's per-joint moveJoint convention (e.g. 1000),
# a completely different unit and roughly 20x too fast fed straight into
# executeLinearMove. Clamped to this range so a stale/unconverted PLC value
# (or a typo) can't reintroduce a fast, uncontrolled move: independent
# per-joint moves (this approach's predecessor) let all 6 servos swing to
# target at once with no path guarantee, and on 2026-09-09 that visibly
# clipped an obstacle near the quarantine zone even before speed was a
# factor. 12 mm/s (the default before this became PLC-adjustable) sits
# comfortably inside this range.
#
# The upper bound is now operator-set: config robot_arm.speed_max_mm_per_sec
# (the Speed limit box on the Positions tab), default below, never above the
# hard ceiling. It used to be a fixed 60.
PLC_AUTO_MOVE_SPEED_MIN_MM_PER_SEC = 2
PLC_AUTO_MOVE_SPEED_MAX_MM_PER_SEC = 100          # default limit
PLC_AUTO_MOVE_SPEED_HARD_MAX_MM_PER_SEC = 1000     # the limit can't be set above this
PLC_AUTO_MOVE_STEP_MM = 2.0
# The bridge sends one waypoint every max(20 ms, stepMm / speed). With a fixed
# 2 mm step that caps it at 100 mm/s whatever is requested, so the step grows
# with speed to hold the waypoint rate near this period (same bus load as the
# old 60 mm/s / 2 mm setting).
PLC_AUTO_MOVE_WAYPOINT_PERIOD_S = 0.033


def _speed_limits():
    """(min, max) mm/s for every Cartesian move, max from config."""
    lo = PLC_AUTO_MOVE_SPEED_MIN_MM_PER_SEC
    try:
        hi = float((load_config().get('robot_arm') or {}).get('speed_max_mm_per_sec',
                                                                PLC_AUTO_MOVE_SPEED_MAX_MM_PER_SEC))
    except (TypeError, ValueError):
        hi = PLC_AUTO_MOVE_SPEED_MAX_MM_PER_SEC
    return lo, max(lo, min(PLC_AUTO_MOVE_SPEED_HARD_MAX_MM_PER_SEC, hi))


def _clamp_speed(speed_mm_per_sec: float) -> float:
    lo, hi = _speed_limits()
    return max(lo, min(hi, speed_mm_per_sec))


def _ik_and_move_to_xyz(x: float, y: float, z: float, speed_mm_per_sec: float,
                         orientation: Optional[Dict[str, float]] = None,
                         end_j6: Optional[float] = None) -> Dict[str, Any]:
    """Drive the TCP in a straight Cartesian line to an XYZ target, seeded
    from the arm's last-known joint angles.

    Replaces the old bridge's single moveToXYZ command — the new RobotArmv3
    bridge has no XYZ-move command. Uses executeLinearMove (computes a
    straight-line path via the bridge's own IK, then executes it as timed
    waypoints) rather than solving IK once and firing all 6 moveJoint
    commands independently: independent per-joint moves have no guaranteed
    Cartesian path between two poses and can swing through obstacles that a
    straight line wouldn't — confirmed on this arm on 2026-09-09 (see
    PLC_AUTO_MOVE_SPEED_MIN/MAX_MM_PER_SEC comment).

    Must be called while holding robot_arm_bridge_lock with an open
    connection, same contract as send_robot_arm_command.
    """
    current_angles = _seed_joint_angles_from_last_status()
    if current_angles is None:
        return {'type': 'error', 'message': 'No joint-angle seed available yet (bridge status not fresh)'}

    clamped_speed = _clamp_speed(speed_mm_per_sec)
    step_mm = max(PLC_AUTO_MOVE_STEP_MM, round(clamped_speed * PLC_AUTO_MOVE_WAYPOINT_PERIOD_S, 2))

    payload = {
        'command': 'executeLinearMove',
        'startAngles': current_angles,
        'targetPose': {'x': x, 'y': y, 'z': z},
        'stepMm': step_mm,
        'speedMmPerSec': clamped_speed,
    }
    orientation = orientation or _default_tool_orientation()
    if orientation:
        payload['desiredOrientation'] = orientation
    if end_j6 is not None:
        # Turn the gripper (J6) toward this angle during the path, not after it. The bridge
        # patch caps the turn at the same speed a stand-alone J6 move uses.
        payload['endJoint6'] = float(end_j6)
        payload['joint6DegPerSec'] = _j6_deg_per_sec()

    response = send_robot_arm_command(payload)
    # executeLinearMove (unlike moveJoint/stopAll) does not auto-grant
    # control — it requires an explicit prior takeControl. We take it once
    # when the bridge connects, but the bridge can later release it on its
    # own (5-minute idle-control timeout, or another client force-taking
    # it) without the underlying WebSocket ever dropping, so that one-time
    # grant doesn't self-heal. Confirmed live on 2026-09-09: PLC auto-move
    # failed repeatedly with exactly this error and no other symptom,
    # surfacing to the operator as "invalid position" even though the
    # target was perfectly valid. Re-take control and retry once rather
    # than erroring out on a target that was never actually the problem.
    if response.get('type') == 'error' and _needs_take_control(response):
        send_robot_arm_command({'command': 'takeControl', 'clientName': 'sf2-backend', 'force': True})
        response = send_robot_arm_command(payload)
    return response


def _auto_move_gate_reason(cache: Dict[str, Any]) -> Any:
    """Return None when the PLC auto-move loop is allowed to run, or a short
    string reason ('disabled' / 'no_command' / 'dead_bus') when it must be
    gated.

    The original loop blindly drove DB125.target_x/y/z whether or not the
    operator asked for anything. A stale waypoint left in the PLC (or a
    default after restart) would generate an endless storm of moveToXYZ
    attempts and pulse `invalid_target` every backoff cycle. This gate stops
    that:

      - disabled:   config.robot_arm.plc_auto_move_enabled is false. Set
        after the RobotArmv3 hardware swap — the old arm's DB125 waypoints
        (e.g. the (40,260,350) home position) were calibrated for the old
        arm's geometry and are not reachable poses on the new one. Flip
        back to true once the PLC is re-taught XYZs for this arm.
      - no_command: none of the DB125.byte22 command bits (home/pickup/
        pallet/quarantine) is asserted. The PLC HMI must hold one of these
        while it wants the arm to drive to the matching XYZ.
      - dead_bus:   the bridge's last getStatus reported >0 joints with 0
        available. With nothing answering on the TTL bus there is no point
        sending moves; every attempt times out and noisily sets
        `invalid_target`. When the bridge has never reported (None
        last_status) we give it the benefit of the doubt and stay active.
    """
    if not bool((load_config().get('robot_arm') or {}).get('plc_auto_move_enabled', True)):
        return 'disabled'

    # A servo overload (collision) cuts torque in the bridge and latches there;
    # nothing may be commanded until an operator clears it.
    if _collision_latch():
        return 'collision'

    cmd_active = (
        bool(cache.get('hs_xyz_move', False))
        or bool(cache.get('db125_home_command', False))
        or bool(cache.get('db125_pickup_command', False))
        or bool(cache.get('db125_pallet_command', False))
        or bool(cache.get('db125_quarantine_command', False))
    )
    # Debounce: don't gate on a momentary all-zero window between PLC steps.
    # Only engage no_command after the grace period has fully elapsed.
    if cmd_active:
        plc_auto_backend_state['no_command_since'] = 0.0
    else:
        first_seen = float(plc_auto_backend_state.get('no_command_since') or 0.0)
        now = time.time()
        if first_seen == 0.0:
            plc_auto_backend_state['no_command_since'] = now
            first_seen = now
        # The grace period exists only to protect a move that is already in progress
        # from a momentary all-zero gap between PLC steps. With nothing in flight there
        # is nothing to protect, and staying active would drive the arm to whatever
        # stale target is sitting in DB125 on the first ticks after the Pi service
        # starts (seen 2026-11-16: two deploy restarts each sent the arm to a stale
        # target). So gate at once whenever no move is in flight.
        in_flight = (plc_auto_backend_state.get('active_target_key') is not None
                     or plc_auto_backend_state.get('route') is not None
                     or plc_auto_backend_state.get('last_sent_target_key') is not None)
        if not in_flight or (now - first_seen) >= PLC_AUTO_NO_COMMAND_GRACE_S:
            return 'no_command'
        # A move is in flight and we are inside the grace window: pretend a command is
        # still active so we don't clear in-flight state. Fall through to the dead_bus check.

    last_status = robot_arm_bridge_state.get('last_status') or {}
    joints = last_status.get('joints') if isinstance(last_status, dict) else None
    if isinstance(joints, list) and len(joints) > 0:
        available = sum(1 for j in joints if isinstance(j, dict) and j.get('available'))
        if available == 0:
            return 'dead_bus'

    return None


def _collision_latch() -> Optional[Dict[str, Any]]:
    """The bridge's collision latch ({joint, reason, at}) from the last status,
    or None. Set when a servo reports overload; torque is already cut."""
    last = robot_arm_bridge_state.get('last_status')
    c = last.get('collision') if isinstance(last, dict) else None
    return c if isinstance(c, dict) else None


# Collision auto-restart: after a collision stop the bridge latches and cuts torque on every joint.
# With auto-restart on, the backend waits delay_s, clears the latch and turns torque back on by
# itself (it does NOT resume the move that was running). If max_collisions collisions happen
# within window_s it LOCKS OUT instead: the latch stays, torque stays off, and nothing restarts
# until an operator resets it: the Clear Collision button on the page, or the blue reset button
# on the PLC (%I0.2, rising edge). Config (Protection tab), all under robot_arm:
#   collision_auto_restart_enabled (default true), collision_auto_restart_delay_s (3),
#   collision_auto_restart_max (3), collision_auto_restart_window_s (20)
COLLISION_AUTO_RESTART_DEFAULTS = {'enabled': True, 'delay_s': 3.0, 'max_collisions': 3, 'window_s': 20.0}
COLLISION_AUTO_RESTART_LIMITS = {'delay_s': (1.0, 60.0), 'max_collisions': (1, 20), 'window_s': (5.0, 600.0)}
COLLISION_RESET_PLC_INPUT = 'I0.2'    # 'Blue Reset Button [NO]' in plc_worker.py
collision_auto_restart_state = {'collisions': [], 'locked_out': False, 'seen_at': None,
                                'handled_at': None, 'remaining_s': None, 'plc_reset_prev': False}


def _collision_auto_restart_cfg() -> Dict[str, Any]:
    d = COLLISION_AUTO_RESTART_DEFAULTS
    try:
        ra = load_config().get('robot_arm') or {}
        cfg = {
            'enabled': bool(ra.get('collision_auto_restart_enabled', d['enabled'])),
            'delay_s': float(ra.get('collision_auto_restart_delay_s', d['delay_s'])),
            'max_collisions': int(ra.get('collision_auto_restart_max', d['max_collisions'])),
            'window_s': float(ra.get('collision_auto_restart_window_s', d['window_s'])),
        }
    except (TypeError, ValueError):
        cfg = dict(d)
    for k, (lo, hi) in COLLISION_AUTO_RESTART_LIMITS.items():
        cfg[k] = max(lo, min(hi, cfg[k]))
    cfg['max_collisions'] = int(cfg['max_collisions'])
    return cfg


def _collision_reset_state() -> None:
    """Operator reset: forget recent collisions and lift the lockout."""
    st = collision_auto_restart_state
    st['collisions'] = []
    st['locked_out'] = False
    st['remaining_s'] = None


def _clear_collision_and_torque_on() -> bool:
    """Clear the bridge's collision latch, then turn torque back on. True on success."""
    with robot_arm_bridge_lock:
        if not robot_arm_bridge_state.get('connected'):
            return False
        ws = robot_arm_bridge_state['ws']
        ws.settimeout(10)
        try:
            resp = send_robot_arm_command({'command': 'clearCollision'})
            if resp.get('type') == 'error' and _needs_take_control(resp):
                send_robot_arm_command({'command': 'takeControl', 'clientName': 'sf2-backend', 'force': True})
                resp = send_robot_arm_command({'command': 'clearCollision'})
            if resp.get('type') != 'success':
                return False
            torque = send_robot_arm_command({'command': 'setTorqueAll', 'enabled': True})
            robot_arm_bridge_state['last_status'] = _get_bridge_status_with_xyz()
            return torque.get('type') == 'success'
        finally:
            ws.settimeout(3)


def _plc_reset_pressed() -> bool:
    try:
        snap = get_plc_io_snapshot() or {}
        return bool((snap.get('inputs') or {}).get(COLLISION_RESET_PLC_INPUT, False))
    except Exception:
        return False


def _collision_auto_restart_loop():
    st = collision_auto_restart_state
    while True:
        time.sleep(0.25)
        try:
            c = _collision_latch()
            # PLC reset button (rising edge): clear any collision, turn torque on, lift the lockout.
            pressed = _plc_reset_pressed()
            if pressed and not st['plc_reset_prev']:
                was_latched = bool(c)
                _collision_reset_state()
                ok = _clear_collision_and_torque_on() if was_latched else True
                log_event('safety', 'collision_reset_plc',
                          'Collision reset from PLC {}{}'.format(COLLISION_RESET_PLC_INPUT, '' if ok else ' (clear failed)'),
                          severity=SEVERITY_WARN, was_latched=was_latched)
            st['plc_reset_prev'] = pressed
            if pressed:
                continue
            if not c:
                st['remaining_s'] = None
                continue
            cfg = _collision_auto_restart_cfg()
            at = c.get('at')
            if st['seen_at'] != at:            # a new collision: count it, lock out on the Nth in the window
                st['seen_at'] = at
                det = c.get('detail') if isinstance(c.get('detail'), dict) else {}
                log_event('fault', 'collision',
                          'J{} {}: last load {} %, peak {} % in the last 3 s'.format(
                              c.get('joint'), c.get('reason') or 'collision stop',
                              det.get('lastLoad', '?'), det.get('peakLoad3s', '?')),
                          severity=SEVERITY_ERROR, joint=c.get('joint'), reason=c.get('reason'), **det)
                now = time.time()
                st['collisions'] = [t for t in st['collisions'] if now - t <= cfg['window_s']] + [now]
                if len(st['collisions']) >= cfg['max_collisions']:
                    st['locked_out'] = True
                    log_event('safety', 'collision_lockout',
                              '{} collisions within {:.0f} s: auto-restart locked out until reset from the page or PLC {}'.format(
                                  len(st['collisions']), cfg['window_s'], COLLISION_RESET_PLC_INPUT),
                              severity=SEVERITY_ERROR, joint=c.get('joint'))
            if not cfg['enabled'] or st['locked_out'] or st['handled_at'] == at:
                st['remaining_s'] = None
                continue
            remaining = cfg['delay_s'] - (time.time() - (at or 0) / 1000.0)
            if remaining > 0:
                st['remaining_s'] = round(remaining, 1)
                continue
            st['remaining_s'] = None
            st['handled_at'] = at              # one try per latch, whatever the outcome
            ok = _clear_collision_and_torque_on()
            log_event('safety', 'collision_auto_restart' if ok else 'collision_auto_restart_failed',
                      'Collision auto-restart after {:.0f} s: latch cleared and torque back on'.format(cfg['delay_s']) if ok
                      else 'Collision auto-restart failed; clear it manually',
                      severity=SEVERITY_WARN, joint=c.get('joint'), collisions_in_window=len(st['collisions']))
        except Exception as e:
            logger.warning('Collision auto-restart loop error: %s', e)


def start_collision_auto_restart():
    threading.Thread(target=_collision_auto_restart_loop, daemon=True, name='collision-auto-restart').start()
    logger.info('Collision auto-restart monitor started')


# Fault log: every servo fault that appears in the bridge status is written to the event log
# (category 'fault'), so the Faults tab keeps a permanent history. A fault is logged when it starts and
# again when it has been gone for FAULT_CLEAR_HOLD_S, with its duration and worst value.
# Collisions are logged by the collision loop above (they carry the bridge's load detail).
FAULT_CLEAR_HOLD_S = 2.0
FAULT_NEEDS_SUSTAIN_S = {'over_temp': 3.0, 'under_voltage': 1.0}   # servo_fault and high_load log at once
fault_monitor_state: Dict[Any, Dict[str, Any]] = {}


def _fault_conditions(j: Dict[str, Any], t: Dict[str, float]) -> Dict[str, Any]:
    """{kind: (value, text)} for each fault condition a joint is in right now."""
    out: Dict[str, Any] = {}
    if j.get('faulted'):
        b = j.get('faultByte') or 0
        out['servo_fault'] = (b, 'servo fault byte 0x{:02x} ({})'.format(b, j.get('faultDescription') or 'unknown'))
    temp, volt, load = j.get('temperature'), j.get('voltage'), j.get('load')
    if isinstance(temp, (int, float)) and temp > t['temp_max_c']:
        out['over_temp'] = (temp, 'temperature {:.1f} C over the {:.0f} C limit'.format(temp, t['temp_max_c']))
    if isinstance(volt, (int, float)) and 0 < volt < t['voltage_min_v']:
        out['under_voltage'] = (volt, 'supply {:.1f} V under the {:.1f} V limit'.format(volt, t['voltage_min_v']))
    if isinstance(load, (int, float)) and load > t['load_max_pct']:
        out['high_load'] = (load, 'load {:.0f} % over the {:.0f} % limit'.format(load, t['load_max_pct']))
    return out


def _fault_monitor_tick() -> None:
    last = robot_arm_bridge_state.get('last_status')
    joints = last.get('joints') if isinstance(last, dict) else None
    if not isinstance(joints, list):
        return
    cfg = load_config().get('robot_arm_faults', {})
    t = {'temp_max_c': float(cfg.get('temp_max_c', 60)), 'voltage_min_v': float(cfg.get('voltage_min_v', 7.0)),
         'load_max_pct': float(cfg.get('load_max_pct', 80))}
    now = time.time()
    for j in joints:
        if not isinstance(j, dict) or not j.get('available'):
            continue
        n = j.get('joint')
        active = _fault_conditions(j, t)
        for kind in ('servo_fault', 'over_temp', 'under_voltage', 'high_load'):
            key = (n, kind)
            st = fault_monitor_state.get(key)
            if kind in active:
                val, text = active[kind]
                if st is None and kind in FAULT_NEEDS_SUSTAIN_S:
                    # Temperature/voltage/load glitch for one sample now and then (J2 reads 150 C while sitting at 46 C).
                    # Only log once the condition has held for a while.
                    pend = fault_monitor_state.setdefault((n, kind, 'pending'), {'since': now, 'n': 0})
                    pend['n'] += 1
                    pend['last'] = now
                    if now - pend['since'] < FAULT_NEEDS_SUSTAIN_S[kind] or pend['n'] < 3:
                        continue
                    del fault_monitor_state[(n, kind, 'pending')]
                if st is None:
                    fault_monitor_state[key] = {'since': now, 'last_seen': now, 'worst': val, 'text': text}
                    log_event('fault', kind, 'J{}: {}'.format(n, text), severity=SEVERITY_ERROR if kind == 'servo_fault' else SEVERITY_WARN,
                              joint=n, value=val, angle=j.get('angleDegrees'), load=j.get('load'),
                              temperature=j.get('temperature'), voltage=j.get('voltage'))
                else:
                    st['last_seen'] = now
                    st['worst'] = min(st['worst'], val) if kind == 'under_voltage' else max(st['worst'], val)
            elif st is None:
                fault_monitor_state.pop((n, kind, 'pending'), None)   # a one-sample blip: forget it
            elif st is not None and now - st['last_seen'] >= FAULT_CLEAR_HOLD_S:
                del fault_monitor_state[key]
                log_event('fault', kind + '_cleared', 'J{}: {} cleared after {:.1f} s, worst value {}'.format(
                    n, kind.replace('_', ' '), st['last_seen'] - st['since'], st['worst']),
                    severity=SEVERITY_INFO, joint=n, duration_s=round(st['last_seen'] - st['since'], 1), worst=st['worst'])


def _fault_monitor_loop():
    while True:
        time.sleep(0.5)
        try:
            _fault_monitor_tick()
        except Exception as e:
            logger.warning('Fault monitor error: %s', e)


def start_fault_monitor():
    threading.Thread(target=_fault_monitor_loop, daemon=True, name='fault-monitor').start()
    logger.info('Fault monitor started')


def _plc_auto_status() -> Dict[str, Any]:
    """Snapshot of the PLC auto-move loop for the Robot Arm page badge:
    whether the config switch is on, why the loop is gated (if it is), and
    how far through the current route it is."""
    try:
        enabled = bool((load_config().get('robot_arm') or {}).get('plc_auto_move_enabled', True))
    except Exception:
        enabled = False
    gate = plc_auto_backend_state.get('gated_reason')
    if not enabled:
        gate = 'disabled'
    collision = _collision_latch()
    if collision:
        gate = 'collision'
    route = plc_auto_backend_state.get('route')
    lo, hi = _speed_limits()
    ar = _collision_auto_restart_cfg()
    ar['remaining_s'] = collision_auto_restart_state.get('remaining_s')
    ar['locked_out'] = bool(collision_auto_restart_state.get('locked_out'))
    ar['reset_input'] = COLLISION_RESET_PLC_INPUT
    out = {'enabled': enabled, 'gate': gate, 'station': None, 'step': None, 'steps': None,
           'speed_min': lo, 'speed_max': hi, 'collision': collision, 'collision_auto_restart': ar}
    if route and not gate:
        out['station'] = route['key'][0]
        out['steps'] = len(route['waypoints'])
        out['step'] = min(route['idx'] + 1, out['steps'])
    return out


def _apply_auto_move_gate(reason: Any) -> None:
    """Transition the auto-move loop into / out of the gated state.

    Only emits log_event and clears state on a real transition — the loop
    calls this every tick, so silent re-entry must be cheap. On entry we
    clear in-flight target/backoff state so the next legitimate command
    fires promptly, and we deassert DB125.invalid_target explicitly
    (otherwise it sits asserted until the 30s auto-reset).
    """
    prev = plc_auto_backend_state.get('gated_reason')
    if prev == reason:
        return

    plc_auto_backend_state['gated_reason'] = reason
    if reason is not None:
        plc_auto_backend_state['active_target_key'] = None
        plc_auto_backend_state['active_target_set_at'] = 0.0
        plc_auto_backend_state['consecutive_errors'] = 0
        plc_auto_backend_state['error_backoff_until'] = 0.0
        plc_auto_backend_state['last_sent_target_key'] = None
        plc_auto_backend_state['route'] = None
        plc_auto_backend_state['joint_home'] = None
        try:
            queue_invalid_target(False)
        except Exception:
            pass
        log_event('auto_move', 'gate_engaged',
                  f'PLC auto-move loop gated: {reason}',
                  severity=SEVERITY_INFO, reason=reason)
    else:
        log_event('auto_move', 'gate_released',
                  f'PLC auto-move loop active again (was gated: {prev})',
                  severity=SEVERITY_INFO, previous_reason=prev)


def _hs_mode_active(cache: Dict[str, Any]) -> bool:
    """True when the cmd_id handshake drives the arm: the PLC has switched
    use_handshake on, DB125.HS exists, and the kill switch
    config robot_arm.plc_handshake_enabled (default true) is not false."""
    if not cache or not cache.get('db125_hs_available') or not cache.get('db125_hs_use_handshake'):
        return False
    try:
        return bool((load_config().get('robot_arm') or {}).get('plc_handshake_enabled', True))
    except (TypeError, ValueError):
        return True


def _hs_station_count(cache: Dict[str, Any]) -> int:
    return sum(1 for key in ('db125_home_command', 'db125_pickup_command',
                             'db125_pallet_command', 'db125_quarantine_command') if cache.get(key))


def _hs_is_xyz(cache: Dict[str, Any]) -> bool:
    """True for a plain "go to this XYZ" command from the PLC: Execute_Move (DB125.DBX22.0) set and
    no station bit. The Pi then drives straight to DB125 target X / Y / Z: no taught positions, no
    lift or hop (the PLC's Robot_FC plans those). A station bit always wins over Execute_Move."""
    return bool(cache.get('db125_execute_move')) and _hs_station_count(cache) == 0


HS_TOOL_ROTATION_LIMIT_DEG = 170.0


def _hs_xyz_only(cache: Dict[str, Any]) -> bool:
    """True when the Pi must do nothing but execute XYZ moves (and the joint-zero Home): the PLC says it
    plans every move (DB125 `plc_routing` bit, byte 52.0), or config robot_arm.handshake_xyz_only is true.
    Station commands (Pickup / Pallet / Quarantine) are then refused as INVALID_TARGET: the Pi no longer
    uses its taught positions, approach points or routes."""
    if bool(cache.get('db125_hs_plc_routing')):
        return True
    try:
        return bool((load_config().get('robot_arm') or {}).get('handshake_xyz_only', False))
    except (TypeError, ValueError):
        return False


def _hs_xyz_rotation(cache: Dict[str, Any]) -> Optional[float]:
    """Toolhead (J6) angle for a plain XYZ move: the PLC's `Handshake.tool_rotation` (DB125 byte 50, degrees),
    limited to +/-170. J6 turns toward it along the path. None if the PLC value is missing."""
    try:
        v = float(cache.get('db125_hs_tool_rotation'))
    except (TypeError, ValueError):
        return None
    return max(-HS_TOOL_ROTATION_LIMIT_DEG, min(HS_TOOL_ROTATION_LIMIT_DEG, v))


def _hs_command_count(cache: Dict[str, Any]) -> int:
    """How many commands the PLC is asking for (must be exactly 1). An XYZ move to (0, 0, 0) is
    counted as 0, so it fails as INVALID_TARGET instead of sending the arm to the origin."""
    stations = _hs_station_count(cache)
    if stations and _hs_xyz_only(cache) and any(
            cache.get(k) for k in ('db125_pickup_command', 'db125_pallet_command', 'db125_quarantine_command')):
        return 0            # XYZ-only mode: a station command is refused (INVALID_TARGET)
    if stations:
        return stations
    if _hs_is_xyz(cache):
        try:
            tgt = (float(cache.get('db125_target_x') or 0), float(cache.get('db125_target_y') or 0),
                   float(cache.get('db125_target_z') or 0))
        except (TypeError, ValueError):
            return 0
        return 0 if tgt == (0.0, 0.0, 0.0) else 1
    return 0


def _hs_blocker(cache: Dict[str, Any]) -> int:
    """fail_reason code for whatever currently stops the arm moving, or 0.
    Checked once per new command and every tick while a move runs."""
    if not bool(cache.get('system_safety_ok', False)):
        return _plc_hs.FAIL_SAFETY
    if not bool(robot_arm_bridge_state.get('connected', False)):
        return _plc_hs.FAIL_ARM_OFFLINE
    try:
        enabled = bool((load_config().get('robot_arm') or {}).get('plc_auto_move_enabled', True))
    except (TypeError, ValueError):
        enabled = True
    if _manual_override_active() or not enabled:
        return _plc_hs.FAIL_NOT_ENABLED
    if _collision_latch():
        return _plc_hs.FAIL_LOCKED_OUT if collision_auto_restart_state.get('locked_out') else _plc_hs.FAIL_COLLISION
    last_status = robot_arm_bridge_state.get('last_status') or {}
    joints = last_status.get('joints') if isinstance(last_status, dict) else None
    if isinstance(joints, list) and joints and not any(isinstance(j, dict) and j.get('available') for j in joints):
        return _plc_hs.FAIL_ARM_OFFLINE
    return _plc_hs.FAIL_NONE


def _reset_auto_move_state() -> None:
    """Forget the current route / target so the next move plans from where the arm is."""
    plc_auto_backend_state['active_target_key'] = None
    plc_auto_backend_state['active_target_set_at'] = 0.0
    plc_auto_backend_state['consecutive_errors'] = 0
    plc_auto_backend_state['error_backoff_until'] = 0.0
    plc_auto_backend_state['last_sent_target_key'] = None
    plc_auto_backend_state['route'] = None
    plc_auto_backend_state['joint_home'] = None


def _route_complete() -> bool:
    """True once the planned route's last waypoint has been reached."""
    route = plc_auto_backend_state.get('route')
    return bool(route) and route['idx'] >= len(route['waypoints'])


HS_PALLET_CELL_OFFSET_MAX_MM = 100.0     # sanity limit: the PLC grid is 4 x 3 cells, 20 mm apart


def _hs_single_station(cache: Dict[str, Any]):
    """The one station whose command bit is set ('home' / 'pickup' / 'pallet' / 'quarantine'), else None."""
    asserted = [s for s, key in (('home', 'db125_home_command'), ('pickup', 'db125_pickup_command'),
                                 ('pallet', 'db125_pallet_command'), ('quarantine', 'db125_quarantine_command'))
                if cache.get(key)]
    return asserted[0] if len(asserted) == 1 else None


def _hs_taught_final(cache: Dict[str, Any]):
    """Final (x, y, z) for a handshake move taken from the Pi's TAUGHT positions, or None to fall back
    to the PLC's XYZ.

    The PLC's own coordinates are wrong for this arm (owner, 2026-11-16: the live taught positions are
    far from them, and every handshake move went to the PLC's XYZ instead). So the PLC only chooses
    the station; the Pi resolves where that is:
      - pickup     -> taught 'pickup'
      - quarantine -> taught 'inspection'
      - home       -> taught 'home'
      - pallet     -> taught 'pallet' plus the PLC's cell offset (PLC target minus the PLC's
                      Pallet.Home, DB123), so the 4 x 3 cube grid still works.
    Switch off with config robot_arm.handshake_use_taught_positions = false."""
    try:
        if not bool((load_config().get('robot_arm') or {}).get('handshake_use_taught_positions', True)):
            return None
    except (TypeError, ValueError):
        pass
    station = _hs_single_station(cache)
    if station is None:
        return None
    if station == 'home':
        return _xyz_tuple(_taught_point('home'))
    if station == 'pickup':
        return _xyz_tuple(_taught_point('pickup'))
    if station == 'quarantine':
        return _xyz_tuple(_taught_point('inspection'))
    # pallet: taught pallet point + the PLC's offset from its own first cell
    base = _taught_point('pallet')
    dx = dy = dz = 0.0
    try:
        tx, ty, tz = (float(cache.get('db125_target_x')), float(cache.get('db125_target_y')),
                      float(cache.get('db125_target_z')))
        hx, hy, hz = (float(cache.get('pallet_home_x')), float(cache.get('pallet_home_y')),
                      float(cache.get('pallet_home_z')))
        if (hx, hy, hz) != (0.0, 0.0, 0.0):
            d = (tx - hx, ty - hy, tz - hz)
            if max(abs(v) for v in d) <= HS_PALLET_CELL_OFFSET_MAX_MM:
                dx, dy, dz = d
            else:
                logger.warning('pallet cell offset %s is larger than %.0f mm; using the first cell',
                               d, HS_PALLET_CELL_OFFSET_MAX_MM)
    except (TypeError, ValueError):
        pass
    return (base['x'] + dx, base['y'] + dy, base['z'] + dz)


HS_HOME_POLL_S = 0.3


def _hs_joint_home_cfg():
    """(enabled, include_j6) for the handshake Home: config robot_arm.handshake_home_joint_zero
    (default true) and robot_arm.handshake_home_include_j6 (default true)."""
    try:
        ra = load_config().get('robot_arm') or {}
        return bool(ra.get('handshake_home_joint_zero', True)), bool(ra.get('handshake_home_include_j6', True))
    except (TypeError, ValueError):
        return True, True


def _hs_joint_home_tick(cache: Dict[str, Any]) -> None:
    """Handshake Home = every joint to 0 deg (a joint-space move, not an XYZ route).

    The PLC's Home bit now means "joint-zero Home" and carries no coordinates; the Pi does the
    move itself. First call (after the command was accepted): send moveJoint 0 deg to J1..J5 (and
    J6 unless config says otherwise) at HOME_JOINT_SPEED_STEPS_PER_SEC. Later calls (every
    HS_HOME_POLL_S): DONE when every joint is within HOME_JOINT_TOL_DEG of 0; FAILED / STALLED if
    nothing is moving for 3 polls and it has not arrived; FAILED / TIMEOUT after
    HOME_JOINT_TIMEOUT_S. An abort or a superseding command goes through _abort_arm_path as usual."""
    st = plc_auto_backend_state.get('joint_home')
    now = time.time()
    wanted = list(range(1, 7 if _hs_joint_home_cfg()[1] else 6))
    if st is None:
        try:
            with robot_arm_bridge_lock:
                ws = robot_arm_bridge_state.get('ws')
                if not (ws and robot_arm_bridge_state.get('connected')):
                    raise RuntimeError('Robot arm bridge not connected')
                ws.settimeout(10)
                try:
                    for j in wanted:
                        resp = send_robot_arm_command({'command': 'moveJoint', 'joint': j, 'angle': 0.0,
                                                       'speed': HOME_JOINT_SPEED_STEPS_PER_SEC})
                        if (resp or {}).get('type') not in ('success', 'moving'):
                            raise RuntimeError('J{} refused: {}'.format(j, (resp or {}).get('message') or (resp or {}).get('type')))
                finally:
                    ws.settimeout(3)
        except Exception as e:
            _hs_fail(_plc_hs.FAIL_BRIDGE_ERROR, 'joint home not started: {}'.format(e))
            return
        plc_auto_backend_state['joint_home'] = {'t0': now, 'last_poll': now, 'idle_polls': 0}
        log_event('handshake', 'joint_home_started',
                  'Home: joints {} to 0 deg'.format(','.join('J%d' % j for j in wanted)),
                  severity=SEVERITY_INFO, joints=wanted)
        return
    if now - st['last_poll'] < HS_HOME_POLL_S:
        return
    st['last_poll'] = now
    if now - st['t0'] > HOME_JOINT_TIMEOUT_S:
        _hs_fail(_plc_hs.FAIL_TIMEOUT, 'joint home timed out after {:.0f} s'.format(HOME_JOINT_TIMEOUT_S))
        return
    if not _refresh_bridge_status():
        return
    joints = ((robot_arm_bridge_state.get('last_status') or {}).get('joints')) or []
    arm = [j for j in joints if j.get('joint') in wanted]
    if len(arm) < len(wanted):
        return
    worst = max(abs(float(j.get('angleDegrees', 0.0))) for j in arm)
    if worst <= HOME_JOINT_TOL_DEG:
        if plc_handshake_machine.complete():
            _reset_auto_move_state()
            log_event('handshake', 'done', 'cmd_id {} DONE (joint-zero Home, worst joint {:.1f} deg)'.format(
                plc_handshake_machine.ack_id, worst), severity=SEVERITY_INFO, cmd_id=plc_handshake_machine.ack_id)
        return
    moving = any(j.get('isMoving') for j in arm)
    st['idle_polls'] = st['idle_polls'] + 1 if (not moving and now - st['t0'] > 1.5) else 0
    if st['idle_polls'] >= 3:
        _hs_fail(_plc_hs.FAIL_STALLED, 'joint home stopped {:.1f} deg short of zero'.format(worst))


def _abort_arm_path(reason: str) -> None:
    """Stop the arm's linear path that is in flight: the bridge stops sending waypoints, the
    servos hold the last goal and torque stays ON. Clearing the PLC's station bit only stops
    the Pi sending further route legs; without this the leg already sent kept running
    (seen 2026-11-16). Never use stopAllJoints for this: it cuts torque and the arm drops.

    Must NOT be called while holding robot_arm_bridge_lock (it is not re-entrant);
    code that is inside that lock sets plc_auto_backend_state['abort_path'] instead."""
    plc_auto_backend_state['abort_path'] = False
    held = None
    try:
        with robot_arm_bridge_lock:
            ws = robot_arm_bridge_state.get('ws')
            if not (ws and robot_arm_bridge_state.get('connected')):
                return
            ws.settimeout(3)
            resp = send_robot_arm_command({'command': 'abortLinearPath'})
            # abortLinearPath only stops the waypoint stream; the servos would still run on to the
            # goal already commanded ahead of them (~95 mm, seen 2026-11-16). Re-goal them to where
            # they are now so the arm stops here.
            if _abort_hold_settings()[0]:
                try:
                    held = _hold_arm_in_place()
                except Exception as e:
                    logger.warning('hold-in-place after abort failed (%s): %s', reason, e)
        log_event('handshake', 'path_aborted',
                  f'arm path aborted ({reason})' + (f', {held} joint(s) held in place' if held is not None else ''),
                  severity=SEVERITY_INFO, reason=reason, response=(resp or {}).get('type'), joints_held=held)
    except Exception as e:
        logger.warning('abortLinearPath failed (%s): %s', reason, e)


def _abort_hold_settings():
    """(enabled, speed steps/s) for the hold after an abort: config robot_arm.abort_hold_enabled
    (default true) and robot_arm.abort_hold_speed_steps_per_sec (default 300, limited to 50-1500)."""
    try:
        ra = load_config().get('robot_arm') or {}
        enabled = bool(ra.get('abort_hold_enabled', True))
        speed = float(ra.get('abort_hold_speed_steps_per_sec', 300))
    except (TypeError, ValueError):
        enabled, speed = True, 300.0
    return enabled, max(50.0, min(1500.0, speed))


def _hold_arm_in_place() -> int:
    """Write each joint's PRESENT angle as its goal (torque stays on), so the arm stops where it
    is instead of running on to the last commanded waypoint. Returns how many joints were held.

    Needs fresh angles: the Pi's cached last_status can be ~0.5 s old, and holding to that would
    pull the arm back, so this asks the bridge for a new status first (bridge cache ~45 ms).
    Joints that are unavailable or have torque off are left alone (a moveJoint would switch torque
    on), and nothing is written while a collision latch is set. Must be called while holding
    robot_arm_bridge_lock."""
    status = send_robot_arm_command({'command': 'getStatus'}) or {}
    if status.get('collision'):
        return 0
    speed = int(_abort_hold_settings()[1])
    held = 0
    for j in sorted(status.get('joints') or [], key=lambda x: x.get('joint', 0)):
        if not j.get('available') or not j.get('torqueEnabled'):
            continue
        try:
            angle = float(j.get('angleDegrees'))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(angle):
            continue
        resp = send_robot_arm_command({'command': 'moveJoint', 'joint': int(j['joint']),
                                       'angle': angle, 'speed': speed})
        if (resp or {}).get('type') == 'success':
            held += 1
    return held


_HS_LATCH_KEYS = ('db125_hs_tool_rotation', 'db125_execute_move', 'db125_home_command', 'db125_pickup_command', 'db125_pallet_command',
                  'db125_quarantine_command', 'db125_target_x', 'db125_target_y', 'db125_target_z',
                  'db125_speed', 'pallet_home_x', 'pallet_home_y', 'pallet_home_z')


def _hs_run_to_completion() -> bool:
    """config robot_arm.handshake_run_to_completion (default true): an accepted command is finished
    even if the PLC drops the station bit / cmd_id to 0 (e.g. a momentary HMI button)."""
    try:
        return bool((load_config().get('robot_arm') or {}).get('handshake_run_to_completion', True))
    except (TypeError, ValueError):
        return True


def _hs_now() -> float:
    return time.monotonic()


def _hs_reject_grace_s() -> float:
    """config robot_arm.handshake_reject_grace_s (default 0.6 s, 0 to 5)."""
    try:
        return max(0.0, min(5.0, float((load_config().get('robot_arm') or {}).get('handshake_reject_grace_s', 0.6))))
    except (TypeError, ValueError):
        return 0.6


def _hs_update(cache: Dict[str, Any]) -> None:
    """Feed the PLC's cmd_id to the handshake machine (handshake mode only).
    Bookkeeping and logging only: it never moves the arm, and the caller keeps
    running the normal safety interlock code after it."""
    m = plc_handshake_machine
    blocker = _hs_blocker(cache)
    cmd_id = cache.get('db125_hs_cmd_id') or 0
    # A new job number with NO command visible at all (no station bit, no Execute_Move) can be one odd read
    # taken in the middle of a PLC scan (2026-11-25: Execute_Move seen FALSE for an instant). Wait a short
    # grace before treating it as an invalid command; a real command shows up in the next reads.
    if cmd_id and cmd_id != m.ack_id and not cache.get('db125_execute_move') and _hs_station_count(cache) == 0:
        sus = plc_auto_backend_state.get('hs_suspect')
        now = _hs_now()
        if not sus or sus.get('cmd_id') != cmd_id:
            plc_auto_backend_state['hs_suspect'] = {'cmd_id': cmd_id, 'since': now}
            log_event('handshake', 'empty_read', f'cmd_id {cmd_id} seen with no command; waiting before rejecting',
                      severity=SEVERITY_INFO, cmd_id=cmd_id)
            return
        if now - float(sus.get('since') or now) < _hs_reject_grace_s():
            return
    else:
        plc_auto_backend_state['hs_suspect'] = None
    was_moving = m.moving
    result = m.on_cmd(cmd_id, _hs_command_count(cache), blocker, run_to_completion=_hs_run_to_completion())
    if result == 'accepted':
        # Remember what was asked for, so the move can finish even if the PLC drops the bit.
        plc_auto_backend_state['hs_latched'] = {
            k: cache.get(k) for k in _HS_LATCH_KEYS if k in cache}
        plc_auto_backend_state['hs_latched']['hs_xyz_move'] = _hs_is_xyz(cache)
    elif result in ('idle', 'rejected'):
        plc_auto_backend_state['hs_latched'] = None
    if was_moving and result in ('idle', 'accepted', 'rejected'):
        # The PLC cleared or replaced the command while a move was running: stop the path in
        # flight (for 'accepted' this must happen BEFORE the new move is sent).
        _abort_arm_path('PLC cleared or replaced cmd_id' if result == 'idle' else 'new cmd_id supersedes the move')
    if result == 'idle':
        _apply_auto_move_gate('handshake_idle')     # clears route / target, same as the legacy no-command gate
    elif result == 'accepted':
        _reset_auto_move_state()
        log_event('handshake', 'accepted', f'cmd_id {cmd_id} accepted', severity=SEVERITY_INFO, cmd_id=cmd_id)
    elif result == 'rejected':
        _reset_auto_move_state()
        xyz_only_refusal = _hs_xyz_only(cache) and any(
            cache.get(k) for k in ('db125_pickup_command', 'db125_pallet_command', 'db125_quarantine_command'))
        seen = {
            'execute_move': bool(cache.get('db125_execute_move')),
            'home': bool(cache.get('db125_home_command')), 'pickup': bool(cache.get('db125_pickup_command')),
            'pallet': bool(cache.get('db125_pallet_command')), 'quarantine': bool(cache.get('db125_quarantine_command')),
            'target': [cache.get('db125_target_x'), cache.get('db125_target_y'), cache.get('db125_target_z')],
            'command_count': _hs_command_count(cache), 'blocker': blocker,
        }
        log_event('handshake', 'rejected', f'cmd_id {cmd_id} failed at once, reason {m.reason}'
                  + (' (PLC routing: the Pi only executes XYZ, station commands are refused)' if xyz_only_refusal else '')
                  + f' [what the Pi saw: {seen}]',
                  severity=SEVERITY_WARN, cmd_id=cmd_id, fail_reason=m.reason, seen=seen)
    elif result == 'active' and blocker:
        _hs_fail(blocker, 'blocked while moving')


def _hs_fail(reason: int, detail: str = '') -> None:
    """Report the current handshake move as FAILED (no-op unless one is MOVING)."""
    if plc_handshake_machine.fail(reason):
        _reset_auto_move_state()
        # May be called inside robot_arm_bridge_lock, so only flag it; the next tick sends it.
        plc_auto_backend_state['abort_path'] = True
        log_event('handshake', 'failed',
                  f'cmd_id {plc_handshake_machine.ack_id} FAILED, reason {reason} ({detail})',
                  severity=SEVERITY_WARN, cmd_id=plc_handshake_machine.ack_id, fail_reason=reason, detail=detail)


def _hs_reason_for_response(resp_type: str) -> int:
    t = str(resp_type or '').lower()
    if t == 'ikfailed':
        return _plc_hs.FAIL_INVALID_TARGET
    if t == 'stall':
        return _plc_hs.FAIL_STALLED
    if 'collision' in t or 'overload' in t:
        return _plc_hs.FAIL_COLLISION
    return _plc_hs.FAIL_BRIDGE_ERROR


def _plc_handshake_status() -> Dict[str, int]:
    """What the worker publishes to DB125.HS bytes 34..45 (besides the heartbeat).

    Handshake mode: the machine's ack_id / move_state / fail_reason / speed_used.
    Otherwise (today): informational only with ack_id 0, so the PLC ignores it.
    """
    from plc_handshake import MOVE_IDLE, MOVE_MOVING, FAIL_NONE
    if _hs_mode_active(get_plc_cache() or {}):
        return plc_handshake_machine.snapshot()
    moving = bool(plc_auto_backend_state.get('active_target_key')) or bool(plc_auto_backend_state.get('move_in_flight'))
    speed = 0
    if moving:
        try:
            speed = int(_clamp_speed(float((get_plc_cache() or {}).get('db125_speed') or 1500)))
        except (TypeError, ValueError):
            speed = 0
    return {'ack_id': 0, 'move_state': MOVE_MOVING if moving else MOVE_IDLE,
            'fail_reason': FAIL_NONE, 'speed_used': speed}


def _manual_override_remaining_seconds() -> int:
    """Return remaining backend manual-override time in whole seconds."""
    return max(0, int(math.ceil(float(plc_manual_override_state.get('until') or 0.0) - time.time())))


def _manual_override_active() -> bool:
    """Return True while backend PLC auto-move is paused for manual control."""
    return _manual_override_remaining_seconds() > 0


def _plc_cache_ready(cache) -> bool:
    """True once the PLC worker has completed at least one full read of the PLC DBs.

    The worker marks the cache `connected` as soon as the socket is up, BEFORE the
    first read, and the cache starts with system_safety_ok = False. Acting on that
    default read as an E-stop: every Pi service start cut the arm's torque in its
    first second and the arm dropped (2026-11-16, 16:10:24). Safety and motion
    decisions must wait for real data.
    """
    try:
        return bool(cache) and float(cache.get('last_update') or 0.0) > 0.0
    except (TypeError, ValueError):
        return False


def _estop_cancels_manual_control(cache) -> None:
    """E-stop (PLC system_safety_ok FALSE) must win over the page: end Manual Override, stop any
    Positions route / Cycle All that is running, and cut torque. Previously the override check
    returned before the safety check, so with Manual Override on the E-stop did nothing."""
    if (not cache or not cache.get('connected', False) or not _plc_cache_ready(cache)
            or bool(cache.get('system_safety_ok', False))):
        return
    if _manual_override_active():
        plc_manual_override_state['until'] = 0.0
        plc_manual_override_state['source'] = None
        _save_manual_override_state()
        log_event('safety', 'estop_override_cancelled',
                  'E-stop: Manual Override switched off, any running route stopped',
                  severity=SEVERITY_ERROR)
    if manual_route_state.get('running'):
        manual_route_state['abort'] = True
    _send_safety_torque_off('E-stop: DB123.DBX40.0 (system_safety_ok) is FALSE')


def plc_auto_backend_tick():
    """
    Backend-owned PLC auto-move loop.

    The browser page no longer owns PLC target dispatch. This keeps PLC motion
    working even while `robot-arm.html` is open and lets backend manual override
    pause PLC motion centrally for every client.
    """
    _estop_cancels_manual_control(get_plc_cache())

    if plc_auto_backend_state['move_in_flight']:
        return

    # A handshake failure asked for the path in flight to be stopped (flagged because it may
    # have happened inside the bridge lock). Do it here, outside the lock.
    if plc_auto_backend_state.get('abort_path'):
        _abort_arm_path('handshake move failed')

    cache = get_plc_cache()
    if not cache or not cache.get('connected', False):
        return
    # No decisions (safety, torque, motion) on the cache's startup defaults.
    if not _plc_cache_ready(cache):
        return

    # cmd_id handshake (only while the PLC has use_handshake on). Bookkeeping here,
    # BEFORE the override / interlock early returns, so those become acknowledged
    # failures instead of silence. It never moves the arm; the safety code below
    # still runs. Motion is allowed further down only for an accepted (MOVING) command.
    hs_active = _hs_mode_active(cache)
    if hs_active:
        _hs_update(cache)
    else:
        plc_handshake_machine.disarm()

    if _manual_override_active():
        return

    safety_ok = bool(cache.get('system_safety_ok', False))
    arm_connected = bool(robot_arm_bridge_state.get('connected', False))
    interlock_active = not safety_ok or not arm_connected

    if interlock_active:
        if not safety_ok:
            _send_safety_torque_off('DB123.DBX40.0 (system_safety_ok) is FALSE')
        elif not arm_connected:
            _send_safety_torque_off('DB125.DBX0.0 (robot arm bridge connected) is FALSE')
        if not arm_connected:
            try:
                ensure_robot_arm_bridge_connected()
                if not safety_ok and robot_arm_bridge_state.get('connected'):
                    _safety_interlock['torque_killed'] = False
                    _send_safety_torque_off('DB123.DBX40.0 still FALSE after bridge reconnect')
            except Exception:
                pass
        return

    if _safety_interlock['torque_killed']:
        log_event('safety', 'interlock_cleared',
                  f'safety interlock cleared (safety_ok={safety_ok}, arm_connected={arm_connected})',
                  severity=SEVERITY_INFO, safety_ok=safety_ok, arm_connected=arm_connected)
        _safety_interlock['torque_killed'] = False
        _safety_interlock['last_reason'] = None

    if not robot_arm_bridge_state.get('connected'):
        try:
            ensure_robot_arm_bridge_connected()
        except Exception:
            pass
        return

    # Handshake mode: only a command the Pi accepted (MOVING) may move the arm.
    # IDLE, ignored (stale id), DONE and FAILED all stop here, so nothing is retried
    # after a failure and a held station bit never restarts a finished move.
    if hs_active and not plc_handshake_machine.moving:
        return

    # Run to completion: plan the move from what the PLC asked for when it was accepted, not from
    # the live station bits and target, which may already be gone (momentary HMI button).
    if hs_active:
        cache = {**cache, 'hs_xyz_move': _hs_is_xyz(cache)}
        if _hs_run_to_completion():
            latched = plc_auto_backend_state.get('hs_latched')
            if latched:
                cache = {**cache, **latched}

    # Handshake Home is a joint-space move to 0 deg on every joint, not an XYZ route.
    if hs_active and _hs_single_station(cache) == 'home' and _hs_joint_home_cfg()[0]:
        _apply_auto_move_gate(None)       # release 'handshake_idle' so the next idle tick clears state again
        _hs_joint_home_tick(cache)
        return

    # Operator-intent + dead-bus gate. Without this the loop drives any value
    # sitting in DB125.target_x/y/z whether or not the PLC HMI is asking, and
    # storms moveToXYZ at a dark TTL bus, pulsing invalid_target on every
    # backoff cycle. See _auto_move_gate_reason / _apply_auto_move_gate.
    gate_reason = _auto_move_gate_reason(cache)
    _apply_auto_move_gate(gate_reason)
    if gate_reason is not None:
        return

    x_final = cache.get('db125_target_x')
    y_final = cache.get('db125_target_y')
    z_final = cache.get('db125_target_z')
    speed = cache.get('db125_speed') or 1500

    if x_final is None or y_final is None or z_final is None:
        return

    if hs_active:
        # The PLC only picks the station; the Pi's taught positions say where it is.
        taught_final = _hs_taught_final(cache)
        if taught_final is not None:
            x_final, y_final, z_final = taught_final

    # Obstacle avoidance: lift clear of the current station, hop via home, come
    # in from the target's "above" point and go down. One waypoint per tick; the
    # next tick advances once the arm has reached it. See _plan_route.
    x, y, z = _next_route_waypoint(cache, x_final, y_final, z_final, raw=bool(hs_active and cache.get('hs_xyz_move')))
    via_home = (x, y, z) != (x_final, y_final, z_final)

    if hs_active:
        # speed actually used, after the Pi's clamp (what the PLC sees as speed_used)
        try:
            plc_handshake_machine.speed_used = int(round(_clamp_speed(float(speed))))
        except (TypeError, ValueError):
            pass
        if _route_complete():
            if plc_handshake_machine.complete():
                _reset_auto_move_state()
                log_event('handshake', 'done', f'cmd_id {plc_handshake_machine.ack_id} DONE',
                          severity=SEVERITY_INFO, cmd_id=plc_handshake_machine.ack_id)
            return

    target_key = '{}|{}|{}|{}'.format(x, y, z, speed)
    active_target_key = plc_auto_backend_state.get('active_target_key')

    if active_target_key and active_target_key != target_key:
        logger.info('PLC auto-move backend: target changed from %s to %s', active_target_key, target_key)
        plc_auto_backend_state['active_target_key'] = None
        plc_auto_backend_state['active_target_set_at'] = 0.0
        # Operator (PLC HMI) commanded a new target — reset error backoff so we attempt it promptly.
        plc_auto_backend_state['consecutive_errors'] = 0
        plc_auto_backend_state['error_backoff_until'] = 0.0

    if active_target_key == target_key:
        if _target_position_reached(cache, x, y, z):
            elapsed = time.time() - float(plc_auto_backend_state.get('active_target_set_at') or 0.0)
            log_event('auto_move', 'target_reached',
                      f'arm reached target x={x} y={y} z={z}',
                      severity=SEVERITY_INFO, x=x, y=y, z=z, elapsed_sec=round(elapsed, 2))
            plc_auto_backend_state['active_target_key'] = None
            plc_auto_backend_state['active_target_set_at'] = 0.0
        else:
            # Stale-target watchdog: if a move was accepted ("moving"/"success") but
            # the arm never gets within tolerance — IK best-effort landed off-target,
            # joint stalled, mechanical interference — break out and treat it as a
            # failure rather than waiting forever. Surfaces invalid_target to the PLC
            # and applies exponential backoff so we don't busy-loop on it.
            set_at = float(plc_auto_backend_state.get('active_target_set_at') or 0.0)
            if set_at and (time.time() - set_at) > PLC_AUTO_ACTIVE_TARGET_TIMEOUT_S:
                _arm = _current_arm_xyz(cache)
                _ax, _ay, _az = (_arm if _arm is not None else (None, None, None))
                _cx = cache.get('db125_x_position')
                _cy = cache.get('db125_y_position')
                _cz = cache.get('db125_z_position')
                try:
                    _dist = math.sqrt((float(_ax)-float(x))**2 + (float(_ay)-float(y))**2 + (float(_az)-float(z))**2)
                except Exception:
                    _dist = -1.0
                log_event('auto_move', 'target_timeout',
                          f'arm did not reach target x={x} y={y} z={z} within {PLC_AUTO_ACTIVE_TARGET_TIMEOUT_S}s',
                          severity=SEVERITY_WARN,
                          x=x, y=y, z=z,
                          arm_x=_ax, arm_y=_ay, arm_z=_az,
                          cache_x=_cx, cache_y=_cy, cache_z=_cz,
                          distance_mm=round(_dist, 2),
                          tolerance_mm=_arrival_tolerance_mm(),
                          elapsed_sec=round(time.time() - set_at, 2),
                          marked_invalid_target=True)
                plc_auto_backend_state['active_target_key'] = None
                plc_auto_backend_state['active_target_set_at'] = 0.0
                try:
                    queue_invalid_target(True)
                except Exception:
                    pass
                _trigger_auto_move_backoff('stale active_target (arm did not reach tolerance)')
                if hs_active:
                    _hs_fail(_plc_hs.FAIL_TIMEOUT, 'arm did not reach the waypoint in time')
            return

    if plc_auto_backend_state['last_sent_target_key'] == target_key:
        if _target_position_reached(cache, x, y, z):
            plc_auto_backend_state['active_target_key'] = None
            plc_auto_backend_state['active_target_set_at'] = 0.0
            return
        if (time.time() - float(plc_auto_backend_state.get('last_sent_at') or 0.0)) < PLC_AUTO_RESEND_INTERVAL_S:
            return

    # Hold off retries when the arm keeps failing the same target (hardware fault,
    # IK unreachable, wedged bridge). Without this the loop would re-send every
    # PLC_AUTO_RESEND_INTERVAL_S and saturate the bridge command queue.
    if time.time() < float(plc_auto_backend_state.get('error_backoff_until') or 0.0):
        return

    plc_auto_backend_state['move_in_flight'] = True
    plc_auto_backend_state['last_sent_at'] = time.time()
    try:
        with robot_arm_bridge_lock:
            ws = robot_arm_bridge_state.get('ws')
            if ws and robot_arm_bridge_state.get('connected'):
                old_timeout = 3
                ws.settimeout(15)
                try:
                    response = _ik_and_move_to_xyz(float(x), float(y), float(z), float(speed),
                                                   end_j6=_hs_xyz_rotation(cache) if (hs_active and cache.get('hs_xyz_move')) else None)
                    resp_type = response.get('type', '?')
                    plc_auto_backend_state['last_sent_target_key'] = target_key
                    succeeded = resp_type in ('success', 'moving', 'ikResult', 'linearPathStarted')
                    # The bridge is still running the previous leg (a short hop waypoint counts as
                    # "reached" within the arrival tolerance before the path has finished, seen
                    # 2026-11-25 13:28:32). That is not a failure and not an invalid target: wait a
                    # moment and send the same leg again. Give up after BRIDGE_BUSY_GIVE_UP_S.
                    bridge_busy = (resp_type == 'error'
                                   and 'already running' in str(response.get('message', '')).lower())
                    if bridge_busy:
                        now_b = time.time()
                        since = float(plc_auto_backend_state.get('bridge_busy_since') or 0.0) or now_b
                        plc_auto_backend_state['bridge_busy_since'] = since
                        if now_b - since <= BRIDGE_BUSY_GIVE_UP_S:
                            plc_auto_backend_state['active_target_key'] = None
                            plc_auto_backend_state['active_target_set_at'] = 0.0
                            plc_auto_backend_state['last_sent_target_key'] = None
                            plc_auto_backend_state['error_backoff_until'] = now_b + BRIDGE_BUSY_RETRY_S
                            return
                    else:
                        plc_auto_backend_state['bridge_busy_since'] = 0.0
                    # Weak-joint prototype: a `stall` response near the target
                    # should be treated as successful arrival, not a failure.
                    # Otherwise the PLC backs off and retries the same target
                    # every 30s even though the arm is physically there.
                    stalled_within_tolerance = (
                        resp_type == 'stall'
                        and _target_position_reached(cache, x, y, z)
                    )
                    if succeeded or stalled_within_tolerance:
                        plc_auto_backend_state['active_target_key'] = target_key
                        plc_auto_backend_state['active_target_set_at'] = time.time()
                        plc_auto_backend_state['consecutive_errors'] = 0
                        plc_auto_backend_state['error_backoff_until'] = 0.0
                        if stalled_within_tolerance:
                            logger.info(
                                'PLC auto-move backend: %s within %dmm of target — treating as reached',
                                resp_type, _arrival_tolerance_mm()
                            )
                    else:
                        plc_auto_backend_state['active_target_key'] = None
                        plc_auto_backend_state['active_target_set_at'] = 0.0
                        _trigger_auto_move_backoff(f'response type={resp_type}')
                        if hs_active:
                            _hs_fail(_hs_reason_for_response(resp_type), f'bridge response {resp_type}')
                    # Invalid Target (FB2 Fault 13) means the target cannot be reached. In handshake mode
                    # a plain bridge error is reported as a failed move (reason 9, FB11 Fault 21) instead.
                    ik_failed = (response.get('type') == 'ikFailed') if hs_active \
                        else (response.get('type') in ('ikFailed', 'error'))
                    try:
                        queue_invalid_target(ik_failed)
                    except Exception:
                        pass
                    # The bridge's own reason, so a failed move (e.g. an Invalid Target) can be
                    # told apart: a real unreachable target vs the bridge not being ready.
                    resp_msg = str(response.get('message') or response.get('error') or '')[:200]
                    if via_home:
                        log_event('auto_move', 'move_sent',
                                  f'routing via waypoint ({x},{y},{z}) en route to final ({x_final},{y_final},{z_final})',
                                  severity=SEVERITY_INFO if succeeded else SEVERITY_WARN,
                                  x=x, y=y, z=z, x_final=x_final, y_final=y_final, z_final=z_final,
                                  speed=speed, response_type=resp_type, response_message=resp_msg,
                                  invalid_target=ik_failed, via_home=True)
                    else:
                        log_event('auto_move', 'move_sent',
                                  f'sent target x={x} y={y} z={z}',
                                  severity=SEVERITY_INFO if succeeded else SEVERITY_WARN,
                                  x=x, y=y, z=z, speed=speed, response_type=resp_type,
                                  response_message=resp_msg, invalid_target=ik_failed)
                except Exception as e:
                    plc_auto_backend_state['active_target_key'] = None
                    plc_auto_backend_state['active_target_set_at'] = 0.0
                    _trigger_auto_move_backoff(f'exception: {e}')
                    if hs_active:
                        _hs_fail(_plc_hs.FAIL_BRIDGE_ERROR, f'exception: {e}')
                    logger.warning('PLC auto-move backend: move failed: %s', e)
                finally:
                    try:
                        ws.settimeout(old_timeout)
                    except Exception:
                        pass
    except Exception as e:
        _trigger_auto_move_backoff(f'outer exception: {e}')
        if hs_active:
            _hs_fail(_plc_hs.FAIL_BRIDGE_ERROR, f'unexpected error: {e}')
        logger.warning('PLC auto-move backend: unexpected error: %s', e)
    finally:
        plc_auto_backend_state['move_in_flight'] = False


def _trigger_auto_move_backoff(reason):
    """Apply exponential backoff after a failed PLC auto-move send."""
    consecutive = int(plc_auto_backend_state.get('consecutive_errors') or 0) + 1
    # Cap the exponent before the shift so 2**N can't blow past float range.
    # log2(BACKOFF_MAX / BACKOFF_BASE) + 1 is the largest meaningful exponent;
    # beyond that the min() caps to MAX anyway. Without this clamp, a long
    # run of stalls (>~1024) hit "int too large to convert to float" because
    # 2**N is a huge Python int and `BASE * (2**N)` tries to convert it to
    # float for the multiplication.
    cap_exp = max(0, int(math.ceil(math.log2(
        max(PLC_AUTO_ERROR_BACKOFF_MAX_S / PLC_AUTO_ERROR_BACKOFF_BASE_S, 1.0)
    ))) + 4)
    safe_exp = min(consecutive - 1, cap_exp)
    backoff = min(
        PLC_AUTO_ERROR_BACKOFF_BASE_S * (2 ** safe_exp),
        PLC_AUTO_ERROR_BACKOFF_MAX_S,
    )
    plc_auto_backend_state['consecutive_errors'] = consecutive
    plc_auto_backend_state['error_backoff_until'] = time.time() + backoff
    logger.warning('PLC auto-move backend: failure #%d (%s) — backing off %.1fs', consecutive, reason, backoff)


def plc_auto_backend_loop():
    """
    Infinite loop that runs plc_auto_backend_tick() every 50 ms.
    Runs as a daemon thread so it stops automatically when the process exits.

    Tightened from 300ms to 50ms so the arm responds to PLC target changes
    near-instantly. The tick itself is cheap unless there's a move to send
    (gated by resend interval, backoff, in-flight flag). When there IS a
    new target, the delay from PLC HMI press to bridge moveToXYZ is now
    dominated by the PLC worker poll cycle (~100ms), not this loop.
    """
    while True:
        try:
            plc_auto_backend_tick()
        except Exception as e:
            logger.warning('PLC auto-move backend loop error: %s', e)
        time.sleep(0.05)


def start_plc_auto_move_thread():
    """Start the background PLC auto-move thread."""
    t = threading.Thread(
        target=plc_auto_backend_loop,
        daemon=True,
        name='plc-auto-move-backend',
    )
    t.start()
    logger.info('PLC auto-move background thread started')


# ---------------------------------------------------------------------------
# PLC End_Effector bit -> the arm's tool (gripper or vacuum plunger). See plc_end_effector.py.
#   End_Effector TRUE = HOLD (gripper closed / vacuum on), FALSE = RELEASE (gripper open / vacuum off).
# Runs in its own thread because tool commands are slow (up to ~1 s each) and must not delay the
# 50 ms motion loop.
# ---------------------------------------------------------------------------
plc_end_effector_watcher = _plc_ee.EndEffectorWatcher()
_end_effector_log_at = {'unsupported': 0.0, 'failed': 0.0}
_end_effector_state = {'drivable': True}     # False while the fitted tool cannot be driven (pen / none)


def _end_effector_enabled() -> bool:
    """config robot_arm.plc_end_effector_enabled (default true) = the kill switch for this feature."""
    try:
        return bool((load_config().get('robot_arm') or {}).get('plc_end_effector_enabled', True))
    except (TypeError, ValueError):
        return True


def _drive_end_tool(hold: bool):
    """Set the fitted end tool to HOLD (True) or RELEASE (False). Returns True on success, False if the
    bridge refused or is unreachable, None if the fitted tool cannot be driven from the PLC bit
    (unassigned / pen / no tool): not an error worth retrying."""
    with robot_arm_bridge_lock:
        ws = robot_arm_bridge_state.get('ws')
        if not (ws and robot_arm_bridge_state.get('connected')):
            return False
        ws.settimeout(10)
        try:
            info = send_robot_arm_command({'command': 'getEndTool'}) or {}
            tool_type = int(info.get('toolTypeId', 0)) if info.get('present') else _plc_ee.TOOL_UNASSIGNED
            cmds = _plc_ee.plan_commands(tool_type, hold, _gripper_config())
            _end_effector_state['drivable'] = cmds is not None
            if cmds is None:
                now = time.time()
                if now - _end_effector_log_at['unsupported'] > 60:
                    _end_effector_log_at['unsupported'] = now
                    log_event('end_effector', 'unsupported_tool',
                              'PLC End_Effector ignored: the fitted tool is "{}" (type {})'.format(
                                  _plc_ee.TOOL_NAMES.get(tool_type, '?'), tool_type),
                              severity=SEVERITY_WARN, tool_type=tool_type)
                return None
            for c in cmds:
                resp = send_robot_arm_command(c) or {}
                if resp.get('type') != 'success':
                    raise RuntimeError('{} refused: {}'.format(c['command'], resp.get('message') or resp.get('type')))
            log_event('end_effector', 'fired',
                      '{} {}'.format(_plc_ee.TOOL_NAMES.get(tool_type, '?'), 'HOLD' if hold else 'RELEASE'),
                      severity=SEVERITY_INFO, tool_type=tool_type, hold=hold)
            return True
        except Exception as e:
            now = time.time()
            if now - _end_effector_log_at['failed'] > 5:
                _end_effector_log_at['failed'] = now
                log_event('end_effector', 'failed', 'end tool command failed: {}'.format(e),
                          severity=SEVERITY_WARN, hold=hold, error=str(e))
            return False
        finally:
            ws.settimeout(3)


def plc_end_effector_tick() -> None:
    """One pass: follow the PLC's End_Effector bit. Only changes fire; the first sample after start-up
    (or after the web page's manual override) just synchronises, so a restart never moves the tool."""
    cache = get_plc_cache()
    if not cache or not cache.get('connected', False) or not _plc_cache_ready(cache):
        plc_end_effector_watcher.reset()
        return
    if not _end_effector_enabled() or _manual_override_active():
        plc_end_effector_watcher.reset()          # the operator drives the tool; re-sync when they stop
        return
    bit = bool(cache.get('db125_end_effector_command', False))
    hold = plc_end_effector_watcher.sample(bit)
    if hold is None:
        if plc_end_effector_watcher.synced and plc_end_effector_watcher.applied is not None:
            queue_plunger_active(bool(plc_end_effector_watcher.applied) and _end_effector_state['drivable'])
        return
    if not robot_arm_bridge_state.get('connected'):
        return
    result = _drive_end_tool(hold)
    if result is True:
        plc_end_effector_watcher.done(hold)
        queue_plunger_active(hold)
    elif result is None:
        plc_end_effector_watcher.done(hold)       # nothing to drive: do not retry
        queue_plunger_active(False)


def plc_end_effector_loop():
    while True:
        try:
            plc_end_effector_tick()
        except Exception as e:
            logger.warning('PLC end-effector loop error: %s', e)
        time.sleep(0.1)


def start_plc_end_effector_thread():
    t = threading.Thread(target=plc_end_effector_loop, daemon=True, name='plc-end-effector')
    t.start()
    logger.info('PLC end-effector background thread started')


_PLC_TELEMETRY_INTERVAL = 10  # seconds


def _resolve_db_layout(db_key, defaults):
    """Resolve a DB's number and per-tag byte offsets from config, falling back to defaults."""
    plc_cfg = load_config().get('plc', {})
    db_cfg = plc_cfg.get(db_key, {}) or {}
    tags = db_cfg.get('tags', {}) or {}
    resolved = {'db_number': int(db_cfg.get('db_number', defaults['db_number']))}
    for name, default_byte in defaults.items():
        if name == 'db_number':
            continue
        tag = tags.get(name)
        if isinstance(tag, dict) and 'byte' in tag:
            resolved[name] = int(tag['byte'])
        else:
            resolved[name] = default_byte
    return resolved


def _write_edge_device_stats_to_plc(worker):
    """Write edge device stats to DB126."""
    from snap7.util import set_bool, set_real, set_int as snap7_set_int

    layout = _resolve_db_layout('db126', {
        'db_number': 126,
        'online': 0,
        'cpu_load': 2,
        'cpu_temp': 6,
        'memory_used_mb': 10,
        'uptime_minutes': 12,
        'overloaded': 16,
    })
    DB126 = layout['db_number']
    try:
        load1 = 0.0
        try:
            load1 = float(os.getloadavg()[0])
        except Exception:
            pass
        cpu_count = int(os.cpu_count() or 1)
        mem = _get_memory_mb()
        uptime_secs = _get_uptime_seconds()
        temp_c = _get_cpu_temperature_celsius()
        overloaded = load1 > cpu_count
        overtemp = temp_c is not None and temp_c > 80.0

        online_byte = bytearray(1)
        set_bool(online_byte, 0, 0, True)
        worker.queue_write(DB126, layout['online'], online_byte, 'EdgeDevice Online=True')

        cpu_load_buf = bytearray(4)
        set_real(cpu_load_buf, 0, load1)
        worker.queue_write(DB126, layout['cpu_load'], cpu_load_buf, f'EdgeDevice CPU_Load={load1:.2f}')

        temp_buf = bytearray(4)
        set_real(temp_buf, 0, float(temp_c) if temp_c is not None else 0.0)
        worker.queue_write(DB126, layout['cpu_temp'], temp_buf, f'EdgeDevice CPU_Temp={temp_c}')

        mem_buf = bytearray(2)
        snap7_set_int(mem_buf, 0, int(mem.get('usedMB', 0)))
        worker.queue_write(DB126, layout['memory_used_mb'], mem_buf, f'EdgeDevice Memory_Used_MB={mem.get("usedMB")}')

        uptime_min = int(uptime_secs) // 60
        uptime_buf = bytearray(4)
        struct.pack_into('>i', uptime_buf, 0, uptime_min)
        worker.queue_write(DB126, layout['uptime_minutes'], uptime_buf, f'EdgeDevice Uptime_Minutes={uptime_min}')

        flags_byte = bytearray(1)
        set_bool(flags_byte, 0, 0, overloaded)
        set_bool(flags_byte, 0, 1, overtemp)
        worker.queue_write(DB126, layout['overloaded'], flags_byte, f'EdgeDevice flags overloaded={overloaded} overtemp={overtemp}')

    except Exception as e:
        logger.warning(f'EdgeDevice PLC write error: {e}')


def _write_iolink_to_plc(worker):
    """Write IO-Link master supervision data to DB127."""
    from snap7.util import set_bool, set_real, set_int as snap7_set_int

    layout = _resolve_db_layout('db127', {
        'db_number': 127,
        'online': 0,
        'current': 2,
        'voltage': 6,
        'temperature': 10,
        'alarm': 14,
        'active_port_count': 16,
    })
    DB127 = layout['db_number']
    try:
        config = load_config()
        io_config = config.get('io_link', {})
        ip = io_config.get('master_ip', '192.168.7.4')
        port = io_config.get('port', 80)
        timeout = io_config.get('timeout_sec', 3)
        scheme = 'https' if io_config.get('use_https', False) else 'http'
        default_port = 443 if scheme == 'https' else 80
        base_url = f'{scheme}://{ip}' if port == default_port else f'{scheme}://{ip}:{port}'

        result = _fetch_io_link_via_web_scrape(base_url, timeout)
        if result is None:
            result = _fetch_io_link_via_iot_core(base_url, timeout)

        online = result is not None
        online_byte = bytearray(1)
        set_bool(online_byte, 0, 0, online)
        worker.queue_write(DB127, layout['online'], online_byte, f'IOLink Online={online}')

        if online:
            _append_supervision_history(result.get('supervision', {}))
            sup = result.get('supervision', {})
            current_a = 0.0
            voltage_v = 0.0
            temp_c = 0.0
            alarm = False
            for k, v in sup.items():
                low = k.lower().replace('-', '').replace(' ', '')
                if 'current' in low:
                    current_a = float(_parse_supervision_number(v, 0.0))
                elif 'voltage' in low:
                    voltage_v = float(_parse_supervision_number(v, 0.0))
                elif 'temp' in low:
                    temp_c = float(_parse_supervision_number(v, 0.0))
                elif 'status' in low and 'version' not in low:
                    status_val = _parse_supervision_number(v, 0)
                    alarm = bool(status_val) and status_val != 0

            current_buf = bytearray(4)
            set_real(current_buf, 0, current_a)
            worker.queue_write(DB127, layout['current'], current_buf, f'IOLink Current={current_a}A')

            voltage_buf = bytearray(4)
            set_real(voltage_buf, 0, voltage_v)
            worker.queue_write(DB127, layout['voltage'], voltage_buf, f'IOLink Voltage={voltage_v}V')

            temp_buf = bytearray(4)
            set_real(temp_buf, 0, temp_c)
            worker.queue_write(DB127, layout['temperature'], temp_buf, f'IOLink Temp={temp_c}C')

            alarm_byte = bytearray(1)
            set_bool(alarm_byte, 0, 0, alarm)
            worker.queue_write(DB127, layout['alarm'], alarm_byte, f'IOLink Alarm={alarm}')

            ports = result.get('ports', [])
            active_count = sum(
                1 for p in ports if p.get('mode', 'INACTIVE').upper() != 'INACTIVE'
            )
            count_buf = bytearray(2)
            snap7_set_int(count_buf, 0, active_count)
            worker.queue_write(DB127, layout['active_port_count'], count_buf, f'IOLink Active_Port_Count={active_count}')

    except Exception as e:
        logger.warning(f'IOLink PLC write error: {e}')


def _plc_telemetry_writer_loop():
    """Background thread: write edge device stats (DB126) and IO-Link (DB127) to PLC every 10s."""
    while True:
        time.sleep(_PLC_TELEMETRY_INTERVAL)
        worker = getattr(plc_integration, 'plc_worker', None)
        if worker is None or not worker.get_cache_value('connected', False):
            continue
        logger.info('PLC telemetry: queuing DB126/DB127 writes')
        _write_edge_device_stats_to_plc(worker)
        _write_iolink_to_plc(worker)


_POSITION_LOG_PATH = '/home/pi/sf2/logs/plc_vs_arm_positions.csv'
_POSITION_LOG_INTERVAL_S = 0.5  # 2 Hz: enough to catch back-and-forth, small file growth

def _ensure_position_log_initialised():
    """Create the CSV with a header row if it doesn't exist or is empty."""
    try:
        import os
        os.makedirs(os.path.dirname(_POSITION_LOG_PATH), exist_ok=True)
        new_file = (not os.path.exists(_POSITION_LOG_PATH)) or os.path.getsize(_POSITION_LOG_PATH) == 0
        if new_file:
            with open(_POSITION_LOG_PATH, 'w', encoding='utf-8') as f:
                f.write('timestamp_iso,plc_target_x,plc_target_y,plc_target_z,plc_speed,arm_x,arm_y,arm_z,dx,dy,dz,distance_mm,plc_connected,bridge_connected,move_in_flight\n')
    except Exception as e:
        logger.warning(f'Position log init failed: {e}')


def _writeback_bridge_status_to_plc(response: dict) -> None:
    """Mirror a bridge getStatus response into PLC DB125 — position, fault
    aggregates, and the connected bit. The product runs headless (no browser),
    so this writeback MUST be driven by a backend thread, not by frontend polling.
    Called by both the position-logger thread (2 Hz, headless source of truth)
    and the /api/robot-arm/status route (dev UI), so the route's writeback is
    pure redundancy — closing the browser doesn't break production behaviour.

    All queue_* helpers are idempotent (skip enqueue when values unchanged),
    so calling this on every tick adds no PLC writes when nothing has changed."""
    if not isinstance(response, dict):
        return
    joints = response.get('joints') or []
    available_joints = [j for j in joints if j.get('available', False)]

    # 1. Connected bit: bridge WebSocket up but ALL servos silent → mark
    # disconnected so the PLC's safety interlock can react. Otherwise refresh
    # connected=True so a PLC reboot doesn't leave the bit stuck at 0.
    try:
        if len(joints) > 0 and len(available_joints) == 0:
            queue_robot_status(connected=False, busy=False)
        else:
            queue_robot_status(connected=True)
    except Exception as e:
        logger.debug(f'status writeback skipped: {e}')

    # 2. Fault aggregates from available joints only — unavailable servos
    # report 0V/0°C and would skew min/max.
    try:
        cfg = load_config().get('robot_arm_faults', {})
        temp_max = float(cfg.get('temp_max_c', 60))
        volt_min = float(cfg.get('voltage_min_v', 7.0))
        load_max = float(cfg.get('load_max_pct', 80))
        any_moving    = any(j.get('isMoving', False) for j in available_joints)
        any_overtemp  = any(j.get('temperature', 0) > temp_max for j in available_joints)
        any_undervolt = any(j.get('voltage', 99) < volt_min for j in available_joints)
        any_overload  = any(j.get('load', 0) > load_max for j in available_joints)
        max_temperature_value = max((float(j.get('temperature', 0.0) or 0.0) for j in available_joints), default=0.0)
        min_voltage_value     = min((float(j.get('voltage', 0.0) or 0.0) for j in available_joints), default=0.0)
        max_load_pct_value    = max((float(j.get('load', 0.0) or 0.0) for j in available_joints), default=0.0)
        queue_robot_faults(
            any_moving=any_moving,
            any_overload=any_overload,
            any_undervoltage=any_undervolt,
            any_overtemp=any_overtemp,
            max_temperature=max_temperature_value,
            min_voltage=min_voltage_value,
            max_load_pct=max_load_pct_value,
        )
    except Exception as fe:
        logger.debug(f'fault writeback skipped: {fe}')

    # 3. Current XYZ — the input the auto-move tolerance check reads from cache.
    try:
        xyz = response.get('currentXYZ') or {}
        if xyz.get('x') is not None and xyz.get('y') is not None and xyz.get('z') is not None:
            queue_robot_position(int(round(xyz['x'])), int(round(xyz['y'])), int(round(xyz['z'])))
    except Exception as pe:
        logger.debug(f'position writeback skipped: {pe}')


def _position_logger_loop():
    """Background thread: append a CSV row (PLC target vs arm current XYZ + distance)
    every _POSITION_LOG_INTERVAL_S seconds. The CSV file lives at
    /home/pi/sf2/logs/plc_vs_arm_positions.csv and is the diagnostic source for
    "why is the arm going back and forth" questions.

    The PLC target is read from cache (kept fresh by the PLC worker). The arm
    current XYZ is queried directly from the bridge so it doesn't depend on
    whoever else is polling /api/robot-arm/status to keep the cache fresh."""
    _ensure_position_log_initialised()
    while True:
        time.sleep(_POSITION_LOG_INTERVAL_S)
        try:
            cache = get_plc_cache() or {}
            plc_conn = bool(cache.get('connected', False))
            bridge_conn = bool(robot_arm_bridge_state.get('connected', False))
            mif = bool(plc_auto_backend_state.get('move_in_flight', False))
            tx = cache.get('db125_target_x')
            ty = cache.get('db125_target_y')
            tz = cache.get('db125_target_z')
            speed = cache.get('db125_speed')

            # Arm XYZ: query the bridge directly so we get a fresh reading
            # every 0.5s regardless of frontend polling. Falls back to the
            # PLC cache if the bridge call fails.
            ax = ay = az = None
            if bridge_conn:
                try:
                    with robot_arm_bridge_lock:
                        ws = robot_arm_bridge_state.get('ws')
                        if ws and robot_arm_bridge_state.get('connected'):
                            ws.settimeout(2)
                            try:
                                resp = _get_bridge_status_with_xyz()
                                xyz = resp.get('currentXYZ') or {}
                                ax, ay, az = xyz.get('x'), xyz.get('y'), xyz.get('z')
                                # Headless source of truth for PLC writeback —
                                # position, faults, connected bit. See
                                # _writeback_bridge_status_to_plc for rationale.
                                _writeback_bridge_status_to_plc(resp)
                                # Cache the most recent status so the auto-move
                                # gate can read joint availability without a
                                # browser polling /api/robot-arm/status.
                                robot_arm_bridge_state['last_status'] = resp
                            finally:
                                ws.settimeout(3)
                except Exception:
                    pass
            if ax is None:
                ax = cache.get('db125_x_position')
                ay = cache.get('db125_y_position')
                az = cache.get('db125_z_position')

            def fmt(v):
                if v is None:
                    return ''
                if isinstance(v, float):
                    return f'{v:.2f}'
                return str(v)

            dx, dy, dz, dist = '', '', '', ''
            try:
                if None not in (tx, ty, tz, ax, ay, az):
                    fdx = float(ax) - float(tx)
                    fdy = float(ay) - float(ty)
                    fdz = float(az) - float(tz)
                    dx, dy, dz = f'{fdx:.2f}', f'{fdy:.2f}', f'{fdz:.2f}'
                    dist = f'{math.sqrt(fdx*fdx + fdy*fdy + fdz*fdz):.2f}'
            except Exception:
                pass

            row = ','.join([
                datetime.now().isoformat(timespec='milliseconds'),
                fmt(tx), fmt(ty), fmt(tz), fmt(speed),
                fmt(ax), fmt(ay), fmt(az),
                dx, dy, dz, dist,
                'T' if plc_conn else 'F',
                'T' if bridge_conn else 'F',
                'T' if mif else 'F',
            ])
            with open(_POSITION_LOG_PATH, 'a', encoding='utf-8') as f:
                f.write(row + '\n')
        except Exception as e:
            logger.warning(f'Position log row write failed: {e}')


def start_position_logger():
    """Start the position-vs-target CSV logger thread."""
    t = threading.Thread(
        target=_position_logger_loop,
        daemon=True,
        name='position-logger',
    )
    t.start()
    logger.info(f'Position logger started (csv: {_POSITION_LOG_PATH}, interval: {_POSITION_LOG_INTERVAL_S}s)')


def start_plc_telemetry_writer():
    """Start the background thread that writes DB126/DB127 telemetry to the PLC."""
    t = threading.Thread(
        target=_plc_telemetry_writer_loop,
        daemon=True,
        name='plc-telemetry-writer',
    )
    t.start()
    logger.info('PLC telemetry writer started (DB126 edge stats, DB127 IO-Link, 10s interval)')


digital_twin_stream_service = None  # Renders 3D on Pi, streams as MJPEG for HMI
latest_annotated_image = None  # Stores the latest annotated voting result (base64)
latest_annotated_mime = 'image/jpeg'
latest_plc_cycle_result = {
    'timestamp': 0.0,
    'running': False,
    'success': False,
    'detected_color': None,
    'color_code': 0,
    'confidence': 0.0,
    'object_count': 0,
    'vote_counts': {},
    'message': 'No PLC-triggered cycle has completed yet.'
}

# Vision service configuration
VISION_SERVICE_URL = os.getenv('VISION_SERVICE_URL', 'http://127.0.0.1:5001')
VISION_SERVICE_TIMEOUT = 5.0  # 5 second timeout

# ==================================================
# PLC Cache Adapter
# ==================================================

def get_legacy_plc_cache() -> Dict[str, Any]:
    """Map the worker cache into the smaller legacy shape used by some endpoints."""
    cache = get_plc_cache() or {}
    return {
        'last_update': cache.get('last_update', 0.0),
        'plc_connected': cache.get('connected', False),
        'db123': {
            'start': cache.get('camera_start', False),
            'busy': cache.get('camera_busy', False),
            'complete': cache.get('camera_completed', False),
            'fault': cache.get('defect_detected', False),
            'x_pos': float(cache.get('pickup_location_x', 0)),
            'y_pos': float(cache.get('pickup_location_y', 0)),
            'z_pos': float(cache.get('pickup_location_z', 0)),
            'counter': (
                int(cache.get('yellow_count', 0))
                + int(cache.get('white_count', 0))
                + int(cache.get('steel_count', 0))
                + int(cache.get('aluminum_count', 0))
            ),
            'material_type': cache.get('material_type', 0),
            'quarantined_count': cache.get('quarantined_count', 0),
            'defect_count': cache.get('defect_count', 0),
            'gantry_power_ok': cache.get('gantry_power_ok', False),
            'gantry_busy': cache.get('gantry_busy', False),
            'gantry_move_done': cache.get('gantry_move_done', False),
            'pickup_location_x': cache.get('pickup_location_x', 0),
            'pickup_location_y': cache.get('pickup_location_y', 0),
            'pickup_location_z': cache.get('pickup_location_z', 0),
            'quarantine_location_x': cache.get('quarantine_location_x', 0),
            'quarantine_location_y': cache.get('quarantine_location_y', 0),
            'quarantine_location_z': cache.get('quarantine_location_z', 0),
            'pallet_home_x': cache.get('pallet_home_x', 0),
            'pallet_home_y': cache.get('pallet_home_y', 0),
            'pallet_home_z': cache.get('pallet_home_z', 0),
        }
    }


def get_camera_db_config(config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Return the configured camera DB section, preferring DB124 and falling back to DB123."""
    if config is None:
        config = load_config()
    plc_config = config.get('plc', {})
    return plc_config.get('db124') or plc_config.get('db123', {})


def get_camera_tag_config(tag_name: str, default_byte: int, default_bit: Optional[int] = None) -> tuple:
    """Read a camera DB tag location from merged runtime config."""
    config = load_config()
    tags = get_camera_db_config(config).get('tags', {})
    tag = tags.get(tag_name, {}) if isinstance(tags.get(tag_name, {}), dict) else {}
    byte = int(tag.get('byte', default_byte))
    if default_bit is None:
        return (byte, None)
    bit = int(tag.get('bit', default_bit))
    return (byte, bit)


def get_start_bit_config() -> tuple:
    return get_camera_tag_config('start', 0, 0)


def get_connected_bit_config() -> tuple:
    return get_camera_tag_config('connected', 0, 1)


def get_camera_db_number(config: Optional[Dict[str, Any]] = None) -> int:
    return int(get_camera_db_config(config).get('db_number', 124))


def get_robot_db_config(config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Return the configured robot DB125 section."""
    if config is None:
        config = load_config()
    plc_config = config.get('plc', {})
    return plc_config.get('db125', {})


def apply_runtime_plc_config(config: Dict[str, Any]) -> None:
    """Push updated PLC settings and DB mappings into the running PLC worker."""
    worker = getattr(plc_client, 'worker', None) if plc_client else None
    if worker is None:
        return
    plc_config = config.get('plc', {})
    worker.update_connection_settings(
        plc_config.get('ip', worker.plc_ip),
        plc_config.get('rack', worker.rack),
        plc_config.get('slot', worker.slot),
    )
    worker.update_db_configs(
        plc_config.get('db123', {}),
        get_camera_db_config(config),
        get_robot_db_config(config)
    )
    plc_client.ip = worker.plc_ip
    plc_client.rack = worker.rack
    plc_client.slot = worker.slot

vision_handshake_processing = False

def call_vision_service(frame: np.ndarray, params: Dict) -> Dict:
    """
    Call the vision service for YOLO detection
    
    Args:
        frame: Image frame (BGR format)
        params: Detection parameters
    
    Returns:
        Detection results dictionary
    """
    try:
        # Encode frame as JPEG then base64
        encode_param = [int(cv2.IMWRITE_JPEG_QUALITY), 85]
        ret, buffer = cv2.imencode('.jpg', frame, encode_param)
        if not ret:
            return {
                'objects_found': False,
                'object_count': 0,
                'objects': [],
                'error': 'Failed to encode frame'
            }
        
        frame_base64 = base64.b64encode(buffer.tobytes()).decode('utf-8')
        
        # Call vision service
        response = requests.post(
            f"{VISION_SERVICE_URL}/detect",
            json={
                'frame_base64': frame_base64,
                'params': params
            },
            timeout=VISION_SERVICE_TIMEOUT
        )
        
        if response.status_code == 200:
            try:
                result = response.json()
                # Validate result structure
                if not isinstance(result, dict):
                    raise ValueError("Vision service returned invalid response format")
                return result
            except (ValueError, json.JSONDecodeError) as e:
                logger.error(f"Error parsing vision service response: {e}")
                return {
                    'objects_found': False,
                    'object_count': 0,
                    'objects': [],
                    'error': 'Invalid response from vision service'
                }
        else:
            logger.error(f"Vision service returned error: {response.status_code} - {response.text}")
            return {
                'objects_found': False,
                'object_count': 0,
                'objects': [],
                'error': f'Vision service error: {response.status_code}'
            }
            
    except requests.exceptions.Timeout:
        logger.warning("Vision service timeout - service may be down or overloaded")
        return {
            'objects_found': False,
            'object_count': 0,
            'objects': [],
            'error': 'Vision service timeout'
        }
    except requests.exceptions.ConnectionError:
        logger.warning("Vision service connection error - service may be down")
        return {
            'objects_found': False,
            'object_count': 0,
            'objects': [],
            'error': 'Vision service unavailable'
        }
    except Exception as e:
        logger.error(f"Error calling vision service: {e}", exc_info=True)
        return {
            'objects_found': False,
            'object_count': 0,
            'objects': [],
            'error': f'Vision service error: {str(e)}'
        }

def load_config():
    """Load config by merging repo defaults with local runtime overrides.

    Repo config (`backend/config.json`) is source-controlled defaults.
    Local config (`~/.sf2/config.local.json`) stores persistent runtime edits
    and is not tracked by git, so settings survive pulls/resets.
    """
    def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
        merged = dict(base)
        for key, value in override.items():
            if isinstance(value, dict) and isinstance(merged.get(key), dict):
                merged[key] = _deep_merge(merged[key], value)
            else:
                merged[key] = value
        return merged

    def _normalize_db125(config: Dict[str, Any]) -> Dict[str, Any]:
        plc_cfg = config.setdefault('plc', {})
        db125_cfg = plc_cfg.get('db125')
        if not isinstance(db125_cfg, dict):
            return config

        tags = db125_cfg.setdefault('tags', {})
        if not isinstance(tags, dict):
            tags = {}
            db125_cfg['tags'] = tags
        db125_cfg['total_size'] = max(int(db125_cfg.get('total_size', 32) or 32), 32)
        return config

    base_config = {}
    try:
        with open(REPO_CONFIG_PATH, 'r') as f:
            base_config = json.load(f)
    except FileNotFoundError:
        base_config = {
            "plc": {
                "ip": "192.168.7.2",
                "rack": 0,
                "slot": 1,
                "db123": {"db_number": 123, "total_size": 80, "tags": {}},
                "db124": {"db_number": 124, "total_size": 8, "tags": {}},
                "poll_interval": 2.0
            },
            "server": {"port": 8080}
        }
    except Exception as e:
        logger.error(f"Error loading repo config ({REPO_CONFIG_PATH}): {e}")
        base_config = {}

    try:
        if os.path.exists(LOCAL_CONFIG_PATH):
            with open(LOCAL_CONFIG_PATH, 'r') as f:
                local_override = json.load(f)
            return _normalize_db125(_deep_merge(base_config, local_override))
    except Exception as e:
        logger.error(f"Error loading local config override ({LOCAL_CONFIG_PATH}): {e}")

    return _normalize_db125(base_config)

def delete_old_counter_images(counter_number: int):
    """
    Delete all old images for a specific counter number, keeping only the most recent one
    
    Args:
        counter_number: Counter number to clean up
    """
    try:
        if not os.path.exists(COUNTER_IMAGES_DIR):
            return
        
        # Find all images for this counter
        prefix = f"counter_{counter_number}_"
        counter_images = []
        
        for filename in os.listdir(COUNTER_IMAGES_DIR):
            if filename.startswith(prefix) and filename.endswith('.jpg'):
                filepath = os.path.join(COUNTER_IMAGES_DIR, filename)
                stat = os.stat(filepath)
                counter_images.append((filepath, stat.st_mtime, filename))
        
        # Sort by modification time (most recent first)
        counter_images.sort(key=lambda x: x[1], reverse=True)
        
        # Delete all except the most recent one
        if len(counter_images) > 1:
            for filepath, _, filename in counter_images[1:]:  # Skip first (most recent)
                try:
                    os.remove(filepath)
                    logger.debug(f"Deleted old counter {counter_number} image: {filename}")
                except Exception as e:
                    logger.warning(f"Failed to delete {filename}: {e}")
    
    except Exception as e:
        logger.error(f"Error deleting old counter images: {e}", exc_info=True)

def find_most_central_counter(detected_objects: List[Dict], frame_shape: tuple, 
                              selection_method: str = 'most_central') -> Optional[Dict]:
    """
    Find a single counter from multiple detected objects based on selection method
    
    Args:
        detected_objects: List of detected counter objects
        frame_shape: Tuple of (height, width) of the frame
        selection_method: Method to select counter - 'most_central', 'largest', 'smallest', 
                         'leftmost', 'rightmost', 'topmost', 'bottommost'
    
    Returns:
        The selected counter object, or None if no objects detected
    """
    if not detected_objects:
        return None
    
    if len(detected_objects) == 1:
        return detected_objects[0]
    
    frame_height, frame_width = frame_shape[:2]
    image_center_x = frame_width // 2
    image_center_y = frame_height // 2
    
    best_counter = None
    
    if selection_method == 'most_central':
        # Find counter closest to image center
        min_distance = float('inf')
        for obj in detected_objects:
            obj_center = obj.get('center')
            if obj_center:
                center_x, center_y = obj_center
            else:
                center_x = obj.get('x', 0) + obj.get('width', 0) // 2
                center_y = obj.get('y', 0) + obj.get('height', 0) // 2
            
            distance = ((center_x - image_center_x) ** 2 + (center_y - image_center_y) ** 2) ** 0.5
            if distance < min_distance:
                min_distance = distance
                best_counter = obj
    
    elif selection_method == 'largest':
        # Find counter with largest area
        max_area = 0
        for obj in detected_objects:
            area = obj.get('area', 0)
            if area > max_area:
                max_area = area
                best_counter = obj
    
    elif selection_method == 'smallest':
        # Find counter with smallest area
        min_area = float('inf')
        for obj in detected_objects:
            area = obj.get('area', 0)
            if area < min_area:
                min_area = area
                best_counter = obj
    
    elif selection_method == 'leftmost':
        # Find counter with leftmost X position
        min_x = float('inf')
        for obj in detected_objects:
            x = obj.get('x', 0)
            if x < min_x:
                min_x = x
                best_counter = obj
    
    elif selection_method == 'rightmost':
        # Find counter with rightmost X position
        max_x = -1
        for obj in detected_objects:
            x = obj.get('x', 0) + obj.get('width', 0)
            if x > max_x:
                max_x = x
                best_counter = obj
    
    elif selection_method == 'topmost':
        # Find counter with topmost Y position
        min_y = float('inf')
        for obj in detected_objects:
            y = obj.get('y', 0)
            if y < min_y:
                min_y = y
                best_counter = obj
    
    elif selection_method == 'bottommost':
        # Find counter with bottommost Y position
        max_y = -1
        for obj in detected_objects:
            y = obj.get('y', 0) + obj.get('height', 0)
            if y > max_y:
                max_y = y
                best_counter = obj
    
    else:
        # Default to most_central if unknown method
        logger.warning(f"Unknown selection method: {selection_method}, using 'most_central'")
        return find_most_central_counter(detected_objects, frame_shape, 'most_central')
    
    return best_counter

def find_matching_counter(obj: Dict, existing_counters: Dict[int, Dict]) -> int:
    """
    Try to match a detected object to an existing counter based on position similarity
    
    Args:
        obj: Detected object with x, y, center coordinates
        existing_counters: Dictionary mapping counter_number -> {x, y, center}
    
    Returns:
        Matching counter number if found, or None
    """
    if not existing_counters:
        return None
    
    obj_center = obj.get('center', (obj.get('x', 0) + obj.get('width', 0) // 2, 
                                    obj.get('y', 0) + obj.get('height', 0) // 2))
    obj_x, obj_y = obj_center
    
    # Position matching threshold (pixels) - counters within this distance are considered the same
    # Load from config if available
    config = load_config()
    vision_config = config.get('vision', {})
    POSITION_THRESHOLD = vision_config.get('position_matching_threshold', 100)  # Default 100 pixels tolerance
    
    best_match = None
    best_distance = float('inf')
    
    for counter_num, counter_info in existing_counters.items():
        counter_center = counter_info.get('center', (counter_info.get('x', 0), counter_info.get('y', 0)))
        counter_x, counter_y = counter_center
        
        # Calculate distance between centers
        distance = ((obj_x - counter_x) ** 2 + (obj_y - counter_y) ** 2) ** 0.5
        
        if distance < POSITION_THRESHOLD and distance < best_distance:
            best_match = counter_num
            best_distance = distance
    
    return best_match

def load_existing_counter_positions() -> Dict[int, Dict]:
    """
    Load positions of existing counters from JSON file
    Stores counter_number -> {x, y, center, last_seen_timestamp}
    """
    existing = {}
    try:
        if os.path.exists(COUNTER_POSITIONS_FILE):
            with open(COUNTER_POSITIONS_FILE, 'r') as f:
                existing = json.load(f)
                # Convert keys back to int
                existing = {int(k): v for k, v in existing.items()}
    except Exception as e:
        logger.warning(f"Error loading counter positions: {e}")
    
    # Also check for counters that have images but no position data
    if os.path.exists(COUNTER_IMAGES_DIR):
        for filename in os.listdir(COUNTER_IMAGES_DIR):
            if filename.startswith('counter_') and filename.endswith('.jpg'):
                parts = filename.split('_')
                if len(parts) >= 2:
                    try:
                        counter_num = int(parts[1])
                        if counter_num not in existing:
                            existing[counter_num] = {'has_image': True}
                    except ValueError:
                        pass
    return existing

def save_counter_positions(counter_positions: Dict[int, Dict]):
    """Save counter positions to JSON file"""
    try:
        os.makedirs(COUNTER_IMAGES_DIR, exist_ok=True)
        with open(COUNTER_POSITIONS_FILE, 'w') as f:
            json.dump(counter_positions, f, indent=2)
    except Exception as e:
        logger.error(f"Error saving counter positions: {e}")

def load_counter_defect_results() -> Dict[str, Dict]:
    """Load stored defect detection results for counters"""
    try:
        if os.path.exists(COUNTER_DEFECTS_FILE):
            with open(COUNTER_DEFECTS_FILE, 'r') as f:
                return json.load(f)
    except Exception as e:
        logger.warning(f"Error loading counter defect results: {e}")
    return {}

def save_counter_defect_results(results: Dict[str, Dict]):
    """Persist defect detection results"""
    try:
        with open(COUNTER_DEFECTS_FILE, 'w') as f:
            json.dump(results, f, indent=2)
    except Exception as e:
        logger.error(f"Error saving counter defect results: {e}")

def record_counter_defect_result(counter_number: int, image_path: str, defect_results: Dict):
    """Store defect detection results for a counter"""
    results = load_counter_defect_results()
    results[str(counter_number)] = {
        'counter_number': counter_number,
        'image_path': image_path,
        'timestamp': time.time(),
        'defect_results': defect_results
    }
    save_counter_defect_results(results)

def counter_image_exists(counter_number: int) -> bool:
    """
    Check if an image already exists for a counter number
    
    Args:
        counter_number: Counter number to check
    
    Returns:
        True if image exists, False otherwise
    """
    try:
        prefix = f"counter_{counter_number}_"
        if os.path.exists(COUNTER_IMAGES_DIR):
            for filename in os.listdir(COUNTER_IMAGES_DIR):
                if filename.startswith(prefix) and filename.endswith('.jpg'):
                    return True
        return False
    except Exception as e:
        logger.error(f"Error checking if counter image exists: {e}")
        return False

def save_counter_image(frame: np.ndarray, obj: Dict, counter_number: int, timestamp: float) -> str:
    """
    Crop and save a detected counter image with timestamp
    Only saves if 15 seconds have passed since last save for this counter
    Deletes the previous image for this counter before saving the new one
    
    Args:
        frame: Original camera frame
        obj: Detected object dictionary with x, y, width, height
        counter_number: Counter number (1, 2, 3, etc.)
        timestamp: Detection timestamp
    
    Returns:
        Path to saved image file, or None if failed or too soon since last save
    """
    try:
        # Check if 15 seconds have passed since last save for this counter
        SAVE_INTERVAL_SECONDS = 15
        last_save_time = counter_last_save_time.get(counter_number, 0)
        time_since_last_save = timestamp - last_save_time
        
        if time_since_last_save < SAVE_INTERVAL_SECONDS:
            # Too soon, skip saving
            logger.debug(f"Counter {counter_number}: Only {time_since_last_save:.1f}s since last save, skipping (need {SAVE_INTERVAL_SECONDS}s)")
            return None
        
        # Delete previous image(s) for this counter
        prefix = f"counter_{counter_number}_"
        if os.path.exists(COUNTER_IMAGES_DIR):
            deleted_count = 0
            for filename in os.listdir(COUNTER_IMAGES_DIR):
                if filename.startswith(prefix) and filename.endswith('.jpg'):
                    filepath = os.path.join(COUNTER_IMAGES_DIR, filename)
                    try:
                        os.remove(filepath)
                        deleted_count += 1
                        logger.debug(f"Deleted previous counter {counter_number} image: {filename}")
                    except Exception as e:
                        logger.warning(f"Error deleting previous image {filename}: {e}")
            if deleted_count > 0:
                logger.info(f"Deleted {deleted_count} previous image(s) for counter {counter_number}")
        
        # Get bounding box coordinates
        x = obj.get('x', 0)
        y = obj.get('y', 0)
        w = obj.get('width', 0)
        h = obj.get('height', 0)
        
        # Add minimal padding around the counter (reduced from 20 to 5 for tighter crop)
        padding = 5
        x1 = max(0, x - padding)
        y1 = max(0, y - padding)
        x2 = min(frame.shape[1], x + w + padding)
        y2 = min(frame.shape[0], y + h + padding)
        
        # Crop the image
        cropped = frame[y1:y2, x1:x2]
        
        if cropped.size == 0:
            logger.warning(f"Empty crop for counter {counter_number}")
            return None
        
        # Create filename with timestamp
        dt = datetime.fromtimestamp(timestamp)
        filename = f"counter_{counter_number}_{dt.strftime('%Y%m%d_%H%M%S_%f')[:-3]}.jpg"
        filepath = os.path.join(COUNTER_IMAGES_DIR, filename)
        
        # Save the cropped image
        cv2.imwrite(filepath, cropped)
        logger.info(f"Saved counter {counter_number} image: {filename} (after {time_since_last_save:.1f}s)")

        # Update last save time
        counter_last_save_time[counter_number] = timestamp

        # Automatically analyze the saved counter image for defects
        auto_analyze_counter_image(counter_number, filepath)

        return filepath
    except Exception as e:
        logger.error(f"Error saving counter image: {e}", exc_info=True)
        return None

def auto_analyze_counter_image(counter_number: int, image_path: str):
    """Automatically analyze a saved counter image for defects and store the result"""
    try:
        image = cv2.imread(image_path)
        if image is None:
            logger.warning(f"Auto defect analysis skipped for Counter {counter_number} - could not read image")
            return
        defect_results = detect_color_defects(image)
        record_counter_defect_result(counter_number, image_path, defect_results)
        logger.info(f"Auto defect analysis completed for Counter {counter_number}")
    except Exception as e:
        logger.error(f"Error auto-analyzing counter {counter_number}: {e}", exc_info=True)

def save_config(config):
    """Save runtime config to local override file outside the git repo."""
    os.makedirs(LOCAL_CONFIG_DIR, exist_ok=True)
    with open(LOCAL_CONFIG_PATH, 'w') as f:
        json.dump(config, f, indent=2)

def get_saved_object_params() -> Dict[str, int]:
    """Get persisted vision-system-new object parameters from config.json."""
    config = load_config()
    camera_cfg = config.get('camera', {})
    saved = camera_cfg.get('object_params', {})
    min_area = int(saved.get('min_area', 500))
    max_area = int(saved.get('max_area', 50000))
    if min_area < 1:
        min_area = 500
    if max_area < min_area:
        max_area = max(min_area, 50000)
    return {
        'min_area': min_area,
        'max_area': max_area
    }


def init_clients():
    """Initialize PLC and camera clients from config"""
    global plc_client, camera_service

    config = load_config()

    # PLC settings - NEW WORKER ARCHITECTURE
    plc_config = config['plc']
    plc_worker = None
    plc_client = None
    try:
        # Initialize new PLC worker (will be started after camera_service is ready)
        # Worker initialization deferred until after camera_service creation
        logger.info("PLC worker initialization deferred until camera service ready")
    except Exception as e:
        logger.error(f"Failed to prepare PLC worker: {e} - PLC features will be disabled")
        plc_worker = None
        plc_client = None


    # Camera settings
    camera_config = config.get('camera', {})
    camera_service = CameraService(
        camera_index=camera_config.get('index', 0),
        width=camera_config.get('width', 640),
        height=camera_config.get('height', 480)
    )
    # Load crop settings if available
    # Camera-side crop temporarily disabled — re-enable by uncommenting this
    # block. config.camera.crop is still respected by everything else, this
    # just stops it being applied to read_frame() output (and therefore to
    # the YOLO pipeline and the Capture Training Image button).
    # crop_config = camera_config.get('crop', {})
    # if crop_config:
    #     camera_service.set_crop(
    #         enabled=crop_config.get('enabled', False),
    #         x=crop_config.get('x', 0),
    #         y=crop_config.get('y', 0),
    #         width=crop_config.get('width', 100),
    #         height=crop_config.get('height', 100)
    #     )
    # Load focus settings if available (applied via v4l2-ctl after every open).
    focus_config = camera_config.get('focus') or {}
    camera_service.focus_autofocus = bool(focus_config.get('autofocus', False))
    try:
        camera_service.focus_value = int(focus_config.get('value', 550))
    except (TypeError, ValueError):
        camera_service.focus_value = 550
    # Load arbitrary v4l2 controls (brightness, contrast, etc.). These
    # get re-applied via v4l2-ctl after every camera open — see
    # camera_service.apply_v4l2_controls_dict.
    raw_v4l2 = camera_config.get('v4l2_controls') or {}
    cleaned_v4l2 = {}
    for k, v in raw_v4l2.items():
        try:
            cleaned_v4l2[str(k)] = int(v)
        except (TypeError, ValueError):
            continue
    camera_service.v4l2_controls = cleaned_v4l2
    # Load detection ROI settings if available
    detection_roi_config = camera_config.get('detection_roi', {})
    if detection_roi_config:
        camera_service.set_detection_roi(
            enabled=detection_roi_config.get('enabled', False),
            x=detection_roi_config.get('x', 0),
            y=detection_roi_config.get('y', 0),
            width=detection_roi_config.get('width', 100),
            height=detection_roi_config.get('height', 100)
        )
    # Initialize camera and keep it always active
    def _camera_retry_thread():
        """Background thread: retries camera init, escalates to USB reset then reboot."""
        consecutive_failures = 0
        usb_reset_done = False

        while True:
            time.sleep(5)
            if camera_service is None:
                continue
            try:
                cam_ok = camera_service.camera is not None and camera_service.camera.isOpened()
                if not cam_ok:
                    ok = camera_service.initialize_camera()
                    if ok:
                        logger.info("Camera initialized successfully (retry after %d failures)", consecutive_failures)
                        consecutive_failures = 0
                        usb_reset_done = False
                        break  # Camera is up — stop retrying
                    else:
                        if _camera_device_present():
                            consecutive_failures += 1
                            logger.debug("Camera init failed (attempt %d)", consecutive_failures)
                            if consecutive_failures == 12 and not usb_reset_done:
                                logger.warning(
                                    "Camera unresponsive for ~60 s — attempting USB soft reset"
                                )
                                usb_reset_done = True
                                _usb_camera_reset()
                                consecutive_failures = 0
                            elif usb_reset_done and consecutive_failures >= 12:
                                logger.warning(
                                    "Camera still unresponsive after USB reset — no camera available, continuing without it"
                                )
                                break
                        else:
                            consecutive_failures = 0
            except Exception:
                pass

    try:
        success = camera_service.initialize_camera()
        if success:
            logger.info("Camera initialized and will stay always active")
        else:
            logger.warning("Camera initialization failed - will retry automatically")
            threading.Thread(target=_camera_retry_thread, daemon=True).start()
    except Exception as e:
        logger.warning(f"Camera initialization failed (may not be connected): {e}")
        threading.Thread(target=_camera_retry_thread, daemon=True).start()

    # YOLO model is now loaded in the separate vision-service process
    # No need to load it here - all YOLO calls go through vision service
    logger.info("YOLO detection will be handled by vision-service (separate process)")

    # Initialize NEW PLC worker (now that camera_service is ready)
    try:
        logger.info("🔧 Initializing NEW PLC worker architecture...")
        plc_worker = init_plc_worker(
            plc_ip=plc_config['ip'],
            camera_service=camera_service,
            vision_callback=process_vision_cycle_new,
            cycle_time_ms=plc_config.get('cycle_time_ms', 100),
            db123_config=plc_config.get('db123', {}),
            db124_config=get_camera_db_config(config),
            db125_config=get_robot_db_config(config)
        )
        plc_worker.robot_connected_provider = lambda: bool(robot_arm_bridge_state.get('connected'))
        plc_worker.handshake_status_provider = _plc_handshake_status
        # USB camera connected = OpenCV VideoCapture is open. PoE-camera probe
        # thread is no longer started while the USB pipeline owns vision.
        # start_poe_camera_probe_thread()
        plc_worker.camera_connected_provider = lambda: bool(
            camera_service is not None
            and camera_service.camera is not None
            and camera_service.camera.isOpened()
        )
        # Try to establish robot-arm bridge at startup so DB125.DBX0.0
        # can reflect real bridge connectivity even before UI polling starts.
        try:
            ensure_robot_arm_bridge_connected()
        except Exception as bridge_err:
            logger.warning(f"Robot arm bridge startup connect failed: {bridge_err}")
        # Start the background thread that forwards PLC commands to the robot
        # arm even when nobody has robot-arm.html open in a browser.
        start_plc_auto_move_thread()
        start_plc_end_effector_thread()
        start_plc_telemetry_writer()
        start_position_logger()
        start_collision_auto_restart()
        start_fault_monitor()
        try:
            oee_logger.start(plc_worker)   # own thread; only reads the worker cache
        except Exception as oee_err:
            logger.error(f"OEE logger failed to start: {oee_err}")
        # Create compatibility wrapper for gradual migration
        plc_client = PLCClientCompatWrapper(plc_worker)
        logger.info("✅ NEW PLC worker started (100ms cycle, cache-based reads)")
    except Exception as e:
        logger.error(f"Failed to initialize PLC worker: {e}")
        plc_worker = None
        plc_client = None

    logger.info(f"Clients initialized - PLC: {plc_config['ip']}")

# ==================================================
# REST API Endpoints
# ==================================================

@app.route('/api/health', methods=['GET'])
def health_check():
    """Health check endpoint"""
    return jsonify({
        'status': 'ok',
        'timestamp': time.time()
    })

def _get_cpu_temperature_celsius() -> Optional[float]:
    """Read Raspberry Pi CPU temperature. Returns None if unavailable.

    Primary source is the kernel thermal sysfs file, which is world-readable and
    needs no elevated privileges. vcgencmd is only a fallback: it opens /dev/vcio,
    which on this Pi is root-only (crw------- root root), so it fails for the
    unprivileged 'pi' user the smart-factory service runs as.
    """
    try:
        with open('/sys/class/thermal/thermal_zone0/temp', 'r', encoding='utf-8') as thermal_file:
            milli_c = int(thermal_file.read().strip())
            if milli_c > 0:
                return round(milli_c / 1000.0, 1)
    except Exception:
        pass
    try:
        result = subprocess.run(
            ['vcgencmd', 'measure_temp'],
            capture_output=True,
            text=True,
            timeout=2
        )
        output = (result.stdout or '').strip()
        match = re.search(r'temp=([\d\.]+)', output)
        if match:
            return float(match.group(1))
    except Exception:
        pass
    return None

def _get_memory_mb() -> Dict[str, int]:
    """Read total/used memory (MB) from /proc/meminfo."""
    total_kb = 0
    available_kb = 0
    try:
        with open('/proc/meminfo', 'r', encoding='utf-8') as meminfo_file:
            for line in meminfo_file:
                if line.startswith('MemTotal:'):
                    total_kb = int(line.split()[1])
                elif line.startswith('MemAvailable:'):
                    available_kb = int(line.split()[1])
        if total_kb > 0:
            used_kb = max(total_kb - available_kb, 0)
            return {
                'totalMB': round(total_kb / 1024),
                'usedMB': round(used_kb / 1024)
            }
    except Exception:
        pass
    return {
        'totalMB': 0,
        'usedMB': 0
    }

def _get_uptime_seconds() -> float:
    """Read system uptime in seconds."""
    try:
        with open('/proc/uptime', 'r', encoding='utf-8') as uptime_file:
            value = uptime_file.read().split()[0]
            return float(value)
    except Exception:
        return 0.0

@app.route('/api/edge-device-stats', methods=['GET'])
def edge_device_stats():
    """Same-origin edge stats endpoint used by edge-device-stats.html."""
    try:
        load1 = 0.0
        load5 = 0.0
        load15 = 0.0
        try:
            load_values = os.getloadavg()
            load1 = float(load_values[0])
            load5 = float(load_values[1])
            load15 = float(load_values[2])
        except Exception:
            pass

        response = {
            'cpu': {
                'load1': load1,
                'load5': load5,
                'load15': load15,
                'coreCount': int(os.cpu_count() or 0)
            },
            'memory': _get_memory_mb(),
            'uptimeSeconds': _get_uptime_seconds(),
            'temperatureCelsius': _get_cpu_temperature_celsius()
        }
        return jsonify(response)
    except Exception as e:
        logger.error(f"Error in edge_device_stats endpoint: {e}")
        return jsonify({
            'error': str(e),
            'cpu': {'load1': 0.0, 'load5': 0.0, 'load15': 0.0, 'coreCount': int(os.cpu_count() or 0)},
            'memory': {'totalMB': 0, 'usedMB': 0},
            'uptimeSeconds': 0.0,
            'temperatureCelsius': None
        }), 500

@app.route('/log', methods=['POST'])
def log_message():
    """Accept client log messages from digital twin (prevents 405 errors)"""
    try:
        data = request.json or {}
        msg = data.get('message', '')
        if msg:
            logger.debug(f"[DigitalTwin] {msg}")
        return jsonify({'ok': True})
    except Exception:
        return jsonify({'ok': True})  # Never fail client

@app.route('/api/data', methods=['GET'])
def get_all_data():
    """Get all data in a single request to minimize PLC load"""
    # Default values - don't try to connect to PLC
    target_pose = {'x': 0.0, 'y': 0.0, 'z': 0.0}
    control_bits = {}
    plc_ip = 'unknown'
    if plc_client and hasattr(plc_client, 'ip'):
        plc_ip = plc_client.ip
    plc_status = {'connected': False, 'ip': plc_ip, 'last_error': 'PLC not available'}
    
    if plc_client:
        try:
            plc_status = plc_client.get_status()
            if plc_status.get('connected', False):
                try:
                    target_pose = plc_client.read_target_pose()
                    control_bits = plc_client.read_control_bits()
                except Exception as e:
                    logger.debug(f"PLC read error: {e}")
                    target_pose = {'x': 0.0, 'y': 0.0, 'z': 0.0}
                    control_bits = {}
        except Exception as e:
            logger.debug(f"PLC status check failed: {e}")
            plc_ip = 'unknown'
            if plc_client and hasattr(plc_client, 'ip'):
                plc_ip = plc_client.ip
            plc_status = {'connected': False, 'ip': plc_ip, 'last_error': str(e)}

    # Robot arm (ST3215 bridge) from the cached bridge state - no bridge I/O here
    arm_xyz = (robot_arm_bridge_state.get('last_status') or {}).get('currentXYZ') or {}
    arm_pose = {
        'x': arm_xyz.get('x', 0.0),
        'y': arm_xyz.get('y', 0.0),
        'z': arm_xyz.get('z', 0.0),
        'r': 0.0
    }

    return jsonify({
        'plc': {
            'status': plc_status,
            'pose': target_pose,
            'control': control_bits
        },
        'robot': {
            'status': {
                'connected': bool(robot_arm_bridge_state.get('connected')),
                'last_error': robot_arm_bridge_state.get('last_error') or ''
            },
            'pose': arm_pose
        }
    })

@app.route('/api/plc/status', methods=['GET'])
def plc_status():
    """Get PLC connection status"""
    try:
        if plc_client is None:
            return jsonify({'connected': False, 'ip': 'unknown', 'last_error': 'PLC client not initialized'})
        status = plc_client.get_status()
        return jsonify(status)
    except Exception as e:
        logger.error(f"Error in plc_status endpoint: {e}")
        return jsonify({'connected': False, 'ip': 'unknown', 'last_error': str(e)}), 500

@app.route('/api/test', methods=['GET'])
def test_endpoint():
    """Simple test endpoint to verify backend is responding"""
    return jsonify({
        'success': True,
        'message': 'Backend is responding',
        'timestamp': time.time()
    })

@app.route('/api/plc/connect', methods=['POST'])
def plc_connect():
    """Connect to PLC"""
    if plc_client is None:
        return jsonify({
            'success': False,
            'connected': False,
            'error': 'PLC client not initialized'
        })
    success = plc_client.connect()
    return jsonify({
        'success': success,
        'connected': plc_client.is_connected(),
        'error': plc_client.last_error if not success else None
    })

@app.route('/api/plc/disconnect', methods=['POST'])
def plc_disconnect():
    """Disconnect from PLC"""
    if plc_client is not None:
        plc_client.disconnect()
    return jsonify({'success': True})

@app.route('/api/plc/pose', methods=['GET'])
def get_plc_pose():
    """Get target pose from PLC"""
    # Don't try to connect - just return default if not connected
    try:
        if plc_client:
            if plc_client.is_connected():
                pose = plc_client.read_target_pose()
                return jsonify(pose)
        return jsonify({'x': 0.0, 'y': 0.0, 'z': 0.0})
    except Exception as e:
        logger.debug(f"PLC pose read error: {e}")
        return jsonify({'x': 0.0, 'y': 0.0, 'z': 0.0})

@app.route('/api/plc/pose', methods=['POST'])
def set_plc_pose():
    """Write current pose to PLC"""
    try:
        data = request.json
        if not all(k in data for k in ['x', 'y', 'z']):
            return jsonify({'error': 'Missing x, y, or z'}), 400

        # Don't try to connect - only write if already connected
        if plc_client:
            if plc_client.is_connected():
                success = plc_client.write_current_pose(data)
                return jsonify({'success': success})
        return jsonify({'success': False, 'error': 'PLC not available'})
    except Exception as e:
        logger.debug(f"PLC pose write error: {e}")
        return jsonify({'success': False, 'error': 'PLC not available'})

@app.route('/api/plc/control', methods=['GET'])
def get_control_bits():
    """Get all control bits"""
    # Default values - don't try to connect
    default_bits = {
        'start': False, 'stop': False, 'home': False, 'estop': False,
        'suction': False, 'ready': False, 'busy': False, 'error': False
    }
    try:
        if plc_client:
            if plc_client.is_connected():
                bits = plc_client.read_control_bits()
                return jsonify(bits)
        return jsonify(default_bits)
    except Exception as e:
        logger.debug(f"PLC control bits read error: {e}")
        return jsonify(default_bits)

@app.route('/api/plc/control/<bit_name>', methods=['POST'])
def set_control_bit(bit_name):
    """Set a single control bit"""
    try:
        data = request.json
        value = data.get('value', False)

        # Don't try to connect - only write if already connected
        if plc_client:
            if plc_client.is_connected():
                success = plc_client.write_control_bit(bit_name, value)
                return jsonify({'success': success})
        return jsonify({'success': False, 'error': 'PLC not available'})
    except Exception as e:
        logger.debug(f"PLC control bit write error: {e}")
        return jsonify({'success': False, 'error': 'PLC not available'})



def close_robot_arm_bridge():
    """Close active RobotArmv3 Pi WebSocket connection."""
    ws = robot_arm_bridge_state.get('ws')
    if ws:
        try:
            ws.close()
        except Exception:
            pass
    was_connected = bool(robot_arm_bridge_state.get('connected'))
    robot_arm_bridge_state['ws'] = None
    robot_arm_bridge_state['connected'] = False
    try:
        queue_robot_status(connected=False, busy=False)
    except Exception:
        pass
    if was_connected:
        log_event('robot', 'bridge_disconnected',
                  'robot arm bridge WebSocket closed',
                  severity=SEVERITY_WARN,
                  host=robot_arm_bridge_state.get('host'),
                  port=robot_arm_bridge_state.get('port'))


def _get_bridge_status_with_xyz() -> Dict[str, Any]:
    """Fetch getStatus and attach a `currentXYZ` computed via forward
    kinematics. The old bridge's getStatus included currentXYZ directly
    (computed server-side); the new RobotArmv3 bridge only reports per-joint
    angleDegrees, so we derive the TCP position ourselves — this keeps every
    downstream reader of `currentXYZ` (auto-move tolerance checks, the
    position logger, PLC writeback) working unchanged.

    Must be called while holding robot_arm_bridge_lock with an open
    connection, same as a bare send_robot_arm_command call.
    """
    response = send_robot_arm_command({'command': 'getStatus'})
    try:
        joints = response.get('joints') or []
        angles = [j.get('angleDegrees', 0.0) for j in joints]
        if angles:
            fk = send_robot_arm_command({'command': 'kinematicsForwardKinematics', 'jointAngles': angles})
            position = (fk or {}).get('result', {}).get('position')
            if position:
                response['currentXYZ'] = position
    except Exception as e:
        logger.debug(f'currentXYZ derivation skipped: {e}')
    return response


def open_robot_arm_bridge(host: str, port: int):
    """Open a fresh RobotArmv3 Pi WebSocket connection and store it in bridge state."""
    ws_url = f"ws://{host}:{port}"
    close_robot_arm_bridge()
    ws = websocket.create_connection(ws_url, timeout=3)

    # Pi service sends a welcome message on connect; read and ignore.
    try:
        _welcome_message = ws.recv()
    except Exception:
        _welcome_message = None

    robot_arm_bridge_state['ws'] = ws
    robot_arm_bridge_state['connected'] = True
    robot_arm_bridge_state['host'] = host
    robot_arm_bridge_state['port'] = port
    robot_arm_bridge_state['last_error'] = None
    try:
        queue_robot_status(connected=True)
    except Exception:
        pass
    try:
        # executeLinearMove refuses to run without an explicit control
        # session (unlike moveJoint/stopAll, which auto-grant on first use) —
        # claim it once up front so the auto-move loop's first linear move
        # doesn't fail on a fresh connection.
        send_robot_arm_command({'command': 'takeControl', 'clientName': 'sf2-backend'})
    except Exception as e:
        logger.warning(f'Could not take robot arm control session on connect: {e}')
    try:
        # The bridge forgets this on every restart, so push it on every connect.
        send_robot_arm_command({'command': 'kinematicsSetLockedJoints', 'joints': _locked_joints_config()})
    except Exception as e:
        logger.warning(f'Could not apply locked joints on connect: {e}')
    log_event('robot', 'bridge_connected',
              f'robot arm bridge connected to {host}:{port}',
              severity=SEVERITY_INFO, host=host, port=port)
    return ws


def _locked_joints_config() -> Dict[str, float]:
    """Joints the IK holds at a fixed angle: config robot_arm.locked_joints, e.g. {"4": 0}."""
    try:
        cfg = (load_config().get('robot_arm') or {}).get('locked_joints')
        if isinstance(cfg, dict):
            return {str(int(k)): float(v) for k, v in cfg.items()}
    except (TypeError, ValueError):
        pass
    return {}


def _default_tool_orientation() -> Optional[Dict[str, float]]:
    """Tool vector applied to every Cartesian move that doesn't pass its own: straight
    down. Config robot_arm.tool_down (default true); false = position-only IK."""
    # Ben's bridge solves 'straight down' exactly (kinematicsService.js, bb4035c) and falls back to its
    # numerical solver, which can tilt the tool, when no vertical pose exists at that point.
    if _tool_down_enabled():
        return dict(DEFAULT_TCP_DOWN_ORIENTATION)
    return None


def _tool_down_enabled() -> bool:
    """Config robot_arm.tool_down (Positions tab 'Tool down' tick, default ON): Cartesian moves ask
    the bridge for the tool pointing straight down."""
    try:
        return bool((load_config().get('robot_arm') or {}).get('tool_down', True))
    except (TypeError, ValueError):
        return True


def ensure_robot_arm_bridge_connected():
    """Reconnect to the configured/default Pi bridge if the current socket is down."""
    if robot_arm_bridge_state.get('connected') and robot_arm_bridge_state.get('ws'):
        return

    host = robot_arm_bridge_state.get('host') or ROBOT_ARM_BRIDGE_DEFAULT_HOST
    port = int(robot_arm_bridge_state.get('port') or ROBOT_ARM_BRIDGE_DEFAULT_PORT)
    open_robot_arm_bridge(host, port)


# The RobotArmv3 bridge pushes several message types to every connected
# client unsolicited — a `status` broadcast every ~20ms, and `jointConfigs`/
# `controlStatus` pushes on other clients' activity (rescans, control
# changes) — on the SAME socket we use for request/response. Worse, some of
# these share their type with the direct reply to a command (getStatus's
# reply is itself type `status`), so a broadcast can't be filtered out by
# type alone: we have to know which type we're actually waiting for.
# Reply types the bridge ALSO sends continuously/unsolicited, regardless of
# whether anyone asked — only `status` (~20ms). A command whose expected
# reply is one of these needs backlog draining (see send_robot_arm_command);
# every other command's reply type is only ever sent as a direct answer, so
# draining there would risk grabbing an unrelated reply of the same generic
# type (e.g. moveJoint and setTorqueAll both reply `success`).
_ROBOT_ARM_CONTINUOUS_BROADCAST_TYPES = {'status'}

_ROBOT_ARM_EXPECTED_RESPONSE_TYPES = {
    'getStatus': {'status'},
    'getJointConfigs': {'jointConfigs'},
    'moveJoint': {'success'},
    'stopJoint': {'success'},
    'stopAll': {'success'},
    'stopAllJoints': {'success'},
    'setServoAngle': {'success'},
    'setTorqueAll': {'success'},
    'setSpeed': {'success'},
    'setSpeedAll': {'success'},
    'setAcceleration': {'success'},
    'clearCollision': {'success'},
    'simulateCollision': {'success'},
    'rescanServos': {'success'},
    'kinematicsLoadURDF': {'kinematicsLoaded'},
    'kinematicsForwardKinematics': {'kinematicsForwardResult'},
    'kinematicsForwardKinematicsSteps': {'kinematicsForwardStepsResult'},
    'kinematicsForwardKinematicsBatch': {'kinematicsForwardBatchResult'},
    'kinematicsInverseKinematics': {'kinematicsInverseResult'},
    'kinematicsRefineOrientationWithAccuracy': {'kinematicsRefineOrientationResult'},
    'kinematicsGetInfo': {'kinematicsInfo'},
    'getEndTool': {'endTool'},
    'refreshEndTool': {'success'},
    'kinematicsSetLockedJoints': {'kinematicsLockedJoints'},
    'readServoEepromRaw': {'servoEepromRaw'},
    'toolGetServoSlewStatus': {'toolServoSlewStatus'},
    'readEndToolRegisters': {'endToolRegisters'},
    'toolSetServoSlewRate': {'success'},
    'toolSetServoCurrentLimit': {'success'},
    'toolReadCurrents': {'toolCurrents'},
    'toolReadAdc': {'toolAdc'},
    'toolGetStatus': {'toolStatus'},
    'toolGetPwmState': {'toolPwmState'},
    # Vacuum plunger pump + valve. Without this entry the first broadcast ('status') was taken as
    # the reply, so the PLC End_Effector looked refused with the plunger fitted (2026-11-30).
    'toolSetPwm': {'success'},
    'writeServoEepromRaw': {'success'},
    'toolSetServoEnabledAndAngle': {'success'},
    'toolSetServoEnabled': {'success'},
    'toolGetServoState': {'toolServoState'},
    'takeControl': {'controlStatus'},
    'releaseControl': {'controlStatus'},
    'lockControl': {'controlStatus'},
    'unlockControl': {'controlStatus'},
    'getControlStatus': {'controlStatus'},
    'executeLinearMove': {'linearPathStarted'},
    'abortLinearPath': {'success'},
}


def _needs_take_control(response: Dict[str, Any]) -> bool:
    """True when the bridge refused a command because nobody holds arm control. The wording has
    changed between bridge versions ('Call takeControl first' / 'Use Take control first')."""
    msg = str((response or {}).get('message', '')).lower()
    return 'takecontrol' in msg or 'take control' in msg or 'no app has arm control' in msg


def send_robot_arm_command(command_payload: Dict[str, Any]) -> Dict[str, Any]:
    """Send one command to the bridge. If the bridge refuses because nobody holds arm control (it
    releases control after an idle timeout), take control once and send it again, so every caller
    (page buttons, routes, gripper) self-heals instead of showing 'No app has arm control'."""
    response = _send_robot_arm_command_raw(command_payload)
    if (command_payload.get('command') not in ('takeControl', 'releaseControl', 'lockControl', 'unlockControl')
            and response.get('type') == 'error' and _needs_take_control(response)):
        _send_robot_arm_command_raw({'command': 'takeControl', 'clientName': 'sf2-backend', 'force': True})
        response = _send_robot_arm_command_raw(command_payload)
    return response


def _send_robot_arm_command_raw(command_payload: Dict[str, Any]) -> Dict[str, Any]:
    """Send one command to Pi service and return its reply.

    Waits specifically for the reply type this command produces (see
    _ROBOT_ARM_EXPECTED_RESPONSE_TYPES), or an `error`, skipping any
    unsolicited broadcast in between — see that map's comment for why type
    alone (without knowing what we asked for) isn't enough to tell a
    broadcast from our actual reply. Commands not in the map (rare/one-off)
    fall back to accepting the very next message, as before.

    For commands whose expected type overlaps a message the bridge also
    broadcasts continuously (currently just `status`, every ~20ms whether
    we read it or not), drains any further messages already sitting in the
    socket buffer (short timeout) and keeps the LAST match, not the first —
    otherwise a backlog of stale broadcasts queues up between calls and we
    keep returning the oldest queued one, confirmed live on 2026-09-09 as a
    `getStatus` reply frozen at the same cacheAgeMs/currentXYZ call after
    call. For every other command, returns the FIRST match: draining there
    would risk grabbing an unrelated reply that happens to share the same
    generic type (e.g. moveJoint and setTorqueAll both reply `success`) —
    also confirmed live, as a torque-off call returning a stray moveJoint
    "success" instead of its own.
    """
    ws = robot_arm_bridge_state.get('ws')
    if not ws or not robot_arm_bridge_state.get('connected'):
        raise RuntimeError('Robot arm bridge is not connected')

    command = command_payload.get('command')
    expected_types = _ROBOT_ARM_EXPECTED_RESPONSE_TYPES.get(command)
    should_drain = bool(expected_types) and not expected_types.isdisjoint(_ROBOT_ARM_CONTINUOUS_BROADCAST_TYPES)

    try:
        ws.send(json.dumps(command_payload))
        result = None
        original_timeout = ws.gettimeout()
        drain_deadline = None
        try:
            for _ in range(50):  # generous cap; broadcasts are ~20ms apart
                if result is not None:
                    # Draining backlog — only take what is already queued. A 50ms wait never
                    # expires while the bridge broadcasts every ~20ms (each call took 1-5s).
                    if drain_deadline is None:
                        drain_deadline = time.time() + 0.25
                    elif time.time() > drain_deadline:
                        break
                    ws.settimeout(0.005)
                try:
                    raw_response = ws.recv()
                except Exception:
                    if result is not None:
                        break  # backlog drained — no more messages waiting right now
                    raise
                response_data = json.loads(raw_response)
                resp_type = response_data.get('type')
                if resp_type == 'error':
                    return response_data  # errors are always fresh — no backlog concern
                if expected_types is None or resp_type in expected_types:
                    if not should_drain:
                        robot_arm_bridge_state['last_error'] = None
                        return response_data
                    result = response_data  # keep looking for a fresher one
        finally:
            ws.settimeout(original_timeout)
        if result is not None:
            robot_arm_bridge_state['last_error'] = None
            return result
        raise RuntimeError('No command response received (only broadcast messages)')
    except Exception as e:
        # If the Pi-side Node service restarted, websocket-client can keep a dead socket
        # object around and only fail on the next send/recv. Clear bridge state so the
        # UI gets a truthful reconnect-required error instead of reusing a broken socket.
        close_robot_arm_bridge()
        robot_arm_bridge_state['last_error'] = str(e)
        raise RuntimeError(f'Robot arm bridge connection lost: {e}')


def _robot_arm_dimensions_config() -> Dict[str, Any]:
    cfg = load_config().get('robot_arm_dimensions')
    return cfg if isinstance(cfg, dict) else DEFAULT_ROBOT_ARM_DIMENSIONS


def apply_saved_robot_arm_dimensions_to_bridge() -> Dict[str, Any]:
    """Send persisted runtime dimensions to the Pi service if the bridge is open."""
    config = _robot_arm_dimensions_config()
    response = send_robot_arm_command({
        'command': 'setKinematicsConfig',
        'config': config
    })
    if response.get('type') == 'error':
        raise RuntimeError(response.get('message') or 'Pi service rejected kinematics config')
    return response


@app.route('/api/robot-arm/connect', methods=['POST'])
def robot_arm_connect():
    """
    Connect Flask bridge to RobotArmv3 Pi service.
    Body (optional): { "host": "robot-arm.local", "port": 8090 }
    """
    data = request.get_json(silent=True) or {}
    host = data.get('host', ROBOT_ARM_BRIDGE_DEFAULT_HOST)
    port = int(data.get('port', ROBOT_ARM_BRIDGE_DEFAULT_PORT))

    with robot_arm_bridge_lock:
        try:
            open_robot_arm_bridge(host, port)
            try:
                apply_saved_robot_arm_dimensions_to_bridge()
            except Exception as dim_err:
                logger.warning(f"Could not apply saved robot arm dimensions on connect: {dim_err}")

            return jsonify({
                'success': True,
                'connected': True,
                'host': host,
                'port': port
            })
        except Exception as e:
            close_robot_arm_bridge()
            robot_arm_bridge_state['last_error'] = str(e)
            return jsonify({
                'success': False,
                'connected': False,
                'error': str(e)
            }), 500


@app.route('/api/robot-arm/disconnect', methods=['POST'])
def robot_arm_disconnect():
    """Disconnect Flask bridge from RobotArmv3 Pi service."""
    with robot_arm_bridge_lock:
        close_robot_arm_bridge()
        return jsonify({'success': True, 'connected': False})


@app.route('/api/robot-arm/move', methods=['POST'])
def robot_arm_move():
    """Move one robot arm joint. Body: { joint, angle }"""
    data = request.get_json(silent=True) or {}
    joint = data.get('joint')
    angle = data.get('angle')

    if joint is None or angle is None:
        return jsonify({'success': False, 'error': 'Missing required fields: joint, angle'}), 400

    with robot_arm_bridge_lock:
        try:
            response = send_robot_arm_command({
                'command': 'moveJoint',
                'joint': int(joint),
                'angle': float(angle)
            })
            success = response.get('type') == 'success'
            status_code = 200 if success else 400
            return jsonify({'success': success, 'bridge_response': response}), status_code
        except Exception as e:
            robot_arm_bridge_state['last_error'] = str(e)
            return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/robot-arm/stop', methods=['POST'])
def robot_arm_stop():
    """Stop all robot arm joints."""
    manual_route_state['abort'] = True
    with robot_arm_bridge_lock:
        try:
            response = send_robot_arm_command({'command': 'stopAll'})
            success = response.get('type') == 'success'
            status_code = 200 if success else 400
            return jsonify({'success': success, 'bridge_response': response}), status_code
        except Exception as e:
            robot_arm_bridge_state['last_error'] = str(e)
            return jsonify({'success': False, 'error': str(e)}), 500


# ── Manual "go to taught position" (Positions tab) ──────────────────────────
# Same safe routing the PLC auto-move uses (lift, home, above, down), run as a
# sequence of straight-line moves from a background thread so the HTTP call
# returns at once. /api/robot-arm/stop sets 'abort' and the thread bails out.
_TAUGHT_ORDER = ['home', 'pickup_above', 'pickup', 'pallet_above', 'pallet', 'inspection_above', 'inspection']
_TAUGHT_STATION = {'home': 'home', 'pickup': 'pickup', 'pallet': 'pallet', 'inspection': 'quarantine'}
manual_route_state = {'running': False, 'name': None, 'step': 0, 'steps': 0,
                      'abort': False, 'message': '', 'error': None}
manual_route_lock = threading.Lock()


def _refresh_bridge_status() -> bool:
    """Pull a fresh status (incl. XYZ) from the bridge into last_status."""
    with robot_arm_bridge_lock:
        ws = robot_arm_bridge_state.get('ws')
        if not (ws and robot_arm_bridge_state.get('connected')):
            return False
        ws.settimeout(10)
        try:
            robot_arm_bridge_state['last_status'] = _get_bridge_status_with_xyz()
        finally:
            ws.settimeout(3)
    return True


# Home is the all-zero joint pose (J1..J5 = 0 deg), reached by a joint-space move, not an
# XYZ target: XYZ Home was not repeatable (the solver picked a different posture each time
# and sag left the tip outside tolerance). J6 (wrist/tool roll) is left alone.
HOME_JOINT_SPEED_STEPS_PER_SEC = 300      # about 26 deg/s
HOME_JOINT_TOL_DEG = 3.0
HOME_JOINT_TIMEOUT_S = 40.0


def _go_home_joints(st: dict) -> None:
    """Drive joints 1-5 to 0 deg and wait until they are there, or have stopped moving."""
    with robot_arm_bridge_lock:
        ws = robot_arm_bridge_state.get('ws')
        if not (ws and robot_arm_bridge_state.get('connected')):
            raise RuntimeError('Robot arm bridge not connected')
        ws.settimeout(10)
        try:
            for j in range(1, 6):
                resp = send_robot_arm_command({'command': 'moveJoint', 'joint': j, 'angle': 0.0,
                                               'speed': HOME_JOINT_SPEED_STEPS_PER_SEC})
                if resp.get('type') not in ('success', 'moving'):
                    raise RuntimeError('Home move refused (J{}): {}'.format(j, resp.get('message') or resp.get('type')))
        finally:
            ws.settimeout(3)
    t0 = time.time()
    idle_polls = 0
    while True:
        if st['abort']:
            raise RuntimeError('Stopped')
        if _collision_latch():
            raise RuntimeError('Collision stop: servo overload, torque cut')
        if time.time() - t0 > HOME_JOINT_TIMEOUT_S:
            raise RuntimeError('Timed out moving to joint-zero Home')
        time.sleep(0.3)
        _refresh_bridge_status()
        joints = ((robot_arm_bridge_state.get('last_status') or {}).get('joints')) or []
        arm = [j for j in joints if 1 <= j.get('joint', 0) <= 5]
        if len(arm) < 5:
            continue
        worst = max(abs(float(j.get('angleDegrees', 0.0))) for j in arm)
        if worst <= HOME_JOINT_TOL_DEG:
            return
        # The guide's completion test: no joint moving for 3 status reads in a row.
        idle_polls = idle_polls + 1 if not any(j.get('isMoving') for j in arm) and time.time() - t0 > 1.5 else 0
        if idle_polls >= 3:
            raise RuntimeError('Home stopped {:.1f} deg short of joint zero'.format(worst))


J6_STEPS_PER_DEG = 11.37            # ST3215: 4096 steps per turn
J6_SPEED_DEFAULT_DEG_S = 35.0       # about 400 steps/s
J6_SPEED_MIN_DEG_S = 5.0
J6_SPEED_MAX_DEG_S = 150.0
J6_TOL_DEG = 3.0


def _j6_deg_per_sec() -> float:
    """Gripper (J6) rotation speed, config robot_arm.j6_deg_per_sec (set on the Gripper tab)."""
    try:
        v = float((load_config().get('robot_arm') or {}).get('j6_deg_per_sec', J6_SPEED_DEFAULT_DEG_S))
    except (TypeError, ValueError):
        v = J6_SPEED_DEFAULT_DEG_S
    return max(J6_SPEED_MIN_DEG_S, min(J6_SPEED_MAX_DEG_S, v))
J6_TIMEOUT_S = 15.0


def _set_j6_and_wait(st: dict, angle: float) -> None:
    """Rotate the gripper (J6) to a taught angle and wait until it is there."""
    st['message'] = 'Rotating gripper (J6) to {:.0f} deg'.format(angle)
    with robot_arm_bridge_lock:
        ws = robot_arm_bridge_state.get('ws')
        if not (ws and robot_arm_bridge_state.get('connected')):
            raise RuntimeError('Robot arm bridge not connected')
        ws.settimeout(10)
        try:
            resp = send_robot_arm_command({'command': 'moveJoint', 'joint': 6, 'angle': float(angle),
                                           'speed': int(round(_j6_deg_per_sec() * J6_STEPS_PER_DEG))})
        finally:
            ws.settimeout(3)
    if resp.get('type') not in ('success', 'moving'):
        raise RuntimeError('J6 rotation refused: {}'.format(resp.get('message') or resp.get('type')))
    t0 = time.time()
    last = None
    while True:
        if st['abort']:
            raise RuntimeError('Stopped')
        if _collision_latch():
            raise RuntimeError('Collision stop: servo overload, torque cut')
        time.sleep(0.3)
        _refresh_bridge_status()
        joints = ((robot_arm_bridge_state.get('last_status') or {}).get('joints')) or []
        j6 = next((j for j in joints if j.get('joint') == 6), None)
        if j6 is not None:
            last = float(j6.get('angleDegrees', 0.0))
            if abs(last - angle) <= J6_TOL_DEG:
                return
        if time.time() - t0 > J6_TIMEOUT_S:
            raise RuntimeError('Timed out rotating the gripper: J6 is at {} deg, wanted {:.0f} deg'.format(
                'unknown' if last is None else '{:.0f}'.format(last), angle))


def _route_failure_detail(st: dict, name: str, speed: float) -> str:
    """Multi-line explanation appended to a stopped route: the planned waypoints (with the
    failing one marked), where the arm is now, joint angles and loads, and the settings in force."""
    lines = []
    try:
        wps = st.get('wps') or []
        step = st.get('step') or 0
        if wps:
            parts = []
            for k, w in enumerate(wps, 1):
                label = 'Home (all joints 0)' if (name == 'home' and k == len(wps)) else '({:.0f}, {:.0f}, {:.0f})'.format(*w)
                parts.append(('>> ' if k == step else '') + '{}: {}'.format(k, label))
            lines.append('Route: ' + '  |  '.join(parts))
        last = robot_arm_bridge_state.get('last_status') or {}
        cur = _current_arm_xyz({})
        if cur is not None:
            lines.append('Arm now at ({:.0f}, {:.0f}, {:.0f}) mm'.format(*cur))
        joints = sorted(last.get('joints') or [], key=lambda j: j.get('joint', 0)) if isinstance(last, dict) else []
        if joints:
            lines.append('Joints: ' + ', '.join('J{} {:.0f}° ({:.0f}% load)'.format(
                j.get('joint'), float(j.get('angleDegrees', 0.0)), float(j.get('load', 0.0))) for j in joints))
        c = _collision_latch()
        if c:
            d = c.get('detail') or {}
            extra = ''
            if d.get('lastLoad') is not None:
                extra = ' (last load reading {:.0f}%, peak {:.0f}% in the 3 s before)'.format(
                    abs(float(d['lastLoad'])), float(d.get('peakLoad3s') or 0))
            when = time.strftime('%H:%M:%S', time.localtime(c['at'] / 1000.0)) if c.get('at') else '?'
            lines.append('Collision latch: J{} {} at {}{}'.format(c.get('joint'), c.get('reason'), when, extra))
        else:
            lines.append('Collision latch: none')
        lines.append('Tolerance {:.0f} mm, speed {:.0f} mm/s'.format(_arrival_tolerance_mm(), _clamp_speed(speed)))
    except Exception as e:  # diagnostics must never hide the real error
        lines.append('(no further detail: {})'.format(e))
    return chr(10).join(lines)


def _manual_route_worker(name: str, speed: float):
    st = manual_route_state
    try:
        if not _refresh_bridge_status():
            raise RuntimeError('Robot arm bridge not connected')
        current = _current_arm_xyz({})
        if current is None:
            raise RuntimeError('Arm position unknown')
        target = _xyz_tuple(_taught_point(name))
        wps = _plan_route(current, _TAUGHT_STATION.get(name, 'other'), target)
        if name == 'home' and len(wps) > 1:
            # Home is a joint move to all zeros, so the lift is only clearance from where the arm is:
            # rise 60 mm, not all the way up to the nearest station's approach height.
            wps[0] = (wps[0][0], wps[0][1], min(wps[0][2], current[2] + LIFT_MIN_RISE_MM))
        st['steps'] = len(wps)
        st['wps'] = wps
        # Rotate the gripper while the arm travels. Every leg turns J6 toward the taught angle
        # (rate-limited in the bridge); the wait after the loop finishes whatever is left.
        j6 = _taught_j6(name) if name != 'home' else None
        home = _xyz_tuple(_taught_point('home'))
        for i, wp in enumerate(wps):
            if st['abort']:
                raise RuntimeError('Stopped')
            if _collision_latch():
                raise RuntimeError('Collision stop is latched; clear it first')
            st['step'] = i + 1
            if name == 'home' and i == len(wps) - 1:
                st['message'] = 'Moving to Home (all joints 0)'
                _go_home_joints(st)
                break
            st['message'] = 'Moving to waypoint {}/{} ({:.0f}, {:.0f}, {:.0f})'.format(i + 1, len(wps), *wp)
            with robot_arm_bridge_lock:
                ws = robot_arm_bridge_state.get('ws')
                if not (ws and robot_arm_bridge_state.get('connected')):
                    raise RuntimeError('Robot arm bridge not connected')
                ws.settimeout(15)
                try:
                    resp = _ik_and_move_to_xyz(wp[0], wp[1], wp[2], speed, end_j6=j6)
                finally:
                    ws.settimeout(3)
            if resp.get('type') not in ('success', 'moving', 'ikResult', 'linearPathStarted'):
                raise RuntimeError('Move to waypoint {}/{} ({:.0f}, {:.0f}, {:.0f}) was refused by the bridge: {}'.format(
                    i + 1, len(wps), wp[0], wp[1], wp[2], resp.get('message') or resp.get('type')))
            tol = _arrival_tolerance_mm() if wp == home else _arrival_tolerance_mm()
            eff_speed = _clamp_speed(speed)
            leg_t0 = time.time()
            deadline = time.time() + max(20.0, _dist3(current, wp) / eff_speed * 2 + 10)
            while True:
                if st['abort']:
                    raise RuntimeError('Stopped')
                if _collision_latch():
                    _c = _collision_latch() or {}
                    raise RuntimeError('Collision stop: J{} {} at {}, torque cut on all joints'.format(
                        _c.get('joint', '?'), _c.get('reason', 'servo overload'),
                        time.strftime('%H:%M:%S', time.localtime(_c['at'] / 1000.0)) if _c.get('at') else '?'))
                if time.time() > deadline:
                    if name == 'home' and i < len(wps) - 1:
                        # The lift is only clearance; Home itself is a joint move, so carry on.
                        logger.warning('Lift to waypoint %d/%d timed out; continuing to Home', i + 1, len(wps))
                        break
                    gap = _dist3(current, wp)
                    raise RuntimeError('Timed out before reaching waypoint {}/{} after {:.0f} s: still {:.0f} mm from ({:.0f}, {:.0f}, {:.0f}), '
                                       'needs to be within {:.0f} mm'.format(i + 1, len(wps), time.time() - leg_t0,
                                                                       gap, wp[0], wp[1], wp[2], tol))
                time.sleep(0.3)
                _refresh_bridge_status()
                cur = _current_arm_xyz({})
                if cur is not None:
                    current = cur
                    if _dist3(cur, wp) <= tol:
                        break
        if j6 is not None:
            _set_j6_and_wait(st, j6)
        st['message'] = 'Arrived at {}'.format(name)
    except Exception as e:
        st['error'] = str(e)
        st['message'] = 'Stopped: {}{}{}'.format(e, chr(10), _route_failure_detail(st, name, speed))
        logger.warning('Manual route to %s ended early: %s | %s', name, e, st['message'].replace(chr(10), ' | '))
    finally:
        st['running'] = False


@app.route('/api/robot-arm/taught-positions', methods=['GET', 'POST'])
def robot_arm_taught_positions():
    """GET lists the taught positions. POST {name, x, y, z} edits one and saves it on
    the Pi (config.local.json), after checking the arm's IK can reach it."""
    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        name = data.get('name')
        if name not in _TAUGHT_ORDER:
            return jsonify({'success': False, 'error': 'Unknown position'}), 400
        try:
            pt = {k: round(float(data[k]), 1) for k in ('x', 'y', 'z')}
        except (TypeError, ValueError, KeyError):
            return jsonify({'success': False, 'error': 'x, y and z must be numbers (mm)'}), 400
        if not all(-1000 <= v <= 1000 for v in pt.values()):
            return jsonify({'success': False, 'error': 'x, y and z must be within +/-1000 mm'}), 400
        j6 = None
        if data.get('j6') not in (None, ''):
            try:
                j6 = round(float(data['j6']), 1)
            except (TypeError, ValueError):
                return jsonify({'success': False, 'error': 'J6 must be a number (degrees)'}), 400
            if not -180 <= j6 <= 180:
                return jsonify({'success': False, 'error': 'J6 must be between -180 and 180 degrees'}), 400
        if manual_route_state['running']:
            return jsonify({'success': False, 'error': 'A move is in progress; stop it first'}), 409
        with robot_arm_bridge_lock:
            if not (robot_arm_bridge_state.get('connected') and robot_arm_bridge_state.get('ws')):
                return jsonify({'success': False, 'error': 'Robot arm bridge not connected, cannot check reachability'}), 503
            # The solver walks outward from a starting guess and a bad guess reports a
            # reachable point as unreachable, so seed from the arm's live angles (refreshed
            # now, the cached status can be old) and then from a few fixed poses.
            try:
                robot_arm_bridge_state['last_status'] = _get_bridge_status_with_xyz()
            except Exception:
                pass
            seeds = [s for s in (_seed_joint_angles_from_last_status(),
                                 [0, -10, 20, 0, 30, 0], [0, -30, 60, 0, 20, 0], [-30, -20, 60, 0, 20, 0],
                                 [30, -20, 60, 0, 20, 0], [-85, -20, 60, 0, 20, 0]) if s]
            ik = {}
            try:
                for seed in seeds:
                    tool_dir = _default_tool_orientation()
                    ik = send_robot_arm_command({
                        'command': 'kinematicsInverseKinematics',
                        'targetPose': dict(pt, orientation=tool_dir) if tool_dir else pt,
                        'initialAngles': seed})
                    if ik.get('type') == 'kinematicsInverseResult' and ik.get('result'):
                        break
            except Exception as e:
                return jsonify({'success': False, 'error': 'Reachability check failed: {}'.format(e)}), 503
        if ik.get('type') != 'kinematicsInverseResult' or not ik.get('result'):
            return jsonify({'success': False, 'error': 'Unreachable: the arm cannot get to X {x} Y {y} Z {z}'.format(**pt)}), 422
        merged = {n: _taught_point(n) for n in _TAUGHT_ORDER}
        for n in _TAUGHT_ORDER:
            if n != name and _taught_j6(n) is not None:
                merged[n]['j6'] = _taught_j6(n)
        merged[name] = dict(pt, j6=j6) if j6 is not None else pt
        _save_local_robot_arm_key('taught_positions', merged)
        log_event('manual', 'taught_position_edited',
                  'Taught position {} set to X {x} Y {y} Z {z} J6 {}'.format(name, j6, **pt),
                  severity=SEVERITY_INFO, name=name, **pt)
    return jsonify({'success': True, 'order': _TAUGHT_ORDER,
                    'positions': {n: dict(_taught_point(n), j6=_taught_j6(n)) for n in _TAUGHT_ORDER},
                    'cycle_disabled': _cycle_disabled(),
                    'route_via_home': _route_via_home(),
                    'arrival_tolerance_mm': _arrival_tolerance_mm(),
                    'tool_down': _tool_down_enabled(),
                    'route': dict(manual_route_state)})


@app.route('/api/robot-arm/tool-down', methods=['POST'])
def robot_arm_tool_down():
    """Ask the bridge for the tool pointing straight down on Cartesian moves. Body: {enabled}."""
    data = request.get_json(silent=True) or {}
    enabled = bool(data.get('enabled', True))
    _save_local_robot_arm_key('tool_down', enabled)
    log_event('manual', 'tool_down', 'Tool down {}'.format('on' if enabled else 'off'),
              severity=SEVERITY_INFO, enabled=enabled)
    return jsonify({'success': True, 'tool_down': enabled})


@app.route('/api/robot-arm/arrival-tolerance', methods=['POST'])
def robot_arm_arrival_tolerance():
    """Set how close (mm) the tip must get to a waypoint to count as arrived. Body: {mm}, 1-50."""
    data = request.get_json(silent=True) or {}
    try:
        mm = float(data.get('mm'))
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'mm must be a number'}), 400
    if not 1 <= mm <= 50:
        return jsonify({'success': False, 'error': 'mm must be between 1 and 50'}), 400
    _save_local_robot_arm_key('arrival_tolerance_mm', mm)
    log_event('manual', 'arrival_tolerance', 'Arrival tolerance set to {} mm'.format(mm),
              severity=SEVERITY_INFO, mm=mm)
    return jsonify({'success': True, 'arrival_tolerance_mm': _arrival_tolerance_mm()})


@app.route('/api/robot-arm/route-via-home', methods=['POST'])
def robot_arm_route_via_home():
    """Turn the hop through Home between stations on or off. Body: {enabled}. Saved on the Pi."""
    data = request.get_json(silent=True) or {}
    enabled = bool(data.get('enabled', True))
    _save_local_robot_arm_key('route_via_home', enabled)
    log_event('manual', 'route_via_home', 'Routes {} Home between stations'.format('go via' if enabled else 'skip'),
              severity=SEVERITY_INFO, enabled=enabled)
    return jsonify({'success': True, 'route_via_home': enabled})


@app.route('/api/robot-arm/taught-cycle', methods=['POST'])
def robot_arm_taught_cycle():
    """Include or skip a taught position in the page's Cycle All. Body: {name, enabled}.
    Saved on the Pi so every browser sees the same list."""
    data = request.get_json(silent=True) or {}
    name = data.get('name')
    if name not in _TAUGHT_ORDER:
        return jsonify({'success': False, 'error': 'Unknown position'}), 400
    disabled = [n for n in _cycle_disabled() if n != name]
    if not data.get('enabled', True):
        disabled.append(name)
    _save_local_robot_arm_key('cycle_disabled', disabled)
    log_event('manual', 'cycle_position_toggled',
              '{} {} in Cycle All'.format(name, 'skipped' if name in disabled else 'included'),
              severity=SEVERITY_INFO, name=name, enabled=name not in disabled)
    return jsonify({'success': True, 'cycle_disabled': disabled})


@app.route('/api/robot-arm/goto-taught', methods=['POST'])
def robot_arm_goto_taught():
    """Move to a taught position via the safe route. Body: {name, speed (mm/s)}.
    Requires Manual Override so the PLC auto-move loop can't fight the move."""
    data = request.get_json(silent=True) or {}
    name = data.get('name')
    if name not in _TAUGHT_ORDER:
        return jsonify({'success': False, 'error': 'Unknown position'}), 400
    try:
        speed = float(data.get('speed', 20))
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'speed must be a number (mm/s)'}), 400
    if not _manual_override_active():
        return jsonify({'success': False, 'error': 'Turn on Manual Override first'}), 409
    with manual_route_lock:
        if manual_route_state['running']:
            return jsonify({'success': False, 'error': 'A move is already in progress'}), 409
        manual_route_state.update(running=True, name=name, step=0, steps=0, abort=False,
                                  message='Planning route...', error=None)
    log_event('manual', 'goto_taught', f'Manual routed move to taught position {name} at {speed} mm/s',
              severity=SEVERITY_INFO, name=name, speed=speed)
    threading.Thread(target=_manual_route_worker, args=(name, speed), daemon=True).start()
    return jsonify({'success': True, 'route': dict(manual_route_state)})


@app.route('/api/robot-arm/home', methods=['POST'])
def robot_arm_home():
    """Move the arm to the taught home pose — the single source of truth
    for "home" (there is no bridge-side homeAll command on the new
    RobotArmv3 arm; the old bridge's homeAll doesn't exist here). Body
    (optional): { "speed": mm/s }.
    """
    data = request.get_json(silent=True) or {}
    speed = float(data.get('speed', 20))
    h = _taught_point('home')
    with robot_arm_bridge_lock:
        if not robot_arm_bridge_state.get('connected'):
            return jsonify({'success': False, 'error': 'Robot arm bridge not connected'}), 503
        try:
            ws = robot_arm_bridge_state['ws']
            ws.settimeout(15)
            try:
                response = _ik_and_move_to_xyz(h['x'], h['y'], h['z'], speed)
            finally:
                ws.settimeout(3)
            resp_type = response.get('type', '')
            success = resp_type in ('success', 'moving', 'linearPathStarted')
            status_code = 200 if success else 400
            return jsonify({'success': success, 'target': h, 'bridge_response': response}), status_code
        except Exception as e:
            robot_arm_bridge_state['last_error'] = str(e)
            return jsonify({'success': False, 'error': str(e)}), 500


def _save_local_robot_arm_key(key: str, value: Any) -> None:
    """Persist one robot_arm.<key> into the Pi's local override file only, so
    the rest of the repo config keeps flowing through. Read each tick."""
    local = {}
    if os.path.exists(LOCAL_CONFIG_PATH):
        with open(LOCAL_CONFIG_PATH, 'r') as f:
            local = json.load(f)
    local.setdefault('robot_arm', {})[key] = value
    os.makedirs(LOCAL_CONFIG_DIR, exist_ok=True)
    tmp_path = LOCAL_CONFIG_PATH + '.tmp'
    with open(tmp_path, 'w') as f:
        json.dump(local, f, indent=2)
    os.replace(tmp_path, LOCAL_CONFIG_PATH)


@app.route('/api/robot-arm/locked-joints', methods=['GET', 'POST'])
def robot_arm_locked_joints():
    """Joints the IK holds fixed. POST {joints: {"4": 0}} to set, {joints: {}} to unlock all.
    Saved on the Pi and re-applied to the bridge on every connect."""
    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        try:
            joints = {str(int(k)): float(v) for k, v in (data.get('joints') or {}).items()}
        except (TypeError, ValueError, AttributeError):
            return jsonify({'success': False, 'error': 'joints must look like {"4": 0}'}), 400
        if any(not 1 <= int(k) <= 6 or not -180 <= v <= 180 for k, v in joints.items()):
            return jsonify({'success': False, 'error': 'joint 1-6, angle within +/-180'}), 400
        _save_local_robot_arm_key('locked_joints', joints)
        try:
            with robot_arm_bridge_lock:
                send_robot_arm_command({'command': 'kinematicsSetLockedJoints', 'joints': joints})
        except Exception as e:
            return jsonify({'success': False, 'error': 'Saved, but the bridge did not take it: {}'.format(e)}), 503
        log_event('manual', 'locked_joints', 'IK locked joints set to {}'.format(joints or 'none'),
                  severity=SEVERITY_INFO, joints=joints)
    return jsonify({'success': True, 'joints': _locked_joints_config()})


GRIPPER_DEFAULT_CLOSED_DEG = 60.0
GRIPPER_DEFAULT_OPEN_DEG = 120.0


def _gripper_config() -> Dict[str, float]:
    """End-tool gripper calibration: config robot_arm.gripper = {closed, open}, in
    servo degrees (0-180). Stored on the Pi so every browser and Cycle All share it,
    whatever way the gripper was assembled."""
    closed, open_ = GRIPPER_DEFAULT_CLOSED_DEG, GRIPPER_DEFAULT_OPEN_DEG
    try:
        cfg = (load_config().get('robot_arm') or {}).get('gripper')
        if isinstance(cfg, dict):
            c, o = float(cfg.get('closed')), float(cfg.get('open'))
            if 0 <= c <= 180 and 0 <= o <= 180:
                closed, open_ = c, o
    except (TypeError, ValueError):
        pass
    return {'closed': closed, 'open': open_}


@app.route('/api/robot-arm/gripper-config', methods=['GET', 'POST'])
def robot_arm_gripper_config():
    """Read or set the gripper's servo angle at each end. Body: {closed, open},
    both 0-180 degrees. Closed may be greater than open (that is how an inverted
    gripper is set up). Saved on the Pi; the page picks it up on load."""
    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        try:
            closed, open_ = float(data.get('closed')), float(data.get('open'))
        except (TypeError, ValueError):
            return jsonify({'success': False, 'error': 'closed and open must be numbers'}), 400
        if not (0 <= closed <= 180 and 0 <= open_ <= 180):
            return jsonify({'success': False, 'error': 'closed and open must be between 0 and 180 degrees'}), 400
        if closed == open_:
            return jsonify({'success': False, 'error': 'closed and open must be different angles'}), 400
        try:
            _save_local_robot_arm_key('gripper', {'closed': closed, 'open': open_})
        except Exception as e:
            logger.error('Could not save gripper config: %s', e)
            return jsonify({'success': False, 'error': str(e)}), 500
        log_event('manual', 'gripper_config', 'Gripper calibration set: closed {}, open {} degrees'.format(closed, open_),
                  severity=SEVERITY_INFO, closed=closed, open=open_)
    return jsonify({'success': True, 'gripper': _gripper_config()})


@app.route('/api/robot-arm/j6-speed', methods=['GET', 'POST'])
def robot_arm_j6_speed():
    """Read or set how fast the gripper (J6) rotates to a taught angle, in degrees per second.
    Body: {deg_per_sec}. Saved on the Pi; takes effect on the next move."""
    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        try:
            value = float(data.get('deg_per_sec'))
        except (TypeError, ValueError):
            return jsonify({'success': False, 'error': 'deg_per_sec must be a number'}), 400
        if not (J6_SPEED_MIN_DEG_S <= value <= J6_SPEED_MAX_DEG_S):
            return jsonify({'success': False, 'error': 'deg_per_sec must be between {} and {}'.format(
                J6_SPEED_MIN_DEG_S, J6_SPEED_MAX_DEG_S)}), 400
        try:
            _save_local_robot_arm_key('j6_deg_per_sec', value)
        except Exception as e:
            logger.error('Could not save J6 speed: %s', e)
            return jsonify({'success': False, 'error': str(e)}), 500
        log_event('manual', 'j6_speed', 'Gripper rotation speed set to {} deg/s'.format(value),
                  severity=SEVERITY_INFO, deg_per_sec=value)
    return jsonify({'success': True, 'deg_per_sec': _j6_deg_per_sec(),
                    'min': J6_SPEED_MIN_DEG_S, 'max': J6_SPEED_MAX_DEG_S, 'default': J6_SPEED_DEFAULT_DEG_S})


@app.route('/api/robot-arm/speed-limit', methods=['GET', 'POST'])
def robot_arm_speed_limit():
    """Read or set the top Cartesian speed (mm/s) every move is clamped to:
    web jog, taught-position moves and PLC auto-move. Body: {max_mm_per_sec}."""
    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        try:
            value = float(data.get('max_mm_per_sec'))
        except (TypeError, ValueError):
            return jsonify({'success': False, 'error': 'max_mm_per_sec must be a number'}), 400
        lo = PLC_AUTO_MOVE_SPEED_MIN_MM_PER_SEC
        hi = PLC_AUTO_MOVE_SPEED_HARD_MAX_MM_PER_SEC
        if not (lo <= value <= hi):
            return jsonify({'success': False, 'error': 'max_mm_per_sec must be between {} and {}'.format(lo, hi)}), 400
        try:
            _save_local_robot_arm_key('speed_max_mm_per_sec', value)
        except Exception as e:
            logger.error('Could not save speed limit: %s', e)
            return jsonify({'success': False, 'error': str(e)}), 500
        log_event('manual', 'speed_limit', f'Cartesian speed limit set to {value} mm/s from the web UI',
                  severity=SEVERITY_WARN, max_mm_per_sec=value)
    lo, hi = _speed_limits()
    return jsonify({'success': True, 'speed_min': lo, 'speed_max': hi,
                    'hard_max': PLC_AUTO_MOVE_SPEED_HARD_MAX_MM_PER_SEC})


@app.route('/api/robot-arm/collision-auto-restart', methods=['POST'])
def robot_arm_collision_auto_restart():
    """Set collision auto-restart. Body (any of): {enabled, delay_s, max_collisions, window_s}.
    Saved on the Pi."""
    data = request.get_json(silent=True) or {}
    keys = {'enabled': 'collision_auto_restart_enabled', 'delay_s': 'collision_auto_restart_delay_s',
            'max_collisions': 'collision_auto_restart_max', 'window_s': 'collision_auto_restart_window_s'}
    updates = {}
    if 'enabled' in data:
        updates[keys['enabled']] = bool(data['enabled'])
    for name in ('delay_s', 'max_collisions', 'window_s'):
        if name in data:
            try:
                v = float(data[name])
            except (TypeError, ValueError):
                return jsonify({'success': False, 'error': '{} must be a number'.format(name)}), 400
            lo, hi = COLLISION_AUTO_RESTART_LIMITS[name]
            if not lo <= v <= hi:
                return jsonify({'success': False, 'error': '{} must be between {:g} and {:g}'.format(name, lo, hi)}), 400
            updates[keys[name]] = int(v) if name == 'max_collisions' else v
    for k, v in updates.items():
        _save_local_robot_arm_key(k, v)
    cfg = _collision_auto_restart_cfg()
    log_event('manual', 'collision_auto_restart_config',
              'Collision auto-restart {}: after {:.0f} s, lock out at {} collisions in {:.0f} s'.format(
                  'on' if cfg['enabled'] else 'off', cfg['delay_s'], cfg['max_collisions'], cfg['window_s']),
              severity=SEVERITY_WARN, **cfg)
    return jsonify({'success': True, 'collision_auto_restart': cfg})


@app.route('/api/robot-arm/clear-collision', methods=['POST'])
def robot_arm_clear_collision():
    """Clear the bridge's collision latch after an overload stop. Torque stays
    OFF; the operator re-enables it deliberately once the arm is clear."""
    _collision_reset_state()     # an operator clear is the reset: forget recent collisions, lift any lockout
    with robot_arm_bridge_lock:
        if not robot_arm_bridge_state.get('connected'):
            return jsonify({'success': False, 'error': 'Robot arm bridge not connected'}), 503
        try:
            ws = robot_arm_bridge_state['ws']
            ws.settimeout(10)
            try:
                response = send_robot_arm_command({'command': 'clearCollision'})
                if response.get('type') == 'error' and _needs_take_control(response):
                    send_robot_arm_command({'command': 'takeControl', 'clientName': 'sf2-backend', 'force': True})
                    response = send_robot_arm_command({'command': 'clearCollision'})
                _refresh_status_after_clear = response.get('type') == 'success'
                if _refresh_status_after_clear:
                    robot_arm_bridge_state['last_status'] = _get_bridge_status_with_xyz()
            finally:
                ws.settimeout(3)
        except Exception as e:
            return jsonify({'success': False, 'error': str(e)}), 500
    ok = response.get('type') == 'success'
    log_event('safety', 'collision_cleared' if ok else 'collision_clear_failed',
              'Collision latch cleared from the web UI' if ok else f'Collision clear failed: {response.get("message")}',
              severity=SEVERITY_WARN)
    return jsonify({'success': ok, 'bridge_response': response, 'plc_auto': _plc_auto_status()}), (200 if ok else 400)


@app.route('/api/robot-arm/auto-move-enabled', methods=['GET', 'POST'])
def robot_arm_auto_move_enabled():
    """Read or set robot_arm.plc_auto_move_enabled, the master switch for PLC
    auto-move. Persisted to the Pi's local override file (~/.sf2/config.local.json)
    as that one key only, so the rest of the repo config keeps flowing through.
    The auto-move loop re-reads it every tick, so no restart is needed."""
    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        if not isinstance(data.get('enabled'), bool):
            return jsonify({'success': False, 'error': "'enabled' must be true or false"}), 400
        enabled = data['enabled']
        try:
            _save_local_robot_arm_key('plc_auto_move_enabled', enabled)
        except Exception as e:
            logger.error('Could not save plc_auto_move_enabled: %s', e)
            return jsonify({'success': False, 'error': str(e)}), 500
        log_event('auto_move', 'master_switch',
                  f'PLC auto-move master switch set to {"ENABLED" if enabled else "DISABLED"} from the web UI',
                  severity=SEVERITY_WARN if enabled else SEVERITY_INFO, enabled=enabled)
    return jsonify({'success': True, 'plc_auto': _plc_auto_status()})


@app.route('/api/robot-arm/manual-override', methods=['GET', 'POST'])
def robot_arm_manual_override():
    """Get or set backend manual override for PLC auto-move."""
    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        enabled = bool(data.get('enabled', False))
        duration_sec = int(data.get('duration_sec') or 600)
        duration_sec = max(1, min(3600, duration_sec))
        was_active = _manual_override_active()
        plc_manual_override_state['until'] = (time.time() + duration_sec) if enabled else 0.0
        plc_manual_override_state['source'] = 'web' if enabled else None
        _save_manual_override_state()
        if enabled and not was_active:
            log_event('manual', 'override_enabled',
                      f'PLC auto-move paused for {duration_sec}s (source=web)',
                      severity=SEVERITY_INFO, duration_sec=duration_sec, source='web')
        elif not enabled and was_active:
            log_event('manual', 'override_disabled',
                      'PLC auto-move resumed (manual override cancelled)',
                      severity=SEVERITY_INFO)

    return jsonify({
        'success': True,
        'enabled': _manual_override_active(),
        'remaining_seconds': _manual_override_remaining_seconds(),
        'source': plc_manual_override_state.get('source'),
    })


@app.route('/api/robot-arm/status', methods=['GET'])
def robot_arm_status():
    """Get latest robot arm status from Pi service."""
    with robot_arm_bridge_lock:
        if not robot_arm_bridge_state.get('connected'):
            try:
                ensure_robot_arm_bridge_connected()
            except Exception as e:
                robot_arm_bridge_state['last_error'] = str(e)
                return jsonify({
                    'success': False,
                    'connected': False,
                    'host': robot_arm_bridge_state.get('host') or ROBOT_ARM_BRIDGE_DEFAULT_HOST,
                    'port': robot_arm_bridge_state.get('port') or ROBOT_ARM_BRIDGE_DEFAULT_PORT,
                    'error': robot_arm_bridge_state.get('last_error') or 'Robot arm bridge not connected',
                    'plc_auto': _plc_auto_status(), 'manual_override_active': _manual_override_active(),
                    'manual_override_remaining_seconds': _manual_override_remaining_seconds(),
                }), 503

        try:
            ws = robot_arm_bridge_state.get('ws')
            if ws:
                ws.settimeout(10)
            try:
                response = _get_bridge_status_with_xyz()
            finally:
                if ws:
                    ws.settimeout(3)
            robot_arm_bridge_state['last_status'] = response

            joints = response.get('joints', [])
            available_joints = [joint for joint in joints if joint.get('available', False)]

            # Mirror bridge status into PLC DB125 (position, faults, connected bit).
            # The position-logger thread does the same on a 2 Hz tick — this call
            # is redundancy for the dev UI path. All queue_* are idempotent.
            _writeback_bridge_status_to_plc(response)

            if len(joints) > 0 and len(available_joints) == 0:
                robot_arm_bridge_state['last_error'] = 'Robot arm bridge connected but all servos unavailable'
                return jsonify({
                    'success': False,
                    'connected': False,
                    'host': robot_arm_bridge_state.get('host'),
                    'port': robot_arm_bridge_state.get('port'),
                    'error': robot_arm_bridge_state['last_error'],
                    'status': response,
                    'plc_auto': _plc_auto_status(), 'manual_override_active': _manual_override_active(),
                    'manual_override_remaining_seconds': _manual_override_remaining_seconds(),
                }), 503

            return jsonify({
                'success': True,
                'connected': True,
                'host': robot_arm_bridge_state.get('host'),
                'port': robot_arm_bridge_state.get('port'),
                'status': response,
                'plc_auto': _plc_auto_status(), 'manual_override_active': _manual_override_active(),
                'manual_override_remaining_seconds': _manual_override_remaining_seconds(),
            })
        except Exception as e:
            robot_arm_bridge_state['last_error'] = str(e)
            return jsonify({
                'success': False,
                'connected': False,
                'error': str(e),
                'plc_auto': _plc_auto_status(), 'manual_override_active': _manual_override_active(),
                'manual_override_remaining_seconds': _manual_override_remaining_seconds(),
            }), 500

@app.route('/api/robot-arm/command', methods=['POST'])
def robot_arm_command():
    """
    Generic passthrough — send any command payload to the Pi WebSocket service.
    Body: { "command": "...", ...params, "_recvTimeout": 30 }
    Optional _recvTimeout overrides the default 5s recv wait.

    Routes through send_robot_arm_command (not a raw send/recv) so it gets
    the same expected-response-type matching and backlog draining as every
    other caller — this endpoint used to do its own raw ws.recv(), which
    could grab an unrelated broadcast, time out waiting for the real reply,
    and (via the except block below) close the whole bridge connection.
    Confirmed live on 2026-09-09: a torque-off sent through here failed,
    then broke the connection for every subsequent call including the
    status poll, making the UI's live readout look dead.
    """
    payload = request.get_json(silent=True) or {}
    recv_timeout = int(payload.pop('_recvTimeout', 5))

    with robot_arm_bridge_lock:
        if not robot_arm_bridge_state.get('connected'):
            return jsonify({'success': False, 'error': 'Robot arm bridge not connected'}), 503
        try:
            ws = robot_arm_bridge_state['ws']
            ws.settimeout(recv_timeout)
            try:
                response = send_robot_arm_command(payload)
            finally:
                ws.settimeout(3)
            return jsonify({'success': True, 'bridge_response': response})
        except Exception as e:
            robot_arm_bridge_state['last_error'] = str(e)
            return jsonify({'success': False, 'error': str(e)}), 500


ROBOT_ARM_CONTROL_PASSWORD_FILE = os.environ.get(
    'ROBOT_ARM_CONTROL_PASSWORD_FILE', '/etc/robot-arm-st3215/control-password')
# Protection tab registers the backend will write without the operator typing the
# control password: address -> (min, max). Everything else (Calibration page) still
# needs the password in the request, so the generic passthrough stays gated.
PROTECTION_WRITE_RANGES = {34: (0, 100), 36: (1, 100)}   # 0x22 protective, 0x24 overload torque


@app.route('/api/robot-arm/protection-write', methods=['POST'])
def robot_arm_protection_write():
    """
    Set one servo's Protective torque (0x22) or Overload torque (0x24).
    Body: { "joint": 1-6, "address": 34|36, "rawValue": int }
    The control password is read from the Pi's password file here, so the Protection
    tab doesn't ask for it. Only these two registers are accepted.
    """
    data = request.get_json(silent=True) or {}
    joint, address, value = data.get('joint'), data.get('address'), data.get('rawValue')
    if not isinstance(joint, int) or isinstance(joint, bool) or not 1 <= joint <= 6:
        return jsonify({'success': False, 'error': 'joint must be 1-6'}), 400
    rng = PROTECTION_WRITE_RANGES.get(address)
    if rng is None:
        return jsonify({'success': False, 'error': 'address must be 34 (0x22) or 36 (0x24)'}), 400
    if not isinstance(value, int) or isinstance(value, bool) or not rng[0] <= value <= rng[1]:
        return jsonify({'success': False, 'error': f'value must be {rng[0]}-{rng[1]}'}), 400
    try:
        with open(ROBOT_ARM_CONTROL_PASSWORD_FILE, 'r', encoding='utf-8') as fh:
            password = fh.read().rstrip('\r\n')
    except OSError as e:
        return jsonify({'success': False, 'error': f'Control password file unreadable: {e.strerror}'}), 500

    with robot_arm_bridge_lock:
        if not robot_arm_bridge_state.get('connected'):
            return jsonify({'success': False, 'error': 'Robot arm bridge not connected'}), 503
        try:
            ws = robot_arm_bridge_state['ws']
            ws.settimeout(8)
            try:
                response = send_robot_arm_command({'command': 'writeServoEepromRaw', 'joint': joint,
                                                   'address': address, 'rawValue': value, 'password': password})
            finally:
                ws.settimeout(3)
            return jsonify({'success': True, 'bridge_response': response})
        except Exception as e:
            robot_arm_bridge_state['last_error'] = str(e)
            return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/robot-arm/move-xyz', methods=['POST'])
def robot_arm_move_xyz():
    """
    Move the robot arm to a Cartesian XYZ position using inverse kinematics.
    Body: { "x": mm, "y": mm, "z": mm, "speed": mm/s (optional, clamped to
    PLC_AUTO_MOVE_SPEED_MIN/MAX_MM_PER_SEC), "orientation": {x,y,z} (optional) }

    Drives a straight-line Cartesian path via executeLinearMove — same
    primitive and speed clamp as the PLC auto-move loop (_ik_and_move_to_xyz).
    This is a manual jog tool, so unlike the auto-move loop it does NOT route
    via the home waypoint first: the operator is choosing the target directly
    and is expected to jog to known-clear points themselves.
    """
    data = request.get_json(silent=True) or {}
    x = data.get('x')
    y = data.get('y')
    z = data.get('z')

    if x is None or y is None or z is None:
        return jsonify({'success': False, 'error': 'Missing required fields: x, y, z'}), 400

    speed = float(data.get('speed', PLC_AUTO_MOVE_SPEED_MIN_MM_PER_SEC))
    orientation = data.get('orientation')

    with robot_arm_bridge_lock:
        if not robot_arm_bridge_state.get('connected'):
            return jsonify({'success': False, 'error': 'Robot arm bridge not connected'}), 503
        try:
            ws = robot_arm_bridge_state['ws']
            # executeLinearMove blocks for the whole path duration on the Pi.
            # Use a generous timeout so a long move has time to finish before we recv.
            ws.settimeout(15)
            try:
                response = _ik_and_move_to_xyz(float(x), float(y), float(z), speed, orientation)
            finally:
                ws.settimeout(3)
            resp_type = response.get('type', '')
            success = resp_type in ('success', 'ikResult', 'moving', 'linearPathStarted')
            # 'stall' is a handled safety event — not an IK failure
            is_stall = resp_type == 'stall'
            ik_failed = not success and not is_stall and resp_type in ('ikFailed', 'error')
            try:
                queue_invalid_target(ik_failed)
            except Exception:
                pass
            # Tell the background thread what target was just sent so it does
            # not immediately re-send the same move when the page is closing.
            plc_auto_backend_state['last_sent_target_key'] = '{}|{}|{}|{}'.format(
                int(float(x)), int(float(y)), int(float(z)), int(speed)
            )
            status_code = 200 if (success or is_stall) else 400
            return jsonify({'success': success, 'stalled': is_stall, 'bridge_response': response}), status_code
        except Exception as e:
            robot_arm_bridge_state['last_error'] = str(e)
            try:
                queue_invalid_target(True)
            except Exception:
                pass
            return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/robot-arm/scan', methods=['POST'])
def robot_arm_scan():
    """
    Scan for ST3215 servos on the bus.
    Body (optional): { "maxId": 20, "baudRates": [1000000], "timeout": 100 }
    maxId: highest servo ID to probe (1-253, default 20)
    baudRates: list of baud rates to try (default [1000000])
    timeout: ms to wait per ping (default 100)
    """
    data = request.get_json(silent=True) or {}
    payload = {'command': 'scanServos'}
    if 'maxId'     in data: payload['maxId']     = int(data['maxId'])
    if 'baudRates' in data: payload['baudRates'] = data['baudRates']
    if 'timeout'   in data: payload['timeout']   = int(data['timeout'])

    # Estimate worst-case seconds: maxId * timeout_ms / 1000 * len(baudRates) + margin
    max_id   = int(data.get('maxId', 20))
    n_bauds  = len(data.get('baudRates', [1000000]))
    t_ms     = int(data.get('timeout', 100))
    recv_timeout = max(15, int(max_id * n_bauds * t_ms / 1000) + 5)

    with robot_arm_bridge_lock:
        if not robot_arm_bridge_state.get('connected'):
            return jsonify({'success': False, 'error': 'Robot arm bridge not connected'}), 503
        try:
            ws = robot_arm_bridge_state['ws']
            ws.settimeout(recv_timeout)
            try:
                ws.send(json.dumps(payload))
                raw = ws.recv()
                response = json.loads(raw)
            finally:
                ws.settimeout(3)  # restore default
            robot_arm_bridge_state['last_error'] = None
            return jsonify({'success': True, 'bridge_response': response})
        except Exception as e:
            close_robot_arm_bridge()
            robot_arm_bridge_state['last_error'] = str(e)
            return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/emergency-stop', methods=['POST'])
def emergency_stop():
    """Emergency stop - signal the PLC"""
    logger.error("ðŸ›‘ EMERGENCY STOP TRIGGERED")

    results = {}


    # Signal PLC (gracefully handle if PLC is offline)
    try:
        if plc_client:
            if plc_client.is_connected():
                plc_client.write_control_bit('estop', True)
                results['plc'] = 'signaled'
            else:
                results['plc'] = 'not_connected'
        else:
            results['plc'] = 'not_available'
    except Exception as e:
        logger.debug(f"PLC emergency stop error: {e}")
        results['plc'] = 'error'

    return jsonify({'success': True, **results})

@app.route('/api/config', methods=['GET'])
def get_config():
    """Get current configuration"""
    try:
        config = load_config()
        # Ensure vision config exists
        if 'vision' not in config:
            config['vision'] = {
                'fault_bit_enabled': False,
                'fault_bit_byte': 1,
                'fault_bit_bit': 0
            }
        return jsonify(config)
    except Exception as e:
        logger.error(f"Error loading config: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/config', methods=['POST'])
def update_config():
    """Update configuration, including PLC setup, DB mappings, and vision settings."""
    try:
        new_config = request.json
        current_config = load_config()
        
        # Update vision config if provided
        if 'vision' in new_config:
            current_config.setdefault('vision', {})
            current_config['vision'].update(new_config['vision'])
        
        # Update PLC DB configs if provided (deep-merge tags so we don't wipe other tag definitions)
        if 'plc' in new_config:
            current_config.setdefault('plc', {})
            for key in ('ip', 'rack', 'slot', 'cycle_time_ms', 'comment'):
                if key in new_config['plc']:
                    current_config['plc'][key] = new_config['plc'][key]
            for db_key in ('db123', 'db124', 'db125'):
                if db_key not in new_config['plc']:
                    continue
                current_config['plc'].setdefault(db_key, {})
                new_db_config = new_config['plc'][db_key]
                if 'tags' in new_db_config:
                    current_config['plc'][db_key].setdefault('tags', {})
                    for tag_name, tag_val in new_db_config['tags'].items():
                        current_config['plc'][db_key]['tags'][tag_name] = tag_val
                rest = {k: v for k, v in new_db_config.items() if k != 'tags'}
                current_config['plc'][db_key].update(rest)

        # Update camera config if provided (deep merge object params / crop / roi)
        if 'camera' in new_config:
            current_config.setdefault('camera', {})
            camera_update = new_config['camera']
            for key, value in camera_update.items():
                if isinstance(value, dict):
                    current_config['camera'].setdefault(key, {})
                    current_config['camera'][key].update(value)
                else:
                    current_config['camera'][key] = value

        # Update poe_camera config if provided. The vision page sliders POST
        # poe_camera.class_conf here; without this branch the payload was
        # silently dropped and the per-class confidence thresholds never
        # changed even though the slider UI claimed to save. Deep-merge so
        # an update to class_conf doesn't wipe crop / mask / ip / etc.
        if 'poe_camera' in new_config:
            current_config.setdefault('poe_camera', {})
            poe_update = new_config['poe_camera']
            for key, value in poe_update.items():
                if isinstance(value, dict):
                    current_config['poe_camera'].setdefault(key, {})
                    current_config['poe_camera'][key].update(value)
                else:
                    current_config['poe_camera'][key] = value

        save_config(current_config)
        apply_runtime_plc_config(current_config)
        return jsonify({'success': True, 'message': 'Configuration saved'})
    except Exception as e:
        logger.error(f"Error saving config: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/settings', methods=['GET'])
def get_settings():
    """Get current configuration"""
    try:
        config = load_config()
        
        
        return jsonify(config)
    except Exception as e:
        logger.error(f"Error loading settings: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/settings', methods=['POST'])
def update_settings():
    """Update configuration"""
    try:
        new_config = request.json
        
        # Validate required fields
        if 'plc' not in new_config:
            return jsonify({'error': 'Missing required config sections'}), 400
        
        # Load current config and merge
        current_config = load_config()
        current_config['plc'].update(new_config['plc'])
        
        # Update vision config if provided
        if 'vision' in new_config:
            current_config.setdefault('vision', {})
            current_config['vision'].update(new_config['vision'])
        
        # Save to file
        save_config(current_config)
        apply_runtime_plc_config(current_config)
        
        logger.info("âš™ï¸ Settings updated - restart required to apply changes")
        return jsonify({
            'success': True,
            'message': 'Settings saved. Restart server to apply changes.'
        })
    except Exception as e:
        logger.error(f"Error saving settings: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/restart', methods=['POST'])
def restart_server():
    """Restart the server"""
    try:
        logger.info("ðŸ”„ Server restart requested")
        
        
        # Restart the systemd service (Flask is managed by systemd, not PM2)
        try:
            result = subprocess.run(['sudo', 'systemctl', 'restart', 'smart-factory.service'], 
                                  capture_output=True, text=True, timeout=10)
            if result.returncode == 0:
                logger.info("âœ… Systemctl restart successful")
                return jsonify({
                    'success': True,
                    'message': 'Server restarting via systemctl...'
                })
        except (subprocess.TimeoutExpired, FileNotFoundError):
            pass
        
        # Last resort: exit the process (will be restarted by systemd (Restart=always))
        logger.info("âš ï¸ No restart method available, exiting process")
        threading.Timer(2.0, lambda: sys.exit(0)).start()
        return jsonify({
            'success': True,
            'message': 'Server will restart in 2 seconds...'
        })
        
    except Exception as e:
        logger.error(f"Error restarting server: {e}")
        return jsonify({'error': str(e)}), 500

# ==================================================
# WebSocket Events
# ==================================================

@socketio.on('connect')
def handle_connect():
    """Handle client connection"""
    logger.info(f"Client connected: {request.sid}")
    emit('connection_status', {'connected': True})

@socketio.on('disconnect')
def handle_disconnect():
    """Handle client disconnection"""
    logger.info(f"Client disconnected: {request.sid}")

@socketio.on('start_polling')
def handle_start_polling():
    """Start real-time polling - DISABLED (new worker always runs)"""
    # NEW: Worker is always running, no manual start needed
    emit('polling_status', {'running': True, 'worker': 'always_running'})

@socketio.on('stop_polling')
def handle_stop_polling():
    """Stop real-time polling - DISABLED (new worker always runs)"""
    # NEW: Worker always runs, no manual stop
    emit('polling_status', {'running': True, 'worker': 'cannot_stop'})

# ==================================================
# Background Polling Thread
# ==================================================


def process_vision_cycle_new(cache_snapshot: dict, worker):
    """NEW vision processing callback for plc_worker

    Called by PLC worker when handshake triggers (start bit rises).
    Uses the new architecture with queue_vision_result().

    Args:
        cache_snapshot: Snapshot of PLC cache at trigger time
        worker: PLCWorker instance
    """
    global vision_handshake_processing, latest_annotated_image, latest_annotated_mime, latest_plc_cycle_result, vision_detection_enabled
    if not vision_detection_enabled:
        logger.info("Vision cycle skipped — detection disabled (PoE CAM mode)")
        return

    if camera_service is None:
        logger.warning("Camera service not available for vision processing")
        return False

    try:
        vision_handshake_processing = True
        latest_plc_cycle_result.update({
            'timestamp': time.time(),
            'running': True,
            'message': 'PLC start bit is TRUE - running 1-sample analysis (NEW WORKER).'
        })
        logger.info("🔄 Vision cycle (NEW): Starting processing")

        # Get persisted params
        persisted_params = get_saved_object_params()

        # Run fast single-sample detection
        voting_result = camera_service.detect_cube_color_with_voting(
            num_samples=1,
            delay_ms=0,
            min_area=persisted_params['min_area'],
            max_area=persisted_params['max_area']
        )

        # Update annotated image for frontend
        if voting_result.get('annotated_image'):
            latest_annotated_image = voting_result['annotated_image']
            fmt = str(voting_result.get('annotated_image_format', 'jpeg')).lower()
            latest_annotated_mime = 'image/png' if fmt == 'png' else 'image/jpeg'

        # Extract results
        detected_color = voting_result.get('color')
        color_code = voting_result.get('color_code', 0)
        confidence = voting_result.get('confidence', 0)
        vote_counts = voting_result.get('vote_counts', {})

        result_present = (detected_color is not None)
        defect_detected = False  # Not doing defect detection for now

        # Map color to cube type flags
        yellow = (detected_color == 'yellow')
        white = (detected_color == 'white')
        steel = (detected_color == 'steel')
        aluminum = (detected_color == 'aluminum')

        logger.info(f"🔍 Detection: {detected_color}, code={color_code}, conf={confidence}%")

        # Queue results via NEW worker helper (handles all PLC writes)
        worker.queue_vision_result(
            defect_detected=defect_detected,
            yellow=yellow,
            white=white,
            steel=steel,
            aluminum=aluminum
        )

        logger.info(f"✅ Vision cycle (NEW): Completed - {detected_color or 'none'} ({confidence}%)")

        latest_plc_cycle_result.update({
            'timestamp': time.time(),
            'running': False,
            'success': True,
            'detected_color': detected_color,
            'color_code': color_code,
            'confidence': float(confidence),
            'object_count': 1 if result_present else 0,
            'vote_counts': vote_counts,
            'message': f"Completed (NEW): {detected_color or 'none'} ({confidence}%)"
        })
        return True

    except Exception as e:
        logger.error(f"Error in vision cycle (NEW): {e}", exc_info=True)
        latest_plc_cycle_result.update({
            'timestamp': time.time(),
            'running': False,
            'success': False,
            'detected_color': None,
            'color_code': 0,
            'confidence': 0.0,
            'object_count': 0,
            'vote_counts': {},
            'message': f'Cycle failed (NEW): {str(e)}'
        })
        return False
    finally:
        vision_handshake_processing = False

# OLD POLL_LOOP - DISABLED (new plc_worker handles all polling)
# This entire function is commented out because the new worker architecture
# handles all polling internally. Keeping it here temporarily for reference.

# ==================================================
# Camera & Vision System Endpoints
# ==================================================

def write_plc_fault_bit(defects_found: bool):
    """Write vision fault status to PLC memory bit
    
    This is a wrapper function that delegates to the worker-backed PLC wrapper.
    """
    if plc_client is None:
        return {'written': False, 'reason': 'plc_not_available'}
    
    try:
        config = load_config()
        vision_config = config.get('vision', {})
        
        # Check if fault bit is enabled
        if not vision_config.get('fault_bit_enabled', False):
            return {'written': False, 'reason': 'disabled'}
        
        byte_offset = vision_config.get('fault_bit_byte', 1)
        bit_offset = vision_config.get('fault_bit_bit', 0)
        
        # Use unified PLC client method for all S7 communication
        return plc_client.write_vision_fault_bit(defects_found, byte_offset, bit_offset)
    except Exception as e:
        logger.debug(f"Error in write_plc_fault_bit: {e}")
        return {'written': False, 'reason': str(e)}

def _usb_camera_reset():
    """Soft-reset the USB camera by cycling its V4L2 device's USB authorized flag.

    Returns True if a USB device was found and cycled, False otherwise.
    Requires passwordless sudo (pi ALL=(ALL) NOPASSWD: ALL).
    """
    import glob
    try:
        for video_dev in sorted(glob.glob('/sys/class/video4linux/video*/device')):
            real = os.path.realpath(video_dev)
            # Walk up the sysfs path looking for the USB device (has idVendor + authorized)
            path = real
            for _ in range(8):
                path = os.path.dirname(path)
                auth = os.path.join(path, 'authorized')
                if os.path.exists(auth) and os.path.exists(os.path.join(path, 'idVendor')):
                    logger.warning("Camera USB reset: disabling USB device at %s", path)
                    subprocess.run(
                        ['sudo', 'sh', '-c', f'echo 0 > {auth}'],
                        timeout=5, capture_output=True
                    )
                    time.sleep(2)
                    logger.warning("Camera USB reset: re-enabling USB device at %s", path)
                    subprocess.run(
                        ['sudo', 'sh', '-c', f'echo 1 > {auth}'],
                        timeout=5, capture_output=True
                    )
                    time.sleep(4)
                    return True
    except Exception as e:
        logger.warning("USB camera reset error: %s", e)
    return False


def _camera_device_present():
    """Return True if any V4L2 video capture device node exists on the system."""
    import glob
    return bool(glob.glob('/dev/video*'))


def generate_frames():
    """Generator function for MJPEG streaming"""
    while True:
        if camera_service is None:
            break
        
        # Always use raw camera frames for the camera feed endpoint.
        frame_bytes = camera_service.get_frame_jpeg(quality=90, prefer_analyzed=False)
        if frame_bytes is None:
            time.sleep(0.05)  # Reduced sleep time when no frame available
            continue
        
        yield (b'--frame\r\n'
               b'Content-Type: image/jpeg\r\n\r\n' + frame_bytes + b'\r\n')
        time.sleep(0.05)  # ~20 FPS - reduced for faster initial load


def _build_annotated_placeholder():
    """Build placeholder image bytes when no annotated cycle is available yet."""
    import cv2
    import numpy as np

    placeholder = np.zeros((480, 640, 3), dtype=np.uint8)
    placeholder[:] = (20, 30, 50)  # Dark blue-grey background

    # Add status text (PLC-driven mode friendly)
    plc_start = bool(get_legacy_plc_cache().get('db123', {}).get('start', False))
    if plc_start:
        text_lines = [
            "WAITING FOR FIRST PLC CYCLE",
            "",
            "Start bit is TRUE.",
            "Analysis is running continuously."
        ]
    else:
        text_lines = [
            "NO CYCLE RESULT YET",
            "",
            "Set PLC Start bit TRUE",
            "to begin continuous analysis"
        ]

    font = cv2.FONT_HERSHEY_SIMPLEX
    font_scale = 0.8
    thickness = 2
    color = (180, 180, 180)  # Light grey text

    y_start = 180
    line_height = 40

    for i, line in enumerate(text_lines):
        if line:  # Skip empty lines
            text_size = cv2.getTextSize(line, font, font_scale, thickness)[0]
            x = (640 - text_size[0]) // 2  # Center horizontally
            y = y_start + (i * line_height)
            cv2.putText(placeholder, line, (x, y), font, font_scale, color, thickness, cv2.LINE_AA)

    # Add icon/symbol at top
    cv2.circle(placeholder, (320, 100), 40, (100, 100, 100), 3)
    cv2.line(placeholder, (320, 70), (320, 110), (100, 100, 100), 3)
    cv2.line(placeholder, (300, 100), (340, 100), (100, 100, 100), 3)

    # Encode placeholder as PNG for consistent lossless output
    _, buffer = cv2.imencode('.png', placeholder)
    return buffer.tobytes(), 'image/png'


def _get_latest_annotated_result_image():
    """Return latest annotated result bytes + mime type."""
    global latest_annotated_image, latest_annotated_mime

    import base64

    if latest_annotated_image is None:
        return _build_annotated_placeholder()

    image_data = base64.b64decode(latest_annotated_image)
    mime_type = latest_annotated_mime or 'image/jpeg'
    return image_data, mime_type


def _get_latest_annotated_result_image_with_key():
    """Return latest annotated result bytes + mime type + stable key for caching."""
    global latest_annotated_image, latest_annotated_mime

    import base64

    if latest_annotated_image is None:
        plc_start = bool(get_legacy_plc_cache().get('db123', {}).get('start', False))
        image_data, mime_type = _build_annotated_placeholder()
        return image_data, mime_type, f"placeholder:{1 if plc_start else 0}"

    image_data = base64.b64decode(latest_annotated_image)
    mime_type = latest_annotated_mime or 'image/jpeg'
    # Use a compact deterministic key so unchanged images are not re-encoded each frame.
    return image_data, mime_type, f"annotated:{len(latest_annotated_image)}:{latest_annotated_image[:64]}"


def generate_annotated_result_frames():
    """Generator for annotated voting result as MJPEG for HMI compatibility."""
    import cv2
    import numpy as np

    last_key = None
    last_jpeg = None

    while True:
        try:
            image_data, mime_type, frame_key = _get_latest_annotated_result_image_with_key()

            # Re-encode only when source image changed.
            if frame_key != last_key or last_jpeg is None:
                if mime_type != 'image/jpeg':
                    # MJPEG clients are most compatible with JPEG parts.
                    arr = np.frombuffer(image_data, dtype=np.uint8)
                    decoded = cv2.imdecode(arr, cv2.IMREAD_COLOR)
                    if decoded is not None:
                        ok, jpg = cv2.imencode('.jpg', decoded, [int(cv2.IMWRITE_JPEG_QUALITY), 75])
                        if ok:
                            image_data = jpg.tobytes()
                            mime_type = 'image/jpeg'
                last_key = frame_key
                last_jpeg = image_data

            yield (b'--frame\r\n'
                   b'Content-Type: image/jpeg\r\n'
                   + f'Content-Length: {len(last_jpeg)}\r\n\r\n'.encode('ascii')
                   + last_jpeg + b'\r\n')
        except Exception as e:
            logger.debug(f"Annotated MJPEG frame generation error: {e}")

        # 10 FPS is sufficient for result monitoring and significantly reduces CPU load.
        time.sleep(0.1)

@app.route('/api/camera/stream')
def camera_stream():
    """MJPEG video stream endpoint - iFrame embeddable for WinCC Unified"""
    if camera_service is None:
        return jsonify({'error': 'Camera service not initialized'}), 503
    
    response = Response(
        generate_frames(),
        mimetype='multipart/x-mixed-replace; boundary=frame'
    )
    # Allow embedding in iFrames for WinCC Unified HMI panels
    response.headers['X-Frame-Options'] = 'ALLOWALL'
    response.headers['Access-Control-Allow-Origin'] = '*'
    response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate, max-age=0'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Expires'] = '0'
    response.headers['X-Accel-Buffering'] = 'no'
    return response


# PoE-camera reachability state — updated by a dedicated background thread,
# read non-blockingly by the PLC worker every cycle. Keeping the HTTP probe
# OFF the PLC worker thread is critical: a synchronous probe in-cycle blocked
# the 100ms PLC loop for the full HTTP timeout (~1.5s) whenever the camera
# was momentarily busy serving its MJPEG stream, causing PLC-cycle stalls
# and false camera-disconnect flips.
_poe_camera_probe_state = {
    'connected': True,           # Start optimistic — flips false only after consecutive failures
    'consecutive_failures': 0,
    'last_success_ts': 0.0,
    'last_probe_ts': 0.0,
    'last_error': None,
}
# Tunables. Flip-to-disconnected requires 3 consecutive misses (~6s window
# at the 2s probe interval), so a single network blip won't trip the PLC
# alarm. Flip-to-connected is instant on any success.
POE_CAMERA_PROBE_INTERVAL_S = 2.0
POE_CAMERA_PROBE_TIMEOUT_S = 1.5
POE_CAMERA_FAILURES_TO_DISCONNECT = 3


def _poe_camera_probe_once() -> bool:
    """One ICMP-ping probe of the PoE camera. Updates _poe_camera_probe_state
    and returns the current connected verdict (after hysteresis). Never raises.

    Uses ICMP (shells out to /bin/ping) rather than TCP/HTTP because the
    M5Stack's HTTP server AND its TCP accept-backlog are both single-flight:
    while the vision pipeline is consuming /stream, no new HTTP requests and
    no new TCP connections to port 80 succeed. ICMP echo is answered by the
    ESP32 lwIP stack at the IP layer independently of the HTTP server state,
    so it correctly answers 'is the camera on the network and powered?' even
    while the camera is busy serving us video. Measured ~8ms response during
    stream load.
    """
    state = _poe_camera_probe_state
    state['last_probe_ts'] = time.time()

    cfg = load_config()
    poe_ip = str(cfg.get('poe_camera', {}).get('ip', '')).strip()
    if not poe_ip:
        state['connected'] = False
        state['consecutive_failures'] = POE_CAMERA_FAILURES_TO_DISCONNECT
        state['last_error'] = 'no IP configured'
        return False

    success = False
    err_msg = None
    try:
        # -c 1: one echo request. -W 2: 2-second wait for reply (per BusyBox/iputils
        # ping; rounded up from our 1.5s budget). -n: no DNS. Use subprocess timeout
        # as outer safety in case ping itself hangs.
        result = subprocess.run(
            ['ping', '-c', '1', '-W', '2', '-n', poe_ip],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=POE_CAMERA_PROBE_TIMEOUT_S + 1.5,
        )
        if result.returncode == 0:
            success = True
        else:
            err_msg = f'ping exit code {result.returncode}'
    except subprocess.TimeoutExpired:
        err_msg = f'ping process timeout for {poe_ip}'
    except FileNotFoundError:
        err_msg = "'ping' binary not found on PATH"
    except Exception as e:
        err_msg = f'ping unexpected: {e}'

    if success:
        state['consecutive_failures'] = 0
        state['last_success_ts'] = time.time()
        state['last_error'] = None
        if not state['connected']:
            log_event('camera', 'camera_reachable', 'PoE camera reachable again (icmp ping OK)',
                      severity=SEVERITY_INFO, ip=poe_ip)
        state['connected'] = True
    else:
        state['consecutive_failures'] += 1
        state['last_error'] = err_msg
        if state['connected'] and state['consecutive_failures'] >= POE_CAMERA_FAILURES_TO_DISCONNECT:
            log_event('camera', 'camera_disconnected',
                      f'PoE camera marked disconnected after {state["consecutive_failures"]} consecutive failures',
                      severity=SEVERITY_WARN, ip=poe_ip, last_error=state['last_error'],
                      consecutive_failures=state['consecutive_failures'])
            state['connected'] = False
    return state['connected']


def _poe_camera_probe_loop():
    """Background thread that probes the PoE camera every
    POE_CAMERA_PROBE_INTERVAL_S seconds and updates _poe_camera_probe_state.
    The PLC worker's camera_connected_provider just reads state['connected']
    — sub-microsecond, never blocks the PLC cycle."""
    while True:
        try:
            _poe_camera_probe_once()
        except Exception as e:
            logger.warning('PoE camera probe loop iteration crashed: %s', e)
        time.sleep(POE_CAMERA_PROBE_INTERVAL_S)


def start_poe_camera_probe_thread():
    t = threading.Thread(
        target=_poe_camera_probe_loop,
        daemon=True,
        name='poe-camera-probe',
    )
    t.start()
    logger.info(
        'PoE camera probe thread started (icmp ping, interval=%ss, timeout=%ss, fail_threshold=%d)',
        POE_CAMERA_PROBE_INTERVAL_S, POE_CAMERA_PROBE_TIMEOUT_S, POE_CAMERA_FAILURES_TO_DISCONNECT,
    )


def _poe_camera_connected_provider() -> bool:
    """Non-blocking read of the latest probe verdict — safe to call from the
    PLC worker every cycle. Returns True even after staleness so a crashed
    probe thread doesn't trip a false alarm; the probe-thread loop has its
    own exception handling and a missing thread would show in journal."""
    return bool(_poe_camera_probe_state.get('connected', True))


@app.route('/api/system/time', methods=['GET'])
def get_system_time():
    """Return the Pi's current system time. The Pi 5 has no battery-backed RTC
    and the production network is air-gapped (no NTP reach to internet), so the
    clock resets to a stale value at every boot. Dev UI uses this to detect
    drift and prompt the operator to push browser time via /api/system/set-time."""
    now = time.time()
    return jsonify({
        'success': True,
        'epoch': now,
        'iso': datetime.fromtimestamp(now).isoformat(timespec='seconds'),
        'tz': time.tzname[0],
    })


@app.route('/api/system/set-time', methods=['POST'])
def set_system_time():
    """Set the Pi's system clock from a value provided by the browser.

    Body: {"epoch": 1779260000.0}  OR  {"iso": "2026-05-26T12:58:00"}

    Sanity-checks the value (must be between 2025 and 2050) and rejects nonsense
    so a buggy caller can't pin the clock to 1970 or 9999. Requires sudoers
    NOPASSWD entry for /usr/bin/date (deployed alongside this code via
    deploy/sf2-clock-sudoers)."""
    data = request.get_json(silent=True) or {}
    epoch = data.get('epoch')
    iso = data.get('iso')
    if epoch is None and not iso:
        return jsonify({'success': False, 'error': 'provide epoch or iso'}), 400
    try:
        if epoch is not None:
            target_epoch = float(epoch)
        else:
            # Parse ISO 8601 / RFC 3339, allow Z suffix.
            s = str(iso).replace('Z', '+00:00')
            target_epoch = datetime.fromisoformat(s).timestamp()
    except Exception as e:
        return jsonify({'success': False, 'error': f'unparseable time: {e}'}), 400

    # Sanity window: 2025-01-01 to 2050-01-01 epoch range.
    if not (1735689600 < target_epoch < 2524608000):
        return jsonify({'success': False, 'error': 'time out of sane range (2025-2050)'}), 400

    target_iso = datetime.fromtimestamp(target_epoch).strftime('%Y-%m-%d %H:%M:%S')
    old_epoch = time.time()
    try:
        # -u/--utc would be ambiguous; we set local time in the Pi's configured TZ.
        # sudo -n: fail rather than prompt if sudoers isn't set up.
        result = subprocess.run(
            ['sudo', '-n', '/usr/bin/date', '-s', target_iso],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode != 0:
            return jsonify({
                'success': False,
                'error': f'date -s failed (exit {result.returncode})',
                'stderr': result.stderr.strip(),
                'hint': 'sudoers entry missing — see deploy/sf2-clock-sudoers',
            }), 500
    except subprocess.TimeoutExpired:
        return jsonify({'success': False, 'error': 'date command timed out'}), 500
    except FileNotFoundError:
        return jsonify({'success': False, 'error': 'date binary not found'}), 500

    log_event('system', 'clock_set',
              f'Pi clock manually set to {target_iso} (delta {target_epoch - old_epoch:+.1f}s)',
              severity=SEVERITY_INFO,
              old_epoch=round(old_epoch, 1),
              new_epoch=round(target_epoch, 1),
              delta_sec=round(target_epoch - old_epoch, 1),
              source=request.headers.get('User-Agent', 'unknown')[:80])
    return jsonify({
        'success': True,
        'new_epoch': target_epoch,
        'new_iso': datetime.fromtimestamp(target_epoch).isoformat(timespec='seconds'),
        'delta_sec': round(target_epoch - old_epoch, 1),
    })


@app.route('/api/events')
def get_events():
    """Recent structured events from /home/pi/sf2/logs/events-*.jsonl.

    Query params (all optional):
      limit:    max rows to return (default 200, cap 2000)
      since:    epoch seconds; rows with ts_epoch >= since are returned
      category: filter to one category (camera, robot, plc, auto_move, safety, manual, system)
      severity: filter to one severity (info, warn, error)

    Returns newest-first."""
    try:
        limit = min(int(request.args.get('limit', 200)), 2000)
    except Exception:
        limit = 200
    try:
        since = float(request.args.get('since')) if request.args.get('since') else None
    except Exception:
        since = None
    category = request.args.get('category') or None
    severity = request.args.get('severity') or None
    try:
        days = int(request.args.get('days', 2))
    except Exception:
        days = 2
    try:
        events = read_recent_events(limit=limit, since_epoch=since, category=category, severity=severity, days=days)
        return jsonify({'success': True, 'count': len(events), 'events': events})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/poe-camera/status')
def poe_camera_status():
    """Camera-reachability verdict. The endpoint name is legacy — production
    vision is now USB. Returns whether CameraService has an open VideoCapture
    and how stale the most recent frame is, so the vision-page connection
    badge reflects USB-camera health."""
    cam_ok = bool(
        camera_service is not None
        and camera_service.camera is not None
        and camera_service.camera.isOpened()
    )
    last_frame_ts = float(getattr(camera_service, 'frame_time', 0.0)) if camera_service else 0.0
    last_frame_age = round(time.time() - last_frame_ts, 2) if last_frame_ts else None
    fresh = bool(last_frame_age is not None and last_frame_age < 5.0)
    return jsonify({
        'configured': True,
        'connected': cam_ok and fresh,
        'ip': 'USB',
        'consecutive_failures': 0,
        'last_success_age_sec': last_frame_age,
        'last_probe_age_sec': last_frame_age,
        'last_error': None if cam_ok else 'usb_camera_not_open',
    })


@app.route('/api/poe-camera/stream')
def poe_camera_stream():
    """Proxy MJPEG stream from M5Stack PoE CAM-W (OV3660) to the browser.

    The camera serves multipart/x-mixed-replace at http://<ip>/stream.
    We open that connection and pipe the raw bytes through so the browser
    receives valid MJPEG regardless of mixed-content restrictions.
    """
    config = load_config()
    poe_ip = str(config.get('poe_camera', {}).get('ip', '')).strip()
    if not poe_ip:
        return jsonify({'error': 'PoE camera IP not configured. Set it on the Vision System page.'}), 503
    stream_url = f'http://{poe_ip}/stream'
    try:
        upstream = requests.get(stream_url, stream=True, timeout=(5, None))
        content_type = upstream.headers.get('Content-Type', 'multipart/x-mixed-replace; boundary=frame')

        def _relay():
            try:
                for chunk in upstream.iter_content(chunk_size=4096):
                    if chunk:
                        yield chunk
            except Exception as exc:
                logger.warning(f"PoE camera proxy stream ended: {exc}")
            finally:
                upstream.close()

        response = Response(_relay(), mimetype=content_type)
        response.headers['X-Frame-Options'] = 'ALLOWALL'
        response.headers['Access-Control-Allow-Origin'] = '*'
        response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate, max-age=0'
        response.headers['Pragma'] = 'no-cache'
        response.headers['Expires'] = '0'
        response.headers['X-Accel-Buffering'] = 'no'
        return response
    except requests.exceptions.ConnectionError:
        return jsonify({'error': f'Cannot connect to PoE camera at {poe_ip}. Check IP and network.'}), 503
    except Exception as exc:
        logger.error(f"PoE camera stream error: {exc}")
        return jsonify({'error': str(exc)}), 503


@app.route('/api/poe-camera/capture')
def poe_camera_capture():
    """Return the most recent raw JPEG the detection loop pulled from the cam.

    Used for AI training-image collection. Reads from the backend detection
    loop's cache instead of hitting the camera directly, so the Capture
    button never fights the loop for the M5Stack's single-client HTTP slot.
    Frame is at most POE_LOOP_INTERVAL_S seconds old.

    If the cache is empty (loop hasn't run yet, e.g. on first boot before the
    camera is reachable), falls back to a one-shot direct fetch after briefly
    pausing the loop so the request can't race.

    With ?stream=1, returns a multipart/x-mixed-replace MJPEG stream of the
    cached raw frames. Intended for the PLC HMI — pushes whatever the
    detection loop has already pulled, so it never competes with the loop
    for the M5Stack's single-client HTTP slot.
    """
    if request.args.get('stream', '').lower() in ('1', 'true', 'yes'):
        def _get_raw():
            with _poe_loop_lock:
                return _poe_loop_raw_jpeg
        return _mjpeg_response(_cached_mjpeg_generator(_get_raw))

    with _poe_loop_lock:
        cached = _poe_loop_raw_jpeg
    if cached is not None:
        response = Response(cached, mimetype='image/jpeg')
        response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
        return response

    # Fallback path — loop has no cached frame yet.
    global _poe_loop_pause_until
    cfg = load_config()
    poe_ip = str(cfg.get('poe_camera', {}).get('ip', '')).strip()
    if not poe_ip:
        return jsonify({'error': 'PoE camera IP not configured.'}), 503
    # Pause the loop for a second so we don't race it.
    _poe_loop_pause_until = time.time() + 1.5
    try:
        time.sleep(0.3)
        upstream = requests.get(f'http://{poe_ip}/capture', timeout=5)
        if upstream.status_code >= 400:
            return jsonify({'error': f'PoE camera returned HTTP {upstream.status_code}'}), 502
        response = Response(upstream.content, mimetype='image/jpeg')
        response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
        return response
    except requests.exceptions.ConnectionError:
        return jsonify({'error': f'Cannot connect to PoE camera at {poe_ip}.'}), 503
    except Exception as exc:
        logger.error(f"PoE camera capture error: {exc}")
        return jsonify({'error': str(exc)}), 503


# DISABLED: Digital twin routes commented out to reduce CPU usage
# def generate_digital_twin_frames():
#     """Generator for digital twin MJPEG stream - same format as camera."""
#     while True:
#         if digital_twin_stream_service is None:
#             break
#         frame_bytes = digital_twin_stream_service.get_frame_jpeg(quality=70)
#         if frame_bytes is None:
#             time.sleep(0.1)
#             continue
#         yield (b'--frame\r\n'
#                b'Content-Type: image/jpeg\r\n\r\n' + frame_bytes + b'\r\n')
#         time.sleep(0.1)  # ~10 FPS - 3D rendering is heavier than camera


@app.route('/camera-frame')
def camera_frame():
    """Single JPEG frame from camera - no Playwright, no extra deps. Use with live-view.html"""
    if camera_service is None:
        return Response(b'', status=503, mimetype='image/jpeg')
    frame = camera_service.get_frame_jpeg(quality=90, use_cache=True, max_cache_age=0.5)
    if frame is None:
        return Response(b'', status=503, mimetype='image/jpeg')
    return Response(frame, mimetype='image/jpeg')


# DISABLED: Digital twin frame endpoint commented out to reduce CPU usage
# @app.route('/digital-twin-frame')
# def digital_twin_frame():
#     """Single JPEG frame from Playwright-rendered 3D - needs playwright. Prefer camera-frame instead."""
#     if digital_twin_stream_service is None:
#         return Response(b'', status=503, mimetype='image/jpeg')
#     frame = digital_twin_stream_service.get_frame_jpeg(quality=70)
#     if frame is None:
#         return Response(b'', status=503, mimetype='image/jpeg')
#     return Response(frame, mimetype='image/jpeg')


# DISABLED: Digital twin stream endpoint commented out to reduce CPU usage
# @app.route('/api/digital-twin/stream')
# def digital_twin_stream():
#     """MJPEG stream of rendered digital twin - for HMI panels that cannot run WebGL.
#
#     The Pi renders the 3D view in headless Chromium and streams it.
#     Use this URL in WinCC (same as camera stream) when the panel cannot render Three.js.
#     """
#     if digital_twin_stream_service is None:
#         return jsonify({'error': 'Digital twin stream not available (Playwright not installed?)'}), 503
#     response = Response(
#         generate_digital_twin_frames(),
#         mimetype='multipart/x-mixed-replace; boundary=frame'
#     )
#     response.headers['X-Frame-Options'] = 'ALLOWALL'
#     response.headers['Access-Control-Allow-Origin'] = '*'
#     return response


# DISABLED: Digital Twin State Management commented out to reduce CPU usage
# digital_twin_state = {
#     'boxes': [],  # List of boxes with {id, x, y, z, color, state}
#     'last_updated': 0
# }

# @app.route('/api/digital-twin/state', methods=['GET'])
# def get_digital_twin_state():
#     """Get current digital twin state (boxes, positions, etc.)"""
#     return jsonify(digital_twin_state)

# @app.route('/api/digital-twin/state', methods=['POST'])
# def update_digital_twin_state():
#     """Update digital twin state (called when user interacts with digital-twin.html)"""
#     global digital_twin_state
#     try:
#         data = request.json
#         digital_twin_state['boxes'] = data.get('boxes', [])
#         digital_twin_state['last_updated'] = time.time()
#         return jsonify({'success': True, 'timestamp': digital_twin_state['last_updated']})
#     except Exception as e:
#         logger.error(f"Error updating digital twin state: {e}")
#         return jsonify({'success': False, 'error': str(e)}), 500




@app.route('/api/camera/status', methods=['GET'])
def camera_status():
    """Get camera connection status"""
    if camera_service is None:
        return jsonify({
            'initialized': False,
            'connected': False,
            'error': 'Camera service not initialized'
        })
    
    try:
        # SIMPLE: Check if camera is opened, not just if we can read a frame
        # Camera might be initialized but still warming up
        with camera_service.lock:
            camera_opened = camera_service.camera is not None and camera_service.camera.isOpened()
        
        # Non-blocking check: do NOT read camera here (read() can block on USB timeout).
        # Consider camera readable once at least one frame has been captured.
        last_frame_time = float(camera_service.frame_time or 0)
        can_read = bool(camera_service.last_frame is not None)
        
        # Camera is connected if it's opened (even if we can't read yet - might be warming up)
        connected = camera_opened
        
        return jsonify({
            'initialized': True,
            'connected': connected,
            'can_read': can_read,  # Additional info: can we actually read frames?
            'camera_index': camera_service.camera_index,
            'camera_source': camera_service.active_camera_source,
            'resolution': {
                'width': camera_service.width,
                'height': camera_service.height
            },
            'last_frame_time': last_frame_time
        })
    except Exception as e:
        logger.error(f"Error checking camera status: {e}")
        return jsonify({
            'initialized': True,
            'connected': False,
            'error': str(e)
        }), 500

@app.route('/api/vision/status', methods=['GET'])
def vision_status():
    """Compatibility alias for dashboard clients expecting /api/vision/status."""
    if camera_service is None:
        return jsonify({
            'active': False,
            'status': 'OFFLINE',
            'fps': 0,
            'connected': False,
            'initialized': False
        })

    try:
        with camera_service.lock:
            camera_opened = camera_service.camera is not None and camera_service.camera.isOpened()

        last_frame_time = float(camera_service.frame_time or 0)
        can_read = bool(camera_service.last_frame is not None)
        fps = 0
        if last_frame_time > 0:
            age = max(0.0, time.time() - last_frame_time)
            fps = round(1.0 / age, 1) if age > 0 else 0

        active = bool(camera_opened and can_read)
        return jsonify({
            'active': active,
            'status': 'ACTIVE' if active else ('IDLE' if camera_opened else 'OFFLINE'),
            'fps': fps,
            'connected': camera_opened,
            'initialized': camera_opened
        })
    except Exception as e:
        logger.error(f"Vision status error: {e}")
        return jsonify({
            'active': False,
            'status': 'ERROR',
            'fps': 0,
            'connected': False,
            'initialized': False,
            'error': str(e)
        }), 500

@app.route('/api/camera/connect', methods=['POST'])
def camera_connect():
    """Initialize and connect to camera"""
    global camera_service
    
    try:
        data = request.json or {}
        camera_index = data.get('index', 0)
        width = data.get('width', 640)
        height = data.get('height', 480)
        
        if camera_service is None:
            camera_service = CameraService(
                camera_index=camera_index,
                width=width,
                height=height
            )
        
        success = camera_service.initialize_camera()
        
        if success:
            # Update config
            config = load_config()
            config['camera'] = {
                'index': camera_index,
                'width': width,
                'height': height
            }
            save_config(config)
        
        return jsonify({
            'success': success,
            'connected': success,
            'error': None if success else 'Failed to initialize camera'
        })
    except Exception as e:
        logger.error(f"Error connecting camera: {e}")
        return jsonify({
            'success': False,
            'connected': False,
            'error': str(e)
        }), 500

@app.route('/api/camera/disconnect', methods=['POST'])
def camera_disconnect():
    """Disconnect and release camera"""
    global camera_service
    
    try:
        if camera_service is not None:
            camera_service.release_camera()
        
        return jsonify({'success': True})
    except Exception as e:
        logger.error(f"Error disconnecting camera: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/api/camera/capture', methods=['GET'])
def camera_capture():
    """Capture a single frame as JPEG - uses cached frame if recent to reduce camera load"""
    if camera_service is None:
        return jsonify({'error': 'Camera service not initialized'}), 503
    
    try:
        # SIMPLE: Check if camera is actually opened before trying to capture
        with camera_service.lock:
            if camera_service.camera is None or not camera_service.camera.isOpened():
                return jsonify({'error': 'Camera not opened'}), 503
        
        # Use cached frame if less than 0.5 seconds old (optimization for 1-second snapshot updates)
        frame_bytes = camera_service.get_frame_jpeg(quality=95, use_cache=True, max_cache_age=0.5)
        if frame_bytes is None:
            return jsonify({'error': 'Failed to capture frame - camera may still be warming up'}), 500
        
        return Response(
            frame_bytes,
            mimetype='image/jpeg',
            headers={'Content-Disposition': 'inline; filename=capture.jpg'}
        )
    except Exception as e:
        logger.error(f"Error capturing frame: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/camera/crop', methods=['GET'])
def get_camera_crop():
    """Get current camera crop settings"""
    if camera_service is None:
        return jsonify({'error': 'Camera service not initialized'}), 503
    
    try:
        crop_settings = camera_service.get_crop()
        return jsonify(crop_settings)
    except Exception as e:
        logger.error(f"Error getting crop settings: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/camera/crop', methods=['POST'])
def set_camera_crop():
    """Set camera crop settings"""
    if camera_service is None:
        return jsonify({'error': 'Camera service not initialized'}), 503
    
    try:
        data = request.json or {}
        enabled = data.get('enabled', False)
        x = data.get('x', 0)
        y = data.get('y', 0)
        width = data.get('width', 100)
        height = data.get('height', 100)
        
        camera_service.set_crop(enabled, x, y, width, height)
        
        # Save to config
        config = load_config()
        if 'camera' not in config:
            config['camera'] = {}
        config['camera']['crop'] = {
            'enabled': enabled,
            'x': x,
            'y': y,
            'width': width,
            'height': height
        }
        save_config(config)
        
        return jsonify({'success': True, 'crop': camera_service.get_crop()})
    except Exception as e:
        logger.error(f"Error setting crop: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/camera/focus', methods=['GET'])
def get_camera_focus():
    """Get current USB-camera focus settings (autofocus on/off + manual value)."""
    cfg = load_config()
    focus_cfg = (cfg.get('camera') or {}).get('focus') or {}
    autofocus = bool(focus_cfg.get('autofocus', False))
    try:
        value = int(focus_cfg.get('value', 550))
    except (TypeError, ValueError):
        value = 550
    return jsonify({
        'autofocus': autofocus,
        'value': value,
        'min': 0,
        'max': 1023,
        'step': 5,
    })


@app.route('/api/camera/focus', methods=['POST'])
def set_camera_focus():
    """Set USB-camera autofocus + manual focus_absolute via v4l2-ctl, and
    persist to config so the value survives restarts / camera reopens."""
    if camera_service is None:
        return jsonify({'error': 'Camera service not initialized'}), 503
    try:
        data = request.json or {}
        autofocus = bool(data.get('autofocus', False))
        try:
            value = int(data.get('value', 0))
        except (TypeError, ValueError):
            value = 0
        value = max(0, min(1023, value))

        camera_service.focus_autofocus = autofocus
        camera_service.focus_value = value
        ok, err = camera_service.apply_v4l2_focus()

        cfg = load_config()
        cfg.setdefault('camera', {})
        cfg['camera']['focus'] = {'autofocus': autofocus, 'value': value}
        save_config(cfg)

        return jsonify({
            'success': bool(ok),
            'autofocus': autofocus,
            'value': value,
            'error': err,
        })
    except Exception as e:
        logger.error(f"Error setting camera focus: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/camera/controls', methods=['GET'])
def get_camera_controls():
    """List available v4l2 controls for the USB camera.

    Returns the parsed output of `v4l2-ctl --list-ctrls`, filtered to
    the whitelist the backend cares about (brightness, contrast,
    saturation, gain, white balance, exposure, etc.). Each entry has
    min / max / step / default / value so the frontend can render a
    slider with the correct range. Persisted operator values from
    config.json override the live `value` so the slider reflects what
    will actually be applied after a camera reopen.
    """
    if camera_service is None:
        return jsonify({'controls': [], 'error': 'Camera service not initialized'}), 503
    try:
        controls = camera_service.list_v4l2_controls()
        persisted = (load_config().get('camera') or {}).get('v4l2_controls') or {}
        for c in controls:
            if c['name'] in persisted:
                try:
                    c['value'] = int(persisted[c['name']])
                    c['persisted'] = True
                except (TypeError, ValueError):
                    pass
        return jsonify({'controls': controls})
    except Exception as e:
        logger.error(f"Error listing camera controls: {e}")
        return jsonify({'controls': [], 'error': str(e)}), 500


@app.route('/api/camera/controls', methods=['POST'])
def set_camera_controls():
    """Set one or more v4l2 controls + persist to config.json so they
    re-apply on every camera reopen.

    Body: {"controls": {"brightness": 128, "contrast": 100}}
    Returns: per-control success / error map.
    """
    if camera_service is None:
        return jsonify({'error': 'Camera service not initialized'}), 503
    try:
        data = request.json or {}
        new_controls = data.get('controls') or {}
        # Coerce values to int and ignore non-numeric junk.
        cleaned = {}
        for name, val in new_controls.items():
            try:
                cleaned[str(name)] = int(val)
            except (TypeError, ValueError):
                continue
        if not cleaned:
            return jsonify({'success': False, 'error': 'no valid controls supplied'}), 400

        # Apply live, then merge into the cached dict so the next reopen
        # picks them up.
        per_control_err = camera_service.apply_v4l2_controls_dict(cleaned)
        camera_service.v4l2_controls = {
            **(camera_service.v4l2_controls or {}),
            **cleaned,
        }

        # Persist to config — under camera.v4l2_controls so future
        # backend starts know about them.
        cfg = load_config()
        cfg.setdefault('camera', {})
        merged = {**(cfg['camera'].get('v4l2_controls') or {}), **cleaned}
        cfg['camera']['v4l2_controls'] = merged
        save_config(cfg)

        all_ok = all(v is None for v in per_control_err.values())
        return jsonify({
            'success': all_ok,
            'results': per_control_err,
            'applied': cleaned,
        })
    except Exception as e:
        logger.error(f"Error setting camera controls: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/vision/roi', methods=['GET'])
def get_detection_roi():
    """Get current detection ROI (expected cube position) settings."""
    if camera_service is None:
        return jsonify({'error': 'Camera service not initialized'}), 503

    try:
        roi_settings = camera_service.get_detection_roi()
        return jsonify(roi_settings)
    except Exception as e:
        logger.error(f"Error getting detection ROI settings: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/vision/roi', methods=['POST'])
def set_detection_roi():
    """Set detection ROI (expected cube position)."""
    if camera_service is None:
        return jsonify({'error': 'Camera service not initialized'}), 503

    try:
        data = request.json or {}
        enabled = data.get('enabled', False)
        x = data.get('x', 0)
        y = data.get('y', 0)
        width = data.get('width', 100)
        height = data.get('height', 100)

        camera_service.set_detection_roi(enabled, x, y, width, height)

        # Persist to config file
        config = load_config()
        if 'camera' not in config:
            config['camera'] = {}
        config['camera']['detection_roi'] = {
            'enabled': enabled,
            'x': x,
            'y': y,
            'width': width,
            'height': height,
        }
        save_config(config)

        return jsonify({'success': True, 'detection_roi': camera_service.get_detection_roi()})
    except Exception as e:
        logger.error(f"Error setting detection ROI: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/hotspot/status', methods=['GET'])
def hotspot_status():
    """Check basic Raspberry Pi WiFi hotspot status (hostapd/dnsmasq/wlan0).

    This is a simple, beginner-friendly diagnostic:
    - Checks if hostapd service is active (WiFi access point)
    - Checks if dnsmasq service is active (DHCP server)
    - Checks if wlan0 has IP 192.168.4.1 (from setup_wifi_access_point.sh)
    - Optionally reports how many devices have DHCP leases
    """
    status = {
        'hostapd_active': False,
        'dnsmasq_active': False,
        'wlan0_has_ap_ip': False,
        'leases_count': 0,
        'ok': False,
        'error': None,
        'ap_interface': 'wlan0',
        'ap_ip': None,
        'failed_checks': [],
    }

    try:
        def _service_is_active(service_name: str) -> bool:
            """Check service state with systemctl, then fallback to process check."""
            try:
                result = subprocess.run(
                    ['systemctl', 'is-active', service_name],
                    capture_output=True,
                    text=True,
                    timeout=2,
                )
                if result.stdout.strip() == 'active':
                    return True
            except Exception:
                pass

            # Fallback when systemctl is unavailable or service units are unusual.
            try:
                proc = subprocess.run(
                    ['pgrep', '-x', service_name],
                    capture_output=True,
                    text=True,
                    timeout=2,
                )
                return proc.returncode == 0
            except Exception:
                return False

        # Detect AP interface from hostapd config when available.
        ap_interface = 'wlan0'
        try:
            hostapd_cfg = '/etc/hostapd/hostapd.conf'
            if os.path.exists(hostapd_cfg):
                with open(hostapd_cfg, 'r', encoding='utf-8', errors='ignore') as f:
                    for raw_line in f:
                        line = raw_line.strip()
                        if line.startswith('interface='):
                            value = line.split('=', 1)[1].strip()
                            if value:
                                ap_interface = value
                            break
        except Exception as e:
            logger.warning(f"Error reading hostapd interface from config: {e}")
        status['ap_interface'] = ap_interface

        # Check hostapd service
        try:
            status['hostapd_active'] = _service_is_active('hostapd')
        except Exception as e:
            logger.warning(f"Error checking hostapd status: {e}")

        # Check dnsmasq service
        try:
            status['dnsmasq_active'] = _service_is_active('dnsmasq')
        except Exception as e:
            logger.warning(f"Error checking dnsmasq status: {e}")

        # Check AP interface IP address
        try:
            ip_result = subprocess.run(
                ['ip', '-4', '-o', 'addr', 'show', ap_interface],
                capture_output=True,
                text=True,
                timeout=2,
            )
            ap_ip = None
            for line in ip_result.stdout.splitlines():
                parts = line.split()
                if 'inet' in parts:
                    inet_idx = parts.index('inet')
                    if inet_idx + 1 < len(parts):
                        ap_ip = parts[inet_idx + 1].split('/')[0]
                        break
            status['ap_ip'] = ap_ip
            status['wlan0_has_ap_ip'] = ap_ip == '192.168.4.1'
        except Exception as e:
            logger.warning(f"Error checking {ap_interface} IP address: {e}")

        # Count DHCP leases (connected devices)
        try:
            leases_path = '/var/lib/misc/dnsmasq.leases'
            if os.path.exists(leases_path):
                with open(leases_path, 'r') as f:
                    leases_lines = [line for line in f.read().splitlines() if line.strip()]
                    status['leases_count'] = len(leases_lines)
        except Exception as e:
            logger.warning(f"Error reading dnsmasq leases: {e}")

        # Overall hotspot OK if both services are active and wlan0 has AP IP
        status['ok'] = (
            status['hostapd_active'] and
            status['dnsmasq_active'] and
            status['wlan0_has_ap_ip']
        )

        if not status['hostapd_active']:
            status['failed_checks'].append('hostapd service is not active')
        if not status['dnsmasq_active']:
            status['failed_checks'].append('dnsmasq service is not active')
        if not status['wlan0_has_ap_ip']:
            current_ip = status.get('ap_ip') or 'none'
            status['failed_checks'].append(
                f"{status['ap_interface']} IP is {current_ip}, expected 192.168.4.1"
            )

        return jsonify(status)
    except Exception as e:
        logger.error(f"Error in hotspot_status: {e}")
        status['error'] = str(e)
        return jsonify(status), 500

@app.route('/api/vision/detect-objects', methods=['POST'])
def vision_detect_objects():
    """Run object detection on current frame"""
    if camera_service is None:
        return jsonify({'error': 'Camera service not initialized'}), 503
    
    try:
        data = request.json or {}
        method = data.get('method', 'contour')  # 'contour', 'blob', 'combined'
        
        # Read current frame
        frame = camera_service.read_frame()
        if frame is None:
            return jsonify({'error': 'Failed to read frame from camera'}), 500
        
        # Extract detection parameters
        detection_params = data.get('params', {})
        
        # Run object detection
        results = camera_service.detect_objects(frame, method=method, params=detection_params)
        
        # Optionally draw objects on frame
        if data.get('annotate', False) and results['objects_found']:
            annotated_frame = camera_service.draw_objects(frame, results['objects'])
            # Encode annotated frame
            encode_param = [int(cv2.IMWRITE_JPEG_QUALITY), 85]
            ret, buffer = cv2.imencode('.jpg', annotated_frame, encode_param)
            if ret:
                results['annotated_image'] = buffer.tobytes().hex()
        
        return jsonify(results)
    except Exception as e:
        logger.error(f"Error in object detection: {e}")
        return jsonify({'error': str(e)}), 500

# Removed duplicate vision_detect function - using the one at line 1140 instead

@app.route('/api/vision/analyze', methods=['POST'])
def vision_analyze():
    """Analyze frame and return annotated image (with optional object detection)
    
    SIMPLE: No start command check - polling loop handles camera control.
    """
    if camera_service is None:
        return jsonify({'error': 'Camera service not initialized'}), 503
    
    try:
        
        data = request.json or {}
        method = data.get('method', 'combined')
        use_object_detection = data.get('use_object_detection', False)
        object_method = data.get('object_method', 'contour')
        
        # Read current frame
        frame = camera_service.read_frame()
        if frame is None:
            return jsonify({'error': 'Failed to read frame from camera'}), 500
        
        # Extract detection parameters
        detection_params = data.get('params', {})
        object_params = data.get('object_params', {})
        
        detected_objects = []
        roi_regions = []
        
        # Run object detection first if enabled
        detected_objects = []
        if use_object_detection:
            # If using YOLO, call vision service
            if object_method == 'yolo':
                object_results = call_vision_service(frame, object_params)
                detected_objects = object_results.get('objects', [])
            else:
                # Non-YOLO methods use camera_service directly
                object_results = camera_service.detect_objects(frame, method=object_method, params=object_params)
                detected_objects = object_results.get('objects', [])
            
            # Find the most central counter (only process 1 counter)
            central_counter = find_most_central_counter(detected_objects, frame.shape)
            
            if central_counter:
                # Only process the most central counter
                logger.info(f"ðŸŽ¯ Processing most central counter (out of {len(detected_objects)} detected)")
                
                # Load existing counter positions (from JSON file and saved images)
                existing_counters = load_existing_counter_positions()
                existing_counter_numbers = set(existing_counters.keys())
                
                # Track which detected objects have been matched in this frame
                detection_timestamp = time.time()
                matched_counters = {}  # Maps counter_number -> obj for position tracking
                updated_positions = {}  # Track positions to save at end
                
                obj_center = central_counter.get('center', (central_counter.get('x', 0) + central_counter.get('width', 0) // 2,
                                                            central_counter.get('y', 0) + central_counter.get('height', 0) // 2))
                
                # Try to match this object to an existing counter by position
                matched_counter_num = find_matching_counter(central_counter, existing_counters)
                
                if matched_counter_num:
                    # Matched to an existing counter - use that number
                    central_counter['counterNumber'] = matched_counter_num
                    # Update position for future matching
                    updated_positions[matched_counter_num] = {
                        'x': central_counter.get('x', 0),
                        'y': central_counter.get('y', 0),
                        'center': obj_center,
                        'last_seen_timestamp': detection_timestamp
                    }
                    matched_counters[matched_counter_num] = updated_positions[matched_counter_num]
                    # Always save a new image with timestamp (allows multiple images per counter)
                    saved_path = save_counter_image(frame, central_counter, matched_counter_num, detection_timestamp)
                    if saved_path:
                        central_counter['saved_image_path'] = saved_path
                else:
                    # No match found - assign new number and save image
                    counter_num = get_next_counter_number()
                    saved_path = save_counter_image(frame, central_counter, counter_num, detection_timestamp)
                    if saved_path:
                        central_counter['counterNumber'] = counter_num
                        existing_counter_numbers.add(counter_num)
                        # Track position for future matching
                        updated_positions[counter_num] = {
                            'x': central_counter.get('x', 0),
                            'y': central_counter.get('y', 0),
                            'center': obj_center,
                            'last_seen_timestamp': detection_timestamp
                        }
                        matched_counters[counter_num] = updated_positions[counter_num]
                        central_counter['saved_image_path'] = saved_path
                
                # Save updated positions for next detection cycle
                if updated_positions:
                    # Merge with existing positions
                    all_positions = existing_counters.copy()
                    all_positions.update(updated_positions)
                    save_counter_positions(all_positions)
                
                # Extract ROI region from the central counter
                x, y = central_counter['x'], central_counter['y']
                w, h = central_counter['width'], central_counter['height']
                padding = object_params.get('roi_padding', 10)
                x1 = max(0, x - padding)
                y1 = max(0, y - padding)
                x2 = min(frame.shape[1], x + w + padding)
                y2 = min(frame.shape[0], y + h + padding)
                roi_regions.append((x1, y1, x2, y2))
                
                # Update detected_objects to only include the central counter
                detected_objects = [central_counter]
            else:
                detected_objects = []
                logger.info("No counters detected")
        
        # Return object detection results only (defect detection disabled)
        results = {
            'defects_found': False,
            'defect_count': 0,
            'defects': [],
            'confidence': 0.0,
            'method': method,
            'objects_detected': len(detected_objects),
            'timestamp': time.time()
        }
        
        results['detected_objects'] = detected_objects
        
        # Draw objects on frame
        annotated_frame = frame.copy()
        if detected_objects:
            annotated_frame = camera_service.draw_objects(annotated_frame, detected_objects, color=(0, 255, 0))

        # Draw detection ROI on analyzed image for visual verification
        roi_cfg = object_params.get('detection_roi')
        if isinstance(roi_cfg, dict):
            roi_enabled = bool(roi_cfg.get('enabled', False))
            roi_x = float(roi_cfg.get('x', 0))
            roi_y = float(roi_cfg.get('y', 0))
            roi_width = float(roi_cfg.get('width', 100))
            roi_height = float(roi_cfg.get('height', 100))
        else:
            service_roi = camera_service.get_detection_roi()
            roi_enabled = bool(service_roi.get('enabled', False))
            roi_x = float(service_roi.get('x', 0))
            roi_y = float(service_roi.get('y', 0))
            roi_width = float(service_roi.get('width', 100))
            roi_height = float(service_roi.get('height', 100))

        if roi_enabled:
            frame_h, frame_w = annotated_frame.shape[:2]
            x1 = int(frame_w * max(0.0, min(100.0, roi_x)) / 100.0)
            y1 = int(frame_h * max(0.0, min(100.0, roi_y)) / 100.0)
            x2 = int(frame_w * max(0.0, min(100.0, roi_x + roi_width)) / 100.0)
            y2 = int(frame_h * max(0.0, min(100.0, roi_y + roi_height)) / 100.0)
            x1 = max(0, min(x1, frame_w - 1))
            y1 = max(0, min(y1, frame_h - 1))
            x2 = max(x1 + 1, min(x2, frame_w))
            y2 = max(y1 + 1, min(y2, frame_h))

            cv2.rectangle(annotated_frame, (x1, y1), (x2, y2), (255, 255, 0), 2)
            cv2.putText(
                annotated_frame,
                'DETECTION ROI',
                (x1 + 6, max(20, y1 - 8)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.55,
                (255, 255, 0),
                2
            )
        
        # Cache the analyzed frame for PLC HMI stream
        camera_service.set_analyzed_frame(annotated_frame)
        
        # Encode as JPEG
        encode_param = [int(cv2.IMWRITE_JPEG_QUALITY), 90]
        ret, buffer = cv2.imencode('.jpg', annotated_frame, encode_param)
        
        if not ret:
            return jsonify({'error': 'Failed to encode annotated image'}), 500
        
        # Return both JSON results and image
        detected_objects_header = json.dumps(detected_objects, separators=(',', ':'))
        return Response(
            buffer.tobytes(),
            mimetype='image/jpeg',
            headers={
                'X-Defect-Count': str(results['defect_count']),
                'X-Defects-Found': str(results['defects_found']).lower(),
                'X-Confidence': str(results['confidence']),
                'X-Objects-Detected': str(results.get('objects_detected', 0)),
                'X-Detected-Objects': detected_objects_header,
                'Content-Disposition': 'inline; filename=analyzed.jpg'
            }
        )
    except Exception as e:
        logger.error(f"Error in vision analysis: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/vision/detect', methods=['POST'])
def vision_detect():
    """Detect objects/defects and return JSON results (no image)
    
    SIMPLE: No start command check - polling loop handles camera control.
    """
    if camera_service is None:
        return jsonify({'error': 'Camera service not initialized'}), 503

    try:
        
        data = request.json or {}
        object_detection_enabled = data.get('object_detection_enabled', True)
        defect_detection_enabled = data.get('defect_detection_enabled', False)
        object_method = data.get('object_method', 'blob')  # YOLO disabled on Pi 4 for now
        defect_method = data.get('method', 'combined')

        # Read current frame
        frame = camera_service.read_frame()
        if frame is None:
            return jsonify({'error': 'Failed to read frame from camera'}), 500

        # Extract detection parameters
        detection_params = data.get('params', {})
        object_params = data.get('object_params', {})

        results = {
            'object_detection_enabled': object_detection_enabled,
            'defect_detection_enabled': defect_detection_enabled,
            'timestamp': time.time()
        }

        detected_objects = []

        # Run object detection if enabled
        if object_detection_enabled:
            # If using YOLO, call vision service instead of direct YOLO
            if object_method == 'yolo':
                object_results = call_vision_service(frame, object_params)
            else:
                # Non-YOLO methods use camera_service directly
                object_results = camera_service.detect_objects(frame, method=object_method, params=object_params)
            
            # Check for errors in detection
            if 'error' in object_results:
                logger.error(f"Object detection error: {object_results['error']}")
                results['detection_error'] = object_results['error']
            
            detected_objects = object_results.get('objects', [])
            
            # Assign counter numbers (images are saved in /api/vision/analyze endpoint to avoid duplicates)
            # Use the same counter tracking logic as /api/vision/analyze
            if detected_objects:
                # Check which counters already have images (have been seen before)
                existing_counter_numbers = set()
                if os.path.exists(COUNTER_IMAGES_DIR):
                    for filename in os.listdir(COUNTER_IMAGES_DIR):
                        if filename.startswith('counter_') and filename.endswith('.jpg'):
                            parts = filename.split('_')
                            if len(parts) >= 2:
                                try:
                                    existing_counter_numbers.add(int(parts[1]))
                                except ValueError:
                                    pass
                
                # Sort by x position (left to right) for consistent ordering
                detected_objects.sort(key=lambda obj: obj.get('x', 0))
                
                # Assign new numbers incrementally
                for obj in detected_objects:
                    if 'counterNumber' not in obj:
                        obj['counterNumber'] = get_next_counter_number()
            
            results['object_count'] = len(detected_objects)
            results['objects'] = detected_objects
            results['objects_found'] = len(detected_objects) > 0
            results['object_method'] = object_method
            
            # Log detection results for debugging
            logger.info(f"Detection completed: {len(detected_objects)} objects found using {object_method} method")

        # Run defect detection if enabled (currently disabled)
        defect_count = 0
        defect_detected = False
        
        if defect_detection_enabled:
            results['defects_found'] = False
            results['defect_count'] = 0
            results['defects'] = []
            results['confidence'] = 0.0
            results['defect_method'] = defect_method
            results['note'] = 'Defect detection is currently disabled'
        else:
            # Check stored defect results to get defect count
            try:
                if os.path.exists(COUNTER_DEFECTS_FILE):
                    with open(COUNTER_DEFECTS_FILE, 'r') as f:
                        defect_data = json.load(f)
                        # Count defects with significant issues
                        defect_count = sum(1 for item in defect_data.values() 
                                         if item.get('defect_results', {}).get('defects_found', False))
                        defect_detected = defect_count > 0
            except Exception as e:
                logger.debug(f"Error reading defect data: {e}")

        queue_vision_result(
            defect_detected=defect_detected
        )

        return jsonify(results)

    except Exception as e:
        logger.error(f"Error in vision detection: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/vision/process-manual', methods=['POST'])
def vision_process_manual():
    """Manually trigger vision processing"""
    logger.info("ðŸ“¸ Manual vision processing triggered via API")

    if plc_client is None or not hasattr(plc_client, 'worker') or plc_client.worker is None:
        return jsonify({'success': False, 'error': 'PLC worker not initialized'}), 503

    cache_snapshot = get_plc_cache()
    threading.Thread(
        target=process_vision_cycle_new,
        args=(cache_snapshot, plc_client.worker),
        daemon=True
    ).start()

    return jsonify({
        'success': True,
        'message': 'Vision processing started. Results will be available shortly.'
    })

@app.route('/api/vision/test-color-voting', methods=['POST'])
def test_color_voting():
    """Test the majority voting color detection system"""
    global latest_annotated_image, latest_annotated_mime

    if camera_service is None:
        return jsonify({'error': 'Camera service not initialized'}), 503

    try:
        data = request.json or {}
        num_samples = data.get('num_samples', 10)
        delay_ms = data.get('delay_ms', 50)
        persisted_params = get_saved_object_params()
        min_area = data.get('min_area', persisted_params['min_area'])
        max_area = data.get('max_area', persisted_params['max_area'])

        logger.info(f"ðŸ§ª Testing color voting with {num_samples} samples")

        # Run majority voting detection
        result = camera_service.detect_cube_color_with_voting(
            num_samples=num_samples,
            delay_ms=delay_ms,
            min_area=min_area,
            max_area=max_area
        )

        # Store the annotated image for the stream endpoint
        if result.get('annotated_image'):
            latest_annotated_image = result['annotated_image']
            fmt = str(result.get('annotated_image_format', 'jpeg')).lower()
            latest_annotated_mime = 'image/png' if fmt == 'png' else 'image/jpeg'

        return jsonify({
            'success': True,
            'result': result
        })
    except Exception as e:
        logger.error(f"Error in test color voting: {e}", exc_info=True)
        return jsonify({'error': str(e)}), 500

@app.route('/api/vision/annotated-result')
def get_annotated_result():
    """Legacy URL kept alive for the PLC HMI panel.

    The old USB / colour-voting pipeline is dormant — production vision is
    now the always-on YOLO loop fed from the USB camera. Forward to the
    PoE-style annotated handler so the HMI's iframe (or
    /api/vision/annotated-result?stream=1) keeps working without HMI
    config changes. Honours ?stream=1 the same way as before.
    """
    return poe_vision_annotated()

@app.route('/api/vision/detection-enabled', methods=['GET', 'POST'])
def vision_detection_enabled_endpoint():
    """Enable or disable the colour-detection vision cycle (e.g. when switching to PoE CAM mode)."""
    global vision_detection_enabled
    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        vision_detection_enabled = bool(data.get('enabled', True))
        logger.info(f"Vision detection {'enabled' if vision_detection_enabled else 'disabled'} via API")
        return jsonify({'success': True, 'detection_enabled': vision_detection_enabled})
    return jsonify({'detection_enabled': vision_detection_enabled})


@app.route('/api/poe-vision/status', methods=['GET'])
def poe_vision_status():
    """Return cube detector model status."""
    return jsonify(poe_vision_service.status())


@app.route('/api/poe-vision/detect', methods=['POST'])
def poe_vision_detect():
    """Return the latest cached detection result.

    The backend detection loop (see start_poe_detection_loop) is the sole
    owner of the M5Stack camera's single-client HTTP slot, so POST /detect
    no longer fetches inline — it just hands back whatever the loop produced
    most recently. The body is ignored (kept for backwards compat).
    """
    with _poe_loop_lock:
        cached = dict(_poe_loop_result) if _poe_loop_result else None
    if cached is None:
        if not (poe_vision_service.is_ready() or poe_vision_service.load_model()):
            return jsonify({'ok': False, 'error': 'model_not_loaded',
                            'hint': 'Train the cube detector first — see cube-training/CUBE_TRAINING_GUIDE.md'}), 503
        return jsonify({'ok': False, 'error': 'no_result_yet',
                        'hint': 'Backend detection loop has not completed its first cycle.'}), 503
    return jsonify(cached)


@app.route('/api/poe-vision/latest-result', methods=['GET'])
def poe_vision_latest_result():
    """Return the latest cached detection result from the backend loop."""
    with _poe_loop_lock:
        cached = dict(_poe_loop_result) if _poe_loop_result else None
    if cached is None:
        return jsonify({'ok': False, 'error': 'no_result_yet'}), 503
    return jsonify(cached)


# PoE alias for /api/vision/annotated-result removed — USB / color-voting
# pipeline reactivated owns this URL again. The PoE-native annotated stream
# is still available at /api/poe-vision/annotated.


@app.route('/api/poe-vision/annotated', methods=['GET'])
def poe_vision_annotated():
    """Return the most-recent annotated frame as a JPEG image (from the
    backend detection loop).

    With ?stream=1, returns a multipart/x-mixed-replace MJPEG stream of the
    cached annotated frames. Intended for the PLC HMI — pushes whatever the
    loop has already produced, so it never competes with the loop for the
    M5Stack's single-client HTTP slot. Frame rate = loop cadence (~1 FPS).
    """
    if request.args.get('stream', '').lower() in ('1', 'true', 'yes'):
        def _get_anno():
            with _poe_loop_lock:
                return _poe_loop_anno_jpeg
        return _mjpeg_response(_cached_mjpeg_generator(_get_anno))

    with _poe_loop_lock:
        jpeg = _poe_loop_anno_jpeg
    if jpeg is None:
        # Fall back to the legacy cache so existing GETs don't suddenly 404
        # during the transition between code paths.
        with _poe_latest_lock:
            jpeg = _poe_latest_result
    if jpeg is None:
        abort(404)
    return Response(jpeg, mimetype='image/jpeg',
                    headers={'Cache-Control': 'no-store'})


def _poe_pump_loop():
    """Frame-pump thread. Owns the M5Stack's single-client HTTP slot.

    Hammers /capture back-to-back (paced only by HTTP latency and a tiny
    floor sleep) and pushes:
      * the cropped+unmasked frame into _poe_latest_unmasked for the
        inference thread to pick up,
      * the masked JPEG into _poe_loop_raw_jpeg (training-data cache —
        deliberately masked so Capture Training Image matches the pixels
        YOLO actually sees),
      * the unmasked frame with the last inference's detection boxes
        re-drawn on top, encoded as _poe_loop_anno_jpeg (HMI stream).

    Detection accuracy is unaffected because YOLO still runs on the masked
    frame in the inference thread at POE_LOOP_INTERVAL_S cadence. The boxes
    overlaid here lag by up to one inference cycle.
    """
    global _poe_loop_raw_jpeg, _poe_loop_anno_jpeg, _poe_latest_unmasked
    logger.info("PoE frame-pump starting")
    # Give the inference thread + YOLO model load a head start.
    time.sleep(0.5)

    while True:
        cycle_start = time.time()
        try:
            now = time.time()
            if now < _poe_loop_pause_until:
                time.sleep(min(0.5, _poe_loop_pause_until - now))
                continue

            cfg = load_config()

            # USB camera is the source. Call read_frame() so OpenCV actually
            # pulls a fresh frame off the device — last_frame on its own is
            # only refreshed when somebody reads from CameraService, and
            # nobody else does in this PoE-page-only setup.
            frame = camera_service.read_frame() if camera_service is not None else None
            if frame is None:
                time.sleep(0.5)
                continue

            # Rotate at the source so YOLO sees the same orientation the
            # deployed cube_detector.pt was trained on (480x640 portrait —
            # see cube-training/cube_images/). Live-tunable via
            # poe_camera.rotation_deg/hflip/vflip so a camera swap only
            # needs a config change, not a redeploy. Training-image cache
            # and the annotated view downstream both inherit this frame.
            _poe_cam_cfg = cfg.get('poe_camera', {})
            _rotation_deg = _poe_cam_cfg.get('rotation_deg', 270)
            _rotate_flag = {
                90: cv2.ROTATE_90_CLOCKWISE,
                180: cv2.ROTATE_180,
                270: cv2.ROTATE_90_COUNTERCLOCKWISE,
            }.get(_rotation_deg)
            if _rotate_flag is not None:
                frame = cv2.rotate(frame, _rotate_flag)
            if _poe_cam_cfg.get('hflip'):
                frame = cv2.flip(frame, 1)
            if _poe_cam_cfg.get('vflip'):
                frame = cv2.flip(frame, 0)

            frame = poe_vision_service.apply_crop(frame, cfg.get('poe_camera', {}).get('crop'))
            frame_unmasked = frame.copy()

            # Hand the unmasked frame to the inference thread.
            with _poe_frame_lock:
                _poe_latest_unmasked = frame_unmasked
                cached_detections = list(_poe_latest_detections)

            # Raw cache (UNMASKED) for Capture Training Image — training data
            # should be the full scene the camera sees, not what YOLO sees
            # after the masking step. The mask still gets applied inside the
            # inference loop, so production detection is unchanged.
            ok_raw, raw_buf = cv2.imencode('.jpg', frame_unmasked, [cv2.IMWRITE_JPEG_QUALITY, 88])
            if ok_raw:
                with _poe_loop_lock:
                    _poe_loop_raw_jpeg = bytes(raw_buf)

            # Annotated cache (unmasked + most-recent detection boxes) for HMI stream.
            annotated = poe_vision_service.draw_detections(frame_unmasked, cached_detections)

            # "REJECT" overlay: mirrors _defect_bit_active, i.e. the exact
            # value _defect_watcher_loop is currently writing to
            # DB124.DBX0.4. Used to be a raw instantaneous check (sensor
            # present + zero cached detections), which fired on every
            # single noisy YOLO frame even when reject_confirm_cycles
            # correctly filtered it out and never wrote the bit — the
            # operator saw a scary banner for a reject that never
            # happened. Reading the watcher's own state instead means the
            # banner only shows when a reject is genuinely in progress.
            if _defect_bit_active:
                ah, aw = annotated.shape[:2]
                text = 'REJECT'
                # Pick the largest font scale that fits inside 80% of width.
                scale = 4.0
                thickness = 8
                (tw, th), _ = cv2.getTextSize(text, cv2.FONT_HERSHEY_DUPLEX, scale, thickness)
                while tw > aw * 0.8 and scale > 1.0:
                    scale -= 0.2
                    (tw, th), _ = cv2.getTextSize(text, cv2.FONT_HERSHEY_DUPLEX, scale, thickness)
                # Centred banner with a semi-transparent black backing so
                # the text is legible over any cube colour. Done with a
                # weighted blend on a single rectangle region.
                pad = max(12, int(scale * 8))
                cx, cy = aw // 2, ah // 2
                rx1, ry1 = cx - tw // 2 - pad, cy - th // 2 - pad
                rx2, ry2 = cx + tw // 2 + pad, cy + th // 2 + pad
                overlay = annotated.copy()
                cv2.rectangle(overlay, (rx1, ry1), (rx2, ry2), (0, 0, 0), -1)
                cv2.addWeighted(overlay, 0.55, annotated, 0.45, 0, annotated)
                cv2.putText(
                    annotated, text,
                    (cx - tw // 2, cy + th // 2),
                    cv2.FONT_HERSHEY_DUPLEX, scale, (0, 0, 220), thickness, cv2.LINE_AA,
                )

            ok_anno, anno_buf = cv2.imencode('.jpg', annotated, [cv2.IMWRITE_JPEG_QUALITY, 88])
            if ok_anno:
                with _poe_loop_lock:
                    _poe_loop_anno_jpeg = bytes(anno_buf)

        except Exception as e:
            logger.warning(f"PoE pump iteration failed: {e}")

        # Floor sleep so we never busy-loop when the camera responds
        # instantly. M5Stack /capture latency typically gates this naturally.
        elapsed = time.time() - cycle_start
        time.sleep(max(0.05, 0.15 - elapsed))


def _poe_detection_loop():
    """YOLO inference thread. Reads the latest unmasked frame from the
    pump's shared state, masks + runs YOLO at POE_LOOP_INTERVAL_S cadence,
    and writes detections back for the pump to overlay on each new frame.

    Also owns: PLC DB124 cube-detected bits + debounce, JSON result cache.
    Does NOT touch the camera directly — only the pump fetches from /capture
    — so the M5Stack's single-client HTTP slot only ever has one consumer.
    """
    global _poe_loop_result, _poe_latest_detections
    logger.info("PoE inference loop starting (interval=%.1fs)", POE_LOOP_INTERVAL_S)
    # Give the model load thread a head start.
    time.sleep(2.0)

    while True:
        loop_started = time.time()
        try:
            cfg  = load_config()
            conf = float(cfg.get('poe_camera', {}).get('conf', 0.30))

            with _poe_frame_lock:
                unmasked = _poe_latest_unmasked
                if unmasked is not None:
                    unmasked = unmasked.copy()

            if unmasked is None:
                # Pump hasn't produced a frame yet — surface a hint and back off.
                with _poe_loop_lock:
                    _poe_loop_result = {
                        'ok': False, 'error': 'camera_unreachable',
                        'detections': [], 'timestamp': time.time(),
                    }
                time.sleep(0.5)
                continue

            mask_cfg = cfg.get('poe_camera', {}).get('mask')
            masked = poe_vision_service.apply_mask(unmasked, mask_cfg)
            keep_box = poe_vision_service.keep_box_from_mask(masked.shape, mask_cfg)

            if not poe_vision_service.is_ready():
                if not poe_vision_service.load_model():
                    with _poe_loop_lock:
                        _poe_loop_result = {
                            'ok': False, 'error': 'model_not_loaded',
                            'detections': [], 'timestamp': time.time(),
                        }
                    time.sleep(POE_LOOP_INTERVAL_S)
                    continue

            class_conf = cfg.get('poe_camera', {}).get('class_conf') or None
            result    = poe_vision_service.detect_cubes(
                masked, conf=conf, keep_box=keep_box, class_conf=class_conf,
            )
            # Drop the inline annotated frame — the pump owns the cache.
            result.pop('annotated', None)

            # Cap to N highest-confidence detections per frame. The
            # glass conveyor surface causes mirror reflections that
            # YOLO sees as a second (lower-confidence) cube below the
            # real one. Sorting by YOLO confidence and keeping only the
            # top N drops the reflection cleanly without any geometric
            # heuristic. Default = 1; raise via config if you actually
            # want multi-cube tracking in frame.
            max_dets = int(cfg.get('poe_camera', {}).get('max_detections', 1))
            if max_dets > 0:
                dets = result.get('detections', [])
                if len(dets) > max_dets:
                    dets.sort(key=lambda d: float(d.get('confidence', 0)), reverse=True)
                    dets[:] = dets[:max_dets]
                    result['detections'] = dets
                    # Refresh dominant + count to match the trimmed list.
                    result['count'] = len(dets)
                    result['dominant'] = dets[0]['class'] if dets else None

            # Anomaly-detection stage: for each YOLO detection, crop the
            # bbox out of the UNMASKED frame and compare against the
            # per-class purity envelope. Below threshold = defective.
            #
            # Refresh the detector's thresholds from config every cycle
            # so the frontend purity sliders take effect live without a
            # service restart. The dict is tiny so this is essentially
            # free, and idempotent if nothing changed.
            detector = defect_detector.get_singleton()
            if detector.enabled:
                _live_thr = (
                    cfg.get('poe_camera', {})
                       .get('defect_detection', {})
                       .get('thresholds') or {}
                )
                detector.thresholds = {
                    k: float(v) for k, v in _live_thr.items() if v is not None
                }

            # Hue sanity-check filter. YOLO was only trained on yellow /
            # purple / metal cubes — any other colour (red, green) ends
            # up classified as the nearest hue neighbour. Drop any
            # detection whose actual cube colour disagrees with the YOLO
            # label by comparing the bbox-centre patch against the
            # class's HSV envelope. <MIN_CLASS_MATCH = wrong class.
            MIN_CLASS_MATCH = float(
                cfg.get('poe_camera', {}).get('min_class_match', 0.10)
            )
            if detector.enabled and MIN_CLASS_MATCH > 0.0:
                kept = []
                for det in result.get('detections', []):
                    envelope = detector.envelopes.get(det.get('class'))
                    if envelope is None:
                        kept.append(det)
                        continue
                    cx = int(det.get('x', 0)); cy = int(det.get('y', 0))
                    cw = int(det.get('width', 0)); ch = int(det.get('height', 0))
                    if cw <= 0 or ch <= 0:
                        kept.append(det)
                        continue
                    crop = unmasked[max(0, cy):cy + ch, max(0, cx):cx + cw]
                    match = defect_detector.class_match_fraction(crop, envelope)
                    det['class_match'] = round(match, 3)
                    if match >= MIN_CLASS_MATCH:
                        kept.append(det)
                # Refresh dominant / count to match the surviving list.
                if len(kept) != len(result.get('detections', [])):
                    result['detections'] = kept
                    result['count'] = len(kept)
                    result['dominant'] = kept[0]['class'] if kept else None
            any_defective = False
            # Track if any class was seen this cycle so we can clear
            # stale buffers when a cube leaves the frame.
            _seen_classes = set()
            # Live flag — operator can flip via the page toggle. When
            # OFF we skip the (expensive-ish) histogram check entirely
            # and tag every detection as not-defective. Reject decisions
            # then rest purely on the YOLO classification + hue-mismatch
            # filter: a cube that doesn't pass yellow/purple/metal at
            # all becomes a "no detection" event, which the defect
            # watcher already converts to a DB124.DBX0.4 pulse via the
            # "sensor sees something but YOLO recognises nothing" path.
            _defect_enabled = bool(
                cfg.get('poe_camera', {})
                   .get('defect_detection', {})
                   .get('enabled', False)
            )
            for det in result.get('detections', []):
                x = int(det.get('x', 0))
                y = int(det.get('y', 0))
                w = int(det.get('width', 0))
                h = int(det.get('height', 0))
                if w <= 0 or h <= 0:
                    det['defect_pct'] = 0.0
                    det['is_defective'] = False
                    continue
                if not _defect_enabled:
                    det['defect_pct'] = 0.0
                    det['defect_pct_raw'] = 0.0
                    det['is_defective'] = False
                    det['defect_debug'] = {'reason': 'defect_detection_disabled'}
                    continue
                crop = unmasked[max(0, y):y + h, max(0, x):x + w]
                defective_raw, pct, debug = detector.check(crop, det.get('class', ''))

                # Rolling-mean smoothing over the last N frames. Defect
                # detection has natural frame-to-frame flutter (convex
                # hull edges, lighting shimmer, sensor noise) — a clean
                # purple cube can read 8 % one frame and 30 % the next.
                # Smoothing turns that into a steady ~18 % display and
                # prevents the DB124 defect pulse from latching on
                # transient single-frame spikes. The threshold check
                # below uses the smoothed value.
                cls = det.get('class', '')
                _seen_classes.add(cls)
                hist = _defect_pct_history.setdefault(cls, [])
                hist.append(float(pct))
                if len(hist) > DEFECT_SMOOTH_WINDOW:
                    del hist[0:len(hist) - DEFECT_SMOOTH_WINDOW]
                smoothed = sum(hist) / len(hist)

                # Apply the per-class threshold against the smoothed
                # value, not the raw — that's where the pulse logic
                # downstream reads from.
                thr = detector.thresholds.get(cls)
                if thr is None:
                    thr = max(1.5, 2.0 * detector.training_max_defect.get(cls, 1.0))
                defective = bool(smoothed > thr)

                det['defect_pct'] = round(smoothed, 2)
                det['defect_pct_raw'] = round(pct, 2)
                det['is_defective'] = defective
                det['defect_debug'] = debug
                if defective:
                    any_defective = True

            # Drop history for classes that left the frame so the next
            # arrival doesn't start with stale samples mixed in.
            for cls in list(_defect_pct_history.keys()):
                if cls not in _seen_classes:
                    _defect_pct_history.pop(cls, None)

            result['timestamp'] = time.time()

            # N-consecutive-cycles debounce — see _poe_dominant_streak.
            # Increment the streak for whatever class won this cycle (None
            # included); reset every other streak. Once a streak hits
            # POE_DEBOUNCE_CYCLES, that class becomes the latched
            # confirmed dominant and gets written to the PLC. Until then,
            # the PLC keeps whatever was last confirmed.
            global _poe_confirmed_dominant
            dominant = result.get('dominant')
            for key in list(_poe_dominant_streak.keys()):
                if key == dominant:
                    # Cap the streak so it doesn't grow unbounded.
                    _poe_dominant_streak[key] = min(
                        _poe_dominant_streak[key] + 1,
                        POE_DEBOUNCE_CYCLES + 5,
                    )
                else:
                    _poe_dominant_streak[key] = 0
            if _poe_dominant_streak[dominant] >= POE_DEBOUNCE_CYCLES:
                _poe_confirmed_dominant = dominant

            # Gate PLC writes on the photoelectric sensor at %I0.5. YOLO sees
            # a cube well before it reaches the sensor (the conveyor moves it
            # through frame), so writing bits the moment we see colour would
            # make the PLC act on a cube that isn't physically in pick
            # position yet. Only assert the colour bit when the sensor
            # confirms "there is something here". Falsy sensor / missing
            # snapshot -> send all-off so a broken read can't strand a
            # stale colour bit high.
            io_snap = get_plc_io_snapshot() or {}
            sensor_present = bool(io_snap.get('inputs', {}).get('I0.5', False))
            # Suppress the colour bits when ANY cube in frame is defective.
            # A defective cube is treated as a rejecto-be — the PLC should
            # see only `defect_detected` (DB124.DBX0.4) and route the cube
            # to quarantine, not into a colour-specific bin. Without this,
            # a yellow cube with a black tape on it would set both
            # yellow_cube_detected (0.6) AND defect_detected (0.4), and a
            # downstream PLC routine that latches the colour first would
            # bin it as a clean yellow.
            #
            # Also require this cycle's raw `dominant` to match the
            # latched `_poe_confirmed_dominant`. On a conveyor where
            # cubes are touching with no empty-frame gap between them,
            # `_poe_confirmed_dominant` can still hold the PREVIOUS
            # cube's class while a new cube is mid-way through its own
            # debounce streak — without this check, that stale value
            # would get asserted the instant the sensor sees the new
            # (different-coloured) cube. Any cycle where the live read
            # disagrees with the latched value sends all-off instead of
            # trusting a possibly-stale answer.
            plc_asserting = bool(
                sensor_present and not any_defective and dominant == _poe_confirmed_dominant
            )
            if plc_asserting:
                queue_cube_detection_bits(
                    yellow=(_poe_confirmed_dominant == 'yellow_cube'),
                    purple=(_poe_confirmed_dominant == 'purple_cube'),
                    metal =(_poe_confirmed_dominant == 'metal_cube'),
                )
            else:
                queue_cube_detection_bits(yellow=False, purple=False, metal=False)

            # Tag each detection with whether IT is the class actually being
            # asserted to the PLC right now, plus its debounce progress —
            # the on-stream overlay reads these so the operator sees the
            # same "confirming..." vs "SENDING TO PLC" state that the write
            # gate above is acting on, instead of raw per-frame YOLO output
            # that can look confident a cycle or two before it's trustworthy.
            for det in result.get('detections', []):
                det_class = det.get('class')
                det['plc_confirmed'] = bool(plc_asserting and det_class == _poe_confirmed_dominant)
                det['confirm_streak'] = min(
                    _poe_dominant_streak.get(det_class, 0), POE_DEBOUNCE_CYCLES,
                )
                det['confirm_needed'] = POE_DEBOUNCE_CYCLES

            # Publish the annotated detection list so the pump can overlay it.
            with _poe_frame_lock:
                _poe_latest_detections = list(result.get('detections', []))

            # Defect fires when EITHER:
            #   (a) the sensor sees something but YOLO recognises no known
            #       cube class (foreign object), OR
            #   (b) YOLO did recognise a cube but the histogram-based
            #       anomaly stage flagged it as contaminated (tape, sticker,
            #       marker, etc).
            # The actual PLC write happens in _defect_watcher_loop at
            # ~300 ms cadence. This loop just sets defect_detected on the
            # cached JSON so the watcher and the HMI both see the same
            # answer. any_defective from the loop above survives in
            # _poe_loop_result so the watcher can re-read it.
            defect_detected = bool(sensor_present and (dominant is None or any_defective))

            # Surface the debounce state in the JSON so the HMI can show
            # "pending confirmation" hints instead of looking frozen.
            result['confirmed_dominant'] = _poe_confirmed_dominant
            result['streak'] = _poe_dominant_streak.get(dominant, 0)
            result['debounce_cycles'] = POE_DEBOUNCE_CYCLES
            result['sensor_present'] = sensor_present
            result['plc_bits_gated'] = not sensor_present
            result['defect_detected'] = defect_detected
            with _poe_loop_lock:
                _poe_loop_result = result

        except Exception as e:
            logger.warning(f"PoE detection loop iteration failed: {e}")

        elapsed = time.time() - loop_started
        time.sleep(max(0.05, POE_LOOP_INTERVAL_S - elapsed))


# Tighter tick than before — 100 ms gives sharper rising edges for the
# pulse below without burning meaningful CPU (the read is cached).
DEFECT_WATCHER_INTERVAL_S = 0.1
# Each defective cube fires one HIGH pulse this long. Must be comfortably
# longer than the slowest observed PLC-worker cycle so the True write and
# the False write land in DIFFERENT worker cycles — otherwise the PLC's
# scan could see both back-to-back and miss the rising edge entirely.
# PLC worker has been running 300-550 ms cycles on real hardware (write
# queue saturation); 800 ms gives enough headroom even with occasional
# outliers.
DEFECT_PULSE_DURATION_S = 0.80
# If the defective condition stays True continuously beyond this, assume
# a new cube has flowed in behind the first one (fast conveyor where the
# I0.5 sensor never drops between cubes) and re-pulse. Without this, two
# back-to-back defectives would produce only one rising edge. Must be >
# pulse + an off margin so the PLC has time to see the LOW between two
# back-to-back pulses.
DEFECT_HOLD_REPULSE_S = 1.80
# How many CONSECUTIVE watcher ticks the "should reject" condition must
# hold before we actually fire a pulse. At 100 ms/tick, 10 = 1.0 s of
# confirmation. Kills the false-positive that happens when YOLO drops
# below the confidence threshold for a single frame while a valid cube
# is passing (dominant briefly becomes None -> would otherwise reject a
# clean cube). Live-tunable via `poe_camera.reject_confirm_cycles`.
REJECT_CONFIRM_CYCLES_DEFAULT = 10

_defect_watcher_thread = None

def _defect_watcher_loop():
    """Edge-pulse driver for DB124.defect_detected.

    Old behaviour was level-tracking: bit HIGH while a defective cube
    was in view, LOW otherwise. That breaks for fast conveyors where
    two defectives flow past back-to-back without a clean LOW between
    them — the PLC sees one continuous HIGH and counts one reject
    instead of two.

    New behaviour is a state machine that emits a clean ~300 ms HIGH
    pulse per defective-cube event:

      IDLE     defective rising edge -> fire pulse, state=PULSING
      PULSING  hold HIGH until pulse_until, then state=HELD
      HELD     hold LOW until either:
                 (a) defective condition clears -> state=IDLE
                 (b) DEFECT_HOLD_REPULSE_S elapsed -> fire next pulse

    Branch (b) handles the "sensor never drops" scenario — after 1.5 s
    of continuous defect, we assume the next cube has arrived and
    re-pulse so the PLC reject counter increments per physical cube.

    Sources read each tick:
      * I0.5 from the PLC IO snapshot (cached, <1 ms read)
      * latest `dominant` + per-detection is_defective from the YOLO
        cache. None of these reads block.
    """
    logger.info(
        "Defect watcher starting (interval=%.2fs, pulse=%.2fs, repulse=%.2fs, "
        "reject_confirm=%d ticks default)",
        DEFECT_WATCHER_INTERVAL_S, DEFECT_PULSE_DURATION_S, DEFECT_HOLD_REPULSE_S,
        REJECT_CONFIRM_CYCLES_DEFAULT,
    )
    global _defect_bit_active
    state = 'IDLE'
    pulse_until = 0.0
    held_since = 0.0
    reject_streak = 0
    while True:
        try:
            now = time.time()
            io_snap = get_plc_io_snapshot() or {}
            sensor_present = bool(io_snap.get('inputs', {}).get('I0.5', False))
            with _poe_loop_lock:
                snap = _poe_loop_result or {}
                dominant = snap.get('dominant')
                any_defective = bool(
                    any(d.get('is_defective') for d in snap.get('detections', []))
                )
            # Same logical "this cube should be rejected" rule as before.
            defective_now = bool(
                sensor_present and (dominant is None or any_defective)
            )

            # Rising-edge debounce. Only escalate to PULSING once the
            # condition has held for `reject_confirm_cycles` in a row —
            # kills single-cycle YOLO drops that would otherwise reject
            # perfectly-valid cubes. Reset the streak the moment the
            # condition clears so the counter always reflects a
            # contiguous run.
            _live_cfg = load_config().get('poe_camera', {}) or {}
            try:
                reject_confirm_cycles = int(_live_cfg.get(
                    'reject_confirm_cycles', REJECT_CONFIRM_CYCLES_DEFAULT,
                ))
            except (TypeError, ValueError):
                reject_confirm_cycles = REJECT_CONFIRM_CYCLES_DEFAULT
            reject_confirm_cycles = max(1, reject_confirm_cycles)
            if defective_now:
                reject_streak += 1
            else:
                reject_streak = 0

            if state == 'IDLE':
                if defective_now and reject_streak >= reject_confirm_cycles:
                    pulse_until = now + DEFECT_PULSE_DURATION_S
                    state = 'PULSING'
                    _defect_bit_active = True
                    queue_defect_detected(True)
                else:
                    _defect_bit_active = False
                    queue_defect_detected(False)
            elif state == 'PULSING':
                if now >= pulse_until:
                    held_since = now
                    state = 'HELD'
                    _defect_bit_active = False
                    queue_defect_detected(False)
                else:
                    _defect_bit_active = True
                    queue_defect_detected(True)
            elif state == 'HELD':
                if not defective_now:
                    state = 'IDLE'
                    _defect_bit_active = False
                    queue_defect_detected(False)
                elif now - held_since >= DEFECT_HOLD_REPULSE_S:
                    pulse_until = now + DEFECT_PULSE_DURATION_S
                    state = 'PULSING'
                    _defect_bit_active = True
                    queue_defect_detected(True)
                else:
                    _defect_bit_active = False
                    queue_defect_detected(False)
        except Exception as e:
            logger.warning(f"defect watcher iteration failed: {e}")
        time.sleep(DEFECT_WATCHER_INTERVAL_S)


def start_poe_detection_loop():
    """Spawn the PoE frame-pump, YOLO inference, and defect-watcher
    daemon threads (idempotent).

    Three threads:
      * pump   — fetches /capture as fast as possible, refreshes the raw +
                 annotated JPEG caches at camera HTTP cadence (~3-5 Hz).
      * infer  — runs YOLO on the latest pumped frame every
                 POE_LOOP_INTERVAL_S and publishes detections back to the pump.
      * defect — polls sensor + cached YOLO result every
                 DEFECT_WATCHER_INTERVAL_S and writes DB124.defect_detected.
    """
    global _poe_loop_thread, _poe_pump_thread, _defect_watcher_thread
    if _poe_pump_thread is None or not _poe_pump_thread.is_alive():
        _poe_pump_thread = threading.Thread(target=_poe_pump_loop, daemon=True, name='poe-pump-loop')
        _poe_pump_thread.start()
    if _poe_loop_thread is None or not _poe_loop_thread.is_alive():
        _poe_loop_thread = threading.Thread(target=_poe_detection_loop, daemon=True, name='poe-detect-loop')
        _poe_loop_thread.start()
    if _defect_watcher_thread is None or not _defect_watcher_thread.is_alive():
        _defect_watcher_thread = threading.Thread(target=_defect_watcher_loop, daemon=True, name='defect-watcher')
        _defect_watcher_thread.start()


@app.route('/api/vision/latest-cycle', methods=['GET'])
def get_latest_vision_cycle():
    """Return latest PLC-triggered cycle summary for UI/debug."""
    global latest_plc_cycle_result, vision_handshake_processing
    try:
        payload = dict(latest_plc_cycle_result)
        payload['running'] = bool(vision_handshake_processing or payload.get('running'))
        return jsonify({
            'success': True,
            'cycle': payload
        })
    except Exception as e:
        logger.error(f"Error serving latest vision cycle: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/api/plc/io/read', methods=['GET'])
def read_plc_io():
    """Return the latest raw I/O snapshot from the PLC worker.

    %I0.0..I1.5 (digital inputs), %Q0.0..Q1.1 (digital outputs), and the two
    analog inputs IW64 / IW66. Driven by plc_worker._refresh_raw_io which
    reads the PE / PA areas via snap7 read_area() on a half-second cadence.
    The response includes a tag-name map so the HMI can show 'EStop Channel 1'
    next to the raw '%I0.0' address.
    """
    snap = get_plc_io_snapshot()
    if snap is None:
        return jsonify({'success': False, 'error': 'PLC worker not initialised'}), 503
    return jsonify({'success': True, **snap})


@app.route('/api/plc/sequence-flags', methods=['GET'])
def read_plc_sequence_flags():
    """DB128 Sequence_Flags: the cube results the PLC sequence shares (camera colour,
    steel/aluminium, skip_camera, cube_dropped). 'available' is False until the PLC
    has the DB (added 2026-12-01); read-only."""
    from plc_integration import get_sequence_flags
    snap = get_sequence_flags()
    if snap is None:
        return jsonify({'success': False, 'error': 'PLC worker not initialised'}), 503
    return jsonify({'success': True, **snap})


@app.route('/api/plc/db124/read', methods=['GET'])
@app.route('/api/plc/camera/read', methods=['GET'])
def read_camera_db_tags():
    """Read current vision tags from the configured camera PLC DB."""
    # Always return immediately - no exceptions that could cause timeouts
    default_tags = {
        'start': False,
        'connected': False,
        'busy': False,
        'completed': False,
        'defect_detected': False,
        'reject_command_from_plc': False,
        'yellow_cube_detected': False,
        'purple_cube_detected': False,
        'metal_cube_detected': False
    }

    if plc_client is None:
        return jsonify({
            'success': False,
            'error': 'PLC client not initialized',
            'db_number': 124,
            'tags': default_tags,
            'plc_connected': False
        }), 503

    try:
        # Get config
        config = load_config()
        camera_db_config = get_camera_db_config(config)
        db_number = camera_db_config.get('db_number', 124)

        # Try to read tags (returns immediately with cached values if lock busy)
        start_byte, start_bit = get_start_bit_config()
        connected_byte, connected_bit = get_connected_bit_config()
        tags = plc_client.read_vision_tags(
            db_number,
            start_byte=start_byte,
            start_bit=start_bit,
            connected_byte=connected_byte,
            connected_bit=connected_bit
        )

        # Always return success - even if we got cached values
        return jsonify({
            'success': True,
            'db_number': db_number,
            'tags': tags,
            'plc_connected': plc_client.is_connected()
        })
    except Exception as e:
        logger.error(f"Error reading camera DB tags: {e}")
        # Return default tags on error - never timeout
        return jsonify({
            'success': False,
            'error': str(e),
            'db_number': 124,
            'tags': default_tags,
            'plc_connected': False
        }), 500


@app.route('/api/plc/main/read', methods=['GET'])
@app.route('/api/plc/db123/read', methods=['GET'])
def read_main_db_tags():
    """Return the cached DB123 main PLC variables."""
    default_tags = {
        'hmi_start': False,
        'hmi_stop': False,
        'hmi_reset': False,
        'material_type': 0,
        'quarantined_count': 0,
        'defect_count': 0,
        'aluminum_count': 0,
        'steel_count': 0,
        'yellow_count': 0,
        'white_count': 0,
        'gantry_home': False,
        'gantry_busy': False,
        'gantry_move_done': False,
        'gantry_pick_up': False,
        'gantry_place_down': False,
        'gantry_home_command': False,
        'gantry_power_ok': False,
        'gantry_current_position': 0.0,
        'gantry_target_position': 0.0,
        'gantry_velocity': 0.0,
        'gantry_position1': 0.0,
        'gantry_position2': 0.0,
        'gantry_home_error': False,
        'gantry_home_error_fix': False,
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
        'pallet_row1': [False, False, False],
        'pallet_row2': [False, False, False],
        'pallet_row3': [False, False, False],
        'pallet_row4': [False, False, False],
        'pallet_full': False,
        'conveyor1_override': False,
        'conveyor2_override': False,
        'linear_override': False,
        'confirm_reset': False,
        'robot_enable': False,
    }

    try:
        cache = get_plc_cache() or {}
        config = load_config()
        main_db_config = config.get('plc', {}).get('db123', {})
        db_number = int(main_db_config.get('db_number', 123))

        tags = {
            'hmi_start': bool(cache.get('hmi_start', False)),
            'hmi_stop': bool(cache.get('hmi_stop', False)),
            'hmi_reset': bool(cache.get('hmi_reset', False)),
            'material_type': int(cache.get('material_type', 0)),
            'quarantined_count': int(cache.get('quarantined_count', 0)),
            'defect_count': int(cache.get('defect_count', 0)),
            'aluminum_count': int(cache.get('aluminum_count', 0)),
            'steel_count': int(cache.get('steel_count', 0)),
            'yellow_count': int(cache.get('yellow_count', 0)),
            'white_count': int(cache.get('white_count', 0)),
            'gantry_home': bool(cache.get('gantry_home', False)),
            'gantry_busy': bool(cache.get('gantry_busy', False)),
            'gantry_move_done': bool(cache.get('gantry_move_done', False)),
            'gantry_pick_up': bool(cache.get('gantry_pick_up', False)),
            'gantry_place_down': bool(cache.get('gantry_place_down', False)),
            'gantry_home_command': bool(cache.get('gantry_home_command', False)),
            'gantry_power_ok': bool(cache.get('gantry_power_ok', False)),
            'gantry_current_position': float(cache.get('gantry_current_position', 0.0)),
            'gantry_target_position': float(cache.get('gantry_target_position', 0.0)),
            'gantry_velocity': float(cache.get('gantry_velocity', 0.0)),
            'gantry_position1': float(cache.get('gantry_position1', 0.0)),
            'gantry_position2': float(cache.get('gantry_position2', 0.0)),
            'gantry_home_error': bool(cache.get('gantry_home_error', False)),
            'gantry_home_error_fix': bool(cache.get('gantry_home_error_fix', False)),
            'system_state': int(cache.get('system_state', 0)),
            'system_enable': bool(cache.get('system_enable', False)),
            'system_safety_ok': bool(cache.get('system_safety_ok', False)),
            'system_no_faults': bool(cache.get('system_no_faults', False)),
            'system_active_fault': bool(cache.get('system_active_fault', False)),
            'system_startup_completed': bool(cache.get('system_startup_completed', False)),
            'quarantine_check': bool(cache.get('quarantine_check', False)),
            'cube_in_quarantine': bool(cache.get('cube_in_quarantine', False)),
            'inspection_result': int(cache.get('inspection_result', 0)),
            'inspection_done': bool(cache.get('inspection_done', False)),
            'pickup_location_x': int(cache.get('pickup_location_x', 0)),
            'pickup_location_y': int(cache.get('pickup_location_y', 0)),
            'pickup_location_z': int(cache.get('pickup_location_z', 0)),
            'quarantine_location_x': int(cache.get('quarantine_location_x', 0)),
            'quarantine_location_y': int(cache.get('quarantine_location_y', 0)),
            'quarantine_location_z': int(cache.get('quarantine_location_z', 0)),
            'pallet_home_x': int(cache.get('pallet_home_x', 0)),
            'pallet_home_y': int(cache.get('pallet_home_y', 0)),
            'pallet_home_z': int(cache.get('pallet_home_z', 0)),
            'pallet_row1': list(cache.get('pallet_row1', [False, False, False])),
            'pallet_row2': list(cache.get('pallet_row2', [False, False, False])),
            'pallet_row3': list(cache.get('pallet_row3', [False, False, False])),
            'pallet_row4': list(cache.get('pallet_row4', [False, False, False])),
            'pallet_full': bool(cache.get('pallet_full', False)),
            'conveyor1_override': bool(cache.get('conveyor1_override', False)),
            'conveyor2_override': bool(cache.get('conveyor2_override', False)),
            'linear_override': bool(cache.get('linear_override', False)),
            'confirm_reset': bool(cache.get('confirm_reset', False)),
            'robot_enable': bool(cache.get('robot_enable', False)),
        }

        return jsonify({
            'success': True,
            'db_number': db_number,
            'tags': tags,
            'plc_connected': bool(cache.get('connected', False)),
            'last_update': cache.get('last_update', 0.0),
            'mapping': main_db_config.get('tags', {})
        })
    except Exception as e:
        logger.error(f"Error reading main DB tags: {e}")
        return jsonify({
            'success': False,
            'error': str(e),
            'db_number': 123,
            'tags': default_tags,
            'plc_connected': False,
            'last_update': 0.0,
            'mapping': {}
        }), 500


@app.route('/api/plc/db123/write-bit', methods=['POST'])
def write_main_db_bit_endpoint():
    """
    Write a single DB123 command bit — HMI start/stop/reset, fault reset
    (confirm_reset), or a conveyor/linear override. Body: {"tag": str, "value": bool}.
    Restricted server-side to plc_integration.MAIN_DB_WRITABLE_BITS; every
    other DB123 field is PLC-owned or Pi-owned telemetry and not writable here.
    """
    try:
        data = request.json or {}
        tag = data.get('tag')
        value = bool(data.get('value', False))
        if not tag:
            return jsonify({'success': False, 'error': 'Missing tag'}), 400
        ok = write_main_db_bit(tag, value)
        if not ok:
            return jsonify({'success': False, 'error': f'Tag not writable: {tag}'}), 400
        return jsonify({'success': True, 'tag': tag, 'value': value})
    except Exception as e:
        logger.error(f"DB123 bit write error: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/plc/db125/read', methods=['GET'])
@app.route('/api/plc/robot/read', methods=['GET'])
def read_robot_db_tags():
    """Return the cached DB125 robot PLC variables."""
    default_tags = {
        'connected': False,
        'busy': False,
        'move_complete': False,
        'at_home': False,
        'at_pickup_position': False,
        'at_pallet_position': False,
        'at_quarantine_position': False,
        'gripper_active': False,
        'cycle_complete': False,
        'invalid_target': False,
        'x_position': 0,
        'y_position': 0,
        'z_position': 0,
        'execute_move': False,
        'home_command': False,
        'pickup_command': False,
        'pallet_command': False,
        'quarantine_command': False,
        'end_effector_command': False,
        'speed': 0,
        'target_x': 0,
        'target_y': 0,
        'target_z': 0,
        'any_moving': False,
        'any_overload': False,
        'any_undervoltage': False,
        'any_overtemp': False,
        'max_temperature': 0.0,
        'min_voltage': 0.0,
        'max_load_pct': 0.0,
    }

    try:
        cache = get_plc_cache() or {}
        config = load_config()
        robot_db_config = get_robot_db_config(config)
        db_number = int(robot_db_config.get('db_number', 125))

        tags = {
            'connected': bool(cache.get('db125_connected', False)),
            'busy': bool(cache.get('db125_busy', False)),
            'move_complete': bool(cache.get('db125_move_complete', False)),
            'at_home': bool(cache.get('db125_at_home', False)),
            'at_pickup_position': bool(cache.get('db125_at_pickup_position', False)),
            'at_pallet_position': bool(cache.get('db125_at_pallet_position', False)),
            'at_quarantine_position': bool(cache.get('db125_at_quarantine_position', False)),
            'gripper_active': bool(cache.get('db125_gripper_active', False)),
            'cycle_complete': bool(cache.get('db125_cycle_complete', False)),
            'invalid_target': bool(cache.get('db125_invalid_target', False)),
            'x_position': int(cache.get('db125_x_position', 0)),
            'y_position': int(cache.get('db125_y_position', 0)),
            'z_position': int(cache.get('db125_z_position', 0)),
            'execute_move': bool(cache.get('db125_execute_move', False)),
            'home_command': bool(cache.get('db125_home_command', False)),
            'pickup_command': bool(cache.get('db125_pickup_command', False)),
            'pallet_command': bool(cache.get('db125_pallet_command', False)),
            'quarantine_command': bool(cache.get('db125_quarantine_command', False)),
            'end_effector_command': bool(cache.get('db125_end_effector_command', False)),
            'speed': int(cache.get('db125_speed', 0)),
            'target_x': int(cache.get('db125_target_x', 0)),
            'target_y': int(cache.get('db125_target_y', 0)),
            'target_z': int(cache.get('db125_target_z', 0)),
            'any_moving': bool(cache.get('db125_any_moving', False)),
            'any_overload': bool(cache.get('db125_any_overload', False)),
            'any_undervoltage': bool(cache.get('db125_any_undervoltage', False)),
            'any_overtemp': bool(cache.get('db125_any_overtemp', False)),
            'max_temperature': float(cache.get('db125_max_temperature', 0.0)),
            'min_voltage': float(cache.get('db125_min_voltage', 0.0)),
            'max_load_pct': float(cache.get('db125_max_load_pct', 0.0)),
        }

        return jsonify({
            'success': True,
            'db_number': db_number,
            'tags': tags,
            'plc_connected': bool(cache.get('connected', False)),
            'last_update': cache.get('last_update', 0.0),
            'mapping': robot_db_config.get('tags', {})
        })
    except Exception as e:
        logger.error(f"Error reading robot DB tags: {e}")
        return jsonify({
            'success': False,
            'error': str(e),
            'db_number': 125,
            'tags': default_tags,
            'plc_connected': False,
            'mapping': {}
        }), 500

@app.route('/api/robot-arm/fault-config', methods=['GET'])
def get_fault_config():
    """Return current servo fault thresholds."""
    cfg = load_config().get('robot_arm_faults', {})
    return jsonify({
        'success': True,
        'temp_max_c':    float(cfg.get('temp_max_c',    60)),
        'voltage_min_v': float(cfg.get('voltage_min_v', 7.0)),
        'load_max_pct':  float(cfg.get('load_max_pct',  80)),
    })


@app.route('/api/robot-arm/fault-config', methods=['POST'])
def set_fault_config():
    """Update servo fault thresholds and persist to config.json."""
    data = request.get_json(silent=True) or {}
    try:
        config = load_config()
        faults = config.setdefault('robot_arm_faults', {})
        if 'temp_max_c'    in data: faults['temp_max_c']    = float(data['temp_max_c'])
        if 'voltage_min_v' in data: faults['voltage_min_v'] = float(data['voltage_min_v'])
        if 'load_max_pct'  in data: faults['load_max_pct']  = float(data['load_max_pct'])
        save_config(config)
        return jsonify({'success': True, 'config': faults})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/robot-arm/dimensions-config', methods=['GET'])
def get_robot_arm_dimensions_config():
    """Return persisted robot arm joint dimension and kinematics settings."""
    cfg = _robot_arm_dimensions_config()
    return jsonify({
        'success': True,
        'config': cfg,
        'connected': bool(robot_arm_bridge_state.get('connected')),
    })


@app.route('/api/robot-arm/dimensions-config', methods=['POST'])
def set_robot_arm_dimensions_config():
    """Persist robot arm dimensions and push them to the Pi service when connected."""
    data = request.get_json(silent=True) or {}
    cfg = data.get('config') if isinstance(data.get('config'), dict) else data

    try:
        joints = cfg.get('joints', [])
        if not isinstance(joints, list) or len(joints) < 1:
            return jsonify({'success': False, 'error': 'config.joints must contain at least one joint'}), 400

        config = load_config()
        config['robot_arm_dimensions'] = cfg
        save_config(config)

        bridge_response = None
        applied_to_bridge = False
        if robot_arm_bridge_state.get('connected'):
            with robot_arm_bridge_lock:
                try:
                    bridge_response = apply_saved_robot_arm_dimensions_to_bridge()
                    applied_to_bridge = True
                except Exception as bridge_err:
                    robot_arm_bridge_state['last_error'] = str(bridge_err)
                    bridge_response = {'type': 'error', 'message': str(bridge_err)}

        return jsonify({
            'success': True,
            'config': cfg,
            'applied_to_bridge': applied_to_bridge,
            'bridge_response': bridge_response
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/plc/positions/read', methods=['GET'])
def read_robot_positions():
    """Return the three robot arm named positions (pickup, quarantine, pallet home) from the DB123 cache."""
    cache = get_plc_cache() or {}
    plc_connected = bool(cache.get('connected', False))
    return jsonify({
        'success': True,
        'plc_connected': plc_connected,
        'positions': {
            'pickup': {
                'x': int(cache.get('pickup_location_x', 0)),
                'y': int(cache.get('pickup_location_y', 0)),
                'z': int(cache.get('pickup_location_z', 0)),
            },
            'quarantine': {
                'x': int(cache.get('quarantine_location_x', 0)),
                'y': int(cache.get('quarantine_location_y', 0)),
                'z': int(cache.get('quarantine_location_z', 0)),
            },
            'pallet': {
                'x': int(cache.get('pallet_home_x', 0)),
                'y': int(cache.get('pallet_home_y', 0)),
                'z': int(cache.get('pallet_home_z', 0)),
            },
        }
    })


@app.route('/api/plc/positions/write', methods=['POST'])
def write_robot_positions():
    """Write one or more named position fields to DB123 via the PLC write queue.

    Validates each complete XYZ set against IK before writing. If IK fails for a
    position group the entire group is rejected and the PLC values are not changed.
    """
    from snap7.util import set_int as snap7_set_int
    data = request.get_json(silent=True) or {}

    # Map: request key → DB123 tag name
    FIELD_MAP = {
        'pickup_x':      'pickup_location_x',
        'pickup_y':      'pickup_location_y',
        'pickup_z':      'pickup_location_z',
        'quarantine_x':  'quarantine_location_x',
        'quarantine_y':  'quarantine_location_y',
        'quarantine_z':  'quarantine_location_z',
        'pallet_x':      'pallet_home_x',
        'pallet_y':      'pallet_home_y',
        'pallet_z':      'pallet_home_z',
    }

    worker = getattr(plc_integration, 'plc_worker', None)
    if not worker:
        return jsonify({'success': False, 'error': 'PLC worker not available'}), 503

    # --- IK validation for complete position groups ---
    # Only validate a group when all 3 axes are present in the request.
    POSITION_GROUPS = {
        'pickup':     ('pickup_x',     'pickup_y',     'pickup_z'),
        'quarantine': ('quarantine_x', 'quarantine_y', 'quarantine_z'),
        'pallet':     ('pallet_x',     'pallet_y',     'pallet_z'),
    }
    rejected_groups = set()
    validation_errors = []

    bridge_available = False
    with robot_arm_bridge_lock:
        bridge_available = robot_arm_bridge_state.get('connected', False)

    if bridge_available:
        for group_name, (kx, ky, kz) in POSITION_GROUPS.items():
            if kx in data and ky in data and kz in data:
                try:
                    # Ben's bridge: kinematicsInverseKinematics -> kinematicsInverseResult,
                    # whose `result` is the joint-angle list, or null when unreachable.
                    check_payload = {
                        'command': 'kinematicsInverseKinematics',
                        'targetPose': {'x': float(data[kx]), 'y': float(data[ky]), 'z': float(data[kz])},
                        'initialAngles': _seed_joint_angles_from_last_status() or [0, -10, 20, 0, 30, 0],
                    }
                    with robot_arm_bridge_lock:
                        ik_resp = send_robot_arm_command(check_payload)
                    if ik_resp.get('type') != 'kinematicsInverseResult' or not ik_resp.get('result'):
                        rejected_groups.add(group_name)
                        validation_errors.append(
                            f'{group_name}: position unreachable '
                            f'(x={data[kx]}, y={data[ky]}, z={data[kz]})'
                        )
                except Exception as ik_err:
                    logger.warning(f"IK validation failed for {group_name}: {ik_err}")
                    # If bridge error, skip validation for this group (don't block the write)

    # Build the set of blocked request keys
    blocked_keys = set()
    for group_name, (kx, ky, kz) in POSITION_GROUPS.items():
        if group_name in rejected_groups:
            blocked_keys.update([kx, ky, kz])

    written = []
    errors = list(validation_errors)
    for req_key, tag_name in FIELD_MAP.items():
        if req_key not in data:
            continue
        if req_key in blocked_keys:
            continue  # skip — IK rejected this group
        try:
            value = int(data[req_key])
            tag = worker.main_db_tags.get(tag_name)
            if not tag:
                errors.append(f'{req_key}: tag not configured')
                continue
            buf = bytearray(2)
            snap7_set_int(buf, 0, value)
            worker.queue_write(worker.main_db_number, tag['byte'], buf, f'{tag_name}={value}')
            written.append(req_key)
        except Exception as e:
            errors.append(f'{req_key}: {e}')

    if rejected_groups and not written:
        return jsonify({'success': False, 'errors': errors, 'rejected': list(rejected_groups)}), 400
    return jsonify({'success': True, 'written': written, 'errors': errors, 'rejected': list(rejected_groups)})


@app.route('/api/plc/db40/start', methods=['GET'])
@app.route('/api/plc/camera/start', methods=['GET'])
def read_camera_start_bit():
    """Read vision start bit from the configured camera DB.

    LOCK-FREE: Returns cached value from plc_worker.
    Zero lock contention - instant response
    """
    try:
        legacy_cache = get_legacy_plc_cache()
        config = load_config()
        db_number = get_camera_db_number(config)
        start_byte, start_bit = get_start_bit_config()
        connected_byte, connected_bit = get_connected_bit_config()
        address = f"DB{db_number}.DBX{start_byte}.{start_bit}"
        cache_age = time.time() - legacy_cache['last_update'] if legacy_cache['last_update'] > 0 else 999

        return jsonify({
            'success': True,
            'start': bool(legacy_cache['db123']['start']),
            'plc_connected': legacy_cache['plc_connected'],
            'db_number': db_number,
            'address': address,
            'start_byte': start_byte,
            'start_bit': start_bit,
            'connected_byte': connected_byte,
            'connected_bit': connected_bit,
            'cache_age_ms': int(cache_age * 1000),
            'cached': True
        })
    except Exception as e:
        logger.error(f"Error reading PLC start bit: {e}")
        return jsonify({
            'success': False,
            'error': str(e),
            'start': False,
            'plc_connected': False
        }), 500

@app.route('/api/counter-images', methods=['GET'])
def list_counter_images():
    """List all saved counter images"""
    try:
        if not os.path.exists(COUNTER_IMAGES_DIR):
            return jsonify({'images': [], 'count': 0})
        
        # Get all counter image files
        image_files = []
        for filename in sorted(os.listdir(COUNTER_IMAGES_DIR), reverse=True):  # Most recent first
            if filename.startswith('counter_') and filename.endswith('.jpg'):
                filepath = os.path.join(COUNTER_IMAGES_DIR, filename)
                stat = os.stat(filepath)
                
                # Parse filename: counter_1_20241124_141530_123.jpg
                parts = filename.replace('.jpg', '').split('_')
                if len(parts) >= 5:
                    counter_num = parts[1]
                    date_str = parts[2]
                    time_str = parts[3]
                    ms_str = parts[4] if len(parts) > 4 else '000'
                    
                    # Parse timestamp
                    try:
                        dt = datetime.strptime(f"{date_str}_{time_str}_{ms_str}", "%Y%m%d_%H%M%S_%f")
                        timestamp = dt.timestamp()
                    except:
                        timestamp = stat.st_mtime
                else:
                    counter_num = '?'
                    timestamp = stat.st_mtime
                
                image_files.append({
                    'filename': filename,
                    'counter_number': int(counter_num) if counter_num.isdigit() else 0,
                    'timestamp': timestamp,
                    'formatted_time': datetime.fromtimestamp(timestamp).strftime('%Y-%m-%d %H:%M:%S'),
                    'size': stat.st_size,
                    'url': f'/api/counter-images/{filename}'
                })
        
        return jsonify({
            'images': image_files,
            'count': len(image_files)
        })
    except Exception as e:
        logger.error(f"Error listing counter images: {e}")
        return jsonify({'error': str(e), 'images': [], 'count': 0}), 500

@app.route('/api/counter-images/<filename>', methods=['GET'])
def serve_counter_image(filename):
    """Serve a specific counter image"""
    try:
        # Security: only allow counter_*.jpg files
        if not filename.startswith('counter_') or not filename.endswith('.jpg'):
            return jsonify({'error': 'Invalid filename'}), 400
        
        filepath = os.path.join(COUNTER_IMAGES_DIR, filename)
        if not os.path.exists(filepath):
            return jsonify({'error': 'Image not found'}), 404
        
        return send_from_directory(COUNTER_IMAGES_DIR, filename)
    except Exception as e:
        logger.error(f"Error serving counter image: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/counter-images/<int:counter_number>/analyze-defects', methods=['POST'])
def analyze_counter_defects(counter_number: int):
    """Analyze a saved counter image for defects (color changes on surface)"""
    try:
        if not os.path.exists(COUNTER_IMAGES_DIR):
            return jsonify({'error': 'Counter images directory not found'}), 404
        
        # Find the image file for this counter
        prefix = f"counter_{counter_number}_"
        image_file = None
        for filename in os.listdir(COUNTER_IMAGES_DIR):
            if filename.startswith(prefix) and filename.endswith('.jpg'):
                image_file = os.path.join(COUNTER_IMAGES_DIR, filename)
                break
        
        if not image_file or not os.path.exists(image_file):
            return jsonify({'error': f'Counter {counter_number} image not found'}), 404
        
        # Read the image
        image = cv2.imread(image_file)
        if image is None:
            return jsonify({'error': 'Failed to read image file'}), 500
        
        # Analyze for color variations (defects)
        defect_results = detect_color_defects(image)
        
        # Store the latest results for quick access
        record_counter_defect_result(counter_number, image_file, defect_results)

        return jsonify({
            'counter_number': counter_number,
            'image_file': os.path.basename(image_file),
            'defects_found': defect_results.get('defects_found', False),
            'defect_count': defect_results.get('defect_count', 0),
            'defects': defect_results.get('defects', []),
            'confidence': defect_results.get('confidence', 0.0),
            'dominant_color': defect_results.get('dominant_color', {'b': 0, 'g': 0, 'r': 0}),
            'total_defect_area_percentage': defect_results.get('total_defect_area_percentage', 0.0),
            'color_variance': defect_results.get('total_defect_area_percentage', 0.0),  # Keep for backward compatibility
            'timestamp': time.time()
        })
    except Exception as e:
        logger.error(f"Error analyzing counter defects: {e}", exc_info=True)
        return jsonify({'error': str(e)}), 500

def detect_color_defects(image: np.ndarray) -> Dict:
    """
    Detect defects on counter surface by finding large areas with significantly different colors
    Only analyzes the circular counter, excluding conveyor belt and background
    
    Args:
        image: Counter image (BGR format)
    
    Returns:
        Dictionary with defect detection results
    """
    try:
        h, w = image.shape[:2]
        
        # Convert to grayscale for circle detection
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        
        # Detect circular counter using HoughCircles with more lenient parameters
        circles = cv2.HoughCircles(
            gray,
            cv2.HOUGH_GRADIENT,
            dp=1,
            minDist=max(h, w) // 3,  # More lenient - allow circles closer together
            param1=50,
            param2=20,  # Lower threshold for circle detection
            minRadius=min(h, w) // 5,  # Smaller minimum radius
            maxRadius=int(min(h, w) * 0.48)  # Slightly larger max radius
        )
        
        # Create mask for circular counter area only
        counter_mask = np.zeros((h, w), dtype=np.uint8)
        if circles is not None and len(circles[0]) > 0:
            # Use the largest circle found
            circles = np.uint16(np.around(circles))
            # Sort by radius and use the largest
            circles_sorted = sorted(circles[0], key=lambda c: c[2], reverse=True)
            largest_circle = circles_sorted[0]
            center_x, center_y, radius = largest_circle[0], largest_circle[1], largest_circle[2]
            # Shrink radius slightly (90%) to exclude edge effects and conveyor belt
            radius = int(radius * 0.9)
            # Draw filled circle on mask
            cv2.circle(counter_mask, (center_x, center_y), radius, 255, -1)
        else:
            # Fallback: use center region as circular area (smaller to exclude edges)
            center_x, center_y = w // 2, h // 2
            radius = int(min(w, h) * 0.35)  # Smaller radius to exclude conveyor belt
            cv2.circle(counter_mask, (center_x, center_y), radius, 255, -1)
        
        # Extract only the counter region (mask out conveyor belt and background)
        counter_region = cv2.bitwise_and(image, image, mask=counter_mask)
        
        # Find the dominant/main color of the counter (only within the mask)
        counter_pixels = counter_region[counter_mask > 0].reshape(-1, 3).astype(np.float32)
        
        if len(counter_pixels) == 0:
            return {
                'defects_found': False,
                'defect_count': 0,
                'defects': [],
                'confidence': 0.0,
                'error': 'Could not extract counter region'
            }
        
        # Use k-means to find dominant colors (try 3 clusters)
        criteria = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 20, 1.0)
        k = min(3, len(counter_pixels))
        if k < 2:
            return {
                'defects_found': False,
                'defect_count': 0,
                'defects': [],
                'confidence': 0.0,
                'error': 'Not enough pixels for analysis'
            }
        
        _, labels, centers = cv2.kmeans(counter_pixels, k, None, criteria, 10, cv2.KMEANS_RANDOM_CENTERS)
        
        # Find the most common color (dominant color)
        unique, counts = np.unique(labels, return_counts=True)
        dominant_idx = unique[np.argmax(counts)]
        dominant_color = centers[dominant_idx].astype(np.uint8)
        
        # Calculate color difference threshold - defects must be significantly different
        COLOR_DIFFERENCE_THRESHOLD = 110  # Minimum color difference to be considered a defect
        MIN_DEFECT_AREA_PERCENT = 2.0  # Defect must be at least 2% of counter area
        counter_area = np.sum(counter_mask > 0)  # Total counter area in pixels
        min_defect_area = int(counter_area * (MIN_DEFECT_AREA_PERCENT / 100))
        
        # Create mask for pixels that differ significantly from dominant color (only within counter mask)
        counter_region_float = counter_region.astype(np.float32)
        color_diff = np.linalg.norm(counter_region_float - dominant_color.astype(np.float32), axis=2)
        defect_mask = (color_diff > COLOR_DIFFERENCE_THRESHOLD) & (counter_mask > 0)
        
        # Convert to uint8 for morphological operations
        defect_mask_uint8 = (defect_mask * 255).astype(np.uint8)
        
        # Apply morphological operations to connect nearby defect pixels and remove noise
        kernel = np.ones((5, 5), np.uint8)
        defect_mask_uint8 = cv2.morphologyEx(defect_mask_uint8, cv2.MORPH_CLOSE, kernel)  # Connect nearby defects
        defect_mask_uint8 = cv2.morphologyEx(defect_mask_uint8, cv2.MORPH_OPEN, kernel)   # Remove small noise
        
        # Find contours of defect regions
        contours, _ = cv2.findContours(defect_mask_uint8, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        
        defects = []
        total_defect_area = 0
        
        for contour in contours:
            area = cv2.contourArea(contour)
            if area > min_defect_area:
                x, y, w_rect, h_rect = cv2.boundingRect(contour)
                
                # Get the defect region
                defect_region = image[y:y+h_rect, x:x+w_rect]
                defect_color_avg = np.mean(defect_region.reshape(-1, 3), axis=0)
                
                # Calculate color difference from dominant color
                color_diff_value = np.linalg.norm(defect_color_avg - dominant_color)
                confidence = min(100, (color_diff_value / 255.0) * 100)
                
                # Calculate percentage of counter covered by this defect
                defect_percentage = (area / counter_area) * 100 if counter_area > 0 else 0
                
                defects.append({
                    'x': int(x),
                    'y': int(y),
                    'width': int(w_rect),
                    'height': int(h_rect),
                    'area': float(area),
                    'area_percentage': round(defect_percentage, 2),
                    'confidence': round(confidence, 2),
                    'color_difference': round(float(color_diff_value), 2),
                    'type': 'color_variation'
                })
                total_defect_area += area
        
        # Determine if defects were found
        defects_found = len(defects) > 0
        total_defect_percentage = (total_defect_area / counter_area) * 100 if defects_found and counter_area > 0 else 0
        overall_confidence = min(100, total_defect_percentage * 2) if defects_found else 0
        
        return {
            'defects_found': defects_found,
            'defect_count': len(defects),
            'defects': defects,
            'confidence': round(overall_confidence, 2),
            'dominant_color': {
                'b': int(dominant_color[0]),
                'g': int(dominant_color[1]),
                'r': int(dominant_color[2])
            },
            'total_defect_area_percentage': round(total_defect_percentage, 2),
            'method': 'color_variation'
        }
    except Exception as e:
        logger.error(f"Error in color defect detection: {e}", exc_info=True)
        return {
            'defects_found': False,
            'defect_count': 0,
            'defects': [],
            'confidence': 0.0,
            'error': str(e)
        }

@app.route('/api/counter-images/delete-all', methods=['POST'])
def delete_all_counter_images():
    """Delete all counter images and reset counter tracker"""
    try:
        deleted_count = 0
        
        if os.path.exists(COUNTER_IMAGES_DIR):
            for filename in os.listdir(COUNTER_IMAGES_DIR):
                if filename.startswith('counter_') and filename.endswith('.jpg'):
                    filepath = os.path.join(COUNTER_IMAGES_DIR, filename)
                    try:
                        os.remove(filepath)
                        deleted_count += 1
                    except Exception as e:
                        logger.warning(f"Failed to delete {filename}: {e}")
        
        # Reset counter tracker
        _counter_tracker['max_counter_number'] = 0
        
        # Delete counter positions file
        if os.path.exists(COUNTER_POSITIONS_FILE):
            try:
                os.remove(COUNTER_POSITIONS_FILE)
            except Exception as e:
                logger.warning(f"Failed to delete counter positions file: {e}")

        # Delete stored defect results
        if os.path.exists(COUNTER_DEFECTS_FILE):
            try:
                os.remove(COUNTER_DEFECTS_FILE)
            except Exception as e:
                logger.warning(f"Failed to delete counter defect results file: {e}")
        
        logger.info(f"Deleted all counter images ({deleted_count} images) and reset counter tracker")
        return jsonify({
            'message': f'Deleted all counter images and reset timeline',
            'deleted': deleted_count
        })
    except Exception as e:
        logger.error(f"Error deleting all counter images: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/counter-images/defects', methods=['GET'])
def get_counter_defect_results():
    """Return stored defect detection results for all counters"""
    try:
        results = load_counter_defect_results()
        return jsonify({
            'defects': list(results.values()),
            'count': len(results)
        })
    except Exception as e:
        logger.error(f"Error fetching counter defect results: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/smart-factory', methods=['GET'])
def get_smart_factory_data():
    """Get real-time smart factory dashboard data from PLC cache"""
    try:
        legacy_cache = get_legacy_plc_cache()
        # Get real data from PLC cache
        production_counter = legacy_cache.get('db123', {}).get('counter', 0)
        conveyor_busy = legacy_cache.get('db123', {}).get('busy', False)
        conveyor_running = conveyor_busy or legacy_cache.get('db123', {}).get('start', False)
        gantry_connected = legacy_cache.get('db123', {}).get('gantry_power_ok', False)
        gantry_busy = legacy_cache.get('db123', {}).get('gantry_busy', False)
        gantry_running = gantry_connected and gantry_busy
        fault_detected = legacy_cache.get('db123', {}).get('fault', False)
        plc_connected = legacy_cache.get('plc_connected', False)
        
        # Calculate quality rate (based on defects vs total)
        # If we have defect data, use it; otherwise estimate from fault status
        defect_count = 0
        try:
            defect_results = load_counter_defect_results()
            defect_count = len([d for d in defect_results.values() if d.get('has_defect', False)])
        except:
            pass
        
        # Quality calculation: assume some defects based on fault detection
        total_processed = max(production_counter, 1)
        quality_rate = max(95.0, min(100.0, 100.0 - (defect_count / total_processed * 100)))
        
        # Efficiency calculation (simplified - could be enhanced with cycle times)
        # Assume efficiency based on system status
        if plc_connected and not fault_detected:
            efficiency = 94.0 + (production_counter % 10) * 0.1  # Vary slightly
        else:
            efficiency = 85.0
        
        # Uptime calculation (simplified - could track actual uptime)
        uptime_percent = 98.5 if plc_connected else 0.0
        
        # Calculate system uptime duration (simplified)
        last_update = legacy_cache.get('last_update', 0)
        if last_update > 0:
            uptime_seconds = time.time() - last_update
            uptime_hours = int(uptime_seconds // 3600)
            uptime_minutes = int((uptime_seconds % 3600) // 60)
            uptime_duration = f"{uptime_hours}h {uptime_minutes}m"
        else:
            uptime_duration = "0h 0m"
        
        return jsonify({
            'success': True,
            'production_counter': production_counter,
            'conveyor': {
                'running': conveyor_running,
                'busy': conveyor_busy,
                'status': 'RUNNING' if conveyor_running else 'STOPPED'
            },
            'gantry': {
                'running': gantry_running,
                'connected': gantry_connected,
                'busy': gantry_busy,
                'status': 'RUNNING' if gantry_running else ('CONNECTED' if gantry_connected else 'DISCONNECTED')
            },
            'faults': {
                'active': 1 if fault_detected else 0,
                'detected': defect_count,
                'fault_detected': fault_detected
            },
            'efficiency': round(efficiency, 1),
            'quality': round(quality_rate, 1),
            'uptime': {
                'percent': round(uptime_percent, 1),
                'duration': uptime_duration
            },
            'plc_connected': plc_connected,
            'timestamp': time.time()
        })
    except Exception as e:
        logger.error(f"Error getting smart factory data: {e}")
        # Return default values on error
        return jsonify({
            'success': False,
            'error': str(e),
            'production_counter': 0,
            'conveyor': {'running': False, 'busy': False, 'status': 'UNKNOWN'},
            'gantry': {'running': False, 'connected': False, 'busy': False, 'status': 'UNKNOWN'},
            'faults': {'active': 0, 'detected': 0, 'fault_detected': False},
            'efficiency': 0.0,
            'quality': 0.0,
            'uptime': {'percent': 0.0, 'duration': '0h 0m'},
            'plc_connected': False,
            'timestamp': time.time()
        }), 500

# Supervision history for graphing (keeps last 120 points ~10 min at 5s poll)
_io_link_supervision_history = []
_IO_LINK_HISTORY_MAX = 120


def _parse_supervision_number(val, default=0):
    """Parse supervision value to number in SI base units.
    Examples: '251mA' -> 0.251 (A), '23758mV' -> 23.758 (V), '0.17 A' -> 0.17,
    '24.0 V' -> 24.0, '39°C' -> 39.
    """
    if val is None or val == '':
        return default
    s = str(val).strip()
    m = re.match(r'^(-?[\d.]+)', s)
    if not m:
        try:
            return float(s)
        except ValueError:
            return default
    num = float(m.group(1))
    low = s.lower()
    if 'mv' in low:
        return round(num / 1000, 3)
    if 'ma' in low:
        return round(num / 1000, 3)
    return num


def _normalize_supervision_units(supervision):
    """Rewrite supervision values to SI display units (V, A, °C).
    The IFM master reports current/voltage in mA/mV; the UI shows volts and amps.
    """
    if not isinstance(supervision, dict):
        return supervision
    out = {}
    for k, v in supervision.items():
        if v is None or v == '':
            out[k] = v
            continue
        s = str(v).strip()
        m = re.match(r'^(-?\d+(?:\.\d+)?)\s*([a-zA-Z°]*)', s)
        if not m:
            out[k] = v
            continue
        num = float(m.group(1))
        unit = m.group(2).lower()
        low = k.lower().replace('-', '').replace(' ', '')
        if 'voltage' in low:
            volts = num / 1000.0 if unit == 'mv' else num
            out[k] = f"{volts:.1f} V"
        elif 'current' in low:
            # Device convention: bare or 'mA' -> milliamps.
            amps = num if unit == 'a' else num / 1000.0
            out[k] = f"{amps:.2f} A"
        elif 'temp' in low:
            out[k] = f"{num:.0f} °C"
        else:
            out[k] = v
    return out


def _append_supervision_history(supervision_dict):
    """Append parsed supervision to history buffer"""
    if not supervision_dict:
        return
    entry = {'ts': time.time(), 'current': None, 'voltage': None, 'temperature': None, 'status': None, 'sw_version': None}
    for k, v in supervision_dict.items():
        low = k.lower().replace('-', '').replace(' ', '')
        if 'current' in low:
            entry['current'] = _parse_supervision_number(v, None)
        elif 'voltage' in low:
            entry['voltage'] = _parse_supervision_number(v, None)
        elif 'temp' in low:
            entry['temperature'] = _parse_supervision_number(v, None)
        elif 'status' in low and 'version' not in low:
            entry['status'] = _parse_supervision_number(v, None)
        elif 'swversion' in low or ('sw' in low and 'version' in low):
            entry['sw_version'] = _parse_supervision_number(v, None)
    _io_link_supervision_history.append(entry)
    while len(_io_link_supervision_history) > _IO_LINK_HISTORY_MAX:
        _io_link_supervision_history.pop(0)


@app.route('/api/io-link/status', methods=['GET'])
def io_link_status():
    """Get IO-Link Master status - tries IoT Core API first, falls back to HTML scraping"""
    try:
        config = load_config()
        io_config = config.get('io_link', {})
        ip = io_config.get('master_ip', '192.168.7.4')
        port = io_config.get('port', 80)
        timeout = io_config.get('timeout_sec', 3)
        scheme = 'https' if io_config.get('use_https', False) else 'http'
        default_port = 443 if scheme == 'https' else 80
        base_url = f'{scheme}://{ip}' if port == default_port else f'{scheme}://{ip}:{port}'

        # Try web scrape first (1 request) - lighter on device, more stable
        result = _fetch_io_link_via_web_scrape(base_url, timeout)
        if result is not None:
            result['source'] = 'web_scrape'
            result['success'] = True
            result.setdefault('product_image_url', '/api/io-link/product-image')
            result.setdefault('device_icon_url', None)
            _append_supervision_history(result.get('supervision', {}))
            return jsonify(result)

        # Fallback: IoT Core API (many requests - can overwhelm device if polled often)
        result = _fetch_io_link_via_iot_core(base_url, timeout)
        if result is not None:
            result['source'] = 'iot_core'
            result['success'] = True
            result.setdefault('product_image_url', '/api/io-link/product-image')
            _append_supervision_history(result.get('supervision', {}))
            return jsonify(result)

        return jsonify({
            'success': False,
            'error': f'Could not reach IO-Link Master at {base_url}. Ping works but HTTP failed - try opening {base_url} in a browser. Check if web server uses a different port.',
            'ports': [],
            'supervision': {},
            'software': {},
            'device_name': '',
            'product_image_url': '/api/io-link/product-image'
        }), 503

    except Exception as e:
        logger.error(f"Error fetching IO-Link status: {e}")
        return jsonify({
            'success': False,
            'error': str(e),
            'ports': [],
            'supervision': {},
            'software': {},
            'device_name': ''
        }), 500


@app.route('/api/io-link/supervision-history', methods=['GET'])
def io_link_supervision_history():
    """Return supervision data history for graphing"""
    return jsonify({
        'history': _io_link_supervision_history,
        'count': len(_io_link_supervision_history)
    })


@app.route('/api/io-link/port/<int:port_num>', methods=['GET'])
def io_link_port_detail(port_num):
    """Get detailed data for a specific IO-Link port including decoded process data"""
    if port_num < 1 or port_num > 4:
        return jsonify({'success': False, 'error': 'Port must be between 1 and 4'}), 400
    
    try:
        config = load_config()
        io_config = config.get('io_link', {})
        ip = io_config.get('master_ip', '192.168.7.4')
        port = io_config.get('port', 80)
        timeout = io_config.get('timeout_sec', 3)
        scheme = 'https' if io_config.get('use_https', False) else 'http'
        default_port = 443 if scheme == 'https' else 80
        base_url = f'{scheme}://{ip}' if port == default_port else f'{scheme}://{ip}:{port}'
        
        port_data = {
            'port': port_num,
            'mode': '',
            'comm_mode': '',
            'vendor_id': '',
            'device_id': '',
            'name': '',
            'serial': '',
            'pdin': {'raw': '', 'hex': '', 'bytes': [], 'decoded': {}},
            'pdout': {'raw': '', 'hex': '', 'bytes': [], 'decoded': {}},
            'parameters': {}
        }
        
        # Get port mode
        try:
            r = requests.get(f'{base_url}/iolinkmaster/port[{port_num}]/mode/getdata', timeout=timeout)
            if r.status_code == 200 and r.json().get('code') == 200:
                port_data['mode'] = r.json().get('data', {}).get('value', '')
        except Exception as e:
            logger.error(f"Error fetching port {port_num} mode: {e}")
        
        # Get device info
        try:
            r = requests.get(f'{base_url}/iolinkmaster/port[{port_num}]/iolinkdevice/productname/getdata', timeout=timeout)
            if r.status_code == 200 and r.json().get('code') == 200:
                port_data['name'] = r.json().get('data', {}).get('value', '')
        except Exception:
            pass
        
        try:
            r = requests.get(f'{base_url}/iolinkmaster/port[{port_num}]/iolinkdevice/vendorid/getdata', timeout=timeout)
            if r.status_code == 200 and r.json().get('code') == 200:
                port_data['vendor_id'] = r.json().get('data', {}).get('value', '')
        except Exception:
            pass
        
        try:
            r = requests.get(f'{base_url}/iolinkmaster/port[{port_num}]/iolinkdevice/deviceid/getdata', timeout=timeout)
            if r.status_code == 200 and r.json().get('code') == 200:
                port_data['device_id'] = r.json().get('data', {}).get('value', '')
        except Exception:
            pass
        
        try:
            r = requests.get(f'{base_url}/iolinkmaster/port[{port_num}]/iolinkdevice/serial/getdata', timeout=timeout)
            if r.status_code == 200 and r.json().get('code') == 200:
                port_data['serial'] = r.json().get('data', {}).get('value', '')
        except Exception:
            pass
        
        # Get PDin (Process Data In - from device to PLC)
        try:
            r = requests.get(f'{base_url}/iolinkmaster/port[{port_num}]/iolinkdevice/pdin/getdata', timeout=timeout)
            if r.status_code == 200 and r.json().get('code') == 200:
                pdin_raw = r.json().get('data', {}).get('value', '')
                port_data['pdin']['raw'] = pdin_raw
                if pdin_raw:
                    # Parse hex string to bytes
                    pdin_hex = pdin_raw.replace(' ', '').replace('0x', '')
                    port_data['pdin']['hex'] = pdin_hex
                    port_data['pdin']['bytes'] = [int(pdin_hex[i:i+2], 16) for i in range(0, len(pdin_hex), 2)] if pdin_hex else []
        except Exception as e:
            logger.error(f"Error fetching port {port_num} PDin: {e}")
        
        # Get PDout (Process Data Out - from PLC to device)
        try:
            r = requests.get(f'{base_url}/iolinkmaster/port[{port_num}]/iolinkdevice/pdout/getdata', timeout=timeout)
            if r.status_code == 200 and r.json().get('code') == 200:
                pdout_raw = r.json().get('data', {}).get('value', '')
                port_data['pdout']['raw'] = pdout_raw
                if pdout_raw:
                    # Parse hex string to bytes
                    pdout_hex = pdout_raw.replace(' ', '').replace('0x', '')
                    port_data['pdout']['hex'] = pdout_hex
                    port_data['pdout']['bytes'] = [int(pdout_hex[i:i+2], 16) for i in range(0, len(pdout_hex), 2)] if pdout_hex else []
                    
                    # Decode LED status from PDout (CL50 PRO SELECT - decode if bytes exist)
                    if port_data['pdout']['bytes'] and len(port_data['pdout']['bytes']) >= 3:
                        logger.info(f"Decoding PDout bytes for port {port_num}: {port_data['pdout']['bytes']}")
                        port_data['pdout']['decoded'] = _decode_cl50_led(port_data['pdout']['bytes'])
                        logger.info(f"Decoded result: {port_data['pdout']['decoded']}")
        except Exception as e:
            logger.error(f"Error fetching port {port_num} PDout: {e}")
        
        return jsonify({
            'success': True,
            'port': port_data,
            'timestamp': time.time()
        })
        
    except Exception as e:
        logger.error(f"Error fetching IO-Link port {port_num} detail: {e}")
        return jsonify({
            'success': False,
            'error': str(e),
            'port': port_num
        }), 500


def _decode_cl50_led(bytes_data):
    """Decode CL50 PRO SELECT LED status from process data bytes (3 bytes)
    Based on IFM CL50 PRO SELECT IO-Link documentation
    
    Byte 0 (Octet 0): Audible State (2 bits) | Color 2 Intensity (3 bits) | Color 1 Intensity (3 bits)
    Byte 1 (Octet 1): Speed (2 bits) | Pulse Pattern (3 bits) | Animation (3 bits)
    Byte 2 (Octet 2): Color 2 (4 bits) | Color 1 (4 bits)
    """
    decoded = {
        'color1': 'off',
        'color2': 'off',
        'color1_intensity': 'off',
        'color2_intensity': 'off',
        'animation': 'off',
        'pulse_pattern': 'normal',
        'speed': 'medium',
        'audible_state': 'off',
        'raw_bytes': bytes_data,
        'raw_hex': ''.join(f'{b:02X}' for b in bytes_data) if bytes_data else ''
    }
    
    if not bytes_data or len(bytes_data) < 3:
        return decoded
    
    # Byte 2 (Octet 2) - Colors
    byte2 = bytes_data[2]
    color1_code = byte2 & 0x0F  # Lower 4 bits
    color2_code = (byte2 >> 4) & 0x0F  # Upper 4 bits
    
    color_map = {
        0: 'Green', 1: 'Red', 2: 'Orange', 3: 'Amber', 4: 'Yellow',
        5: 'Lime Green', 6: 'Spring Green', 7: 'Cyan', 8: 'Sky Blue',
        9: 'Blue', 10: 'Violet', 11: 'Magenta', 12: 'Rose',
        13: 'White', 14: 'Custom 1', 15: 'Custom 2'
    }
    decoded['color1'] = color_map.get(color1_code, f'Unknown ({color1_code})')
    decoded['color2'] = color_map.get(color2_code, f'Unknown ({color2_code})')
    
    # Byte 1 (Octet 1) - Animation, Pulse Pattern, Speed
    byte1 = bytes_data[1]
    animation_code = byte1 & 0x07  # Bits 0-2
    pulse_pattern_code = (byte1 >> 3) & 0x07  # Bits 3-5
    speed_code = (byte1 >> 6) & 0x03  # Bits 6-7
    
    animation_map = {
        0: 'Off', 1: 'Steady', 2: 'Flash', 3: 'Two Color Flash', 4: 'Intensity Sweep'
    }
    decoded['animation'] = animation_map.get(animation_code, f'Unknown ({animation_code})')
    
    pulse_pattern_map = {
        0: 'Normal', 1: 'Strobe', 2: 'Three Pulse', 3: 'SOS', 4: 'Random'
    }
    decoded['pulse_pattern'] = pulse_pattern_map.get(pulse_pattern_code, f'Unknown ({pulse_pattern_code})')
    
    speed_map = {
        0: 'Medium', 1: 'Fast', 2: 'Slow'
    }
    decoded['speed'] = speed_map.get(speed_code, f'Unknown ({speed_code})')
    
    # Byte 0 (Octet 0) - Intensities and Audible State
    byte0 = bytes_data[0]
    color1_intensity_code = byte0 & 0x07  # Bits 0-2
    color2_intensity_code = (byte0 >> 3) & 0x07  # Bits 3-5
    audible_state_code = (byte0 >> 6) & 0x03  # Bits 6-7
    
    intensity_map = {
        0: 'High', 1: 'Low', 2: 'Medium', 3: 'Off', 4: 'Custom'
    }
    decoded['color1_intensity'] = intensity_map.get(color1_intensity_code, f'Unknown ({color1_intensity_code})')
    decoded['color2_intensity'] = intensity_map.get(color2_intensity_code, f'Unknown ({color2_intensity_code})')
    
    audible_map = {
        0: 'Off', 1: 'On', 2: 'Pulsed', 3: 'SOS Pulse'
    }
    decoded['audible_state'] = audible_map.get(audible_state_code, f'Unknown ({audible_state_code})')
    
    # Determine if LED is effectively "on"
    decoded['led_on'] = decoded['animation'] != 'Off' and decoded['color1_intensity'] != 'Off'
    
    return decoded


# Fallback SVG when no product image found (always works, no 404)
_IO_LINK_SVG_FALLBACK = '''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 200 120" width="200" height="120">
  <rect fill="#E65100" width="200" height="120" rx="4"/>
  <rect fill="#333" x="20" y="30" width="80" height="60" rx="2"/>
  <circle fill="#4CAF50" cx="130" cy="50" r="8"/>
  <circle fill="#FFC107" cx="150" cy="50" r="8"/>
  <rect fill="#555" x="40" y="45" width="12" height="20" rx="1"/>
  <rect fill="#555" x="58" y="45" width="12" height="20" rx="1"/>
  <rect fill="#555" x="76" y="45" width="12" height="20" rx="1"/>
  <rect fill="#555" x="94" y="45" width="12" height="20" rx="1"/>
  <text fill="white" font-family="sans-serif" font-size="12" x="100" y="105" text-anchor="middle">AL1300 IO-Link Master</text>
</svg>'''

_IO_LINK_PRODUCT_IMAGE_URLS = [
    'https://www.ifm.com/shared/media/product/AL1300.png',
    'https://media.ifm.com/images/oe_extern/ifm/gimg/AL1300.png',
]


@app.route('/api/io-link/product-image', methods=['GET'])
def io_link_product_image():
    """Serve local product image, proxy from IFM, or SVG fallback (never 404)"""
    try:
        for fname in ('AL1300.png', 'io-link-master.png'):
            local_path = os.path.normpath(os.path.join(_FRONTEND_DIR, 'assets', 'img', fname))
            if os.path.exists(local_path):
                return send_from_directory(os.path.dirname(local_path), fname, mimetype='image/png')
    except Exception as e:
        logger.debug(f"Product image local serve failed: {e}")
    for url in _IO_LINK_PRODUCT_IMAGE_URLS:
        try:
            r = requests.get(url, timeout=3, stream=True)
            if r.status_code == 200 and r.headers.get('content-type', '').startswith('image'):
                return Response(r.iter_content(chunk_size=8192), mimetype=r.headers.get('content-type', 'image/png'))
        except Exception:
            continue
    return Response(_IO_LINK_SVG_FALLBACK, mimetype='image/svg+xml')


def _fetch_io_link_via_iot_core(base_url: str, timeout: float) -> Optional[Dict]:
    """Try to fetch data via IFM IoT Core JSON API"""
    try:
        # Try device name first (confirms IoT Core is available)
        r = requests.get(f'{base_url}/devicetag/applicationtag/getdata', timeout=timeout)
        if r.status_code != 200:
            return None
        data = r.json()
        if data.get('code') != 200:
            return None
        device_name = data.get('data', {}).get('value', 'IO-Link Master')

        ports = []
        for i in range(1, 5):
            port_data = {'port': i, 'mode': 'inactive', 'comm_mode': '', 'master_cycle_time': '',
                         'vendor_id': '', 'device_id': '', 'name': '', 'serial': '', 'pdin': '', 'pdout': ''}
            try:
                r = requests.get(f'{base_url}/iolinkmaster/port[{i}]/mode/getdata', timeout=timeout)
                if r.status_code == 200 and r.json().get('code') == 200:
                    port_data['mode'] = r.json().get('data', {}).get('value', 'unknown')
            except Exception:
                pass
            try:
                r = requests.get(f'{base_url}/iolinkmaster/port[{i}]/iolinkdevice/deviceid/getdata', timeout=timeout)
                if r.status_code == 200 and r.json().get('code') == 200:
                    port_data['device_id'] = r.json().get('data', {}).get('value', '')
            except Exception:
                pass
            try:
                r = requests.get(f'{base_url}/iolinkmaster/port[{i}]/iolinkdevice/vendorid/getdata', timeout=timeout)
                if r.status_code == 200 and r.json().get('code') == 200:
                    port_data['vendor_id'] = r.json().get('data', {}).get('value', '')
            except Exception:
                pass
            try:
                r = requests.get(f'{base_url}/iolinkmaster/port[{i}]/iolinkdevice/productname/getdata', timeout=timeout)
                if r.status_code == 200 and r.json().get('code') == 200:
                    port_data['name'] = r.json().get('data', {}).get('value', '')
            except Exception:
                pass
            try:
                r = requests.get(f'{base_url}/iolinkmaster/port[{i}]/iolinkdevice/serialnumber/getdata', timeout=timeout)
                if r.status_code == 200 and r.json().get('code') == 200:
                    port_data['serial'] = r.json().get('data', {}).get('value', '')
            except Exception:
                pass
            try:
                r = requests.get(f'{base_url}/iolinkmaster/port[{i}]/mastercycle/getdata', timeout=timeout)
                if r.status_code == 200 and r.json().get('code') == 200:
                    port_data['master_cycle_time'] = r.json().get('data', {}).get('value', '')
            except Exception:
                pass
            try:
                r = requests.get(f'{base_url}/iolinkmaster/port[{i}]/iolinkdevice/pdin/getdata', timeout=timeout)
                if r.status_code == 200 and r.json().get('code') == 200:
                    port_data['pdin'] = r.json().get('data', {}).get('value', '')
            except Exception:
                pass
            try:
                r = requests.get(f'{base_url}/iolinkmaster/port[{i}]/iolinkdevice/pdout/getdata', timeout=timeout)
                if r.status_code == 200 and r.json().get('code') == 200:
                    port_data['pdout'] = r.json().get('data', {}).get('value', '')
            except Exception:
                pass
            try:
                r = requests.get(f'{base_url}/iolinkmaster/port[{i}]/comcode/getdata', timeout=timeout)
                if r.status_code == 200 and r.json().get('code') == 200:
                    port_data['comm_mode'] = r.json().get('data', {}).get('value', '')
            except Exception:
                pass
            ports.append(port_data)

        supervision = {}
        software = {}
        device_icon_url = None
        for path, key in [
            ('deviceinfo/software/getdata', 'Firmware'),
            ('deviceinfo/bootloaderrevision/getdata', 'Bootloader'),
            ('software/firmware/getdata', 'Firmware'),
            ('software/container/getdata', 'Container'),
            ('software/bootloader/getdata', 'Bootloader'),
            ('software/fieldbusfirmware/getdata', 'Fieldbus Firmware'),
        ]:
            try:
                r = requests.get(f'{base_url}/{path}', timeout=timeout)
                if r.status_code == 200 and r.json().get('code') == 200:
                    val = r.json().get('data', {}).get('value', '')
                    if val and key not in software:
                        software[key] = val
            except Exception:
                pass
        try:
            r = requests.get(f'{base_url}/deviceinfo/deviceicon/getdata', timeout=timeout)
            if r.status_code == 200 and r.json().get('code') == 200:
                device_icon_url = r.json().get('data', {}).get('value', '')
            if not device_icon_url:
                r = requests.get(f'{base_url}/deviceinfo/image/getdata', timeout=timeout)
                if r.status_code == 200 and r.json().get('code') == 200:
                    device_icon_url = r.json().get('data', {}).get('value', '')
        except Exception:
            pass

        return {
            'device_name': device_name,
            'ports': ports,
            'supervision': _normalize_supervision_units(supervision),
            'software': software,
            'device_icon_url': device_icon_url,
            'product_image_url': '/api/io-link/product-image',
            'timestamp': time.time()
        }
    except Exception as e:
        logger.debug(f"IO-Link IoT Core fetch failed: {e}")
        return None


def _fetch_io_link_via_web_scrape(base_url: str, timeout: float) -> Optional[Dict]:
    """Fallback: scrape data from built-in web page"""
    try:
        r = requests.get(base_url + '/', timeout=timeout)
        if r.status_code != 200:
            return None

        soup = BeautifulSoup(r.text, 'html.parser')

        # Extract device name from page title or header
        device_name = 'IO-Link Master'
        title = soup.find('title') or soup.find('h1')
        if title and title.get_text(strip=True):
            device_name = title.get_text(strip=True)

        # Find all tables
        tables = soup.find_all('table')
        ports = []
        supervision = {}
        software = {}

        for table in tables:
            rows = table.find_all('tr')
            if not rows:
                continue

            header_cells = [th.get_text(strip=True).lower() for th in rows[0].find_all(['th', 'td'])]
            if 'port' in str(header_cells):
                # Port table: Port, Mode, Comm. Mode, MasterCycle Time, Vendor ID, Device ID, Name, Serial
                for row in rows[1:]:
                    cells = [td.get_text(strip=True) for td in row.find_all(['td', 'th'])]
                    if len(cells) >= 2:
                        port_num = cells[0] if cells[0].isdigit() else len(ports) + 1
                        try:
                            port_num = int(port_num)
                        except ValueError:
                            port_num = len(ports) + 1
                        ports.append({
                            'port': port_num,
                            'mode': cells[1] if len(cells) > 1 else '',
                            'comm_mode': cells[2] if len(cells) > 2 else '',
                            'master_cycle_time': cells[3] if len(cells) > 3 else '',
                            'vendor_id': cells[4] if len(cells) > 4 else '',
                            'device_id': cells[5] if len(cells) > 5 else '',
                            'name': cells[6] if len(cells) > 6 else '',
                            'serial': cells[7] if len(cells) > 7 else '',
                            'pdin': '',
                            'pdout': ''
                        })
            elif 'supervision' in str(header_cells) or 'value' in str(header_cells):
                # Supervision table: Supervision, Value
                for row in rows[1:]:
                    cells = [td.get_text(strip=True) for td in row.find_all(['td', 'th'])]
                    if len(cells) >= 2:
                        supervision[cells[0]] = cells[1]
            elif 'software' in str(header_cells) or 'version' in str(header_cells):
                # Software table: Software, Version
                for row in rows[1:]:
                    cells = [td.get_text(strip=True) for td in row.find_all(['td', 'th'])]
                    if len(cells) >= 2:
                        software[cells[0]] = cells[1]

        # If no structured tables found, try common IFM page structure (key-value pairs)
        if not ports and not supervision and not software:
            for table in soup.find_all('table'):
                for row in table.find_all('tr'):
                    cells = row.find_all(['td', 'th'])
                    if len(cells) == 2:
                        key = cells[0].get_text(strip=True)
                        val = cells[1].get_text(strip=True)
                        if 'port' in key.lower() or 'mode' in key.lower():
                            continue
                        if any(x in key.lower() for x in ['sw-version', 'current', 'voltage', 'status', 'temperature']):
                            supervision[key] = val
                        elif any(x in key.lower() for x in ['firmware', 'container', 'bootloader', 'fieldbus']):
                            software[key] = val

        return {
            'device_name': device_name,
            'ports': ports,
            'supervision': _normalize_supervision_units(supervision),
            'software': software,
            'product_image_url': '/api/io-link/product-image',
            'timestamp': time.time()
        }
    except Exception as e:
        logger.debug(f"IO-Link web scrape failed: {e}")
        return None

@app.route('/api/counter-images/cleanup', methods=['POST'])
def cleanup_counter_images():
    """Clean up duplicate counter images - keep only most recent per counter"""
    try:
        if not os.path.exists(COUNTER_IMAGES_DIR):
            return jsonify({'message': 'No images directory found', 'deleted': 0})
        
        deleted_count = 0
        
        # Group images by counter number
        counter_groups = {}
        for filename in os.listdir(COUNTER_IMAGES_DIR):
            if filename.startswith('counter_') and filename.endswith('.jpg'):
                # Parse counter number from filename: counter_1_20241124_141530_123.jpg
                parts = filename.replace('.jpg', '').split('_')
                if len(parts) >= 2:
                    try:
                        counter_num = int(parts[1])
                        if counter_num not in counter_groups:
                            counter_groups[counter_num] = []
                        filepath = os.path.join(COUNTER_IMAGES_DIR, filename)
                        stat = os.stat(filepath)
                        counter_groups[counter_num].append((filepath, stat.st_mtime, filename))
                    except ValueError:
                        continue
        
        # For each counter, keep only the most recent image
        for counter_num, images in counter_groups.items():
            if len(images) > 1:
                # Sort by modification time (most recent first)
                images.sort(key=lambda x: x[1], reverse=True)
                # Delete all except the first (most recent)
                for filepath, _, filename in images[1:]:
                    try:
                        os.remove(filepath)
                        deleted_count += 1
                        logger.info(f"Cleaned up old counter {counter_num} image: {filename}")
                    except Exception as e:
                        logger.warning(f"Failed to delete {filename}: {e}")
        
        logger.info(f"Cleanup complete: Deleted {deleted_count} duplicate counter images")
        return jsonify({
            'message': f'Cleanup complete: Deleted {deleted_count} duplicate images',
            'deleted': deleted_count
        })
    except Exception as e:
        logger.error(f"Error cleaning up counter images: {e}")
        return jsonify({'error': str(e)}), 500

# ==================================================
# Serve PWA Frontend
# ==================================================

@app.route('/', defaults={'path': ''})
@app.route('/<path:path>')
def serve_pwa(path):
    """Serve PWA frontend. Never serve index.html for /api paths or frame endpoints."""
    if path and (path == 'api' or path.startswith('api/')):
        abort(404)  # API routes should handle these; if we're here, the route wasn't found
    if path in ('camera-frame', 'digital-twin-frame'):
        abort(404)  # These are image endpoints, not SPA pages
    if path != "" and os.path.exists(os.path.join(app.static_folder, path)):
        return send_from_directory(app.static_folder, path)
    # A missing page/script/image is a real 404. Only extension-less paths fall
    # back to index.html (PWA routes).
    if os.path.splitext(path)[1].lower() in (
            '.html', '.js', '.css', '.map', '.png', '.jpg', '.jpeg', '.gif', '.svg',
            '.ico', '.webp', '.json', '.woff', '.woff2', '.ttf', '.pdf'):
        abort(404)
    return send_from_directory(app.static_folder, 'index.html')

# ==================================================
# Application Startup
# ==================================================

if __name__ == '__main__':
    init_clients()

    # Pre-load the cube detector model in a background thread so the first
    # /api/poe-vision/detect call doesn't block the request.
    threading.Thread(target=poe_vision_service.load_model, daemon=True).start()

    # Always load the purity-index defect detector references so the
    # singleton is ready if the operator flips the page toggle on later.
    # Whether the inference loop actually CALLS the detector each cycle
    # is gated separately by the live `poe_camera.defect_detection.enabled`
    # flag (see _poe_detection_loop). Keeping the references loaded
    # avoids a several-hundred-millisecond stall on the first detection
    # after the toggle flips.
    _here = os.path.dirname(os.path.abspath(__file__))
    _startup_cfg = load_config()
    _defect_cfg = (_startup_cfg.get('poe_camera', {}) or {}).get('defect_detection', {}) or {}
    _thresholds = _defect_cfg.get('thresholds') or {}
    _thresholds = {k: v for k, v in _thresholds.items() if v is not None}
    defect_detector.get_singleton().load(
        os.path.join(_here, 'defect_references.json'),
        _thresholds,
    )
    logger.info(
        "Defect detection: %s at startup (live-tunable from vision.html toggle)",
        'ENABLED' if _defect_cfg.get('enabled', False) else 'DISABLED',
    )

    # YOLO detection loop now runs over USB-camera frames (see _poe_pump_loop
    # — pump grabs from camera_service.last_frame instead of the M5Stack).
    # /api/poe-vision/* + vision.html continue to work; the per-class
    # confidence sliders, annotated overlay, and DB124 cube bits all drive
    # off this USB-fed inference.
    start_poe_detection_loop()

    # Auto-connect to PLC on startup (with retry logic)
    if plc_client:
        plc_ip = plc_client.ip if hasattr(plc_client, 'ip') else 'unknown'
        logger.info(f"ðŸ”Œ Attempting to connect to PLC at {plc_ip}...")
        plc_connected = plc_client.connect()
        if plc_connected:
            logger.info(f"âœ… PLC connected successfully to {plc_ip}")
        else:
            logger.warning(f"âš ï¸ PLC connection failed: {plc_client.last_error}")
            logger.info("ðŸ’¡ PLC will retry connection automatically, or use /api/plc/connect endpoint")
    else:
        logger.info("PLC client not initialized - PLC features disabled")



    # Start server
    port = int(os.getenv('PORT', 8080))

    # DISABLED: Digital twin stream initialization commented out to reduce CPU usage
    # # Start digital twin stream (same approach as camera: Pi renders 3D, streams MJPEG for HMI)
    # # Check config file first, then environment variable, default OFF
    # enable_digital_twin_stream = False
    # dt_width = 320  # Further reduced from 480 to lower CPU usage
    # dt_height = 240  # Further reduced from 360 to lower CPU usage
    # dt_fps = 2  # Further reduced from 4 to lower CPU usage
    # dt_quality = 65  # Reduced from 85 to lower CPU usage

    # config_file = os.path.join(os.path.dirname(__file__), 'config.json')
    # try:
    #     if os.path.exists(config_file):
    #         with open(config_file, 'r') as f:
    #             config = json.load(f)
    #             enable_digital_twin_stream = config.get('enable_digital_twin_stream', False)
    #             dt_width = config.get('digital_twin_width', dt_width)
    #             dt_height = config.get('digital_twin_height', dt_height)
    #             dt_fps = config.get('digital_twin_fps', dt_fps)
    #             dt_quality = config.get('digital_twin_quality', dt_quality)
    #             logger.info(f"Digital twin config loaded from config.json: enabled={enable_digital_twin_stream}, {dt_width}x{dt_height} @ {dt_fps}fps, quality={dt_quality}")
    # except Exception as e:
    #     logger.warning(f"Could not read config.json: {e}")

    # # Environment variable can override config file
    # if os.getenv('ENABLE_DIGITAL_TWIN_STREAM'):
    #     enable_digital_twin_stream = str(os.getenv('ENABLE_DIGITAL_TWIN_STREAM', '0')).strip().lower() in ('1', 'true', 'yes', 'on')
    #     logger.info(f"Digital twin config overridden by env var: enabled={enable_digital_twin_stream}")

    # if PLAYWRIGHT_AVAILABLE and enable_digital_twin_stream:
    #     digital_twin_stream_service = DigitalTwinStreamService(
    #         port=port,
    #         width=dt_width,
    #         height=dt_height,
    #         fps=dt_fps,
    #         quality=dt_quality
    #     )
    #     digital_twin_stream_service.start()
    #     logger.info(f"   Digital twin stream: http(s)://<pi-ip>:{port}/api/digital-twin/stream ({dt_width}x{dt_height} @ {dt_fps}fps, quality={dt_quality})")
    # elif PLAYWRIGHT_AVAILABLE:
    #     logger.info("   Digital twin stream: disabled (edit config.json to enable)")
    # else:
    #     logger.info("   Digital twin stream: disabled (playwright not installed)")
    logger.info("   Digital twin stream: DISABLED (commented out to reduce CPU usage)")
    
    # HTTPS support for WinCC Unified HMI (mixed content requires HTTPS)
    backend_dir = os.path.dirname(os.path.abspath(__file__))
    cert_path = os.getenv('SSL_CERT') or os.path.join(backend_dir, 'ssl', 'cert.pem')
    key_path = os.getenv('SSL_KEY') or os.path.join(backend_dir, 'ssl', 'key.pem')
    
    run_kwargs = {'host': '0.0.0.0', 'port': port, 'debug': False}
    if os.path.exists(cert_path) and os.path.exists(key_path):
        # Werkzeug run_simple expects ssl_context as (cert_path, key_path) tuple
        run_kwargs['ssl_context'] = (cert_path, key_path)
        logger.info(f"ðŸ”’ HTTPS enabled (cert: {cert_path})")
        logger.info(f"   Camera stream: https://<pi-ip>:{port}/api/camera/stream")
    else:
        logger.info("HTTP only (no SSL certs - run deploy/generate_ssl_cert.sh for HTTPS)")
    
    logger.info(f"Starting server on port {port}")
    # Marker so the event log timeline always shows when the backend (re)started —
    # useful when diagnosing a sequence of incidents that may straddle a restart.
    log_event('system', 'service_started',
              f'smart-factory backend listening on port {port}',
              severity=SEVERITY_INFO, port=port, https=bool(run_kwargs.get('ssl_context')))
    # Serve with Flask threaded WSGI for robust HTTP handling of long-lived MJPEG streams.
    # Socket.IO endpoints remain defined but are not used for transport in this mode.
    app.run(threaded=True, **run_kwargs)
