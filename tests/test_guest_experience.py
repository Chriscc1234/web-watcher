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
