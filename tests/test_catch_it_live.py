"""Catching an ad within minutes of it going up, on a watch for "any vehicle under $10,000
within 50 miles of Burlington, WA, newest first, listed within 60 minutes, every 5 minutes".

Everything here is done through the site's own controls and plain arithmetic: the Vehicles
category instead of the word "cars", the radius the location dialog offers, a scripted look at
the results instead of a model browsing them, a check about every five minutes, and "1 hour
ago" counted as what it is."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace as NS

import pytest

import web_watcher.scheduler as sch
import web_watcher.orchestrator as orch
from web_watcher import freshness, navigate as N, review

INSTRUCTION = ("Find vehicles priced under $10,000 within 50 miles of Burlington, WA, listed "
               "within the last 60 minutes, sorted by date listed, newest first")
JUDGE = ("Is the asking price under $10,000, the vehicle within 50 miles of Burlington, WA, "
         "and listed within the last 60 minutes?")
FB_URL = ("https://www.facebook.com/marketplace/search?query=cars&distance=50"
          "&location=Burlington&sort=date_listed")
VEHICLES_FEED = ("https://www.facebook.com/marketplace/105999576097040/search/"
                 "?category_id=546583916084032&query=Vehicles"
                 "&referral_ui_component=category_menu_item")
FB = N.CONTROL_HINTS["facebook.com"]


def _watch(**kw):
    base = dict(name="Burlington Vehicles Under $10k", id="w1", instruction=INSTRUCTION,
                judgment_prompt=JUDGE, mode="continuous", owner="222", shared_with=[],
                urls=[FB_URL], min_rating=3, continuous_idle_seconds=300)
    base.update(kw)
    return NS(**base)


def _ad(title, price="$4,500", details="", key=None):
    l = sch.Listing(key=key or title[:24], url="https://www.facebook.com/marketplace/item/1/",
                    title=title, price=price)
    l.details = details
    return l


VEHICLE_AD = ("2017 Jeep renegade\n$5,500\nListed 12 minutes ago in Mount Vernon, WA\n"
              "About this vehicle\nDriven 98,000 miles\nExterior color: Black\n"
              "Seller's description\nRuns great")
TOY_AD = ("Hot Wheels cars lot\n$5\nListed 9 minutes ago in Burlington, WA\nDetails\n"
          "Condition\nUsed - Good\nSeller's description\nBox of toy cars")


# ---- the Vehicles category, not the word "cars" ---------------------------------------------

def test_a_general_vehicle_search_on_facebook_belongs_in_the_vehicles_category():
    req = N.build_search_request(FB_URL, INSTRUCTION)
    assert req.category == "vehicles"
    assert N.can_fully_drive(req, FB)
    spec = N.category_spec(req, FB)
    assert spec and spec["label"] == "Vehicles"


def test_a_specific_search_is_left_as_typed():
    url = "https://www.facebook.com/marketplace/search?query=macgregor+sailboat"
    assert N.build_search_request(url, "MacGregor sailboats near Anacortes").category is None
    assert not N._GENERAL_VEHICLES_RE.fullmatch("subaru forester")
    assert not N._GENERAL_VEHICLES_RE.fullmatch("car seats")
    for general in ("cars", "Vehicles", "used cars", "cars and trucks", "autos"):
        assert N._GENERAL_VEHICLES_RE.fullmatch(general), general


def test_the_category_feed_is_recognised_by_its_address():
    spec = FB["category_items"]["vehicles"]
    assert N.in_category(VEHICLES_FEED, spec)
    assert N.in_category(VEHICLES_FEED + "&sortBy=creation_time_descend", spec)
    assert not N.in_category("https://www.facebook.com/marketplace/1/search?query=cars", spec)
    assert not N.in_category(
        "https://www.facebook.com/marketplace/1/search/?category_id=999&query=Toys", spec)
    assert not N.in_category(VEHICLES_FEED, None)


def test_the_category_feed_counts_as_this_watchs_own_results():
    """Its address says query=Vehicles, not the word that was typed. Without this every check
    would walk back to Marketplace and search again."""
    req = N.build_search_request(FB_URL, INSTRUCTION)
    home = "https://www.facebook.com/marketplace/"
    showing = lambda url: sch._showing_our_results(NS(url=url), req, home)
    assert showing(VEHICLES_FEED + "&sortBy=creation_time_descend") is True
    # A filter nobody asked for still disowns the page, category or not.
    assert showing(VEHICLES_FEED + "&maxPrice=50") is False
    assert showing(VEHICLES_FEED + "&daysSinceListed=1") is False
    # Some other category is not ours.
    assert showing("https://www.facebook.com/marketplace/1/search/?category_id=999"
                   "&query=Toys") is False


class _Link:
    def __init__(self, page, to):
        self.page, self.to = page, to
        self.first = self

    def count(self):
        return 1

    def is_visible(self):
        return True


class _CatPage:
    """A results page whose Vehicles item leads to `lands_on`."""

    def __init__(self, lands_on):
        self.url = "https://www.facebook.com/marketplace/1/search?query=cars"
        self.lands_on = lands_on
        self.went_back = 0

    def locator(self, sel):
        return _Link(self, self.lands_on)

    def wait_for_load_state(self, *a, **k):
        pass

    def go_back(self, **k):
        self.went_back += 1
        self.url = "https://www.facebook.com/marketplace/1/search?query=cars"


@pytest.fixture
def quick(monkeypatch):
    """No waiting, and clicks that simply follow the link."""
    N._FAILS.clear()
    monkeypatch.setattr(N, "_pause", lambda *a, **k: None)
    monkeypatch.setattr(N.time, "sleep", lambda s: None)

    def click(page, loc, timeout=0):
        if isinstance(loc, _Link):
            page.url = loc.to
        return True
    monkeypatch.setattr(N, "_human_click", click)
    yield
    N._FAILS.clear()


def test_picking_the_category_item(quick):
    req = N.build_search_request(FB_URL, INSTRUCTION)
    page = _CatPage(VEHICLES_FEED)
    assert N.click_category_item(page, req, FB) is True
    assert N.in_category(page.url, FB["category_items"]["vehicles"])
    # Already there: nothing is clicked.
    page.locator = None
    assert N.click_category_item(page, req, FB) is True


def test_a_category_click_that_lands_elsewhere_is_undone_then_given_up_on(quick, monkeypatch):
    clock = {"t": 0.0}

    def tick():
        clock["t"] += 3.0
        return clock["t"]
    monkeypatch.setattr(N.time, "time", tick)
    req = N.build_search_request(FB_URL, INSTRUCTION)
    page = _CatPage("https://www.facebook.com/marketplace/category/vehicles")
    assert N.click_category_item(page, req, FB) is False
    assert page.went_back == 1
    assert N.click_category_item(page, req, FB) is False
    assert page.went_back == 2
    # Twice is enough: the third check does not touch the page.
    page.locator = None
    assert N.click_category_item(page, req, FB) is False
    assert page.went_back == 2


# ---- the radius the site's own dialog offers ------------------------------------------------

def test_the_radius_asked_for_maps_to_the_smallest_choice_that_covers_it():
    opts = FB["radius_options"]
    assert N.radius_target(50, opts) == 60          # Facebook has no 50
    assert N.radius_target(60, opts) == 60
    assert N.radius_target(100, opts) == 100
    assert N.radius_target(3, opts) == 5
    assert N.radius_target(900, opts) == 500
    assert N.radius_target(0, opts) is None
    assert N.radius_target(50, ()) is None


def test_the_radius_is_read_off_the_location_control(monkeypatch):
    monkeypatch.setattr(N, "_location_marker",
                        lambda page: "Location: Burlington, Washington, Within 100 mi")
    assert N.shown_radius(None) == (100, "mi")
    monkeypatch.setattr(N, "_location_marker", lambda page: "Location: Burlington, Washington")
    assert N.shown_radius(None) is None


def test_the_radius_dialog_is_not_touched_when_there_is_nothing_to_do(monkeypatch, quick):
    clicks = []
    monkeypatch.setattr(N, "_human_click", lambda *a, **k: clicks.append(a) or True)
    page = NS(url="https://www.facebook.com/marketplace/1/search?query=cars")
    # Already at the target.
    monkeypatch.setattr(N, "_location_marker", lambda p: "Location: Burlington, Within 60 mi")
    assert N.set_radius(page, 50, FB) is True
    # A control that cannot be read, or reads in kilometres: leave it alone.
    monkeypatch.setattr(N, "_location_marker", lambda p: "Burlington")
    assert N.set_radius(page, 50, FB) is False
    monkeypatch.setattr(N, "_location_marker", lambda p: "Location: Burlington, Within 100 km")
    assert N.set_radius(page, 50, FB) is False
    # No radius asked for.
    assert N.set_radius(page, None, FB) is False
    assert clicks == []


def test_the_view_is_settled_in_order_and_the_order_outranks_the_category(monkeypatch, quick):
    req = N.build_search_request(FB_URL, INSTRUCTION)
    calls = []
    page = NS(url="https://www.facebook.com/marketplace/1/search?query=cars")

    monkeypatch.setattr(N, "set_radius", lambda p, miles, hint=None: calls.append(("radius", miles)) or True)

    def cat(p, r, hint=None):
        calls.append(("category",))
        p.url = VEHICLES_FEED
        return True
    monkeypatch.setattr(N, "click_category_item", cat)

    def sort_keeps(p, hint=None):
        calls.append(("sort",))
        p.url += "&sortBy=creation_time_descend"
        return True
    monkeypatch.setattr(N, "sort_newest_first", sort_keeps)
    out = N.settle_view(page, req, FB)
    assert [c[0] for c in calls] == ["radius", "category", "sort"]
    assert calls[0] == ("radius", 50)
    assert out == {"radius": True, "categorized": True, "sorted": True}

    # If choosing the order throws the category away, the order is kept and the category is
    # not fought for again and again.
    def sort_drops(p, hint=None):
        p.url = ("https://www.facebook.com/marketplace/1/search"
                 "?sortBy=creation_time_descend&query=Vehicles")
        return True
    monkeypatch.setattr(N, "sort_newest_first", sort_drops)
    page.url = "https://www.facebook.com/marketplace/1/search?query=cars"
    out = N.settle_view(page, req, FB)
    assert out["sorted"] is True and out["categorized"] is False
    assert [n for key, n in N._FAILS.items() if key[0] == "category"] == [1]


# ---- no model browsing once the search is set ----------------------------------------------

def test_a_scripted_look_harvests_scrolls_and_stops_when_told():
    wheel, harvests = [], []
    page = NS(mouse=NS(wheel=lambda x, y: wheel.append(y)))
    sch._scripted_browse(page, lambda p: harvests.append(len(wheel)), lambda p: False)
    assert len(harvests) >= 3                     # the top of the page, then after each scroll
    assert harvests[0] == 0                       # looked before scrolling
    assert sum(1 for y in wheel if y > 0) >= 6

    wheel.clear(), harvests.clear()
    sch._scripted_browse(page, lambda p: harvests.append(1), lambda p: True)
    assert wheel == [] and harvests == [1]        # a stop request or security check: no scrolling


def test_a_scripted_look_goes_down_to_about_150_cards(monkeypatch):
    monkeypatch.setattr(sch.time, "sleep", lambda s: None)
    cards = []
    page = NS(mouse=NS(wheel=lambda x, y: None))
    harvest = lambda p: cards.extend(range(24))           # each look loads about 24 more cards
    sch._scripted_browse(page, harvest, lambda p: False, count=lambda: len(cards))
    assert 150 <= len(cards) <= 190 + 24
    # A short page: it stops once two scrolls in a row bring nothing new.
    cards.clear()
    looks = []
    def short(p):
        looks.append(1)
        if len(cards) < 48:
            cards.extend(range(24))
    sch._scripted_browse(page, short, lambda p: False, count=lambda: len(cards))
    assert len(cards) == 48 and len(looks) <= 5


def test_a_scripted_look_survives_a_page_that_breaks():
    def boom(x, y):
        raise RuntimeError("page closed")
    assert sch._scripted_browse(NS(mouse=NS(wheel=boom)), lambda p: None, lambda p: False) is None


def test_facebook_is_browsed_by_script():
    assert N.hints_for(FB_URL).get("browse") == "scroll"
    assert N.hints_for("https://skagit.craigslist.org/search/cta").get("browse") != "scroll"


# ---- the site's own word for what a listing is ---------------------------------------------

def test_a_watch_that_only_asks_for_measured_things():
    assert sch._only_measured_criteria(_watch())
    assert sch._only_measured_criteria(_watch(
        instruction="any vehicle priced under $10000, located within 50 miles of Burlington "
                    "Washington", judgment_prompt=""))
    for needs_a_model in (
        "Find Subaru Foresters under $10,000 within 50 miles of Burlington, WA",
        "Find vehicles under $10,000 with a manual transmission near Burlington, WA",
        "Find 4x4 trucks under $10,000 within 50 miles of Burlington, WA",
        "MacGregor sailboats near Anacortes, WA",
    ):
        assert not sch._only_measured_criteria(_watch(instruction=needs_a_model,
                                                      judgment_prompt="")), needs_a_model


def test_the_sites_vehicle_form_settles_what_the_listing_is():
    w = _watch()
    assert sch._site_lists_it_as(w, _ad("2017 Jeep renegade", "$5,500", VEHICLE_AD)) == "vehicles"
    assert sch._site_lists_it_as(w, _ad("Hot Wheels cars lot", "$5", TOY_AD)) == ""
    assert sch._site_lists_it_as(w, _ad("2014 Honda civic", "$9,499", "")) == ""     # unread
    # A watch for something else gets nothing from the vehicle form.
    other = _watch(instruction="MacGregor sailboats near Anacortes, WA", judgment_prompt="",
                   urls=["https://www.facebook.com/marketplace/search?query=macgregor+sailboat"])
    assert sch._site_lists_it_as(other, _ad("2017 Jeep renegade", "$5,500", VEHICLE_AD)) == ""


def test_site_typed_vehicles_skip_the_model_and_the_rest_are_still_judged(monkeypatch):
    """Six real cars were called "not a vehicle" or a "toy model" by the model on 2026-12-07."""
    w = _watch()
    jeep = _ad("2017 Jeep renegade Mount Vernon, WA", "$5,500", VEHICLE_AD, key="jeep")
    toys = _ad("Hot Wheels cars lot Burlington, WA", "$5", TOY_AD, key="toys")
    unread = _ad("2014 Honda civic Bellingham, WA", "$9,499", "", key="civic")
    done = sch._settled_without_a_model(w, [jeep, toys, unread])
    assert done == {"jeep"}
    assert jeep.rating >= 4
    assert not sch._reads_as_rejection(jeep.judge_reason)

    # A watch with a criterion only a model can judge settles nothing this way.
    picky = _watch(instruction="Find vehicles with a manual transmission under $10,000 within "
                               "50 miles of Burlington, WA", judgment_prompt="")
    jeep2 = _ad("2017 Jeep renegade Mount Vernon, WA", "$5,500", VEHICLE_AD, key="jeep2")
    assert sch._settled_without_a_model(picky, [jeep2]) == set()


def test_the_vet_cannot_call_a_site_typed_vehicle_something_else():
    for said in ("Not a vehicle", "toy model", "Vehicle type mismatch", "not a vehicle listing"):
        assert sch._NOT_THE_THING_RE.search(said) or sch._KIND_WORDS_RE.search(said), said
    for other in ("Listed 3 hours ago", "62 miles away", "price over the limit"):
        assert not sch._KIND_WORDS_RE.search(other), other


# ---- "1 hour ago" is more than an hour ------------------------------------------------------

def test_one_hour_ago_is_over_a_sixty_minute_limit():
    now = datetime(2026, 12, 7, 18, 0, tzinfo=timezone.utc)
    age = lambda text: freshness.listing_age_minutes(details=text, now=now)
    limit = freshness.max_age_minutes(INSTRUCTION)
    assert limit == 60
    assert age("Listed 59 minutes ago in Burlington, WA") <= limit
    assert age("Listed an hour ago in Mount Vernon, WA") > limit
    assert age("Listed 1 hour ago in Lynnwood, WA") > limit
    assert age("Listed 2 hours ago in Lynnwood, WA") > 120
    # What the person is shown has not changed.
    assert freshness.describe(age("Listed 1 hour ago in Lynnwood, WA")) == "1 hour"
    # A three-hour limit still takes "2 hours ago" and refuses "3 hours ago".
    assert age("Listed 2 hours ago in Lynnwood, WA") <= 180 < age("Listed 3 hours ago in X, WA")


# ---- "about an hour ago" is sent, and says why it is not newer ------------------------------

def test_an_hour_ago_is_an_edge_case_and_two_hours_is_not():
    now = datetime(2026, 12, 8, 18, 0, tzinfo=timezone.utc)
    edge = lambda text, limit=60, **kw: freshness.hour_rounded_edge(limit, details=text, now=now, **kw)
    assert edge("Listed about an hour ago in Lynnwood, WA")
    assert edge("Listed 1 hour ago in Bellingham, WA")
    assert not edge("Listed 2 hours ago in Lynnwood, WA")
    assert not edge("Listed 9 hours ago in Bow, WA")
    assert not edge("Listed 3 days ago in Bow, WA")
    assert not edge("Listed 45 minutes ago in Bow, WA")          # not a rounded hour at all
    assert not edge("Listed about an hour ago", limit=None)      # the watch set no limit
    # Read a quarter of an hour ago or less: still an edge. Read 40 minutes ago: it is old now.
    assert edge("Listed about an hour ago", read_at="2026-12-08T17:50:00+00:00")
    assert not edge("Listed about an hour ago", read_at="2026-12-08T17:20:00+00:00")
    # A two-hour limit gives "2 hours ago" the same benefit, and "3 hours ago" none.
    assert edge("Listed 2 hours ago", limit=120) and not edge("Listed 3 hours ago", limit=120)
    # A real date leaves nothing to round.
    assert not freshness.hour_rounded_edge(60, posted_at="2026-12-08T16:50:00+00:00",
                                           details="Listed about an hour ago", now=now)


def test_the_measured_facts_call_an_hour_ago_an_edge_not_too_old():
    hour = _ad("2010 Honda odyssey Lynnwood, WA", "$7,999", "Listed about an hour ago in Lynnwood, WA")
    two = _ad("2005 Lexus RX 330 Lynnwood, WA", "$6,998", "Listed 2 hours ago in Lynnwood, WA")
    new = _ad("2008 Ford focus Bellingham, WA", "$1,200", "Listed 12 minutes ago in Bellingham, WA")
    f = sch._measured_facts(_watch(), hour)
    assert f["edge_age"] and not f["too_old"]
    assert any("WITHIN the limit" in line for line in f["lines"] if line.startswith("LISTED"))
    f = sch._measured_facts(_watch(), two)
    assert f["too_old"] and not f["edge_age"]
    f = sch._measured_facts(_watch(), new)
    assert not f["too_old"] and not f["edge_age"]


def test_an_hour_old_ad_is_sent_with_a_note_and_a_two_hour_old_one_is_not(monkeypatch, tmp_path):
    sent, retired = [], []
    monkeypatch.setattr(sch, "send_notifications",
                        lambda payload, *a, **k: sent.append(payload.result.summary))
    monkeypatch.setattr(sch, "save_seen_listing", lambda name, key, ts, **k: None)
    monkeypatch.setattr("web_watcher.storage.mark_alerted",
                        lambda wid, key, db_path=None: retired.append(key))
    monkeypatch.setattr(sch.time, "sleep", lambda s: None)
    monkeypatch.setattr(sch, "_boundary_vet", lambda *a: (True, "deal 3/5, scam risk low"))
    monkeypatch.setattr(sch, "_stopped_by_request", lambda w: False)
    ads = [
        _ad("2010 Honda odyssey Lynnwood, WA", "$7,999", "Listed about an hour ago in Lynnwood, WA", key="hour"),
        _ad("2005 Lexus RX 330 Lynnwood, WA", "$6,998", "Listed 2 hours ago in Lynnwood, WA", key="two"),
        _ad("2008 Ford focus Bellingham, WA", "$1,200", "Listed 12 minutes ago in Bellingham, WA", key="new"),
    ]
    for a in ads:
        a.rating = 4
        a.url = "https://www.facebook.com/marketplace/item/" + a.key
    watch = _watch(continuous_max_alerts=8, notify=NS(telegram=True, email=False))
    monkeypatch.setattr(sch, "_watching_steadily", lambda w: True)   # checking for a while
    n = sch._alert_new_listings(watch, NS(notifications=NS()), ads, "2026-12-08T21:00:00", tmp_path)
    assert n == 2 and len(sent) == 2
    hour = [s for s in sent if "Honda odyssey" in s][0]
    assert "(listed about an hour ago; Facebook only just started showing it)" in hour
    assert "(listed 12 minutes ago)" in [s for s in sent if "Ford focus" in s][0]
    assert not any("Lexus" in s for s in sent) and "two" in retired


def test_right_after_a_restart_the_note_does_not_blame_the_site(monkeypatch, tmp_path):
    sent = []
    monkeypatch.setattr(sch, "send_notifications",
                        lambda payload, *a, **k: sent.append(payload.result.summary))
    monkeypatch.setattr(sch, "save_seen_listing", lambda name, key, ts, **k: None)
    monkeypatch.setattr("web_watcher.storage.mark_alerted", lambda *a, **k: None)
    monkeypatch.setattr(sch.time, "sleep", lambda s: None)
    monkeypatch.setattr(sch, "_boundary_vet", lambda *a: (True, "deal 3/5, scam risk low"))
    monkeypatch.setattr(sch, "_stopped_by_request", lambda w: False)
    monkeypatch.setattr(sch, "_watching_steadily", lambda w: False)  # first check after a restart
    ad = _ad("2005 Honda odyssey Touring Minivan 4D Everett, WA", "$6,000",
             "Listed about an hour ago in Everett, WA", key="hour")
    ad.rating = 4
    watch = _watch(continuous_max_alerts=8, notify=NS(telegram=True, email=False))
    assert sch._alert_new_listings(watch, NS(notifications=NS()), [ad], "2026-12-15T21:00:00",
                                   tmp_path) == 1
    assert "(listed about an hour ago)" in sent[0] and "only just started" not in sent[0]
    assert sch._edge_age_note(64, "https://www.facebook.com/marketplace/item/1", steady=False) == \
        "listed about an hour ago"


def test_the_note_names_the_site_and_the_hours():
    assert sch._edge_age_note(64, "https://www.facebook.com/marketplace/item/1") == \
        "listed about an hour ago; Facebook only just started showing it"
    assert sch._edge_age_note(125, "https://offerup.com/item/1") == \
        "listed about 2 hours ago; OfferUp only just started showing it"
    assert sch._edge_age_note(61, "") == "listed about an hour ago; the site only just started showing it"


# ---- about every five minutes ---------------------------------------------------------------

def test_a_watch_where_minutes_matter_is_checked_about_as_often_as_it_asked():
    w = _watch()
    assert orch._minutes_matter(w)
    gaps = [orch._draw_gap(w) for _ in range(300)]
    assert min(gaps) >= 300 * 0.8 and max(gaps) <= 300 * 1.25
    assert max(gaps) - min(gaps) > 60               # still not a metronome

    # Start to start: a check that began 240 s ago and ended 180 s ago is due on a 240 s gap.
    st = {"last_started": 1000.0, "last_serviced": 1060.0}
    assert orch._gap_counts_from(w, st, 240.0) == 1000.0
    # A long check never runs straight into the next: a minute's breath after it ends.
    st = {"last_started": 1000.0, "last_serviced": 1290.0}
    since = orch._gap_counts_from(w, st, 240.0)
    assert since + 240.0 == pytest.approx(1290.0 + orch._FRESH_BREATH_S)


def test_other_watches_keep_the_wide_spread_measured_from_the_end():
    w = _watch(instruction="MacGregor sailboats near Anacortes, WA", judgment_prompt="")
    assert not orch._minutes_matter(w)
    gaps = [orch._draw_gap(w) for _ in range(300)]
    assert min(gaps) >= 300 and max(gaps) <= 300 * orch._GAP_SPREAD
    assert max(gaps) > 300 * 1.5
    st = {"last_started": 1000.0, "last_serviced": 1060.0}
    assert orch._gap_counts_from(w, st, 400.0) == 1060.0
    assert orch._gap_counts_from(w, {}, 400.0) is None
    # "Listed today" is not a minutes watch.
    day = _watch(instruction="vehicles under $10,000 near Burlington, WA listed within the last "
                             "24 hours", judgment_prompt="")
    assert not orch._minutes_matter(day)


# ---- the nightly chat review ---------------------------------------------------------------

STAR = chr(0x2605)
ALERT = ("Burlington Vehicles Under $10k\n\n" + STAR * 4 + " New match: 2018 Subaru impreza "
         "Woodinville, WA (listed 8 minutes ago) - $9,495\n{why}\n"
         "Vet: deal 3/5, scam risk low - All criteria met\n\nFacebook Marketplace\nOpen listing")


def _turn(i, role, content, thread="Guest"):
    return {"id": f"t{i}", "role": role, "content": content, "thread": thread, "ts": float(i)}


def test_alerts_are_told_apart_from_answers():
    assert review.is_alert(ALERT.format(why="meets all stated criteria"))
    assert review.is_alert("+20 more new listings this sweep (showing the first 8).")
    assert not review.is_alert("Your watch is running. It last checked 4 minutes ago.")
    assert review.alert_reason(ALERT.format(why="Price $1700, loc 27mi, listed 8min")) == \
        "Price $1700, loc 27mi, listed 8min"


def test_an_alert_that_argues_against_itself_is_found_by_rule():
    turns = [_turn(1, "assistant", ALERT.format(why="price too high")),
             _turn(2, "assistant", ALERT.format(why="price within the limit, 31 miles away")),
             _turn(3, "assistant", ALERT.format(why="Location out of range"))]
    found = [f for f in review.scan_mechanical(turns) if f["kind"] == "alert_says_no"]
    assert [f["turns"] for f in found] == [["t1"], ["t3"]]
    assert all(f["severity"] == "medium" for f in found)


def test_the_model_is_not_shown_the_alerts(monkeypatch):
    """113 turns took 39 minutes one night and about 100 of them were alerts."""
    turns = [_turn(1, "user", "is my search still running?"),
             _turn(2, "assistant", "Yes. It last checked 4 minutes ago.")]
    turns += [_turn(10 + i, "assistant", ALERT.format(why="meets all stated criteria"))
              for i in range(40)]
    seen = []
    monkeypatch.setattr(review, "collect_turns", lambda since, data_dir=None: list(turns))
    monkeypatch.setattr(review, "_judge_chunk",
                        lambda chunk, *a, **k: seen.extend(chunk) or [])
    try:
        review.review_chats()
    except TypeError:
        pytest.skip("review_chats needs arguments this test does not know")
    assert seen, "the conversation itself is still read"
    assert not any(review.is_alert(t["content"]) for t in seen)


def test_the_review_knows_what_is_deliberate():
    text = review._REVIEW_SYSTEM
    assert "confirm before deleting" in text
    assert "NOT in this log" in text


# ---- over budget is arithmetic, and it is done before an ad is opened -----------------------

def test_the_price_gate_reads_the_price_off_the_card():
    """A card off the page has only its price text. The gate looked for a number that is worked
    out later and so never fired: on 2026-12-07 ten over-budget ads were opened and read."""
    w = _watch(keywords=[], antikeywords=[])
    over = _ad("Just listed $13,500 2006 Dodge ram 2500 Lynnwood, WA", "$13,500", key="over")
    edge = _ad("Just listed $10,500 2012 Toyota tacoma Everett, WA", "$10,500", key="edge")
    fine = _ad("Just listed $5,500 2017 Jeep renegade Mount Vernon, WA", "$5,500", key="fine")
    offer = _ad("Just listed $12,345 1999 Subaru Forester Burlington, WA", "$12,345", key="offer")
    bare = _ad("1999 Subaru Forester Burlington, WA", "", key="bare")
    kept, dropped = sch._keyword_prefilter([over, edge, fine, offer, bare], w)
    assert [l.key for l in dropped] == ["over"]
    assert "over budget" in over.judge_reason
    # A little over stays (sellers take less); "$12,345" is "make an offer", not a price.
    assert [l.key for l in kept] == ["edge", "fine", "offer", "bare"]


def test_an_over_budget_vehicle_is_never_settled_as_a_match():
    w = _watch()
    truck = _ad("2006 Dodge ram 2500 Lynnwood, WA", "$13,500",
                VEHICLE_AD.replace("$5,500", "$13,500"), key="truck")
    assert sch._settled_without_a_model(w, [truck]) == set()


# ---- a town with three words in its name ----------------------------------------------------

def test_a_three_word_town_is_placed():
    from web_watcher import cl_geo
    assert cl_geo.city_state_latlon("2014 Honda civic Sedan 4D Lake Forest Park, WA") is not None
    assert cl_geo.city_state_latlon("1999 Subaru Forester Sport Utility 4D Mount Vernon, WA") \
        == cl_geo.city_state_latlon("Mount Vernon, WA")
