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


# -- v0.220: what he asked for is "under an hour old", so the reads go where that can be true --

def _iso_ago(minutes):
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()


def test_reads_are_not_spent_on_ads_beyond_the_radius():
    """Facebook showed Tacoma, Kent and Yelm to a "within 50 miles of Burlington" watch, and
    most of each check's ~45-second reads went to them."""
    cars = [_car("t", "Just listed $4,500 2005 Arctic fox Tacoma, WA"),
            _car("m", "2009 Subaru outback Marysville, WA"),
            _car("y", "2002 Subaru legacy Yelm, WA"),
            _car("u", "2011 Ford ranger clean title"),                 # no town: cannot be placed
            _car("b", "2007 Toyota corolla Burlington, WA")]
    near, far = sch._beyond_stated_radius(_watch(), cars)
    assert [l.key for l in far] == ["t", "y"] and [l.key for l in near] == ["m", "u", "b"]
    # A watch that names no radius opens everything, as before.
    no_radius = _watch(instruction="Find vehicles priced under $10,000 near Burlington, WA", urls=[])
    near, far = sch._beyond_stated_radius(no_radius, cars)
    assert len(near) == 5 and far == []


def test_the_backlog_reads_only_ads_that_can_still_be_under_the_limit(monkeypatch, tmp_path):
    """50 unread ads sat in the backlog, read four per check OLDEST first - on a watch that can
    only ever send the newest."""
    rows = [  # newest first, as the store returns them
        dict(listing_key="new", url="https://x/new", title="2009 Subaru outback Marysville, WA",
             price_text="$3,000", details="", first_seen=_iso_ago(8), rating=4, judge_reason="ok"),
        dict(listing_key="far", url="https://x/far", title="2012 Ford Focus Tacoma, WA",
             price_text="$2,000", details="", first_seen=_iso_ago(9), rating=4, judge_reason="ok"),
        dict(listing_key="old", url="https://x/old", title="2001 Honda civic Mount Vernon, WA",
             price_text="$1,500", details="", first_seen=_iso_ago(300), rating=4, judge_reason="ok"),
    ]
    monkeypatch.setattr("web_watcher.storage.query_listings", lambda **k: rows)
    monkeypatch.setattr(sch, "_wants_deep_read", lambda w: True)
    monkeypatch.setattr(sch, "_drip_unalerted", lambda *a, **k: 0)
    monkeypatch.setattr(sch, "upsert_listing", lambda *a, **k: None)
    opened, offered = [], []

    def read(page, batch, stop_event=None):
        for l in batch:
            opened.append(l.key)
            l.details = "2009 Subaru outback$3,000Listed 20 minutes ago in Marysville, WA"
    monkeypatch.setattr(sch, "_capture_listing_bodies", read)
    monkeypatch.setattr(sch, "_alert_new_listings",
                        lambda w, c, ls, ts, db=None, stop_event=None: offered.extend(ls) or len(ls))
    assert sch._explore_matches(_watch(), NS(notifications=NS()), tmp_path, object()) == 1
    assert opened == ["new"]                       # not the Tacoma ad, not the five-hour-old one
    # ...and it is offered at once, with the rating it was given, not held for the next check.
    assert [l.key for l in offered] == ["new"] and offered[0].rating == 4

    # A watch with no age limit still drains its backlog oldest first and alerts by the drip.
    opened.clear(); offered.clear()
    plain = _watch(instruction="Find vehicles priced under $10,000 within 50 miles of Burlington, WA")
    sch._explore_matches(plain, NS(notifications=NS()), tmp_path, object())
    assert opened[0] == "old" and offered == []


def test_a_match_read_after_its_first_check_can_still_be_sent(monkeypatch, tmp_path):
    """Queued matches reached the alert step with no ad text, so an age-limited watch held
    every one "until its ad has been read" for ever."""
    sent, seen, retired = _wire(monkeypatch)
    body = "2009 Subaru outback$3,000Listed 12 minutes ago in Marysville, WA"
    rows = [
        dict(listing_key="ok", url="https://x/ok", title="2009 Subaru outback Marysville, WA",
             price_text="$3,000", details=body, first_seen=_iso_ago(10), rating=4, judge_reason=""),
        # Said "12 minutes ago" when read, but that was 55 minutes back: over the hour now.
        dict(listing_key="stale", url="https://x/stale", title="2008 Subaru forester Marysville, WA",
             price_text="$3,500", details=body, first_seen=_iso_ago(55), rating=4, judge_reason=""),
    ]
    monkeypatch.setattr("web_watcher.storage.unalerted_matches", lambda *a, **k: rows)
    n = sch._drip_unalerted(_watch(), NS(notifications=NS()), tmp_path, "2026-12-07T17:00:00")
    assert n == 1 and len(sent) == 1 and "Subaru outback" in sent[0]
    # Seen ten minutes before it went out: the alert says when.
    assert "(listed 22 minutes ago; I first saw it at " in sent[0]
    assert "stale" in retired
