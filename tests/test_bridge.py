"""Unit + integration tests against the mock API (no network, no broker).

  python -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import mock_api  # noqa: E402
from alphabridge import schedule  # noqa: E402
from alphabridge.api import AlphaPortal  # noqa: E402
from alphabridge.bridge import Bridge  # noqa: E402
from alphabridge.config import Config  # noqa: E402
from alphabridge.ha import HomeAssistant  # noqa: E402
from alphabridge.session import Session, SessionDead, jwt_claims, parse_seed  # noqa: E402
from alphabridge.vendor import parse_payload  # noqa: E402

TZ = ZoneInfo("America/New_York")
# A Wednesday, 10 minutes before the mock's AM stop time (08:00). AM window
# 07:00-11:30, PM window 14:00-18:30 (stop 16:00, school departs 15:00).
MORNING = datetime(2026, 12, 9, 7, 50, tzinfo=TZ)


def config(state_dir: Path, base: str, **kw) -> Config:
    os.environ.update({"STATE_DIR": str(state_dir), "ALPHA_API_BASE": base,
                       "TZ": "America/New_York", "VENDOR_MQTT": "false"})
    return replace(Config.from_env(), **kw)


class FakeMQTT:
    """Stands in for paho: records publishes, behaves as connected."""

    def __init__(self):
        self.published: dict[str, str] = {}
        self.log: list[tuple[str, str]] = []

    def publish(self, topic, payload, qos=0, retain=False):
        self.published[topic] = payload
        self.log.append((topic, payload))

        class R:
            def wait_for_publish(self, timeout=None):
                return True
        return R()

    def is_connected(self):
        return True

    def subscribe(self, *a, **k):
        pass

    def connect_async(self, *a, **k):
        pass

    def loop_start(self):
        pass

    def loop_stop(self):
        pass

    def disconnect(self):
        pass

    def json(self, topic):
        return json.loads(self.published[topic])


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.now = MORNING
        self.state = mock_api.State(clock=lambda: self.now)
        self.server = mock_api.serve(self.state)
        self.base = f"http://127.0.0.1:{self.server.server_port}/"
        self.cfg = config(self.dir, self.base)

    def tearDown(self):
        self.server.shutdown()
        self.tmp.cleanup()

    def seeded_session(self) -> Session:
        s = Session(self.cfg.session_file, self.base)
        s.seed(self.state.issue_refresh())
        return s


class SessionTests(Base):
    def test_seed_rotates_and_persists(self):
        seed = self.state.issue_refresh()
        s = Session(self.cfg.session_file, self.base)
        s.seed(seed)
        saved = json.loads(self.cfg.session_file.read_text())
        self.assertNotEqual(saved["refresh_token"], seed, "refresh token should be rotated")
        self.assertEqual(saved["account_id"], "99")
        self.assertEqual(stat.S_IMODE(self.cfg.session_file.stat().st_mode), 0o600)
        self.assertNotIn(seed, self.state.valid_refresh, "used token must be spent")

    def test_access_token_cached_until_near_expiry(self):
        s = self.seeded_session()
        calls = self.state.refresh_calls
        tok = s.access_token()
        self.assertEqual(s.access_token(), tok)
        self.assertEqual(self.state.refresh_calls, calls)
        # Pretend it's about to expire -> one refresh
        s.state["token"] = self.state.issue_access(minutes=1)
        s.access_token()
        self.assertEqual(self.state.refresh_calls, calls + 1)

    def test_rejected_refresh_is_session_dead(self):
        s = self.seeded_session()
        self.state.revoke_all()
        with self.assertRaises(SessionDead):
            s.refresh(force=True)

    def test_second_process_picks_up_rotation(self):
        a = self.seeded_session()
        b = Session(self.cfg.session_file, self.base)
        a.refresh(force=True)               # a rotates; b's in-memory token is now spent
        time.sleep(0.01)
        b.refresh(force=True)               # must reload from disk, not reuse the spent one
        self.assertEqual(json.loads(self.cfg.session_file.read_text())["refresh_token"],
                         b.state["refresh_token"])

    def test_concurrent_refreshes_never_reuse_a_token(self):
        s1, s2 = self.seeded_session(), Session(self.cfg.session_file, self.base)
        errors = []

        def hammer(sess):
            for _ in range(10):
                try:
                    sess.refresh(force=True)
                except Exception as e:  # pragma: no cover
                    errors.append(e)
        threads = [threading.Thread(target=hammer, args=(x,)) for x in (s1, s2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])

    def test_parse_seed_forms(self):
        tok = self.state.issue_refresh()
        self.assertEqual(parse_seed(tok), tok)
        self.assertEqual(parse_seed(f'  "{tok}"\n'), tok)
        self.assertEqual(parse_seed(json.dumps({"Token": "x", "User": {"RefreshToken": tok}})), tok)
        with self.assertRaises(ValueError):
            parse_seed("hello")
        with self.assertRaises(ValueError):
            parse_seed(mock_api.make_jwt({"exp": int(time.time()) - 10}))

    def test_api_retries_once_after_401(self):
        s = self.seeded_session()
        api = AlphaPortal(s, self.base)
        s.state["token"] = mock_api.make_jwt({"exp": int(time.time()) + 3600})  # unknown to server
        self.assertEqual(len(api.students()), 1)


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        self.day = MORNING
        self.st = mock_api.State(clock=lambda: self.day)

    def payload(self):
        data = self.st.student()
        for block in data["morningStops"] + data["afternoonStops"]:
            block["calendar"] = [1, 2, 3, 4, 5]
        return data

    def test_runs_and_direction(self):
        runs = schedule.runs_for_day(self.payload(), schedule.js_weekday(self.day))
        self.assertEqual([r.label for r in runs], ["AM", "PM"])
        am, pm = runs
        self.assertEqual(am.plan_start, am.stop.time)              # AM starts at the student stop
        self.assertEqual(am.plan_end, am.school.time)              # ...ends at school
        self.assertEqual(pm.plan_start, pm.school.time)            # PM starts at school
        self.assertEqual(pm.plan_end, pm.stop.time)
        self.assertEqual(am.vehicle_name, "A12")
        self.assertEqual(pm.vehicle_name, "P34")

    def test_weekend_has_no_runs(self):
        saturday = self.day + timedelta(days=3)
        self.assertEqual(schedule.runs_for_day(self.payload(), schedule.js_weekday(saturday)), [])

    def test_substitute_bus_wins(self):
        self.st.substitute = True
        am = schedule.runs_for_day(self.payload(), 3)[0]
        self.assertEqual((am.vehicle_id, am.vehicle_name), (1099, "SUB1"))

    def test_windows(self):
        am, pm = schedule.runs_for_day(self.payload(), 3)
        pre, post = 3600, 9000
        self.assertIsNone(schedule.active_run([am, pm], am.plan_start - pre - 1, pre, post))
        self.assertIs(schedule.active_run([am, pm], am.plan_start - pre, pre, post), am)
        self.assertIs(schedule.active_run([am, pm], am.plan_end + post, pre, post), am)
        # A reported arrival closes the window 15 minutes later.
        done = replace(am, actual_end=am.plan_end)
        self.assertIsNone(schedule.active_run([done], am.plan_end + 16 * 60, pre, post))

    def test_string_numbers_tolerated(self):
        data = self.payload()
        for st in data["morningStops"][0]["stops"]:
            st.update({k: str(v) for k, v in st.items() if k in ("time", "saLat", "saLng",
                                                                  "busStopTypeId", "vehicleId")})
        am = schedule.runs_for_day(data, 3)[0]
        self.assertEqual(am.stop.lat, mock_api.STOP[0])


class BridgeTests(Base):
    def make(self):
        session = self.seeded_session()
        fake = FakeMQTT()
        ha = HomeAssistant(self.cfg, client=fake)
        bridge = Bridge(self.cfg, session, AlphaPortal(session, self.base), ha,
                        clock=lambda: self.now)
        return bridge, fake

    def test_tracks_bus_in_window(self):
        bridge, mq = self.make()
        delay = bridge.step()
        self.assertEqual(delay, self.cfg.poll_seconds)
        attrs = mq.json("busroute/school_bus/attributes")
        self.assertEqual(attrs["source"], "poll")
        self.assertEqual(attrs["vehicle"], "A12")
        self.assertFalse(attrs["stale"])
        self.assertAlmostEqual(float(mq.published["busroute/school_bus/distance"]), 1.9, places=1)
        self.assertEqual(mq.published["busroute/school_bus/speed"], "32")
        self.assertTrue(mq.published["busroute/school_bus/status"].startswith("Tracking AM bus"))
        self.assertEqual(mq.published["busroute/school_bus/tracking"], "ON")
        self.assertEqual(mq.published["busroute/session/problem"], "OFF")
        run = mq.json("busroute/school_bus/run")
        self.assertEqual(run["shift"], "AM")
        self.assertEqual(len(run["runs_today"]), 2)
        # discovery
        tracker = mq.json("homeassistant/device_tracker/busroute_school_bus_tracker/config")
        self.assertEqual(tracker["json_attributes_topic"], "busroute/school_bus/attributes")
        self.assertNotIn("state_topic", tracker)
        self.assertIsNone(tracker["name"])
        self.assertEqual(tracker["device"]["name"], "School bus")
        # second poll: bus is closer
        bridge.step()
        self.assertLess(float(mq.published["busroute/school_bus/distance"]), 1.9)

    def test_idle_outside_window(self):
        bridge, mq = self.make()
        self.now = MORNING.replace(hour=12)                      # between AM and PM windows
        self.assertEqual(bridge.step(), 60)
        self.assertTrue(mq.published["busroute/school_bus/status"].startswith("Next: PM bus P34"))
        self.assertEqual(mq.published["busroute/school_bus/tracking"], "OFF")
        self.assertNotIn("busroute/school_bus/attributes", mq.published)
        self.assertEqual(self.state.location_calls, 0, "no location polling outside windows")

    def test_waiting_when_bus_not_reporting(self):
        self.state.location_available = False
        bridge, mq = self.make()
        bridge.step()
        self.assertTrue(mq.published["busroute/school_bus/status"].startswith("Waiting for AM bus"))
        self.assertEqual(mq.published["busroute/school_bus/tracking"], "ON")

    def test_dead_session_then_reseed(self):
        bridge, mq = self.make()
        bridge.step()
        self.state.revoke_all()
        bridge.session.state["token"] = self.state.issue_access(minutes=1)  # force a refresh
        self.state.valid_access.clear()
        bridge.step()
        self.assertEqual(mq.published["busroute/session/problem"], "ON")
        self.assertEqual(mq.published["busroute/school_bus/status"], "AlphaPortal sign-in needed")
        self.assertEqual(bridge.step(), 30)                      # idles while dead
        # user runs `seed` in another container -> file changes -> bridge resumes
        time.sleep(0.01)
        Session(self.cfg.session_file, self.base).seed(self.state.issue_refresh())
        bridge.step()
        self.assertEqual(mq.published["busroute/session/problem"], "OFF")
        self.assertTrue(mq.published["busroute/school_bus/status"].startswith("Tracking"))

    def test_poll_only_bus(self):
        """The afternoon bus never published on the live feed; polling alone must work."""
        self.cfg = replace(self.cfg, vendor_mqtt=False)
        bridge, mq = self.make()
        for _ in range(3):
            bridge.step()
        attrs = mq.json("busroute/school_bus/attributes")
        self.assertEqual(attrs["source"], "poll")
        self.assertEqual(attrs["gps_accuracy"], 30)
        self.assertTrue(mq.published["busroute/school_bus/status"].startswith("Tracking"))
        self.assertLess(float(mq.published["busroute/school_bus/distance"]), 1.8)

    def test_operator_clock_ahead_is_not_future(self):
        self.state.clock_skew = 45       # as seen in real captures (35-49 s ahead)
        bridge, mq = self.make()
        bridge.step()
        self.assertEqual(mq.published["busroute/school_bus/last_position"],
                         MORNING.isoformat(timespec="seconds"))
        self.assertFalse(mq.json("busroute/school_bus/attributes")["stale"])

    def test_old_fix_is_stale(self):
        self.state.clock_skew = -15 * 60  # bus stopped reporting 15 min ago
        bridge, mq = self.make()
        bridge.step()
        self.assertTrue(mq.json("busroute/school_bus/attributes")["stale"])
        self.assertIn("No signal from AM bus", mq.published["busroute/school_bus/status"])

    def test_poll_published_right_after_host_boot(self):
        """monotonic() counts from boot; a fresh host must not look like a recent live fix."""
        from unittest import mock
        bridge, mq = self.make()
        with mock.patch("alphabridge.bridge.time.monotonic", return_value=5.0):
            bridge.step()
        self.assertEqual(mq.json("busroute/school_bus/attributes")["source"], "poll")

    def test_live_fix_preferred_over_poll(self):
        bridge, mq = self.make()
        bridge.step()
        bridge._on_live_fix(1001, {"lat": 40.01, "lon": -75.0, "speed": 40.0})
        self.assertEqual(mq.json("busroute/school_bus/attributes")["source"], "live")
        bridge.step()                                            # REST poll right after
        self.assertEqual(mq.json("busroute/school_bus/attributes")["source"], "live")
        bridge._on_live_fix(1234, {"lat": 1, "lon": 1, "speed": None})   # some other bus
        self.assertEqual(mq.json("busroute/school_bus/attributes")["latitude"], 40.01)

    def test_unreachable_api_backs_off(self):
        bridge, mq = self.make()
        bridge.step()
        bridge.api.base = "http://127.0.0.1:9/"                  # nothing listens there
        bridge.session.api_base = bridge.api.base
        bridge.schedule_due = 0
        delays = [bridge.step() for _ in range(3)]
        self.assertEqual(delays, sorted(delays))
        self.assertGreater(delays[0], 0)
        self.assertEqual(mq.published["busroute/school_bus/status"], "AlphaPortal unreachable")
        self.assertEqual(mq.published["busroute/session/problem"], "OFF", "network != sign-in")


class CheckDayTests(unittest.TestCase):
    def test_day_names(self):
        from alphabridge.__main__ import _day
        sat = datetime(2026, 12, 12, 15, 0, tzinfo=TZ)
        self.assertEqual(_day(None, sat), sat)
        self.assertEqual(_day("monday", sat).date().isoformat(), "2026-12-14")
        self.assertEqual(_day("Mon", sat).date().isoformat(), "2026-12-14")
        self.assertEqual(_day("sat", sat).date(), sat.date())
        self.assertIsNone(_day("someday", sat))


class RetainedStatusTests(unittest.TestCase):
    def test_retained_online_is_not_a_restart(self):
        os.environ.update({"STATE_DIR": "/tmp"})
        ha = HomeAssistant(Config.from_env(), client=FakeMQTT())
        ha.ensure_slot(0)
        ha.client.log.clear()

        class Msg:
            topic, payload = "homeassistant/status", b"online"
        Msg.retain = True
        ha._on_message(None, None, Msg)
        self.assertEqual(ha.client.log, [])
        Msg.retain = False
        ha._on_message(None, None, Msg)
        self.assertTrue(any(t.endswith("/config") for t, _ in ha.client.log))


class VendorParseTests(unittest.TestCase):
    def test_payloads(self):
        self.assertEqual(parse_payload(b'{"lat": 35.1, "lng": -80.2, "speed": 12.5}'),
                         {"lat": 35.1, "lon": -80.2, "speed": 12.5})
        self.assertIsNone(parse_payload(b'{"lat": 0, "lng": 0}'))
        self.assertIsNone(parse_payload(b"not json"))
        self.assertEqual(parse_payload(b'{"lat": "35.1", "lng": "-80.2"}')["speed"], None)


class JwtTests(unittest.TestCase):
    def test_claims(self):
        tok = mock_api.make_jwt({"exp": 123, "accountId": 15})
        self.assertEqual(jwt_claims(tok)["accountId"], 15)
        self.assertEqual(jwt_claims("garbage"), {})


if __name__ == "__main__":
    unittest.main()
