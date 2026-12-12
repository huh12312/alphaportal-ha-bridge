"""Minimal JSON-over-HTTPS client for the AlphaRoute API (stdlib only)."""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request

from . import __version__

USER_AGENT = f"busroute-ha-bridge/{__version__}"
ORIGIN = "https://alphaportal.app"


class Transient(Exception):
    """Network trouble or a server-side hiccup - worth retrying later."""


def request(method: str, url: str, *, token: str | None = None,
            body: dict | None = None, timeout: float = 15.0) -> tuple[int, object]:
    """Return (status, parsed JSON or None).

    Raises Transient for anything the web app itself treats as retryable:
    no response at all, 408, 429 and 5xx. Every other status is returned so
    the caller can decide (401 in particular means "sign-in problem").
    """
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT, "Origin": ORIGIN}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    if token:
        # The app's bearer prefix is configured as "", so the header is just the token.
        headers["Authorization"] = token
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as err:
        with err:
            status, raw = err.code, err.read()
    except (urllib.error.URLError, TimeoutError, socket.timeout, ConnectionError, OSError) as err:
        raise Transient(f"{method} {_short(url)}: {err}") from err

    if status in (408, 429) or status >= 500:
        raise Transient(f"{method} {_short(url)}: HTTP {status}")
    try:
        parsed = json.loads(raw) if raw else None
    except ValueError:
        parsed = None
    return status, parsed


def _short(url: str) -> str:
    return url.split("alpharoute.app/")[-1][:80]
