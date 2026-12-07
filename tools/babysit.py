"""Babysit a running Web Watcher: one read-only health report for the last few hours.

    python tools/babysit.py [hours]        (default 4)

Reads the live app's own API (http://127.0.0.1:7878) and its log files. Changes nothing.
Prints a short report that ends with a FLAGS section: empty means nothing needs a person.

What counts as "going weird" (each becomes a flag):
  the app is down or the log has gone quiet while a watch is running; a watch that should be
  running is not; Facebook is halted or no longer connected; a burst of alerts; sweeps that
  keep finding nothing; the browsing agent stuck over and over; errors in the log; a reply
  to a guest containing raw JSON or backend talk; Ollama cutting prompts; cloud spend near
  its cap.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path

BASE = "http://127.0.0.1:7878"
LOG_DIR = Path(os.environ.get("LOCALAPPDATA", "")) / "WebWatcher" / "logs"
OLLAMA_LOG = Path(os.environ.get("LOCALAPPDATA", "")) / "Ollama" / "server.log"
LINE_RE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ \[(\w+)\] ([\w.]+): (.*)$")
BACKEND_RE = re.compile(r'"watch_suggestion"|"listing_query"|\bconnect (?:your )?facebook\b|'
                        r"\blogged[ -]in\b|\bcron\b|use_login_profile|\*\*[A-Za-z ]{2,30}:\*\*", re.I)


def api(path: str, timeout: float = 8.0):
    try:
        with urllib.request.urlopen(BASE + path, timeout=timeout) as r:
            return json.load(r)
    except Exception as exc:
        return {"_error": f"{type(exc).__name__}: {exc}"}


def log_lines(since: datetime):
    """(time, level, module, message) for every log line at or after `since`."""
    out = []
    if not LOG_DIR.exists():
        return out
    for f in sorted(LOG_DIR.glob("web_watcher_*.log"), key=lambda p: p.stat().st_mtime):
        if datetime.fromtimestamp(f.stat().st_mtime) < since:
            continue
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        for raw in text.splitlines():
            m = LINE_RE.match(raw)
            if not m:
                continue
            t = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
            if t >= since:
                out.append((t, m.group(2), m.group(3), m.group(4)))
    return out


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")   # alerts carry emoji
    except Exception:
        pass
    hours = float(sys.argv[1]) if len(sys.argv) > 1 else 4.0
    now = datetime.now()
    since = now - timedelta(hours=hours)
    flags: list[str] = []
    print(f"WEB WATCHER BABYSIT REPORT  {now:%Y-%m-%d %H:%M}  (last {hours:g} h)")

    health = api("/api/health")
    if health.get("_error") or not health.get("ok"):
        print(f"APP: NOT ANSWERING ({health.get('_error', health)})")
        flags.append("The app is not answering on 127.0.0.1:7878. Do NOT start it from a Claude "
                     "session (it would run against a fake copy of its data) - tell Chris.")
        watches = []
    else:
        print(f"APP: up, version {health.get('version')}")
        watches = api("/api/watches")
        if isinstance(watches, dict):
            flags.append(f"Could not read the watch list: {watches.get('_error')}")
            watches = []

    lines = log_lines(since)
    last_line = lines[-1][0] if lines else None

    # ---- per-watch activity --------------------------------------------------------------
    sweeps, harvested, alerts, typed, located = defaultdict(set), defaultdict(list), Counter(), {}, {}
    too_old = stuck = unstuck = walls = 0
    gpu_waits: list[int] = []
    chats, errors, cloud = [], Counter(), []
    current = None
    for t, level, module, msg in lines:
        m = re.search(r"Continuous agent sweep (\d+) for '(.+?)':", msg)
        if m:
            current = m.group(2)
            sweeps[current].add((t.strftime("%d %H"), m.group(1)))
            h = re.search(r"harvested (\d+) unique", msg)
            if h:
                harvested[current].append(int(h.group(1)))
        m = re.search(r"Telegram notification sent for '(.+?)'", msg)
        if m:
            alerts[m.group(1)] += 1
        m = re.search(r"Human search: typed '(.+?)'|Humanized search: typed '(.+?)'", msg)
        if m and current:
            typed[current] = m.group(1) or m.group(2)
        m = re.search(r"Human location: (.+)$", msg)
        if m and current:
            located[current] = m.group(1)[:60]
        too_old += "Not alerting" in msg or "older than its" in msg
        if "Sharing the graphics card" in msg and "starts now" in msg:
            m2 = re.search(r"waited (\d+) s", msg)
            gpu_waits.append(int(m2.group(1)) if m2 else 0)
        stuck += "Agent stuck" in msg
        unstuck += "Get-unstuck pass" in msg
        walls += bool(re.search(r"login wall|checkpoint|identity check|halt engaged", msg, re.I))
        m = re.search(r"Telegram message received from (\d+) \((.*?)\): (.*)$", msg)
        if m:
            chats.append((t, m.group(1), m.group(2), m.group(3)[:90]))
        if "escalated to claude" in msg:
            cloud.append(msg[-12:])
        if level in ("WARNING", "ERROR") and "Email not configured" not in msg:
            errors[f"[{level}] {module}: {msg[:110]}"] += 1

    print("\nWATCHES")
    for w in watches:
        name = w.get("name")
        running = bool(w.get("continuous_running"))
        state = ("running" + (" (checking now)" if w.get("sweeping_now") else "")) if running \
            else ("set up but STOPPED" if w.get("enabled") else "off")
        n_sweeps = len(sweeps.get(name, ()))
        hv = harvested.get(name, [])
        print(f"- {name}  [owner {w.get('owner') or 'unassigned'}]  {state}")
        print(f"    checks: {n_sweeps}   listings per check: {hv[-6:] or 'n/a'}   "
              f"alerts sent: {alerts.get(name, 0)}")
        print(f"    last search typed: {typed.get(name, 'n/a')!r}   location: {located.get(name, 'n/a')}")
        if w.get("enabled") and w.get("mode") == "continuous" and not running:
            flags.append(f"'{name}' is set up but not running. Check the log for who stopped it "
                         "before restarting anything.")
        if running and n_sweeps == 0 and hours >= 1:
            flags.append(f"'{name}' is running but made no checks in {hours:g} h.")
        if len(hv) >= 3 and all(x == 0 for x in hv[-3:]):
            flags.append(f"'{name}': the last 3 checks found 0 listings (blocked, logged out, or "
                         "a broken search?).")
        if alerts.get(name, 0) > 15:
            flags.append(f"'{name}' sent {alerts[name]} alerts in {hours:g} h - possible spam.")
    if not watches and not health.get("_error"):
        print("- (no watches)")

    print(f"\nAGE LIMIT: {too_old} listing(s) held back as too old")
    print(f"GRAPHICS CARD: waited for other programs {len(gpu_waits)}x"
          + (f" (longest {max(gpu_waits)} s, total {sum(gpu_waits)} s)" if gpu_waits else ""))
    print(f"BROWSING AGENT: stuck {stuck}x, recovery passes {unstuck}x, login/checkpoint mentions {walls}")
    if stuck > 6:
        flags.append(f"The browsing agent got stuck {stuck} times in {hours:g} h.")
    if walls:
        flags.append(f"{walls} log line(s) mention a login wall / checkpoint / halt - read them.")

    # ---- Facebook --------------------------------------------------------------------------
    halt = api("/api/facebook/halt")
    fb = api("/api/connect/facebook")
    sess = (fb.get("session") or {}) if isinstance(fb, dict) else {}
    print(f"FACEBOOK: connected={sess.get('connected')}  halted={halt.get('halted')}")
    if halt.get("halted"):
        flags.append("Facebook watching is HALTED after a security check. Never clear it or touch "
                     f"the account - tell Chris. State: {str(halt.get('state'))[:160]}")
    if sess.get("connected") is False:
        flags.append("Facebook is no longer connected (login cookies gone or expired). Only Chris "
                     "can reconnect it (Settings, Connect Facebook).")

    # ---- conversations ---------------------------------------------------------------------
    print(f"\nCHAT: {len(chats)} message(s) from people")
    for t, cid, who, text in chats[-8:]:
        print(f"    {t:%m-%d %H:%M} {who or cid}: {text}")
    people = {c[1] for c in chats} | {str(w.get("owner")) for w in watches if w.get("owner")}
    for cid in sorted(people):
        hist = api(f"/api/oversight/chat/history?owner={cid}")
        if not isinstance(hist, list):
            continue
        window = [m for m in hist if (m.get("ts") or 0) >= since.timestamp()]
        if window:
            n_alerts = sum(1 for m in window if m.get("alert"))
            print(f"  conversation with {cid} - {n_alerts} alert(s) sent to them in this window:")
            for m in window:
                who = ("ALERT" if m.get("alert") else "THEY SAID" if m.get("role") == "user"
                       else "SENT BY ADMIN" if m.get("admin") else "BOT SAID")
                text = str(m.get("content") or "").replace(chr(10), " / ")
                print(f"    {datetime.fromtimestamp(m.get('ts') or 0):%m-%d %H:%M} {who}: "
                      + text[:150 if m.get("alert") else 340])
        for m in hist[-12:]:
            if m.get("role") != "assistant" or m.get("alert") or m.get("admin"):
                continue
            if (m.get("ts") or 0) < since.timestamp():
                continue
            text = str(m.get("content") or "")
            if BACKEND_RE.search(text) or len(text) > 1500:
                flags.append(f"A reply to chat {cid} looks wrong (raw data, backend talk, or very "
                             f"long): {text[:140]!r}  NOTE: stored history is the model's RAW "
                             "text; the person may have been sent a cleaned version.")
                break

    # ---- errors, Ollama, spend ---------------------------------------------------------------
    print(f"\nLOG: {len(lines)} lines, last at {last_line:%m-%d %H:%M:%S}" if last_line
          else "\nLOG: no lines in this window")
    if errors:
        print("WARNINGS / ERRORS")
        for msg, n in errors.most_common(8):
            print(f"    {n}x {msg}")
        if sum(n for m, n in errors.items() if m.startswith("[ERROR]")):
            flags.append("There are ERROR lines in the log (listed above).")
        if sum(errors.values()) > 25:
            flags.append(f"{sum(errors.values())} warnings/errors in {hours:g} h.")
    if any(w.get("continuous_running") for w in watches) and last_line \
            and (now - last_line) > timedelta(minutes=45):
        flags.append(f"A watch is running but the log has been silent since {last_line:%H:%M} "
                     "(a hung browser or a frozen sweep?).")

    # Ollama logs every cut prompt, whoever sent it. The line carries no model name, so each
    # one is attributed to the model that was loaded most recently before it.
    ours = {"qwen2.5:14b", "qwen2.5vl:7b", "qwen3:14b", "qwen2.5:72b"}
    cut_ours, cut_others = 0, Counter()
    try:
        if OLLAMA_LOG.exists():
            with OLLAMA_LOG.open("rb") as fh:
                fh.seek(max(0, OLLAMA_LOG.stat().st_size - 6_000_000))
                tail = fh.read().decode("utf-8", errors="replace")
            model = "?"
            for ln in tail.splitlines():
                m = re.search(r"template selection.*model=registry\.ollama\.ai/library/([\w.:-]+)", ln)
                if m:
                    model = m.group(1)
                    continue
                if "truncating input prompt" not in ln:
                    continue
                m = re.search(r"time=(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)", ln)
                if m and datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S") >= since:
                    if model in ours:
                        cut_ours += 1
                    else:
                        cut_others[model] += 1
    except Exception:
        pass
    print(f"OLLAMA: {cut_ours} prompt(s) cut for Web Watcher's models"
          + (f"; {sum(cut_others.values())} for other projects' ({', '.join(cut_others)})"
             if cut_others else ""))
    if cut_ours:
        flags.append(f"Ollama cut {cut_ours} prompt(s) short for a model Web Watcher uses - it is "
                     "not reading its whole prompt (see llm.LOCAL_NUM_CTX / agent budget).")

    esc = api("/api/cloud/escalations")
    b = (esc.get("budget") or {}) if isinstance(esc, dict) else {}
    if b:
        print(f"CLOUD SPEND: today ${b.get('today', 0):.2f} of ${b.get('day_cap', 0):.2f}, "
              f"month ${b.get('spent', 0):.2f} of ${b.get('cap', 0):.2f}")
        if b.get("day_cap") and b.get("today", 0) >= 0.8 * b["day_cap"]:
            flags.append("Cloud spend is at 80% or more of today's cap.")

    print("\nFLAGS")
    if flags:
        for f in flags:
            print(f"  ! {f}")
    else:
        print("  (none - nothing needs a person)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
