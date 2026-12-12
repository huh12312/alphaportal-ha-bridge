"""AlphaRoute's own live feed: MQTT over secure websocket, ~1 fix every 5 s.

The web app connects to wss://emqx.alpharoute.app/alphaloc with the access
token as the MQTT client ID (plus "#" and 6 random hex digits) and subscribes
to location/<accountId>/<vehicleId>. It doesn't always carry the bus - on some
runs only the once-a-minute REST poll does - so this is a bonus, not the
primary source.

The client ID embeds a token that expires after 30 minutes, so instead of
letting paho reconnect with a stale ID we tear the client down and build a new
one with a fresh token whenever the connection drops.
"""

from __future__ import annotations

import json
import logging
import secrets
import threading
import time
from typing import Callable

import paho.mqtt.client as mqtt

from .config import Config
from .web import ORIGIN

log = logging.getLogger(__name__)

RECONNECT_AFTER = 30     # seconds without a connection before rebuilding


def parse_payload(raw: bytes) -> dict | None:
    try:
        obj = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(obj, dict):
        return None
    try:
        lat, lon = float(obj.get("lat")), float(obj.get("lng", obj.get("lon")))
    except (TypeError, ValueError):
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180) or (lat == 0 and lon == 0):
        return None
    try:
        speed = float(obj["speed"]) if obj.get("speed") is not None else None
    except (TypeError, ValueError):
        speed = None
    return {"lat": lat, "lon": lon, "speed": speed}


class VendorFeed:
    def __init__(self, cfg: Config, on_fix: Callable[[int, dict], None]):
        self.cfg = cfg
        self.on_fix = on_fix
        self.client: mqtt.Client | None = None
        self.connected = False
        self.opened_at = 0.0
        self.want: set[str] = set()
        self.subscribed: set[str] = set()
        self._lock = threading.Lock()
        self.messages = 0

    def ensure(self, token_fn: Callable[[], str], account_id: str | None,
               vehicle_ids: set[int]) -> None:
        """Make the subscription set match the buses currently being tracked."""
        want = {f"location/{account_id}/{v}" for v in vehicle_ids} if account_id else set()
        old, reopen = None, False
        with self._lock:
            self.want = want
            stale = not self.connected and time.monotonic() - self.opened_at > RECONNECT_AFTER
            if not want:
                old = self._detach()
            elif self.client is None or stale:
                old, reopen = self._detach(), True
            elif self.connected:
                self._sync()
        # Stop the old client outside the lock: loop_stop() joins its network
        # thread, which may itself be waiting on the lock inside a callback.
        if old is not None:
            self._shutdown(old)
        if reopen:
            token = token_fn()
            with self._lock:
                self._open(token)

    def _sync(self) -> None:
        for topic in self.want - self.subscribed:
            self.client.subscribe(topic, qos=0)
            log.info("Live feed: subscribed to %s", topic)
        for topic in self.subscribed - self.want:
            self.client.unsubscribe(topic)
        self.subscribed = set(self.want)

    def _open(self, token: str) -> None:
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                        client_id=f"{token}#{secrets.token_hex(3)}",
                        transport="websockets", protocol=mqtt.MQTTv311, clean_session=True)
        c.ws_set_options(path=self.cfg.vendor_path, headers={"Origin": ORIGIN})
        if self.cfg.vendor_tls:
            c.tls_set()
        c.on_connect = self._on_connect
        c.on_disconnect = self._on_disconnect
        c.on_message = self._on_message
        self.client, self.connected, self.subscribed = c, False, set()
        self.opened_at = time.monotonic()
        c.connect_async(self.cfg.vendor_host, self.cfg.vendor_port, keepalive=60)
        c.loop_start()
        log.info("Live feed: connecting to %s", self.cfg.vendor_host)

    def _detach(self) -> mqtt.Client | None:
        client, self.client = self.client, None
        self.connected, self.subscribed = False, set()
        return client

    @staticmethod
    def _shutdown(client: mqtt.Client) -> None:
        try:
            client.disconnect()
            client.loop_stop()
        except Exception:
            pass
        log.info("Live feed: closed")

    def close(self) -> None:
        with self._lock:
            old = self._detach()
        if old is not None:
            self._shutdown(old)

    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        if client is not self.client:
            return
        if getattr(reason_code, "is_failure", False):
            log.warning("Live feed refused the connection: %s", reason_code)
            return
        with self._lock:
            self.connected = True
            self.subscribed = set()
            self._sync()

    def _on_disconnect(self, client, userdata, flags, reason_code, properties=None):
        if client is not self.client:
            return
        self.connected = False
        self.opened_at = time.monotonic()   # rebuild after RECONNECT_AFTER
        log.info("Live feed disconnected (%s)", reason_code)

    def _on_message(self, client, userdata, msg):
        parts = msg.topic.split("/")
        try:
            vehicle = int(parts[-1])
        except (ValueError, IndexError):
            return
        fix = parse_payload(msg.payload)
        if fix:
            self.messages += 1
            self.on_fix(vehicle, fix)
