"""Older finds: ads the site first shows when they are already past a watch's age limit.

The admin's call (2026-12-08): ask the person once whether they want those too, remember the
answer, and if yes send them together every few hours, apart from the new ones. Never after a
restart or the night pause, when they are old because nobody was looking."""

from __future__ import annotations

from types import SimpleNamespace as NS

import pytest

import web_watcher.scheduler as sch
from web_watcher import older_finds as OF
from web_watcher import telegram_bot as TB

INSTRUCTION = ("Find vehicles priced under $10,000 within 50 miles of Burlington, WA, listed "
               "within the last 60 minutes, sorted by date listed, newest first")
T0 = 1_800_000_000.0


def _watch(**kw):
    base = dict(name="Burlington Vehicles Under $10k", id="w1", instruction=INSTRUCTION,
                judgment_prompt="", mode="continuous", owner="222", shared_with=[],
                urls=["https://www.facebook.com/marketplace/search?query=cars"],
                continuous_max_alerts=8, notify=NS(telegram=True, email=False),
                older_finds=None)
    base.update(kw)
    return NS(**base)


@pytest.fixture()
def env(monkeypatch, tmp_path):
    watch = _watch()
    sent = []
    monkeypatch.setattr("web_watcher.paths.data_dir", lambda: tmp_path)
    monkeypatch.setattr("web_watcher.config.load", lambda *a, **k: NS(watches=[watch]))
    monkeypatch.setattr(OF, "_send", lambda cfg, chat, text, buttons=None:
                        sent.append({"chat": chat, "text": text, "buttons": buttons}) or True)
    monkeypatch.setattr("web_watcher.notify.remember_brief", lambda name: "tok123")
    OF._RUN_STARTED.clear()
    OF._LAST_SWEEP.clear()
    return NS(watch=watch, sent=sent, cfg=NS(watches=[watch]))


def _steady(name, now):
    """A watch that has been checking every five minutes for 40 minutes."""
    for m in range(40, -1, -5):
        OF.note_sweep(name, now - m * 60)


def _keep(env, key, age, now, title="2006 Honda civic Bow, WA", price="$200"):
    return OF.consider(env.watch, key, f"https://www.facebook.com/marketplace/item/{key}/?ref=x",
                       title, price, age, 60, now=now)


def test_nothing_is_kept_right_after_a_restart_or_the_night_pause(env):
    OF.note_sweep(env.watch.name, T0)                         # first check after a restart
    assert not _keep(env, "1", 540, T0 + 60)
    OF.note_sweep(env.watch.name, T0 + 5 * 60)
    assert not _keep(env, "1", 540, T0 + 6 * 60)              # still catching up
    _steady(env.watch.name, T0 + 3600)
    assert _keep(env, "1", 540, T0 + 3600)                    # watching steadily: shown late
    # A six-hour night pause starts a new run.
    OF.note_sweep(env.watch.name, T0 + 3600 + 6 * 3600)
    assert not _keep(env, "2", 120, T0 + 3600 + 6 * 3600 + 60)


def test_only_over_the_limit_and_under_a_day(env):
    _steady(env.watch.name, T0)
    assert not _keep(env, "a", 45, T0)                        # within the limit: a normal alert
    assert not _keep(env, "b", 60 * 24 * 35, T0)              # five weeks: renewed, not late
    assert _keep(env, "c", 125, T0)
    assert _keep(env, "d", 17 * 60, T0)


def test_the_question_is_asked_once_with_buttons(env):
    _steady(env.watch.name, T0)
    _keep(env, "1", 125, T0, "2014 Jeep compass 4x4", "$4,999")
    _keep(env, "2", 540, T0, "2006 Honda civic Bow, WA", "$200")
    assert OF.deliver(env.watch, env.cfg, now=T0 + 60) == "asked"
    q = env.sent[-1]
    assert q["chat"] == "222"
    assert "Facebook just showed me 2 listings that match but were listed 2 to 9 hours ago" in q["text"]
    assert "older than your 60 minutes" in q["text"]
    assert [b["text"] for b in q["buttons"][0]] == ["Yes, send them", "No thanks"]
    assert [b["callback_data"] for b in q["buttons"][0]] == ["older:y:tok123", "older:n:tok123"]
    # Never asked again, however many more turn up.
    _keep(env, "3", 200, T0 + 120)
    assert OF.deliver(env.watch, env.cfg, now=T0 + 4 * 3600) == ""
    assert len(env.sent) == 1


def test_yes_sends_what_is_waiting_now_and_then_every_few_hours(env):
    _steady(env.watch.name, T0)
    _keep(env, "1", 125, T0, "2014 Jeep compass 4x4", "$4,999")
    OF.deliver(env.watch, env.cfg, now=T0)
    assert OF.open_question("222", now=T0 + 600) == env.watch.name
    assert OF.open_question("999", now=T0 + 600) == ""
    env.watch.older_finds = True
    assert OF.answer(env.watch.name, True, env.cfg, now=T0 + 600) == 1
    reply = env.sent[-1]["text"]
    assert reply.startswith("Here they are. From now on I'll send older finds")
    assert "- 2014 Jeep compass 4x4 - $4,999 - listed about 2 hours ago" in reply
    assert "https://www.facebook.com/marketplace/item/1/" in reply and "?ref" not in reply
    assert OF.open_question("222", now=T0 + 700) == ""
    # More turn up: held until three hours after the last roundup, then sent together.
    _steady(env.watch.name, T0 + 3600)
    _keep(env, "2", 540, T0 + 3600)
    assert OF.deliver(env.watch, env.cfg, now=T0 + 2 * 3600) == ""
    assert OF.deliver(env.watch, env.cfg, now=T0 + 600 + 3 * 3600) == "roundup"
    assert "Older finds - Facebook only just showed these, so they're past your 60 minutes" \
        in env.sent[-1]["text"]
    assert "2006 Honda civic" in env.sent[-1]["text"]
    assert OF.deliver(env.watch, env.cfg, now=T0 + 4 * 3600) == ""     # nothing left


def test_no_clears_them_and_nothing_more_is_kept(env):
    _steady(env.watch.name, T0)
    _keep(env, "1", 125, T0)
    OF.deliver(env.watch, env.cfg, now=T0)
    env.watch.older_finds = False
    assert OF.answer(env.watch.name, False, env.cfg, now=T0 + 60) == 0
    assert env.sent[-1]["text"] == "Got it - only ones from the last 60 minutes."
    assert not _keep(env, "2", 300, T0 + 120)
    assert OF.deliver(env.watch, env.cfg, now=T0 + 5 * 3600) == ""


def test_the_chat_can_turn_it_on_without_the_question(env):
    env.watch.older_finds = True                  # "send me the older ones too", in the chat
    _steady(env.watch.name, T0)
    _keep(env, "1", 125, T0)
    assert OF.deliver(env.watch, env.cfg, now=T0) == "roundup"


def test_a_typed_yes_or_no_is_recognised():
    for said in ("yes", "Yes please", "yes, send them", "send them", "please", "sure thing", "ok"):
        assert TB._is_affirmative(said) or TB._OLDER_YES_RE.match(said), said
    assert TB._is_negative("no thanks") or TB._is_negative("no")
    for other in ("yes but only trucks", "what is this", "send me a cheaper one"):
        assert not (TB._is_affirmative(other) or TB._OLDER_YES_RE.match(other)), other


def test_the_alert_step_hands_over_a_late_ad_and_still_sends_new_ones(env, monkeypatch):
    sent = []
    monkeypatch.setattr(sch, "send_notifications",
                        lambda payload, *a, **k: sent.append(payload.result.summary))
    monkeypatch.setattr(sch, "save_seen_listing", lambda *a, **k: None)
    monkeypatch.setattr("web_watcher.storage.mark_alerted", lambda *a, **k: None)
    monkeypatch.setattr(sch.time, "sleep", lambda s: None)
    monkeypatch.setattr(sch, "_boundary_vet", lambda *a: (True, "deal 3/5, scam risk low"))
    monkeypatch.setattr(sch, "_stopped_by_request", lambda w: False)
    import time as _t
    _steady(env.watch.name, _t.time())
    ads = []
    for key, title, details in (
            ("old", "2005 Lexus RX 330 Lynnwood, WA", "Listed 2 hours ago in Lynnwood, WA"),
            ("new", "2008 Ford focus Bellingham, WA", "Listed 12 minutes ago in Bellingham, WA"),
            ("far", "2005 BMW x5 Kent, WA", "Listed 3 hours ago in Kent, WA")):
        l = sch.Listing(key=key, url=f"https://www.facebook.com/marketplace/item/{key}/",
                        title=title, price="$6,998")
        l.details, l.rating = details, 4
        ads.append(l)
    n = sch._alert_new_listings(env.watch, NS(notifications=NS()), ads, "2026-12-08T21:00:00", None)
    assert n == 1 and "Ford focus" in sent[0]
    kept = [p["key"] for p in OF._state()[env.watch.name]["pending"]]
    assert kept == ["old"]                        # Kent is beyond the 50 miles: never kept


def test_the_watch_setting_exists_and_the_chat_can_set_it():
    from web_watcher.config import Watch
    from web_watcher.dashboard.server import _merge_watch_update
    w = Watch(name="x", urls=["https://www.facebook.com/marketplace/search?query=cars"],
              instruction="cars", mode="continuous")
    assert w.older_finds is None
    assert _merge_watch_update(w, {"older_finds": True}, "x").older_finds is True
