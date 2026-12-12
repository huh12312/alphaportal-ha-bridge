"""Command line.

  python -m alphabridge run     # the service (default)
  python -m alphabridge seed    # store a refresh token from a browser sign-in
  python -m alphabridge check   # one-off: sign-in status, today's runs, bus position
"""

from __future__ import annotations

import getpass
import json
import logging
import signal
import sys
from datetime import datetime

from .api import AlphaPortal
from .config import Config
from .schedule import active_run, at_seconds, js_weekday, runs_for_day, seconds_of_day
from .session import Session, SessionDead, parse_seed
from .web import Transient

SEED_HELP = """\
To get a refresh token:
  1. In a desktop browser, sign in at https://alphaportal.app
  2. Open DevTools (F12) -> Console, and run:
       copy(JSON.parse(localStorage.user).User.RefreshToken)
     (Chrome may ask you to type "allow pasting" first.)
  3. Paste below. Then close that tab and don't use AlphaPortal in that browser
     again - this bridge now owns that sign-in. The phone app is unaffected.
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


def cmd_check(cfg: Config) -> int:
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
        print(f"Sign-in OK, good until {session.refresh_expires.astimezone(cfg.tz):%Y-%m-%d %H:%M}")
        print(f"Tracking window: {pre // 60} min before to {post // 60} min after each run")
        for n, student in enumerate(api.students(), 1):
            data = api.student(student["studentId"])
            runs = runs_for_day(data, js_weekday(now))
            print(f"Student {n}: {len(runs)} run(s) today")
            for r in runs:
                start, end = r.window(pre, post)
                print(f"  {r.label}: bus {r.vehicle_name}, stop {r.stop.name!r} at "
                      f"{at_seconds(now, r.stop.time):%H:%M}; tracked "
                      f"{at_seconds(now, start):%H:%M}-{at_seconds(now, end):%H:%M}")
            run = active_run(runs, seconds_of_day(now), pre, post)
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
    commands = {"run": cmd_run, "seed": cmd_seed, "check": cmd_check}
    if cmd not in commands:
        print(__doc__)
        return 2
    return commands[cmd](cfg)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
