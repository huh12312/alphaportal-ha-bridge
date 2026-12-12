"""Keep an AlphaPortal sign-in alive without a browser or a password.

AlphaPortal issues a 30-minute access token and a 30-day refresh token, and
hands out a *new* refresh token every time one is used. So once seeded with a
refresh token from a real browser sign-in, refreshing at least every few hours
keeps the session alive indefinitely. Password login can't be automated (it
requires a reCAPTCHA token), which is fine: we never need the password.

State lives in one JSON file on the /data volume. Every read-refresh-write
happens under an exclusive file lock, because the rotated refresh token is the
only copy - losing a write would mean re-seeding.
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

from . import web

log = logging.getLogger(__name__)

REFRESH_PATH = "AlphaCore/v1/public/refresh-token"
REFRESH_AHEAD = 120          # seconds - the web app's own margin
JWT_RE = re.compile(r"^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$")


class SessionDead(Exception):
    """The refresh token was rejected or has expired - run `seed` again."""


def jwt_claims(token: str | None) -> dict:
    """Decode a JWT payload without verifying it (we only need exp/accountId)."""
    if not token or not JWT_RE.match(token):
        return {}
    payload = token.split(".")[1]
    try:
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (ValueError, json.JSONDecodeError):
        return {}


def parse_seed(raw: str) -> str:
    """Accept either the bare refresh token or the whole `user` localStorage value."""
    raw = raw.strip().strip("'\"")
    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError as err:
            raise ValueError("That looks like JSON but doesn't parse - was it cut off?") from err
        user = obj.get("User") or {}
        raw = user.get("RefreshToken") or obj.get("RefreshToken") or obj.get("refreshToken") or ""
    if not JWT_RE.match(raw):
        raise ValueError("That isn't a refresh token (expected three dot-separated parts).")
    claims = jwt_claims(raw)
    exp = claims.get("exp")
    if isinstance(exp, (int, float)) and exp <= time.time():
        when = datetime.fromtimestamp(exp, timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")
        raise ValueError(f"That refresh token already expired ({when}). Sign in again first.")
    return raw


class Session:
    def __init__(self, path: Path, api_base: str):
        self.path = Path(path)
        self.lock_path = self.path.with_suffix(".lock")
        self.api_base = api_base
        self.state: dict = {}
        self._mtime: float | None = None
        self.load()

    # -- persistence ---------------------------------------------------------
    def load(self) -> bool:
        try:
            self.state = json.loads(self.path.read_text())
            self._mtime = self.path.stat().st_mtime
            return True
        except FileNotFoundError:
            self.state, self._mtime = {}, None
            return False
        except json.JSONDecodeError:
            log.error("Session file %s is corrupt; run `seed` again", self.path)
            self.state, self._mtime = {}, None
            return False

    def changed_on_disk(self) -> bool:
        """True if another process (e.g. `seed`) rewrote the session file."""
        try:
            return self.path.stat().st_mtime != self._mtime
        except FileNotFoundError:
            return False

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(self.state, fh, indent=1)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)
        self._mtime = self.path.stat().st_mtime

    @contextlib.contextmanager
    def _locked(self):
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.lock_path, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    # -- facts ---------------------------------------------------------------
    @property
    def seeded(self) -> bool:
        return bool(self.state.get("refresh_token"))

    @property
    def account_id(self) -> str | None:
        acc = self.state.get("account_id") or jwt_claims(self.state.get("token")).get("accountId")
        return str(acc) if acc is not None else None

    @property
    def refresh_expires(self) -> datetime | None:
        exp = jwt_claims(self.state.get("refresh_token")).get("exp")
        return datetime.fromtimestamp(exp, timezone.utc) if isinstance(exp, (int, float)) else None

    @property
    def last_refresh(self) -> float:
        return float(self.state.get("refreshed_at") or 0)

    def _access_valid_for(self) -> float:
        exp = jwt_claims(self.state.get("token")).get("exp")
        return (exp - time.time()) if isinstance(exp, (int, float)) else -1

    # -- operations ----------------------------------------------------------
    def seed(self, refresh_token: str) -> None:
        """Store a refresh token from a browser sign-in and prove it works."""
        with self._locked():
            self.state = {"refresh_token": refresh_token, "seeded_at": time.time()}
            self._save()
        self.refresh(force=True)

    def access_token(self) -> str:
        """A token valid for at least REFRESH_AHEAD seconds, refreshing if needed."""
        if self._access_valid_for() > REFRESH_AHEAD:
            return self.state["token"]
        self.refresh()
        return self.state["token"]

    def keepalive(self, max_age: float) -> None:
        """Rotate the refresh token if it hasn't been used for max_age seconds."""
        if time.time() - self.last_refresh > max_age:
            log.info("Keep-alive refresh")
            self.refresh(force=True)

    def refresh(self, force: bool = False) -> None:
        with self._locked():
            # Another process may already have rotated the token: use its result.
            if self.changed_on_disk():
                self.load()
            if not force and self._access_valid_for() > REFRESH_AHEAD:
                return
            rt = self.state.get("refresh_token")
            if not rt:
                raise SessionDead("No session yet - run the `seed` command")
            exp = jwt_claims(rt).get("exp")
            if isinstance(exp, (int, float)) and exp <= time.time():
                raise SessionDead("The saved refresh token has expired - run `seed` again")

            status, body = web.request("POST", self.api_base + REFRESH_PATH,
                                       token=self.state.get("token"),
                                       body={"refreshToken": rt})
            data = body.get("data") if isinstance(body, dict) else None
            if status != 200 or not isinstance(data, dict):
                msg = body.get("message") if isinstance(body, dict) else None
                raise SessionDead(f"AlphaPortal refused the refresh (HTTP {status}"
                                  f"{': ' + msg if msg else ''}) - run `seed` again")

            token = data.get("Token") or data.get("token")
            if not token:
                raise SessionDead("Refresh response had no access token")
            user = data.get("User") or {}
            new_rt = data.get("RefreshToken") or data.get("refreshToken") or user.get("RefreshToken")
            account = user.get("AccountID") or jwt_claims(token).get("accountId")
            self.state.update({
                "token": token,
                "refresh_token": new_rt or rt,
                "account_id": str(account) if account is not None else self.state.get("account_id"),
                "refreshed_at": time.time(),
            })
            self._save()
            log.info("Session refreshed; sign-in now good until %s",
                     self.refresh_expires.astimezone().strftime("%Y-%m-%d %H:%M")
                     if self.refresh_expires else "unknown")
