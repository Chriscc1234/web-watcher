"""Older finds: matches a site shows only once they are already past a watch's age limit.

A watch asked for vehicles "listed within 60 minutes". On 2026-12-08 the newest-first page,
checked every five minutes, showed ads for the first time that were already 2, 9 and 17 hours
old: the site had not shown them any sooner. They were dropped as too old, so the person never
heard of them. The admin's call: ask the person once whether they want those too, remember the
answer, and if yes send them together every few hours, apart from the new ones.

  note_sweep        called as each sweep starts; tracks how long the watch has been watching
  consider          an over-the-limit match: keep it if the site really did show it late
  deliver           at sweep start: the one-time question, or a roundup when one is due
  answer            the person's yes / no (button or typed), saved on the watch
  open_question     the watch a chat's bare "yes" / "no" would answer, if any
  clock             a time as people say it ("2:16 PM"), for "first shown to me at ..."

Every find says when the Watcher first saw it, so a late one is plainly the site's doing. An
unanswered question gets ONE follow-up a day later, then is never raised again.

A find counts as "shown late" only while the watch has been checking without a break for half
an hour: after a restart or the night pause, old ads are old because nobody was looking, and
saying the site held them back would be untrue.

-- KEY LOCATIONS -------------------------------------------------------------------------
  _state / _save        older_finds.json in the data folder (pending finds, asked_at, last roundup)
  _answer_for           the watch's older_finds setting (config.yaml), or the saved answer
  _send                 every Telegram message this module sends goes through here
------------------------------------------------------------------------------------------
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time

log = logging.getLogger(__name__)

_LOCK = threading.Lock()
_RUN_STARTED: dict[str, float] = {}     # watch name -> when its current unbroken run began
_LAST_SWEEP: dict[str, float] = {}      # watch name -> when its last sweep began

_BREAK_S = 20 * 60          # a gap this long between sweeps starts a new run
_SETTLED_S = 30 * 60        # a run this old is past its catch-up: what is new now was shown late
_MAX_AGE_MIN = 24 * 60      # older than a day when first shown: a renewed ad, not a late one
_KEEP_S = 12 * 3600         # a pending find not sent in this long is dropped
_MAX_PENDING = 10
_ROUNDUP_EVERY_S = 3 * 3600
_QUESTION_OPEN_S = 6 * 3600  # a typed bare "yes" answers the question for this long
_FOLLOW_UP_AFTER_S = 20 * 3600   # one follow-up to an unanswered question, a day later
_ASK_HOURS = (9, 20)             # questions only between 9 AM and 8 PM local
_PREFIX = "older:"


# ---- state ---------------------------------------------------------------------------------

def _path():
    from web_watcher import paths
    return paths.data_dir() / "older_finds.json"


def _state() -> dict:
    try:
        p = _path()
        data = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        log.debug("older finds: could not read state: %s", exc)
        return {}


def _save(data: dict) -> None:
    try:
        p = _path()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
        tmp.replace(p)
    except Exception as exc:
        log.warning("older finds: could not save state: %s", exc)


def _answer_for(watch_name: str, entry: dict | None = None):
    """True / False once the person has answered, None before. The watch's own setting wins
    (the chat can change it); the saved answer covers a config written from a stale copy."""
    try:
        from web_watcher.config import load
        w = next((x for x in load().watches if x.name == watch_name), None)
        val = getattr(w, "older_finds", None) if w is not None else None
        if val is not None:
            return bool(val)
    except Exception:
        pass
    ans = (entry or {}).get("answer")
    return None if ans is None else bool(ans)


# ---- watching without a break ----------------------------------------------------------------

def note_sweep(watch_name: str, now: float | None = None) -> None:
    now = time.time() if now is None else now
    last = _LAST_SWEEP.get(watch_name)
    if last is None or now - last > _BREAK_S:
        _RUN_STARTED[watch_name] = now
    _LAST_SWEEP[watch_name] = now


def watching_steadily(watch_name: str, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    start = _RUN_STARTED.get(watch_name)
    return start is not None and now - start >= _SETTLED_S


# ---- collecting --------------------------------------------------------------------------------

def _short_url(url: str) -> str:
    m = re.search(r"(https?://(?:www\.)?facebook\.com/marketplace/item/\d+)", url or "")
    return (m.group(1) + "/") if m else (url or "")


def consider(watch, key: str, url: str, title: str, price: str, age_minutes: float,
             limit_minutes, now: float | None = None) -> bool:
    """An over-the-limit match. Kept for the person when the watch has been checking steadily
    (so the site, not a pause, is why it is late), it is under a day old, and they have not
    said no. Returns True when kept."""
    now = time.time() if now is None else now
    name = getattr(watch, "name", "") or ""
    if not name or not limit_minutes or age_minutes is None:
        return False
    if age_minutes <= limit_minutes or age_minutes > _MAX_AGE_MIN:
        return False
    if not watching_steadily(name, now):
        return False
    with _LOCK:
        data = _state()
        entry = data.setdefault(name, {})
        if _answer_for(name, entry) is False:
            return False
        entry["owner"] = str(getattr(watch, "owner", "") or entry.get("owner") or "")
        pend = [p for p in entry.get("pending", []) if p.get("key") != key]
        pend.append({"key": key, "url": _short_url(url), "title": (title or "")[:90],
                     "price": price or "", "age": round(float(age_minutes)), "seen": now})
        entry["pending"] = pend[-_MAX_PENDING:]
        _save(data)
    log.info("Older find kept for %r: %r, listed %d minutes ago, first shown just now",
             name, (title or "")[:60], round(age_minutes))
    return True


# ---- wording -----------------------------------------------------------------------------------

def _describe(minutes: float) -> str:
    from web_watcher.freshness import describe
    said = describe(minutes)
    return "an hour" if said == "1 hour" else said


def clock(ts: float) -> str:
    """2:16 PM - a local time as people say it (no leading zero, no seconds)."""
    from datetime import datetime
    d = datetime.fromtimestamp(float(ts))
    return f"{d.hour % 12 or 12}:{d.minute:02d} {'AM' if d.hour < 12 else 'PM'}"


def _age_now(p: dict, now: float) -> float:
    return float(p.get("age") or 0) + max(0.0, now - float(p.get("seen") or now)) / 60.0


def _span(items: list, now: float) -> str:
    ages = sorted(_age_now(p, now) for p in items)
    lo, hi = _describe(ages[0]), _describe(ages[-1])
    if lo == hi:
        return lo
    lo_n, hi_n = lo.split(" ", 1), hi.split(" ", 1)
    if lo_n[1].rstrip("s") == hi_n[1].rstrip("s") and lo_n[0].isdigit():
        return f"{lo_n[0]} to {hi}"
    return f"{lo} to {hi}"


def _limit_words(watch) -> str:
    try:
        from web_watcher.freshness import describe, max_age_minutes
        lim = max_age_minutes(f"{getattr(watch, 'instruction', '') or ''} "
                              f"{getattr(watch, 'judgment_prompt', '') or ''}")
        if not lim:
            return "time limit"
        return f"{lim} minutes" if lim <= 90 else describe(lim)   # "60 minutes", as people ask
    except Exception:
        return "time limit"


def _site(items: list) -> str:
    urls = " ".join(p.get("url") or "" for p in items).lower()
    for mark, nm in (("facebook.", "Facebook"), ("craigslist.", "Craigslist"),
                     ("offerup.", "OfferUp"), ("ebay.", "eBay")):
        if mark in urls:
            return nm
    return "the site"


def question_text(watch_name: str, items: list, limit_words: str, now: float) -> str:
    n = len(items)
    many = n != 1
    first = min(float(p.get("seen") or now) for p in items)
    shown = (f"{_site(items)} just showed me" if now - first < 10 * 60
             else f"Since {clock(first)} {_site(items)} has shown me")
    return (f"{watch_name}\n\n{shown} {n} listing{'s' if many else ''} "
            f"that match{'' if many else 'es'} but {'were' if many else 'was'} listed "
            f"{_span(items, now)} ago. That's older than your {limit_words}, because "
            f"{_site(items)} didn't show {'them' if many else 'it'} any sooner.\n\n"
            "Want ones like these too? I'd send them together every few hours, apart from "
            "the new ones.")


def follow_up_text(watch_name: str, items: list, now: float) -> str:
    """The one follow-up to an unanswered question: short, and the last time it is raised."""
    n = len(items)
    return (f"{watch_name}\n\nOne more on the older listings {_site(items)} shows late: "
            f"there {'are' if n != 1 else 'is'} {n} waiting now, listed {_span(items, now)} ago. "
            "Want them? I won't ask again.")


def roundup_text(watch_name: str, items: list, limit_words: str, now: float,
                 opener: str = "") -> str:
    site = _site(items)
    head = opener or (f"{watch_name}\n\nOlder finds - {site} didn't show these until they "
                      f"were past your {limit_words}:")
    lines = []
    for p in sorted(items, key=lambda x: _age_now(x, now)):
        bits = [p.get("title") or "Listing"]
        if p.get("price"):
            bits.append(p["price"])
        bits.append(f"listed about {_describe(_age_now(p, now))} ago")
        if p.get("seen"):
            bits.append(f"first shown to me at {clock(p['seen'])}")
        lines.append("- " + " - ".join(bits) + (f"\n{p['url']}" if p.get("url") else ""))
    return head + "\n\n" + "\n\n".join(lines)


# ---- sending -----------------------------------------------------------------------------------

def _send(cfg, chat_id: str, text: str, buttons: list | None = None) -> bool:
    import httpx
    from web_watcher.notify import TELEGRAM_API, TELEGRAM_TIMEOUT, _mirror_to_thread
    t = cfg.notifications.telegram
    chat_id = str(chat_id or "").strip() or str(t.chat_id or "")
    if not t.bot_token or not chat_id or not text.strip():
        return False
    body: dict = {"chat_id": chat_id, "text": text[:4000],
                  "link_preview_options": {"is_disabled": True}}
    if buttons:
        body["reply_markup"] = {"inline_keyboard": buttons}
    try:
        with httpx.Client(timeout=TELEGRAM_TIMEOUT) as client:
            r = client.post(f"{TELEGRAM_API}/bot{t.bot_token}/sendMessage", json=body)
            r.raise_for_status()
    except Exception as exc:
        log.warning("older finds: Telegram send failed: %s", exc)
        return False
    try:
        _mirror_to_thread(chat_id, text)
    except Exception:
        pass
    return True


def _fresh_pending(entry: dict, now: float) -> list:
    return [p for p in entry.get("pending", []) if now - float(p.get("seen") or 0) <= _KEEP_S]


def deliver(watch, cfg, now: float | None = None) -> str:
    """At the start of a sweep (never in quiet hours): ask the one-time question when there is
    something to ask about, or send the roundup when one is due. Returns what it did."""
    now = time.time() if now is None else now
    name = getattr(watch, "name", "") or ""
    with _LOCK:
        data = _state()
        entry = data.get(name)
        if not entry:
            return ""
        items = _fresh_pending(entry, now)
        if len(items) != len(entry.get("pending", [])):
            entry["pending"] = items
            _save(data)
        if not items:
            return ""
        owner = str(getattr(watch, "owner", "") or entry.get("owner") or "")
        ans = _answer_for(name, entry)
        if ans is False:
            entry["pending"] = []
            _save(data)
            return ""
        if ans is None:
            from datetime import datetime
            if not (_ASK_HOURS[0] <= datetime.fromtimestamp(now).hour < _ASK_HOURS[1]):
                return ""                       # no questions first thing or late at night
            asked = float(entry.get("asked_at") or 0)
            if asked and (entry.get("followed_up_at") or now - asked < _FOLLOW_UP_AFTER_S):
                return ""                       # asked, and followed up once: never again
            from web_watcher.notify import remember_brief
            tok = remember_brief(name)
            buttons = [[{"text": "Yes, send them", "callback_data": f"{_PREFIX}y:{tok}"},
                        {"text": "No thanks", "callback_data": f"{_PREFIX}n:{tok}"}]]
            text = (follow_up_text(name, items, now) if asked
                    else question_text(name, items, _limit_words(watch), now))
            if _send(cfg, owner, text, buttons):
                entry["followed_up_at" if asked else "asked_at"] = now
                entry["owner"] = owner
                _save(data)
                log.info("Older finds: %s the owner of %r whether they want them (%d waiting)",
                         "followed up with" if asked else "asked", name, len(items))
                return "followed_up" if asked else "asked"
            return ""
        if now - float(entry.get("last_roundup") or 0) < _ROUNDUP_EVERY_S:
            return ""
        if _send(cfg, owner, roundup_text(name, items, _limit_words(watch), now)):
            entry["pending"] = []
            entry["last_roundup"] = now
            _save(data)
            log.info("Older finds: sent a roundup of %d for %r", len(items), name)
            return "roundup"
        return ""


def answer(watch_name: str, yes: bool, cfg, now: float | None = None) -> int:
    """The person's answer. Yes sends what is waiting right away, with the reply; no clears it.
    The setting itself is saved on the watch by the caller. Returns how many were sent."""
    now = time.time() if now is None else now
    with _LOCK:
        data = _state()
        entry = data.setdefault(watch_name, {})
        entry["answer"] = bool(yes)
        entry["asked_at"] = entry.get("asked_at") or now
        owner = str(entry.get("owner") or "")
        items = _fresh_pending(entry, now) if yes else []
        entry["pending"] = []
        if items:
            entry["last_roundup"] = now
        _save(data)
    watch = None
    try:
        watch = next((w for w in cfg.watches if w.name == watch_name), None)
        owner = owner or str(getattr(watch, "owner", "") or "")
    except Exception:
        pass
    limit_words = _limit_words(watch) if watch is not None else "time limit"
    if not yes:
        _send(cfg, owner, f"Got it - only ones from the last {limit_words}.")
        return 0
    later = "From now on I'll send older finds like these together every few hours."
    if items:
        _send(cfg, owner, roundup_text(watch_name, items, limit_words, now,
                                       opener=f"Here they are. {later}"))
        return len(items)
    _send(cfg, owner, f"Got it. {later}")
    return 0


def open_question(chat_id: str, now: float | None = None) -> str:
    """The watch whose one-time question this chat was asked in the last few hours and has not
    answered, so a bare "yes" or "no" typed back can answer it. "" when there is none."""
    now = time.time() if now is None else now
    for name, entry in _state().items():
        if str(entry.get("owner") or "") != str(chat_id or ""):
            continue
        if entry.get("answer") is not None or not entry.get("asked_at"):
            continue
        last = max(float(entry["asked_at"]), float(entry.get("followed_up_at") or 0))
        if now - last <= _QUESTION_OPEN_S and _answer_for(name, entry) is None:
            return name
    return ""
