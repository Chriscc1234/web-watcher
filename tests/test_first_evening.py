"""What a brand-new user hit on 2026-12-06, the first evening the model could read its whole
prompt, each pinned with the real text involved:

  * a reply reached his phone with the model's JSON envelope pasted into the prose
  * the proposal waiting on his "yes" lived only in memory; an update restart dropped it
  * the model told him to click "Connect Facebook" while Facebook was already connected
"""

from __future__ import annotations

import json

from web_watcher.dashboard import server as S
from web_watcher.telegram_bot import TelegramBridge

LEAKED = (
    "Sure, I'll set that up for you now.\n\n"
    "{\n"
    '  "message": "Setting up a continuous watch for vehicles priced under $10,000 within 50 '
    'miles of Burlington, Washington on Facebook Marketplace.",\n'
    '  "watch_suggestion": {\n'
    '    "action": "create",\n'
    '    "name": "Burlington Vehicles Under $10k",\n'
    '    "urls": ["https://www.facebook.com/marketplace/search?query=vehicles"],\n'
    '    "mode": "continuous",\n'
    '    "use_login_profile": true\n'
    "  },\n"
    '  "listing_query": null\n'
    "}"
)


def test_an_envelope_pasted_into_the_reply_never_reaches_the_reader():
    out = S._prose(LEAKED)
    assert "{" not in out and "watch_suggestion" not in out and '"action"' not in out
    assert out.startswith("Sure, I'll set that up for you now.")
    assert "vehicles priced under $10,000" in out          # the envelope's own sentence is kept

    fenced = "Here you go:\n```json\n" + json.dumps({"message": "Done.", "watch_actions": None}) + "\n```"
    assert S._prose(fenced) == "Here you go:\n\nDone."


def test_ordinary_text_with_braces_is_left_alone():
    for text in ("Use the {size} filter, e.g. {34W x 30L}.",
                 'The config is {"retries": 3} by default.',      # JSON, but not OUR envelope
                 "Plain reply with no braces at all."):
        assert S._prose(text) == text
    # A pure envelope still reduces to its message, as before.
    assert S._prose('{"message": "Hi there.", "watch_suggestion": null}') == "Hi there."


def _bridge(monkeypatch, path):
    monkeypatch.setattr(TelegramBridge, "_pending_path", lambda self: path)
    return TelegramBridge("token", "111", "http://127.0.0.1:1", allowed_chat_ids=["222"])


def test_a_proposal_waiting_on_a_yes_survives_a_restart(tmp_path, monkeypatch):
    path = tmp_path / "telegram_pending.json"
    card = [{"action": "create", "name": "Burlington Vehicles Under $10k"}]
    before = _bridge(monkeypatch, path)
    before._pending["222"] = card
    before._save_pending()

    after = _bridge(monkeypatch, path)                     # the app restarted for an update
    assert after._pending == {"222": card}

    after._pending.pop("222")                              # he said yes; it was applied
    after._save_pending()
    assert _bridge(monkeypatch, path)._pending == {}       # ...and is not offered twice


def test_a_stale_proposal_is_not_resurrected(tmp_path, monkeypatch):
    path = tmp_path / "telegram_pending.json"
    path.write_text(json.dumps({"saved_at": 1.0, "suggestions": {"222": [{"name": "old"}]},
                                "deletes": {"222": [{"action": "delete", "name": "x"}]}}),
                    encoding="utf-8")
    bot = _bridge(monkeypatch, path)
    assert bot._pending == {} and bot._pending_deletes == {}   # a day-old "yes?" is not live


def test_the_model_is_told_whether_facebook_is_connected(monkeypatch):
    from web_watcher import fb_safety
    from web_watcher.config import AppConfig, NotificationsConfig, TelegramConfig
    cfg = AppConfig(notifications=NotificationsConfig(
        telegram=TelegramConfig(chat_id="111", allowed_chat_ids=["222"])))
    monkeypatch.setattr(fb_safety, "is_halted", lambda data_dir=None: False)

    monkeypatch.setattr(fb_safety, "session_state", lambda profile_dir=None: {"connected": True})
    line = S._facebook_context(cfg, "222")
    assert "already connected" in line and "NEVER tell the user to connect" in line

    monkeypatch.setattr(fb_safety, "session_state", lambda profile_dir=None: {"connected": False})
    assert "Never tell this user to click anything" in S._facebook_context(cfg, "222")   # a buddy
    assert "Connect Facebook" in S._facebook_context(cfg, "111")                         # the owner

    monkeypatch.setattr(fb_safety, "session_state", lambda profile_dir=None: {"connected": None})
    assert S._facebook_context(cfg, "222") == ""           # unknown: say nothing, never guess

    monkeypatch.setattr(fb_safety, "is_halted", lambda data_dir=None: True)
    assert "PAUSED after a security check" in S._facebook_context(cfg, "222")


def test_a_pending_proposal_is_never_described_as_done():
    """With a create card still waiting on his yes, the reply said "I've set up the
    continuous watch for you." Nothing existed yet."""
    said = ("I've set up the continuous watch for you. Once it starts it will search for "
            "vehicles priced under $10,000 within 50 miles of Burlington, Washington.\n\n"
            "Would you like any further assistance with this?")
    assert S._CLAIMS_DONE_RE.search(said)
    fixed = S._unclaim_done(said)
    assert "I've set up" not in fixed
    assert fixed.startswith(S._PENDING_LEAD)
    assert "vehicles priced under $10,000" in fixed          # the description is kept
    assert "\n\nWould you like" in fixed                     # ...and so are the paragraphs
    for honest in ("Sure, I'll set that up for you now.",
                   "Here's the watch I'd create for you.",
                   "I can update it to sort by newest first."):
        assert not S._CLAIMS_DONE_RE.search(honest), honest
    assert S._unclaim_done("I've created the watch.") == S._PENDING_LEAD
