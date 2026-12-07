"""'Is Facebook still connected?' has to be answerable after a restart.

The dashboard's label lived only in the page and meant 'the login window closed'. The app
now reads its own browser profile: the names and dates of Facebook's login cookies, never
their values, and without visiting Facebook."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

from web_watcher import fb_safety

_EPOCH = datetime(1601, 1, 1, tzinfo=timezone.utc)


def _chrome_us(dt: datetime) -> int:
    return int((dt - _EPOCH).total_seconds() * 1_000_000)


def _profile(tmp_path, cookies):
    store = tmp_path / "Default" / "Network"
    store.mkdir(parents=True)
    con = sqlite3.connect(str(store / "Cookies"))
    con.execute("CREATE TABLE cookies (host_key TEXT, name TEXT, encrypted_value BLOB, "
                "expires_utc INTEGER, last_update_utc INTEGER)")
    now = datetime.now(timezone.utc)
    for name, days in cookies:
        con.execute("INSERT INTO cookies VALUES (?,?,?,?,?)",
                    (".facebook.com", name, b"SECRET-" + name.encode(),
                     _chrome_us(now + timedelta(days=days)), _chrome_us(now)))
    con.commit()
    con.close()
    fb_safety._SESSION_CACHE.clear()
    return tmp_path


def test_a_saved_login_reads_as_connected(tmp_path):
    state = fb_safety.session_state(_profile(tmp_path, [("c_user", 365), ("xs", 365), ("datr", 300)]))
    assert state["connected"] is True
    assert state["saved_at"] and state["expires_at"]
    assert "SECRET" not in repr(state)                 # values are never read out


def test_no_login_cookie_is_not_connected(tmp_path):
    # datr/sb are left behind by merely VISITING facebook.com - they are not a login.
    state = fb_safety.session_state(_profile(tmp_path, [("datr", 300), ("sb", 300)]))
    assert state["connected"] is False and "no Facebook login" in state["detail"]


def test_an_expired_login_is_not_connected(tmp_path):
    state = fb_safety.session_state(_profile(tmp_path, [("c_user", -2), ("xs", -2)]))
    assert state["connected"] is False and "expired" in state["detail"]


def test_no_profile_yet_is_not_connected(tmp_path):
    fb_safety._SESSION_CACHE.clear()
    assert fb_safety.session_state(tmp_path / "nope")["connected"] is False


def test_a_locked_profile_reports_the_last_known_answer(tmp_path, monkeypatch):
    prof = _profile(tmp_path, [("c_user", 365), ("xs", 365)])
    assert fb_safety.session_state(prof)["connected"] is True
    import shutil

    def locked(*a, **k):
        raise PermissionError("Chrome has the cookie store open")
    monkeypatch.setattr(shutil, "copy2", locked)        # a Facebook watch is mid-sweep
    state = fb_safety.session_state(prof)
    assert state["connected"] is True and "last known" in state["detail"]
    fb_safety._SESSION_CACHE.clear()
    assert fb_safety.session_state(prof)["connected"] is None      # never a guess


def test_the_status_endpoint_carries_the_saved_session(tmp_path, monkeypatch):
    from unittest.mock import MagicMock
    from fastapi.testclient import TestClient
    from web_watcher.dashboard.server import create_app
    prof = _profile(tmp_path, [("c_user", 365), ("xs", 365)])
    monkeypatch.setattr(fb_safety, "session_state", lambda profile_dir=None,
                        _real=fb_safety.session_state: _real(prof))
    monkeypatch.setattr(fb_safety, "is_halted", lambda data_dir=None: False)
    mgr = MagicMock()
    mgr.fb_connect_status.return_value = "idle"         # the app was restarted since login
    body = TestClient(create_app(mgr)).get("/api/connect/facebook").json()
    assert body["status"] == "idle" and body["session"]["connected"] is True
    assert body["halted"] is False
