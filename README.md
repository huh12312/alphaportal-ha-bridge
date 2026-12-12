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
- [Building it yourself instead](#building-it-yourself-instead)
- [Signing in (one time)](#signing-in-one-time)
- [In Home Assistant](#in-home-assistant)
- [Settings](#settings)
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
docker compose run --rm busroute seed     # one time - see "Signing in" below
docker compose run --rm busroute check    # today's runs (add `monday` etc. for another day)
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

## Building it yourself instead

If you'd rather not pull a prebuilt image:

```bash
git clone https://github.com/huh12312/alphaportal-ha-bridge.git
cd alphaportal-ha-bridge
cp .env.example .env              # fill in MQTT_USER / MQTT_PASS (and MQTT_HOST)
docker compose -f docker-compose.yml -f docker-compose.build.yml build
docker compose -f docker-compose.yml -f docker-compose.build.yml run --rm busroute seed
docker compose -f docker-compose.yml -f docker-compose.build.yml up -d
```

`docker-compose.build.yml` only adds `build: .` and a local image name. The
service, volume and settings are the same as the Docker Hub version, so you
can switch between the two later without signing in again.

## Signing in (one time)

AlphaPortal's password login needs a Google reCAPTCHA, so no script can do
it, and this project never asks for your password. Instead, you sign in once
in a browser and give the container that session's **refresh token**.

AlphaPortal sessions last 30 days, and each renewal returns a fresh 30-day
token. The container renews every few hours, so the session never lapses
while it's running. The current token is stored in `/data/session.json` on
the volume, with file mode 600.

1. In a desktop browser, open a **private/incognito window** and sign in at
   <https://alphaportal.app>.
2. Press **F12 → Console** and run the command below. Chrome may first ask
   you to type `allow pasting`.

   ```js
   copy(JSON.parse(localStorage.user).User.RefreshToken)
   ```

3. On the server, run `docker compose run --rm busroute seed` and paste when
   prompted. The input is hidden. It checks the token with AlphaPortal
   straight away.
4. **Close the private window. Don't click Log out**, because that can end
   the session on AlphaPortal's side.

Why a private window: every sign-in is its own session, and each refresh
replaces that session's token. If the container and a browser shared one
session, one of them would end up holding an already-used token. A session
only the container uses avoids that. The phone app has its own sign-in and
isn't affected.

The whole `localStorage.user` value is accepted too. To seed without a
prompt: `docker compose run --rm -T busroute seed < token.txt`.

If you ever need to sign in again, for example after the container was off
for more than 30 days, run `seed` again. A running container picks up the new
token within 30 seconds.

## In Home Assistant

The entities appear under **Settings → Devices & services → MQTT**, as the
devices **School bus** and **AlphaPortal bridge**:

| Entity | What it is |
| --- | --- |
| `device_tracker.school_bus` | Bus GPS position. Its state is the zone it's in (`home`, `not_home`, …). Attributes: `vehicle`, `shift`, `source` (`live` = 5-second feed, `poll` = every minute), `stale` |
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
- [`automations.yaml`](homeassistant/automations.yaml): a "bus within 1 mile"
  phone alert and a "sign-in needs renewing" alert. Change
  `notify.mobile_app_YOUR_PHONE` to your phone's notify action.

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
