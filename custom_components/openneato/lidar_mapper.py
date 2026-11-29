"""Build a floor plan from the robot's LIDAR, one cleaning at a time.

Nothing here needs a firmware change. Two endpoints already carry everything
required, and they share a clock:

    POST /api/serial?cmd=GetRobotPos Smooth
        -> Robot Smooth pose: X=.., Y=.., Theta=.., Time=..
    GET  /api/lidar
        -> 360 x {angle, dist (mm), intensity, error}

`Time` is the same clock as the `ts` in session JSONL files, so a scan can be
tied to the recorded path with no wall-clock synchronisation.

Beam geometry, measured rather than assumed (95.3% of returns agree, against
60% for the next-best candidate):

    wx = x + d * cos(radians(angle + theta))
    wy = y + d * sin(radians(angle + theta))

Two things make this survive across sessions:

* **Re-alignment before merging.** The robot's world frame is anchored on the
  dock and can rotate -- a TestMode cycle was observed to turn it by exactly
  90 degrees. Merging a rotated session into the accumulated grid would ruin
  it, so every new session is first fitted to the stored map over the four
  quarter turns plus a translation.
* **Orientation locked to the walls, not the dock.** The straightening angle
  is derived from the walls themselves, so the map always comes out the same
  way up even if the robot's frame moves under it. It is reported as a *view*
  rotation: the plan itself stays in the robot's frame, because that is the
  frame the path and coverage are drawn in.
"""

from __future__ import annotations

import io
import logging
import math
from typing import Any, Iterable

from PIL import Image, ImageDraw

_LOGGER = logging.getLogger(__name__)

CELL_M = 0.05                # grid resolution
MAX_RANGE_M = 3.5            # returns beyond this are noisy and grazing
WALL_MIN_HITS = 12           # independent returns before a cell counts as wall.
                             # ⚠ Fixed on purpose, but it does NOT hold as
                             # cleanings accumulate: measured here, one session
                             # gave 2349 confident cells and two gave 3273, and
                             # the plan visibly coarsened. Scaling it linearly
                             # with the session count was tried and is wrong --
                             # it assumes every cell is re-seen every session,
                             # which partial coverage contradicts, and it
                             # collapses the map to 198 cells by five sessions.
                             # Re-tune from data once several sessions exist.
                             # Swept over the stored map: at 5 a wall is a
                             # 3571-cell smear, at 20 it thins until it breaks
                             # into pieces. 12 is where the outline is still
                             # continuous but no longer blobby.
ROBOT_RADIUS_M = 0.165       # Botvac D6, for stamping visited floor
RENDER_PX_PER_M = 100
RENDER_PAD_M = 0.3

# The map carries exactly three states, and the palette says so plainly:
# black is wall, blue is cleaned floor, and whatever is neither — the gaps in
# the card's lattice and everything outside the plan — is the empty white the
# card paints underneath. Nothing here is a tint or a blend; keep it that way,
# because the whole point is that a glance tells you which of the three a
# square is.
WALL_RGBA = (0, 0, 0, 255)            # black — wall

# Wall straightening.
#
# A cleaning is one pass, and the robot's own pose drifts over it, so a wall
# arrives as a band of cells 15-20 cm wide rather than a line. Drawing the
# cells raw gives the thick blobby outline the map used to have. Fitting
# axis-parallel runs in the straightened frame and collapsing each band to a
# single line is what produces a plan that reads like a drawn one.

# Cap the accumulated grid so a runaway sensor cannot grow it without bound.
MAX_GRID_CELLS = 200_000

# How much of a new session's walls must coincide with the stored map before
# it is trusted enough to merge. Measured separation on real data: an
# identical run scores 99%, a run rotated a quarter turn and shifted still
# scores 95%, while a shape that is not this home (a filled disc) reaches
# only 35%. Anything below this is far more likely to be a bad fit than a
# genuine discovery, and merging it would corrupt the accumulated map.
MERGE_MIN_OVERLAP = 0.55
# A fit near the last clean's alignment is kept unless another fits better
# than this (see best_alignment).
PREFER_NEAR_MARGIN = 0.05
# Small turns tried on top of the quarter turn, about the robot's zero (the
# dock), so a long clean does not drift off the walls at one end
FINE_TURN_MAX_DEG = 4.0
FINE_TURN_STEP_DEG = 0.5

# A plan is walls round the floor the robot drove on, and the robot cannot
# drive through a wall. So the share of driven floor that is also confident
# wall says whether a grid is a plan at all, whatever it scored on overlap.
#
# The overlap score cannot say it: it is the share of a clean's wall cells that
# land on *any* cell the map has ever seen hit, and once a map has gone wrong
# nearly every cell has been. On the map this was written against (30 cleans,
# 35158 cells hit, 20750 of them confident walls against 16297 floor cells),
# 97% of the driven floor was wall, the plan drew as one solid blob, and a
# bare 4.3 x 7 m rectangle fitted it with an overlap of 1.00.
#
# Simulated on a 10 x 6 m home with scans read at the pose they are stamped
# with, the share stays under 10% (see tests/ha/test_lidar_mapper.py).
MAP_MAX_FLOOR_ON_WALL = 0.35     # above this the accumulated map is not a plan
MERGE_MAX_FLOOR_ON_WALL = 0.30   # above this a clean does not belong on the map


# ── geometry ────────────────────────────────────────────────────────


def project_scan(
    x: float, y: float, theta_deg: float, points: Iterable[tuple[int, int]]
) -> list[tuple[int, int]]:
    """Return the grid cells hit by one scan, in the robot's world frame.

    `points` is (angle_deg, dist_mm). The heading is folded in with the
    angle-addition identity so the inner loop carries no trigonometry.
    """
    tr = math.radians(theta_deg)
    ct, st = math.cos(tr), math.sin(tr)
    inv = 1.0 / CELL_M
    out: list[tuple[int, int]] = []
    for angle, dist_mm in points:
        if not 0 < dist_mm <= MAX_RANGE_M * 1000:
            continue
        d = dist_mm / 1000.0
        ar = math.radians(angle)
        c, s = math.cos(ar), math.sin(ar)
        wx = x + d * (c * ct - s * st)
        wy = y + d * (s * ct + c * st)
        out.append((math.floor(wx * inv), math.floor(wy * inv)))
    return out


def stamp_floor(x: float, y: float) -> list[tuple[int, int]]:
    """Grid cells covered by the robot's footprint at a pose."""
    inv = 1.0 / CELL_M
    r = math.ceil(ROBOT_RADIUS_M * inv)
    cx, cy = round(x * inv), round(y * inv)
    return [
        (cx + dx, cy + dy)
        for dx in range(-r, r + 1)
        for dy in range(-r, r + 1)
        if dx * dx + dy * dy <= r * r
    ]


def _rotate_cells(cells: Iterable[tuple[int, int]], quarter: int) -> list[tuple[int, int]]:
    """Rotate integer cell coordinates by a multiple of 90 degrees."""
    q = quarter % 4
    if q == 0:
        return list(cells)
    if q == 1:
        return [(-cy, cx) for cx, cy in cells]
    if q == 2:
        return [(-cx, -cy) for cx, cy in cells]
    return [(cy, -cx) for cx, cy in cells]


def transform_cells(
    cells: Iterable[tuple[int, int]], align: tuple[float, ...]
) -> list[tuple[int, int]]:
    """Cells moved by an alignment: (quarter, dx, dy) or (quarter, dx, dy, deg).

    The quarter turn first, then the small turn, both about the robot's zero,
    then the shift in cells.
    """
    quarter, dx, dy = int(align[0]), int(align[1]), int(align[2])
    deg = float(align[3]) if len(align) > 3 else 0.0
    turned = _rotate_cells(cells, quarter)
    if deg:
        c, s = math.cos(math.radians(deg)), math.sin(math.radians(deg))
        turned = [(round(cx * c - cy * s), round(cx * s + cy * c)) for cx, cy in turned]
    return [(cx + dx, cy + dy) for cx, cy in turned]


def anchored_alignment(
    new_walls: dict[tuple[int, int], int],
    ref_walls: dict[tuple[int, int], int],
    dock: tuple[float, float],
    guess: tuple[int, int, int] | None = None,
) -> tuple[int, int, int, float, float]:
    """Fit a clean that started on the dock: the dock sets the shift.

    The robot's zero is where it started, the dock, which is the same place
    on the map every clean. So the shift is the dock's, learnt from earlier
    cleans; the walls only decide the quarter turn (which they are good at)
    and a small turn on top. Returns (quarter, dx, dy, deg, overlap).
    """
    if not ref_walls or not new_walls:
        return 0, 0, 0, 0.0, 0.0
    quarter = best_alignment(new_walls, ref_walls, guess)[0]
    dx, dy = round(dock[0]), round(dock[1])
    ref = set(ref_walls)
    best = (quarter, dx, dy, 0.0, -1.0)
    steps = int(FINE_TURN_MAX_DEG / FINE_TURN_STEP_DEG)
    # Smallest turns first, so a tie keeps the straighter answer
    for step in sorted(range(-steps, steps + 1), key=abs):
        deg = step * FINE_TURN_STEP_DEG
        moved = transform_cells(new_walls, (quarter, dx, dy, deg))
        score = sum(1 for cell in moved if cell in ref) / min(len(moved), len(ref))
        if score > best[4]:
            best = (quarter, dx, dy, deg, score)
    return best


def run_key(name: str) -> str:
    """A clean's key: its file name without .jsonl or .hs.

    The bridge records a clean as <start>.jsonl and, once it ends, compresses
    it to <start>.jsonl.hs, so the same clean goes by both names.
    """
    for suffix in (".hs", ".jsonl"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
    return name


def align_near(
    new_walls: dict[tuple[int, int], int],
    ref_walls: dict[tuple[int, int], int],
    guess: tuple[int, int, int],
    search_cells: int = 12,
) -> tuple[int, int, int, float]:
    """Fit a session's walls onto the map close to a known alignment.

    Only the guess's quarter turn, and shifts within search_cells of its
    shift. Returns (quarter, dx, dy, overlap), scored as align_to_reference
    scores.
    """
    if not ref_walls or not new_walls:
        return 0, 0, 0, 0.0
    # A stored alignment is (quarter, dx, dy) or (quarter, dx, dy, deg); only
    # the first three are searched round. Unpacking all of it raised on every
    # four-value guess, which is every guess since merges started storing the
    # small turn: no clean was fitted or merged from then on.
    quarter, gx, gy = (int(v) for v in guess[:3])
    ref = set(ref_walls)
    rotated = _rotate_cells(new_walls, quarter)
    best = (quarter, gx, gy, -1.0)
    for dx in range(gx - search_cells, gx + search_cells + 1):
        for dy in range(gy - search_cells, gy + search_cells + 1):
            hit = sum(1 for cx, cy in rotated if (cx + dx, cy + dy) in ref)
            score = hit / min(len(rotated), len(ref))
            if score > best[3]:
                best = (quarter, dx, dy, score)
    return best


def best_alignment(
    new_walls: dict[tuple[int, int], int],
    ref_walls: dict[tuple[int, int], int],
    guess: tuple[int, int, int] | None = None,
) -> tuple[int, int, int, float]:
    """Fit a session's walls onto the map, preferring a fit near the guess.

    A few walls can match a small patch of the map almost anywhere, with an
    overlap score that looks excellent: one clean's first scans fitted at 0
    degrees and (17, 39) cells with 99% overlap, when the right fit was 90
    degrees and (3, 2) cells. The robot's frame stays the same from clean to
    clean, so a fit near the last clean's alignment wins unless another fits
    clearly better.
    """
    best = align_to_reference(new_walls, ref_walls)
    if guess is not None:
        near = align_near(new_walls, ref_walls, guess)
        if near[3] >= MERGE_MIN_OVERLAP and near[3] >= best[3] - PREFER_NEAR_MARGIN:
            return near
    return best


def align_to_reference(
    new_walls: dict[tuple[int, int], int],
    ref_walls: dict[tuple[int, int], int],
    search_cells: int = 8,
) -> tuple[int, int, int, float]:
    """Fit a new session's walls onto the accumulated map.

    Tries the four quarter turns, each with a small translation search, and
    returns (quarter, dx, dy, overlap). Overlap is the share of the new
    session's wall cells that coincide with the reference, so 1.0 is perfect.

    A quarter turn is the only rotation considered on purpose: the frame moves
    because the dock heading reference is re-zeroed, which lands on right
    angles, and searching arbitrary angles would invite false matches.
    """
    if not ref_walls or not new_walls:
        return 0, 0, 0, 0.0

    ref = set(ref_walls)
    fcx = sum(c[0] for c in ref) / len(ref)
    fcy = sum(c[1] for c in ref) / len(ref)
    best = (0, 0, 0, -1.0)
    for quarter in range(4):
        rotated = _rotate_cells(new_walls, quarter)
        rcx = sum(c[0] for c in rotated) / len(rotated)
        rcy = sum(c[1] for c in rotated) / len(rotated)
        # Two seeds, because either can be the wrong guess:
        #   (0, 0)   the dock has not moved, which is the usual case;
        #   centroid the dock has moved, or the frame origin shifted.
        # Centroid alone fails when one map is a small off-centre piece of the
        # other, since their centres of mass are then nowhere near each other.
        seeds = {(0, 0), (round(fcx - rcx), round(fcy - rcy))}
        for sx, sy in seeds:
            for dx in range(sx - search_cells, sx + search_cells + 1):
                for dy in range(sy - search_cells, sy + search_cells + 1):
                    hit = 0
                    for cx, cy in rotated:
                        if (cx + dx, cy + dy) in ref:
                            hit += 1
                    # Score against the smaller of the two maps. Dividing by
                    # the new session would punish it for covering ground the
                    # stored map has never seen -- a short run recorded first
                    # would then reject every full clean that followed, and
                    # the map could never grow past what it first happened
                    # to see.
                    score = hit / min(len(rotated), len(ref))
                    if score > best[3]:
                        best = (quarter, dx, dy, score)
    return best


def floor_on_wall(
    floor: Iterable[tuple[int, int]],
    walls: dict[tuple[int, int], int],
    min_hits: int = WALL_MIN_HITS,
) -> float:
    """Share of driven floor cells that are also confident wall cells.

    Near zero for a plan, since the robot does not drive through walls. High
    when scans were projected from the wrong place, when a clean was merged
    out of line, or when the clean is of somewhere else (another storey).
    """
    cells = floor if isinstance(floor, (set, frozenset)) else set(floor)
    if not cells:
        return 0.0
    return sum(1 for cell in cells if walls.get(cell, 0) >= min_hits) / len(cells)


def manhattan_angle(cells: Iterable[tuple[int, int]]) -> float:
    """Angle, in degrees, between the walls and the axes.

    Assumes a broadly rectangular home: the right angle is the one that makes
    wall cells share an x or a y coordinate as much as possible, because a
    wall collapses into a single histogram bin only when axis-parallel.
    Returns a value in (-45, 45].
    """
    pts = [(cx * CELL_M, cy * CELL_M) for cx, cy in cells]
    if len(pts) < 20:
        return 0.0

    def peakiness(deg: float) -> float:
        r = math.radians(deg)
        c, s = math.cos(r), math.sin(r)
        hx: dict[int, int] = {}
        hy: dict[int, int] = {}
        inv = 1.0 / CELL_M
        for x, y in pts:
            bx = round((x * c - y * s) * inv)
            by = round((x * s + y * c) * inv)
            hx[bx] = hx.get(bx, 0) + 1
            hy[by] = hy.get(by, 0) + 1
        return sum(n * n for n in hx.values()) + sum(n * n for n in hy.values())

    coarse = max(range(90), key=lambda d: peakiness(float(d)))
    best = max(
        (coarse + i * 0.05 for i in range(-20, 21)),
        key=peakiness,
    )
    # A rectangle repeats every quarter turn; report the smallest correction.
    return best - 90.0 if best > 45.0 else best


# ── rendering ───────────────────────────────────────────────────────






def render_plan(
    walls: dict[tuple[int, int], int],
    floor: set[tuple[int, int]],
    px_per_m: int = RENDER_PX_PER_M,
) -> tuple[bytes, dict[str, float]] | None:
    """Draw the plan in the robot's frame; return (png, calibration).

    Walls are solid, the traversed interior gets a faint tint, and everything
    else stays transparent so the card's coverage and path read on top. The
    calibration is exact rather than fitted: the image is drawn in world
    coordinates, so its bottom-left corner *is* the origin.
    """
    cal = plan_calibration(walls, floor, px_per_m)
    if cal is None:
        return None
    wall_cells = {c for c, n in walls.items() if n >= WALL_MIN_HITS}
    min_x, min_y = cal["origin_x"], cal["origin_y"]
    width, height = cal["width"], cal["height"]
    max_y = min_y + height / px_per_m

    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    step = CELL_M * px_per_m

    def box(cx: int, cy: int):
        # World Y grows up, image rows grow down.
        x0 = (cx * CELL_M - min_x) * px_per_m
        y0 = (max_y - (cy + 1) * CELL_M) * px_per_m
        return [x0, y0, x0 + step, y0 + step]

    # Walls only — the floor is deliberately left out.
    #
    # The card fills the floor itself, square by square, as the replay runs:
    # a square is empty until the robot has been over it, and then it is blue.
    # Painting the accumulated floor here would blue the whole map in before
    # the replay even starts and there would be nothing left to watch.
    #
    # Walls as solid cells.
    #
    # The lattice of small squares the plan is meant to read as is NOT applied
    # here: the card rescales this image by a fractional factor and turns it a
    # couple of degrees to straighten it against the walls, and either of
    # those resamples a fine lattice into ragged clumps. The card screens the
    # lattice on afterwards, in whole device pixels. Keep these cells solid.
    #
    # Fitting straight segments instead was built and dropped: it draws a
    # tidier plan on paper, but one pass of LIDAR has nowhere near the
    # coverage to close a rectilinear outline, so what came out read as
    # scattered strokes.
    for cx, cy in wall_cells:
        draw.rectangle(box(cx, cy), fill=WALL_RGBA)

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue(), cal


def plan_calibration(
    walls: dict[tuple[int, int], int],
    floor: set[tuple[int, int]],
    px_per_m: int = RENDER_PX_PER_M,
) -> dict[str, float] | None:
    """World-to-pixel mapping the rendered plan will use.

    Split out from the drawing so the card can be told where the plan sits
    without paying for a render. Exact rather than fitted: the image is laid
    out in world coordinates, so its bottom-left corner *is* the origin.
    """
    wall_cells = {c for c, n in walls.items() if n >= WALL_MIN_HITS}
    if not wall_cells:
        return None

    cells = wall_cells | floor
    min_x = min(c[0] for c in cells) * CELL_M - RENDER_PAD_M
    max_x = (max(c[0] for c in cells) + 1) * CELL_M + RENDER_PAD_M
    min_y = min(c[1] for c in cells) * CELL_M - RENDER_PAD_M
    max_y = (max(c[1] for c in cells) + 1) * CELL_M + RENDER_PAD_M

    width = max(1, round((max_x - min_x) * px_per_m))
    height = max(1, round((max_y - min_y) * px_per_m))
    if width > 4096 or height > 4096:
        _LOGGER.warning("Generated plan too large (%dx%d); skipping", width, height)
        return None
    return {
        "scale": float(px_per_m),
        "origin_x": round(min_x, 3),
        "origin_y": round(min_y, 3),
        "width": width,
        "height": height,
        "wall_cells": len(wall_cells),
        "floor_cells": len(floor),
    }


# ── accumulation across sessions ────────────────────────────────────


class AccumulatedMap:
    """Wall hit counts and traversed floor, persisted between cleanings."""

    def __init__(self, data: dict[str, Any] | None = None) -> None:
        data = data or {}
        self.walls: dict[tuple[int, int], int] = {
            _key(k): v for k, v in (data.get("walls") or {}).items()
        }
        self.floor: set[tuple[int, int]] = {
            _key(k) for k in (data.get("floor") or [])
        }
        self.sessions: int = int(data.get("sessions", 0))
        # Quarter turn that puts the reference map the right way up, kept so
        # the orientation cannot flip between renders.
        self.quarter_lock: int = int(data.get("quarter_lock", 0))
        # Each clean's alignment onto the map, keyed by run_key(), so the
        # replay is drawn in the map's frame and not the robot's frame of the
        # day (a quarter turn round, or shifted, after the robot re-zeroes).
        #   merged  the clean was merged into the map with this alignment
        #   fitted  the clean was not merged; this is its own fit from its scans
        # Stored oldest first. Earlier versions stored a bare [q, dx, dy]
        # under the file name; those were all merged.
        self.alignments: dict[str, dict[str, Any]] = {}
        for name, value in (data.get("alignments") or {}).items():
            if isinstance(value, dict):
                self.alignments[run_key(name)] = {"align": tuple(value["align"]), "kind": value["kind"]}
            else:
                self.alignments[run_key(name)] = {"align": tuple(value), "kind": "merged"}
        # Where the dock is on the map, as the shift of a clean that started on
        # it (the robot's zero is the dock): a running average of the merged
        # shifts of cleans that started docked. None until one has.
        dock = data.get("dock")
        self.dock: dict[str, float] | None = dict(dock) if dock else None

    def floor_on_wall(self) -> float:
        """Share of the map's driven floor that is also confident wall."""
        return floor_on_wall(self.floor, self.walls)

    @property
    def usable(self) -> bool:
        """Whether the grid is a plan: it has walls, and the floor is not wall.

        An unusable map is neither drawn nor fitted against nor added to; the
        next clean that starts on the dock replaces it (see merge_session).
        """
        return bool(self.walls) and self.floor_on_wall() <= MAP_MAX_FLOOR_ON_WALL

    def reset(self) -> None:
        """Forget everything, so the next docked clean starts a new map."""
        self.walls = {}
        self.floor = set()
        self.sessions = 0
        self.quarter_lock = 0
        self.alignments = {}
        self.dock = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "walls": {f"{cx},{cy}": n for (cx, cy), n in self.walls.items()},
            "floor": [f"{cx},{cy}" for cx, cy in self.floor],
            "sessions": self.sessions,
            "quarter_lock": self.quarter_lock,
            "alignments": {
                k: {"align": list(v["align"]), "kind": v["kind"]} for k, v in self.alignments.items()
            },
            "dock": self.dock,
        }

    def dock_shift(self) -> tuple[float, float] | None:
        """The dock's shift: learnt from docked starts, else the merged cleans' average.

        Before any clean is known to have started docked, the average of the
        stored merged shifts stands in; almost every clean starts on the dock.
        """
        if self.dock:
            return self.dock["dx"], self.dock["dy"]
        merged = [r["align"] for r in self.alignments.values() if r["kind"] == "merged"]
        if not merged:
            return None
        return sum(a[1] for a in merged) / len(merged), sum(a[2] for a in merged) / len(merged)

    def learn_dock(self, dx: float, dy: float) -> None:
        """Fold one docked start's merged shift into the dock's average."""
        n = int(self.dock["n"]) if self.dock else 0
        old_dx, old_dy = (self.dock["dx"], self.dock["dy"]) if self.dock else (0.0, 0.0)
        self.dock = {
            "dx": (old_dx * n + dx) / (n + 1),
            "dy": (old_dy * n + dy) / (n + 1),
            "n": n + 1,
        }

    def record(self, session_name: str, align: tuple[int, int, int], kind: str) -> None:
        """Store a clean's alignment; the newest record goes last."""
        key = run_key(session_name)
        self.alignments.pop(key, None)
        self.alignments[key] = {"align": tuple(align), "kind": kind}

    def alignment_of(self, session_name: str) -> tuple[tuple[int, int, int], str] | None:
        """A clean's own alignment and its kind, if it has one."""
        found = self.alignments.get(run_key(session_name))
        return (found["align"], found["kind"]) if found else None

    def latest_merged(self) -> tuple[int, int, int] | None:
        """The alignment of the clean most recently merged into the map."""
        for record in reversed(self.alignments.values()):
            if record["kind"] == "merged":
                return record["align"]
        return None

    def merge_session(
        self,
        walls: dict[tuple[int, int], int],
        floor: set[tuple[int, int]],
        session_name: str | None = None,
        guess: tuple[int, int, int] | None = None,
        docked: bool = False,
    ) -> dict[str, Any]:
        """Fold one cleaning into the accumulated map, re-aligning it first.

        guess is the last merged clean's alignment, which a fit near it is
        preferred to (see best_alignment). A clean that started docked, once
        the dock's place is known, takes its shift from the dock instead
        (see anchored_alignment).
        """
        report: dict[str, Any] = {"session_walls": len(walls), "realigned": False}
        quarter, dx, dy, deg = 0, 0, 0, 0.0

        def refuse(reason: str, message: str, *args: Any) -> dict[str, Any]:
            report["rejected"] = True
            report["reason"] = reason
            _LOGGER.warning("LIDAR map: " + message + "; not merging this clean", *args)
            return report

        # The clean's own scans against its own floor, before the map is
        # involved at all: walls laid across the floor the robot drove on mean
        # the scans were not taken where the poses say (a stale scan paired
        # with a fresh pose does exactly this).
        smear = floor_on_wall(floor, walls)
        report["session_floor_on_wall"] = round(smear, 3)
        if smear > MERGE_MAX_FLOOR_ON_WALL:
            return refuse(
                "session_smeared",
                "%.0f%% of the floor this clean drove on is wall in its own scans",
                100 * smear,
            )

        if self.walls and not self.usable:
            if not docked:
                return refuse(
                    "map_unusable",
                    "the stored map is not a plan (%.0f%% of its floor is wall) and "
                    "only a clean that starts on the dock can replace it",
                    100 * self.floor_on_wall(),
                )
            _LOGGER.warning(
                "LIDAR map: the stored map is not a plan (%.0f%% of its floor is wall, "
                "%d cleans); starting a new one from this clean",
                100 * self.floor_on_wall(), self.sessions,
            )
            report["rebuilt"] = True
            self.reset()

        if not self.walls and not docked:
            # The first clean fixes the map's frame, and every later docked
            # clean is anchored on the dock in it. A clean started elsewhere
            # (carried upstairs, say) must not be what the map is built on.
            return refuse(
                "seed_needs_dock",
                "there is no map yet and this clean did not start on the dock",
            )

        if self.walls:
            dock = self.dock_shift() if docked else None
            if dock is not None:
                quarter, dx, dy, deg, overlap = anchored_alignment(walls, self.walls, dock, guess)
            else:
                quarter, dx, dy, overlap = best_alignment(walls, self.walls, guess)
            report.update(quarter=quarter, dx=dx, dy=dy, deg=deg, anchored=dock is not None, overlap=round(overlap, 3))
            if overlap < MERGE_MIN_OVERLAP:
                # Nothing lines up. Rather than corrupt a good map with a bad
                # fit, keep what we have and say so.
                report["rejected"] = True
                report["reason"] = "low_overlap"
                _LOGGER.warning(
                    "LIDAR map: new session only overlaps %.0f%% of the stored "
                    "map; refusing to merge it", 100 * overlap,
                )
                return report
            if quarter or dx or dy or deg:
                report["realigned"] = True
                _LOGGER.info(
                    "LIDAR map: session re-aligned by %.1f deg and (%d, %d) cells "
                    "before merging (%.0f%% overlap%s)",
                    quarter * 90 + deg, dx, dy, 100 * overlap, ", shift from the dock" if dock is not None else "",
                )
            align = (quarter, dx, dy, deg)
            moved: dict[tuple[int, int], int] = {}
            for cell, n in zip(transform_cells(walls, align), walls.values()):
                moved[cell] = moved.get(cell, 0) + n
            walls = moved
            floor = set(transform_cells(floor, align))
            # Overlap alone is not enough (see MAP_MAX_FLOOR_ON_WALL): where
            # the fit puts this clean, did the robot drive through the map's
            # walls? If so the fit is wrong, or this is not the mapped storey.
            crossing = floor_on_wall(floor, self.walls)
            report["floor_on_wall"] = round(crossing, 3)
            if crossing > MERGE_MAX_FLOOR_ON_WALL:
                return refuse(
                    "floor_on_walls",
                    "where it fits (%.0f%% overlap), %.0f%% of the floor this clean "
                    "drove on is wall on the stored map",
                    100 * overlap, 100 * crossing,
                )

        if session_name:
            self.record(session_name, (quarter, dx, dy, deg), "merged")
        if docked:
            self.learn_dock(dx, dy)

        for cell, n in walls.items():
            self.walls[cell] = self.walls.get(cell, 0) + n
        self.floor |= floor
        self.sessions += 1

        if len(self.walls) > MAX_GRID_CELLS:
            # Drop the weakest evidence first; real walls are seen repeatedly.
            keep = sorted(self.walls.items(), key=lambda kv: -kv[1])[:MAX_GRID_CELLS]
            self.walls = dict(keep)
            _LOGGER.warning("LIDAR map: grid capped at %d cells", MAX_GRID_CELLS)

        report["total_walls"] = len(self.walls)
        report["sessions"] = self.sessions
        return report

    def view_rotation(self, user_offset: float = 0.0) -> float:
        """Card rotation that stands the map upright, plus the user's offset.

        The plan itself stays in the robot's frame -- that is the frame the
        path and coverage live in -- so straightening is a property of the
        view, not of the image.
        """
        wall_cells = [c for c, n in self.walls.items() if n >= WALL_MIN_HITS]
        skew = manhattan_angle(wall_cells)
        return round((-skew) + self.quarter_lock * 90 + user_offset, 2) % 360


def _key(raw: str) -> tuple[int, int]:
    cx, _, cy = raw.partition(",")
    return int(cx), int(cy)


# ── runtime ─────────────────────────────────────────────────────────


def build_session_grids(
    captures: list[tuple[float, float, float, list[tuple[int, int]]]]
) -> tuple[dict[tuple[int, int], int], set[tuple[int, int]]]:
    """Turn a run's captures into wall hit counts and traversed floor.

    CPU-bound; call it from the executor.
    """
    walls: dict[tuple[int, int], int] = {}
    floor: set[tuple[int, int]] = set()
    for x, y, theta, points in captures:
        for cell in project_scan(x, y, theta, points):
            walls[cell] = walls.get(cell, 0) + 1
        floor.update(stamp_floor(x, y))
    return walls, floor


def parse_pose(raw: str) -> tuple[float, float, float, float] | None:
    """Parse 'Robot Smooth pose: X=.., Y=.., Theta=.., Time=..'."""
    try:
        body = raw.split("pose:", 1)[1]
    except IndexError:
        return None
    found: dict[str, float] = {}
    for part in body.split(","):
        key, sep, value = part.partition("=")
        if not sep:
            continue
        try:
            found[key.strip().lower()] = float(value.strip())
        except ValueError:
            return None
    if not {"x", "y", "theta", "time"} <= found.keys():
        return None
    return found["x"], found["y"], found["theta"], found["time"]


def scan_points(payload: dict[str, Any]) -> list[tuple[int, int]]:
    """Valid returns from an /api/lidar payload, as (angle, dist_mm)."""
    return [
        (p["angle"], p["dist"])
        for p in payload.get("points", ())
        if p.get("error") == 0 and 0 < p.get("dist", 0) <= MAX_RANGE_M * 1000
    ]
