"""Arrival-time estimate for the student's stop.

The route is fixed: AlphaPortal sends the run's planned path as an encoded
polyline on the student's stop. We track how far along that path the bus has
got ("progress"), then estimate how long the rest takes:

  * pace  - remaining route distance at a blend of the bus's pace over the
            last 5 minutes and the timetable's pace for this run
  * learned - how long the bus took from the same point on earlier runs
            (median of past runs; recorded automatically after each arrival)

With past runs available the two are averaged. In a backtest on three captured
runs this was within ~1-2 minutes over the last 10 minutes, while the printed
timetable was off by 8-16 minutes.

Progress only moves forward. Real routes loop back on themselves and include
out-and-back spurs, where a single GPS point lies on the route twice; matching
only a little behind / ahead of the last position avoids jumping between them,
with a fallback to re-acquire further along after a detour.
"""

from __future__ import annotations

import json
import logging
import math
import os
import statistics
import time
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

ACQUIRE_M = 40          # how close to the route the bus must be to start tracking
MATCH_M = 60            # normal match distance
LOST_M = 150            # further than this from the route: ignore the fix
BACK_M = 100            # GPS jitter allowance behind the last progress
AHEAD_M = 2000          # normal search window ahead of the last progress
ARRIVED_M = 30          # within this of the stop along the route = arrived
RESET_AFTER = 3         # consecutive good matches well behind us -> start over
RESET_WITHIN = 1000     # ...but only within the first km tracked
PACE_WINDOW = 300       # seconds of recent movement used for live pace
MIN_PACE, MAX_PACE = 2.0, 20.0     # m/s bounds for any pace we use
LIVE_WEIGHT = 0.5       # share of live pace vs timetable pace
SLOW_NEVER_DELAYS = True  # live pace can only bring the estimate earlier
KEEP_RUNS = 15          # learned runs kept per stop & shift


def decode_polyline(encoded: str, precision: int = 5) -> list[tuple[float, float]]:
    """Google encoded polyline -> [(lat, lon), ...]."""
    factor = 10 ** precision
    coords, index, lat, lng = [], 0, 0, 0
    while index < len(encoded):
        values = []
        for _ in range(2):
            shift = result = 0
            while True:
                if index >= len(encoded):
                    return coords
                byte = ord(encoded[index]) - 63
                index += 1
                result |= (byte & 0x1F) << shift
                shift += 5
                if byte < 0x20:
                    break
            values.append(~(result >> 1) if result & 1 else result >> 1)
        lat += values[0]
        lng += values[1]
        coords.append((lat / factor, lng / factor))
    return coords


def _haversine(lat1, lon1, lat2, lon2) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


class Route:
    """A run's planned path, measured in metres from its start."""

    def __init__(self, points: list[tuple[float, float]], stop_lat: float, stop_lon: float):
        if len(points) < 2:
            raise ValueError("route needs at least two points")
        self.points = points
        self.cum = [0.0]
        for a, b in zip(points, points[1:]):
            self.cum.append(self.cum[-1] + _haversine(*a, *b))
        self.length = self.cum[-1]
        # Where the student's stop sits along the path.
        best = self.project(stop_lat, stop_lon)
        self.stop_m = best[1] if best else self.length
        self.stop_off = best[0] if best else float("inf")

    @classmethod
    def from_polyline(cls, encoded: str | None, stop_lat, stop_lon) -> "Route | None":
        if not encoded or stop_lat is None or stop_lon is None:
            return None
        try:
            route = cls(decode_polyline(encoded), stop_lat, stop_lon)
        except ValueError:
            return None
        # A path that doesn't pass the stop is no use for an ETA.
        return route if route.stop_off <= 150 else None

    def project(self, lat: float, lon: float, lo: float = -math.inf,
                hi: float = math.inf) -> tuple[float, float] | None:
        """(metres off the route, metres along it) for the nearest point between lo and hi."""
        kx = 111320.0 * math.cos(math.radians(lat))
        ky = 110540.0
        best = None
        pts, cum = self.points, self.cum
        for j in range(len(pts) - 1):
            if cum[j + 1] < lo or cum[j] > hi:
                continue
            ax, ay = (pts[j][1] - lon) * kx, (pts[j][0] - lat) * ky
            bx, by = (pts[j + 1][1] - lon) * kx, (pts[j + 1][0] - lat) * ky
            dx, dy = bx - ax, by - ay
            seg2 = dx * dx + dy * dy
            t = 0.0 if seg2 == 0 else max(0.0, min(1.0, -(ax * dx + ay * dy) / seg2))
            along = cum[j] + t * (cum[j + 1] - cum[j])
            if not lo <= along <= hi:
                continue
            off = math.hypot(ax + t * dx, ay + t * dy)
            if best is None or off < best[0]:
                best = (off, along)
        return best


@dataclass
class Progress:
    """How far one bus has got along one run's route today."""

    route: Route
    samples: list[tuple[float, float]] = field(default_factory=list)   # (epoch s, metres)
    arrived_at: float | None = None
    _behind: int = 0

    @property
    def along(self) -> float | None:
        return self.samples[-1][1] if self.samples else None

    @property
    def remaining_m(self) -> float | None:
        return None if self.along is None else max(0.0, self.route.stop_m - self.along)

    def update(self, ts: float, lat: float, lon: float) -> bool:
        """Feed a position. Returns True if it matched the route."""
        if self.samples and ts <= self.samples[-1][0]:
            return False
        r = self.route
        last = self.along
        if last is None:
            hit = r.project(lat, lon, hi=r.stop_m)
            if not hit or hit[0] > ACQUIRE_M:
                return False
            along = hit[1]
        else:
            hit = r.project(lat, lon, lo=last - BACK_M, hi=last + AHEAD_M)
            if not hit or hit[0] > MATCH_M:
                ahead = r.project(lat, lon, lo=last + BACK_M)
                if ahead and ahead[0] <= ACQUIRE_M:
                    hit = ahead
            if not hit or hit[0] > LOST_M:
                self._check_restart(ts, lat, lon, last)
                return False
            self._behind = 0
            along = max(last, hit[1])
        if self.arrived_at is None and along >= r.stop_m - ARRIVED_M:
            if self.samples:
                t0, a0 = self.samples[-1]
                frac = 0.0 if along == a0 else (r.stop_m - ARRIVED_M - a0) / (along - a0)
                self.arrived_at = t0 + (ts - t0) * max(0.0, min(1.0, frac))
            else:
                self.arrived_at = ts
        self.samples.append((ts, along))
        if len(self.samples) > 5000:
            del self.samples[:1000]
        return True

    def _check_restart(self, ts, lat, lon, last) -> None:
        """We may have latched onto the route too far along (e.g. while the bus
        crossed it on an earlier run). Several clean matches well behind us
        mean the real run has started: begin again from there."""
        # Only early on: mid-run, drivers sometimes take a stretch of the route
        # in the opposite order, which must not throw progress backwards.
        if self.arrived_at is not None or last - self.samples[0][1] > RESET_WITHIN:
            self._behind = 0
            return
        hit = self.route.project(lat, lon, hi=last - 500)
        if hit and hit[0] <= ACQUIRE_M:
            self._behind += 1
            if self._behind >= RESET_AFTER:
                log.info("Route progress reset (%.1f km -> %.1f km)", last / 1000, hit[1] / 1000)
                self.samples = [(ts, hit[1])]
                self._behind = 0
        else:
            self._behind = 0

    def live_pace(self) -> float | None:
        """Metres per second along the route over the last few minutes."""
        if len(self.samples) < 2:
            return None
        t1, a1 = self.samples[-1]
        i = len(self.samples) - 1
        while i > 0 and t1 - self.samples[i - 1][0] <= PACE_WINDOW:
            i -= 1
        t0, a0 = self.samples[i]
        if t1 - t0 < 60 or a1 - a0 < 50:
            return None
        return (a1 - a0) / (t1 - t0)


class History:
    """Past runs' arrival profiles, so estimates improve with each school day."""

    def __init__(self, path: Path):
        self.path = Path(path)
        try:
            self.data = json.loads(self.path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            self.data = {}

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data))
        os.replace(tmp, self.path)

    def _compatible(self, key: str, route: Route) -> list[dict]:
        """Past runs on (essentially) the same path - the route can be re-planned."""
        return [r for r in self.data.get(key, [])
                if abs(r["length"] - route.length) <= 0.02 * route.length
                and abs(r["stop_m"] - route.stop_m) <= 100]

    def record(self, key: str, day: str, progress: Progress, arrival_sod: int) -> None:
        if progress.arrived_at is None:
            return
        profile, next_mark = [], 0.0
        for ts, along in progress.samples:
            if ts > progress.arrived_at:
                break
            if along >= next_mark:
                profile.append([round(along), round(progress.arrived_at - ts)])
                next_mark = along + 100
        if len(profile) < 3:
            return
        runs = [r for r in self.data.get(key, []) if r["day"] != day]
        runs.append({"day": day, "length": round(progress.route.length),
                     "stop_m": round(progress.route.stop_m),
                     "arrival_sod": arrival_sod, "profile": profile})
        self.data[key] = runs[-KEEP_RUNS:]
        try:
            self._save()
        except OSError as err:
            log.warning("Couldn't save ETA history: %s", err)

    def count(self, key: str, route: Route | None) -> int:
        if route is None:
            return 0
        return len(self._compatible(key, route))

    def remaining_at(self, key: str, route: Route, along: float) -> float | None:
        """Median seconds past runs took from `along` to the stop."""
        found = []
        for run in self._compatible(key, route):
            prof = run["profile"]
            for (a1, s1), (a2, s2) in zip(prof, prof[1:]):
                if a1 <= along <= a2:
                    f = 0.0 if a2 == a1 else (along - a1) / (a2 - a1)
                    found.append(s1 + (s2 - s1) * f)
                    break
        return statistics.median(found) if found else None

    def typical_arrival(self, key: str, route: Route | None) -> int | None:
        """Median arrival time (seconds after midnight) on past runs."""
        if route is None:
            return None
        times = [r["arrival_sod"] for r in self._compatible(key, route)]
        return int(statistics.median(times)) if times else None


@dataclass
class Estimate:
    eta: float                  # epoch seconds
    method: str                 # arrived | live | live+learned | typical | timetable
    remaining_m: float | None
    on_route: bool


def estimate(progress: Progress | None, now: float, *, timetable_eta: float,
             timetable_pace: float | None, learned_remaining: float | None,
             typical_eta: float | None) -> Estimate:
    """Best guess at when the bus reaches the stop."""
    if progress is not None and progress.arrived_at is not None:
        return Estimate(progress.arrived_at, "arrived", 0.0, True)
    if progress is None or not progress.samples:
        if typical_eta is not None:
            return Estimate(max(now, typical_eta), "typical", None, False)
        return Estimate(max(now, timetable_eta), "timetable", None, False)

    remaining = progress.remaining_m
    last_ts = progress.samples[-1][0]
    sched = min(MAX_PACE, max(MIN_PACE, timetable_pace or 8.0))
    live = progress.live_pace()
    pace = sched if live is None else (
        LIVE_WEIGHT * min(MAX_PACE, max(MIN_PACE, live)) + (1 - LIVE_WEIGHT) * sched)
    if SLOW_NEVER_DELAYS:
        # Detours and stops make progress along the planned line look slow even
        # when the bus is moving quickly. Arriving later than predicted is the
        # costly mistake (you miss the bus), so live pace may only speed it up.
        pace = max(pace, sched)
    seconds = remaining / pace
    method = "live"
    if learned_remaining is not None:
        seconds = (seconds + learned_remaining) / 2
        method = "live+learned"
    return Estimate(max(now, last_ts + seconds), method, remaining, True)
