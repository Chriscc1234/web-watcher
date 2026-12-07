"""A watch for "vehicles within 50 miles of Burlington, listed in the last 60 minutes" sent its
owner 40 alerts in one evening (2026-12-06). The babysitting report listed why; each is pinned."""

from __future__ import annotations

from types import SimpleNamespace as NS

import web_watcher.scheduler as sch

INSTRUCTION = ("Find vehicles priced under $10,000 within 50 miles of Burlington, WA, listed "
               "within the last 60 minutes, sorted by date listed, newest first")


def _watch(**kw):
    base = dict(name="Burlington Vehicles Under $10k", id="w1", continuous_max_alerts=8,
                instruction=INSTRUCTION, judgment_prompt="", mode="continuous",
                notify=NS(telegram=True, email=False), owner="222", shared_with=[],
                urls=["https://www.facebook.com/marketplace/search?query=cars"])
    base.update(kw)
    return NS(**base)


def _car(key, title, details="", price=""):
    l = sch.Listing(key=key, url=f"https://x/{key}", title=title, price=price)
    l.details = details
    l.rating = 4
    return l


def _wire(monkeypatch):
    sent, seen, retired = [], [], []
    monkeypatch.setattr(sch, "send_notifications",
                        lambda payload, *a, **k: sent.append(payload.result.summary))
    monkeypatch.setattr(sch, "save_seen_listing", lambda name, key, ts, **k: seen.append(key))
    monkeypatch.setattr("web_watcher.storage.mark_alerted",
                        lambda wid, key, db_path=None: retired.append(key))
    monkeypatch.setattr(sch.time, "sleep", lambda s: None)
    monkeypatch.setattr(sch, "_boundary_vet", lambda *a: (True, "deal 3/5, scam risk low"))
    return sent, seen, retired


def test_only_listings_known_to_be_recent_are_alerted(monkeypatch, tmp_path):
    """11 of 21 alerts had no listing time at all, and 'Just listed' is a badge Facebook keeps
    up for hours."""
    sent, seen, retired = _wire(monkeypatch)
    cars = [
        _car("fresh", "2009 Subaru outback Marysville, WA", "Listed 12 minutes ago in Marysville, WA"),
        _car("badge", "Just listed $2,000 1998 Acura rl Everett, WA"),            # not read yet
        _car("badge5h", "Just listed $3,200 2000 Honda cr-v Arlington, WA",
             "Listed 5 hours ago in Arlington, WA"),
        _car("nodate", "2006 Nissan altima Sedro-Woolley, WA", "Runs and drives. Clean title."),
        _car("unread", "2000 Nissan maxima Bellingham, WA"),
    ]
    n = sch._alert_new_listings(_watch(), NS(notifications=NS()), cars, "2026-12-06T21:00:00", tmp_path)
    assert n == 1 and len(sent) == 1 and "Subaru outback" in sent[0]
    assert "(listed 12 minutes ago)" in sent[0]
    # Read, and the page gave no time (or an old one): never again. Unread: looked at next check.
    assert {"badge5h", "nodate"} <= set(retired)
    assert "unread" not in seen and "badge" not in seen and "unread" not in retired


def test_no_roundup_of_unvetted_leftovers_on_an_age_limited_watch(monkeypatch, tmp_path):
    sent, seen, _ = _wire(monkeypatch)
    cars = [_car(f"c{i}", f"200{i} Honda civic Mount Vernon, WA", "Listed 5 minutes ago in Mount Vernon, WA")
            for i in range(5)]
    n = sch._alert_new_listings(_watch(continuous_max_alerts=2), NS(notifications=NS()), cars,
                                "2026-12-06T21:00:00", tmp_path)
    assert n == 2 and len(sent) == 2 and not any("more new listing" in s for s in sent)
    assert "c4" not in seen                              # the rest wait for the next check


def test_no_grace_on_straight_line_miles():
    """Kirkland and Redmond measure ~55 straight-line miles from Burlington (60+ by road) and
    reached a person who asked for 50."""
    for town in ("Kirkland, WA", "Redmond, WA"):
        f = sch._measured_facts(_watch(), _car("k", f"2005 BMW x5 {town}"))
        assert f["miles"] > 50 and f["too_far"], (town, f["miles"])
    near = sch._measured_facts(_watch(), _car("e", "1998 Acura rl Everett, WA"))
    assert near["miles"] < 50 and not near["too_far"]


def test_a_stop_holds_alerts_even_when_the_orchestrator_is_driving(monkeypatch, tmp_path):
    """Nine alerts went out nine minutes after the watch was stopped: a check in flight under
    The Watcher has no per-watch stop signal."""
    sent, seen, _ = _wire(monkeypatch)
    monkeypatch.setattr(sch, "_STOP_CHECK_IN_TESTS", True)
    monkeypatch.setattr(sch, "_remembered_running_set", lambda: set())       # stopped by request
    car = _car("fresh", "2009 Subaru outback Marysville, WA", "Listed 12 minutes ago in Marysville, WA")
    assert sch._alert_new_listings(_watch(), NS(notifications=NS()), [car],
                                   "2026-12-06T21:10:50", tmp_path) == 0
    assert sent == [] and seen == ["fresh"]              # held for when it is started again
    monkeypatch.setattr(sch, "_remembered_running_set", lambda: {"Burlington Vehicles Under $10k"})
    assert sch._alert_new_listings(_watch(), NS(notifications=NS()), [car],
                                   "2026-12-06T21:10:50", tmp_path) == 1
    monkeypatch.setattr(sch, "_remembered_running_set", lambda: None)        # never recorded
    assert sch._stopped_by_request(_watch()) is False


def test_titles_and_prices_are_cleaned_before_anyone_reads_them():
    assert sch._clean_title_price(_car("a", "Just listed $2,000 1998 Acura rl 3.5 Sedan 4D Everett, WA",
                                       price="$2,000")) == ("1998 Acura rl 3.5 Sedan 4D Everett, WA", "$2,000")
    # A crossed-out old price in the title is not the price.
    assert sch._clean_title_price(_car("b", "$600 1997 Honda civic Mt Vernon, WA", price="$450")) == \
        ("1997 Honda civic Mt Vernon, WA", "$450 (was $600)")
    assert sch._clean_title_price(_car("c", "2006 Nissan altima Sedro-Woolley, WA", price="$500")) == \
        ("2006 Nissan altima Sedro-Woolley, WA", "$500")
    assert sch._clean_title_price(_car("d", "$1,500 2012 Nissan sentra")) == ("2012 Nissan sentra", "$1,500")


def test_a_budget_or_age_rejection_the_app_can_check_is_overturned():
    """'$600 1997 Honda civic ... $450 - Over budget' on a $10,000 watch; price drops removed as
    'Price discrepancy, listing age'."""
    w = _watch()
    cheap = _car("b", "$600 1997 Honda civic Mt Vernon, WA", price="$450")
    assert sch._appealable_rejection(w, "Over budget", cheap.title, listing=cheap)
    assert sch._appealable_rejection(w, "Price discrepancy, listing age", cheap.title, listing=cheap)
    dear = _car("x", "2019 Toyota tacoma Mount Vernon, WA", price="$24,000")
    assert sch._appealable_rejection(w, "Over budget", dear.title, listing=dear) == ""
    # A real failure cited alongside still stands.
    assert sch._appealable_rejection(w, "Over budget, not a vehicle", cheap.title, listing=cheap) == ""
    # With no price known, a stated budget is not waved through.
    assert sch._appealable_rejection(w, "Over budget", "2001 Lexus", listing=_car("n", "2001 Lexus")) == ""


def test_reasons_reach_the_phone_without_html_entities(monkeypatch, tmp_path):
    sent, _, _ = _wire(monkeypatch)
    monkeypatch.setattr(sch, "_boundary_vet", lambda *a: (True, "deal 3/5 - Price &amp; location valid"))
    car = _car("fresh", "2009 Subaru outback Marysville, WA", "Listed 12 minutes ago in Marysville, WA")
    car.judge_reason = "Price &amp; location ok"
    sch._alert_new_listings(_watch(), NS(notifications=NS()), [car], "2026-12-06T21:00:00", tmp_path)
    assert "&amp;" not in sent[0] and "Price & location" in sent[0]


def test_a_listing_time_glued_to_the_price_is_still_read():
    """Facebook's page text has no space between the price and the time: on 2026-12-07 every
    ad was logged as 'its page does not say when it was listed' and nothing was alerted."""
    from datetime import datetime, timezone
    from web_watcher import freshness as F
    now = datetime(2026, 12, 7, 16, 0, tzinfo=timezone.utc)
    age = lambda body: F.listing_age_minutes(details=body, now=now)
    assert age("2010 Subaru Impreza 2.5i-S Hatchback AWD$4,500$5,500Listed 6 days ago in Bellingham, WASend") == 6 * 1440
    assert age("2006 Infiniti m35x$200Listed 4 weeks ago in Everett, WA") == 4 * 10080
    assert age("2009 Subaru outback$3,000Listed 12 minutes ago in Marysville, WA") == 12
    assert age("1998 Acura rl$2,000Listed just now in Everett, WA") == 0
    assert age("Chevy Collector Cars$50 In stockListed in Mt Vernon, WA Door pickup") is None
    assert age("Never unlisted 3 days ago, always enlisted 2 hours ago") is None
