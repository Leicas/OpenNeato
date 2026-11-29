"""Tests for what the integration asks of the bridge, and what it shows.

Run from the repository root, no Home Assistant needed:

    python -m unittest discover -s tests/ha -v
"""

from __future__ import annotations

import asyncio
import pathlib
import sys
import unittest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import ha_stubs  # noqa: E402

coordinator_mod = ha_stubs.load("coordinator")
runner_mod = ha_stubs.load("lidar_runner")
websocket_mod = ha_stubs.load("websocket")
mapper_mod = ha_stubs.load("lidar_mapper")
api_mod = ha_stubs.load("api")
const = ha_stubs.load("const")


def run(coro):
    return asyncio.run(coro)


class FakeApi:
    """Answers every endpoint at once, except the ones told to time out."""

    def __init__(self):
        self.wedged: set[str] = set()
        self.calls: list[str] = []
        self.scans: list[dict] = []
        for name in (
            "state", "charger", "error", "user_settings", "system", "settings", "motors",
            "history", "sensors", "battery_analog", "battery_warranty", "schedule_next",
        ):
            setattr(self, f"get_{name}", self._fetcher(name))

    def _fetcher(self, name: str):
        async def fetch():
            self.calls.append(name)
            if name in self.wedged:
                raise api_mod.OpenNeatoConnectionError("Timeout connecting to OpenNeato")
            return [] if name == "history" else {"uiState": "UIMGR_STATE_IDLE"}
        return fetch

    async def get_lidar(self):
        self.calls.append("lidar")
        return self.scans.pop(0) if len(self.scans) > 1 else self.scans[0]


class WedgedEndpoint(unittest.TestCase):
    def cycles(self, coordinator, count: int) -> None:
        for _ in range(count):
            coordinator.data = run(coordinator._async_update_data())

    def test_an_endpoint_that_keeps_timing_out_is_left_alone(self):
        api = FakeApi()
        coordinator = coordinator_mod.OpenNeatoCoordinator(None, api)
        self.cycles(coordinator, 1)
        api.wedged = {"sensors"}
        api.calls.clear()
        # An hour of 5 s cycles. Unguarded that is 720 requests to the endpoint.
        self.cycles(coordinator, 720)
        self.assertLess(api.calls.count("sensors"), 15)
        self.assertGreater(api.calls.count("state"), 700)

    def test_it_is_asked_again_and_recovers(self):
        api = FakeApi()
        coordinator = coordinator_mod.OpenNeatoCoordinator(None, api)
        self.cycles(coordinator, 1)
        api.wedged = {"sensors"}
        self.cycles(coordinator, 10)
        api.wedged = set()
        api.calls.clear()
        self.cycles(coordinator, 3 * const.WEDGED_BACKOFF_MAX_CYCLES)
        # Once it has answered it is back on every cycle
        self.assertGreater(api.calls.count("sensors"), 2 * const.WEDGED_BACKOFF_MAX_CYCLES)
        self.assertNotIn("sensors", coordinator._timeouts)

    def test_the_state_is_probed_again_within_a_minute(self):
        api = FakeApi()
        coordinator = coordinator_mod.OpenNeatoCoordinator(None, api)
        self.cycles(coordinator, 1)
        api.wedged = {"state"}
        api.calls.clear()
        self.cycles(coordinator, 240)
        self.assertGreaterEqual(api.calls.count("state"), 240 // (const.WEDGED_BACKOFF_CYCLES + 1))

    def test_a_bridge_that_is_away_is_not_backed_off_from(self):
        api = FakeApi()
        coordinator = coordinator_mod.OpenNeatoCoordinator(None, api)
        self.cycles(coordinator, 1)
        api.wedged = {"state", "charger", "error", "sensors", "history", "motors"}
        api.wedged |= {"user_settings", "system", "settings", "battery_analog", "battery_warranty", "schedule_next"}
        for _ in range(20):
            with self.assertRaises(coordinator_mod.UpdateFailed):
                run(coordinator._async_update_data())
        self.assertFalse(coordinator._skip_until)


class FreshScan(unittest.TestCase):
    def setUp(self):
        runner_mod.SCAN_SETTLE_S = 0.0
        runner_mod.SCAN_RETRY_S = 0.0

    def runner(self, api):
        return runner_mod.LidarMapRunner(None, "entry", api, None)

    def test_the_cached_scan_is_not_the_one_used(self):
        api = FakeApi()
        cached = {"points": [{"angle": 0, "dist": 1000, "error": 0}]}
        new = {"points": [{"angle": 0, "dist": 1003, "error": 0}]}
        api.scans = [cached, cached, new]
        self.assertIs(run(self.runner(api)._async_fresh_scan()), new)

    def test_no_new_scan_means_no_sample(self):
        api = FakeApi()
        api.scans = [{"points": [{"angle": 0, "dist": 1000, "error": 0}]}]
        self.assertIsNone(run(self.runner(api)._async_fresh_scan()))
        self.assertEqual(api.calls.count("lidar"), 2 + runner_mod.SCAN_RETRIES)


class Replay(unittest.TestCase):
    def blob(self):
        acc = mapper_mod.AccumulatedMap()
        for x in range(40):
            for y in range(40):
                acc.walls[(x, y)] = 50
                acc.floor.add((x, y))
        acc.sessions = 30
        acc.record("100.jsonl", (3, -68, -11, 4.0), "merged")
        return acc

    def plan(self):
        acc = mapper_mod.AccumulatedMap()
        for i in range(41):
            for cell in ((i, 0), (i, 40), (0, i), (40, i)):
                acc.walls[cell] = 50
        acc.floor = {(x, y) for x in range(4, 37) for y in range(4, 37)}
        acc.sessions = 3
        acc.record("100.jsonl", (1, 2, 3, 0.5), "merged")
        return acc

    def runner(self, acc):
        runner = runner_mod.LidarMapRunner(None, "entry", FakeApi(), None)
        runner._map = acc
        return runner

    def test_a_clean_with_no_fit_does_not_borrow_the_last_one(self):
        runner = self.runner(self.plan())
        self.assertEqual(runner.resolve("100.jsonl.hs"), ((1, 2, 3, 0.5), "merged"))
        self.assertEqual(runner.resolve("200.jsonl"), (None, "none"))
        # Recording, started off the dock, nothing fitted yet
        runner._collecting, runner._session_name, runner._started_docked = True, "200.jsonl", False
        self.assertEqual(runner.resolve("200.jsonl", True), (None, "none"))

    def test_a_recording_clean_from_the_dock_is_anchored_on_it(self):
        acc = self.plan()
        acc.learn_dock(2, 3)
        runner = self.runner(acc)
        runner._collecting, runner._session_name, runner._started_docked = True, "200.jsonl", True
        self.assertEqual(runner.resolve("200.jsonl", True), ((0, 2, 3, 0.0), "dock"))

    def test_an_unusable_map_is_neither_drawn_nor_aligned_to(self):
        runner = self.runner(self.blob())
        self.assertIsNone(runner.calibration())
        self.assertIsNone(run(runner.async_render()))
        self.assertEqual(runner.resolve("100.jsonl"), (None, "none"))

    def test_the_plan_is_only_offered_to_a_clean_that_is_on_it(self):
        runner = self.runner(self.plan())

        class Entry:
            options: dict = {}

        class Hass:
            data = {const.DOMAIN: {"entry": {"mapper": runner}}}

            class config_entries:  # noqa: N801
                @staticmethod
                def async_get_entry(_entry_id):
                    return Entry()

        payload = websocket_mod._floorplan_payload(Hass, "entry", {"alignment_source": "merged"})
        self.assertTrue(payload and payload["generated"])
        for source in ("none", "previous", None):
            self.assertIsNone(
                websocket_mod._floorplan_payload(Hass, "entry", {"alignment_source": source})
            )


if __name__ == "__main__":
    unittest.main()
