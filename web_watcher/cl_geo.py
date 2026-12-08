"""
Marketplace search-URL refinement — deterministic query hygiene + location correction.

The chat model builds search URLs from what the user SAID, and small local models
reliably make the same mistakes on EVERY site:

  1. They stuff everything into the query text: "vehicles owner 98221 under 10k" —
     a literal search that matches nothing. Each site wants those as its real PARAMS.
  2. They invent locations: "anacortes" became seattle.craigslist.org (wrong region —
     skagit serves Anacortes), and OfferUp got a fabricated "/WA-Anacortes/search"
     path that 403s (VERIFIED live — that's the "all over the place on OfferUp" bug).

All fixable without any model: a bundled US zip→lat/lon table + places gazetteer
(Census, public domain) plus craigslist's own area list resolve any location, and the
query text is parsed for prices/zips/"in <town>" phrases deterministically.

Per-site facts (established by live probing — do not guess new params):
  craigslist  postal= & search_distance= & max_price/min_price & purveyor; region is
              the SUBDOMAIN (bare craigslist.org 404s search paths).
  offerup     q, radius, price_min, price_max ONLY. Location CANNOT be set by URL —
              OfferUp geolocates the requester's IP (which is the user's real area, so
              that's exactly right). Any other path/param (e.g. /WA-Anacortes/search,
              priceMax=) is fabricated and 403s.
  ebay        _nkw (query), _stpos (zip) + _sadis (radius mi), _udlo/_udhi (price).
  facebook    /marketplace/<city>/search with query, minPrice/maxPrice.

`refine_search_url` dispatches by site; every refiner is idempotent and failure-
tolerant (any error returns the URL unchanged), so they run on every create/update AND
every sweep — stored bad URLs self-heal the next time they're used. Watch-level zip
propagation (a craigslist postal feeding eBay's _stpos) happens in the server's
_normalize_marketplace_urls, which sees the whole URL list.

── KEY LOCATIONS ─────────────────────────────────────────────────────────────
  zip_latlon / place_latlon / nearest_zip / nearest_region_host   geo lookups
  refine_search_url        dispatcher (craigslist/offerup/ebay/facebook)
  refine_craigslist_url    query → params + region-from-zip rewrite
  refine_offerup_url       canonicalize to /search, alias fake params, drop location
  refine_ebay_url          _stpos/_sadis/_udlo/_udhi from query text (+fallback zip)
  refine_facebook_url      minPrice/maxPrice from query text
  _extract_price / _extract_zip / _extract_purveyor / _extract_in_place   parsers
──────────────────────────────────────────────────────────────────────────────
"""

from __future__ import annotations

import csv
import gzip
import json
import logging
import math
import re
from functools import lru_cache
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

log = logging.getLogger(__name__)

_ASSETS = Path(__file__).parent / "assets"

# Only ever rewrite hosts under this suffix; never invent hosts for other sites.
_CL_SUFFIX = ".craigslist.org"


# ---------------------------------------------------------------------------
# Geo data (lazy-loaded once per process)
# ---------------------------------------------------------------------------

@lru_cache(maxsize=1)
def _zip_table() -> dict[str, tuple[float, float]]:
    out: dict[str, tuple[float, float]] = {}
    try:
        with gzip.open(_ASSETS / "us_zips.csv.gz", "rt", newline="") as f:
            for row in csv.reader(f):
                out[row[0]] = (float(row[1]), float(row[2]))
    except Exception as exc:
        log.warning("could not load zip table: %s", exc)
    return out


@lru_cache(maxsize=1)
def _areas() -> list[dict]:
    try:
        return json.loads((_ASSETS / "cl_areas.json").read_text())
    except Exception as exc:
        log.warning("could not load craigslist areas: %s", exc)
        return []


@lru_cache(maxsize=1)
def _known_hosts() -> frozenset[str]:
    """Every real craigslist region hostname — anything else in the subdomain slot is a
    model hallucination (usually the town the user actually named)."""
    return frozenset(a["host"] for a in _areas())


@lru_cache(maxsize=1)
def _place_table() -> dict[str, list[tuple[str, float, float]]]:
    """City/town name → [(state, lat, lon), …] from the Census places gazetteer."""
    out: dict[str, list[tuple[str, float, float]]] = {}
    try:
        with gzip.open(_ASSETS / "us_places.csv.gz", "rt", newline="", encoding="utf-8") as f:
            for row in csv.reader(f):
                out.setdefault(row[0], []).append((row[1], float(row[2]), float(row[3])))
    except Exception as exc:
        log.warning("could not load places table: %s", exc)
    return out


def zip_latlon(zip5: str) -> tuple[float, float] | None:
    return _zip_table().get(zip5)


def place_latlon(name: str, anchor: tuple[float, float] | None = None) -> tuple[float, float] | None:
    """Coordinates for a US city/town name. Ambiguous names (many states share them)
    resolve to the candidate nearest `anchor` when one is close enough; with no anchor,
    only a nationally-unique name resolves — guessing a state would silently watch the
    wrong coast."""
    cands = _place_table().get((name or "").strip().lower())
    if not cands:
        return None
    if len(cands) == 1:
        return (cands[0][1], cands[0][2])
    if anchor:
        coslat = math.cos(math.radians(anchor[0]))
        best = min(cands, key=lambda c: math.hypot(c[1] - anchor[0], (c[2] - anchor[1]) * coslat))
        d = math.hypot(best[1] - anchor[0], (best[2] - anchor[1]) * coslat)
        if d < 2.5:   # ~170 miles — same metro/region, safe to assume
            return (best[1], best[2])
    return None


def place_latlon_in_state(name: str, state: str) -> tuple[float, float] | None:
    """Coordinates for 'City, ST' when the STATE is known — the unambiguous case. 'Miami'
    alone is many towns (FL, OK, AZ…) and unresolvable without a nearby anchor; 'Miami, FL'
    is exact. Listings write the state right on the card, so use it."""
    st = (state or "").strip().upper()
    if not st:
        return None
    for form in _name_forms(name):
        extra = _EXTRA_PLACES.get((form, st))
        if extra:
            return extra
        matches = [c for c in (_place_table().get(form) or []) if c[0].upper() == st]
        if len(matches) == 1:
            return (matches[0][1], matches[0][2])
    return None


# Towns real listing cards have named that the Census places file leaves out. A town that
# cannot be placed is never measured, so its ads pass any radius: a car in Lakebay, 86 miles
# from Burlington, reached a person who asked for 50.
_EXTRA_PLACES = {
    ("lakebay", "WA"): (47.2579, -122.7576),
    ("eastsound", "WA"): (48.6968, -122.9055),
}
# How cards shorten a name -> how the places file spells it ("Mt Vernon, WA" is Mount Vernon,
# five miles from Burlington, and was not being measured at all).
_NAME_STARTS = (("mt. ", "mount "), ("mt ", "mount "), ("ft. ", "fort "), ("ft ", "fort "),
                ("st ", "st. "), ("saint ", "st. "))
_NAME_ENDS = (" island",)


def _name_forms(name: str) -> list[str]:
    """The spellings to try for a place name, the one given first."""
    n = re.sub(r"\s+", " ", (name or "").strip().lower())
    forms = [n] if n else []
    for a, b in _NAME_STARTS:
        if n.startswith(a):
            forms.append(b + n[len(a):])
    for tail in _NAME_ENDS:
        if n.endswith(tail) and len(n) > len(tail):
            forms.append(n[:-len(tail)])
    return forms


def nearest_zip(lat: float, lon: float) -> str | None:
    """The zip whose centroid is closest to (lat, lon) — turns a resolved place into a
    postal= filter craigslist understands."""
    best, best_d = None, float("inf")
    coslat = math.cos(math.radians(lat))
    for z, (la, lo) in _zip_table().items():
        d = math.hypot(la - lat, (lo - lon) * coslat)
        if d < best_d:
            best, best_d = z, d
    return best


@lru_cache(maxsize=256)
def place_for_zip(zip5: str) -> str | None:
    """The town name a zip belongs to — the reverse of place_latlon, for matching what a
    SITE displays. Facebook's location control shows "Seattle, Washington"; a watch that set
    98121 could never recognise its own location in that ("98121" is not a substring of
    "Seattle"), so it re-set an already-correct picker every sweep and then reported failure
    because nothing changed. Capped at ~15 mi so a bogus zip resolves to nothing rather than
    to some far-away town."""
    ll = zip_latlon(str(zip5 or "").strip())
    if not ll:
        return None
    lat, lon = ll
    coslat = math.cos(math.radians(lat))
    best, best_d = None, float("inf")
    for name, entries in _place_table().items():
        for _st, la, lo in entries:
            d = math.hypot(la - lat, (lo - lon) * coslat)
            if d < best_d:
                best, best_d = name, d
    return best if best_d < 0.22 else None      # ~15 miles


def nearest_region_host(lat: float, lon: float) -> str | None:
    """The craigslist region hostname geographically closest to (lat, lon)."""
    best, best_d = None, float("inf")
    coslat = math.cos(math.radians(lat))
    for a in _areas():
        d = math.hypot(a["lat"] - lat, (a["lon"] - lon) * coslat)
        if d < best_d:
            best, best_d = a["host"], d
    return best


# ---------------------------------------------------------------------------
# Query-text parsers
# ---------------------------------------------------------------------------

# "under 10k", "below $8,500", "less than 12000", "max 5k", "$3000 max"
_MAX_RE = re.compile(
    r"\b(?:under|below|less\s+than|max(?:imum)?|up\s+to)\s*\$?\s*([\d,]+)\s*(k)?\b"
    r"|\$?\s*([\d,]+)\s*(k)?\s+max\b", re.I)
_MIN_RE = re.compile(
    r"\b(?:over|above|more\s+than|min(?:imum)?|at\s+least)\s*\$?\s*([\d,]+)\s*(k)?\b", re.I)
_ZIP_RE = re.compile(r"\b(\d{5})\b")
_OWNER_RE = re.compile(r"\b(?:by[-\s])?owners?\b|\bfsbo\b", re.I)
_DEALER_RE = re.compile(r"\bdealers?(?:ships?)?\b", re.I)

# FULLY generic vehicle words — always mean "the cars+trucks CATEGORY", never a term.
_GENERIC_VEHICLE = re.compile(r"\b(?:vehicles?|autos?|automobiles?|cars?\s+(?:and|&)\s+trucks?)\b", re.I)
# Narrowing vehicle words — generic on the everything category, deliberate on cta
# ("truck" on /search/cta filters out sedans; leave it there).
_NARROW_VEHICLE = re.compile(r"\b(?:cars?|trucks?)\b", re.I)

# "in anacortes" / "near mount vernon" — a location the model left in the query text.
# PREPOSITION-GATED on purpose: bare place-word matching would eat car models named
# after places (toyota TACOMA, chevy COLORADO, dodge DAKOTA, pontiac, sedona…).
_IN_PLACE_RE = re.compile(r"\b(?:in|near|around)\s+([a-z][a-z .'\-]{2,40})", re.I)


def _num(m_digits: str, m_k: str | None) -> int:
    n = int(m_digits.replace(",", ""))
    return n * 1000 if m_k else n


def _extract_price(text: str) -> tuple[str, int | None, int | None]:
    """Pull 'under 10k' / 'over $2000' style limits out of the text."""
    max_p = min_p = None
    m = _MAX_RE.search(text)
    if m:
        max_p = _num(m.group(1) or m.group(3), m.group(2) or m.group(4))
        text = _MAX_RE.sub(" ", text, count=1)
    m = _MIN_RE.search(text)
    if m:
        min_p = _num(m.group(1), m.group(2))
        text = _MIN_RE.sub(" ", text, count=1)
    return text, min_p, max_p


def _extract_zip(text: str) -> tuple[str, str | None]:
    """Pull the first REAL zip (must exist in the gazetteer) out of the text."""
    for m in _ZIP_RE.finditer(text):
        if zip_latlon(m.group(1)):
            return text[:m.start()] + " " + text[m.end():], m.group(1)
    return text, None


def _extract_purveyor(text: str) -> tuple[str, str | None]:
    if _OWNER_RE.search(text):
        return _OWNER_RE.sub(" ", text), "owner"
    if _DEALER_RE.search(text):
        return _DEALER_RE.sub(" ", text), "dealer"
    return text, None


def _extract_in_place(text: str, anchor: tuple[float, float] | None = None,
                      ) -> tuple[str, tuple[float, float] | None]:
    """Pull an 'in/near/around <town>' phrase out of the text and resolve it. Tries the
    full captured phrase then trims words off the end ('in anacortes for cheap' →
    'anacortes'). Preposition-gated — see _IN_PLACE_RE."""
    m = _IN_PLACE_RE.search(text)
    if not m:
        return text, None
    words = re.findall(r"[a-z.'\-]+", m.group(1).lower())
    # "near Everett WA" — the state the user wrote makes an otherwise-AMBIGUOUS town exact.
    # Without this, 'everett' (many states) resolved to None here, the caller fell through to
    # its bare-word scan, and 'Catalina sailboats near Everett WA' anchored a Washington watch
    # to Catalina, ARIZONA — the brand word happens to be a nationally-unique town name.
    st = None
    for k, w in enumerate(words):
        if w.upper() in _US_STATES and k > 0:
            st, words = w.upper(), words[:k]
            break
    for n in range(min(3, len(words)), 0, -1):
        # Strip sentence punctuation off the ends — an instruction almost always ends in a
        # period ("...in Anacortes.") and a trapped trailing '.' fails the gazetteer lookup.
        cand = " ".join(words[:n]).strip(" .'-")
        if not cand:
            continue
        ll = (place_latlon_in_state(cand, st) if st else None) or place_latlon(cand, anchor)
        if ll:
            text = re.sub(r"\b(?:in|near|around)\s+" + re.escape(cand),
                          " ", text, count=1, flags=re.I)
            return text, ll
    return text, None


# ---------------------------------------------------------------------------
# The refinement
# ---------------------------------------------------------------------------

def refine_craigslist_url(url: str, fallback_zip: str | None = None) -> str:
    """Clean a craigslist search URL: move zips/prices/owner-words from the query text
    into their real params, pick the vehicles category for generic vehicle searches, and
    rewrite the region subdomain to the one nearest the zip. `fallback_zip` localizes a URL
    that carries NO location of its own (used to self-heal a watch from its instruction).
    Idempotent; on any error the original URL is returned unchanged."""
    try:
        p = urlparse(url)
        host = (p.netloc or "").lower()
        if not host.endswith(_CL_SUFFIX) and host != "craigslist.org":
            return url

        q = dict(parse_qsl(p.query, keep_blank_values=True))
        text = q.get("query", "")
        path = p.path or ""

        # Where the model THINKS this search is (valid region subdomain) — used to
        # disambiguate place names ("the Anacortes near Seattle, not one in Kansas").
        sub = host[: -len(_CL_SUFFIX)] if host.endswith(_CL_SUFFIX) else ""
        sub = sub.removeprefix("www.").split(".")[0] if sub else ""
        anchor = None
        if sub in _known_hosts():
            a = next((a for a in _areas() if a["host"] == sub), None)
            if a:
                anchor = (a["lat"], a["lon"])

        # 1. Query hygiene: params hiding in the text.
        text, min_p, max_p = _extract_price(text)
        text, zip5 = _extract_zip(text)
        text, purveyor = _extract_purveyor(text)
        if max_p is not None and "max_price" not in q:
            q["max_price"] = str(max_p)
        if min_p is not None and "min_price" not in q:
            q["min_price"] = str(min_p)
        if zip5 and "postal" not in q:
            q["postal"] = zip5
        if purveyor and "purveyor" not in q:
            q["purveyor"] = purveyor

        # 2. Location. Resolution order: explicit postal param > zip found in the query >
        #    "in <place>" in the query > a hallucinated place-name subdomain.
        loc = zip_latlon(q["postal"]) if q.get("postal") else None
        if loc is None:
            text, loc = _extract_in_place(text, anchor)
        if loc is None and sub and sub not in _known_hosts():
            # "anacortes.craigslist.org" isn't a region — it's the town the user named.
            loc = place_latlon(sub.replace("-", " "))
        if loc is None and fallback_zip and zip_latlon(fallback_zip):
            # No location anywhere in the URL — localize from the caller's hint (the watch's
            # instruction). This is what corrects an existing "vehicles in anacortes" watch
            # whose stored URL points at the wrong region with no postal.
            loc = zip_latlon(fallback_zip)
        if loc:
            # Fill a missing postal — or REPLACE one that doesn't resolve (a model-hallucinated
            # zip like 98210-for-Anacortes), so search_distance has a real anchor.
            if not q.get("postal") or not zip_latlon(q["postal"]):
                z = nearest_zip(*loc)
                if z:
                    q["postal"] = z
            right = nearest_region_host(*loc)
            if right and sub != right:
                host = right + _CL_SUFFIX

        # 3. Category: a generic vehicle search ("vehicles", "autos") belongs in
        #    cars+trucks whatever category the model picked; bare "cars"/"trucks" are only
        #    generic on the everything category — on /search/cta they're deliberate
        #    narrowing and stay.
        stripped_path = path.rstrip("/")
        cat = re.search(r"/search/([a-z]{3})$", stripped_path)
        cat = cat.group(1) if cat else ("sss" if stripped_path.endswith("/search") else None)
        if _GENERIC_VEHICLE.search(text):
            # "vehicles"/"autos" are never a useful term — the CATEGORY says it. Fold the
            # narrowing words in too and land on cars+trucks whatever category was picked.
            text = _GENERIC_VEHICLE.sub(" ", text)
            text = _NARROW_VEHICLE.sub(" ", text)
            if cat not in ("cta", "cto", "ctd"):
                path = re.sub(r"/search(/[a-z]{3})?/?$", "/search/cta", path)
        elif _NARROW_VEHICLE.search(text) and cat == "sss":
            # Bare "cars"/"trucks" on the everything category = the vehicles category.
            # On /search/cta they're deliberate narrowing and stay.
            text = _NARROW_VEHICLE.sub(" ", text)
            path = re.sub(r"/search(/[a-z]{3})?/?$", "/search/cta", path)

        text = re.sub(r"\s+", " ", text).strip(" ,-")
        if text:
            q["query"] = text
        else:
            q.pop("query", None)

        # 4. A postal filter without a radius filters nothing useful — default 50 miles.
        if q.get("postal") and not q.get("search_distance"):
            q["search_distance"] = "50"

        # 5. A bare craigslist.org / www host can't serve a search (404) — if we resolved
        #    a location it was fixed above; otherwise leave the URL for the model/user to fix.
        return urlunparse(p._replace(netloc=host, path=path, query=urlencode(q)))
    except Exception as exc:
        log.debug("refine_craigslist_url failed for %s: %s", url, exc)
        return url


# Fake price-param names the model invents, per canonical target. Seen live:
# OfferUp got "priceMax=10000" (no such param) on a fabricated city path that 403'd.
_MAX_ALIASES = ("max_price", "price_max", "pricemax", "maxprice", "_udhi", "priceceiling")
_MIN_ALIASES = ("min_price", "price_min", "pricemin", "minprice", "_udlo", "pricefloor")


def _pull_price_aliases(q: dict) -> tuple[int | None, int | None]:
    """Remove every price param variant from q, returning (min, max) if any parse."""
    lo = hi = None
    for k in list(q):
        kl = k.lower()
        try:
            if kl in _MAX_ALIASES:
                hi = hi or int(float(str(q.pop(k)).replace(",", "").lstrip("$")))
            elif kl in _MIN_ALIASES:
                lo = lo or int(float(str(q.pop(k)).replace(",", "").lstrip("$")))
        except (ValueError, TypeError):
            q.pop(k, None)
    return lo, hi


def refine_offerup_url(url: str) -> str:
    """Canonicalize an OfferUp search URL. VERIFIED live: offerup.com/search honors ONLY
    q, radius, price_min, price_max; location cannot be set by URL (OfferUp geolocates
    the requester's IP — the user's real area, which is what a local watch wants). The
    model's invented city paths ("/WA-Anacortes/search") 403 — everything is rewritten
    onto the real /search endpoint and location words are dropped from q."""
    try:
        p = urlparse(url)
        host = (p.netloc or "").lower()
        if not host.endswith("offerup.com"):
            return url

        q = dict(parse_qsl(p.query, keep_blank_values=True))
        text = q.get("q") or q.get("query") or ""
        q.pop("query", None)
        lo, hi = _pull_price_aliases(q)

        # Clean the query text with the shared parsers. The zip/place is DISCARDED
        # (nowhere to put it — IP geolocation localizes instead), but its presence
        # signals local intent → keep the default 50-mile radius explicit.
        text, min_p, max_p = _extract_price(text)
        text, zip5 = _extract_zip(text)
        text, loc = _extract_in_place(text)
        had_location = bool(zip5 or loc)
        text = re.sub(r"\s+", " ", text).strip(" ,-")

        out = {}
        if text:
            out["q"] = text
        if (hi or max_p) is not None:
            out["price_max"] = str(hi or max_p)
        if (lo or min_p) is not None:
            out["price_min"] = str(lo or min_p)
        radius = q.get("radius")
        if radius or had_location:
            out["radius"] = str(radius or 50)

        return urlunparse(p._replace(netloc="offerup.com", path="/search",
                                     query=urlencode(out), fragment=""))
    except Exception as exc:
        log.debug("refine_offerup_url failed for %s: %s", url, exc)
        return url


def refine_ebay_url(url: str, fallback_zip: str | None = None) -> str:
    """Clean an eBay search URL: prices → _udlo/_udhi, zips/'in <town>' phrases in the
    _nkw text → _stpos (zip) + _sadis (radius, miles). `fallback_zip` lets a location
    known from ANOTHER url of the same watch (e.g. craigslist's postal) localize eBay
    too — 'vehicles in anacortes on craigslist and ebay' localizes both."""
    try:
        p = urlparse(url)
        host = (p.netloc or "").lower()
        if not host.endswith("ebay.com"):
            return url

        q = dict(parse_qsl(p.query, keep_blank_values=True))
        text = q.pop("_nkw", "") or q.pop("q", "") or q.pop("query", "")
        lo, hi = _pull_price_aliases(q)

        text, min_p, max_p = _extract_price(text)
        text, zip5 = _extract_zip(text)
        text, loc = _extract_in_place(text)
        if not zip5 and loc:
            zip5 = nearest_zip(*loc)
        if not zip5 and fallback_zip:
            zip5 = fallback_zip
        text = re.sub(r"\s+", " ", text).strip(" ,-")

        # A generic vehicle search ("vehicles", "autos", "cars and trucks") as a plain eBay
        # keyword returns die-cast toys, parts, and accessories — never actual cars. Route it
        # into eBay Motors → Cars & Trucks (_sacat=6001), where only real vehicles live, and
        # fold the generic words in (the category IS the filter). Drop any bogus _dcat.
        if _GENERIC_VEHICLE.search(text):
            q["_sacat"] = "6001"
            q.pop("_dcat", None)
            text = _GENERIC_VEHICLE.sub(" ", text)
            text = _NARROW_VEHICLE.sub(" ", text)
            text = re.sub(r"\s+", " ", text).strip(" ,-")

        if text:
            q["_nkw"] = text
        else:
            q.pop("_nkw", None)
        if (hi or max_p) is not None and "_udhi" not in q:
            q["_udhi"] = str(hi or max_p)
        if (lo or min_p) is not None and "_udlo" not in q:
            q["_udlo"] = str(lo or min_p)
        if zip5 and "_stpos" not in q:
            q["_stpos"] = zip5
        if q.get("_stpos") and not q.get("_sadis"):
            q["_sadis"] = "50"

        # This app monitors USED marketplace goods. An eBay "new-only" condition filter
        # (LH_ItemCondition new-family codes < 3000: New / New-other / refurbished) excludes
        # exactly the used items we want AND lets brand-new toys/parts/accessories flood the
        # feed — that's how a "vehicles" search returned Hot Wheels + antifreeze. Drop it.
        cond = q.get("LH_ItemCondition")
        if cond:
            codes = [c.strip() for c in re.split(r"[|,]", cond) if c.strip()]
            if codes and all(c.isdigit() and int(c) < 3000 for c in codes):
                q.pop("LH_ItemCondition", None)

        path = p.path if p.path.startswith("/sch/") else "/sch/i.html"
        return urlunparse(p._replace(netloc="www.ebay.com", path=path, query=urlencode(q)))
    except Exception as exc:
        log.debug("refine_ebay_url failed for %s: %s", url, exc)
        return url


def refine_facebook_url(url: str) -> str:
    """Clean a Facebook Marketplace search URL: prices in the query text → the real
    minPrice/maxPrice params; zips/'in <town>' phrases are stripped from the query (the
    CITY PATH segment carries location on FB, and it's already there when the model
    followed the URL-format rules)."""
    try:
        p = urlparse(url)
        host = (p.netloc or "").lower()
        if not host.endswith("facebook.com") or "/marketplace" not in p.path:
            return url

        q = dict(parse_qsl(p.query, keep_blank_values=True))
        text = q.get("query", "")
        lo, hi = _pull_price_aliases(q)

        text, min_p, max_p = _extract_price(text)
        text, _zip5 = _extract_zip(text)
        text, _loc = _extract_in_place(text)
        text = re.sub(r"\s+", " ", text).strip(" ,-")

        if text:
            q["query"] = text
        else:
            q.pop("query", None)
        if (hi or max_p) is not None:
            q["maxPrice"] = str(hi or max_p)
        if (lo or min_p) is not None:
            q["minPrice"] = str(lo or min_p)

        return urlunparse(p._replace(query=urlencode(q)))
    except Exception as exc:
        log.debug("refine_facebook_url failed for %s: %s", url, exc)
        return url


def refine_search_url(url: str, fallback_zip: str | None = None) -> str:
    """Site-dispatching URL refiner — the one entry point callers should use."""
    try:
        host = (urlparse(url).netloc or "").lower()
    except Exception:
        return url
    if "craigslist" in host:
        return refine_craigslist_url(url, fallback_zip=fallback_zip)
    if "offerup" in host:
        return refine_offerup_url(url)
    if "ebay" in host:
        return refine_ebay_url(url, fallback_zip=fallback_zip)
    if "facebook" in host:
        return refine_facebook_url(url)
    return url


_US_STATES = frozenset({
    "AL","AK","AZ","AR","CA","CO","CT","DE","FL","GA","HI","ID","IL","IN","IA","KS","KY","LA",
    "ME","MD","MA","MI","MN","MS","MO","MT","NE","NV","NH","NJ","NM","NY","NC","ND","OH","OK",
    "OR","PA","RI","SC","SD","TN","TX","UT","VT","VA","WA","WV","WI","WY","DC",
})
# "…in Burbank, CA", "$5,000 Visalia, CA", "West Covina, CA · 3d" — a City, ST anywhere in text.
_CITY_STATE_RE = re.compile(r"([A-Za-z][A-Za-z .'\-]{1,34}),\s*([A-Z]{2})\b")


_STATE_NAME_TO_ABBR = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA",
    "colorado": "CO", "connecticut": "CT", "delaware": "DE", "florida": "FL", "georgia": "GA",
    "hawaii": "HI", "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA",
    "kansas": "KS", "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD",
    "massachusetts": "MA", "michigan": "MI", "minnesota": "MN", "mississippi": "MS",
    "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV",
    "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM", "new york": "NY",
    "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK",
    "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC",
    "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT", "vermont": "VT",
    "virginia": "VA", "washington": "WA", "west virginia": "WV", "wisconsin": "WI",
    "wyoming": "WY",
}
_CITY_THEN_STATE_RE = re.compile(
    r"((?:[A-Za-z][A-Za-z.'\-]+\s+){0,2}[A-Za-z][A-Za-z.'\-]+),?\s+("
    + "|".join(sorted((n.replace(" ", r"\s+") for n in _STATE_NAME_TO_ABBR), key=len, reverse=True))
    + r"|[A-Za-z]{2})\b", re.I)


def state_abbr(token: str) -> str | None:
    """'WA' / 'Washington' -> 'WA'. A two-letter code must be written in CAPITALS: lowercase
    'or', 'in', 'me', 'ok' and 'hi' are words long before they are states."""
    t = (token or "").strip()
    if len(t) == 2:
        return t if (t.isupper() and t in _US_STATES) else None
    return _STATE_NAME_TO_ABBR.get(re.sub(r"\s+", " ", t.lower()))


def city_state_latlon(text: str) -> tuple[float, float] | None:
    """Coordinates for a 'City, ST' or 'City Washington' named ANYWHERE in free text.

    "any vehicle under $10000 within 50 miles of Burlington Washington" resolved to nothing:
    only 'in/near/around <town>' and nationally-unique bare town names were understood, and
    Burlington is a town in a dozen states. The state the person wrote settles it."""
    text, pos = text or "", 0
    while True:
        m = _CITY_THEN_STATE_RE.search(text, pos)
        if not m:
            return None
        st = state_abbr(m.group(2))
        if not st:
            # Two letters that are not a state may begin the town itself: in "crown victoria
            # Mt Vernon, WA" the first match ends at "Mt", and Vernon alone is nowhere.
            pos = m.start(2)
            continue
        words = m.group(1).split()
        for size in (3, 2, 1):               # "Lake Forest Park", "Mount Vernon", "Everett"
            if len(words) >= size:
                got = place_latlon_in_state(" ".join(words[-size:]).strip(" .'-"), st)
                if got:
                    return got
        pos = m.end()


def parse_city_state(text: str) -> tuple[str, str] | None:
    """Pull the LAST 'City, ST' out of free text (OfferUp bakes the seller's city into the card
    text, e.g. '2007 BMW 328i $5,000 118k miles Burbank, CA'). Returns (city, ST) or None. Takes
    the last match since the location trails the title/price."""
    last = None
    for m in _CITY_STATE_RE.finditer(text or ""):
        if m.group(2).upper() in _US_STATES:
            last = (m.group(1).strip(" .'-"), m.group(2).upper())
    return last


def miles_between(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Approx great-circle miles between two (lat, lon) points (equirectangular — plenty accurate
    for a same-region 'is this listing near the watch' test)."""
    coslat = math.cos(math.radians((a[0] + b[0]) / 2))
    return math.hypot(a[0] - b[0], (a[1] - b[1]) * coslat) * 69.0


# Shared-border US state adjacency (public domain). Used as the UNAMBIGUOUS fallback when a
# listing's city name is ambiguous (many "Burbank"s) but its state is not — a CA truck on a WA
# watch is out of area; an OR one (adjacent) is kept for cross-border metros.
_STATE_ADJACENCY = {
    "AL": {"FL","GA","MS","TN"}, "AK": set(), "AZ": {"CA","CO","NM","NV","UT"},
    "AR": {"LA","MO","MS","OK","TN","TX"}, "CA": {"AZ","NV","OR"},
    "CO": {"AZ","KS","NE","NM","OK","UT","WY"}, "CT": {"MA","NY","RI"},
    "DE": {"MD","NJ","PA"}, "FL": {"AL","GA"}, "GA": {"AL","FL","NC","SC","TN"}, "HI": set(),
    "ID": {"MT","NV","OR","UT","WA","WY"}, "IL": {"IA","IN","KY","MO","WI"},
    "IN": {"IL","KY","MI","OH"}, "IA": {"IL","MN","MO","NE","SD","WI"},
    "KS": {"CO","MO","NE","OK"}, "KY": {"IL","IN","MO","OH","TN","VA","WV"},
    "LA": {"AR","MS","TX"}, "ME": {"NH"}, "MD": {"DE","PA","VA","WV","DC"},
    "MA": {"CT","NH","NY","RI","VT"}, "MI": {"IN","OH","WI"}, "MN": {"IA","ND","SD","WI"},
    "MS": {"AL","AR","LA","TN"}, "MO": {"AR","IA","IL","KS","KY","NE","OK","TN"},
    "MT": {"ID","ND","SD","WY"}, "NE": {"CO","IA","KS","MO","SD","WY"},
    "NV": {"AZ","CA","ID","OR","UT"}, "NH": {"MA","ME","VT"}, "NJ": {"DE","NY","PA"},
    "NM": {"AZ","CO","OK","TX","UT"}, "NY": {"CT","MA","NJ","PA","VT"},
    "NC": {"GA","SC","TN","VA"}, "ND": {"MN","MT","SD"}, "OH": {"IN","KY","MI","PA","WV"},
    "OK": {"AR","CO","KS","MO","NM","TX"}, "OR": {"CA","ID","NV","WA"},
    "PA": {"DE","MD","NJ","NY","OH","WV"}, "RI": {"CT","MA"}, "SC": {"GA","NC"},
    "SD": {"IA","MN","MT","ND","NE","WY"}, "TN": {"AL","AR","GA","KY","MO","MS","NC","VA"},
    "TX": {"AR","LA","NM","OK"}, "UT": {"AZ","CO","ID","NM","NV","WY"},
    "VT": {"MA","NH","NY"}, "VA": {"KY","MD","NC","TN","WV","DC"}, "WA": {"ID","OR"},
    "WV": {"KY","MD","OH","PA","VA"}, "WI": {"IA","IL","MI","MN"},
    "WY": {"CO","ID","MT","NE","SD","UT"}, "DC": {"MD","VA"},
}


def states_adjacent(a: str, b: str) -> bool:
    """True if a == b or the two US states share a border (so cross-border metros stay in area)."""
    a, b = (a or "").upper(), (b or "").upper()
    return a == b or b in _STATE_ADJACENCY.get(a, set())


@lru_cache(maxsize=4096)
def state_for_latlon(lat: float, lon: float) -> str | None:
    """The US state whose nearest gazetteer place is closest to (lat, lon) — used to name the
    watch's own state from its anchor. Scans the places table once (cached per point)."""
    best, best_d = None, float("inf")
    coslat = math.cos(math.radians(lat))
    for cands in _place_table().values():
        for st, la, lo in cands:
            d = math.hypot(la - lat, (lo - lon) * coslat)
            if d < best_d:
                best, best_d = st, d
    return best


def out_of_area(text: str, anchor: tuple[float, float] | None,
                watch_state: str | None = None, max_miles: float = 200.0) -> bool:
    """True when this listing is CONFIDENTLY far from the watch. Conservative: no anchor or no
    parseable 'City, ST' → False (keep). This is the OfferUp fix — its feed is anchored right but
    nationwide ('Maximum' radius, not URL/UI-settable), so a Burbank-CA truck on an Anacortes-WA
    watch is dropped here instead of wasting a judge call. Two signals: (1) if the city resolves,
    use straight-line miles > max_miles; (2) if the city is ambiguous/unknown but the STATE is
    known (states are unambiguous in 'City, ST'), drop when that state isn't the watch's state or
    adjacent to it."""
    if not anchor:
        return False
    cs = parse_city_state(text)
    if not cs:
        return False
    city, st = cs
    # City can carry leading junk ("118k miles Burbank" — price/mileage runs into it). Try the
    # LAST n words down to 1, longest first ("West Covina" beats "Covina"); anchor disambiguates.
    words = re.findall(r"[A-Za-z][A-Za-z.'\-]*", city)
    ll = None
    for n in range(min(3, len(words)), 0, -1):
        ll = place_latlon(" ".join(words[-n:]), anchor)
        if ll:
            break
    if ll is not None:
        return miles_between(anchor, ll) > max_miles
    # City ambiguous/unknown → fall back to the unambiguous STATE.
    if watch_state and st:
        return not states_adjacent(watch_state, st)
    return False


def zip_from_text(text: str) -> str | None:
    """A US zip resolved from free text (a watch's instruction): a literal 5-digit zip, an
    'in/near <town>' phrase, or a bare known town name. Lets a watch be localized from what
    the user asked for when its URL carries no location. None if nothing resolves."""
    if not text:
        return None
    for m in re.finditer(r"\b(\d{5})\b", text):
        if zip_latlon(m.group(1)):
            return m.group(1)
    named = city_state_latlon(text)            # "Burlington, WA" / "Burlington Washington"
    if named:
        return nearest_zip(*named)
    _, loc = _extract_in_place(text)
    if loc is None:
        # A bare town name anywhere in the text — only accept a nationally-UNIQUE one
        # (place_latlon returns None for ambiguous names without an anchor), so we never
        # guess the wrong Springfield.
        for w in re.findall(r"[a-z][a-z.'\-]{3,}", (text or "").lower()):
            w = w.strip(" .'-")            # drop a trapped sentence-ending period ("anacortes.")
            ll = place_latlon(w)
            if ll:
                loc = ll
                break
    return nearest_zip(*loc) if loc else None


def ensure_location(url: str, hint_text: str) -> str:
    """Refine a search URL and, if it still carries no location, localize it from hint_text
    (the watch's instruction). Existing watches created before the location fixes — whose
    stored URL points at the wrong craigslist region — self-heal on their next sweep with
    no recreation needed. Falls back to a plain refine on any failure."""
    try:
        host = (urlparse(url).netloc or "").lower()
        if ("craigslist" in host or "ebay" in host) and url_zip(url) is None:
            z = zip_from_text(hint_text)
            if z:
                return refine_search_url(url, fallback_zip=z)
        return refine_search_url(url)
    except Exception:
        return url


def url_zip(url: str) -> str | None:
    """The zip a refined URL is localized to, if any (craigslist postal / eBay _stpos).
    Used to propagate one site's location to sites in the same watch that lack one."""
    try:
        q = dict(parse_qsl(urlparse(url).query))
        z = q.get("postal") or q.get("_stpos")
        return z if z and zip_latlon(z) else None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Category sanity — catching the watch that silently searches the ENTIRE site
# ---------------------------------------------------------------------------
#
# Craigslist does NOT reject an unknown category code. /search/mvt (not a real category) quietly
# redirects to cat=sss — "all for sale" — so the watch keeps working, keeps returning results,
# and every one of them is junk: lawn mowers, chairs, china, cars. The rating judge then does its
# job perfectly and throws all of it away, and the watch looks like it's "finding nothing" when
# it is really searching the whole site for a boat.
#
# It's invisible from the URL alone, so we check what craigslist ACTUALLY gave us: if we asked for
# a specific category and landed on sss, the watch is broken and should say so loudly.
#
# The codes below are the ones people actually ask for; the check does not depend on the list
# being complete — an unrecognised code is validated by the redirect, not by the table.
CRAIGSLIST_CATEGORIES: dict[str, str] = {
    "sss": "all for sale",     "cta": "cars & trucks",   "cto": "cars & trucks - by owner",
    "ctd": "cars & trucks - by dealer",                  "boo": "boats",
    "boa": "boats - by owner", "mcy": "motorcycles",     "rva": "RVs",
    "mpo": "motorcycles - by owner",                     "hvo": "heavy equipment",
    "sno": "snowmobiles",      "atq": "antiques",        "tls": "tools",
    "ele": "electronics",      "fud": "farm & garden",   "hsh": "household",
    "spo": "sporting goods",   "tro": "trailers",        "wto": "auto wheels & tires",
    "pta": "auto parts",       "grd": "farm & garden",   "bik": "bicycles",
}

# The categories a boat/vehicle watch is usually MEANT to be on, keyed by a word in the request.
_CATEGORY_HINTS: list[tuple[str, str]] = [
    (r"\bboats?\b|\boutboard\b|\bsailboat\b|\bskiff\b", "boo"),
    (r"\bmotorcycles?\b|\bmotorbike\b", "mcy"),
    (r"\brv\b|\bmotorhome\b|\bcamper\b|\btravel trailer\b", "rva"),
    (r"\btrailers?\b", "tro"),
    (r"\bcars?\b|\btrucks?\b|\bpickups?\b|\bsuv\b|\bvans?\b", "cta"),
]


def requested_category(url: str) -> str:
    """The craigslist category a URL asks for — from /search/<cat> or ?cat=<cat>. '' if none."""
    try:
        p = urlparse(url or "")
        # The query param wins: craigslist's canonical modern URL is /search/area/<area>?cat=<cat>,
        # where the path's own segments ("area", the area name) must NOT be read as a category.
        q = dict(parse_qsl(p.query or ""))
        cat = (q.get("cat") or "").strip().lower()
        if cat:
            return cat
        # Legacy/short form: the code is the LAST path segment, e.g. /search/boo.
        m = re.search(r"/search/([a-z]{3})/?$", p.path or "")
        return m.group(1) if m else ""
    except Exception:
        return ""


def category_for_request(text: str) -> str:
    """The category code a plain-English request implies ('under 30ft motor boats' → 'boo').
    '' when nothing matches — we never guess a category we aren't confident about."""
    t = (text or "").lower()
    for pattern, cat in _CATEGORY_HINTS:
        if re.search(pattern, t):
            return cat
    return ""


def category_fell_back(requested_url: str, final_url: str) -> str:
    """'' if fine, else the category we ASKED for and did not get.

    Craigslist answers an unknown category with the everything-category instead of an error, so
    landing on sss when we asked for something specific is the tell that the code was wrong and
    the watch is now searching the whole site."""
    want = requested_category(requested_url)
    if not want or want == "sss":
        return ""
    got = requested_category(final_url)
    if got and got != want and got == "sss":
        return want
    return ""


def repair_craigslist_category(url: str, instruction: str) -> str:
    """Swap a bad/missing category for the one the watch's own instruction implies. Returns the
    URL unchanged when we can't tell — a wrong guess is worse than leaving it alone."""
    want = category_for_request(instruction)
    if not want:
        return url
    cur = requested_category(url)
    if cur == want:
        return url
    try:
        p = urlparse(url)
        path = re.sub(r"/search/([a-z]{3})\b", f"/search/{want}", p.path or "")
        if path == (p.path or ""):
            path = (p.path or "").rstrip("/") + f"/{want}" if "/search" in (p.path or "") else p.path
        q = dict(parse_qsl(p.query or ""))
        if "cat" in q:
            q["cat"] = want
        return urlunparse(p._replace(path=path, query=urlencode(q)))
    except Exception:
        return url


def watch_price_cap(urls, instruction: str = "") -> int | None:
    """The maximum price this watch is actually asking for, from its URL params or, failing
    that, its own words ("under $15,000", "up to 8k"). None when no cap is stated.

    Reads the same param aliases the URL builder writes, so a cap set any way it can be set is
    understood the same way."""
    for u in (urls or []):
        try:
            q = dict(parse_qsl(urlparse(u).query or ""))
        except Exception:
            continue
        for k, v in q.items():
            if k.lower() in _MAX_ALIASES:
                try:
                    return int(float(str(v).replace(",", "").lstrip("$")))
                except (ValueError, TypeError):
                    pass
    return price_cap_from_text(instruction or "")


# Keyboard-mash "prices" a seller types to AVOID naming one: a run up the number row, or a fixed
# digit held down. Kept as a small literal SET on purpose — high precision beats cleverness here,
# because a false positive silently swallows a real price. len>=5 only, so a plausible real
# $2,345 or $1,234 is never mistaken for junk.
_PLACEHOLDER_PRICES = frozenset({
    "12345", "123456", "1234567", "12345678", "123456789", "1234567890",
    "54321", "654321", "7654321", "98765", "987654", "9876543",
})


def is_placeholder_price(value) -> bool:
    """True when a 'price' is really "make me an offer / call / negotiate", not a number.

    Sellers who don't want to commit type a sequence ("$12,345", "$123456"), hold one key
    ("$99,999", "$11111"), or put 0. Treating that as a real number wrongly DROPS a make-offer
    listing from an under-budget watch (an $8k car watch would bin a "$12,345 — obo" post as "over
    budget"). Deliberately conservative: only unmistakable junk (>=5 digits), never a believable
    real price like $2,345 or $9,500."""
    try:
        n = int(float(str(value).replace(",", "").replace("$", "").strip()))
    except (TypeError, ValueError):
        return False
    if n <= 0:
        return True
    d = str(abs(n))
    if len(d) < 5:
        return False                      # short numbers are almost always real prices
    if len(set(d)) == 1:                  # 11111, 99999, 5555555 — one digit held down
        return True
    return d in _PLACEHOLDER_PRICES       # a run up or down the number row


# "under 30-foot motor boats" is a SIZE, not a budget — reading it as a $30 cap would reject
# every boat ever posted. So a bare number only counts as money when nothing unit-like follows it.
_CAP_UNIT_RE = (
    r"(?!\s*(?:-|\s)?\s*(?:foot|feet|ft|inch(?:es)?|mile[sq]?|mi|lbs?|pounds?|hp|hours?|hrs?|"
    r"years?|yrs?|cc|kg|gal(?:lons?)?|acres?|sq|square|amps?|volts?|watts?|rpm|mph|knots?|"
    r"km|meters?|m|inches|days?|weeks?|months?)\b)"
)
_CAP_LEAD = r"(?:under|below|less\s+than|up\s+to|max(?:imum)?|no\s+more\s+than|within|budget\s+of|at\s+most)"
_CAP_DOLLAR_RE = re.compile(_CAP_LEAD + r"\s*\$\s*([\d,]+(?:\.\d+)?)\s*(k\b)?", re.I)
_CAP_K_RE      = re.compile(_CAP_LEAD + r"\s*([\d,]+(?:\.\d+)?)\s*(k)\b", re.I)
# (?![\d.,]) forces the WHOLE number to be consumed. Without it the engine backtracks to a
# shorter number — "under 30-foot" matched just "3", then looked past "0-foot" and saw no unit.
_CAP_BARE_RE   = re.compile(_CAP_LEAD + r"\s*([\d,]+(?:\.\d+)?)(?![\d.,])" + _CAP_UNIT_RE, re.I)


def price_cap_from_text(text: str) -> int | None:
    """A budget stated in plain words → dollars, or None. Tried most-explicit first: an amount
    with a "$" is unambiguous, then one with a "k", and only then a bare number — and a bare
    number is rejected when a unit follows it, because "under 30-foot" is a size."""
    def _num(m) -> int | None:
        try:
            val = float(m.group(1).replace(",", ""))
        except (ValueError, TypeError):
            return None
        if len(m.groups()) > 1 and m.group(2):
            val *= 1000
        return int(val)

    for rx in (_CAP_DOLLAR_RE, _CAP_K_RE, _CAP_BARE_RE):
        m = rx.search(text or "")
        if m:
            got = _num(m)
            if got:
                return got
    return None


# Words that are never a place in a watch's wording, so a stray one can't anchor a search.
_PLACE_STOPWORDS = frozenset({
    "watch", "watches", "search", "listing", "listings", "under", "over", "near", "within",
    "miles", "mile", "price", "cheap", "new", "used", "for", "sale", "the", "and", "with",
    "only", "best", "good", "manual", "auto", "automatic", "motor", "boat", "boats", "car",
    "cars", "truck", "trucks", "van", "vans", "suv", "outboard", "transmission", "foot", "feet",
})


def place_from_text(text: str) -> tuple[float, float] | None:
    """Coordinates for a town named in plain words — "Anacortes Manual Transmission Cars Watch"
    → Anacortes.

    The zip parsers only ever look for five digits, so a watch that names its town in WORDS (which
    is how people actually write them) yielded no anchor at all — and with no anchor the
    out-of-area filter silently passes everything, which is how listings from Brooklyn and
    British Columbia reached a watch centred on Anacortes.

    Tries two-word names first ("Mount Vernon") so they aren't split, skips words that are never
    places, and relies on place_latlon refusing ambiguous names — guessing a state would quietly
    watch the wrong coast.

    The phrase AFTER 'in/near/around' wins over a bare left-to-right scan. 'Catalina sailboats
    near Everett WA' anchored a watch to Catalina, ARIZONA — the brand word resolved first
    because it happens to be a nationally-unique town name. The user told us where they meant;
    the preposition is where they said it."""
    text = text or ""
    named = city_state_latlon(text)            # a town WITH its state is never ambiguous
    if named:
        return named
    # 1. "near <place> [ST]" — the stated location. A trailing state abbreviation makes the
    #    lookup exact; otherwise longest-chunk-first with the ambiguity rules unchanged.
    for m in _IN_PLACE_RE.finditer(text):
        words = re.findall(r"[A-Za-z][A-Za-z.'-]+", m.group(1))
        st = words.pop() if words and words[-1].upper() in _US_STATES else None
        for size in (2, 1):
            for i in range(len(words) - size + 1):
                chunk = words[i:i + size]
                if any(w.lower() in _PLACE_STOPWORDS for w in chunk):
                    continue
                name = " ".join(chunk)
                got = (place_latlon_in_state(name, st) if st else None) or place_latlon(name)
                if got:
                    return got
    # 2. Fallback: any resolvable town named anywhere in the text.
    words = [w for w in re.findall(r"[A-Za-z][A-Za-z.'-]+", text)]
    if not words:
        return None
    for size in (2, 1):
        for i in range(len(words) - size + 1):
            chunk = words[i:i + size]
            if any(w.lower() in _PLACE_STOPWORDS for w in chunk):
                continue
            got = place_latlon(" ".join(chunk))
            if got:
                return got
    return None


# craigslist listing URLs carry the town in the slug: /view/d/<town>-<title-words>/<id>
_CL_SLUG_RE = re.compile(r"/(?:view/d|d)/([a-z][a-z-]*?)-[a-z0-9-]*/[a-zA-Z0-9]+/?$")

# ---------------------------------------------------------------------------
# Where a town actually is — including outside the US
# ---------------------------------------------------------------------------
#
# A hand-written list of border towns was never going to hold: it missed Metchosin the first time
# it was tested. The honest question is "what country is this town in, and how far away", and that
# needs real data for BOTH sides of a border, so a GeoNames-derived world gazetteer sits alongside
# the Census one (see assets/ATTRIBUTION.md).
#
# Country comes from the nearest craigslist REGION, which our bundled area list already labels —
# 707 rows, so it costs nothing, and it means the rule works for a watch anchored anywhere rather
# than assuming everyone is American.


@lru_cache(maxsize=1)
def _world_table() -> dict[str, list[tuple[str, float, float]]]:
    """Non-US place name -> [(country, lat, lon), …]. US towns live in _place_table()."""
    out: dict[str, list[tuple[str, float, float]]] = {}
    try:
        with gzip.open(_ASSETS / "world_places.csv.gz", "rt", newline="", encoding="utf-8") as f:
            for row in csv.reader(f):
                out.setdefault(row[0], []).append((row[1], float(row[2]), float(row[3])))
    except Exception as exc:
        log.warning("could not load world places: %s", exc)
    return out


def _deg(a: tuple[float, float], b: tuple[float, float]) -> float:
    return math.hypot(b[0] - a[0], (b[1] - a[1]) * math.cos(math.radians(a[0])))


def resolve_town(name: str, anchor: tuple[float, float] | None = None):
    """A town name -> (country, lat, lon), or None if we've never heard of it.

    Searches the US and world gazetteers together and returns the candidate NEAREST the anchor,
    because town names repeat across countries: Victoria is in British Columbia, Texas and
    Argentina, and picking the wrong one is how a watch ends up judging the wrong continent."""
    key = " ".join((name or "").lower().split())
    if not key:
        return None
    cands: list[tuple[str, float, float]] = [("US", la, lo) for _st, la, lo in
                                             (c for c in _place_table().get(key, []))]
    cands += _world_table().get(key, [])
    if not cands:
        return None
    if anchor is None:
        return cands[0] if len(cands) == 1 else None      # ambiguous with nothing to compare to
    return min(cands, key=lambda c: _deg(anchor, (c[1], c[2])))


@lru_cache(maxsize=256)
def country_at(lat: float, lon: float) -> str:
    """The country of the nearest craigslist region — our cheapest reliable "which side of the
    border is this point on", from data we already ship."""
    best, best_d = "", float("inf")
    for a in _areas():
        d = _deg((lat, lon), (a["lat"], a["lon"]))
        if d < best_d:
            best, best_d = a.get("country", ""), d
    return best


def listing_city(url: str) -> str:
    """The town a craigslist listing URL names, or ''. Tries the longest leading run of slug
    words first so two-word towns ("mount-vernon", "port-moody") survive."""
    try:
        path = urlparse(url or "").path or ""
    except Exception:
        return ""
    m = re.search(r"/(?:view/)?d/([a-z0-9-]+)/[a-zA-Z0-9]{6,}/?$", path)
    if not m:
        return ""
    return m.group(1).replace("-", " ").strip()


def city_is_near(city_slug: str, anchor: tuple[float, float], radius_miles: float) -> bool | None:
    """Is this listing's town somewhere the watch actually wants?

    True (yes), False (a real place, but not one this watch asked for), or None — we've never
    heard of the town, and absence of evidence is not evidence of absence, so the caller keeps it.

    Two ways to fail, and they're different questions:

      • WRONG COUNTRY. Vancouver BC is 62 miles from Anacortes, closer than Seattle. It passes any
        distance test and is still wrong: a border, a currency, a customs form. So the country is
        compared first, and a mismatch fails regardless of how near it is.
      • TOO FAR. Within the same country, the watch's own radius decides.

    Only the LEADING slug words are read, because the town is the start of a craigslist slug and
    scanning the whole thing lets a word from the item's TITLE ("…bellingham trailer…") vouch for
    a listing posted somewhere else. Longest first, so "mount vernon" beats "mount"."""
    words = [w for w in (city_slug or "").split() if w]
    if not words or not anchor:
        return None
    home = country_at(anchor[0], anchor[1])
    limit_deg = max(0.4, (radius_miles or 100) / 69.0)
    for size in (3, 2, 1):
        got = resolve_town(" ".join(words[:size]), anchor)
        if not got:
            continue
        cc, lat, lon = got
        if home and cc and cc != home:
            return False                      # in range or not, it's across a border
        return _deg(anchor, (lat, lon)) <= limit_deg
    return None


def url_radius(url: str, default: int | None = None) -> int | None:
    """The search radius a URL asks for (craigslist search_distance / radius, eBay _sadis)."""
    try:
        q = dict(parse_qsl(urlparse(url or "").query or ""))
    except Exception:
        return default
    for k in ("search_distance", "radius", "_sadis"):
        if k in q:
            try:
                return int(float(str(q[k]).strip()))
            except (ValueError, TypeError):
                pass
    return default
