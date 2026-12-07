"""The watcher's browser stays out of the way of the person using the PC.

"All the web watcher browsers are on top of the screen... so I can actually use the computer."
Measured with a real Chrome on 2026-12-06 (see web_watcher/winfocus.py): a minimized watcher
window works completely, but opening a NEW TAB in it - one per listing read - restores it
and takes the keyboard; and to a web page a minimized window is detectable unless masked."""

from __future__ import annotations

from types import SimpleNamespace as NS
from unittest.mock import MagicMock

import pytest

import web_watcher.scheduler as sch
from web_watcher import browser as B
from web_watcher import winfocus as W
from web_watcher.config import AppConfig


def test_the_default_is_behind_your_windows():
    assert AppConfig().browser.window == "background"


def test_winfocus_is_harmless_with_nothing_to_act_on():
    assert isinstance(W.watcher_windows(), set)
    assert W.minimize_quietly([]) == 0 and W.send_to_back([]) == 0
    assert W.any_minimized([]) is False and W.restore(0) is False


class _Page:
    def __init__(self):
        self.url = "https://www.facebook.com/marketplace/1059/search?query=cars"
        self.gotos, self.backs, self.fronted = [], 0, 0
        self.context = NS(pages=[self], new_page=MagicMock(side_effect=AssertionError(
            "a new tab would restore a minimized window and take the keyboard")))

    def goto(self, url, **kw):
        self.gotos.append((url, kw.get("referer")))
        self.url = url

    def go_back(self, **kw):
        self.backs += 1
        self.url = "https://www.facebook.com/marketplace/1059/search?query=cars"

    def bring_to_front(self):
        self.fronted += 1


def _quiet(monkeypatch):
    monkeypatch.setattr(sch, "dismiss_popups", lambda *a, **k: None)
    monkeypatch.setattr(sch, "human_read", lambda tab, stop_event=None: 0.0)
    monkeypatch.setattr(sch, "extract_listing_body", lambda tab: "2009 Honda Civic, clean title")
    monkeypatch.setattr(sch, "extract_listing_posted_at", lambda tab: "")
    monkeypatch.setattr("web_watcher.monitor.extract_seller_details", lambda tab: "")
    monkeypatch.setattr("web_watcher.archive.capture_temp", lambda tab, key: None)


def test_a_minimized_window_reads_listings_in_the_same_tab(monkeypatch):
    _quiet(monkeypatch)
    monkeypatch.setattr(sch, "_watcher_window_minimized", lambda: True)
    monkeypatch.setattr(sch, "_open_listing_tab",
                        lambda *a, **k: pytest.fail("must not open a tab while minimized"))
    page = _Page()
    results = page.url
    l = sch.Listing(key="fb:1", url="https://www.facebook.com/marketplace/item/1/", title="Civic",
                    price="$4,500")
    sch._capture_listing_bodies(page, [l], stop_event=None)
    assert page.gotos == [("https://www.facebook.com/marketplace/item/1/", results)]   # referer kept
    assert page.backs == 1 and page.url == results          # back on the results afterwards
    assert page.fronted == 0                                # bring_to_front restores too
    assert l.details.startswith("2009 Honda Civic")


def test_an_open_window_still_reads_in_its_own_tab(monkeypatch):
    _quiet(monkeypatch)
    monkeypatch.setattr(sch, "_watcher_window_minimized", lambda: False)
    tab = MagicMock()
    opened = []
    monkeypatch.setattr(sch, "_open_listing_tab",
                        lambda page, ctx, url, stop_event=None: opened.append(url) or tab)
    page = _Page()
    l = sch.Listing(key="fb:1", url="https://x/item/1", title="Civic", price="$4,500")
    sch._capture_listing_bodies(page, [l], stop_event=None)
    assert opened == ["https://x/item/1"] and page.gotos == [] and page.backs == 0
    tab.close.assert_called_once()


def _session(mode, **kw):
    s = B.BrowserSession(headless=False, window_mode=mode, **kw)
    s._hwnds = {101}
    s._fg_before = 55
    return s


def test_the_window_is_settled_according_to_the_setting(monkeypatch):
    calls = []
    monkeypatch.setattr(W, "minimize_quietly", lambda h: calls.append(("min", set(h))) or 1)
    monkeypatch.setattr(W, "send_to_back", lambda h: calls.append(("back", set(h))) or 1)
    monkeypatch.setattr(W, "restore", lambda h: calls.append(("restore", h)) or True)
    monkeypatch.setattr(W, "foreground", lambda: 101)          # the new window took the keyboard

    _session("minimized")._settle_window()
    assert calls == [("min", {101})]

    calls.clear()
    _session("background")._settle_window()
    assert calls == [("back", {101}), ("restore", 55)]         # behind everything, keyboard back

    calls.clear()
    _session("normal")._settle_window()
    B.BrowserSession(headless=True, window_mode="minimized")._settle_window()
    # A window a PERSON is driving (the Facebook sign-in) is never tucked away.
    _session("minimized", inject_patches=False)._settle_window()
    assert calls == []


def test_a_minimized_window_does_not_look_minimized_to_the_page():
    """Unmasked it reports screenX = -32000 and an outer size of 160x28 around a full page."""
    js = B._MINIMIZED_MASK_JS
    for name in ("screenX", "screenY", "outerWidth", "outerHeight"):
        assert name in js
    assert "-30000" in js and "real.call(window)" in js        # real values pass through otherwise
    import inspect
    assert "_MINIMIZED_MASK_JS" in inspect.getsource(B.BrowserSession.__enter__)


def test_the_setting_is_readable_and_validated():
    from fastapi.testclient import TestClient
    from web_watcher.dashboard.server import create_app
    import web_watcher.config as C
    cfg = AppConfig()
    import contextlib
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(C, "load", lambda path=None: cfg)
        mp.setattr(C, "save", lambda c, path=None: None)
        mp.setattr(C, "lock", lambda: contextlib.nullcontext(), raising=False)
        client = TestClient(create_app(MagicMock()))
        assert client.get("/api/browser").json()["window"] == "background"
        assert client.post("/api/browser", json={"window": "minimized"}).json()["window"] == "minimized"
        assert client.post("/api/browser", json={"window": "sideways"}).json()["window"] == "minimized"
