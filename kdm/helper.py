"""Windows login helper: one-time-code admission and its HTTP routes.

The dashboard shows a short code; ``helper/KickLogin.bat`` opens a private browser
window on the user's PC, waits for the Kick login, and posts the ``session_token``
cookie here together with that code. Because the helper uses its own temporary browser
profile, the session is never shared with (or logged out by) the everyday browser.
"""
from __future__ import annotations

import hmac
import logging
import re
import secrets
import time
from collections.abc import Callable
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel

from .auth import WebAuth
from .config import BASE_DIR
from .kick import AuthError, KickError, parse_cookie_input
from .miner import Miner

log = logging.getLogger("kdm.helper")

# No 0/O/1/I/L so the code is easy to read aloud and type.
ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
CODE_RE = re.compile(r"[A-Z0-9]{4}-[A-Z0-9]{4}")
URL_RE = re.compile(r"https?://[A-Za-z0-9.\-\[\]:]+")
TEMPLATE = BASE_DIR / "helper" / "KickLogin.bat"


class HelperAdmission:
    """At most one live code. In memory only, so a restart closes the window."""

    WINDOW_SECONDS = 600
    MAX_WRONG = 5

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self.clock = clock
        self.code = ""
        self.expires = 0.0
        self.wrong = 0

    def enable(self) -> tuple[str, int]:
        raw = "".join(secrets.choice(ALPHABET) for _ in range(8))
        self.code = f"{raw[:4]}-{raw[4:]}"
        self.expires = self.clock() + self.WINDOW_SECONDS
        self.wrong = 0
        return self.code, self.WINDOW_SECONDS

    def cancel(self) -> None:
        self.code, self.expires, self.wrong = "", 0.0, 0

    @property
    def open(self) -> bool:
        if self.code and self.clock() >= self.expires:
            self.cancel()
        return bool(self.code)

    def remaining(self) -> int:
        return max(0, int(self.expires - self.clock())) if self.open else 0

    def check(self, candidate: str) -> bool:
        """Constant-time compare. Too many wrong guesses close the window."""
        if not self.open:
            return False
        if hmac.compare_digest(candidate.strip().upper().encode(), self.code.encode()):
            return True
        self.wrong += 1
        if self.wrong >= self.MAX_WRONG:
            self.cancel()
        return False


class HelperSession(BaseModel):
    code: str
    cookies: str


class HelperAPI:
    def __init__(self, auth: WebAuth, get_miner: Callable[[], Miner],
                 admission: HelperAdmission | None = None, template: Path = TEMPLATE):
        self.auth, self.get_miner = auth, get_miner
        self.admission = admission or HelperAdmission()
        self.template = template
        self.router = APIRouter()
        self.router.add_api_route("/api/helper/enable", self.enable, methods=["POST"])
        self.router.add_api_route("/api/helper/cancel", self.cancel, methods=["POST"])
        self.router.add_api_route("/api/helper/download", self.download, methods=["GET"])
        self.router.add_api_route("/api/helper/session", self.session, methods=["POST"])

    async def enable(self):
        code, seconds = self.admission.enable()
        log.info("Login helper window opened")
        return {"code": code, "expires_in": seconds}

    async def cancel(self):
        self.admission.cancel()
        return {"success": True}

    async def download(self, request: Request):
        # The page is built from the Host header, which a hostile client could set.
        # Bake it in only when it is a plain http(s) origin; otherwise ask in the helper.
        url = f"{request.url.scheme}://{request.headers.get('host', '')}"
        if not URL_RE.fullmatch(url):
            url = ""
        text = self.template.read_text(encoding="utf-8").replace("__DASHBOARD_URL__", url)
        # Windows cmd needs CRLF line endings.
        body = text.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8")
        return Response(body, media_type="application/octet-stream", headers={
            "Content-Disposition": 'attachment; filename="KickLogin.bat"',
            "Cache-Control": "no-store"})

    async def session(self, data: HelperSession, request: Request):
        # Public route (the helper has no dashboard cookie), so the code is the only gate.
        if len(data.code) > 32 or not self.admission.check(data.code):
            raise HTTPException(403, "invalid_code")
        cookies = parse_cookie_input(data.cookies)
        if "session_token" not in cookies:
            raise HTTPException(400, "no_session_token")
        try:
            user = await self.get_miner().login(cookies)
        except AuthError:
            # Kick may not have issued a usable token yet; the helper retries.
            raise HTTPException(400, "invalid_session") from None
        except KickError:
            raise HTTPException(502, "kick_unavailable") from None
        self.admission.cancel()
        log.info("Login helper delivered a session")
        return {"success": True, "username": user.get("username")}
