"""What the chat review of 2026-12-07 turned up on a watch for "vehicles under $10,000 within
50 miles of Burlington, WA, listed within the last 60 minutes". Each finding is pinned here."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace as NS

import web_watcher.scheduler as sch
from web_watcher import cl_geo

INSTRUCTION = ("Find vehicles priced under $10,000 within 50 miles of Burlington, WA, listed "
               "within the last 60 minutes, sorted by date listed, newest first")


def _watch(**kw):
    base = dict(name="Burlington Vehicles Under $10k", id="w1", instruction=INSTRUCTION,
                judgment_prompt="", mode="continuous", owner="222", shared_with=[],
                urls=["https://www.facebook.com/marketplace/search?query=cars"])
    base.update(kw)
    return NS(**base)


def _car(title, price=""):
    return sch.Listing(key=title[:20], url="https://x/1", title=title, price=price)


# ---- an alert never carries a rejection the app overruled ------------------------------

def test_an_overruled_rejection_is_not_the_reason_on_the_alert():
    """A $9,495 Subaru reached a phone as "price too high" on a $10,000 watch: the first judge
    said so, arithmetic overruled it, and its words stayed on the listing."""
    assert sch._reads_as_rejection("price too high")
    assert sch._reads_as_rejection("Location out of range")
    assert sch._reads_as_rejection("Price too low")
    for fine in ("Price ok, location ok, time ok", "Meets all criteria",
                 "Price under $10k, within 50 miles, listed recently",
                 "Price $1000, loc 31mi, listed 34min ago", "meets all"):
        assert not sch._reads_as_rejection(fine), fine

    l = _car("2018 Subaru impreza 2.0i Woodinville, WA", "$9,495")
    why = sch._facts_reason(_watch(), l)
    assert "price within the limit" in why
    assert "miles away" in why
    assert not sch._reads_as_rejection(why)


def test_a_reason_with_nothing_measurable_still_says_something_true():
    l = _car("Old truck", "")
    assert sch._facts_reason(_watch(instruction="old trucks"), l) == "meets the stated limits"


# ---- "price too low" is not a failed criterion when only a maximum was stated -----------

def test_price_too_low_does_not_remove_a_car_from_an_under_10k_watch():
    l = _car("2011 Hyundai elantra Bellingham, WA", "$900")
    assert sch._appealable_rejection(_watch(), "Price too low", l.title, listing=l)
    # A different failure cited alongside still stands.
    assert not sch._appealable_rejection(_watch(), "Price too low, not a vehicle", l.title,
                                         listing=l)
    # And so does the rejection when the person DID set a floor.
    floor = _watch(instruction="Find trucks from $2,000 to $10,000 near Burlington, WA")
    assert not sch._appealable_rejection(floor, "Price too low", l.title, listing=l)


# ---- ads priced far below the budget are opened last ------------------------------------

def test_toy_cars_do_not_take_the_reads_from_real_cars():
    toys = [_car(f"1998 Racing Champions #{i} Lynnwood, WA", "$6") for i in range(10)]
    cars = [_car("2009 Audi a4 Everett, WA", "$4,995"), _car("1997 Ford taurus Ferndale, WA", "$1,700")]
    order = sch._read_order(_watch(), toys + cars)
    assert order[:2] == cars                       # real cars first, in their own order
    assert order[2:] == toys                       # nothing dropped
    # No stated budget, or a small one: the order is left alone.
    assert sch._read_order(_watch(instruction="sailrite sewing machines"), toys + cars) == toys + cars
    assert sch._read_order(_watch(instruction="bike under $200"), toys + cars) == toys + cars


# ---- towns the map did not know -----------------------------------------------------------

def test_towns_real_cards_named_can_be_placed():
    burlington = cl_geo.city_state_latlon("Burlington, WA")
    for town, lo, hi in (("Mt Vernon, WA", 0, 10), ("Lakebay, WA", 75, 100),
                         ("Camano Island, WA", 15, 35), ("Eastsound, WA", 20, 40)):
        where = cl_geo.city_state_latlon(f"2007 Ford crown victoria {town}")
        assert where, town
        assert lo <= cl_geo.miles_between(burlington, where) <= hi, town
    # The spelling given is still tried first, and an unknown name is still unknown.
    assert cl_geo.place_latlon_in_state("st. louis", "MO")
    assert cl_geo.place_latlon_in_state("St Louis", "MO")
    assert cl_geo.place_latlon_in_state("Ft Worth", "TX")
    assert cl_geo.place_latlon_in_state("Nowhereville", "WA") is None


def test_a_car_in_lakebay_is_not_sent_to_a_50_mile_watch():
    l = _car("2007 Ford crown victoria Lakebay, WA", "$4,500")
    assert sch._measured_facts(_watch(), l)["too_far"]
    near, far = sch._beyond_stated_radius(_watch(), [l, _car("2001 Volkswagen jetta Mt Vernon, WA", "$2,000")])
    assert far == [l] and len(near) == 1


# ---- the slow self-audit keeps out of a running watch's way ----------------------------

def test_the_review_night_window_sits_inside_the_watch_quiet_hours():
    from web_watcher import services
    assert services._review_night_now(datetime(2026, 12, 8, 2, 30))
    assert not services._review_night_now(datetime(2026, 12, 7, 19, 43))    # when it ran
    assert not services._review_night_now(datetime(2026, 12, 8, 0, 30))
    # Quiet hours start no later than 01:10 and end no earlier than 06:35 on any date.
    assert services._REVIEW_NIGHT_H[0] >= sch._QUIET_START_H + 0.42
    assert services._REVIEW_NIGHT_H[1] <= sch._QUIET_END_H - 0.42


def _one_pass(m, monkeypatch):
    calls = {"n": 0}

    def fake_wait(timeout=None):
        calls["n"] += 1
        return calls["n"] > 1
    monkeypatch.setattr(m._review_stop, "wait", fake_wait)
    m._review_scheduler()


def test_a_due_review_waits_for_the_night_while_a_watch_is_running(monkeypatch):
    import time as _time
    import web_watcher.config as C
    import web_watcher.review as R
    from web_watcher import services
    from web_watcher.config import AppConfig, ReviewConfig
    m = services.ServiceManager()
    started = []
    monkeypatch.setattr(m, "review_start", lambda *a, **k: started.append(1))
    monkeypatch.setattr(m, "orchestrator_running", lambda: True)
    monkeypatch.setattr(m, "review_status", lambda: {"status": "idle"})
    monkeypatch.setattr(m, "_await_review_then_notify", lambda cfg: None)
    monkeypatch.setattr(m, "_notify_audit_findings", lambda cfg, report: None)
    monkeypatch.setattr("web_watcher.audit.run_audit", lambda cfg: {})
    monkeypatch.setattr(C, "load", lambda: AppConfig(review=ReviewConfig(enabled=True, every_hours=24)))
    monkeypatch.setattr("web_watcher.llm._last_chat_at", float("-inf"))
    # Due two hours ago - the state at 19:43 on 2026-12-07.
    monkeypatch.setattr(R, "watermark", lambda data_dir=None: {"last_run_at": _time.time() - 26 * 3600})

    monkeypatch.setattr(services, "_review_night_now", lambda now=None: False)
    _one_pass(m, monkeypatch)
    assert started == []                           # evening: the watch keeps the graphics card

    monkeypatch.setattr(services, "_review_night_now", lambda now=None: True)
    _one_pass(m, monkeypatch)
    assert started == [1]                          # night: the watch is asleep, run it
