"""Main loop: AlphaPortal -> Home Assistant.

Every minute during a run window (and once a minute otherwise, cheaply):
  1. keep the AlphaPortal sign-in alive (rotating refresh token)
  2. refresh today's schedule (every 5 min in a window, hourly otherwise)
  3. for each student with an open run window, poll the bus location -
     the same once-a-minute REST call the web app makes - and publish it
  4. keep the vendor's 5-second live feed subscribed to the active buses;
     when it delivers, its fixes take precedence over the REST poll
  5. estimate arrival at the student's stop from progress along the planned
     route (see eta.py), and record each arrival so later estimates improve
"""

from __future__ import annotations

import logging
import math
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .api import AlphaPortal, ApiError
from .config import Config
from .eta import History, Progress, Route, estimate
from .ha import HomeAssistant
from .schedule import (Run, active_run, at_seconds, haversine_m, js_weekday, next_run,
                       runs_for_day, seconds_of_day, _int, _num)
from .session import Session, SessionDead
from .vendor import VendorFeed
from .web import Transient

log = logging.getLogger(__name__)

STALE_AFTER = 10 * 60        # a REST fix older than this means the bus isn't reporting
LIVE_PREFERRED_FOR = 30      # ignore REST fixes this soon after a live-feed fix


@dataclass
class Slot:
    key: str
    student_id: str
    runs: list[Run] = field(default_factory=list)
    active: Run | None = None
    vehicle_id: int | None = None
    vehicle_name: str | None = None
    last_live: float | None = None      # monotonic time of last live-feed fix
    run_sig: tuple | None = None
    progress: Progress | None = None    # progress along today's active run
    progress_id: tuple | None = None
    arrival_logged: bool = False


class Bridge:
    def __init__(self, cfg: Config, session: Session, api: AlphaPortal,
                 ha: HomeAssistant, vendor_cls=VendorFeed, clock=None):
        self.cfg, self.session, self.api, self.ha = cfg, session, api, ha
        self.clock = clock or (lambda: datetime.now(cfg.tz))
        self.slots: list[Slot] = []
        self.pre, self.post = 3600, 9000
        self.padding_day = None
        self.schedule_day = None
        self.schedule_due = 0.0
        self.dead = False
        self.failures = 0
        self.lock = threading.Lock()
        self.vendor = vendor_cls(cfg, self._on_live_fix) if cfg.vendor_mqtt else None
        self.stop_event = threading.Event()
        self.history = History(cfg.state_dir / "eta_history.json")
        self._routes: dict[tuple, Route | None] = {}

    # -- lifecycle ---------------------------------------------------------------
    def run(self) -> None:
        self.ha.start()
        if not self.session.seeded:
            self._go_dead("No AlphaPortal sign-in yet - run the seed command")
        try:
            while not self.stop_event.is_set():
                delay = self.step()
                self.stop_event.wait(delay)
        finally:
            if self.vendor:
                self.vendor.close()
            self.ha.stop()

    def step(self) -> float:
        self._heartbeat()
        if self.dead:
            if not self.session.changed_on_disk():
                return 30
            self.session.load()
            if not self.session.seeded:
                return 30
            log.info("Found a new sign-in on disk; resuming")
            self.dead, self.schedule_due = False, 0.0
        try:
            self.session.keepalive(self.cfg.keepalive_seconds)
            self.ha.session(False, "Signed in", self.session.refresh_expires)
            now = self.clock()
            if self.schedule_day != now.date() or time.monotonic() >= self.schedule_due:
                self._load_schedule(now)
            tracking = False
            for slot in list(self.slots):
                tracking |= self._poll(slot, now)
            self._update_vendor()
            self.failures = 0
            return self.cfg.poll_seconds if tracking else 60
        except SessionDead as err:
            self._go_dead(str(err))
            return 30
        except (Transient, ApiError) as err:
            self.failures += 1
            delay = min(300, 15 * 2 ** min(self.failures, 5))
            log.warning("%s (retry in %ss)", err, delay)
            if self.failures >= 3:
                for slot in self.slots:
                    self.ha.status(slot.key, "AlphaPortal unreachable", slot.active is not None)
            return delay

    def _go_dead(self, reason: str) -> None:
        if not self.dead:
            log.error("%s", reason)
        self.dead = True
        self.ha.session(True, reason, self.session.refresh_expires)
        for slot in self.slots:
            self.ha.status(slot.key, "AlphaPortal sign-in needed", False)
        if self.vendor:
            self.vendor.close()

    def _heartbeat(self) -> None:
        try:
            self.cfg.heartbeat_file.write_text(f"{time.time():.0f}\n")
        except OSError:
            pass

    # -- schedule ----------------------------------------------------------------
    def _load_schedule(self, now: datetime) -> None:
        if self.padding_day != now.date():
            pre, post = self.api.run_padding()
            self.pre = self.cfg.pre_roll if self.cfg.pre_roll is not None else pre
            self.post = self.cfg.post_roll if self.cfg.post_roll is not None else post
            self.padding_day = now.date()

        students = self.api.students()
        old = {s.key: s for s in self.slots}
        slots = []
        for index, student in enumerate(students):
            key = self.ha.ensure_slot(index)
            data = self.api.student(student["studentId"])
            runs = runs_for_day(data, js_weekday(now))
            slot = old.get(key) or Slot(key=key, student_id=str(student["studentId"]))
            slot.student_id, slot.runs = str(student["studentId"]), runs
            slots.append(slot)
            if self.schedule_day != now.date():
                summary = ", ".join(f"{r.label} bus {r.vehicle_name or '?'} at "
                                    f"{at_seconds(now, r.stop.time):%H:%M}" for r in runs)
                log.info("%s: %s", key, summary or "no runs today")
        with self.lock:
            self.slots = slots
        if not students:
            log.warning("This AlphaPortal account lists no students")

        sec = seconds_of_day(now)
        in_window = any(active_run(s.runs, sec, self.pre, self.post) for s in slots)
        if in_window:
            wait = 300
        else:
            starts = [r.plan_start - self.pre - sec for s in slots for r in s.runs
                      if r.plan_start - self.pre > sec]
            wait = min([3600] + [max(60, x) for x in starts])
        self.schedule_day = now.date()
        self.schedule_due = time.monotonic() + wait

    # -- polling -------------------------------------------------------------------
    def _poll(self, slot: Slot, now: datetime) -> bool:
        sec = seconds_of_day(now)
        run = active_run(slot.runs, sec, self.pre, self.post)
        if (run and (run.shift, run.vehicle_id)) != (slot.active and (slot.active.shift, slot.active.vehicle_id)):
            if run:
                log.info("%s: %s run window open (bus %s)", slot.key, run.label, run.vehicle_name)
            elif slot.active:
                log.info("%s: %s run window closed", slot.key, slot.active.label)
            with self.lock:
                slot.active = run
                slot.vehicle_id = run.vehicle_id if run else None
                slot.vehicle_name = run.vehicle_name if run else None
        self._publish_run(slot, now, sec)

        if run is None:
            nxt = next_run(slot.runs, sec, self.pre)
            text = (f"Next: {nxt.label} bus {nxt.vehicle_name or '?'} at "
                    f"{at_seconds(now, nxt.stop.time):%H:%M}") if nxt else "No more runs today"
            self.ha.status(slot.key, text, False)
            self._publish_eta(slot, nxt, now, active=False)
            return False

        loc = self.api.location(slot.student_id, run.shift)
        live_recent = (slot.last_live is not None
                       and time.monotonic() - slot.last_live < LIVE_PREFERRED_FOR)
        lat = _num((loc or {}).get("lat"))
        lon = _num((loc or {}).get("lng"))
        if lat is None or lon is None or (lat == 0 and lon == 0):
            if not live_recent:
                self.ha.status(slot.key, f"Waiting for {run.label} bus {run.vehicle_name or ''}".strip(), True)
                self._publish_eta(slot, run, now, active=True)
            return True

        # The REST payload names the bus actually reporting (it can be a substitute).
        with self.lock:
            if _int(loc.get("vehicleId")) is not None:
                slot.vehicle_id = _int(loc.get("vehicleId"))
            slot.vehicle_name = loc.get("vehicleOriginalID") or slot.vehicle_name

        reported = now
        t = _int(loc.get("time"))
        if t is not None:                       # local seconds after midnight
            reported = at_seconds(now, t)
            if reported > now + timedelta(hours=1):
                reported -= timedelta(days=1)
            # The operator's clock runs ~40 s ahead of ours in captured data;
            # don't show a position as reported in the future.
            reported = min(reported, now)
        age = (now - reported).total_seconds()
        stale = age > STALE_AFTER
        if not live_recent:
            self._publish_fix(slot, run, lat, lon, _num(loc.get("speed")), reported,
                              "poll", stale, accuracy=30)
        name = slot.vehicle_name or ""
        arrived = slot.progress.arrived_at if slot.progress else None
        if arrived is not None:
            when = datetime.fromtimestamp(arrived, self.cfg.tz)
            text = f"{run.label} bus {name} reached the stop at {when:%-I:%M %p}"
        elif live_recent or not stale:
            text = f"Tracking {run.label} bus {name}".strip()
        else:
            text = f"No signal from {run.label} bus {name} for {int(age // 60)} min"
        self.ha.status(slot.key, text, True)
        return True

    def _on_live_fix(self, vehicle_id: int, fix: dict) -> None:
        """Called from the live-feed thread."""
        with self.lock:
            slot = next((s for s in self.slots if s.active and s.vehicle_id == vehicle_id), None)
            if slot is None:
                return
            slot.last_live = time.monotonic()
            run = slot.active
        self._publish_fix(slot, run, fix["lat"], fix["lon"], fix.get("speed"),
                          self.clock(), "live", False, accuracy=15)

    def _publish_fix(self, slot: Slot, run: Run, lat: float, lon: float, speed: float | None,
                     reported: datetime, source: str, stale: bool, accuracy: int) -> None:
        dist = None
        if run.stop.lat is not None and run.stop.lon is not None:
            dist = haversine_m(lat, lon, run.stop.lat, run.stop.lon) / 1000
        self.ha.position(slot.key, lat=lat, lon=lon, accuracy=accuracy, speed=speed,
                         distance_km=dist, reported=reported, source=source,
                         vehicle=slot.vehicle_name, shift=run.label, stale=stale)
        if not stale:
            now = self.clock()
            with self.lock:
                prog = self._progress_for(slot, run, now)
                if prog is not None:
                    prog.update(reported.timestamp(), lat, lon)
            self._publish_eta(slot, run, now, active=True)

    # -- arrival estimate -----------------------------------------------------------
    def _route_for(self, run: Run) -> Route | None:
        key = (run.polyline, run.stop.lat, run.stop.lon)
        if key not in self._routes:
            self._routes[key] = Route.from_polyline(run.polyline, run.stop.lat, run.stop.lon)
        return self._routes[key]

    def _progress_for(self, slot: Slot, run: Run, now: datetime) -> Progress | None:
        """Today's progress tracker for this run (call with self.lock held)."""
        ident = (now.date(), run.shift, run.run_id, run.polyline)
        if slot.progress_id != ident:
            route = self._route_for(run)
            slot.progress = Progress(route) if route else None
            slot.progress_id, slot.arrival_logged = ident, False
        return slot.progress

    @staticmethod
    def _history_key(run: Run) -> str:
        return f"{run.label}:{run.stop_id or run.stop.name}"

    def _publish_eta(self, slot: Slot, run: Run | None, now: datetime, active: bool) -> None:
        if run is None:
            self.ha.eta(slot.key, None, None, {"method": None})
            return
        key = self._history_key(run)
        midnight = at_seconds(now, 0)
        with self.lock:
            prog = self._progress_for(slot, run, now) if active else None
            route = prog.route if prog else self._route_for(run)
            learned = None
            if prog is not None and prog.along is not None:
                learned = self.history.remaining_at(key, route, prog.along)
            typical = self.history.typical_arrival(key, route)
            pace = None
            if route is not None and run.run_start is not None and run.stop.time > run.run_start:
                pace = route.stop_m / (run.stop.time - run.run_start)
            est = estimate(prog, now.timestamp(),
                           timetable_eta=at_seconds(now, run.stop.time).timestamp(),
                           timetable_pace=pace, learned_remaining=learned,
                           typical_eta=(midnight + timedelta(seconds=typical)).timestamp()
                           if typical is not None else None)
            newly_arrived = (prog is not None and prog.arrived_at is not None
                             and not slot.arrival_logged)
            if newly_arrived:
                slot.arrival_logged = True
                arrival = datetime.fromtimestamp(prog.arrived_at, self.cfg.tz)
                self.history.record(key, now.date().isoformat(), prog,
                                    seconds_of_day(arrival))
            learned_runs = self.history.count(key, route)
        if newly_arrived:
            log.info("%s: %s bus reached the stop at %s (timetable %s)", slot.key, run.label,
                     f"{arrival:%H:%M:%S}", f"{at_seconds(now, run.stop.time):%H:%M}")

        eta_dt = datetime.fromtimestamp(est.eta, self.cfg.tz).replace(microsecond=0)
        minutes = None
        if active:
            minutes = 0 if est.method == "arrived" else max(
                0, math.ceil((est.eta - now.timestamp()) / 60))
        self.ha.eta(slot.key, eta_dt, minutes, {
            "method": est.method,
            "shift": run.label,
            "on_route": est.on_route,
            "route_km_to_stop": None if est.remaining_m is None else round(est.remaining_m / 1000, 2),
            "timetable": at_seconds(now, run.stop.time).isoformat(),
            "learned_runs": learned_runs,
            "route_known": route is not None,
        })

    def _publish_run(self, slot: Slot, now: datetime, sec: int) -> None:
        shown = slot.active or next_run(slot.runs, sec, self.pre) or (slot.runs[-1] if slot.runs else None)
        sig = (now.date(), shown, tuple(slot.runs))
        if sig == slot.run_sig:
            return
        slot.run_sig = sig
        if shown is None:
            self.ha.run(slot.key, None, {"runs_today": []})
            return
        start, end = shown.window(self.pre, self.post)
        info = {
            "shift": shown.label,
            "vehicle": shown.vehicle_name,
            "stop": shown.stop.name,
            "stop_latitude": shown.stop.lat,
            "stop_longitude": shown.stop.lon,
            "school_time": at_seconds(now, shown.school.time).isoformat()
            if shown.school else None,
            "tracking_from": at_seconds(now, start).isoformat(),
            "tracking_until": at_seconds(now, end).isoformat(),
            "runs_today": [{"shift": r.label, "vehicle": r.vehicle_name,
                            "stop_time": at_seconds(now, r.stop.time).isoformat()}
                           for r in slot.runs],
        }
        self.ha.run(slot.key, at_seconds(now, shown.stop.time), info)

    def _update_vendor(self) -> None:
        if not self.vendor:
            return
        with self.lock:
            vehicles = {s.vehicle_id for s in self.slots if s.active and s.vehicle_id is not None}
        self.vendor.ensure(self.session.access_token, self.session.account_id, vehicles)
