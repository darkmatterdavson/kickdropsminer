"""Login helper: one-time code admission and its routes. Run: pytest tests/test_helper.py"""
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="kdm-test-"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from kdm.auth import AuthMiddleware, WebAuth
from kdm.helper import CODE_RE, HelperAdmission, HelperAPI
from kdm.kick import AuthError, KickError

HDR = {"X-TDM-Request": "1"}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class FakeMiner:
    def __init__(self):
        self.calls = []
        self.error = None

    async def login(self, cookies):
        self.calls.append(cookies)
        if self.error:
            raise self.error
        return {"username": "streamer"}


@pytest.fixture
def env(tmp_path):
    clock, miner = Clock(), FakeMiner()
    auth = WebAuth(tmp_path / "web_auth.json")
    template = tmp_path / "KickLogin.bat"
    template.write_text("set U=__DASHBOARD_URL__\nline2\n", encoding="utf-8")
    api = HelperAPI(auth, lambda: miner, HelperAdmission(clock), template)
    app = FastAPI()
    app.include_router(api.router)
    client = TestClient(AuthMiddleware(app, auth), base_url="http://192.168.1.50:8080")
    return client, api, miner, clock, auth


def post_session(client, code, cookies="session_token=123%7Cabc", headers=HDR):
    return client.post("/api/helper/session", json={"code": code, "cookies": cookies}, headers=headers)


def test_code_format_and_window(env):
    client, api, *_ = env
    data = client.post("/api/helper/enable", headers=HDR).json()
    assert CODE_RE.fullmatch(data["code"]) and data["expires_in"] == 600


def test_valid_code_logs_in_once(env):
    client, _, miner, *_ = env
    code = client.post("/api/helper/enable", headers=HDR).json()["code"]
    r = post_session(client, code.lower())  # case-insensitive
    assert r.status_code == 200 and r.json()["username"] == "streamer"
    assert miner.calls == [{"session_token": "123%7Cabc"}]
    assert post_session(client, code).status_code == 403  # single use
    assert len(miner.calls) == 1


def test_no_code_open_is_rejected(env):
    client, _, miner, *_ = env
    assert post_session(client, "ABCD-2345").status_code == 403
    assert not miner.calls


def test_expiry(env):
    client, _, miner, clock, _ = env
    code = client.post("/api/helper/enable", headers=HDR).json()["code"]
    clock.now += 601
    assert post_session(client, code).status_code == 403
    assert not miner.calls


def test_wrong_guesses_close_window(env):
    client, *_ = env
    code = client.post("/api/helper/enable", headers=HDR).json()["code"]
    for _ in range(5):
        assert post_session(client, "AAAA-AAAA").status_code == 403
    assert post_session(client, code).status_code == 403  # window closed by guessing


def test_new_code_replaces_old(env):
    client, *_ = env
    first = client.post("/api/helper/enable", headers=HDR).json()["code"]
    second = client.post("/api/helper/enable", headers=HDR).json()["code"]
    assert first != second
    assert post_session(client, first).status_code == 403


def test_cancel(env):
    client, *_ = env
    code = client.post("/api/helper/enable", headers=HDR).json()["code"]
    client.post("/api/helper/cancel", headers=HDR)
    assert post_session(client, code).status_code == 403


def test_kick_rejection_keeps_code_for_retry(env):
    client, _, miner, *_ = env
    code = client.post("/api/helper/enable", headers=HDR).json()["code"]
    miner.error = AuthError("nope")
    assert post_session(client, code).status_code == 400
    miner.error = None
    assert post_session(client, code).status_code == 200


def test_kick_outage_is_502(env):
    client, _, miner, *_ = env
    code = client.post("/api/helper/enable", headers=HDR).json()["code"]
    miner.error = KickError("down")
    assert post_session(client, code).status_code == 502


def test_missing_session_token(env):
    client, *_ = env
    code = client.post("/api/helper/enable", headers=HDR).json()["code"]
    assert post_session(client, code, cookies="a=1; b=2").status_code == 400


def test_request_header_still_required(env):
    client, *_ = env
    code = client.post("/api/helper/enable", headers=HDR).json()["code"]
    assert post_session(client, code, headers={}).status_code == 403


def test_foreign_origin_rejected(env):
    client, *_ = env
    code = client.post("/api/helper/enable", headers=HDR).json()["code"]
    r = post_session(client, code, headers={**HDR, "Origin": "http://evil.example"})
    assert r.status_code == 403


def test_oversized_code_rejected(env):
    client, *_ = env
    client.post("/api/helper/enable", headers=HDR)
    assert post_session(client, "A" * 100).status_code == 403


def test_dashboard_routes_need_login_when_password_set(env):
    client, _, _, _, auth = env
    auth.password_hash = WebAuth.hash_password("pw")
    assert client.post("/api/helper/enable", headers=HDR).status_code == 401
    assert client.post("/api/helper/cancel", headers=HDR).status_code == 401
    assert client.get("/api/helper/download").status_code == 401
    # The helper endpoint stays reachable without a dashboard cookie, gated by the code.
    assert post_session(client, "ABCD-2345").status_code == 403


def test_helper_session_needs_code_even_with_password(env):
    client, _, miner, _, auth = env
    auth.password_hash = WebAuth.hash_password("pw")
    assert post_session(client, "ABCD-2345").status_code == 403
    assert not miner.calls


def test_download_bakes_in_url_with_crlf(env):
    client, *_ = env
    r = client.get("/api/helper/download")
    assert r.status_code == 200
    assert "attachment" in r.headers["content-disposition"]
    assert r.content == b"set U=http://192.168.1.50:8080\r\nline2\r\n"


def test_download_ignores_hostile_host(env):
    client, *_ = env
    r = client.get("/api/helper/download", headers={"Host": 'x"&calc&"'})
    assert b"calc" not in r.content
    assert b"set U=\r\n" in r.content


def test_real_template_is_a_valid_polyglot():
    text = (Path(__file__).resolve().parent.parent / "helper" / "KickLogin.bat").read_text(encoding="utf-8")
    assert text.startswith("<# : batch portion")
    assert text.count("#>") == 1 and "__DASHBOARD_URL__" in text
    assert text.isascii()  # cmd.exe reads the file in the OEM code page
