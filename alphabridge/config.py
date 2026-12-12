"""Settings, all from environment variables (see .env.example)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int | None) -> int | None:
    raw = os.environ.get(name, "").strip()
    return int(raw) if raw else default


@dataclass(frozen=True)
class Config:
    api_base: str
    state_dir: Path
    tz: ZoneInfo
    # Your MQTT broker (Home Assistant side)
    mqtt_host: str
    mqtt_port: int
    mqtt_user: str | None
    mqtt_pass: str | None
    discovery_prefix: str
    base_topic: str
    bus_name: str
    # AlphaRoute side
    poll_seconds: int
    vendor_mqtt: bool
    vendor_host: str
    vendor_port: int
    vendor_path: str
    vendor_tls: bool
    pre_roll: int | None       # None = use the operator's setting
    post_roll: int | None
    keepalive_seconds: int

    @property
    def session_file(self) -> Path:
        return self.state_dir / "session.json"

    @property
    def heartbeat_file(self) -> Path:
        return self.state_dir / "heartbeat"

    @classmethod
    def from_env(cls) -> "Config":
        base = os.environ.get("ALPHA_API_BASE", "https://api.alpharoute.app/")
        pre = _int("PRE_ROLL_MINUTES", None)
        post = _int("POST_ROLL_MINUTES", None)
        return cls(
            api_base=base if base.endswith("/") else base + "/",
            state_dir=Path(os.environ.get("STATE_DIR", "/data")),
            tz=ZoneInfo(os.environ.get("TZ") or "America/New_York"),
            mqtt_host=os.environ.get("MQTT_HOST", "mqtt"),
            mqtt_port=_int("MQTT_PORT", 1883),
            mqtt_user=os.environ.get("MQTT_USER") or None,
            mqtt_pass=os.environ.get("MQTT_PASS") or None,
            discovery_prefix=os.environ.get("HA_DISCOVERY_PREFIX", "homeassistant"),
            base_topic=os.environ.get("BASE_TOPIC", "busroute"),
            bus_name=os.environ.get("BUS_NAME", "School bus"),
            # The web app polls once a minute; don't go faster than that.
            poll_seconds=max(30, _int("POLL_SECONDS", 60)),
            vendor_mqtt=_bool("VENDOR_MQTT", True),
            vendor_host=os.environ.get("VENDOR_MQTT_HOST", "emqx.alpharoute.app"),
            vendor_port=_int("VENDOR_MQTT_PORT", 443),
            vendor_path=os.environ.get("VENDOR_MQTT_PATH", "/alphaloc"),
            vendor_tls=_bool("VENDOR_MQTT_TLS", True),
            pre_roll=pre * 60 if pre is not None else None,
            post_roll=post * 60 if post is not None else None,
            keepalive_seconds=_int("KEEPALIVE_HOURS", 6) * 3600,
        )
