#!/usr/bin/env bash
# Build the image, seed it from the mock API, run it, and check what lands on MQTT.
set -euo pipefail
cd "$(dirname "$0")"
dc() { docker compose "$@"; }
trap 'dc down -v --remove-orphans >/dev/null 2>&1; rm -f passwd' EXIT

: > passwd
docker run --rm -v "$PWD/passwd:/passwd" eclipse-mosquitto:2 \
  mosquitto_passwd -b /passwd e2e e2e-pass >/dev/null
chmod 644 passwd
dc build -q busroute
dc up -d mqtt alphaapi
for _ in $(seq 30); do dc exec -T alphaapi test -s /seed/token && break; sleep 1; done

echo "--- seed (token piped on stdin, as in the README)"
dc exec -T alphaapi cat /seed/token | dc run --rm -T busroute seed

echo "--- check"
dc run --rm -T busroute check

echo "--- run service for 15 s"
dc up -d busroute
sleep 15
dc logs busroute | sed 's/^/    /'

echo "--- retained topics on the broker"
dc exec -T mqtt mosquitto_sub -u e2e -P e2e-pass -t 'busroute/#' -t 'homeassistant/#' -v -W 3 --retained-only \
  > topics.txt || true
sed 's/^/    /' topics.txt

fail=0
need() { grep -q "$1" topics.txt || { echo "MISSING: $1"; fail=1; }; }
need '^busroute/status online'
need '^busroute/session/problem OFF'
need '^busroute/school_bus/tracking ON'
need '^busroute/school_bus/status Tracking AM bus A12'
need '^busroute/school_bus/attributes {"latitude"'
need '^homeassistant/device_tracker/busroute_school_bus_tracker/config'
need '^homeassistant/binary_sensor/busroute_bridge_sign_in/config'

echo "--- healthcheck"
sleep 1
dc exec -T busroute python -c "import os,sys,time; sys.exit(time.time()-os.path.getmtime('/data/heartbeat')>600)" \
  && echo "    healthy" || { echo "    UNHEALTHY"; fail=1; }

echo "--- graceful stop publishes offline"
dc stop -t 10 busroute >/dev/null
dc exec -T mqtt mosquitto_sub -u e2e -P e2e-pass -t 'busroute/status' -C 1 -W 3 | grep -q offline \
  && echo "    offline published" || { echo "    no offline status"; fail=1; }
rm -f topics.txt
[ $fail -eq 0 ] && echo "E2E PASS" || { echo "E2E FAIL"; exit 1; }
