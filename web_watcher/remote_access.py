"""Phone access: the dashboard, reachable from outside this PC, without a password to leak.

The dashboard was built for one window on one PC: it binds to 127.0.0.1 and has no login,
because nothing else could reach it. Putting it on a phone means some tunnel forwards outside
traffic to that same port - and then "no login" means anyone with the address owns the app
(the bot token, the Facebook session, every watch). This module is the lock that makes a
tunnel safe to open.

How it works
  * LOCAL requests are untouched: the app's own window, the Telegram bridge, anything on this
    PC talking to 127.0.0.1 directly. `is_local` decides, and anything that came through a
    proxy or tunnel (forwarding headers, a foreign Host) is NOT local.
  * REMOTE requests need a session cookie. A session is obtained only by opening a ONE-TIME
    LINK that the app sends to the owner's own Telegram chat. No password exists to guess,
    reuse or phish; whoever holds the owner's Telegram can get in, and nobody else.
  * A link is redeemed by a button press (a POST), never by merely loading it - chat apps
    fetch links to build previews, and a preview must not burn or steal the link.
  * Remote access is OFF until something turns it on (`set_enabled`), and turning it off
    forgets every link and session.

-- KEY LOCATIONS -------------------------------------------------------------------------
  is_local        the trust boundary
  new_link        mint a one-time link (needs enabled + a known public address)
  redeem          one-time link -> session token
  session_ok      is this cookie a live session
  OPEN_HTML       the page a link shows (one button)
------------------------------------------------------------------------------------------
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import threading
import time

log = logging.getLogger(__name__)

STATE_FILE = "remote_access.json"
LINK_TTL_S = 15 * 60
SESSION_TTL_S = 30 * 24 * 3600
COOKIE = "ww_session"
OPEN_PATH = "/remote/open"
# Static files a phone needs before it is signed in (to show an icon / install the app).
PUBLIC_PATHS = frozenset({"/manifest.webmanifest", "/icon.png", "/icon-192.png",
                          "/icon-512.png", "/icon.ico", "/favicon.ico"})

_FORWARD_HEADERS = ("x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-real-ip",
                    "forwarded", "via", "cf-connecting-ip", "cf-ray", "cf-visitor",
                    "cdn-loop", "true-client-ip")
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{20,90}$")
_URL_RE = re.compile(r"^https://[A-Za-z0-9.-]+(?::\d{1,5})?$")

_lock = threading.Lock()


def _path():
    from web_watcher import paths
    return paths.data_dir() / STATE_FILE


def _load() -> dict:
    try:
        p = _path()
        if p.exists():
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception as exc:
        log.debug("remote access state unreadable: %s", exc)
    return {}


def _save(data: dict) -> None:
    try:
        p = _path()
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.replace(p)
    except Exception as exc:
        log.warning("could not save remote access state: %s", exc)


def _h(token: str) -> str:
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


def _pruned(table) -> dict:
    now = time.time()
    return {k: v for k, v in (table or {}).items() if isinstance(v, (int, float)) and v > now}


def is_local(client_host: str, headers) -> bool:
    """Did this request come straight from this PC to 127.0.0.1, with nothing in between?

    A tunnel or reverse proxy runs ON this PC, so the socket's peer address is 127.0.0.1 for
    outside traffic too - the peer address alone proves nothing. What a forwarder cannot hide
    is that it forwarded: it adds forwarding headers and passes the public Host through."""
    if (client_host or "") not in ("127.0.0.1", "::1"):
        return False
    try:
        names = {str(k).lower() for k in headers.keys()}
    except Exception:
        return False
    if any(h in names for h in _FORWARD_HEADERS):
        return False
    host = str(headers.get("host") or "").strip().lower()
    if host.startswith("["):                       # [::1]:7878
        host = host.split("]")[0].lstrip("[")
    elif host.count(":") == 1:
        host = host.rsplit(":", 1)[0]
    return host in ("127.0.0.1", "localhost", "::1", "")


def state() -> dict:
    """{'enabled': bool, 'url': str, 'sessions': n} - nothing secret."""
    with _lock:
        d = _load()
        return {"enabled": bool(d.get("enabled")), "url": str(d.get("url") or ""),
                "sessions": len(_pruned(d.get("sessions")))}


def set_enabled(on: bool) -> dict:
    with _lock:
        d = _load()
        if on:
            d["enabled"] = True
        else:
            d = {"enabled": False}                 # forget the address, links and sessions
        _save(d)
    log.info("Phone access turned %s", "ON" if on else "OFF (all links and sessions forgotten)")
    return state()


def set_url(url: str) -> bool:
    """Record the public address the dashboard is reachable at (a tunnel's https URL)."""
    url = (url or "").strip().rstrip("/")
    if not _URL_RE.match(url):
        return False
    with _lock:
        d = _load()
        if not d.get("enabled"):
            return False
        if d.get("url") != url:
            d["sessions"] = {}                     # a cookie for the old address is dead anyway
        d["url"] = url
        _save(d)
    log.info("Phone access address set")
    return True


def new_link() -> str | None:
    """A one-time sign-in link for the owner, or None when phone access is off / has no address."""
    with _lock:
        d = _load()
        if not d.get("enabled") or not d.get("url"):
            return None
        token = secrets.token_urlsafe(32)
        links = _pruned(d.get("links"))
        links[_h(token)] = time.time() + LINK_TTL_S
        d["links"] = links
        _save(d)
        return f"{d['url']}/?t={token}"


def link_is_live(token: str) -> bool:
    """Is this an unused, unexpired link token? Checking does NOT use it up."""
    if not _TOKEN_RE.match(token or ""):
        return False
    with _lock:
        d = _load()
        return bool(d.get("enabled")) and _h(token) in _pruned(d.get("links"))


def redeem(token: str) -> str | None:
    """Trade a one-time link token for a session token. The link is gone afterwards."""
    if not _TOKEN_RE.match(token or ""):
        return None
    with _lock:
        d = _load()
        links = _pruned(d.get("links"))
        if not d.get("enabled") or _h(token) not in links:
            return None
        del links[_h(token)]
        session = secrets.token_urlsafe(32)
        sessions = _pruned(d.get("sessions"))
        sessions[_h(session)] = time.time() + SESSION_TTL_S
        d["links"], d["sessions"] = links, sessions
        _save(d)
    log.info("Phone access: a device signed in with a one-time link")
    return session


def session_ok(token: str) -> bool:
    if not _TOKEN_RE.match(token or ""):
        return False
    with _lock:
        d = _load()
        return bool(d.get("enabled")) and _h(token) in _pruned(d.get("sessions"))


_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex"><title>Web Watcher</title>
<style>body{margin:0;background:#0f1117;color:#e2e8f0;font-family:system-ui,sans-serif;
display:flex;min-height:100vh;align-items:center;justify-content:center;text-align:center}
main{padding:28px;max-width:360px}h1{font-size:22px;margin:0 0 10px}
p{color:#8892a4;font-size:15px;line-height:1.5;margin:0 0 22px}
button{background:#60a5fa;color:#0f1117;border:0;border-radius:10px;padding:14px 22px;
font-size:17px;font-weight:600;width:100%%}</style></head><body><main>%s</main></body></html>"""

SIGNED_OUT_HTML = _PAGE % (
    "<h1>Web Watcher</h1><p>This device isn't signed in. In Telegram, send the Web Watcher "
    "bot the words <b>dashboard link</b> and open the link it sends you.</p>")
EXPIRED_HTML = _PAGE % (
    "<h1>That link has expired</h1><p>Links work once, for 15 minutes. In Telegram, send the "
    "Web Watcher bot the words <b>dashboard link</b> for a fresh one.</p>")


def open_html(token: str) -> str:
    """The page a one-time link shows: one button. Signing in takes a press (a POST), so a
    chat app's link preview - which only loads the page - can never use the link up."""
    if not _TOKEN_RE.match(token or ""):
        return EXPIRED_HTML
    return _PAGE % (
        "<h1>Web Watcher</h1><p>Open your dashboard on this device. It stays signed in "
        "for 30 days.</p>"
        f'<form method="post" action="{OPEN_PATH}"><input type="hidden" name="t" value="{token}">'
        "<button type=\"submit\">Open my dashboard</button></form>")
