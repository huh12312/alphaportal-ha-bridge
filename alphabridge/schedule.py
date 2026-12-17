"""Today's runs for a student, and whether one is happening now.

Mirrors the AlphaPortal map page: a run is shown from (planned start -
pre-roll) until (planned end + post-roll), with the padding coming from the
operator's application settings. AM runs go student stop -> school, PM runs go
school -> student stop. Stop times are seconds after local midnight.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta

AM, PM = 0, 1
STUDENT_STOP, SCHOOL_STOP = 2, 3
FINISHED_GRACE = 15 * 60   # keep tracking briefly after the run reports done


def _num(value) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _int(value) -> int | None:
    n = _num(value)
    return int(n) if n is not None else None


@dataclass(frozen=True)
class Stop:
    name: str
    lat: float | None
    lon: float | None
    time: int                 # planned, seconds after midnight
    actual: int | None        # reported arrival, once it happens


@dataclass(frozen=True)
class Run:
    shift: int
    vehicle_id: int | None
    vehicle_name: str | None
    run_id: str | None
    stop: Stop                # the student's stop
    school: Stop | None
    plan_start: int
    plan_end: int
    actual_start: int | None
    actual_end: int | None
    polyline: str | None = None     # planned path (encoded), passes the student's stop
    run_start: int | None = None    # when the run is timetabled to begin
    stop_id: str | None = None

    @property
    def label(self) -> str:
        return "AM" if self.shift == AM else "PM"

    def window(self, pre: int, post: int) -> tuple[int, int]:
        start, end = self.plan_start - pre, self.plan_end + post
        if self.actual_end is not None:
            end = min(end, self.actual_end + FINISHED_GRACE)
        return start, end


def _stop(raw: dict) -> Stop | None:
    t = _int(raw.get("time"))
    if t is None:
        return None
    return Stop(name=str(raw.get("stopName") or raw.get("saText") or "Stop").strip(),
                lat=_num(raw.get("saLat")), lon=_num(raw.get("saLng")),
                time=t, actual=_int(raw.get("actualTime")))


def _stop_type(raw: dict) -> int | None:
    return _int(raw.get("busStopTypeId"))


def _build(block: dict, shift: int) -> Run | None:
    raws = [s for s in block.get("stops") or [] if _int(s.get("time")) is not None]
    if not raws:
        return None
    by_time = sorted(raws, key=lambda s: _int(s["time"]))
    students = [s for s in by_time if _stop_type(s) == STUDENT_STOP]
    schools = [s for s in by_time if _stop_type(s) == SCHOOL_STOP]
    if shift == AM:
        student = students[0] if students else by_time[0]
        school = schools[-1] if schools else None
        start, end = student, school or by_time[-1]
    else:
        student = students[-1] if students else by_time[-1]
        school = schools[0] if schools else None
        start, end = school or by_time[0], student

    holder = next((s for s in raws if s.get("substitutedVehicleId") is not None
                   or s.get("vehicleId") is not None), {})
    sub_id = _int(holder.get("substitutedVehicleId"))
    vehicle_id = sub_id if sub_id is not None else _int(holder.get("vehicleId"))
    vehicle_name = (holder.get("substitutedVehicleName") if sub_id is not None else None) \
        or holder.get("vehicleName") or holder.get("itineraryOriginalId")

    s_stop, e_stop = _stop(start), _stop(end)
    path = student.get("polyLine") or next(
        (s.get("polyLine") for s in raws if s.get("polyLine")), None)
    run_start = _int(student.get("runStartTime"))
    if run_start is None:
        run_start = next((_int(s.get("runStartTime")) for s in raws
                          if _int(s.get("runStartTime")) is not None), None)
    return Run(shift=shift, vehicle_id=vehicle_id,
               vehicle_name=str(vehicle_name) if vehicle_name else None,
               run_id=str(holder["runId"]) if holder.get("runId") is not None else None,
               stop=_stop(student), school=_stop(school) if school else None,
               plan_start=s_stop.time, plan_end=e_stop.time,
               actual_start=s_stop.actual, actual_end=e_stop.actual,
               polyline=path if isinstance(path, str) else None, run_start=run_start,
               stop_id=str(student["busStopId"]) if student.get("busStopId") is not None else None)


def js_weekday(day: datetime) -> int:
    """AlphaPortal calendars use JavaScript weekdays: Sunday=0 ... Saturday=6."""
    return day.isoweekday() % 7


def runs_for_day(student: dict, weekday: int) -> list[Run]:
    runs = []
    for key, shift in (("morningStops", AM), ("afternoonStops", PM)):
        candidates = []
        for block in student.get(key) or []:
            days = {_int(d) for d in block.get("calendar") or []}
            if weekday not in days:
                continue
            run = _build(block, shift)
            if run:
                candidates.append(run)
        if candidates:
            runs.append(min(candidates, key=lambda r: r.plan_start))
    return sorted(runs, key=lambda r: r.plan_start)


def active_run(runs: list[Run], now_sec: int, pre: int, post: int) -> Run | None:
    for run in runs:
        start, end = run.window(pre, post)
        if start <= now_sec <= end:
            return run
    return None


def next_run(runs: list[Run], now_sec: int, pre: int) -> Run | None:
    upcoming = [r for r in runs if r.plan_start - pre > now_sec]
    return upcoming[0] if upcoming else None


def at_seconds(day: datetime, seconds: int) -> datetime:
    """Seconds after local midnight on `day` -> aware datetime."""
    midnight = day.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight + timedelta(seconds=seconds)


def seconds_of_day(now: datetime) -> int:
    return now.hour * 3600 + now.minute * 60 + now.second


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))
