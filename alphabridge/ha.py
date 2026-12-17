"""Publish to the local MQTT broker using Home Assistant MQTT discovery.

Entities appear in HA automatically (no YAML). Per bus ("slot"):
  device_tracker.<slot>                 GPS position, for the map card and zones
  sensor.<slot>_distance_to_stop        straight-line km to the student's stop
  sensor.<slot>_speed                   km/h (HA converts to mph if you use imperial)
  sensor.<slot>_last_position           when the position was reported
  sensor.<slot>_scheduled_stop_time     today's planned time at the student's stop
  sensor.<slot>_eta_at_stop             estimated arrival at the stop (learns from past runs)
  sensor.<slot>_minutes_to_stop         the same, as minutes from now
  sensor.<slot>_status                  tracking / waiting / idle / sign-in expired
  binary_sensor.<slot>_tracking         on while a run window is open
Bridge-wide:
  binary_sensor.alphaportal_bridge_sign_in    "Problem" when a re-seed is needed
  sensor.alphaportal_bridge_sign_in_expires   when the saved sign-in would lapse
"""

from __future__ import annotations

import json
import logging
import re
import threading
from datetime import datetime

import paho.mqtt.client as mqtt

from . import __version__
from .config import Config

log = logging.getLogger(__name__)


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_") or "bus"


def iso(dt: datetime | None) -> str:
    return dt.isoformat(timespec="seconds") if dt else "None"


class HomeAssistant:
    def __init__(self, cfg: Config, client: mqtt.Client | None = None):
        self.cfg = cfg
        self.base = cfg.base_topic
        self.avail = f"{self.base}/status"
        self.slots: dict[str, str] = {}          # slot key -> device name
        self._lock = threading.Lock()
        self.client = client or self._make_client()

    # -- connection ------------------------------------------------------------
    def _make_client(self) -> mqtt.Client:
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                        client_id=f"{self.base}-bridge", protocol=mqtt.MQTTv311)
        if self.cfg.mqtt_user:
            c.username_pw_set(self.cfg.mqtt_user, self.cfg.mqtt_pass)
        c.will_set(self.avail, "offline", qos=1, retain=True)
        c.reconnect_delay_set(1, 60)
        c.on_connect = self._on_connect
        c.on_disconnect = self._on_disconnect
        c.on_message = self._on_message
        return c

    def start(self) -> None:
        log.info("Connecting to MQTT broker %s:%s", self.cfg.mqtt_host, self.cfg.mqtt_port)
        self.client.connect_async(self.cfg.mqtt_host, self.cfg.mqtt_port, keepalive=60)
        self.client.loop_start()

    def stop(self) -> None:
        try:
            self.client.publish(self.avail, "offline", qos=1, retain=True).wait_for_publish(3)
        except Exception:  # broker may already be gone
            pass
        self.client.disconnect()
        self.client.loop_stop()

    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        if getattr(reason_code, "is_failure", False):
            log.error("MQTT broker refused the connection: %s", reason_code)
            return
        log.info("Connected to MQTT broker")
        client.subscribe(f"{self.cfg.discovery_prefix}/status")
        self.announce_all()
        self._pub(self.avail, "online")

    def _on_disconnect(self, client, userdata, flags, reason_code, properties=None):
        if getattr(reason_code, "is_failure", True):
            log.warning("Lost MQTT broker connection (%s); retrying", reason_code)

    def _on_message(self, client, userdata, msg):
        # HA announces "online" on <prefix>/status when it (re)starts. The
        # retained copy we get on subscribing is old news, not a restart.
        if msg.retain:
            return
        if msg.topic.endswith("/status") and msg.payload == b"online":
            log.info("Home Assistant restarted; re-announcing entities")
            self.announce_all()

    def _pub(self, topic: str, payload, retain: bool = True) -> None:
        if not isinstance(payload, str):
            payload = json.dumps(payload)
        self.client.publish(topic, payload, qos=1, retain=retain)

    # -- discovery ---------------------------------------------------------------
    def _device(self, slot: str | None) -> dict:
        if slot is None:
            return {"identifiers": [f"{self.base}_bridge"], "name": "AlphaPortal bridge",
                    "manufacturer": "busroute", "model": "AlphaPortal → MQTT bridge",
                    "sw_version": __version__}
        return {"identifiers": [f"{self.base}_{slot}"], "name": self.slots[slot],
                "manufacturer": "AlphaRoute (unofficial)", "model": "School bus",
                "via_device": f"{self.base}_bridge"}

    def _config(self, component: str, slot: str | None, key: str, extra: dict) -> None:
        owner = slot or "bridge"
        uid = f"{self.base}_{owner}_{key}"
        payload = {"unique_id": uid, "availability_topic": self.avail,
                   "device": self._device(slot), **extra}
        self._pub(f"{self.cfg.discovery_prefix}/{component}/{uid}/config", payload)

    def ensure_slot(self, index: int) -> str:
        """Slot key for the index-th student on the account (IDs aren't stable day to day)."""
        name = self.cfg.bus_name if index == 0 else f"{self.cfg.bus_name} {index + 1}"
        key = slug(name)
        with self._lock:
            if key not in self.slots:
                self.slots[key] = name
                if self.client.is_connected():
                    self._announce_slot(key)
        return key

    def announce_all(self) -> None:
        with self._lock:
            self._announce_bridge()
            for key in list(self.slots):
                self._announce_slot(key)

    def _announce_bridge(self) -> None:
        t = f"{self.base}/session"
        self._config("binary_sensor", None, "sign_in", {
            "name": "Sign-in", "device_class": "problem", "state_topic": f"{t}/problem",
            "json_attributes_topic": f"{t}/attributes", "entity_category": "diagnostic"})
        self._config("sensor", None, "sign_in_expires", {
            "name": "Sign-in expires", "device_class": "timestamp",
            "state_topic": f"{t}/expires", "entity_category": "diagnostic"})

    def _announce_slot(self, slot: str) -> None:
        t = f"{self.base}/{slot}"
        self._config("device_tracker", slot, "tracker", {
            "name": None, "json_attributes_topic": f"{t}/attributes",
            "source_type": "gps", "icon": "mdi:bus-school"})
        self._config("sensor", slot, "distance", {
            "name": "Distance to stop", "state_topic": f"{t}/distance",
            "device_class": "distance", "unit_of_measurement": "km",
            "state_class": "measurement", "suggested_display_precision": 2,
            "icon": "mdi:map-marker-distance"})
        self._config("sensor", slot, "speed", {
            "name": "Speed", "state_topic": f"{t}/speed", "device_class": "speed",
            "unit_of_measurement": "km/h", "state_class": "measurement",
            "suggested_display_precision": 0})
        self._config("sensor", slot, "last_position", {
            "name": "Last position", "state_topic": f"{t}/last_position",
            "device_class": "timestamp"})
        self._config("sensor", slot, "stop_time", {
            "name": "Scheduled stop time", "state_topic": f"{t}/stop_time",
            "device_class": "timestamp", "json_attributes_topic": f"{t}/run"})
        self._config("sensor", slot, "eta", {
            "name": "ETA at stop", "state_topic": f"{t}/eta", "device_class": "timestamp",
            "json_attributes_topic": f"{t}/eta_attributes", "icon": "mdi:bus-clock"})
        self._config("sensor", slot, "minutes_to_stop", {
            "name": "Minutes to stop", "state_topic": f"{t}/minutes",
            "unit_of_measurement": "min", "state_class": "measurement",
            "icon": "mdi:timer-sand"})
        self._config("sensor", slot, "status", {
            "name": "Status", "state_topic": f"{t}/status", "icon": "mdi:bus-clock"})
        self._config("binary_sensor", slot, "tracking", {
            "name": "Tracking", "state_topic": f"{t}/tracking", "device_class": "running"})

    # -- state -------------------------------------------------------------------
    def session(self, problem: bool, detail: str, expires: datetime | None) -> None:
        t = f"{self.base}/session"
        self._pub(f"{t}/problem", "ON" if problem else "OFF")
        self._pub(f"{t}/attributes", {"detail": detail})
        self._pub(f"{t}/expires", iso(expires))

    def position(self, slot: str, *, lat: float, lon: float, accuracy: int,
                 speed: float | None, distance_km: float | None, reported: datetime,
                 source: str, vehicle: str | None, shift: str | None, stale: bool) -> None:
        t = f"{self.base}/{slot}"
        self._pub(f"{t}/attributes", {
            "latitude": lat, "longitude": lon, "gps_accuracy": accuracy,
            "speed_kmh": speed, "source": source, "vehicle": vehicle, "shift": shift,
            "reported": iso(reported), "stale": stale})
        self._pub(f"{t}/speed", "None" if speed is None else f"{speed:.0f}")
        self._pub(f"{t}/distance", "None" if distance_km is None else f"{distance_km:.3f}")
        self._pub(f"{t}/last_position", iso(reported))

    def status(self, slot: str, text: str, tracking: bool) -> None:
        t = f"{self.base}/{slot}"
        self._pub(f"{t}/status", text[:250])
        self._pub(f"{t}/tracking", "ON" if tracking else "OFF")

    def eta(self, slot: str, eta: datetime | None, minutes: int | None, info: dict) -> None:
        t = f"{self.base}/{slot}"
        self._pub(f"{t}/eta", iso(eta))
        self._pub(f"{t}/minutes", "None" if minutes is None else str(minutes))
        self._pub(f"{t}/eta_attributes", info)

    def run(self, slot: str, stop_time: datetime | None, info: dict) -> None:
        t = f"{self.base}/{slot}"
        self._pub(f"{t}/stop_time", iso(stop_time))
        self._pub(f"{t}/run", info)
