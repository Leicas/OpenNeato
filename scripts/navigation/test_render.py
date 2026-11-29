import tempfile
import unittest
from pathlib import Path

import numpy as np
from PIL import Image

from scripts.navigation.render import _draw_map, age_map, map_layers, render, render_on_backdrop


def fixture(accepted=True):
    reference = {"id": "ref", "width": 3, "height": 2, "floor_rle": [[2, 1], [1, 5]]}
    run = {"id": "run", "ended_at": "2026-01-02T12:00:00Z", "status": "canceled", "category": 2,
           "width": 3, "height": 2, "floor_rle": [[1, 5], [2, 1]], "run_rle": [[3, 1], [128, 5]]}
    record = {"id": "run", "coverage_eligible": accepted, "registration": {
        "accepted": accepted, "confidence": 0.9, "transform": {"matrix3x3": np.eye(3).tolist()}}}
    return {"reference": reference, "runs": [run]}, {"runs": [record]}


class RenderTests(unittest.TestCase):
    def test_small_map_is_enlarged_to_fill_available_area(self):
        floor = np.ones((40, 60), dtype=np.uint8)
        image = _draw_map(floor, np.zeros_like(floor, dtype=bool), np.full(floor.shape, np.nan), (600, 400))
        self.assertEqual(image.size, (600, 400))

    def test_eink_uses_distinct_solid_grays_without_hatching(self):
        floor = np.ones((3, 4), dtype=np.uint8)
        latest = np.zeros(floor.shape, dtype=bool)
        latest[1, 1] = True
        ages = np.full(floor.shape, 2.0)
        image = _draw_map(floor, latest, ages, (40, 30))
        self.assertEqual(image.mode, "L")
        self.assertEqual(image.getpixel((15, 15)), 146)
        self.assertEqual(image.getpixel((25, 15)), 219)

    def test_age_map_encodes_plan_and_quarter_days(self):
        floor = np.ones((30, 40), dtype=np.uint8)
        floor[0, :] = 2
        latest = np.zeros(floor.shape, dtype=bool)
        latest[10, 10] = True
        ages = np.full(floor.shape, np.nan)
        ages[10, 12] = 8.5
        ages[10, 13] = 400
        image = age_map(floor, latest, ages)
        self.assertEqual(image.size, (40, 30))
        self.assertEqual(image.getpixel((5, 0)), 0)
        self.assertEqual(image.getpixel((5, 5)), 250)
        self.assertEqual(image.getpixel((10, 10)), 10)
        self.assertEqual(image.getpixel((12, 10)), 10 + 34)
        self.assertEqual(image.getpixel((13, 10)), 210)

    def test_age_map_uses_the_surveyed_plan_when_given(self):
        floor = np.ones((4, 6), dtype=np.uint8)
        floor[:, 0] = 2                                   # robot wall, ignored with a plan
        latest = np.zeros(floor.shape, dtype=bool)
        latest[1, 1] = True
        ages = np.full(floor.shape, np.nan)
        ages[1, 4] = 3.0                                  # outside the home on the plan
        plan = np.full((8, 12), 255, dtype=np.uint8)
        plan[:, :8] = 250
        plan[:, 0] = 0
        image = np.asarray(age_map(floor, latest, ages, plan))
        self.assertEqual(image.shape, (8, 12))
        self.assertEqual(image[2, 0], 0)
        self.assertEqual(image[2, 2], 10)
        self.assertEqual(image[0, 4], 250)
        self.assertEqual(image[2, 9], 255)

    def test_floor_cards_split_registered_and_other_cycles(self):
        dataset, analysis = fixture()
        other = dict(dataset["runs"][0], id="up", ended_at="2026-01-03T12:00:00Z")
        dataset["runs"].append(other)
        analysis["runs"].append({"id": "up", "coverage_eligible": False, "registration": {"accepted": False}})
        self.assertEqual(map_layers(dataset, analysis)[3]["id"], "up")
        self.assertEqual(map_layers(dataset, analysis, floor_filter="reference")[3]["id"], "run")
        self.assertEqual(map_layers(dataset, analysis, floor_filter="other")[3]["id"], "up")
        with tempfile.TemporaryDirectory() as temporary:
            result = render(dataset, analysis, temporary)
            self.assertIn("floor-other", result)
            with Image.open(result["ages"]) as image:      # the age layer stays on the mapped floor
                self.assertTrue(image.info["anchor"].startswith("2026-01-02T12:00:00"))

    def test_backdrop_card_paints_passes_on_the_floor_only(self):
        dataset, analysis = fixture()
        layers = map_layers(dataset, analysis, floor_filter="reference")
        backdrop = Image.new("RGB", (60, 40), (250, 250, 250))
        backdrop.paste((172, 172, 172), (0, 0, 60, 6))                   # a wall across the top
        placement = {"scale": 20.0, "theta": 0.0, "tx": 10.0, "ty": 10.0, "flip": 1}
        card = render_on_backdrop(backdrop, placement, layers, "Rez-de-chaussée", width=60)
        self.assertEqual(card.size, (60, 40 + 150))
        self.assertEqual(card.getpixel((30, 2)), (172, 172, 172))        # wall untouched
        self.assertLess(card.getpixel((12, 12))[0], 200)                 # the cycle's cell is tinted
        self.assertEqual(card.getpixel((55, 35)), (250, 250, 250))       # unvisited floor untouched

    def test_rejected_registration_uses_source_not_reference(self):
        dataset, analysis = fixture(False)
        floor, trace, _, _, _, accepted = map_layers(dataset, analysis)
        self.assertFalse(accepted)
        self.assertEqual(floor.tolist(), [[1, 1, 1], [1, 1, 2]])
        self.assertEqual(trace.tolist(), [[True, False, False], [False, False, False]])

    def test_accepted_registration_warps_actual_trace(self):
        dataset, analysis = fixture()
        analysis["runs"][0]["registration"]["transform"]["matrix3x3"][0][2] = 1
        floor, trace, _, _, _, accepted = map_layers(dataset, analysis)
        self.assertTrue(accepted)
        self.assertEqual(floor[0, 0], 2)
        self.assertEqual(trace.tolist(), [[False, True, False], [False, False, False]])

    def test_writes_native_card_sizes_and_valid_pngs(self):
        with tempfile.TemporaryDirectory() as temporary:
            result = render(*fixture(), temporary)
            with Image.open(result["eink"]) as image:
                self.assertEqual(image.size, (680, 300))
                self.assertEqual(image.mode, "L")
            with Image.open(result["latest"]) as image:
                self.assertEqual(image.size, (1200, 800))
                self.assertEqual(image.mode, "RGB")
            with Image.open(result["ages"]) as image:
                self.assertEqual(image.mode, "L")
                self.assertTrue(image.info["anchor"].startswith("2026-01-02T12:00:00"))
            self.assertIn("floor-reference", result)
            self.assertNotIn("floor-other", result)
            self.assertFalse(list(Path(temporary).glob("*.tmp")))

    def test_compact_eink_card_keeps_requested_height(self):
        with tempfile.TemporaryDirectory() as temporary:
            result = render(*fixture(), temporary, eink_size=(680, 220))
            with Image.open(result["eink"]) as image:
                self.assertEqual(image.size, (680, 220))


if __name__ == "__main__":
    unittest.main()
