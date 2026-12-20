#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 Edward Konetzko (konetzed)
"""Discover UniFi Protect cameras and their RTSP stream URLs. Read-only (GET only).

Reads the API key from ~/.config/pi-view/api-key, never prints it, and masks stream
paths in the output. Full URLs go to ~/.config/pi-view/streams.json (mode 600).
Requests are spaced out and 429 replies are retried with a back-off, because the
console rate-limits a burst of per-camera lookups.
"""
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse

CONF = os.path.expanduser("~/.config/pi-view")
KEY_FILE = f"{CONF}/api-key"
OUT_FILE = f"{CONF}/streams.json"

if len(sys.argv) > 1:
    HOST = sys.argv[1]
else:
    try:
        with open(f"{CONF}/config.json") as f:
            HOST = json.load(f)["console"]
    except (OSError, ValueError, KeyError):
        sys.exit("usage: discover.py <console-address>  (or set \"console\" in config.json)")
BASE = f"https://{HOST}/proxy/protect/integration/v1"
PAUSE = 1.5  # seconds between per-camera requests

with open(KEY_FILE) as f:
    KEY = f.read().strip()

# The console uses a self-signed certificate; this is a LAN-only call to a fixed address.
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE


def get(path):
    """GET a JSON document, retrying on 429. Returns (status, parsed-or-None)."""
    delay = 5
    for attempt in range(5):
        req = urllib.request.Request(
            BASE + path, headers={"X-API-Key": KEY, "Accept": "application/json"}
        )
        try:
            with urllib.request.urlopen(req, context=CTX, timeout=15) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 4:
                wait = int(e.headers.get("Retry-After", delay))
                print(f"  (429 on {path.split('/')[-1]}, waiting {wait}s)", file=sys.stderr)
                time.sleep(wait)
                delay *= 2
                continue
            return e.code, None
        except Exception as e:  # network error, bad JSON
            return 0, str(type(e).__name__)
    return 429, None


def plain_url(url):
    """rtsps://host:7441/token?enableSrtp -> rtsp://host:7447/token (the plain port)."""
    path = urlparse(url).path
    return f"rtsp://{HOST}:7447{path}"


def mask(url):
    p = urlparse(url)
    tok = p.path.lstrip("/")
    return f"{p.scheme}://{p.hostname}:{p.port}/{tok[:4]}***"


status, cams = get("/cameras")
if status != 200 or not isinstance(cams, list):
    sys.exit(f"camera list failed: HTTP {status}")

cams = sorted(cams, key=lambda c: (c.get("name") or "").lower())
result = []
print(f"{len(cams)} cameras on the console\n")
print(f"{'camera':<26} {'state':<13} {'streams on':<18} medium/low URL (masked)")
for c in cams:
    name = c.get("name") or "Camera"
    state = c.get("state", "?")
    entry = {"id": c["id"], "name": name, "state": state, "streams": {}}
    qualities, shown = [], ""
    if state == "CONNECTED":
        time.sleep(PAUSE)
        code, body = get(f"/cameras/{c['id']}/rtsps-stream")
        if code == 200 and isinstance(body, dict):
            for q in ("high", "medium", "low"):
                u = body.get(q)
                if u:
                    entry["streams"][q] = plain_url(u)
                    qualities.append(q)
            pick = entry["streams"].get("medium") or entry["streams"].get("low")
            shown = mask(pick) if pick else ""
        else:
            qualities = [f"lookup failed (HTTP {code})"]
    result.append(entry)
    print(f"{name[:25]:<26} {state:<13} {','.join(qualities) or 'none':<18} {shown}")

fd = os.open(OUT_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
os.fchmod(fd, 0o600)  # also when the file already existed with wider permissions
with os.fdopen(fd, "w") as f:
    json.dump({"host": HOST, "cameras": result}, f, indent=1)
ok = sum(1 for e in result if e["streams"])
print(f"\nwrote {OUT_FILE} (mode 600): {ok} cameras with at least one stream")
