"""How old is a listing, and how old may it be?

A user asked his watch to "limit alerts to vehicles listed within 60 minutes" after it sent
him two month-old cars. The request was written into the watch's instruction and the judge's
question, and nothing more: no code compared a date. This module is that comparison.

  max_age_minutes       the limit a watch's own words ask for ("listed within the last 2 hours")
  listing_age_minutes   a listing's age, from an absolute date or the site's "Listed 7 weeks ago"
  describe              minutes -> "7 weeks" for a log line or a reason

The age of a listing that says nothing about when it was posted is None: unknown is never
treated as old, so a site without dates loses nothing.

-- KEY LOCATIONS -------------------------------------------------------------------------
  _LIMIT_RES            the phrasings understood as a limit
  _AGO_RE               "Listed 3 days ago" (Facebook shows nothing else)
------------------------------------------------------------------------------------------
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

_UNIT_MIN = {"minute": 1, "min": 1, "hour": 60, "hr": 60, "day": 1440, "week": 10080,
             "month": 43200, "year": 525600}
_UNIT = r"(minutes?|mins?|hours?|hrs?|days?|weeks?|months?)"
_COUNT = r"(\d{1,4}|an?|one|two|three|four|five|six|twelve|couple(?:\s+of)?)"
_WORD_N = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
           "twelve": 12, "couple": 2, "couple of": 2}

_LIMIT_RES = (
    # listed / posted / new ... within (the last) N units
    re.compile(r"\b(?:listed|posted|added|uploaded|published|created|new|newer|fresh)\b[^.;\n]{0,30}?"
               r"\b(?:with)?in\s+(?:the\s+)?(?:last|past|previous)?\s*" + _COUNT + r"?\s*" + _UNIT + r"\b",
               re.I),
    # no older than N units / not more than N units old
    re.compile(r"\b(?:no|not)\s+(?:older|more)\s+than\s+" + _COUNT + r"\s*" + _UNIT + r"\b", re.I),
    # less than N units old / newer than N units
    re.compile(r"\b(?:less|newer|younger)\s+than\s+" + _COUNT + r"\s*" + _UNIT + r"\b", re.I),
)
_TODAY_RE = re.compile(r"\b(?:listed|posted|added|new)\s+today\b|\bfrom\s+today\b|\btoday'?s\s+listings\b",
                       re.I)

# No \b in front: Facebook's page text runs the price straight into the word
# ("$4,500$5,500Listed 6 days ago in Bellingham, WA"), and "0L" is not a word boundary.
_AGO_RE = re.compile(
    r"(?<![A-Za-z])(?:listed|posted|updated)\s+(?:about\s+|over\s+|almost\s+|around\s+)?"
    r"(\d{1,4}|an?|one)\s+(minute|min|hour|hr|day|week|month|year)s?\s+ago\b", re.I)
_JUST_RE = re.compile(r"(?<![A-Za-z])(?:listed|posted)\s+(?:just\s+now|(?:a\s+)?moments?\s+ago|seconds\s+ago)\b"
                      r"|^\s*just\s+listed\b", re.I)


def _count(token: str | None) -> int:
    t = re.sub(r"\s+", " ", (token or "1").strip().lower())
    if t.isdigit():
        return int(t)
    return _WORD_N.get(t, 1)


def _unit_minutes(unit: str) -> int:
    u = unit.lower().rstrip("s")
    return _UNIT_MIN.get(u, _UNIT_MIN.get(u + "s", 0)) or 0


def max_age_minutes(text: str) -> int | None:
    """The oldest a listing may be, in minutes, if the watch's own words set a limit."""
    text = text or ""
    best = None
    for rx in _LIMIT_RES:
        for m in rx.finditer(text):
            mins = _count(m.group(1)) * _unit_minutes(m.group(2))
            if mins > 0:
                best = mins if best is None else min(best, mins)
    if best is None and _TODAY_RE.search(text):
        best = 1440
    return best


def listing_age_minutes(posted_at: str = "", details: str = "", title: str = "",
                        now: datetime | None = None, read_at: str = "",
                        trust_badge: bool = False) -> float | None:
    """Minutes since the listing was posted, or None when nothing says.

    posted_at is an absolute date (craigslist, eBay). Facebook gives only "Listed 7 weeks ago"
    in the page text, which is an age AS OF WHEN WE READ IT - pass read_at (ISO) for a listing
    read earlier, and the time since then is added on."""
    now = now or datetime.now(timezone.utc)
    if posted_at:
        try:
            dt = datetime.fromisoformat(str(posted_at).strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return max(0.0, (now - dt).total_seconds() / 60.0)
        except Exception:
            pass
    since_read = 0.0
    if read_at:
        try:
            rd = datetime.fromisoformat(str(read_at).strip().replace("Z", "+00:00"))
            if rd.tzinfo is None:
                rd = rd.replace(tzinfo=timezone.utc)
            since_read = max(0.0, (now - rd).total_seconds() / 60.0)
        except Exception:
            since_read = 0.0
    blob = f"{title or ''}\n{details or ''}"
    m = _AGO_RE.search(blob)
    if m:
        unit = _unit_minutes(m.group(2))
        # "1 hour ago" is what a site shows from the 60th minute to the 119th: MORE than an
        # hour. Counted as exactly 60 it passed a 60-minute limit (6 of one day's 51 alerts).
        return _count(m.group(1)) * unit + (1 if unit == 60 else 0) + since_read
    # "Listed just now" in the ad's own text is a time. A "Just listed" BADGE on the card is
    # not: Facebook keeps it up for hours (an ad wearing it said "Listed 5 hours ago" on its
    # own page). It counts only when the caller's limit is a day or more (trust_badge).
    if _JUST_RE.search(details or ""):
        return since_read
    if trust_badge and _JUST_RE.search(title or ""):
        return since_read
    return None


def describe(minutes: float) -> str:
    """Minutes as the largest whole unit: 49 -> '49 minutes', 70560 -> '7 weeks'."""
    m = max(0, int(round(minutes)))
    for name, size, floor in (("month", 43200, 86400), ("week", 10080, 10080),
                              ("day", 1440, 1440), ("hour", 60, 60)):
        if m >= floor:                      # "7 weeks", not "1 month"
            n = m // size
            return f"{n} {name}{'' if n == 1 else 's'}"
    return f"{m} minute{'' if m == 1 else 's'}"
