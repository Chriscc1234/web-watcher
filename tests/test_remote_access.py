"""Phone access: the dashboard has no login because only this PC could reach it. A tunnel
changes that, so everything that did not come straight from this PC needs a session, and a
session comes only from a one-time link sent to the owner's own Telegram."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from web_watcher import remote_access as RA
from web_watcher.dashboard import server as S

TUNNEL = {"cf-connecting-ip": "203.0.113.9", "x-forwarded-for": "203.0.113.9"}


@pytest.fixture()
def app(tmp_path, monkeypatch):
    monkeypatch.setattr(RA, "_path", lambda: tmp_path / "remote_access.json")
    return S.create_app(MagicMock(), remote_gate=True)


def _local(app):
    return TestClient(app, base_url="http://127.0.0.1:7878", client=("127.0.0.1", 50001))


def _phone(app):
    # What a tunnel delivers: the socket peer IS 127.0.0.1 (the tunnel runs on this PC).
    return TestClient(app, base_url="https://quiet-river.trycloudflare.com",
                      client=("127.0.0.1", 50002), headers=TUNNEL, follow_redirects=False)


def test_what_counts_as_local():
    assert RA.is_local("127.0.0.1", {"host": "127.0.0.1:7878"})
    assert RA.is_local("127.0.0.1", {"host": "localhost:7878"})
    assert not RA.is_local("192.168.50.20", {"host": "127.0.0.1:7878"})          # another machine
    assert not RA.is_local("127.0.0.1", {"host": "x.trycloudflare.com"})         # a tunnel's Host
    assert not RA.is_local("127.0.0.1", {"host": "127.0.0.1:7878", "X-Forwarded-For": "1.2.3.4"})
    assert not RA.is_local("127.0.0.1", {"host": "127.0.0.1:7878", "CF-Ray": "abc"})


def test_off_by_default_and_the_pc_is_never_gated(app):
    assert _local(app).get("/api/health").status_code == 200
    r = _phone(app).get("/")
    assert r.status_code == 403 and "turned off" in r.text
    assert _phone(app).get("/api/watches").status_code == 403


def test_one_time_link_signs_a_phone_in(app, monkeypatch):
    sent = []
    monkeypatch.setattr(S, "_send_dashboard_link", lambda cfg=None: sent.append(RA.new_link()) or True)
    local = _local(app)
    assert local.post("/api/remote", json={"enabled": True}).json()["enabled"] is True
    assert local.post("/api/remote/url", json={"url": "http://not-https.example"}).status_code == 400
    assert local.post("/api/remote/url",
                      json={"url": "https://quiet-river.trycloudflare.com"}).json()["sent"] is True
    link = sent[0]
    token = link.split("?t=")[1]
    assert link.startswith("https://quiet-river.trycloudflare.com/?t=")

    phone = _phone(app)
    assert phone.get("/api/watches").status_code == 401               # not signed in yet
    assert phone.get("/").status_code == 401

    # LOADING the link does not use it up - a chat app's link preview does exactly this.
    page = phone.get("/", params={"t": token})
    assert page.status_code == 200 and "Open my dashboard" in page.text
    assert RA.link_is_live(token)
    assert "set-cookie" not in {k.lower() for k in page.headers}

    done = phone.post(RA.OPEN_PATH, content=f"t={token}",
                      headers={"content-type": "application/x-www-form-urlencoded"})
    assert done.status_code == 303 and RA.COOKIE in done.headers.get("set-cookie", "")
    cookie = done.headers["set-cookie"].lower()
    assert "httponly" in cookie and "secure" in cookie and "samesite=lax" in cookie

    assert phone.get("/api/health").status_code == 200                # signed in
    # The link is single-use.
    again = _phone(app).post(RA.OPEN_PATH, content=f"t={token}",
                             headers={"content-type": "application/x-www-form-urlencoded"})
    assert again.status_code == 401 and "expired" in again.text
    # A signed-in phone still cannot turn phone access on/off or mint links.
    assert phone.post("/api/remote", json={"enabled": False}).status_code == 403
    assert phone.post("/api/remote/link").status_code == 403

    # Turning it off forgets every session.
    local.post("/api/remote", json={"enabled": False})
    assert phone.get("/api/health").status_code == 403
    assert RA.state() == {"enabled": False, "url": "", "sessions": 0}


def test_no_link_without_an_address_or_when_off(app):
    assert RA.new_link() is None
    RA.set_enabled(True)
    assert RA.new_link() is None                     # on, but no public address yet
    assert RA.set_url("https://quiet-river.trycloudflare.com")
    assert RA.new_link()
    assert RA.redeem("not-a-token") is None and RA.redeem("x" * 40) is None
    assert not RA.session_ok("x" * 40)


def test_the_icons_load_before_sign_in_so_the_app_can_be_installed(app):
    RA.set_enabled(True)
    phone = _phone(app)
    assert phone.get("/manifest.webmanifest").status_code == 200
    assert phone.get("/icon-192.png").status_code == 200
    assert phone.get("/index.html").status_code == 401


def test_dashboard_link_is_a_recognised_request():
    for text in ("dashboard link", "Dashboard link please", "/dashboard", "send me the dashboard link",
                 "phone access"):
        assert S._DASHBOARD_LINK_RE.match(text), text
    for text in ("how do I see my dashboard on a tablet?", "watch for phone cases under $20",
                 "link me the Subaru"):
        assert not S._DASHBOARD_LINK_RE.match(text), text
