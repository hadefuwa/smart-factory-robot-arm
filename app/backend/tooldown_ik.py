"""Exact tool-down inverse kinematics for the RobotArmv3 (ST3215) arm.

Why this exists: the bridge's IK treats tool direction as a weak tiebreaker, so asking for
"tool pointing straight down" often gives a tilted tool and a wandering J4/J5 even when an exact
tool-down pose exists. With J4 = 0 and the tool vertical, the arm collapses to a planar problem
that has a closed-form answer:

    J1 = -atan2(y, x)                      (J1 axis is -Z)
    J5 = -(J2 + J3)                        (keeps the tool vertical)
    J2, J3 from a two-link solve to the wrist point (J5 origin)

Geometry comes from the bridge's kinematics.urdf (Ben's file); the constants below are those
numbers in millimetres for the bare mount (no end tool). Angles are degrees, J2 positive leans
the arm backwards (-X). Everything here is pure Python, no numpy.

solve() returns every joint-limit-valid solution so the caller can pick the one closest to the
arm's current posture (that keeps J2/J3 from flipping elbow between waypoints).
"""
import math
from typing import List, Optional, Sequence, Tuple

# --- geometry from kinematics.urdf (mm) -------------------------------------------------------
SHOULDER_Z = 36.0 + 86.0              # base joint 0.036 + joint-2 origin 0.086
LINK_A = (0.0, 113.0)                 # J3 origin relative to J2 (in the link-2 frame)
LINK_B = (24.98 + 81.48, 55.0)        # J5 origin relative to J3 (J4 = 0): 0.02498+0.08148, 0.055
# From the J5 origin to the TCP with the tool vertical (J6 only spins it): J6 origin
# (0.055, -0.02498) then tool_mount (0, -0.05). Bare mount; a tool with its own TCP offset would
# add to the z part.
TOOL_OFFSET = (55.0, -(24.98 + 50.0))

# --- joint limits from kinematics.urdf, degrees -----------------------------------------------
LIMITS = {
    1: (-180.0, 180.0),
    2: (-90.0, 40.0),
    3: (-90.0, 90.0),
    5: (-60.0, 90.0),
}

_AX, _AZ = LINK_A
_BX, _BZ = LINK_B
_B_LEN = math.hypot(_BX, _BZ)
_A_LEN = math.hypot(_AX, _AZ)
_DELTA = math.atan2(_BZ, _BX)         # A . R(j3) B = |A| * (Bx sin j3 + Bz cos j3) = |A||B| sin(j3 + delta)... see _solve_planar


def _wrap_deg(a: float) -> float:
    while a > 180.0:
        a -= 360.0
    while a < -180.0:
        a += 360.0
    return a


def _rot(v: Tuple[float, float], theta: float) -> Tuple[float, float]:
    """Rotate an (x, z) vector the way the arm's pitch joints do (axis -Y): positive = leans back."""
    c, s = math.cos(theta), math.sin(theta)
    return (v[0] * c - v[1] * s, v[0] * s + v[1] * c)


def forward_planar(j2_deg: float, j3_deg: float) -> Tuple[float, float]:
    """Tip (radius, height) for J2, J3 with J4 = 0 and J5 = -(J2 + J3): used for self-checks."""
    j2, j3 = math.radians(j2_deg), math.radians(j3_deg)
    a = _rot(LINK_A, j2)
    b = _rot(LINK_B, j2 + j3)
    # tool is vertical, so its offset is not rotated
    return (a[0] + b[0] + TOOL_OFFSET[0], SHOULDER_Z + a[1] + b[1] + TOOL_OFFSET[1])


def _solve_planar(radius: float, z: float, phi_deg: float = 0.0) -> List[Tuple[float, float, float]]:
    """All (J2, J3, J5) in degrees that put the tip at (radius, z) with the tool pitched phi_deg
    from vertical (phi = J2 + J3 + J5; 0 = straight down, positive leans the tool back),
    ignoring joint limits (the caller filters)."""
    # Wrist point (J5 origin) relative to the shoulder: the tool offset turns with the tool pitch
    tx, tz = _rot(TOOL_OFFSET, math.radians(phi_deg))
    qx = radius - tx
    qz = z - tz - SHOULDER_Z
    d2 = qx * qx + qz * qz
    # |A + R(j3) B|^2 = d2  ->  Bx sin j3 + Bz cos j3 = k
    k = (d2 - _A_LEN ** 2 - _B_LEN ** 2) / (2.0 * _AZ)
    m = math.hypot(_BX, _BZ)
    if abs(k) > m:
        return []
    phase = math.asin(k / m)
    out = []
    for j3 in (phase - _DELTA, math.pi - phase - _DELTA):
        # V = A + R(j3) B ; Q = R(j2) V
        rb = _rot(LINK_B, j3)
        vx, vz = _AX + rb[0], _AZ + rb[1]
        j2 = math.atan2(qz, qx) - math.atan2(vz, vx)
        j2d, j3d = _wrap_deg(math.degrees(j2)), _wrap_deg(math.degrees(j3))
        out.append((j2d, j3d, _wrap_deg(phi_deg - (j2d + j3d))))
    return out


def solve(x: float, y: float, z: float, seed: Optional[Sequence[float]] = None,
          max_tilt: float = 0.0) -> List[List[float]]:
    """Joint angles [J1..J6] (J4 = 0, J6 = seed's J6 or 0) for the tool at (x, y, z) mm held as
    close to vertical as possible: exactly vertical if that is reachable, otherwise the smallest
    tilt (whole degrees, up to max_tilt) that is. Solutions inside the joint limits only, the
    closest to `seed` first. Empty list = no pose within max_tilt of vertical."""
    levels = [0.0]
    for t in range(1, int(max_tilt) + 1):
        levels += [float(t), float(-t)]
    for phi in levels:
        sols = _solve_at_tilt(x, y, z, seed, phi)
        if sols:
            return sols
    return []


def tilt_needed(x: float, y: float, z: float, max_tilt: float = 90.0) -> Optional[float]:
    """Smallest tool tilt (degrees from vertical) that reaches (x, y, z), or None if none <= max_tilt."""
    for t in range(0, int(max_tilt) + 1):
        for phi in ((0.0,) if t == 0 else (float(t), float(-t))):
            if _solve_at_tilt(x, y, z, None, phi):
                return float(t)
    return None


def _solve_at_tilt(x: float, y: float, z: float, seed: Optional[Sequence[float]], phi: float) -> List[List[float]]:
    j1 = -math.degrees(math.atan2(y, x)) if (x or y) else (seed[0] if seed else 0.0)
    lo1, hi1 = LIMITS[1]
    if not lo1 <= j1 <= hi1:
        return []
    radius = math.hypot(x, y)
    j6 = float(seed[5]) if seed and len(seed) > 5 else 0.0
    sols = []
    for j2, j3, j5 in _solve_planar(radius, z, phi):
        if (LIMITS[2][0] <= j2 <= LIMITS[2][1] and LIMITS[3][0] <= j3 <= LIMITS[3][1]
                and LIMITS[5][0] <= j5 <= LIMITS[5][1]):
            sols.append([j1, j2, j3, 0.0, j5, j6])
    if seed and len(seed) >= 5:
        sols.sort(key=lambda a: sum(abs(a[i] - float(seed[i])) for i in (0, 1, 2, 4)))
    return sols


def reachable(x: float, y: float, z: float, max_tilt: float = 0.0) -> bool:
    return bool(solve(x, y, z, max_tilt=max_tilt))
