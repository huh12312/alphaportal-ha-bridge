# AlphaPortal → Home Assistant bridge

[![Docker Image](https://img.shields.io/docker/v/masterhuh/alphaportal-ha-bridge?sort=semver&label=docker)](https://hub.docker.com/r/masterhuh/alphaportal-ha-bridge)
[![Build](https://github.com/huh12312/alphaportal-ha-bridge/actions/workflows/docker.yml/badge.svg)](https://github.com/huh12312/alphaportal-ha-bridge/actions/workflows/docker.yml)

A small Docker container that follows your child's school bus in
**AlphaPortal** (AlphaRoute's parent app) and publishes it to an MQTT broker.
Home Assistant picks it up through MQTT discovery as
`device_tracker.school_bus` plus a few sensors. The bus then shows on the map
card, works with zones, and can trigger automations such as "bus is 1 mile
away".

There's no browser inside and your password is never used. It's a single
Python process on the slim Python base image, built for `linux/amd64` and
`linux/arm64` (including Raspberry Pi 4/5).

> **Unofficial.** This project is not affiliated with or endorsed by
> AlphaRoute. It signs in as you, using your own parent account, and makes the
> same requests the AlphaPortal web page makes. If AlphaRoute changes its app,
> this may stop working until it's updated.

## Contents

- [Requirements](#requirements)
- [Quick start (Docker Hub image)](#quick-start-docker-hub-image)
- [Adding it to an existing compose stack](#adding-it-to-an-existing-compose-stack)
- [Building it yourself instead](#building-it-yourself-instead)
- [Signing in (one time)](#signing-in-one-time)
- [In Home Assistant](#in-home-assistant)
- [Settings](#settings)
- [Arrival estimate](#arrival-estimate)
- [How it works](#how-it-works)
- [Troubleshooting](#troubleshooting)
- [Development](#development)

## Requirements

- An AlphaPortal parent account that can see the bus on the map at
  <https://alphaportal.app>
- An MQTT broker, such as Mosquitto, that Home Assistant already uses, with
  HA's MQTT integration set up. Discovery is on by default.
- Docker with the Compose plugin, on a machine that can reach both the
  broker and the internet

## Quick start (Docker Hub image)

Make a folder on your server with two files.

**`docker-compose.yml`**

```yaml
services:
  busroute:
    image: masterhuh/alphaportal-ha-bridge:latest
    restart: always
    environment:
      - TZ=America/New_York          # your time zone
      - MQTT_HOST=${MQTT_HOST:-mqtt} # broker hostname or IP
      - MQTT_PORT=1883
      - MQTT_USER=${MQTT_USER}
      - MQTT_PASS=${MQTT_PASS}
    volumes:
      - busroute-data:/data          # keeps the sign-in; don't delete
    networks:
      - mqtt                         # see note below

networks:
  mqtt:
    name: MQTT_network               # the Docker network your broker is on
    external: true

volumes:
  busroute-data:
```

**`.env`**

```ini
MQTT_HOST=mqtt
MQTT_USER=your-mqtt-user
MQTT_PASS=your-mqtt-password
```

Then:

```bash
docker compose pull
docker compose run --rm --no-deps busroute seed    # one time: see "Signing in" below
docker compose run --rm --no-deps busroute check   # today's runs (or: check monday)
docker compose up -d
docker compose logs -f busroute
```

**Networking note:** if your broker runs in Docker, put this container on the
same Docker network and use the broker's service or container name as
`MQTT_HOST`. List networks with `docker network ls`, and change `MQTT_network`
above to match. If the broker runs elsewhere, delete both `networks:` blocks
and set `MQTT_HOST` to its IP address or hostname.

**Updating:** `docker compose pull && docker compose up -d`. The sign-in is
kept on the `busroute-data` volume.

Image tags: `latest` follows the main branch, `1.2.3` / `1.2` are releases,
and `sha-abc1234` is a specific commit.

## Adding it to an existing compose stack

If your broker already lives in a compose file (Mosquitto next to TeslaMate,
Zigbee2MQTT and so on), you can add the bridge as one more service there:

```yaml
services:
  # ...your existing services, including the broker (here called `mqtt`)...

  busroute:
    image: masterhuh/alphaportal-ha-bridge:latest
    restart: always
    depends_on:
      - mqtt
    environment:
      - TZ=America/New_York
      - MQTT_HOST=mqtt               # the broker's service name in this file
      - MQTT_PORT=1883
      - MQTT_USER=${MQTT_USER}       # reuse the variables your stack already has
      - MQTT_PASS=${MQTT_PASS}
    volumes:
      - busroute-data:/data
    networks:
      - <a network the broker is also on>

volumes:
  # ...your existing volumes...
  busroute-data:                     # must be declared here, or compose errors with
                                     # "refers to undefined volume busroute-data"
```

Then use the same `-f` / `-p` options as for the rest of that stack. See
[Step 2](#step-2-seed-the-token-on-the-server), and pass `--no-deps` to
`run` so it doesn't try to start a second copy of the broker.

## Building it yourself instead

If you'd rather not pull a prebuilt image:

```bash
git clone https://github.com/huh12312/alphaportal-ha-bridge.git
cd alphaportal-ha-bridge
cp .env.example .env              # fill in MQTT_USER / MQTT_PASS (and MQTT_HOST)
docker compose -f docker-compose.yml -f docker-compose.build.yml build
docker compose -f docker-compose.yml -f docker-compose.build.yml run --rm --no-deps busroute seed
docker compose -f docker-compose.yml -f docker-compose.build.yml up -d
```

`docker-compose.build.yml` only adds `build: .` and a local image name. The
service, volume and settings are the same as the Docker Hub version, so you
can switch between the two later without signing in again.

## Signing in (one time)

AlphaPortal's password login needs a Google reCAPTCHA, so no script can do
it, and this project never asks for your password. Instead, you sign in once
in a browser, copy that session's **refresh token**, and give it to the
container with the `seed` command.

AlphaPortal sessions last 30 days, and each renewal returns a fresh 30-day
token. The container renews every few hours, so the session never lapses
while it's running. The current token is stored in `/data/session.json` on
the `busroute-data` volume, with file mode 600. It isn't in your compose file
or `.env`, and it shouldn't be: once the container renews it, a copy saved
anywhere else stops working.

There are three steps: **get the token** in a browser (desktop, or phone or
tablet), **seed it** on the server, then **close the browser tab**.

**Use a private/incognito window.** Every sign-in is its own session, and
each renewal replaces that session's token. If the container and a browser
shared one session, one of them would end up holding an already-used token.
A private window gives the container a session nothing else uses. **Don't
click Log out** in it, because that can end the session on AlphaPortal's
side; just close it. The phone app has its own sign-in and isn't affected.

### Step 1a: get the token on a desktop browser

1. Open a **private/incognito window** and sign in at
   <https://alphaportal.app>. Wait for the app to load.
2. Press **F12** and open the **Console** tab (on a Mac:
   <kbd>Cmd</kbd>+<kbd>Option</kbd>+<kbd>J</kbd> in Chrome, Brave or Edge).
3. Paste this and press Enter. Chrome-based browsers may first ask you to
   type `allow pasting`.

   ```js
   copy(JSON.parse(localStorage.user).User.RefreshToken)
   ```

   Nothing is printed. The token is now on your clipboard.
4. Leave the window open until step 2 succeeds.

### Step 1b: get the token on a phone or tablet

Mobile browsers have no console, so use a one-line JavaScript bookmark
(a bookmarklet) that shows the token in a box you can copy from. This works
in Brave and Chrome on Android, and in Brave on iPad.

1. **Make the bookmark (one time).** Bookmark any page, then edit the
   bookmark: name it `Get token` and replace its URL with this whole line:

   ```text
   javascript:(function(){try{prompt('AlphaPortal refresh token - copy it:',JSON.parse(localStorage.user).User.RefreshToken)}catch(e){alert('Sign in at alphaportal.app in this tab first')}})()
   ```

2. Open a **new private tab** and sign in at <https://alphaportal.app>. Wait
   for the app to load.
3. **Run the bookmark in that same tab:**
   - **Android:** tap the address bar, type `Get token`, and tap the bookmark
     when it appears in the suggestions.
   - **iPad/iPhone:** open the bookmarks menu and tap **Get token**.
4. A box appears with the token already filled in. Tap in it, choose
   **Select all**, then **Copy**, then tap **Cancel**.
5. Leave the tab open until step 2 succeeds.

If tapping the bookmark does nothing (some browser versions block
bookmarklets), type it into the address bar instead. Browsers strip
`javascript:` from pasted text, so in the AlphaPortal tab **type**
`javascript:` by hand, paste the rest of the line after it (starting at
`(function(){`), and tap Go.

To get from a tablet to the server, use an SSH app. Termius is free on
Android and iPad, and JuiceSSH and Blink Shell also work.

### Step 2: seed the token on the server

From the folder with your compose file:

```bash
docker compose pull busroute
docker compose run --rm --no-deps busroute seed
```

It prints short instructions and waits at:

```text
Refresh token (hidden):
```

**Paste the token and press Enter.** Nothing appears as you paste, because
the input is hidden like a password. To paste:

| Terminal | Paste with |
| --- | --- |
| Linux terminal | <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>V</kbd> |
| macOS Terminal / iTerm | <kbd>Cmd</kbd>+<kbd>V</kbd> |
| Windows Terminal / PowerShell | <kbd>Ctrl</kbd>+<kbd>V</kbd> or right-click |
| PuTTY | right-click |
| Termius / JuiceSSH (tablet) | long-press → **Paste** |

It worked if you see:

```text
Signed in. Without any activity this sign-in would last until 2027-01-11 14:59; ...
```

Now close the private browser window or tab, without logging out. Then
confirm:

```bash
docker compose run --rm --no-deps busroute check          # Sign-in OK + today's runs
docker compose run --rm --no-deps busroute check monday   # runs for another weekday
docker compose up -d busroute
docker compose logs --tail 20 busroute
```

If the container was already running, it notices the new sign-in within 30
seconds (`Found a new sign-in on disk; resuming`), so you don't need to
restart it.

**If pasting into the hidden prompt doesn't work**, use a temporary file:

```bash
nano token.txt                                          # paste, Ctrl+O, Enter, Ctrl+X
docker compose run --rm --no-deps -T busroute seed < token.txt
shred -u token.txt
```

`seed` also accepts the whole `localStorage.user` value instead of just the
token.

**If your compose file isn't named `docker-compose.yml`, or you use `-p`**
(common when it shares a stack with other services), every command needs
the same `-f` and `-p` as your normal `up`, with the options **before** the
subcommand:

```bash
docker compose -f my-stack.yml -p mystack run --rm --no-deps busroute seed
```

Or set them once for the shell session and keep using the short commands:

```bash
export COMPOSE_FILE=my-stack.yml
export COMPOSE_PROJECT_NAME=mystack
docker compose run --rm --no-deps busroute seed
```

**Signing in again** (for example after the container was off for more than
30 days, or if HA's `binary_sensor.alphaportal_bridge_sign_in` shows
**Problem**): repeat steps 1 and 2. You don't need to touch the compose file
or restart anything.

**Keep the token private.** It's a 30-day key to your AlphaPortal account.
Don't paste it into notes, chats or issues. After a successful `seed`, the
bridge replaces it and the copy you made stops working.

## In Home Assistant

The entities appear under **Settings → Devices & services → MQTT**, as the
devices **School bus** and **AlphaPortal bridge**:

| Entity | What it is |
| --- | --- |
| `device_tracker.school_bus` | Bus GPS position. Its state is the zone it's in (`home`, `not_home`, …). Attributes: `vehicle`, `shift`, `source` (`live` = 5-second feed, `poll` = every minute), `stale` |
| `sensor.school_bus_eta_at_stop` | **Estimated arrival at your stop**, from how far along its route the bus is (see [Arrival estimate](#arrival-estimate)). Attributes: `method`, `on_route`, `route_km_to_stop`, `learned_runs`, `timetable` |
| `sensor.school_bus_minutes_to_stop` | The same as minutes from now; `0` once the bus has reached the stop, empty outside a run |
| `sensor.school_bus_distance_to_stop` | Straight-line distance to your child's stop. HA converts it to miles if you use US units |
| `sensor.school_bus_scheduled_stop_time` | Today's planned time at the stop for the current or next run. Attributes list today's runs and the tracking window |
| `sensor.school_bus_status` | e.g. `Tracking AM bus A12`, `Waiting for PM bus P34`, `Next: PM bus P34 at 16:45`, `AlphaPortal sign-in needed` |
| `sensor.school_bus_last_position` | When the shown position was reported |
| `sensor.school_bus_speed` | km/h, or mph on a US-units HA |
| `binary_sensor.school_bus_tracking` | On while a run window is open |
| `binary_sensor.alphaportal_bridge_sign_in` | **Problem** when the sign-in can't be renewed and needs a new `seed` |
| `sensor.alphaportal_bridge_sign_in_expires` | When the saved sign-in would lapse if never renewed |

Ready-made examples are in [`homeassistant/`](homeassistant/):

- [`dashboard-card.yaml`](homeassistant/dashboard-card.yaml): a map with the
  bus's trail, plus a details panel
- [`automations.yaml`](homeassistant/automations.yaml): a "bus is 5 minutes
  away" phone alert, a distance-based alternative, and a "sign-in needs
  renewing" alert. Change `notify.mobile_app_YOUR_PHONE` to your phone's
  notify action.

More than one student on the account gives "School bus 2", and so on, in the
order AlphaPortal lists them.

## Settings

| Variable | Default | |
| --- | --- | --- |
| `MQTT_HOST` | `mqtt` | broker hostname or IP |
| `MQTT_PORT` | `1883` | |
| `MQTT_USER`, `MQTT_PASS` | — | leave empty if the broker allows anonymous clients |
| `TZ` | `America/New_York` | must match the school district's time zone |
| `BUS_NAME` | `School bus` | HA device name; sets entity IDs such as `device_tracker.school_bus` |
| `VENDOR_MQTT` | `true` | also use AlphaRoute's 5-second live feed |
| `POLL_SECONDS` | `60` | location poll interval during a run, minimum 30 (the web app uses 60) |
| `PRE_ROLL_MINUTES`, `POST_ROLL_MINUTES` | operator's setting | override how long before or after a run to track |
| `KEEPALIVE_HOURS` | `6` | how often to renew the sign-in when idle |
| `BASE_TOPIC` | `busroute` | MQTT topic prefix |
| `HA_DISCOVERY_PREFIX` | `homeassistant` | |

## Arrival estimate

AlphaPortal includes each run's planned path, a line along the streets
passing your stop. During a run the bridge works out how far along that path
the bus has got, then estimates the rest:

- **Pace:** the remaining distance along the route, at a blend of the bus's
  pace over the last 5 minutes and the timetable's pace for the run. A slow
  patch (traffic, a long stop, a detour) never pushes the estimate *later*
  than the timetable pace would. Being told too late is the costly mistake,
  so this errs early.
- **Learned:** after every run the bridge records how long the bus took from
  each point on the route to your stop, keeping the last 15 runs in
  `/data/eta_history.json`. Once it has some, the estimate averages the pace
  estimate with the median of those past runs. Before the bus is on its
  route, it shows the typical past arrival time instead of the timetable.

The `method` attribute says which was used: `timetable`, `typical`, `live`,
`live+learned` or `arrived`. Matching only moves forward along the route, so
loops, out-and-back streets, detours and stretches driven in a different
order don't throw it off. If the route is re-planned, older learned runs for
the old path are ignored automatically.

In a backtest on recorded runs from one route, the printed timetable was off
by 8–16 minutes (the morning bus was routinely early). Within the last 10
minutes, the estimate was typically within 1–2 minutes on a short morning
route. On a long afternoon route with highway stretches it was off by up to
about 9 minutes before it had learned any runs; that should shrink after a
few school days.

## How it works

- **When it polls:** it uses the same windows the AlphaPortal map uses. In
  the operator's default settings that's 60 minutes before each run until 150
  minutes after it. It stops 15 minutes after the run reports its last stop.
- **During a window:** it requests the bus location once a minute, the same
  as the web app does, and re-reads the schedule every 5 minutes so it picks
  up substitute buses.
- **Outside the windows:** it only re-reads the schedule hourly and renews
  the sign-in.
- **Live feed:** it also subscribes to AlphaRoute's own live feed, which is
  MQTT over WebSocket with roughly one position every 5 seconds, for the
  current bus. Some runs publish there and some don't, so the minute-by-minute
  poll always runs too. Live positions take priority whenever they arrive.
- **Its own messages:** it publishes retained messages under `busroute/…`,
  with discovery configs under `homeassistant/…`. When the container stops it
  publishes `busroute/status` = `offline` (also set as the MQTT last will),
  and HA shows the entities as unavailable.

## Troubleshooting

- **Status says `AlphaPortal sign-in needed`:** the refresh token was
  rejected or expired, for example because the container was off for more
  than 30 days or the same session was used in a browser. Run `seed` again.
- **`no configuration file provided: not found`:** you're not in the
  folder with the compose file, or it has a different name. Add
  `-f yourfile.yml`, or set `COMPOSE_FILE`.
- **`unknown flag: --rm` or `unknown shorthand flag: 'f'`:** the options are
  in the wrong order. Compose options (`-f`, `-p`) go before `run`, and `run`
  options (`--rm`, `--no-deps`, `-T`) go after it:
  `docker compose -f x.yml -p name run --rm --no-deps busroute seed`.
- **`Bind for 0.0.0.0:1883 failed: port is already allocated`** while
  seeding: compose is treating the command as a different project, so it
  tried to start a second broker. Use the same `-p` (or
  `COMPOSE_PROJECT_NAME`) as your running stack, and add `--no-deps`. The
  failed attempt leaves containers, volumes and networks named after your
  folder (`<folder>-mqtt-1`, `<folder>_busroute-data`, ...). List them with
  `docker ps -a`, `docker volume ls` and `docker network ls`, and remove only
  those leftovers.
- **`seed` says `AlphaPortal refused the refresh`:** the token was already
  used or has expired, for example because you logged out or the browser
  renewed it first. Sign in again in a fresh private window and copy a new
  one.
- **Status says `AlphaPortal unreachable`:** a network problem, or AlphaRoute
  is down. The bridge retries with backoff of up to 5 minutes. This doesn't
  count as a sign-in problem.
- **Nothing appears in HA:** check `docker compose logs busroute` for
  "Connected to MQTT broker". If the broker name doesn't resolve, the
  container isn't on the broker's Docker network; use the broker's IP. To see
  the raw messages, run `mosquitto_sub -t 'busroute/#' -v` on the broker.
- **Logs:** tokens are never written to the logs.
- **Docker health:** the container reports unhealthy if its main loop stalls
  for 10 minutes.

## Development

```bash
pip install -r requirements.txt
python -m unittest discover -s tests -v   # unit + integration tests against a mock API
tests/e2e/run.sh                          # real image + Mosquitto (password auth) + mock API
tests/e2e/ha_check.sh                     # ...plus a throwaway Home Assistant (US units)
```

[`tests/mock_api.py`](tests/mock_api.py) imitates the AlphaPortal endpoints
the bridge uses, including single-use rotating refresh tokens, with made-up
data.

On GitHub, Actions runs the tests on every push and pull request. Pushes to
`main` publish `latest` to Docker Hub, and `v*` tags publish versioned
images. Publishing needs the repository variable `DOCKERHUB_USERNAME` and the
secret `DOCKERHUB_TOKEN` (a Docker Hub access token with Read & Write
permission).

## License

[MIT](LICENSE). The only dependency is
[paho-mqtt](https://github.com/eclipse-paho/paho.mqtt.python) (EPL-2.0 /
EDL-1.0). AlphaRoute and AlphaPortal are trademarks of their owner and are
used here only to describe what this works with.
