"""The handful of AlphaPortal endpoints the bus map page uses."""

from __future__ import annotations

from . import web
from .session import Session, SessionDead


class ApiError(Exception):
    """Unexpected API response that isn't an auth or connectivity problem."""


class AlphaPortal:
    def __init__(self, session: Session, api_base: str):
        self.session = session
        self.base = api_base

    def _get(self, path: str):
        url = self.base + path
        status, body = web.request("GET", url, token=self.session.access_token())
        if status == 401:
            # Same as the app: one forced refresh, then retry once.
            self.session.refresh(force=True)
            status, body = web.request("GET", url, token=self.session.access_token())
            if status == 401:
                raise SessionDead("AlphaPortal rejected a freshly refreshed token")
        if status != 200 or not isinstance(body, dict) or body.get("success") is False:
            msg = body.get("message") if isinstance(body, dict) else ""
            raise ApiError(f"GET {path.split('/v1/')[-1]}: HTTP {status} {msg}".strip())
        return body.get("data")

    def students(self) -> list[dict]:
        data = self._get("AlphaPortal/v1/user-students/lightlist") or {}
        return [s for s in data.get("students") or [] if s.get("studentId") is not None]

    def student(self, student_id) -> dict:
        return self._get(f"AlphaPortal/v1/user-students/retrieve/{student_id}") or {}

    def location(self, student_id, shift: int) -> dict | None:
        data = self._get(f"AlphaPortal/v1/user-students/vehicle-location/{student_id}/{shift}")
        return (data or {}).get("location")

    def run_padding(self) -> tuple[int, int]:
        """How long before/after a run the operator shows the bus (seconds)."""
        data = self._get("AlphaPortal/v1/applicationsetting/retrieve") or {}
        s = data.get("settings") or {}
        pre = s.get("portalBusLocationRunStartPreRollSec")
        post = s.get("portalBusLocationRunEndPostRollSec")
        return (int(pre) if isinstance(pre, (int, float)) else 3600,
                int(post) if isinstance(post, (int, float)) else 9000)
