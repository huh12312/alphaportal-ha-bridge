"""Command line.

  python -m alphabridge run     # the service (default)
  python -m alphabridge seed    # store a refresh token from a browser sign-in
  python -m alphabridge check   # one-off: sign-in status, today's runs, bus position
  python -m alphabridge check monday   # ...or the runs for another weekday
"""

from __future__ import annotations

import getpass
import json
import logging
import signal
import sys
from datetime import datetime, timedelta

from .api import AlphaPortal
from .config import Config
from .schedule import active_run, at_seconds, js_weekday, runs_for_day, seconds_of_day
from .session import Session, SessionDead, parse_seed
from .web import Transient

SEED_HELP = """\
To get a refresh token:
  1. In a private/incognito window, sign in at https://alphaportal.app
  2. Open DevTools (F12) -> Console, and run:
       copy(JSON.parse(localStorage.user).User.RefreshToken)
     (Chrome may ask you to type "allow pasting" first.)
  3. Paste below (input is hidden). Then close that window without logging
     out - this bridge now owns that sign-in. The phone app is unaffected.
On a phone or tablet: see "Step 1b" in the README for a bookmarklet.
https://github.com/huh12312/alphaportal-ha-bridge#signing-in-one-time
"""


def cmd_seed(cfg: Config) -> int:
    if sys.stdin.isatty():
        print(SEED_HELP)
        raw = getpass.getpass("Refresh token (hidden): ")
    else:
        raw = sys.stdin.read()
    try:
        token = parse_seed(raw)
    except ValueError as err:
        print(f"Not saved: {err}")
        return 1
    session = Session(cfg.session_file, cfg.api_base)
    try:
        session.seed(token)
    except SessionDead as err:
        print(f"AlphaPortal didn't accept it: {err}")
        return 1
    except Transient as err:
        print(f"Couldn't reach AlphaPortal ({err}); token saved, the service will retry.")
        return 1
    print(f"Signed in. Without any activity this sign-in would last until "
          f"{session.refresh_expires.astimezone(cfg.tz):%Y-%m-%d %H:%M}; the service "
          f"renews it every few hours, so it won't lapse while the container runs.")
    return 0


DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def _day(arg: str | None, now: datetime) -> datetime | None:
    """`monday`/`mon` -> the next such day (today if it matches)."""
    if not arg:
        return now
    matches = [i for i, d in enumerate(DAYS) if d.startswith(arg.lower()[:3])]
    if not matches:
        return None
    return now + timedelta(days=(matches[0] - now.weekday()) % 7)


def cmd_check(cfg: Config, day_arg: str | None = None) -> int:
    session = Session(cfg.session_file, cfg.api_base)
    if not session.seeded:
        print("No sign-in saved yet. Run the seed command first.")
        return 1
    api = AlphaPortal(session, cfg.api_base)
    try:
        session.refresh(force=True)
        pre, post = api.run_padding()
        pre = cfg.pre_roll if cfg.pre_roll is not None else pre
        post = cfg.post_roll if cfg.post_roll is not None else post
        now = datetime.now(cfg.tz)
        day = _day(day_arg, now)
        if day is None:
            print(f"Unknown day {day_arg!r}; use e.g. monday")
            return 2
        print(f"Sign-in OK, good until {session.refresh_expires.astimezone(cfg.tz):%Y-%m-%d %H:%M}")
        print(f"Tracking window: {pre // 60} min before to {post // 60} min after each run")
        for n, student in enumerate(api.students(), 1):
            data = api.student(student["studentId"])
            runs = runs_for_day(data, js_weekday(day))
            when = "today" if day.date() == now.date() else f"on {day:%A %b %-d}"
            print(f"Student {n}: {len(runs)} run(s) {when}")
            for r in runs:
                start, end = r.window(pre, post)
                print(f"  {r.label}: bus {r.vehicle_name}, stop {r.stop.name!r} at "
                      f"{at_seconds(now, r.stop.time):%H:%M}; tracked "
                      f"{at_seconds(now, start):%H:%M}-{at_seconds(now, end):%H:%M}")
            run = active_run(runs, seconds_of_day(now), pre, post) if day == now else None
            if run:
                print(f"  Now: {json.dumps(api.location(student['studentId'], run.shift))}")
    except (SessionDead, Transient) as err:
        print(f"Problem: {err}")
        return 1
    return 0


def cmd_run(cfg: Config) -> int:
    from .bridge import Bridge
    from .ha import HomeAssistant

    session = Session(cfg.session_file, cfg.api_base)
    bridge = Bridge(cfg, session, AlphaPortal(session, cfg.api_base), HomeAssistant(cfg))
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: bridge.stop_event.set())
    bridge.run()
    return 0


def main(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("paho").setLevel(logging.WARNING)
    cmd = argv[1] if len(argv) > 1 else "run"
    cfg = Config.from_env()
    if cmd == "check":
        return cmd_check(cfg, argv[2] if len(argv) > 2 else None)
    commands = {"run": cmd_run, "seed": cmd_seed}
    if cmd not in commands:
        print(__doc__)
        return 2
    return commands[cmd](cfg)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
