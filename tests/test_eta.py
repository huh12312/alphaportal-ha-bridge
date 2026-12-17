"""Arrival estimate: route matching, learning, and the bridge's ETA sensors."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import mock_api  # noqa: E402
from alphabridge import eta  # noqa: E402

LAT0, LON0 = 40.0, -75.0
M_LAT = 1 / 111_000.0                     # degrees latitude per metre (approx.)


def north(m: float) -> tuple[float, float]:
    return (LAT0 + m * M_LAT, LON0)


def east(m: float, north_m: float = 0.0) -> tuple[float, float]:
    import math
    return (LAT0 + north_m * M_LAT, LON0 + m / (111_320.0 * math.cos(math.radians(LAT0))))


class PolylineTests(unittest.TestCase):
    def test_roundtrip(self):
        pts = [(40.0, -75.0), (40.00123, -75.00456), (39.99, -74.98)]
        self.assertEqual(eta.decode_polyline(mock_api.encode_polyline(pts)), pts)

    def test_google_reference_example(self):
        self.assertEqual(eta.decode_polyline("_p~iF~ps|U_ulLnnqC_mqNvxq`@"),
                         [(38.5, -120.2), (40.7, -120.95), (43.252, -126.453)])


class RouteTests(unittest.TestCase):
    def straight(self):
        # 0 -> 3000 m north; the stop is 2000 m along.
        return eta.Route([north(m) for m in range(0, 3001, 250)], *north(2000))

    def test_stop_position_and_length(self):
        r = self.straight()
        self.assertAlmostEqual(r.stop_m, 2000, delta=5)
        self.assertAlmostEqual(r.length, 3000, delta=10)

    def test_route_that_misses_the_stop_is_rejected(self):
        enc = mock_api.encode_polyline([north(0), north(1000)])
        self.assertIsNone(eta.Route.from_polyline(enc, *east(5000)))
        self.assertIsNotNone(eta.Route.from_polyline(enc, *north(500)))
        self.assertIsNone(eta.Route.from_polyline(None, *north(500)))


class ProgressTests(unittest.TestCase):
    def test_forward_only_and_arrival(self):
        r = eta.Route([north(m) for m in range(0, 3001, 250)], *north(2000))
        p = eta.Progress(r)
        for i, m in enumerate([100, 400, 380, 800, 1200, 1700, 2100]):   # 380 = jitter back
            p.update(1000 + 60 * i, *north(m))
        self.assertGreaterEqual(p.along, 2000)
        along = [a for _, a in p.samples]
        self.assertEqual(along, sorted(along))                 # never goes backwards
        self.assertEqual(along[2], along[1])                   # the jitter back was held
        for got, want in zip(along[:4], [100, 400, 400, 800]):
            self.assertAlmostEqual(got, want, delta=5)
        # crossed stop-30 m (1970) between 1700 @ t=1300 and 2100 @ t=1360
        self.assertAlmostEqual(p.arrived_at, 1300 + 60 * (1970 - 1700) / 400, delta=1)

    def test_out_and_back_spur_doesnt_skip_ahead(self):
        # North 1000 m, east 500 m and back (a spur), then north again to 2000.
        pts = [north(0), north(1000), east(500, 1000), north(1000), north(2000)]
        r = eta.Route(pts, *north(1900))
        p = eta.Progress(r)
        p.update(0, *north(500))
        p.update(60, *north(1000))          # the junction: on the route twice
        self.assertLess(p.along, 1100)      # must take the first visit, not ~2000
        p.update(120, *east(400, 1000))     # out along the spur
        p.update(180, *east(100, 1000))     # coming back
        p.update(240, *north(1500))
        self.assertAlmostEqual(p.along, 1000 + 500 + 500 + 500, delta=30)

    def test_reversed_stretch_mid_run_never_goes_backwards(self):
        r = eta.Route([north(m) for m in range(0, 8001, 250)], *north(7000))
        p = eta.Progress(r)
        for i, m in enumerate(range(0, 5001, 500)):
            p.update(60 * i, *north(m))
        before = p.along
        for i, m in enumerate([4000, 3500, 3000, 2500]):   # driver does it backwards
            p.update(1000 + 60 * i, *north(m))
        self.assertGreaterEqual(p.along, before)

    def test_early_false_start_is_corrected(self):
        r = eta.Route([north(m) for m in range(0, 5001, 250)], *north(4500))
        p = eta.Progress(r)
        p.update(0, *north(2500))           # crossed the route on an earlier run
        for i, m in enumerate([0, 100, 200, 300]):  # the real run starts at the beginning
            p.update(60 + 60 * i, *north(m))
        self.assertLess(p.along, 500)

    def test_detour_pauses_then_rejoins(self):
        r = eta.Route([north(m) for m in range(0, 6001, 250)], *north(5500))
        p = eta.Progress(r)
        p.update(0, *north(1000))
        self.assertFalse(p.update(60, *east(800, 1500)))     # 800 m off the route
        self.assertTrue(p.update(120, *north(3500)))         # rejoins further on
        self.assertAlmostEqual(p.along, 3500, delta=20)

    def test_live_pace(self):
        r = eta.Route([north(m) for m in range(0, 6001, 250)], *north(5500))
        p = eta.Progress(r)
        for i in range(6):
            p.update(60 * i, *north(500 * i))
        self.assertAlmostEqual(p.live_pace(), 500 / 60, delta=0.3)


class EstimateTests(unittest.TestCase):
    def route_and_progress(self, at_m=1000.0, pace_mps=None, t=1000.0):
        r = eta.Route([north(m) for m in range(0, 6001, 250)], *north(5000))
        p = eta.Progress(r)
        if pace_mps:
            for i in range(5):
                p.update(t - 60 * (4 - i), *north(at_m - pace_mps * 60 * (4 - i)))
        else:
            p.update(t, *north(at_m))
        return r, p

    def test_timetable_and_typical_before_the_bus_is_on_route(self):
        e = eta.estimate(None, 0, timetable_eta=900, timetable_pace=8,
                         learned_remaining=None, typical_eta=None)
        self.assertEqual((e.eta, e.method, e.on_route), (900, "timetable", False))
        e = eta.estimate(None, 0, timetable_eta=900, timetable_pace=8,
                         learned_remaining=None, typical_eta=600)
        self.assertEqual((e.eta, e.method), (600, "typical"))

    def test_pace_based(self):
        _, p = self.route_and_progress(at_m=1000)
        e = eta.estimate(p, 1000, timetable_eta=0, timetable_pace=8,
                         learned_remaining=None, typical_eta=None)
        self.assertEqual(e.method, "live")
        self.assertAlmostEqual(e.eta - 1000, 4000 / 8, delta=15)

    def test_slow_live_pace_never_delays_but_fast_brings_it_earlier(self):
        _, slow = self.route_and_progress(at_m=1000, pace_mps=2)
        _, fast = self.route_and_progress(at_m=1000, pace_mps=16)
        args = dict(timetable_eta=0, timetable_pace=8, learned_remaining=None, typical_eta=None)
        self.assertAlmostEqual(eta.estimate(slow, 1000, **args).eta - 1000, 4000 / 8, delta=15)
        self.assertAlmostEqual(eta.estimate(fast, 1000, **args).eta - 1000, 4000 / 12, delta=15)

    def test_learned_is_blended(self):
        _, p = self.route_and_progress(at_m=1000)
        e = eta.estimate(p, 1000, timetable_eta=0, timetable_pace=8,
                         learned_remaining=300, typical_eta=None)
        self.assertEqual(e.method, "live+learned")
        self.assertAlmostEqual(e.eta - 1000, (500 + 300) / 2, delta=15)

    def test_never_in_the_past_and_arrived(self):
        _, p = self.route_and_progress(at_m=4500, t=0)
        e = eta.estimate(p, 10_000, timetable_eta=0, timetable_pace=8,
                         learned_remaining=None, typical_eta=None)
        self.assertEqual(e.eta, 10_000)
        p.update(60, *north(5000))
        e = eta.estimate(p, 10_000, timetable_eta=0, timetable_pace=8,
                         learned_remaining=None, typical_eta=None)
        self.assertEqual(e.method, "arrived")
        self.assertLess(e.eta, 61)


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "h.json"
        self.route = eta.Route([north(m) for m in range(0, 6001, 250)], *north(5000))

    def tearDown(self):
        self.tmp.cleanup()

    def run_at(self, mps: float, start=0.0) -> eta.Progress:
        p = eta.Progress(self.route)
        for i in range(0, 60):
            m = mps * 30 * i
            p.update(start + 30 * i, *north(min(m, 5200)))
            if p.arrived_at:
                break
        return p

    def test_record_and_query(self):
        h = eta.History(self.path)
        for day, mps in (("d1", 10.0), ("d2", 5.0), ("d3", 10.0)):
            h.record("AM:1", day, self.run_at(mps), 27_000)
        h2 = eta.History(self.path)                      # persisted
        self.assertEqual(h2.count("AM:1", self.route), 3)
        # from 2000 m: 3000 m left -> 300 s at 10 m/s (twice) and 600 s once -> median 300
        self.assertAlmostEqual(h2.remaining_at("AM:1", self.route, 2000), 300, delta=20)
        self.assertEqual(h2.typical_arrival("AM:1", self.route), 27_000)

    def test_same_day_replaced_and_capped(self):
        h = eta.History(self.path)
        h.record("AM:1", "d1", self.run_at(10), 1)
        h.record("AM:1", "d1", self.run_at(10), 2)
        self.assertEqual(h.count("AM:1", self.route), 1)
        for i in range(eta.KEEP_RUNS + 5):
            h.record("AM:1", f"x{i}", self.run_at(10), i)
        self.assertEqual(h.count("AM:1", self.route), eta.KEEP_RUNS)

    def test_replanned_route_ignores_old_runs(self):
        h = eta.History(self.path)
        h.record("AM:1", "d1", self.run_at(10), 1)
        other = eta.Route([north(m) for m in range(0, 9001, 250)], *north(5000))
        self.assertEqual(h.count("AM:1", other), 0)
        self.assertIsNone(h.remaining_at("AM:1", other, 1000))


class BridgeEtaTests(unittest.TestCase):
    """End to end through the bridge with the mock API (its AM route runs due
    north->south through the stop; the bus starts 2 km out)."""

    def setUp(self):
        from datetime import timedelta
        from dataclasses import replace
        import test_bridge as tb
        self.tb, self.timedelta = tb, timedelta
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.now = tb.MORNING
        self.state = mock_api.State(clock=lambda: self.now)
        self.server = mock_api.serve(self.state)
        self.base = f"http://127.0.0.1:{self.server.server_port}/"
        self.cfg = tb.config(self.dir, self.base)

    def tearDown(self):
        self.server.shutdown()
        self.tmp.cleanup()

    def make(self):
        tb = self.tb
        session = tb.Session(self.cfg.session_file, self.base)
        session.seed(self.state.issue_refresh())
        mq = tb.FakeMQTT()
        bridge = tb.Bridge(self.cfg, session, tb.AlphaPortal(session, self.base),
                           tb.HomeAssistant(self.cfg, client=mq), clock=lambda: self.now)
        return bridge, mq

    def tick(self, bridge, seconds=60):
        bridge.step()
        self.now += self.timedelta(seconds=seconds)

    def test_eta_counts_down_and_arrival_is_learned(self):
        self.state.step_km = 0.5             # 500 m a minute
        bridge, mq = self.make()
        minutes = []
        for _ in range(3):
            self.tick(bridge)
            minutes.append(int(mq.published["busroute/school_bus/minutes"]))
        attrs = mq.json("busroute/school_bus/eta_attributes")
        self.assertTrue(attrs["route_known"])
        self.assertTrue(attrs["on_route"])
        self.assertEqual(attrs["method"], "live")
        self.assertEqual(minutes, sorted(minutes, reverse=True))
        self.assertLessEqual(minutes[-1], 3)
        for _ in range(4):                   # carry on past the stop
            self.tick(bridge)
        self.assertEqual(mq.json("busroute/school_bus/eta_attributes")["method"], "arrived")
        self.assertEqual(mq.published["busroute/school_bus/minutes"], "0")
        self.assertIn("reached the stop", mq.published["busroute/school_bus/status"])
        saved = json.loads((self.dir / "eta_history.json").read_text())
        self.assertEqual(len(saved["AM:70001"]), 1)

        # Next school day, before the bus is moving: start from the learned arrival time.
        self.now = self.tb.MORNING + self.timedelta(days=1)
        self.state.location_available = False
        bridge2, mq2 = self.make()
        bridge2.step()
        attrs = mq2.json("busroute/school_bus/eta_attributes")
        self.assertEqual(attrs["method"], "typical")
        self.assertEqual(attrs["learned_runs"], 1)

    def test_timetable_when_no_route_or_history(self):
        self.state.location_available = False
        bridge, mq = self.make()
        bridge.step()
        attrs = mq.json("busroute/school_bus/eta_attributes")
        self.assertEqual(attrs["method"], "timetable")
        self.assertEqual(mq.published["busroute/school_bus/eta"],
                         mq.published["busroute/school_bus/stop_time"])

    def test_idle_shows_next_run_without_minutes(self):
        bridge, mq = self.make()
        self.now = self.tb.MORNING.replace(hour=12)
        bridge.step()
        self.assertEqual(mq.published["busroute/school_bus/minutes"], "None")
        attrs = mq.json("busroute/school_bus/eta_attributes")
        self.assertEqual((attrs["shift"], attrs["method"]), ("PM", "timetable"))
        self.assertFalse(attrs["route_known"])     # the mock's PM run has no route line

    def test_discovery_includes_eta_sensors(self):
        bridge, mq = self.make()
        bridge.step()
        eta_cfg = mq.json("homeassistant/sensor/busroute_school_bus_eta/config")
        self.assertEqual((eta_cfg["name"], eta_cfg["device_class"]), ("ETA at stop", "timestamp"))
        mins = mq.json("homeassistant/sensor/busroute_school_bus_minutes_to_stop/config")
        self.assertEqual((mins["name"], mins["unit_of_measurement"]), ("Minutes to stop", "min"))


if __name__ == "__main__":
    unittest.main()
