#!/usr/bin/env bash
# Confirm a real Home Assistant accepts the discovery messages: onboard a
# throwaway HA, add the MQTT integration, and list the entities it creates.
set -euo pipefail
cd "$(dirname "$0")"
dc() { docker compose -f docker-compose.yml -f docker-compose.ha.yml "$@"; }
trap 'dc down -v --remove-orphans >/dev/null 2>&1; rm -f passwd' EXIT
HA=http://127.0.0.1:18123

: > passwd
docker run --rm -v "$PWD/passwd:/passwd" eclipse-mosquitto:2 mosquitto_passwd -b /passwd e2e e2e-pass 2>/dev/null
chmod 644 passwd
dc build -q busroute
dc run --rm -T --entrypoint sh homeassistant -c \
  'printf "default_config:\nhomeassistant:\n  unit_system: us_customary\n  time_zone: America/New_York\n" > /config/configuration.yaml' >/dev/null 2>&1
dc up -d mqtt alphaapi homeassistant >/dev/null 2>&1
for _ in $(seq 30); do dc exec -T alphaapi test -s /seed/token && break; sleep 1; done
dc exec -T alphaapi cat /seed/token | dc run --rm -T busroute seed >/dev/null 2>&1
dc up -d busroute >/dev/null 2>&1

echo "waiting for Home Assistant..."
for _ in $(seq 120); do curl -sf "$HA/api/onboarding" >/dev/null && break; sleep 2; done
code=$(curl -sf -X POST "$HA/api/onboarding/users" -H 'Content-Type: application/json' \
  -d '{"client_id":"http://127.0.0.1:18123/","name":"Test","username":"test","password":"test-pass-123","language":"en"}' \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["auth_code"])')
TOKEN=$(curl -sf -X POST "$HA/auth/token" -d grant_type=authorization_code -d "code=$code" \
  -d client_id=http://127.0.0.1:18123/ | python3 -c 'import json,sys; print(json.load(sys.stdin)["access_token"])')
api() { curl -sf -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' "$@"; }

flow=$(api -X POST "$HA/api/config/config_entries/flow" -d '{"handler":"mqtt"}' \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["flow_id"])')
api -X POST "$HA/api/config/config_entries/flow/$flow" \
  -d '{"broker":"mqtt","port":1883,"protocol":"3.1.1","username":"e2e","password":"e2e-pass","other_settings":{"set_client_cert":false,"set_ca_cert":"off","transport":"tcp"}}' \
  | python3 -c 'import json,sys; r=json.load(sys.stdin); print("MQTT integration:", r.get("type"), r.get("title",""), r.get("errors",""))'

sleep 20
api "$HA/api/states" | python3 -I "$PWD/ha_states.py"
echo "--- HA log lines mentioning mqtt errors:"
dc logs homeassistant 2>&1 | grep -iE "error|warn" | grep -iE "mqtt|discovery|busroute" | head -20 || echo "  (none)"
