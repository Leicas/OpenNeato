"""Tests for the accumulated LIDAR map: what is merged, and what is refused.

Run from the repository root, no Home Assistant needed:

    python -m unittest discover -s tests/ha -v
"""

from __future__ import annotations

import importlib.util
import pathlib
import sys
import unittest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import sim_home  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "openneato_lidar_mapper", HERE.parents[1] / "custom_components" / "openneato" / "lidar_mapper.py"
)
lm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lm)

# The robot's zero when it starts on the dock, in the simulated ground floor
DOCK = (0.6, 0.6, 0.0)


def grids(walls, rooms, **kwargs):
    return lm.build_session_grids(sim_home.captures(walls, rooms, **kwargs))


class GroundFloor(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fresh = grids(sim_home.GROUND_WALLS, sim_home.GROUND_ROOMS, origin=DOCK)
        cls.fresh_again = grids(sim_home.GROUND_WALLS, sim_home.GROUND_ROOMS, origin=DOCK, seed=2)
        cls.upstairs = grids(sim_home.UPSTAIRS_WALLS, sim_home.UPSTAIRS_ROOMS, origin=(2.0, 1.0, 0.0))

    def seeded(self) -> "lm.AccumulatedMap":
        acc = lm.AccumulatedMap()
        report = acc.merge_session(*self.fresh, "100.jsonl", None, True)
        self.assertNotIn("rejected", report)
        return acc

    # ── the regression that stopped every fit and merge ──────────────

    def test_a_four_value_guess_is_accepted(self):
        walls, _floor = self.fresh
        near = lm.align_near(walls, walls, (0, 0, 0, 4.0))
        self.assertEqual(near[:3], (0, 0, 0))
        best = lm.best_alignment(walls, walls, (0, 0, 0, 4.0))
        self.assertGreaterEqual(best[3], 0.99)

    # ── scans stamped with the right pose, and with a later one ──────

    def test_fresh_scans_leave_the_floor_clear(self):
        walls, floor = self.fresh
        self.assertLess(lm.floor_on_wall(floor, walls), 0.10)

    def test_stale_scans_turn_the_floor_into_wall_as_cleans_add_up(self):
        # One clean of three-second-old scans still looks like a plan. The
        # misplaced walls land somewhere else each time, though, and against a
        # fixed hit threshold twenty cleans of them fill the floor in. Summed
        # as recorded, with no re-alignment, so the scans are the only cause.
        def summed(scan_age_s: float) -> "lm.AccumulatedMap":
            acc = lm.AccumulatedMap()
            for seed in range(1, 21):
                walls, floor = grids(
                    sim_home.GROUND_WALLS, sim_home.GROUND_ROOMS, scan_age_s=scan_age_s, seed=seed
                )
                for cell, hits in walls.items():
                    acc.walls[cell] = acc.walls.get(cell, 0) + hits
                acc.floor |= floor
            return acc

        fresh, stale = summed(0.0), summed(3.2)
        self.assertLess(fresh.floor_on_wall(), 0.10)
        self.assertTrue(fresh.usable)
        self.assertGreater(stale.floor_on_wall(), lm.MAP_MAX_FLOOR_ON_WALL)
        self.assertFalse(stale.usable)

    def test_a_clean_whose_walls_cross_its_own_floor_is_not_merged(self):
        walls, floor = self.fresh
        smeared = dict(walls)
        for cell in list(floor)[: len(floor) // 2]:
            smeared[cell] = 50
        acc = lm.AccumulatedMap()
        report = acc.merge_session(smeared, floor, "100.jsonl", None, True)
        self.assertEqual(report.get("reason"), "session_smeared")
        self.assertFalse(acc.walls)

    # ── what feeds the map ───────────────────────────────────────────

    def test_a_second_clean_of_the_same_floor_merges(self):
        acc = self.seeded()
        report = acc.merge_session(*self.fresh_again, "200.jsonl", acc.latest_merged(), True)
        self.assertNotIn("rejected", report)
        self.assertEqual(acc.sessions, 2)
        self.assertTrue(acc.usable)
        self.assertEqual(acc.alignment_of("200.jsonl.hs")[1], "merged")

    def test_the_merged_guess_can_be_used_again(self):
        # merge_session stores four values; the next clean is fitted near them
        acc = self.seeded()
        acc.merge_session(*self.fresh_again, "200.jsonl", acc.latest_merged(), True)
        self.assertEqual(len(acc.latest_merged()), 4)
        report = acc.merge_session(*self.fresh, "300.jsonl", acc.latest_merged(), True)
        self.assertNotIn("rejected", report)

    def test_another_storey_is_not_merged(self):
        acc = self.seeded()
        before = dict(acc.walls)
        report = acc.merge_session(*self.upstairs, "200.jsonl", acc.latest_merged(), False)
        self.assertTrue(report.get("rejected"), report)
        self.assertIn(report.get("reason"), ("low_overlap", "floor_on_walls"))
        self.assertEqual(acc.walls, before)
        self.assertIsNone(acc.alignment_of("200.jsonl"))

    def test_a_map_is_not_started_away_from_the_dock(self):
        acc = lm.AccumulatedMap()
        report = acc.merge_session(*self.upstairs, "100.jsonl", None, False)
        self.assertEqual(report.get("reason"), "seed_needs_dock")
        self.assertFalse(acc.walls)

    # ── a map that has stopped being a plan ──────────────────────────

    def blob(self) -> "lm.AccumulatedMap":
        acc = self.seeded()
        for cell in acc.floor:
            acc.walls[cell] = acc.walls.get(cell, 0) + 50
        return acc

    def test_a_map_whose_floor_is_wall_is_unusable(self):
        acc = self.blob()
        self.assertGreater(acc.floor_on_wall(), lm.MAP_MAX_FLOOR_ON_WALL)
        self.assertFalse(acc.usable)

    def test_an_unusable_map_is_not_added_to_from_off_the_dock(self):
        acc = self.blob()
        cells = len(acc.walls)
        report = acc.merge_session(*self.upstairs, "200.jsonl", acc.latest_merged(), False)
        self.assertEqual(report.get("reason"), "map_unusable")
        self.assertEqual(len(acc.walls), cells)

    def test_a_docked_clean_replaces_an_unusable_map(self):
        acc = self.blob()
        report = acc.merge_session(*self.fresh_again, "200.jsonl", acc.latest_merged(), True)
        self.assertTrue(report.get("rebuilt"))
        self.assertNotIn("rejected", report)
        self.assertEqual(acc.sessions, 1)
        self.assertTrue(acc.usable)
        self.assertIsNone(acc.alignment_of("100.jsonl"))

    def test_an_empty_map_is_not_usable(self):
        self.assertFalse(lm.AccumulatedMap().usable)


if __name__ == "__main__":
    unittest.main()
