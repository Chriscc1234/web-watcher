"""
SQLite run-history helpers.

The database is the only stateful store Web Watcher owns beyond config.yaml.
All config lives in config.yaml; all run records live here.

── KEY LOCATIONS ─────────────────────────────────────────────────────────────
  run_history table   ~L28   DDL for per-run records (RunRecord)
  seen_listings table ~L50   DDL for per-watch listing dedup (continuous mode)
  listings table      ~L67   GLOBAL listing-centric store (Phase 2), parsed attributes
  observations table  ~L90   Watch<->listing link: matched + judge reason (stable watch_id)
  init_db             ~L130  Creates all tables/indexes (idempotent migration point)
  upsert_listing      ~L240  Insert/update a listing (preserves richer prior data)
  record_observation  ~L290  Insert/update a watch's observation of a listing
  query_listings      ~L320  Filter the store by attributes/match (assistant + Results view)
  site_profiles table ~L135  DDL for learned-site profiles (listing-URL regex, search/sort)
  site_key            ~L530  Normalize a URL/host to a registrable site key (profile key)
  upsert/get/list/del site_profile ~L560  Learned-site CRUD
  _connect/_resolve   ~L420  Connection (check_same_thread=False) + path resolution
──────────────────────────────────────────────────────────────────────────────
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from web_watcher import paths

DB_PATH          = paths.db_path()
SCREENSHOTS_DIR  = paths.screenshots_dir()

_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS run_history (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    watch_name           TEXT    NOT NULL,
    run_timestamp        TEXT    NOT NULL,
    found                BOOLEAN NOT NULL,
    summary              TEXT,
    link                 TEXT,
    confidence           TEXT,
    perception_mode_used TEXT,
    error                TEXT,
    screenshot_path      TEXT
)
"""

_CREATE_INDEX = """
CREATE INDEX IF NOT EXISTS idx_watch_name ON run_history (watch_name, id DESC)
"""

# seen_listings — remembers individual listings already seen per watch so that
# continuous-mode watches alert ONLY on genuinely new items (not the same listings
# every sweep). listing_key is the stable id/url derived from each listing.
_CREATE_SEEN_TABLE = """
CREATE TABLE IF NOT EXISTS seen_listings (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    watch_name  TEXT NOT NULL,
    listing_key TEXT NOT NULL,
    first_seen  TEXT NOT NULL,
    summary     TEXT,
    link        TEXT,
    UNIQUE(watch_name, listing_key)
)
"""

_CREATE_SEEN_INDEX = """
CREATE INDEX IF NOT EXISTS idx_seen_listing ON seen_listings (watch_name, listing_key)
"""

# listings — the GLOBAL, listing-centric store (Phase 2). One row per real-world
# listing, keyed by its stable listing_key (e.g. "craigslist:7891234567") and DEDUPED
# ACROSS WATCHES. This persists OUTSIDE any watch: it survives watch rename/delete, and
# a listing surfaced by two watches is one row here. Parsed attributes (price/year/
# mileage/transmission/drivetrain) are stored as columns for filtering + sorting; the
# raw ad body is kept in `details`, and the full parsed dict in `attributes` (JSON).
_CREATE_LISTINGS_TABLE = """
CREATE TABLE IF NOT EXISTS listings (
    listing_key   TEXT PRIMARY KEY,
    source        TEXT,
    url           TEXT,
    title         TEXT,
    price_text    TEXT,
    price_value   INTEGER,
    year          INTEGER,
    mileage       INTEGER,
    transmission  TEXT,
    drivetrain    TEXT,
    details       TEXT,
    attributes    TEXT,
    fingerprint   TEXT,
    image         TEXT,
    posted_at     TEXT,
    first_seen    TEXT,
    last_seen     TEXT
)
"""

# Index the content fingerprint so repost/duplicate lookups are fast.
_CREATE_LISTINGS_FP_INDEX = """
CREATE INDEX IF NOT EXISTS idx_listings_fp ON listings (fingerprint)
"""

# observations — the watch <-> listing link (Phase 2). One row per (watch, listing):
# which watch surfaced the listing, when (first/last), whether it matched the watch's
# criteria, and the judge's reason. Keyed by STABLE watch_id so a rename doesn't orphan
# history; watch_name is denormalised for display. Survives watch deletion.
_CREATE_OBSERVATIONS_TABLE = """
CREATE TABLE IF NOT EXISTS observations (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    watch_id     TEXT NOT NULL,
    watch_name   TEXT,
    listing_key  TEXT NOT NULL,
    first_seen   TEXT,
    last_seen    TEXT,
    matched      INTEGER,
    rating       INTEGER,
    judge_reason TEXT,
    UNIQUE(watch_id, listing_key)
)
"""

_CREATE_OBSERVATIONS_INDEX = """
CREATE INDEX IF NOT EXISTS idx_obs_watch ON observations (watch_id, last_seen DESC)
"""

# term_expansions — the LEARNING synonym log. Maps a normalized shopping intent
# ("manual sports cars") to the set of effective search terms a savvy shopper would use
# ("miata", "corvette", "mustang gt", …). Generated once per concept by an LLM, then
# CACHED + reused (and grown) so the app gets better at "other ways to refer to a thing".
_CREATE_TERM_EXPANSIONS_TABLE = """
CREATE TABLE IF NOT EXISTS term_expansions (
    concept    TEXT PRIMARY KEY,
    terms      TEXT,
    updated_at TEXT
)
"""

# site_profiles — the LEARNED-SITE store. When you point Web Watcher at a NEW site it
# explores the layout once and records here how that site is shaped: how its listing
# URLs look (so dedup keys are stable), where its search box lives + which query param
# carries the term (so search-term swapping works), and any sort options (so sweeps can
# vary the feed). Keyed by a normalized site key (e.g. "craigslist.org", "offerup.com").
# This is what makes "point it at a site and it learns" possible — without a profile the
# extractor only knows the 3 built-in sites and falls back to fuzzy guessing elsewhere.
_CREATE_SITE_PROFILES_TABLE = """
CREATE TABLE IF NOT EXISTS site_profiles (
    domain              TEXT PRIMARY KEY,
    display_name        TEXT,
    key_prefix          TEXT,
    listing_url_regex   TEXT,
    card_selector       TEXT,
    search_url_template TEXT,
    search_param        TEXT,
    sort_param          TEXT,
    sort_values         TEXT,
    sample_listing_url  TEXT,
    notes               TEXT,
    learned_at          TEXT
)
"""

# Last-known state of a GOAL watch (e.g. a restock's availability), so the scheduler alerts
# on the FLIP (out-of-stock → in-stock) instead of every time it re-checks.
_CREATE_GOAL_STATE_TABLE = """
CREATE TABLE IF NOT EXISTS goal_state (
    watch_id   TEXT PRIMARY KEY,
    state      TEXT,
    updated_at TEXT
)
"""


# ---------------------------------------------------------------------------
# Record type
# ---------------------------------------------------------------------------

@dataclass
class RunRecord:
    watch_name:           str
    run_timestamp:        str          # ISO-8601
    found:                bool
    summary:              Optional[str] = None
    link:                 Optional[str] = None
    confidence:           Optional[str] = None
    perception_mode_used: Optional[str] = None
    error:                Optional[str] = None
    screenshot_path:      Optional[str] = None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def init_db(db_path: Path | None = None) -> None:
    """Create tables if they don't exist. Safe to call on every startup."""
    path = _resolve(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
    with _connect(path) as conn:
        conn.execute(_CREATE_TABLE)
        conn.execute(_CREATE_INDEX)
        conn.execute(_CREATE_SEEN_TABLE)
        conn.execute(_CREATE_SEEN_INDEX)
        conn.execute(_CREATE_LISTINGS_TABLE)
        conn.execute(_CREATE_OBSERVATIONS_TABLE)
        conn.execute(_CREATE_OBSERVATIONS_INDEX)
        conn.execute(_CREATE_TERM_EXPANSIONS_TABLE)
        conn.execute(_CREATE_SITE_PROFILES_TABLE)
        conn.execute(_CREATE_GOAL_STATE_TABLE)
        # Migration: add `fingerprint` to a pre-existing listings table that lacks it.
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(listings)").fetchall()]
        if "fingerprint" not in cols:
            conn.execute("ALTER TABLE listings ADD COLUMN fingerprint TEXT")
        if "image" not in cols:
            conn.execute("ALTER TABLE listings ADD COLUMN image TEXT")
        if "posted_at" not in cols:
            conn.execute("ALTER TABLE listings ADD COLUMN posted_at TEXT")
        conn.execute(_CREATE_LISTINGS_FP_INDEX)
        # Migration: add `rating` (1-5 graded match) to a pre-existing observations table.
        obs_cols = [r["name"] for r in conn.execute("PRAGMA table_info(observations)").fetchall()]
        if "rating" not in obs_cols:
            conn.execute("ALTER TABLE observations ADD COLUMN rating INTEGER")
        # Migration: `excluded` — a match the USER hand-removed. Sticky, so a re-judge on a later
        # sweep can't bring it back (see record_observation), and it never shows as matched again.
        if "excluded" not in obs_cols:
            conn.execute("ALTER TABLE observations ADD COLUMN excluded INTEGER DEFAULT 0")
        # Migration: `alerted` — was this match actually PUSHED to the person?
        # seen_listings could never answer that: a baseline marks its matches seen precisely
        # so they don't alert, so "seen" conflates "we told you" with "we deliberately didn't".
        # Fifteen real MacGregor matches sat in Results, permanently unpushable, because of it.
        if "alerted" not in obs_cols:
            conn.execute("ALTER TABLE observations ADD COLUMN alerted INTEGER DEFAULT 0")
        # Migration: add `understanding` (JSON: what KIND of site this is, what its search box
        # does, whether it's viable to watch) to a pre-existing site_profiles table.
        sp_cols = [r["name"] for r in conn.execute("PRAGMA table_info(site_profiles)").fetchall()]
        if "understanding" not in sp_cols:
            conn.execute("ALTER TABLE site_profiles ADD COLUMN understanding TEXT")
        # Migration: `control_map` — what the agent has LEARNED BY DOING on this site, shaped as
        # a tree: {page_kind: {control_label: {outcome, n, dead}}}. A site isn't a flat list of
        # buttons; the same label means different things on a search page and a listing page, so
        # the knowledge branches by page kind. Survives restarts, so sweep 151 starts knowing
        # what sweep 1 discovered instead of re-clicking the same dead controls forever.
        if "control_map" not in sp_cols:
            conn.execute("ALTER TABLE site_profiles ADD COLUMN control_map TEXT")
        # Migration: `archive_path` — the on-disk frozen MHTML copy of a matched listing, so the
        # page survives the original being deleted. See web_watcher/archive.py.
        l_cols = [r["name"] for r in conn.execute("PRAGMA table_info(listings)").fetchall()]
        if "archive_path" not in l_cols:
            conn.execute("ALTER TABLE listings ADD COLUMN archive_path TEXT")


def save_run(record: RunRecord, db_path: Path | None = None) -> int:
    """Insert a run record and return the new row id."""
    path = _resolve(db_path)
    with _connect(path) as conn:
        cur = conn.execute(
            """INSERT INTO run_history
               (watch_name, run_timestamp, found, summary, link, confidence,
                perception_mode_used, error, screenshot_path)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                record.watch_name, record.run_timestamp, int(record.found),
                record.summary, record.link, record.confidence,
                record.perception_mode_used, record.error, record.screenshot_path,
            ),
        )
        return cur.lastrowid


# ---------------------------------------------------------------------------
# Seen-listing dedup (continuous mode)
# ---------------------------------------------------------------------------

def save_seen_listing(
    watch_name:  str,
    listing_key: str,
    first_seen:  str,
    summary:     str | None = None,
    link:        str | None = None,
    db_path:     Path | None = None,
) -> bool:
    """
    Record a listing as seen for a watch. Returns True if it was newly inserted,
    False if it was already present (UNIQUE constraint → INSERT OR IGNORE no-op).
    """
    path = _resolve(db_path)
    with _connect(path) as conn:
        cur = conn.execute(
            """INSERT OR IGNORE INTO seen_listings
               (watch_name, listing_key, first_seen, summary, link)
               VALUES (?, ?, ?, ?, ?)""",
            (watch_name, listing_key, first_seen, summary, link),
        )
        return cur.rowcount > 0


def has_seen_listing(
    watch_name: str,
    listing_key: str,
    db_path: Path | None = None,
) -> bool:
    """Return True if this listing was already recorded for the watch."""
    path = _resolve(db_path)
    if not path.exists():
        return False
    with _connect(path) as conn:
        row = conn.execute(
            "SELECT 1 FROM seen_listings WHERE watch_name=? AND listing_key=? LIMIT 1",
            (watch_name, listing_key),
        ).fetchone()
    return row is not None


def get_seen_listings(
    watch_name: str,
    limit: int = 500,
    db_path: Path | None = None,
) -> list[dict]:
    """Return recorded listings for a watch, newest-first."""
    path = _resolve(db_path)
    if not path.exists():
        return []
    with _connect(path) as conn:
        rows = conn.execute(
            "SELECT * FROM seen_listings WHERE watch_name=? ORDER BY id DESC LIMIT ?",
            (watch_name, limit),
        ).fetchall()
    return [dict(r) for r in rows]


def count_seen_listings(watch_name: str, db_path: Path | None = None) -> int:
    """Return how many listings have been recorded for a watch."""
    path = _resolve(db_path)
    if not path.exists():
        return 0
    with _connect(path) as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM seen_listings WHERE watch_name=?",
            (watch_name,),
        ).fetchone()
    return int(row["n"]) if row else 0


# ---------------------------------------------------------------------------
# Listing-centric store (Phase 2): global listings + per-watch observations
# ---------------------------------------------------------------------------

def upsert_listing(
    listing_key: str,
    *,
    source:     str,
    url:        str,
    title:      str,
    price_text:  str = "",
    attributes:  dict | None = None,
    details:     str = "",
    fingerprint: str = "",
    image:       str = "",
    posted_at:   str = "",
    ts:          str,
    db_path:     Path | None = None,
) -> None:
    """
    Insert or update a listing in the global store. On re-sighting we keep first_seen,
    bump last_seen, and only overwrite a field with NEW non-empty info (so a cheap
    re-sighting without a deep-read never wipes previously-captured details/attributes).
    """
    attributes = attributes or {}
    path = _resolve(db_path)
    with _connect(path) as conn:
        conn.execute(
            """
            INSERT INTO listings
                (listing_key, source, url, title, price_text, price_value, year,
                 mileage, transmission, drivetrain, details, attributes, fingerprint,
                 image, posted_at, first_seen, last_seen)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(listing_key) DO UPDATE SET
                last_seen    = excluded.last_seen,
                title        = COALESCE(NULLIF(excluded.title,''), listings.title),
                price_text   = COALESCE(NULLIF(excluded.price_text,''), listings.price_text),
                price_value  = COALESCE(excluded.price_value, listings.price_value),
                year         = COALESCE(excluded.year, listings.year),
                mileage      = COALESCE(excluded.mileage, listings.mileage),
                transmission = COALESCE(NULLIF(excluded.transmission,''), listings.transmission),
                drivetrain   = COALESCE(NULLIF(excluded.drivetrain,''), listings.drivetrain),
                details      = CASE WHEN length(excluded.details) > length(COALESCE(listings.details,''))
                                    THEN excluded.details ELSE listings.details END,
                attributes   = COALESCE(NULLIF(excluded.attributes,''), listings.attributes),
                fingerprint  = COALESCE(NULLIF(excluded.fingerprint,''), listings.fingerprint),
                image        = COALESCE(NULLIF(excluded.image,''), listings.image),
                posted_at    = COALESCE(NULLIF(excluded.posted_at,''), listings.posted_at)
            """,
            (
                listing_key, source, url, title, price_text,
                attributes.get("price_value"), attributes.get("year"),
                attributes.get("mileage"), attributes.get("transmission"),
                attributes.get("drivetrain"), details,
                json.dumps(attributes) if attributes else "", fingerprint, image,
                posted_at, ts, ts,
            ),
        )


def find_duplicate(
    watch_id:    str,
    fingerprint: str,
    source:      str,
    exclude_key: str | None = None,
    db_path:     Path | None = None,
) -> dict | None:
    """
    Find the CANONICAL (earliest-seen) listing this watch already observed that is the
    same item as an incoming one — same content fingerprint AND same source. Returns
    {listing_key, matched} or None.

    Conservatism is deliberate: we require a same-source fingerprint match, so we never
    merge listings across different sites (two sellers posting the same common truck on
    different sites are kept SEPARATE). Better to show a possible dup than to hide a real
    listing. Empty fingerprint/source → None.
    """
    if not fingerprint or not source:
        return None
    path = _resolve(db_path)
    if not path.exists():
        return None
    with _connect(path) as conn:
        row = conn.execute(
            """SELECT l.listing_key, o.matched
               FROM observations o JOIN listings l ON l.listing_key = o.listing_key
               WHERE o.watch_id = ? AND l.fingerprint = ? AND l.source = ? AND l.listing_key != ?
               ORDER BY l.first_seen ASC LIMIT 1""",
            (watch_id, fingerprint, source, exclude_key or ""),
        ).fetchone()
    return dict(row) if row else None


def record_observation(
    watch_id:     str,
    watch_name:   str,
    listing_key:  str,
    ts:           str,
    matched:      bool,
    judge_reason: str | None = None,
    rating:       int | None = None,
    db_path:      Path | None = None,
) -> None:
    """
    Record (or refresh) that a watch surfaced a listing: first/last seen, the match
    verdict, the 1-5 rating, and the judge's reason. Keyed by stable watch_id so renames
    don't orphan it.
    """
    path = _resolve(db_path)
    with _connect(path) as conn:
        conn.execute(
            """
            INSERT INTO observations
                (watch_id, watch_name, listing_key, first_seen, last_seen, matched, rating, judge_reason)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(watch_id, listing_key) DO UPDATE SET
                last_seen    = excluded.last_seen,
                watch_name   = excluded.watch_name,
                -- A user-excluded listing STAYS unmatched no matter what a re-judge says.
                matched      = CASE WHEN observations.excluded = 1 THEN 0 ELSE excluded.matched END,
                rating       = COALESCE(excluded.rating, observations.rating),
                judge_reason = COALESCE(excluded.judge_reason, observations.judge_reason)
            """,
            (watch_id, watch_name, listing_key, ts, ts, int(matched), rating, judge_reason),
        )


def alerted_count(watch_id: str, db_path: Path | None = None) -> int:
    """How many matches this watch has actually PUSHED to its owner — the number the
    scarcity scout's thin-trigger cares about (recorded matches nobody heard don't count
    as being heard)."""
    try:
        with _connect(_resolve(db_path)) as conn:
            r = conn.execute("SELECT COUNT(*) AS n FROM observations "
                             "WHERE watch_id=? AND COALESCE(alerted,0)=1",
                             (watch_id,)).fetchone()
            return int(r["n"] if r else 0)
    except Exception:
        return 0


def mark_alerted(watch_id: str, listing_key: str, db_path: Path | None = None) -> None:
    """Record that this match was actually PUSHED to the person. Distinct from 'seen' — a
    baseline marks its matches seen so they don't fire a wall of alerts, which is exactly how
    a match ends up recorded, deep-read, and never shown to anybody."""
    if not watch_id or not listing_key:
        return
    try:
        with _connect(_resolve(db_path)) as conn:
            conn.execute("UPDATE observations SET alerted=1 WHERE watch_id=? AND listing_key=?",
                         (watch_id, listing_key))
    except Exception as exc:
        log.debug("could not mark %s alerted: %s", listing_key, exc)


def unalerted_matches(watch_id: str, min_rating: int = 4, limit: int = 50,
                      db_path: Path | None = None) -> list[dict]:
    """Matches this watch found and never pushed — best-rated first, then oldest.

    Only rows with a body already read (details non-empty): an unread match has nothing to
    say in an alert card beyond its title, and the deep-read backlog is about to reach it."""
    try:
        with _connect(_resolve(db_path)) as conn:
            rows = conn.execute(
                """
                SELECT o.listing_key, o.rating, o.judge_reason, l.url, l.title, l.price_text,
                       l.image, l.details, o.first_seen
                  FROM observations o JOIN listings l ON l.listing_key = o.listing_key
                 WHERE o.watch_id = ? AND o.matched = 1
                   AND COALESCE(o.excluded, 0) = 0 AND COALESCE(o.alerted, 0) = 0
                   AND COALESCE(o.rating, 0) >= ?
                   AND TRIM(COALESCE(l.details, '')) <> ''
                 ORDER BY o.rating DESC, o.first_seen ASC
                 LIMIT ?
                """,
                (watch_id, int(min_rating), int(limit)),
            ).fetchall()
        return [dict(r) for r in rows]
    except Exception as exc:
        log.debug("unalerted_matches failed for %s: %s", watch_id, exc)
        return []


def set_listing_archive(listing_key: str, path: str, db_path: Path | None = None) -> None:
    """Record the on-disk frozen MHTML copy for a listing. Best-effort; never raises."""
    if not listing_key or not path:
        return
    try:
        with _connect(_resolve(db_path)) as conn:
            conn.execute("UPDATE listings SET archive_path = ? WHERE listing_key = ?",
                         (str(path), listing_key))
    except Exception as exc:
        log.debug("set_listing_archive failed for %s: %s", listing_key, exc)


def exclude_listing(url: str, db_path: Path | None = None) -> int:
    """Hand-remove a bad match: mark every observation of this listing (by its URL → listing_key)
    as excluded and unmatched, so it drops out of the matches now and a later re-judge can't bring
    it back. Returns how many observation rows were updated (0 if the URL isn't known)."""
    u = (url or "").strip()
    if not u:
        return 0
    with _connect(_resolve(db_path)) as conn:
        row = conn.execute(
            "SELECT listing_key FROM listings WHERE url = ? ORDER BY last_seen DESC LIMIT 1",
            (u,)).fetchone()
        if not row:
            return 0
        key = row["listing_key"] if isinstance(row, sqlite3.Row) else row[0]
        cur = conn.execute(
            "UPDATE observations SET excluded = 1, matched = 0 WHERE listing_key = ?", (key,))
        return cur.rowcount or 0


def rejected_examples(watch_id: str, limit: int = 6, db_path: Path | None = None) -> list[str]:
    """Titles the USER hand-rejected on this watch — the judge's counter-examples.

    The feedback loop used to stop at antikeywords: "not a match" removed the listing and could
    learn ONE word, but the judge itself never found out. So it would rate the next near-identical
    listing exactly the same way and the user would reject it again. Showing the judge a handful
    of things this person has already said no to costs a few tokens and teaches the shape of the
    rejection, not just a keyword. Newest first, deduped, best-effort."""
    if not watch_id:
        return []
    path = _resolve(db_path)
    if not path.exists():
        return []
    try:
        with _connect(path) as conn:
            rows = conn.execute(
                "SELECT DISTINCT l.title FROM observations o "
                "JOIN listings l ON l.listing_key = o.listing_key "
                "WHERE o.watch_id = ? AND o.excluded = 1 AND l.title IS NOT NULL AND l.title != '' "
                "ORDER BY o.last_seen DESC LIMIT ?",
                (str(watch_id), int(max(1, limit)))).fetchall()
    except sqlite3.Error:
        return []
    out, seen = [], set()
    for r in rows:
        t = " ".join(str((r["title"] if isinstance(r, sqlite3.Row) else r[0]) or "").split())[:90]
        k = t.lower()
        if t and k not in seen:
            seen.add(k)
            out.append(t)
    return out


def get_listing_by_url(url: str, db_path: Path | None = None) -> dict | None:
    """Everything we already KNOW about one listing, by its URL.

    We store the title, price, source site, thumbnail and posted date the moment a watch finds a
    listing — so re-opening the page to learn them again is wasted work, and it's worse than
    wasted when the page has since been taken down. This is what lets the vetter reason about a
    price that only ever appeared in the title, and what lets a 404 still be reported usefully.
    Returns None if we've never seen it."""
    if not (url or "").strip():
        return None
    try:
        with _connect(_resolve(db_path)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM listings WHERE url = ? ORDER BY last_seen DESC LIMIT 1",
                (url.strip(),)).fetchone()
            return dict(row) if row else None
    except Exception as exc:
        log.debug("get_listing_by_url failed for %s: %s", url, exc)
        return None


def query_listings(
    watch_id:     str | None = None,
    matched:      bool | None = None,
    transmission: str | None = None,
    drivetrain:   str | None = None,
    min_year:     int | None = None,
    max_price:    int | None = None,
    max_mileage:  int | None = None,
    text:         str | None = None,
    limit:        int = 200,
    db_path:      Path | None = None,
) -> list[dict]:
    """
    Query the listing store. `text` is a general, item-agnostic search over the title +
    ad body (so it works for ANY kind of thing, not just vehicles). The vehicle-specific
    attribute filters (transmission/drivetrain/year/mileage) remain available for when
    they apply. Each row carries `watches` (which watch(es) surfaced it) and `dup_count`.
    When watch_id is given, joins observations (filter by matched, order by last seen).
    """
    path = _resolve(db_path)
    if not path.exists():
        return []
    where: list[str] = []
    args:  list = []
    if transmission: where.append("l.transmission = ?"); args.append(transmission)
    if drivetrain:   where.append("l.drivetrain = ?");   args.append(drivetrain)
    if min_year is not None:    where.append("l.year >= ?");        args.append(min_year)
    if max_price is not None:   where.append("l.price_value <= ?"); args.append(max_price)
    if max_mileage is not None: where.append("l.mileage <= ?");     args.append(max_mileage)
    if text:
        where.append("(l.title LIKE ? OR l.details LIKE ?)")
        args.append(f"%{text}%"); args.append(f"%{text}%")

    # dup_count: how many listings share this content fingerprint+source (note dups, don't
    # hide). watches: which watch(es) surfaced this listing — so the UI can delineate.
    dupc = ("(SELECT COUNT(*) FROM listings d WHERE d.fingerprint = l.fingerprint "
            "AND d.source = l.source AND COALESCE(l.fingerprint,'') <> '')")
    whoq = ("(SELECT GROUP_CONCAT(DISTINCT o2.watch_name) FROM observations o2 "
            "WHERE o2.listing_key = l.listing_key)")
    # best_url: for a re-posted item (many listings share one fingerprint), link to the
    # MOST RECENTLY SEEN repost, not the canonical (earliest-seen) one — that original post
    # is usually already deleted by the time the seller has reposted it, so its link would
    # 404 / redirect ("links to a different page"). Falls back to this row's own url.
    fresh = ("(SELECT d.url FROM listings d WHERE d.fingerprint = l.fingerprint "
             "AND d.source = l.source AND COALESCE(l.fingerprint,'') <> '' "
             "ORDER BY d.last_seen DESC, d.first_seen DESC LIMIT 1)")
    with _connect(path) as conn:
        if watch_id:
            sql = (f"SELECT l.*, o.matched, o.rating, o.judge_reason, o.last_seen AS observed_at, "
                   f"{dupc} AS dup_count, {whoq} AS watches, {fresh} AS best_url "
                   "FROM observations o JOIN listings l ON l.listing_key = o.listing_key "
                   "WHERE o.watch_id = ?")
            args2 = [watch_id]
            if matched is not None:
                sql += " AND o.matched = ?"; args2.append(int(matched))
            if where:
                sql += " AND " + " AND ".join(where); args2 += args
            sql += " ORDER BY o.last_seen DESC LIMIT ?"; args2.append(limit)
            rows = conn.execute(sql, args2).fetchall()
        else:
            sql = f"SELECT l.*, {dupc} AS dup_count, {whoq} AS watches, {fresh} AS best_url FROM listings l"
            conds = list(where)
            # "Matches only" across ALL watches: keep a listing only if SOME watch judged it a
            # match. Without this, the all-watches Results view showed every listing the crawler
            # ever bumped into (including judge-rejected junk), not the actual finds.
            if matched:
                conds.append("EXISTS (SELECT 1 FROM observations o "
                             "WHERE o.listing_key = l.listing_key AND o.matched = 1)")
            if conds:
                sql += " WHERE " + " AND ".join(conds)
            sql += " ORDER BY l.last_seen DESC LIMIT ?"; args.append(limit)
            rows = conn.execute(sql, args).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        bu = d.pop("best_url", None)
        if bu:                     # point the link at the freshest live repost
            d["url"] = bu
        out.append(d)
    return out


def _norm_concept(intent: str) -> str:
    """Normalize an intent phrase to a stable cache key ('Manual Sports Cars!' → 'manual sports cars')."""
    import re as _re
    return " ".join(_re.sub(r"[^a-z0-9 ]+", " ", (intent or "").lower()).split())


def get_term_expansion(intent: str, db_path: Path | None = None) -> list[str]:
    """Return cached search terms for an intent, or [] if none learned yet."""
    path = _resolve(db_path)
    if not path.exists():
        return []
    key = _norm_concept(intent)
    if not key:
        return []
    try:
        with _connect(path) as conn:
            row = conn.execute("SELECT terms FROM term_expansions WHERE concept=?", (key,)).fetchone()
        return list(json.loads(row["terms"])) if row else []
    except Exception:
        return []   # table not created yet (pre-migration DB) or bad JSON


def save_term_expansion(intent: str, terms: list[str], db_path: Path | None = None,
                        replace: bool = False) -> None:
    """Learn/grow the search terms for an intent. By default UNIONs with anything already
    cached (learning grows over time). Pass replace=True to OVERWRITE the cache with exactly
    `terms` — used when the user explicitly refreshes/sets terms and wants the old set gone."""
    path = _resolve(db_path)
    key = _norm_concept(intent)
    if not key or not terms:
        return
    prior: list[str] = [] if replace else list(get_term_expansion(intent, db_path))
    merged: list[str] = []
    seen = set()
    for t in prior + list(terms):
        t = (t or "").strip()
        k = t.lower()
        if t and k not in seen:
            seen.add(k); merged.append(t)
    try:
        with _connect(path) as conn:
            conn.execute(
                """INSERT INTO term_expansions (concept, terms, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(concept) DO UPDATE SET terms=excluded.terms, updated_at=excluded.updated_at""",
                (key, json.dumps(merged), ""),
            )
    except Exception:
        pass   # table not created yet (pre-migration DB)


# ---------------------------------------------------------------------------
# Site profiles (learned-site store)
# ---------------------------------------------------------------------------

# Second-level "public suffix"-ish labels that aren't the registrable name on their own
# (so seattle.craigslist.org → craigslist.org, www.gumtree.com.au → gumtree.com.au).
_MULTI_TLD_SLD = frozenset((
    "co", "com", "org", "net", "gov", "edu", "ac", "go",
))

# Columns persisted for a site profile, in a stable order for INSERT/SELECT mapping.
_SITE_PROFILE_COLS = (
    "domain", "display_name", "key_prefix", "listing_url_regex", "card_selector",
    "search_url_template", "search_param", "sort_param", "sort_values",
    "sample_listing_url", "notes", "learned_at",
)


def site_key(url_or_host: str) -> str:
    """
    Normalize a URL or host to a stable registrable site key used as the profile key.

      https://seattle.craigslist.org/search/cta  -> craigslist.org
      www.offerup.com                              -> offerup.com
      foo.gumtree.com.au                           -> gumtree.com.au

    Returns "" when nothing host-like can be extracted.
    """
    s = (url_or_host or "").strip().lower()
    if not s:
        return ""
    if "://" in s:
        from urllib.parse import urlparse
        s = urlparse(s).netloc or ""
    s = s.split("/")[0].split("@")[-1].split(":")[0]   # strip path/creds/port
    if s.startswith("www."):
        s = s[4:]
    labels = [p for p in s.split(".") if p]
    if len(labels) <= 2:
        return ".".join(labels)
    # If the second-to-last label is a country/registry SLD (co.uk, com.au), keep 3 labels.
    if labels[-2] in _MULTI_TLD_SLD and len(labels[-1]) <= 3:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def upsert_site_profile(profile: dict, db_path: Path | None = None) -> None:
    """Insert or replace a learned site profile. `profile['domain']` is normalized via
    site_key; sort_values may be a list (stored as JSON) or a string."""
    domain = site_key(profile.get("domain") or profile.get("url") or "")
    if not domain:
        return
    sort_values = profile.get("sort_values")
    if isinstance(sort_values, (list, tuple)):
        sort_values = json.dumps(list(sort_values))
    row = {
        "domain":              domain,
        "display_name":        profile.get("display_name") or domain,
        "key_prefix":          profile.get("key_prefix") or domain.split(".")[0],
        "listing_url_regex":   profile.get("listing_url_regex") or "",
        "card_selector":       profile.get("card_selector") or "",
        "search_url_template": profile.get("search_url_template") or "",
        "search_param":        profile.get("search_param") or "",
        "sort_param":          profile.get("sort_param") or "",
        "sort_values":         sort_values or "",
        "sample_listing_url":  profile.get("sample_listing_url") or "",
        "notes":               profile.get("notes") or "",
        "learned_at":          profile.get("learned_at") or "",
    }
    path = _resolve(db_path)
    placeholders = ", ".join("?" for _ in _SITE_PROFILE_COLS)
    # UPSERT (not INSERT OR REPLACE) so re-learning a site's mechanics does NOT wipe the
    # separately-maintained `understanding` column (what kind of site it is).
    updates = ", ".join(f"{c}=excluded.{c}" for c in _SITE_PROFILE_COLS if c != "domain")
    with _connect(path) as conn:
        conn.execute(
            f"INSERT INTO site_profiles ({', '.join(_SITE_PROFILE_COLS)}) "
            f"VALUES ({placeholders}) "
            f"ON CONFLICT(domain) DO UPDATE SET {updates}",
            tuple(row[c] for c in _SITE_PROFILE_COLS),
        )


def save_site_understanding(url_or_host: str, understanding: dict,
                            db_path: Path | None = None) -> None:
    """Persist the semantic understanding of a site (site_kind, search-box purpose, whether
    it's viable to watch) as JSON on its profile row — creating a stub row if none exists.
    Kept separate from the mechanical profile so each can be refreshed without the other."""
    domain = site_key(url_or_host)
    if not domain:
        return
    path = _resolve(db_path)
    with _connect(path) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO site_profiles (domain, display_name, key_prefix) "
            "VALUES (?, ?, ?)", (domain, domain, domain.split(".")[0]))
        conn.execute("UPDATE site_profiles SET understanding=? WHERE domain=?",
                     (json.dumps(understanding), domain))


def get_control_map(url_or_host: str, db_path: Path | None = None) -> dict:
    """What the agent has learned by DOING on this site: {page_kind: {label: {...}}}.

    A tree rather than a flat list, because a site's controls only mean anything relative to the
    kind of page they're on — 'reply' on a listing page and 'reply' in a search feed are not the
    same control. Empty dict when nothing has been learned yet."""
    domain = site_key(url_or_host)
    if not domain:
        return {}
    path = _resolve(db_path)
    if not path.exists():
        return {}
    try:
        with _connect(path) as conn:
            row = conn.execute(
                "SELECT control_map FROM site_profiles WHERE domain=?", (domain,)).fetchone()
    except sqlite3.Error:
        return {}
    if not row or not row["control_map"]:
        return {}
    try:
        got = json.loads(row["control_map"])
        return got if isinstance(got, dict) else {}
    except (ValueError, TypeError):
        return {}


def merge_control_map(url_or_host: str, learned: dict, db_path: Path | None = None) -> dict:
    """Fold this sweep's observations into the site's stored control tree and save it.

    Merge rules, per (page_kind, label):
      • attempt counts add up — that's how "we have tried this 9 times across 5 sweeps" emerges;
      • a REAL effect always beats 'nothing changed' — one useful outcome outweighs any number of
        no-ops, so a control is never written off because it happened to no-op once;
      • a control is 'dead' only while every observation of it has been a no-op.
    Returns the merged tree. Best-effort: never raises into a sweep."""
    domain = site_key(url_or_host)
    if not domain or not isinstance(learned, dict):
        return {}
    try:
        tree = get_control_map(domain, db_path)
        for kind, controls in learned.items():
            if not isinstance(controls, dict):
                continue
            branch = tree.setdefault(str(kind), {})
            for label, info in controls.items():
                if not isinstance(info, dict):
                    continue
                prev = branch.get(str(label)) or {}
                n = int(prev.get("n") or 0) + int(info.get("n") or 1)
                prev_out, new_out = prev.get("outcome") or "", info.get("outcome") or ""
                # Prefer whichever outcome actually says something happened.
                if prev.get("dead", True) is False:
                    outcome, dead = prev_out, False
                elif info.get("dead", True) is False:
                    outcome, dead = new_out, False
                else:
                    outcome, dead = (new_out or prev_out), True
                branch[str(label)] = {"outcome": outcome[:160], "n": n, "dead": bool(dead)}
        path = _resolve(db_path)
        with _connect(path) as conn:
            conn.execute(
                "INSERT OR IGNORE INTO site_profiles (domain, display_name, key_prefix) "
                "VALUES (?, ?, ?)", (domain, domain, domain.split(".")[0]))
            conn.execute("UPDATE site_profiles SET control_map=? WHERE domain=?",
                         (json.dumps(tree), domain))
        return tree
    except Exception:
        return {}


def get_goal_state(watch_id: str, db_path: Path | None = None) -> dict | None:
    """The last recorded state of a goal watch (e.g. {available: false}), or None."""
    if not watch_id:
        return None
    path = _resolve(db_path)
    if not path.exists():
        return None
    try:
        with _connect(path) as conn:
            row = conn.execute("SELECT state FROM goal_state WHERE watch_id=?",
                               (watch_id,)).fetchone()
    except Exception:
        return None
    if not row or not row["state"]:
        return None
    try:
        return json.loads(row["state"])
    except Exception:
        return None


def save_goal_state(watch_id: str, state: dict, ts: str, db_path: Path | None = None) -> None:
    """Persist the current state of a goal watch so the next check can detect a change."""
    if not watch_id:
        return
    path = _resolve(db_path)
    with _connect(path) as conn:
        conn.execute(
            "INSERT INTO goal_state (watch_id, state, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(watch_id) DO UPDATE SET state=excluded.state, updated_at=excluded.updated_at",
            (watch_id, json.dumps(state), ts))


def get_site_understanding(url_or_host: str, db_path: Path | None = None) -> dict | None:
    """The stored understanding for a URL/host, or None if not yet comprehended."""
    domain = site_key(url_or_host)
    if not domain:
        return None
    path = _resolve(db_path)
    if not path.exists():
        return None
    try:
        with _connect(path) as conn:
            row = conn.execute(
                "SELECT understanding FROM site_profiles WHERE domain=?", (domain,)
            ).fetchone()
    except Exception:
        return None
    if not row or not row["understanding"]:
        return None
    try:
        return json.loads(row["understanding"])
    except Exception:
        return None


def get_site_profile(url_or_host: str, db_path: Path | None = None) -> dict | None:
    """Return the learned profile for a URL/host (matched by registrable site key), or None.
    sort_values is decoded back into a list."""
    domain = site_key(url_or_host)
    if not domain:
        return None
    path = _resolve(db_path)
    if not path.exists():
        return None
    try:
        with _connect(path) as conn:
            row = conn.execute(
                "SELECT * FROM site_profiles WHERE domain=?", (domain,)
            ).fetchone()
    except Exception:
        return None   # table not created yet (pre-migration DB)
    return _row_to_profile(row) if row else None


def list_site_profiles(db_path: Path | None = None) -> list[dict]:
    """Return all learned site profiles (newest learned first)."""
    path = _resolve(db_path)
    if not path.exists():
        return []
    try:
        with _connect(path) as conn:
            rows = conn.execute(
                "SELECT * FROM site_profiles ORDER BY learned_at DESC, domain ASC"
            ).fetchall()
    except Exception:
        return []
    return [_row_to_profile(r) for r in rows]


def delete_site_profile(url_or_host: str, db_path: Path | None = None) -> bool:
    """Delete a learned profile. Returns True if a row was removed."""
    domain = site_key(url_or_host)
    if not domain:
        return False
    path = _resolve(db_path)
    if not path.exists():
        return False
    with _connect(path) as conn:
        cur = conn.execute("DELETE FROM site_profiles WHERE domain=?", (domain,))
    return cur.rowcount > 0


def _row_to_profile(row) -> dict:
    d = dict(row)
    raw = d.get("sort_values") or ""
    try:
        d["sort_values"] = json.loads(raw) if raw else []
    except Exception:
        d["sort_values"] = []
    return d


def count_matches(watch_id: str, db_path: Path | None = None) -> int:
    """How many listings this watch has observed that MATCHED its criteria — a quick
    health/review signal for the assistant ("found N so far")."""
    path = _resolve(db_path)
    if not path.exists():
        return 0
    with _connect(path) as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM observations WHERE watch_id=? AND matched=1",
            (watch_id,),
        ).fetchone()
    return int(row["n"]) if row else 0


def count_observations(watch_id: str, db_path: Path | None = None) -> int:
    """Total listings this watch has observed (matched or not) — paired with
    count_matches this gives the oversight agent its data-quality signal: a watch
    with many observations but zero matches is searching the wrong terms."""
    path = _resolve(db_path)
    if not path.exists():
        return 0
    with _connect(path) as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM observations WHERE watch_id=?",
            (watch_id,),
        ).fetchone()
    return int(row["n"]) if row else 0


def watch_stats(watch_id: str, watch_name: str, db_path: Path | None = None) -> dict:
    """A compact at-a-glance health summary for one watch, for the Watches list:
    how many listings it has seen, how many MATCHED, when it last found a match, and how
    many separate runs it has done. One query per metric, all bounded — cheap enough to
    call for every watch on the list. Keyed by stable watch_id (survives renames)."""
    path = _resolve(db_path)
    out = {"observations": 0, "matches": 0, "last_match_at": None, "runs": 0}
    if not path.exists():
        return out
    with _connect(path) as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS obs, "
            "SUM(CASE WHEN matched=1 THEN 1 ELSE 0 END) AS m, "
            "MAX(CASE WHEN matched=1 THEN last_seen END) AS last_match "
            "FROM observations WHERE watch_id=?",
            (watch_id,),
        ).fetchone()
        if row:
            out["observations"] = int(row["obs"] or 0)
            out["matches"] = int(row["m"] or 0)
            out["last_match_at"] = row["last_match"]
        r2 = conn.execute(
            "SELECT COUNT(*) AS n FROM run_history WHERE watch_name=?", (watch_name,),
        ).fetchone()
        out["runs"] = int(r2["n"]) if r2 else 0
    return out


def clear_watch_results(watch_id: str | None = None, watch_name: str | None = None,
                        db_path: Path | None = None) -> dict:
    """Wipe one watch's Results: its observations (the watch↔listing links shown in Results)
    and its seen-listing dedup memory, so the next sweep rediscovers and RE-JUDGES everything
    with current logic. Listings no longer referenced by ANY watch are pruned too. The watch
    config itself is untouched. Returns counts of what was removed.

    Matches on watch_id (stable, preferred) OR watch_name — a rename shouldn't strand rows."""
    path = _resolve(db_path)
    out = {"observations": 0, "seen": 0, "listings": 0}
    if not path.exists() or not (watch_id or watch_name):
        return out
    with _connect(path) as conn:
        conds, args = [], []
        if watch_id:   conds.append("watch_id = ?");   args.append(watch_id)
        if watch_name: conds.append("watch_name = ?"); args.append(watch_name)
        where = " OR ".join(conds)
        out["observations"] = conn.execute(
            f"DELETE FROM observations WHERE {where}", args).rowcount
        if watch_name:
            out["seen"] = conn.execute(
                "DELETE FROM seen_listings WHERE watch_name = ?", (watch_name,)).rowcount
        # Prune listings now orphaned (surfaced by no remaining observation).
        out["listings"] = conn.execute(
            "DELETE FROM listings WHERE listing_key NOT IN "
            "(SELECT listing_key FROM observations)").rowcount
        conn.commit()
    return out


def clear_all_results(db_path: Path | None = None) -> dict:
    """Wipe ALL Results across every watch — a clean slate. Removes all observations,
    seen-listing dedup memory, and listings. Watch configs are untouched."""
    path = _resolve(db_path)
    out = {"observations": 0, "seen": 0, "listings": 0}
    if not path.exists():
        return out
    with _connect(path) as conn:
        out["observations"] = conn.execute("DELETE FROM observations").rowcount
        out["seen"]         = conn.execute("DELETE FROM seen_listings").rowcount
        out["listings"]     = conn.execute("DELETE FROM listings").rowcount
        conn.commit()
    return out


def get_history(
    watch_name: str | None = None,
    limit: int = 50,
    db_path: Path | None = None,
) -> list[dict]:
    """Return run records newest-first, optionally filtered by watch name."""
    path = _resolve(db_path)
    if not path.exists():
        return []
    with _connect(path) as conn:
        if watch_name:
            rows = conn.execute(
                "SELECT * FROM run_history WHERE watch_name=? ORDER BY id DESC LIMIT ?",
                (watch_name, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM run_history ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
    return [dict(r) for r in rows]


def get_run_by_id(run_id: int, db_path: Path | None = None) -> dict | None:
    """Return a single run record by primary key, or None."""
    path = _resolve(db_path)
    if not path.exists():
        return None
    with _connect(path) as conn:
        row = conn.execute(
            "SELECT * FROM run_history WHERE id=?", (run_id,)
        ).fetchone()
    return dict(row) if row else None


def get_last_run(watch_name: str, db_path: Path | None = None) -> dict | None:
    """Return the most recent run record for a watch, or None."""
    path = _resolve(db_path)
    if not path.exists():
        return None
    with _connect(path) as conn:
        row = conn.execute(
            "SELECT * FROM run_history WHERE watch_name=? ORDER BY id DESC LIMIT 1",
            (watch_name,),
        ).fetchone()
    return dict(row) if row else None


def rename_watch(old_name: str, new_name: str, watch_id: str | None = None,
                 db_path: Path | None = None) -> dict:
    """Carry a watch's whole recorded life over to its new name.

    Renaming was a landmine: run_history and seen_listings key on the NAME, so an editor
    rename would orphan every run record and — much worse — the dedup history: every listing
    the watch had ever seen would come back as "new" and re-alert in a flood. (This is exactly
    why the Facebook watch stayed misnamed "(logged out)" for weeks — renaming it safely
    required a developer.) observations/goal_state key on the stable watch_id, but watches
    created before ids existed used the name THERE too, so when `watch_id` is empty those
    rows are migrated by name as well. Returns per-table row counts for the log."""
    counts = {}
    conn = _connect(_resolve(db_path))
    try:
        with conn:
            for table, col in (("run_history", "watch_name"),
                               ("seen_listings", "watch_name"),
                               ("observations", "watch_name")):
                cur = conn.execute(f"UPDATE {table} SET {col}=? WHERE {col}=?",
                                   (new_name, old_name))
                counts[table] = cur.rowcount
            if not watch_id:      # pre-id watch: the "stable" id columns hold the old name
                counts["observations_id"] = conn.execute(
                    "UPDATE observations SET watch_id=? WHERE watch_id=?",
                    (new_name, old_name)).rowcount
                counts["goal_state"] = conn.execute(
                    "UPDATE goal_state SET watch_id=? WHERE watch_id=?",
                    (new_name, old_name)).rowcount
    finally:
        conn.close()
    return counts


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------

def _resolve(db_path: Path | None) -> Path:
    return Path(db_path) if db_path else DB_PATH


def _connect(path: Path) -> sqlite3.Connection:
    # timeout + busy_timeout: wait for a lock instead of erroring immediately, and WAL
    # mode lets the dashboard/assistant READ while a continuous sweep WRITES (the data
    # layer now does many writes per sweep). Without this, concurrent access can raise
    # "database is locked".
    conn = sqlite3.connect(path, check_same_thread=False, timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
    except Exception:
        pass
    return conn
