#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 Edward Konetzko (konetzed)
"""Discover UniFi Protect cameras and their RTSP stream URLs. Read-only (GET only).

Reads the API key from ~/.config/pi-view/api-key (or PI_VIEW_KEY, for one not saved yet), never prints it, and masks stream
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

SHAPES_ONLY = "--shapes" in sys.argv  # only add missing picture sizes to the cameras already found
ARGS = [a for a in sys.argv[1:] if a != "--shapes"]
if ARGS:
    HOST = ARGS[0]
else:
    try:
        with open(f"{CONF}/config.json") as f:
            HOST = json.load(f)["console"]
    except (OSError, ValueError, KeyError):
        sys.exit("usage: discover.py <console-address>  (or set \"console\" in config.json)")
BASE = f"https://{HOST}/proxy/protect/integration/v1"
PAUSE = 1.5  # seconds between per-camera requests

# A key that is being tried for the first time comes in the environment, so that it is saved only once it has worked.
KEY = os.environ.get("PI_VIEW_KEY", "").strip()
if not KEY:
    with open(KEY_FILE) as f:
        KEY = f.read().strip()

# The console uses a self-signed certificate; this is a LAN-only call to a fixed address.
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """The API key travels in a header, and a redirect would carry it to wherever it points. The console answers
    these calls itself; anything else is refused (and arrives as an HTTP 3xx error)."""
    def redirect_request(self, *args, **kwargs):
        return None


OPENER = urllib.request.build_opener(urllib.request.HTTPSHandler(context=CTX), NoRedirect)


def get(path, raw=False):
    """GET a JSON document (or bytes), retrying on 429. Returns (status, content-or-None)."""
    delay = 5
    for attempt in range(5):
        req = urllib.request.Request(
            BASE + path, headers={"X-API-Key": KEY, "Accept": "application/json"}
        )
        try:
            with OPENER.open(req, timeout=15) as r:
                return r.status, r.read() if raw else json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 4:
                try:
                    wait = min(int(e.headers.get("Retry-After", delay)), 120)
                except ValueError:
                    wait = delay
                print(f"  (429 on {path.split('/')[-1]}, waiting {wait}s)", file=sys.stderr)
                time.sleep(wait)
                delay *= 2
                continue
            return e.code, None
        except Exception as e:  # network error, bad JSON
            return 0, str(type(e).__name__)
    return 429, None


def jpeg_size(data):
    """(width, height) from a JPEG's frame header, or None."""
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xC0, 0xC1, 0xC2):
            return int.from_bytes(data[i + 7:i + 9], "big"), int.from_bytes(data[i + 5:i + 7], "big")
        if marker == 0xFF or 0xD0 <= marker <= 0xD9:
            i += 1 if marker == 0xFF else 2
        else:
            i += 2 + int.from_bytes(data[i + 2:i + 4], "big")
    return None


def size_of(camera_id):
    """The shape of a camera's picture, from one snapshot that is not kept."""
    time.sleep(PAUSE)
    code, data = get(f"/cameras/{camera_id}/snapshot", raw=True)
    size = jpeg_size(data) if code == 200 and isinstance(data, bytes) else None
    return list(size) if size and all(size) else None


def save(document):
    tmp = OUT_FILE + ".tmp"  # written beside the file and moved into place, so a power cut cannot leave half a file
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(document, f, indent=1)
    os.replace(tmp, OUT_FILE)


def plain_url(url):
    """rtsps://host:7441/token?enableSrtp -> rtsp://host:7447/token (the plain port)."""
    path = urlparse(url).path
    return f"rtsp://{HOST}:7447{path}"


def mask(url):
    p = urlparse(url)
    tok = p.path.lstrip("/")
    return f"{p.scheme}://{p.hostname}:{p.port}/{tok[:4]}***"


if SHAPES_ONLY:
    with open(OUT_FILE) as f:
        known = json.load(f)["cameras"]
    sizes = {c["id"]: size_of(c["id"]) for c in known if c.get("streams") and not c.get("size")}
    with open(OUT_FILE) as f:  # read again: the streams may have been looked up meanwhile
        document = json.load(f)
    for c in document["cameras"]:
        if sizes.get(c["id"]):
            c["size"] = sizes[c["id"]]
    save(document)
    sys.exit(0)

status, cams = get("/cameras")
if status != 200 or not isinstance(cams, list):
    sys.exit(f"camera list failed: HTTP {status}")

previous = {}  # what was found for this same console before, for a camera that is offline now
try:
    with open(OUT_FILE) as f:
        earlier = json.load(f)
    if earlier.get("host") == HOST:
        previous = {c["id"]: c for c in earlier["cameras"] if c.get("streams")}
except (OSError, ValueError, KeyError, TypeError, AttributeError):
    pass

# a camera that has no id, or no text for a name, is not one that can be used
cams = [c for c in cams if isinstance(c, dict) and c.get("id") and isinstance(c.get("name") or "Camera", str)]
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
            size = size_of(c["id"]) if qualities else None
            if size:
                entry["size"] = size
        else:
            qualities = [f"lookup failed (HTTP {code})"]
    if not entry["streams"] and c["id"] in previous:  # offline now: keep what was known, so the wall can still start
        entry["streams"] = previous[c["id"]]["streams"]
        if previous[c["id"]].get("size"):
            entry["size"] = previous[c["id"]]["size"]
        qualities = ["kept from before"]
    result.append(entry)
    print(f"{name[:25]:<26} {state:<13} {','.join(qualities) or 'none':<18} {shown}")

ok = sum(1 for e in result if e["streams"])
if ok == 0:  # leave what was saved as it was
    sys.exit("no cameras with streams were found")
save({"host": HOST, "cameras": result})
print(f"\nwrote {OUT_FILE} (mode 600): {ok} cameras with at least one stream")
