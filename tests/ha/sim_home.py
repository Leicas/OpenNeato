"""A small simulated home for the LIDAR mapper tests.

Axis-parallel walls, a robot that laps each room and then mows it in rows, and
a 360-beam scan cast from wherever the robot is. Enough to tell a plan from a smear: the tests
compare scans stamped with the pose they were read at against scans stamped
with a later pose, which is what the bridge's cached /api/lidar handed the
integration.
"""

from __future__ import annotations

import math
import random

MAX_RANGE_M = 3.5
SPEED_M_S = 0.25
SAMPLE_EVERY_S = 4.0
ROW_SPACING_M = 0.3
WALL_CLEARANCE_M = 0.3

Segment = tuple[float, float, float, float]
Room = tuple[float, float, float, float]


def box(x0: float, y0: float, x1: float, y1: float) -> list[Segment]:
    return [(x0, y0, x1, y0), (x1, y0, x1, y1), (x1, y1, x0, y1), (x0, y1, x0, y0)]


# Ground floor: 10 x 6 m, a partition at x = 4 with a door, another at y = 3.5
# on the right-hand side with a door.
GROUND_WALLS: list[Segment] = box(0, 0, 10, 6) + [
    (4, 0, 4, 2.0), (4, 3.0, 4, 6),
    (4, 3.5, 6.5, 3.5), (7.5, 3.5, 10, 3.5),
]
GROUND_ROOMS: list[Room] = [(0, 0, 4, 6), (4, 0, 10, 3.5), (4, 3.5, 10, 6)]

# Upstairs: a different footprint and different partitions.
UPSTAIRS_WALLS: list[Segment] = box(0, 0, 4.3, 7) + [
    (0, 2.6, 1.6, 2.6), (2.6, 2.6, 4.3, 2.6),
    (2.1, 2.6, 2.1, 4.4), (2.1, 5.4, 2.1, 7),
]
UPSTAIRS_ROOMS: list[Room] = [(0, 0, 4.3, 2.6), (0, 2.6, 2.1, 7), (2.1, 2.6, 4.3, 7)]


def _cast(x: float, y: float, direction: float, walls: list[Segment]) -> float | None:
    """Distance to the nearest wall along a ray, or None beyond range."""
    dx, dy = math.cos(direction), math.sin(direction)
    best = None
    for x0, y0, x1, y1 in walls:
        if x0 == x1:
            if abs(dx) < 1e-9:
                continue
            t = (x0 - x) / dx
            hit = y + t * dy
            if t <= 0 or not min(y0, y1) <= hit <= max(y0, y1):
                continue
        else:
            if abs(dy) < 1e-9:
                continue
            t = (y0 - y) / dy
            hit = x + t * dx
            if t <= 0 or not min(x0, x1) <= hit <= max(x0, x1):
                continue
        if best is None or t < best:
            best = t
    return best if best is not None and best <= MAX_RANGE_M else None


def scan(x: float, y: float, theta_deg: float, walls: list[Segment], rng: random.Random) -> list[tuple[int, int]]:
    """One 360-beam scan as (angle_deg, dist_mm), with a centimetre of noise."""
    points = []
    for angle in range(360):
        dist = _cast(x, y, math.radians(theta_deg + angle), walls)
        if dist is not None:
            points.append((angle, round((dist + rng.uniform(-0.01, 0.01)) * 1000)))
    return points


def _room_waypoints(room: Room, rng: random.Random) -> list[tuple[float, float]]:
    """A lap of the room's edge, then rows across it one way or the other."""
    x0, y0, x1, y1 = room
    x0, y0, x1, y1 = x0 + WALL_CLEARANCE_M, y0 + WALL_CLEARANCE_M, x1 - WALL_CLEARANCE_M, y1 - WALL_CLEARANCE_M
    points = [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]
    forward = True
    if rng.random() < 0.5:
        y = y0
        while y <= y1 + 1e-9:
            points += [(x0, y), (x1, y)] if forward else [(x1, y), (x0, y)]
            forward = not forward
            y += ROW_SPACING_M
    else:
        x = x0
        while x <= x1 + 1e-9:
            points += [(x, y0), (x, y1)] if forward else [(x, y1), (x, y0)]
            forward = not forward
            x += ROW_SPACING_M
    return points


def drive(rooms: list[Room], rng: random.Random) -> list[tuple[float, float, float, float]]:
    """Poses (x, y, theta_deg, t) every 0.1 s along a clean of every room.

    The robot turns on the spot at 90 degrees a second before each leg. The hop
    from one room to the next is taken as a jump, as if it had crossed the
    doorway between two samples: the tests care about where scans are stamped,
    not about path planning.
    """
    poses: list[tuple[float, float, float, float]] = []
    t = 0.0
    for room in rooms:
        waypoints = _room_waypoints(room, rng)
        for (ax, ay), (bx, by) in zip(waypoints, waypoints[1:]):
            length = math.hypot(bx - ax, by - ay)
            if length == 0:
                continue
            theta = math.degrees(math.atan2(by - ay, bx - ax))
            if poses:
                turn = (theta - poses[-1][2] + 180.0) % 360.0 - 180.0
                for _ in range(int(abs(turn) / 9.0)):
                    poses.append((ax, ay, poses[-1][2] + math.copysign(9.0, turn), t))
                    t += 0.1
            steps = max(1, round(length / (SPEED_M_S * 0.1)))
            for i in range(steps):
                f = i / steps
                poses.append((ax + (bx - ax) * f, ay + (by - ay) * f, theta, t))
                t += 0.1
    return poses


def captures(
    walls: list[Segment],
    rooms: list[Room],
    scan_age_s: float = 0.0,
    origin: tuple[float, float, float] = (0.0, 0.0, 0.0),
    seed: int = 1,
) -> list[tuple[float, float, float, list[tuple[int, int]]]]:
    """What the runner collects over one clean: (x, y, theta, points).

    `scan_age_s` is how old each scan is when it is stamped with a pose: 0 for
    a scan read at that pose, about 3 for the bridge's cached one. `origin` is
    the robot's zero in the home, (x, y, theta_deg): poses are reported
    relative to it, as the robot reports them relative to where it started.
    """
    rng = random.Random(seed)
    poses = drive(rooms, rng)
    per_sample = round(SAMPLE_EVERY_S / 0.1)
    lag = round(scan_age_s / 0.1)
    ox, oy, otheta = origin
    cos_o, sin_o = math.cos(math.radians(-otheta)), math.sin(math.radians(-otheta))
    out = []
    for i in range(lag + rng.randrange(per_sample), len(poses), per_sample):
        x, y, theta, _t = poses[i]
        sx, sy, stheta, _st = poses[i - lag]
        points = scan(sx, sy, stheta, walls, rng)
        rx, ry = x - ox, y - oy
        out.append((rx * cos_o - ry * sin_o, rx * sin_o + ry * cos_o, theta - otheta, points))
    return out
