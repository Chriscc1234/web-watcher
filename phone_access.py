"""Put the Web Watcher dashboard on your phone.

Run this on the PC (double-click "Phone access.cmd"). It:
  1. turns phone access ON in the running app,
  2. opens a Cloudflare quick tunnel to the dashboard (https, no router changes),
  3. tells the app the tunnel's address - the app then sends a one-time sign-in link to the
     owner's Telegram chat.
Close this window (or press Ctrl+C) to take the dashboard off the internet again; phone
access is turned OFF and every signed-in device is forgotten.

Nothing here can be reached without that link: see web_watcher/remote_access.py.
The tunnel's address changes every time this is started, so a new link is sent each time.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import urllib.request

APP = "http://127.0.0.1:7878"
CLOUDFLARED = r"C:\AI_Workspace\tools\cloudflared\cloudflared.exe"
URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")


def call(path: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(APP + path, data=data,
                                 headers={"Content-Type": "application/json"} if data else {})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def main() -> int:
    try:
        version = call("/api/health").get("version")
    except Exception:
        print("Web Watcher isn't running. Start it first, then run this again.")
        return 1
    print(f"Web Watcher {version} is running. Turning phone access on...")
    call("/api/remote", {"enabled": True})
    proc = subprocess.Popen(
        [CLOUDFLARED, "tunnel", "--no-autoupdate", "--url", APP],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
        errors="replace")
    announced = False
    try:
        for line in proc.stdout:                    # cloudflared logs to this stream
            if not announced:
                m = URL_RE.search(line)
                if m:
                    announced = True
                    try:
                        sent = call("/api/remote/url", {"url": m.group(0)}).get("sent")
                    except Exception as exc:
                        sent = False
                        print(f"Could not tell the app the address: {exc}")
                    print()
                    print("Phone access is ON.")
                    print("A sign-in link was sent to your Telegram." if sent else
                          "The link could NOT be sent to Telegram - say \"dashboard link\" to the bot.")
                    print("Leave this window open. Close it to turn phone access off.")
                    print()
            elif "ERR" in line or "error" in line.lower():
                print(line.rstrip())
    except KeyboardInterrupt:
        pass
    finally:
        try:
            proc.terminate()
        except Exception:
            pass
        try:
            call("/api/remote", {"enabled": False})
            print("Phone access is OFF.")
        except Exception:
            print("Could not reach the app to turn phone access off (it may be closed).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
