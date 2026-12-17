"""A fake AlphaPortal API with synthetic data, for tests.

Implements the endpoints the bridge uses, with the same shapes as the real
ones: rotating refresh tokens (each refresh token works exactly once), 30-min
access tokens, a student whose AM/PM runs are placed relative to "now", and a
bus that moves toward the stop.

  python tests/mock_api.py --port 8080      # standalone, for the docker e2e test
"""

from __future__ import annotations

import argparse
import base64
import json
import secrets
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

ACCOUNT_ID = 99
STUDENT_ID = 900001
STOP = (40.0000, -75.0000)        # synthetic coordinates, not a real address
SCHOOL = (40.1000, -75.0200)


def encode_polyline(points, precision: int = 5) -> str:
    """Google encoded polyline (the format AlphaPortal uses for routes)."""
    factor, out, plat, plng = 10 ** precision, [], 0, 0
    for lat, lng in points:
        ilat, ilng = round(lat * factor), round(lng * factor)
        for delta in (ilat - plat, ilng - plng):
            v = ~(delta << 1) if delta < 0 else delta << 1
            while v >= 0x20:
                out.append(chr((0x20 | (v & 0x1F)) + 63))
                v >>= 5
            out.append(chr(v + 63))
        plat, plng = ilat, ilng
    return "".join(out)


# Planned AM route: 3 km due north of the stop, straight down past it, 1 km beyond.
ROUTE_AM = [(STOP[0] + km / 111.0, STOP[1]) for km in [3 - i * 0.25 for i in range(17)]]


def make_jwt(claims: dict) -> str:
    def enc(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()
    return f"{enc({'alg': 'HS256', 'typ': 'JWT'})}.{enc(claims)}.{secrets.token_urlsafe(16)}"


class State:
    def __init__(self, tz="America/New_York", am_offset=10 * 60, clock=None):
        self.tz = ZoneInfo(tz)
        self.clock = clock or (lambda: datetime.now(self.tz))
        self.lock = threading.Lock()
        self.valid_refresh: set[str] = set()
        self.valid_access: set[str] = set()
        self.refresh_calls = 0
        self.location_calls = 0
        self.location_available = True
        self.clock_skew = 0          # seconds the "operator" clock runs ahead
        self.step_km = 0.1           # how far the bus moves per location poll
        self.substitute = False
        # AM student-stop time is `am_offset` seconds from now (so we're inside its window).
        now = self.clock()
        sec = now.hour * 3600 + now.minute * 60 + now.second
        self.am_stop = sec + am_offset
        self.pm_stop = self.am_stop + 8 * 3600

    def issue_refresh(self, days=30) -> str:
        tok = make_jwt({"claims": "x", "iat": int(time.time()),
                        "exp": int(time.time()) + days * 86400})
        with self.lock:
            self.valid_refresh.add(tok)
        return tok

    def issue_access(self, minutes=30) -> str:
        tok = make_jwt({"accountId": ACCOUNT_ID, "userId": 1, "iat": int(time.time()),
                        "exp": int(time.time()) + minutes * 60})
        with self.lock:
            self.valid_access.add(tok)
        return tok

    def revoke_all(self) -> None:
        with self.lock:
            self.valid_refresh.clear()
            self.valid_access.clear()

    def student(self) -> dict:
        weekday = self.clock().isoweekday() % 7
        cal = [0, 1, 2, 3, 4, 5, 6] if weekday in (0, 6) else [1, 2, 3, 4, 5]
        veh = {"vehicleId": 1001, "vehicleName": "A12",
               "substitutedVehicleId": 1099 if self.substitute else None,
               "substitutedVehicleName": "SUB1" if self.substitute else None,
               "runId": 5001}
        return {
            "studentName": "Test Student", "studentOriginalId": "0000000000",
            "schoolInfo": {},
            "morningStops": [{"calendar": cal, "stops": [
                {"busStopTypeId": 2, "time": self.am_stop, "stopName": "TEST ST & MAIN ST",
                 "busStopId": 70001, "polyLine": encode_polyline(ROUTE_AM),
                 "saLat": STOP[0], "saLng": STOP[1], "afternoonFlag": 0,
                 "runStartTime": self.am_stop - 900, "actualTime": None, **veh},
                {"busStopTypeId": 3, "time": self.am_stop + 3600, "stopName": "TEST SCHOOL",
                 "saLat": SCHOOL[0], "saLng": SCHOOL[1], "afternoonFlag": 0,
                 "actualTime": None, **veh}]}],
            "afternoonStops": [{"calendar": cal, "stops": [
                {"busStopTypeId": 3, "time": self.pm_stop - 3600, "stopName": "TEST SCHOOL",
                 "saLat": SCHOOL[0], "saLng": SCHOOL[1], "afternoonFlag": 1,
                 "actualTime": None, **veh, "vehicleId": 1002, "vehicleName": "P34"},
                {"busStopTypeId": 2, "time": self.pm_stop, "stopName": "TEST ST & MAIN ST",
                 "saLat": STOP[0], "saLng": STOP[1], "afternoonFlag": 1,
                 "actualTime": None, **veh, "vehicleId": 1002, "vehicleName": "P34"}]}],
        }

    def location(self) -> dict | None:
        with self.lock:
            self.location_calls += 1
            n = self.location_calls
        if not self.location_available:
            return None
        now = self.clock()
        sec = now.hour * 3600 + now.minute * 60 + now.second
        # 2 km north of the stop, closing in 100 m per poll
        km = max(-0.5, 2.0 - self.step_km * n)
        return {"index": None, "lat": STOP[0] + km / 111.0, "lng": STOP[1],
                "time": sec + self.clock_skew,
                "speed": "32.00", "vehicleOriginalID": "SUB1" if self.substitute else "A12",
                "vehicleId": 1099 if self.substitute else 1001, "driverName": None}


def make_handler(state: State):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, status, body):
            raw = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _authed(self) -> bool:
            tok = (self.headers.get("Authorization") or "").strip()
            with state.lock:
                ok = tok in state.valid_access
            if not ok:
                self._send(401, {"success": False, "message": "Unauthorized"})
            return ok

        def do_POST(self):
            if self.path.rstrip("/") != "/AlphaCore/v1/public/refresh-token":
                return self._send(404, {"success": False})
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                body = {}
            rt = body.get("refreshToken")
            with state.lock:
                state.refresh_calls += 1
                ok = rt in state.valid_refresh
                if ok:
                    state.valid_refresh.discard(rt)        # one use only
            if not ok:
                return self._send(401, {"message": "Invalid user!", "data": None, "success": False})
            access, new_rt = state.issue_access(), state.issue_refresh()
            self._send(200, {"success": True, "message": "", "data": {
                "Token": access, "User": {"AccountID": ACCOUNT_ID, "RefreshToken": new_rt}}})

        def do_GET(self):
            if not self._authed():
                return
            p = self.path.split("?")[0]
            if p == "/AlphaPortal/v1/applicationsetting/retrieve":
                return self._send(200, {"success": True, "data": {"settings": {
                    "portalBusLocationRunStartPreRollSec": 3600,
                    "portalBusLocationRunEndPostRollSec": 9000}}})
            if p == "/AlphaPortal/v1/user-students/lightlist":
                return self._send(200, {"success": True, "data": {"students": [
                    {"studentId": str(STUDENT_ID), "originalId": "0000000000",
                     "studentName": "Test Student"}]}})
            if p == f"/AlphaPortal/v1/user-students/retrieve/{STUDENT_ID}":
                return self._send(200, {"success": True, "data": state.student()})
            if p.startswith(f"/AlphaPortal/v1/user-students/vehicle-location/{STUDENT_ID}/"):
                return self._send(200, {"success": True, "data": {"location": state.location()}})
            self._send(404, {"success": False, "message": "not found"})
    return Handler


def serve(state: State, port: int = 0, host: str = "127.0.0.1") -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), make_handler(state))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--seed-file", help="write a fresh refresh token here")
    args = ap.parse_args()
    st = State()
    if args.seed_file:
        with open(args.seed_file, "w") as fh:
            fh.write(st.issue_refresh())
    srv = serve(st, args.port, "0.0.0.0")
    print(f"mock AlphaPortal API on :{args.port}", flush=True)
    threading.Event().wait()
