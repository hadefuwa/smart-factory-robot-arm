"""
PLC "End_Effector" bit -> the arm's end tool (gripper or vacuum plunger).

The PLC has ONE bit, "Robot_DB".IO.Commands.End_Effector (DB125.DBX22.5), and one status bit it
reads back, ...Status.Plunger_Active (DB125.DBX0.7). Whatever tool head is fitted, the PLC fires
it the same way:

    End_Effector TRUE   = HOLD     gripper closed   /  vacuum ON  (pump + valve)
    End_Effector FALSE  = RELEASE  gripper open     /  vacuum OFF

Which tool is fitted is read from the end tool itself (register 3, via the bridge's getEndTool):
    1 = pneumatic vacuum and valve (pump on PWM1, valve on PWM2)
    2 = servo gripper (hobby servo; Open / Closed angles from robot_arm.gripper in the Pi config)
Anything else (unassigned, pen, no tool answering) does nothing and is logged.

This module is pure (no I/O) so it can be unit tested; app.py sends the commands.
"""

from typing import Dict, List, Optional

TOOL_UNASSIGNED = 0
TOOL_VACUUM = 1
TOOL_GRIPPER = 2
TOOL_PEN = 3

# Pump on PWM1, valve on PWM2, both at full duty (255). The pendant used pump duty 80, which was
# too weak to hold a cube (owner, 2026-11-30).
VACUUM_PUMP_DUTY = 255
VACUUM_VALVE_DUTY = 255

TOOL_NAMES = {TOOL_UNASSIGNED: 'unassigned', TOOL_VACUUM: 'vacuum plunger',
              TOOL_GRIPPER: 'gripper', TOOL_PEN: 'pen'}


def plan_commands(tool_type: int, hold: bool, gripper_cfg: Optional[Dict[str, float]] = None) -> Optional[List[dict]]:
    """Bridge commands that put the tool in the HOLD (True) or RELEASE (False) state.
    Returns None when this tool type cannot be driven from the PLC bit."""
    if tool_type == TOOL_VACUUM:
        if hold:
            return [{'command': 'toolSetPwm', 'pwm1Duty': VACUUM_PUMP_DUTY, 'pwm2Duty': VACUUM_VALVE_DUTY,
                     'enable1': True, 'enable2': True}]
        return [{'command': 'toolSetPwm', 'pwm1Duty': 0, 'pwm2Duty': 0, 'enable1': False, 'enable2': False}]
    if tool_type == TOOL_GRIPPER:
        cfg = gripper_cfg or {'closed': 60.0, 'open': 120.0}
        angle = cfg['closed'] if hold else cfg['open']
        return [{'command': 'toolSetServoEnabledAndAngle', 'angle': int(round(float(angle)))}]
    return None


class EndEffectorWatcher:
    """Turns a stream of End_Effector samples into "fire now" decisions.

    The first sample only synchronises (the tool keeps its state across a Pi restart, so firing on
    start-up could drop a held cube or switch a pump on by itself). After that, every change fires
    once; a failed attempt is retried a limited number of times, then abandoned until the bit changes.
    """

    MAX_ATTEMPTS = 3

    def __init__(self):
        self.reset()

    def reset(self):
        """Forget everything: the next sample is treated as the first (e.g. after a PLC reconnect)."""
        self.synced = False
        self.wanted: Optional[bool] = None      # the PLC's bit as last seen
        self.applied: Optional[bool] = None     # what the tool was last successfully set to
        self.attempts = 0

    def sample(self, bit: bool) -> Optional[bool]:
        """Feed the current End_Effector bit. Returns True / False when the tool should be driven to
        HOLD / RELEASE now, or None when nothing needs doing."""
        bit = bool(bit)
        if not self.synced:
            self.synced = True
            self.wanted = self.applied = bit
            self.attempts = 0
            return None
        if bit != self.wanted:
            self.wanted = bit
            self.attempts = 0
        if self.applied != self.wanted and self.attempts < self.MAX_ATTEMPTS:
            self.attempts += 1
            return self.wanted
        return None

    def done(self, state: bool) -> None:
        """The tool was successfully set to `state`."""
        self.applied = bool(state)
        self.attempts = 0

    @property
    def gave_up(self) -> bool:
        return self.synced and self.applied != self.wanted and self.attempts >= self.MAX_ATTEMPTS
