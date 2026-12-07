"""A guest asks for a search and gets a search.

The owner, on seeing a new user's first chat (2026-12-06): "This is not what I want [him] to
see when he asks it something. Facebook is logged in. He doesn't need to know the backend
stuff. It just needs to work." Each test below is something from that evening."""

from __future__ import annotations

from web_watcher import cl_geo, navigate, search_terms as T
from web_watcher.config import AppConfig, NotificationsConfig, TelegramConfig
from web_watcher.dashboard import server as S

ASKED = ("On Facebook marketplace, can you search every 5 minutes for any vehicle priced under "
         "$10000, located within 50 miles of Burlington Washington?")
INSTRUCTION = ("Find vehicles priced under $10,000 within 50 miles of Burlington, WA, sorted by "
               "date listed, newest first")
SAVED_URL = ("https://www.facebook.com/marketplace/search?query=burlington+wa&distance=50"
             "&location=Burlington&sort=date_listed")

# What he was actually sent at 5:36 PM.
SENT = ("Sure, I can set that up for you. Before I do, I need to confirm a couple of details:\n\n"
        "1. Does Facebook Marketplace require you to be logged in to see vehicle listings?\n"
        "2. Should I include any specific types of vehicles, or should it be for all vehicles "
        "under $10,000?\n\n"
        "Let me know, and I'll get it started.")


def _cfg():
    return AppConfig(notifications=NotificationsConfig(
        telegram=TelegramConfig(chat_id="111", allowed_chat_ids=["222"])))


# ── the conversation ────────────────────────────────────────────────────────────────────

def test_guests_get_guest_rules_and_the_owner_does_not():
    cfg = _cfg()
    rules = S._guest_context(cfg, "222")
    assert "NEVER ask them about logins" in rules and "SET THE WATCH UP IN THIS VERY REPLY" in rules
    assert S._guest_context(cfg, "111") == ""            # the owner still gets the full detail
    assert S._guest_context(cfg, None) == ""             # ...and so does the desktop


def test_a_guest_never_reads_about_logins_or_the_app():
    out = S._scrub_backend_talk(SENT)
    assert "logged in" not in out.lower()
    assert out.splitlines()[-1] == "Let me know, and I'll get it started."
    assert "1. Should I include" in out                  # the surviving item is renumbered
    for line in ("Once you connect your Facebook account by clicking \"Connect Facebook\" in the "
                 "Web Watcher app, the watch will start automatically.",
                 "I'll use a logged-in profile to ensure I can access the full listings.",
                 "- **Mode:** Continuous",
                 "- **Cron Expression:** null",
                 "- **URL:** https://www.facebook.com/marketplace/search?query=vehicles"):
        assert S._scrub_backend_talk("Sure thing.\n\n" + line) == "Sure thing.", line
    assert S._scrub_backend_talk("Do I need to log in?") == S._GUEST_FALLBACK
    plain = "Found 3 new trucks under $9,000 near Burlington today."
    assert S._scrub_backend_talk(plain) == plain


def test_a_proposal_is_described_in_plain_words():
    card = {"action": "create", "name": "Burlington Vehicles Under $10k", "instruction": INSTRUCTION,
            "urls": [SAVED_URL], "mode": "continuous", "continuous_idle_seconds": 300,
            "use_login_profile": True, "max_agent_steps": 15, "perception": "auto"}
    msg = S._guest_card_message([card])
    assert msg == ("Got it - here's the search: " + INSTRUCTION
                   + ". I'll check Facebook Marketplace about every 5 minutes.")
    assert not S._BACKEND_TALK_RE.search(msg) and not S._CONFIG_DUMP_RE.search(msg)
    assert S._guest_card_message([{**card, "action": "update"}]).startswith("Sure - I'll change it to:")
    assert S._guest_card_message([]) == ""


def test_the_heads_up_is_remembered_between_replies(tmp_path, monkeypatch):
    """It rode on every reply - twice in two minutes under his request for a NEW search -
    because the 'already said it' check read a history that never contains it."""
    monkeypatch.setattr(S, "_nudge_state_path", lambda: tmp_path / "nudge_state.json")
    assert S._nudged_lately("222") is False
    S._note_nudge("222")
    assert S._nudged_lately("222") is True
    assert S._nudged_lately("333") is False               # per person
    assert S._nudged_lately("222", within_s=0) is False   # ...and it does come back later


# ── the watch itself: the right thing, in the right place ───────────────────────────────

def test_a_town_with_its_state_is_understood_anywhere_in_the_sentence():
    burlington = cl_geo.place_latlon_in_state("Burlington", "WA")
    assert cl_geo.city_state_latlon(ASKED) == burlington          # "Burlington Washington"
    assert cl_geo.city_state_latlon(INSTRUCTION) == burlington    # "Burlington, WA"
    assert cl_geo.zip_from_text(INSTRUCTION) == "98233"
    assert cl_geo.city_state_latlon("cars or trucks in good shape") is None   # 'or' is not Oregon
    assert cl_geo.city_state_latlon("a sewing machine, any brand") is None


def test_search_terms_name_the_thing_only():
    assert T.clean_term("burlington wa") == ""
    assert T.clean_term("burlington wa cars") == "cars"
    assert T.clean_term("vehicles <10000") == "vehicles"
    assert T.clean_term("cars under $10k") == "cars"
    assert T.clean_term("mount vernon wa trucks") == "trucks"
    assert T._is_junk_term("burlington wa") and not T._is_junk_term("cars")
    # A bare town-like word may be a brand - only a town WITH its state is a place.
    for brand in ("Catalina 27", "Aurora", "MacGregor 26", "western flyer bicycle"):
        assert T.clean_term(brand) == brand
    assert T._subject_from_instruction(INSTRUCTION) == "vehicles"
    assert T._subject_from_instruction("MacGregor sailboats near Anacortes") == "MacGregor sailboats"


def test_a_watch_saved_with_a_place_as_its_query_heals_at_sweep_time(monkeypatch):
    """His saved watch typed 'burlington wa' into Facebook's search box on SEATTLE's
    Marketplace. Without touching the saved watch, the sweep now searches what he asked for."""
    monkeypatch.setattr(T, "get_term_expansion",
                        lambda intent, db_path=None: ["burlington wa", "burlington wa cars"])
    req = navigate.build_search_request(SAVED_URL, INSTRUCTION)
    assert req.terms == "cars"                 # the cached terms, cleaned
    assert req.zip == "98233" and req.radius == 50
    assert req.price_max == 10000 and req.site == "facebook"

    monkeypatch.setattr(T, "get_term_expansion", lambda intent, db_path=None: [])
    assert navigate.build_search_request(SAVED_URL, INSTRUCTION).terms == "vehicles"

    # A healthy query is left exactly as it was.
    ok = navigate.build_search_request(
        "https://www.facebook.com/marketplace/search?query=macgregor+sailboat", "MacGregor boats")
    assert ok.terms == "macgregor sailboat"


# ── yes means it starts hunting ─────────────────────────────────────────────────────────

def test_a_confirmed_new_watch_is_started(monkeypatch):
    from web_watcher.telegram_bot import TelegramBridge
    bot = TelegramBridge("token", "111", "http://127.0.0.1:1", allowed_chat_ids=["222"])
    posts = []

    class _R:
        def __init__(self, code, body):
            self.status_code, self._body = code, body

        def json(self):
            return self._body

    def post(url, json=None, timeout=None):
        posts.append((url, json))
        return _R(200, {"ok": True}) if url.endswith("/action") else _R(201, {"ok": True})
    monkeypatch.setattr("web_watcher.telegram_bot.httpx.post", post)
    monkeypatch.setattr("web_watcher.telegram_bot.httpx.get",
                        lambda url, timeout=None: _R(200, [{"name": "Burlington Vehicles",
                                                            "mode": "continuous",
                                                            "continuous_running": False}]))
    out = bot._apply_pending([{"action": "create", "name": "Burlington Vehicles",
                               "urls": ["https://x"], "owner": "222"}], "222")
    assert posts[1] == ("http://127.0.0.1:1/api/watches/Burlington%20Vehicles/action",
                        {"action": "start"})
    assert "hunting now" in out and "say" not in out.lower()      # no "say start the ... watch"


# ── "limit alerts to vehicles listed within 60 minutes" ─────────────────────────────────

def test_the_age_limit_is_read_from_the_watchs_own_words():
    from web_watcher import freshness as F
    assert F.max_age_minutes("Find vehicles priced under $10,000 within 50 miles of Burlington, "
                             "WA, listed within the last 60 minutes, sorted newest first") == 60
    assert F.max_age_minutes("posted in the past 2 hours") == 120
    assert F.max_age_minutes("no older than 3 days") == 3 * 1440
    assert F.max_age_minutes("new listings from today") == 1440
    # A distance or a price is not an age, and most watches set no limit at all.
    assert F.max_age_minutes("vehicles under $10,000 within 50 miles of Burlington, WA") is None
    assert F.max_age_minutes("MacGregor sailboats near Anacortes") is None


def test_a_listings_age_is_read_from_the_page_or_its_date():
    from datetime import datetime, timedelta, timezone
    from web_watcher import freshness as F
    now = datetime(2026, 12, 6, 18, 0, tzinfo=timezone.utc)
    fb = "2006 Subaru Forester\nListed 7 weeks ago in Burlington, WASend seller a message"
    assert F.listing_age_minutes(details=fb, now=now) == 7 * 10080
    assert F.listing_age_minutes(details="Listed an hour ago in Mount Vernon, WA", now=now) == 60
    # The card BADGE is not a time (an ad wearing it said "Listed 5 hours ago" on its page).
    assert F.listing_age_minutes(title="Just listed $7,500 2012 Honda Civic", now=now) is None
    assert F.listing_age_minutes(title="Just listed $7,500 2012 Honda Civic", now=now,
                                 trust_badge=True) == 0
    assert F.listing_age_minutes(details="Listed just now in Burlington, WA", now=now) == 0
    assert F.listing_age_minutes(posted_at=(now - timedelta(minutes=45)).isoformat(), now=now) == 45
    assert F.listing_age_minutes(details="Runs great, clean title.", now=now) is None   # unknown
    # Read three hours ago as "20 minutes old": it is 200 minutes old now.
    read = (now - timedelta(hours=3)).isoformat()
    assert F.listing_age_minutes(details="Listed 20 minutes ago", now=now, read_at=read) == 200
    assert F.describe(7 * 10080) == "7 weeks" and F.describe(49) == "49 minutes"


def test_a_listing_older_than_the_limit_is_never_alerted(monkeypatch, tmp_path):
    """The two cars he was sent: 'Both of those were posted a month ago.'"""
    from types import SimpleNamespace as NS
    import web_watcher.scheduler as sch
    watch = NS(name="Burlington Vehicles Under $10k", id="w1", continuous_max_alerts=8,
               instruction="Find vehicles under $10,000, listed within the last 60 minutes",
               judgment_prompt="", notify=NS(telegram=True, email=False),
               owner="222", shared_with=[], urls=["https://x"])
    old = sch.Listing(key="fb:1", url="https://x/1", title="$3,500 2006 Subaru forester", price="$3,500")
    old.details = "Listed 7 weeks ago in Burlington, WA"
    new = sch.Listing(key="fb:2", url="https://x/2", title="$4,200 2009 Honda Fit", price="$4,200")
    new.details = "Listed 12 minutes ago in Burlington, WA"
    unknown = sch.Listing(key="fb:3", url="https://x/3", title="$6,000 2010 Mazda3", price="$6,000")
    unknown.details = "Clean title, runs great."
    sent, retired = [], []
    monkeypatch.setattr(sch, "send_notifications",
                        lambda payload, *a, **k: sent.append(payload.result.link))
    monkeypatch.setattr(sch, "save_seen_listing", lambda *a, **k: None)
    monkeypatch.setattr(sch, "_boundary_vet", lambda *a: None)
    monkeypatch.setattr(sch.time, "sleep", lambda s: None)
    monkeypatch.setattr("web_watcher.storage.mark_alerted",
                        lambda wid, key, db_path=None: retired.append(key))
    n = sch._alert_new_listings(watch, NS(notifications=NS()), [old, new, unknown],
                                "2026-12-06T18:30:00", tmp_path)
    assert n == 1 and sent == ["https://x/2"]                   # unknown age is not RECENT
    assert "fb:1" in retired                                    # ...and it leaves the backlog

    watch.instruction = "Find vehicles under $10,000"           # no limit asked for: all three go
    sent.clear()
    assert sch._alert_new_listings(watch, NS(notifications=NS()), [old, new, unknown],
                                   "2026-12-06T18:30:00", tmp_path) == 3


def test_recency_words_are_not_search_keywords():
    assert T.clean_term("recently listed cars") == "cars"
    assert T.clean_term("new listings cars") == "cars"
    assert T.clean_term("new tires") == "new tires"            # 'new' alone is part of the item


# ── a priced Facebook watch keeps its location ──────────────────────────────────────────

def test_a_priced_facebook_watch_is_still_driven_so_its_location_is_set():
    """Facebook has no price control mapped, so every Facebook watch with a price cap was
    refused the human-first path - and the fallback never sets the location. 'Within 50 miles
    of Burlington' searched Seattle. The price cap is enforced on the results regardless."""
    req = navigate.build_search_request(SAVED_URL, INSTRUCTION)
    assert req.price_max == 10000 and req.zip == "98233"
    assert navigate.can_fully_drive(req, navigate.hints_for(SAVED_URL)) is True
    # A site with NO price control and no such exemption is still refused (nothing dropped).
    assert navigate.can_fully_drive(req, {"search_box": "input", "location": {"open": "x"}}) is False


def test_the_fallback_types_the_healed_keyword_too(monkeypatch):
    monkeypatch.setattr(T, "get_term_expansion", lambda intent, db_path=None: [])
    healed = navigate.heal_url_terms(
        "https://www.facebook.com/marketplace/search?query=recently+listed+cars&distance=50"
        "&location=Burlington&sort=date_listed", INSTRUCTION)
    assert "query=cars&" in healed and "distance=50" in healed and "sort=date_listed" in healed
    fine = "https://www.facebook.com/marketplace/search?query=macgregor+sailboat"
    assert navigate.heal_url_terms(fine, "MacGregor sailboats") == fine


# ── distance and age are measured, not guessed ──────────────────────────────────────────

def _burlington_watch():
    from types import SimpleNamespace as NS
    return NS(name="Burlington Vehicles Under $10k", id="w1", continuous_max_alerts=8,
              instruction=("Find vehicles priced under $10,000 within 50 miles of Burlington, WA, "
                           "listed within the last 60 minutes, sorted by date listed, newest first"),
              judgment_prompt="", notify=NS(telegram=True, email=False), owner="222",
              shared_with=[], urls=["https://www.facebook.com/marketplace/search?query=cars"])


def _car(key, title, details=""):
    import web_watcher.scheduler as sch
    l = sch.Listing(key=key, url=f"https://x/{key}", title=title, price="")
    l.details = details
    l.rating = 4
    return l


def test_distance_and_age_are_measured():
    import web_watcher.scheduler as sch
    w = _burlington_watch()
    near = sch._measured_facts(w, _car("a", "1994 Subaru sambar Anacortes, WA",
                                       "Listed 20 minutes ago in Anacortes, WA"))
    assert near["miles"] < 25 and not near["too_far"] and near["age"] == 20 and not near["too_old"]
    assert any("WITHIN the limit" in line for line in near["lines"])
    far = sch._measured_facts(w, _car("b", "2005 Mazda mazda6 s Sport Sedan 4D Seattle, WA",
                                      "Listed 3 hours ago in Seattle, WA"))
    assert far["too_far"] and far["too_old"]
    fresh = sch._measured_facts(w, _car("c", "Just listed $1,600 2007 Acura tl Marysville, WA"))
    assert fresh["age"] is None and not fresh["too_old"]      # a badge is not a time
    unknown = sch._measured_facts(w, _car("d", "2009 Kia sorento LX", "Clean title"))
    assert unknown["miles"] is None and unknown["age"] is None
    assert not unknown["too_far"] and not unknown["too_old"]      # unknown is never a rejection
    assert any("does not say when" in line for line in unknown["lines"])


def test_a_rejection_that_contradicts_a_measurement_is_overruled(monkeypatch, tmp_path):
    """The model called Anacortes 'over 50 miles from Burlington' (it is ~17) and refused a
    'Just listed' car because its listing time was 'not confirmed'."""
    import web_watcher.scheduler as sch
    from types import SimpleNamespace as NS
    said = {}
    monkeypatch.setattr("web_watcher.llm.chat_smart", lambda msgs, **k: said.update(
        prompt=msgs[1]["content"], system=msgs[0]["content"]) or {"text": said["answer"]})
    monkeypatch.setattr(sch, "record_observation", lambda *a, **k: None)
    monkeypatch.setattr("web_watcher.inspect.resolve_inspect_model", lambda cfg: "m")
    w = _burlington_watch()

    said["answer"] = '{"match": false, "deal_quality": 1, "scam_risk": "low", "reason": "vehicle located in Anacortes, WA (over 50 miles from Burlington, WA)"}'
    ok, line = sch._boundary_vet(w, _car("a", "1994 Subaru sambar Anacortes, WA",
                                         "Listed 20 minutes ago in Anacortes, WA"), NS(), tmp_path, "ts")
    assert ok is True and "distance and age limits" in line
    assert "DISTANCE (measured)" in said["prompt"] and "WITHIN the limit" in said["prompt"]
    assert "Never estimate how far a town is" in said["system"]

    said["answer"] = '{"match": false, "deal_quality": 3, "scam_risk": "low", "reason": "Listing time not confirmed within 60 min"}'
    assert sch._boundary_vet(w, _car("c", "Just listed $1,600 2007 Acura tl Marysville, WA"),
                             NS(), tmp_path, "ts")[0] is True

    # A real reason still stands, and so does a scam call.
    said["answer"] = '{"match": false, "deal_quality": 1, "scam_risk": "low", "reason": "Not a vehicle - a set of wheels"}'
    assert sch._boundary_vet(w, _car("e", "OEM wheels set of 4 Anacortes, WA"), NS(), tmp_path, "ts")[0] is False
    said["answer"] = '{"match": false, "deal_quality": 1, "scam_risk": "high", "reason": "listed far below market, wire payment"}'
    assert sch._boundary_vet(w, _car("f", "2015 Honda accord Everett, WA"), NS(), tmp_path, "ts")[0] is False


def test_too_far_never_reaches_the_phone_and_the_roundup_counts_what_was_sent(monkeypatch, tmp_path):
    import web_watcher.scheduler as sch
    from types import SimpleNamespace as NS
    w = _burlington_watch()
    w.continuous_max_alerts = 2
    # No age limit here: this test is about distance and the roundup count.
    w.instruction = "Find vehicles priced under $10,000 within 50 miles of Burlington, WA"
    cars = [_car("far", "2005 Mazda mazda6 s Seattle, WA"),               # 58 miles: never sent
            _car("no1", "2015 Honda accord Everett, WA"),                  # vet says no
            _car("ok1", "Just listed 1998 Acura rl Everett, WA"),
            _car("ok2", "Just listed 2009 Chevrolet malibu Oak Harbor, WA"),
            _car("x1", "Just listed 2010 Ford focus Mount Vernon, WA"),    # beyond the cap of 2
            _car("x2", "Just listed 2011 Kia soul Stanwood, WA")]
    sent, vetted = [], []
    monkeypatch.setattr(sch, "send_notifications",
                        lambda payload, *a, **k: sent.append(payload.result.summary))
    monkeypatch.setattr(sch, "save_seen_listing", lambda *a, **k: None)
    monkeypatch.setattr("web_watcher.storage.mark_alerted", lambda *a, **k: None)
    monkeypatch.setattr(sch.time, "sleep", lambda s: None)
    monkeypatch.setattr(sch, "_boundary_vet", lambda watch, l, cfg, db, ts: vetted.append(l.key) or (
        (False, "not a match") if l.key == "no1" else (True, "deal 3/5, scam risk low")))
    n = sch._alert_new_listings(w, NS(notifications=NS()), cars, "2026-12-06T20:00:00", tmp_path)
    assert n == 2
    assert "far" not in vetted                      # measured too far: no model call at all
    assert vetted == ["no1", "ok1", "ok2"]          # kept going past the rejection to fill the cap
    assert len(sent) == 3 and "+2 more new listings this sweep (showing the first 2)." in sent[-1]
