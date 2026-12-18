"""Staying alive: on 2026-12-12 a Facebook check froze partway through scrolling and the watch
sat silent for 29 hours while the app looked healthy, the chat review re-ran every five
minutes with nothing to review, and two "still on watch" check-ins reached a guest, one of them
after midnight."""

from __future__ import annotations

import time
from datetime import datetime, timezone
from types import SimpleNamespace as NS

import web_watcher.scheduler as sch
from web_watcher import review
from web_watcher import telegram_bot as TB


def test_a_frozen_check_gets_its_browser_closed(monkeypatch):
    killed = []
    monkeypatch.setattr(sch, "_kill_pids", lambda pids: killed.append(set(pids)) or len(pids))
    monkeypatch.setattr("web_watcher.issues.record_issue", lambda *a, **k: None)
    session = NS(_ww_pids={101, 102})
    with sch._SweepWatchdog(session, "w", None, limit_s=0.05, give_up_s=5) as wd:
        time.sleep(0.3)                       # the check hangs past its limit
    assert wd.fired and killed == [{101, 102}]


def test_a_normal_check_is_left_alone(monkeypatch):
    killed = []
    monkeypatch.setattr(sch, "_kill_pids", lambda pids: killed.append(pids) or 0)
    with sch._SweepWatchdog(NS(_ww_pids={1}), "w", None, limit_s=0.5) as wd:
        time.sleep(0.02)
    time.sleep(0.6)
    assert not wd.fired and killed == []


def test_waiting_for_the_graphics_card_does_not_count(monkeypatch):
    killed = []
    monkeypatch.setattr(sch, "_kill_pids", lambda pids: killed.append(pids) or 0)
    with sch._SweepWatchdog(NS(_ww_pids={1}), "w", None, limit_s=0.3) as wd:
        with sch._excused_wait():
            time.sleep(0.6)                   # another program holds the card
        time.sleep(0.05)                      # then the check itself is quick
    time.sleep(0.4)
    assert not wd.fired and killed == []
    with sch._excused_wait():                 # outside a check it does nothing
        pass


def test_still_stuck_after_closing_tells_the_admin(monkeypatch):
    told = []
    monkeypatch.setattr(sch, "_kill_pids", lambda pids: 0)
    monkeypatch.setattr("web_watcher.issues.record_issue", lambda *a, **k: None)
    monkeypatch.setattr("web_watcher.notify.send_plain_telegram",
                        lambda text, cfg, chat_id_override="": told.append(text) or True)
    cfg = NS(notifications=NS())
    with sch._SweepWatchdog(NS(_ww_pids={7}), "Burlington", cfg, limit_s=0.05, give_up_s=0.05):
        time.sleep(0.4)
    assert len(told) == 1 and "'Burlington' is stuck" in told[0] and "restart" in told[0]


def test_the_check_limit_is_well_above_a_normal_check():
    # Twelve ad reads at about 45 s each, plus the backlog reader, is under fifteen minutes.
    assert sch._SWEEP_LIMIT_S >= 20 * 60


def test_browser_process_lookups_never_raise():
    assert isinstance(sch._chrome_pids(), set)
    assert sch._kill_pids(set()) == 0
    assert sch._kill_pids({999999999}) == 0


def test_an_empty_review_is_stamped_so_it_is_not_rerun(tmp_path, monkeypatch):
    monkeypatch.setattr(review, "collect_turns", lambda since, data_dir=None: [])
    before = time.time()
    review.review_chats(cfg=NS(), data_dir=tmp_path)
    assert review.watermark(tmp_path)["last_run_at"] >= before
    # An explicit look-back ("review everything") does not move the schedule.
    review.set_watermark(0.0, tmp_path)
    p = tmp_path / review._REVIEW_FILENAME
    p.write_text('{"last_ts": 0.0, "last_run_at": 5.0}', encoding="utf-8")
    review.review_chats(cfg=NS(), since=0.0, data_dir=tmp_path)
    assert review.watermark(tmp_path)["last_run_at"] == 5.0


def _at(hour):
    return datetime(2026, 12, 15, hour, 10).timestamp()


def test_check_ins_only_in_the_day():
    assert not TB._checkin_hours_now(_at(0))
    assert not TB._checkin_hours_now(_at(7))
    assert TB._checkin_hours_now(_at(9))
    assert TB._checkin_hours_now(_at(19))
    assert not TB._checkin_hours_now(_at(20))


def test_no_still_on_watch_about_a_watch_that_is_not_checking():
    now = datetime(2026, 12, 12, 11, 57, tzinfo=timezone.utc).timestamp()
    stalled = {"mode": "continuous", "last_run": {"run_timestamp": "2026-12-12T08:23:53+00:00"}}
    fresh = {"mode": "continuous", "last_run": {"run_timestamp": "2026-12-12T11:40:00+00:00"}}
    assert not TB._watching_lately([stalled], now)
    assert TB._watching_lately([stalled, fresh], now)
    assert not TB._watching_lately([{"mode": "continuous"}], now)     # never ran
    assert TB._watching_lately([{"mode": "schedule"}], now)           # long intervals are normal
