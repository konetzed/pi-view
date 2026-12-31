#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 Edward Konetzko (konetzed)
"""pi-view's setup and status web page, on port 8080.

A browser is let in by typing the six-digit code that this program puts on the TV. The page is meant for your
home network: it speaks plain HTTP. It never sends the API key or a stream address to a browser.

  web.py                 serve the page (what the pi-view-web service does)
  web.py code            print a one-time pairing code, for when you cannot see the TV
  web.py layouts         list the saved layouts
  web.py layout NAME     switch the wall to a saved layout
  web.py quality [NAME low|medium|high|auto]   show, or set, which stream each camera uses
  web.py backup [FILE] [--with-key]   save the settings to a file (the API key only with --with-key)
  web.py restore FILE [--yes]         put a backup back and restart the wall
  web.py pairings        list the paired browsers
  web.py unpair ID|all   remove one of them, or all
"""
import contextlib
import hashlib
import hmac
import importlib.util
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
RT = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
CONF = f"{HOME}/.config/pi-view"
STATE = f"{HOME}/.local/state/pi-view"
UNITS = f"{HOME}/.config/systemd/user"
CONFIG = f"{CONF}/config.json"
KEY = f"{CONF}/api-key"
STREAMS = f"{CONF}/streams.json"
SESSIONS = f"{CONF}/sessions.json"
SHELL_CODE = f"{STATE}/pair-code"  # the one-time code from "web.py code"
PORT = int(os.environ.get("PI_VIEW_PORT", "8080"))

CONSOLE = r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}"  # an address for UniFi Protect
KEY_CHARS = r"[\x21-\x7e]{8,200}"  # what an API key may look like
TIME = r"([01]\d|2[0-3]):[0-5]\d"  # a time of day for the TV schedule
LAYOUT_TILES = {"1": 1, "4": 4, "6": 6, "9": 9, "16": 16}  # the shapes are in tiles.py and web/index.html
NAME_MAX = 40  # longest name for a saved layout
MAX_SAVED = 30  # most saved layouts
TV_NOW = {"on": "on", "off": "off", "input": "input", "check": "status"}  # the page's buttons, and the tv.py command each runs
TV_WAIT = 240  # seconds a TV command may take: turning it on retries for about a minute
TV_BUSY = {"on": "Turning the TV on. This takes a little while.", "off": "Putting the TV in standby.",
           "input": "Switching the TV to this Pi.", "check": "Asking the TV."}
QUALITIES = ("low", "medium", "high")  # the streams a camera can be set to; anything else is Auto
CODE_LIFE = 600  # seconds a pairing code works
SHOW_FOR = 120  # seconds the code stays on a set-up TV after someone asks for it
LOOKUP_TIMEOUT = float(os.environ.get("PI_VIEW_LOOKUP_TIMEOUT", "300"))  # seconds a camera lookup may take
SHOW_EVERY = 600  # a wall that is set up is covered by the code at most once in this many seconds
WAIT_FIRST, WAIT_MOST = 30, 3600  # seconds to wait after the first round of wrong codes, doubling up to the most
TRIES = 5  # wrong codes before a new one is made
BACKUP_MAX = 200000  # bytes: the biggest file taken as a backup
BACKUP_KEYS = ("console", "screen", "layout", "grid", "cameras", "fit", "cec_device", "cec_address", "savedLayouts",
               "stopWhenTvOff", "autoRestart", "quality")  # the settings in config.json that a backup holds
KEEP_IF_ABSENT = ("console", "screen", "cec_device", "cec_address")  # a backup without these leaves them as they are


def padded(tiles, n):
    """A tile list made exactly n long, with "" for an empty tile."""
    return (list(tiles) + [""] * n)[:n]


class Problem(Exception):
    """Something to tell the person using the page."""


def parse_backup(data):
    """What a backup file holds, checked and cleaned. Anything that is not understood is refused, never guessed at."""
    bad = Problem("That is not a pi-view backup.")
    version = data.get("pi-view-backup") if isinstance(data, dict) else None
    if not isinstance(version, int) or isinstance(version, bool):
        raise bad
    if version != 1:
        raise Problem("That backup is from a newer pi-view. Upgrade this Pi first.")
    raw = data.get("settings")
    if not isinstance(raw, dict):
        raise bad

    def text(v, most):
        return isinstance(v, str) and len(v) <= most and v.isprintable()

    def names(v):  # a list of camera names, where "" is an empty tile
        return isinstance(v, list) and len(v) <= 16 and all(text(n, 100) for n in v)

    def numbers(v, low, high):
        return (isinstance(v, list) and len(v) == 2
                and all(isinstance(n, int) and not isinstance(n, bool) and low <= n <= high for n in v))

    checks = {
        "console": lambda v: isinstance(v, str) and re.fullmatch(CONSOLE, v),
        "screen": lambda v: numbers(v, 100, 10000),
        "layout": lambda v: isinstance(v, str) and v in LAYOUT_TILES,
        "grid": lambda v: numbers(v, 1, 4),
        "cameras": names,
        "fit": names,
        "cec_device": lambda v: isinstance(v, str) and re.fullmatch(r"/dev/cec\d{1,2}", v),
        "cec_address": lambda v: isinstance(v, str) and re.fullmatch(r"\d{1,2}(\.\d{1,2}){3}", v),
        "stopWhenTvOff": lambda v: isinstance(v, bool),
        "autoRestart": lambda v: isinstance(v, bool),
        "quality": lambda v: isinstance(v, dict) and len(v) <= 64 and all(
            text(k, NAME_MAX) and k and v[k] in QUALITIES for k in v),
    }
    settings = {}
    for key in BACKUP_KEYS:
        if key == "savedLayouts" or key not in raw:
            continue
        if not checks[key](raw[key]):
            raise Problem(f"The backup holds a setting that does not look right ({key}).")
        settings[key] = raw[key]
    if "cameras" in settings and "layout" in settings:
        if len(settings["cameras"]) > LAYOUT_TILES[settings["layout"]]:
            raise Problem("The backup holds a setting that does not look right (cameras).")
        settings["cameras"] = padded(settings["cameras"], LAYOUT_TILES[settings["layout"]])
    if "savedLayouts" in raw:
        saved = raw["savedLayouts"]
        if not isinstance(saved, list) or len(saved) > MAX_SAVED:
            raise Problem("The backup holds a setting that does not look right (savedLayouts).")
        settings["savedLayouts"] = []
        for p in saved:
            if not (isinstance(p, dict) and text(p.get("name"), NAME_MAX) and p["name"] and str(p.get("layout")) in LAYOUT_TILES
                    and names(p.get("tiles")) and names(p.get("fit", []))
                    and len(p["tiles"]) <= LAYOUT_TILES[str(p["layout"])]):
                raise Problem("The backup holds a setting that does not look right (savedLayouts).")
            settings["savedLayouts"].append({"name": p["name"], "layout": str(p["layout"]),
                                             "tiles": padded(p["tiles"], LAYOUT_TILES[str(p["layout"])]),
                                             "fit": sorted(set(p.get("fit", [])))})
    tv = data.get("tv", {})
    if not isinstance(tv, dict) or not isinstance(tv.get("enabled", False), bool):
        raise Problem("The backup holds a setting that does not look right (tv).")
    tv = {"enabled": tv.get("enabled", False), "off": tv.get("off", ""), "on": tv.get("on", "")}
    if tv["enabled"] and not (re.fullmatch(TIME, str(tv["off"])) and re.fullmatch(TIME, str(tv["on"]))
                              and tv["off"] != tv["on"]):
        raise Problem("The backup holds a setting that does not look right (tv).")
    key = data.get("apiKey")
    if key is not None and not (isinstance(key, str) and re.fullmatch(KEY_CHARS, key)):
        raise Problem("The API key in the backup does not look right.")
    made, version = data.get("made", ""), data.get("version", "")  # each read once: a missing one is simply blank
    return {"settings": settings, "tv": tv, "key": key,
            "made": made[:20] if text(made, 20) else "", "version": version[:20] if text(version, 20) else ""}


def lookup_message(stderr, console):
    """What went wrong with a camera lookup, from what discover.py said."""
    if "HTTP 401" in stderr or "HTTP 403" in stderr:
        return "UniFi Protect did not accept that API key."
    if "HTTP 0" in stderr:
        return f"Could not reach UniFi Protect at {console}."
    return "No cameras with streams were found there."


def read_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_private(path, text):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(path + ".tmp", path)


def systemctl(*args):
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=60)


def addresses():
    """This Pi's IPv4 addresses, then its .local name, as URLs."""
    ips = []
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        out = subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=10).stdout
        ips = [a for a in out.split() if re.fullmatch(r"\d+(\.\d+){3}", a)]
    return [f"http://{a}:{PORT}" for a in ips], f"http://{socket.gethostname()}.local:{PORT}"


def configured():
    return bool(read_json(CONFIG, {}).get("cameras")) and os.path.exists(STREAMS)


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def sessions():
    """The paired browsers: {token digest: what is known about it}."""
    data = read_json(SESSIONS, {})
    if isinstance(data, list):  # as 0.3.0 kept them
        data = dict.fromkeys(data, {})
    return data if isinstance(data, dict) else {}


def same(given, code):
    return bool(code) and hmac.compare_digest(given.encode(), str(code).encode())


class Pairing:
    """The code on the TV, and the browsers that have typed it."""

    clock = staticmethod(time.time)  # the tests move it

    def __init__(self):
        self.lock = threading.Lock()
        self.code, self.made, self.wrong, self.wait_until, self.rounds = "", 0.0, 0, 0.0, 0
        self.show_until = self.show_next = 0.0

    def current(self):
        with self.lock:
            if not self.code or self.clock() - self.made > CODE_LIFE:
                self._new()
            return self.code

    def _new(self):
        self.code, self.made, self.wrong = f"{secrets.randbelow(10**6):06d}", self.clock(), 0

    def pair(self, code, who=None):
        """Return a new session token if the code is right: the one on the TV, or one from the command line."""
        right = self.current()
        given = str(code).replace(" ", "")
        with self.lock:
            if self.clock() < self.wait_until:
                left = int(self.wait_until - self.clock()) + 1
                wait = f"{left} seconds" if left < 90 else f"{(left + 59) // 60} minutes"
                raise Problem(f"Too many wrong codes. Wait {wait}, then use the new code on the TV.")
            shell = read_json(SHELL_CODE, {})
            from_shell = shell.get("until", 0) > self.clock() and same(given, shell.get("code"))
            if not from_shell and not same(given, right):
                self.wrong += 1
                if self.wrong >= TRIES:
                    self._new()
                    # each round of wrong codes makes the wait twice as long, so guessing gets nowhere
                    self.wait_until = self.clock() + min(WAIT_FIRST * 2 ** self.rounds, WAIT_MOST)
                    self.rounds += 1
                    with contextlib.suppress(OSError):
                        os.remove(SHELL_CODE)
                raise Problem("That is not the code.")
            self.rounds = 0
            token = secrets.token_urlsafe(32)
            known = sessions()
            known[digest(token)] = {"paired": int(self.clock()), **(who or {})}
            write_private(SESSIONS, json.dumps(known, indent=1))
            if from_shell:  # each code lets one browser in
                with contextlib.suppress(OSError):
                    os.remove(SHELL_CODE)
            else:
                self._new()
                self.show_until = 0
            return token

    def show(self):
        """Put the code on the TV for a while. A wall that is set up is covered at most once in ten minutes."""
        with self.lock:
            now = self.clock()
            if now < self.show_until:
                return
            if configured() and now < self.show_next:
                raise Problem("The code was on the TV a few minutes ago. Wait a little, then ask again.")
            self.show_until, self.show_next = now + SHOW_FOR, now + SHOW_EVERY

    def known(self, token):
        return bool(token) and digest(token) in sessions()  # read each time, so "unpair" works at once


class TvScreen:
    """Puts the address and pairing code on the TV while they are needed."""

    def __init__(self, pairing):
        self.pairing, self.player, self.text = pairing, None, None

    def message(self):
        ips, name = addresses()
        code = self.pairing.current()
        lines = ["pi-view", "", "On your phone or computer, open", *(ips or ["(no network yet)"])]
        lines += [f"or, on the same network as this screen, {name}", "", "and enter this code", f"{code[:3]} {code[3:]}"]
        return "\n".join(lines)

    def update(self):
        wanted = not configured() or time.time() < self.pairing.show_until
        socket_name = next((n for n in sorted(os.listdir(RT)) if n.startswith("wayland-") and not n.endswith(".lock")),
                           None) if os.path.isdir(RT) else None
        text = self.message() if wanted and socket_name else None
        if self.player and self.player.poll() is not None:
            self.player, self.text = None, None
        if text == self.text:
            return
        self.hide()
        if text:
            self.player = subprocess.Popen(
                ["mpv", "av://lavfi:color=c=black:s=1920x1080:r=1", "--no-config", "--no-terminal", "--fullscreen",
                 "--no-osc", "--no-input-default-bindings", "--wayland-app-id=pi-view-setup", "--title=pi-view-setup",
                 "--osd-level=1", "--osd-align-x=center", "--osd-align-y=center", "--osd-font-size=38",
                 f"--osd-msg1={text}"],
                env=dict(os.environ, XDG_RUNTIME_DIR=RT, WAYLAND_DISPLAY=socket_name),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.text = text

    def hide(self):
        if self.player:
            self.player.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                self.player.wait(5)
        self.player, self.text = None, None

    def run(self):
        while True:
            try:
                self.update()
            except Exception as e:  # keep the page working even if the screen cannot be drawn
                print(f"setup screen: {type(e).__name__}: {e}", file=sys.stderr)
            time.sleep(2)


def learn_shapes():
    """After an upgrade, find the picture sizes of cameras that were looked up before they were recorded."""
    time.sleep(3)
    cameras = read_json(STREAMS, {}).get("cameras", [])
    if os.path.exists(KEY) and any(c.get("streams") and not c.get("size") for c in cameras):
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run([sys.executable, "-I", f"{HERE}/discover.py", "--shapes"], capture_output=True, timeout=300)


SIBLINGS = {}  # update.py and debug.py, each loaded once (an upgrade restarts this server, so they cannot go stale)


def sibling(name, file):
    """A script that sits beside this one (scripts run isolated, so it cannot simply be imported)."""
    if name not in SIBLINGS:
        spec = importlib.util.spec_from_file_location(name, f"{HERE}/{file}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        SIBLINGS[name] = module
    return SIBLINGS[name]


def updater():
    return sibling("pi_view_update", "update.py")


def debugger():
    return sibling("pi_view_debug", "debug.py")


def number(version):
    """(0, 3, 1) for "v0.3.1" or "0.3.1", None for anything else."""
    m = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", version or "")
    return tuple(map(int, m.groups())) if m else None


def changes(since, version):
    """The CHANGELOG lines for every release after "since", up to the installed one."""
    low, high = number(since), number(version)
    lines, wanted = [], False
    if low and high:
        with contextlib.suppress(OSError), open(f"{HERE}/CHANGELOG.md", encoding="utf-8") as f:
            for line in f:
                if line.startswith("## "):
                    entry = number(line[3:].strip())
                    wanted = bool(entry) and low < entry <= high
                elif wanted and line.startswith("- "):
                    lines.append(line[2:].strip())
    return lines


def why(error):
    """Words for a failed look at GitHub."""
    if isinstance(error, urllib.error.HTTPError):
        if error.code in (403, 429) and error.headers.get("x-ratelimit-remaining") == "0":
            reset = error.headers.get("x-ratelimit-reset", "")
            after = f" Try again after {time.strftime('%H:%M', time.localtime(int(reset) + 59))}." if reset.isdigit() else ""
            return f"GitHub allows only so many checks an hour from your network.{after}"
        return f"GitHub answered with error {error.code}."
    return "Could not reach GitHub. Is the Pi online?"


class Wall:
    """Everything the page can read or change."""

    def __init__(self):
        self.lock = threading.Lock()  # one change at a time
        self.cache = {}
        self.cache_lock = threading.Lock()  # polls that arrive together must not all do the slow work
        self.cache_locks = {}
        self.tv_lock = threading.Lock()
        self.tv_job = {"busy": "", "result": "", "ok": True}  # the TV button that is working now, or the last one's result

    def cached(self, name, life, work):
        value, at = self.cache.get(name, (None, 0))
        if time.time() - at <= life:
            return value
        with self.cache_lock:
            lock = self.cache_locks.setdefault(name, threading.Lock())
        with lock:  # the first one does the work; the others wait for it and use what it found
            value, at = self.cache.get(name, (None, 0))
            if time.time() - at > life:
                value = work()
                self.cache[name] = (value, time.time())
            return value

    # ---- reading

    def cameras(self):
        out = []
        for c in read_json(STREAMS, {}).get("cameras", []):
            shape = None  # width over height, only when it differs from the tiles' 16:9
            with contextlib.suppress(KeyError, TypeError, ValueError, ZeroDivisionError):
                w, h = c["size"]
                if abs(w / h - 16 / 9) > 0.02:
                    shape = round(w / h, 3)
            streams = c.get("streams") if isinstance(c.get("streams"), dict) else {}
            out.append({"name": c.get("name", "").strip(), "usable": bool(streams), "shape": shape,
                        "qualities": [q for q in QUALITIES if streams.get(q)]})
        return out

    def timers(self):
        times = {}
        for which in ("off", "on"):
            text = ""
            for path in (f"{UNITS}/pi-view-tv-{which}.timer", f"{HERE}/systemd/pi-view-tv-{which}.timer"):
                with contextlib.suppress(OSError), open(path) as f:
                    text = f.read()
                    break
            m = re.search(r"OnCalendar=\S+ (\d\d:\d\d)", text)
            times[which] = m.group(1) if m else ""
        times["enabled"] = systemctl("is-enabled", "pi-view-tv-off.timer").stdout.strip() == "enabled"
        times["stopCameras"] = read_json(CONFIG, {}).get("stopWhenTvOff") is True
        return times

    def playing(self):
        def look():
            r = subprocess.run([sys.executable, "-I", f"{HERE}/tiles.py", "health"], capture_output=True, text=True,
                               timeout=60)
            m = re.search(r"playing (\d+) of (\d+)", r.stdout)
            return [int(m.group(1)), int(m.group(2))] if m else None

        return self.cached("playing", 10, look)

    def status(self):
        temp = None
        with contextlib.suppress(OSError, ValueError), open("/sys/class/thermal/thermal_zone0/temp") as f:
            temp = round(int(f.read()) / 1000)
        drops = 0
        with contextlib.suppress(OSError), open(f"{STATE}/drops.log", "rb") as f:
            today = time.strftime("%F").encode()
            f.seek(max(0, f.seek(0, os.SEEK_END) - 1048576))  # the end of it: a day is far less than that
            drops = sum(line.startswith(today) and b" GROUP " not in line[:30] for line in f)  # one tile each, not the notes
        up = updater()

        def newest():
            try:
                return up.latest_tag(), ""
            except Exception as e:
                return None, why(e)

        latest, check_error = self.cached("latest", 300, newest)
        version = up.version_of(HERE)
        previous = os.path.realpath(up.PREVIOUS) if os.path.islink(up.PREVIOUS) else None
        log = ""
        with contextlib.suppress(OSError), open(f"{STATE}/update.log") as f:
            log = f.read()[-600:]
        return {
            "running": systemctl("is-active", "pi-view.service").stdout.strip() == "active",
            "playing": self.playing(),
            "temp": temp,
            "drops": drops,
            "tvOff": os.path.exists(f"{STATE}/tv-off"),
            # whether the Pi sees a screen; a TV that was switched off on purpose may hide from it, so say nothing then
            "display": "?" if os.path.exists(f"{STATE}/tv-off") else debugger().display(),
            "version": version,
            "latest": latest,
            "checkError": check_error,
            # for the notice after an upgrade, which waits until the updater has finished
            "from": up.version_of(previous) if previous else None,
            "changes": changes(up.version_of(previous), version) if previous else [],
            "updating": systemctl("is-active", "pi-view-update.service").stdout.strip() in ("active", "activating"),
            # an earlier version without this page cannot be chosen from it
            "previous": up.version_of(previous) if previous and os.path.exists(f"{previous}/web.py") else None,
            "updateLog": log,
        }

    def problems(self):
        """What pi-view noticed going wrong, newest first, with the name of each saved bundle if it still exists."""
        d = debugger()
        sizes = {b["name"]: b["size"] for b in d.bundle_info()}
        # the newest ten, and any older one that still has a bundle
        listed = [p for i, p in enumerate(reversed(d.shown_problems())) if i < 10 or p.get("bundle") in sizes]
        return [{**{k: p.get(k) for k in ("at", "kind", "summary", "note", "action")},
                 "bundle": p["bundle"] if p.get("bundle") in sizes else None, "size": sizes.get(p.get("bundle"))}
                for p in listed]

    def bundles(self):
        """The bundles' total size, and those that no problem entry stands for."""
        d = debugger()
        found = d.bundle_info()
        taken = {p.get("bundle") for p in d.shown_problems()}
        return {"count": len(found), "total": sum(b["size"] for b in found), "keep": d.KEEP_BUNDLES,
                "others": [b for b in found if b["name"] not in taken]}

    def delete_bundle(self, name):
        if not isinstance(name, str) or not debugger().delete_bundle(name):
            raise Problem("That bundle is gone.")

    def delete_problem(self, at, kind):
        if type(at) is not int or not isinstance(kind, str) or not debugger().delete_problem(at, kind):
            raise Problem("That entry is gone.")

    def clear_bundles(self):
        debugger().delete_all()

    def state(self):
        cfg = read_json(CONFIG, {})
        layout = str(cfg.get("layout") or "")
        if not layout and cfg.get("cameras"):  # a square grid written by hand is one of the layouts
            grid = cfg.get("grid", [3, 3])
            layout = {(1, 1): "1", (2, 2): "4", (3, 3): "9", (4, 4): "16"}.get(tuple(grid), "")
        return {
            "configured": configured(),
            "console": cfg.get("console", ""),
            "hasKey": os.path.exists(KEY),
            "layout": layout,
            "tiles": cfg.get("cameras") or [],
            "fit": cfg.get("fit") or [],
            "quality": {k: v for k, v in (cfg.get("quality") or {}).items() if v in QUALITIES}
            if isinstance(cfg.get("quality"), dict) else {},
            "saved": self.listing(cfg),
            "cameras": self.cameras(),
            "tv": self.timers(),
            "tvNow": self.tv_now_state(cfg),
            "clock": clock(),
            "status": self.status(),
            "problems": self.problems(),
            "bundles": self.bundles(),
            "autoRestart": {"enabled": cfg.get("autoRestart", True) is not False,
                            "allowed": self.cached("may-restart", 60, debugger().can_restart)},
        }

    # ---- changing

    def connect(self, console, key):
        console = re.sub(r"^https?://", "", str(console).strip(), flags=re.IGNORECASE).strip("/")
        if not re.fullmatch(CONSOLE, console):
            raise Problem("Enter the address of UniFi Protect, such as 192.168.1.1.")
        key = str(key).strip()
        cfg = read_json(CONFIG, {})
        old_key = None
        with contextlib.suppress(OSError), open(KEY) as f:
            old_key = f.read().strip()
        if not key:
            if not old_key:
                raise Problem("Enter the API key.")
            if console != cfg.get("console"):  # a saved key only ever goes to the address it was entered for
                raise Problem("The address changed, so enter the API key again.")
            key = old_key
        if not re.fullmatch(KEY_CHARS, key):
            raise Problem("That does not look like an API key.")
        # The key is tried without being saved. Only once it has worked are the key and the address saved together, so a
        # lookup that fails, runs out of time or is cut off never leaves a key beside an address it was not entered for.
        try:
            r = subprocess.run([sys.executable, "-I", f"{HERE}/discover.py", console], capture_output=True, text=True,
                               timeout=LOOKUP_TIMEOUT, env=dict(os.environ, PI_VIEW_KEY=key))
        except subprocess.TimeoutExpired:
            raise Problem("UniFi Protect took too long to answer. Nothing was changed. Try again.")
        if r.returncode != 0 or not any(c["usable"] for c in self.cameras()):
            raise Problem(lookup_message(r.stderr, console))
        write_private(KEY, key + "\n")
        cfg["console"] = console
        write_private(CONFIG, json.dumps(cfg, indent=2))

    def checked(self, layout, tiles, fit):
        """A layout from the page or the config, with problems turned into messages: (layout, tiles, fit)."""
        layout = str(layout)
        if layout not in LAYOUT_TILES:
            raise Problem("Pick one of the layouts.")
        usable = {c["name"] for c in self.cameras() if c["usable"]}
        if not isinstance(tiles, list) or len(tiles) > LAYOUT_TILES[layout]:
            raise Problem("That does not fit the layout.")
        tiles = [str(t) for t in tiles]
        unknown = [t for t in tiles if t and t not in usable]
        if unknown:
            raise Problem(f"No stream for {unknown[0]}. Find the cameras again.")
        if not any(tiles):
            raise Problem("Choose at least one camera.")
        if not isinstance(fit, (list, tuple)):
            raise Problem("That does not fit the layout.")
        return layout, padded(tiles, LAYOUT_TILES[layout]), sorted({str(n) for n in fit} & usable)

    def checked_quality(self, quality):
        """The page's stream choices as {camera: low|medium|high}, or None to leave the saved ones alone."""
        if quality is None:
            return None
        if not isinstance(quality, dict) or len(quality) > 64:
            raise Problem("Those stream choices do not look right.")
        have = {c["name"]: c["qualities"] for c in self.cameras() if c["usable"]}
        out = {}
        for name, value in quality.items():
            if value == "auto":
                continue
            if value not in QUALITIES:
                raise Problem("Choose Auto, Low, Medium or High.")
            if name in have:  # a camera that is gone from Protect keeps nothing
                if value not in have[name]:
                    raise Problem(f"{name} has no {value} stream.")
                out[str(name)] = value
        return out

    def apply(self, layout, tiles, fit, quality=None):
        cfg = read_json(CONFIG, {})
        cfg.update(layout=layout, cameras=tiles, fit=fit)
        if quality is not None:
            if quality:
                cfg["quality"] = quality
            else:
                cfg.pop("quality", None)
        cfg.pop("grid", None)
        write_private(CONFIG, json.dumps(cfg, indent=2))
        with contextlib.suppress(OSError):  # per-tile overrides belong to the old arrangement
            os.replace(f"{STATE}/variants.json", f"{STATE}/variants.json.old")
        self.restart()

    def layout(self, layout, tiles, fit=(), quality=None):
        self.apply(*self.checked(layout, tiles, fit), quality=self.checked_quality(quality))

    def set_quality(self, name, value):
        """Set one camera's stream and restart the wall (the command line's way of what the page does)."""
        found = next((c for c in self.cameras() if c["usable"] and c["name"].lower() == str(name).strip().lower()), None)
        if not found:
            raise Problem(f"No camera called {name} with a stream. See pi-view quality.")
        if value != "auto" and value not in found["qualities"]:
            raise Problem(f"{found['name']} has no {value} stream (it has {', '.join(found['qualities'])}).")
        cfg = read_json(CONFIG, {})
        quality = {k: v for k, v in (cfg.get("quality") if isinstance(cfg.get("quality"), dict) else {}).items()
                   if k != found["name"] and v in QUALITIES}
        if value != "auto":
            quality[found["name"]] = value
        if quality:
            cfg["quality"] = quality
        else:
            cfg.pop("quality", None)
        write_private(CONFIG, json.dumps(cfg, indent=2))
        self.restart()
        return found["name"]

    # ---- saved layouts: a name for a shape, the camera in each tile and Fill or Fit

    def saved(self, cfg):
        """The saved layouts in the config. Anything a hand edit has left malformed is skipped."""
        return [p for p in cfg.get("savedLayouts") or []
                if isinstance(p, dict) and isinstance(p.get("name"), str) and str(p.get("layout")) in LAYOUT_TILES
                and isinstance(p.get("tiles"), list) and isinstance(p.get("fit", []), list)]

    def listing(self, cfg=None):
        cfg = cfg if cfg is not None else read_json(CONFIG, {})
        now_layout = str(cfg.get("layout") or "")
        now_tiles = padded([str(t) for t in cfg.get("cameras") or []], LAYOUT_TILES.get(now_layout, 0))
        now_fit = {str(n) for n in cfg.get("fit") or []} & set(now_tiles)
        usable = {c["name"] for c in self.cameras() if c["usable"]}
        out = []
        for p in self.saved(cfg):
            # a camera that is gone leaves its tile empty when the layout is used, so compare it that way
            tiles = padded([t if t in usable else "" for t in (str(t) for t in p["tiles"])], LAYOUT_TILES[str(p["layout"])])
            fit = {str(n) for n in p.get("fit", [])} & set(tiles)
            out.append({"name": p["name"], "layout": str(p["layout"]), "cameras": len({t for t in tiles if t}),
                        "current": str(p["layout"]) == now_layout and tiles == now_tiles and fit == now_fit})
        return out

    def save_layout(self, name, layout, tiles, fit=()):
        name = " ".join(str(name or "").split())
        if not name or len(name) > NAME_MAX:
            raise Problem(f"Give the layout a name of up to {NAME_MAX} characters.")
        layout, tiles, fit = self.checked(layout, tiles, fit)
        cfg = read_json(CONFIG, {})
        saved = self.saved(cfg)
        entry = {"name": name, "layout": layout, "tiles": tiles, "fit": fit}
        same = [i for i, p in enumerate(saved) if p["name"].casefold() == name.casefold()]
        if same:
            saved[same[0]] = entry  # the same name replaces that layout, where it stands in the list
        elif len(saved) >= MAX_SAVED:
            raise Problem("Delete a saved layout first.")
        else:
            saved.append(entry)
        cfg["savedLayouts"] = saved
        write_private(CONFIG, json.dumps(cfg, indent=2))
        return {"name": name}

    def find_saved(self, cfg, name):
        want = str(name or "").strip().casefold()
        found = [p for p in self.saved(cfg) if p["name"].casefold() == want]
        if not found:
            raise Problem("No saved layout has that name.")
        return found[0]

    def use_layout(self, name):
        found = self.find_saved(read_json(CONFIG, {}), name)
        usable = {c["name"] for c in self.cameras() if c["usable"]}
        wanted = [str(t) for t in found["tiles"]]
        missing = list(dict.fromkeys(t for t in wanted if t and t not in usable))
        tiles = [t if t in usable else "" for t in wanted]
        if not any(tiles):
            raise Problem("None of that layout's cameras are in UniFi Protect now.")
        self.apply(str(found["layout"]), padded(tiles, LAYOUT_TILES[str(found["layout"])]),
                   sorted({str(n) for n in found.get("fit", [])} & usable))
        return {"name": found["name"], "missing": missing}

    def delete_layout(self, name):
        cfg = read_json(CONFIG, {})
        found = self.find_saved(cfg, name)
        cfg["savedLayouts"] = [p for p in self.saved(cfg) if p is not found]
        write_private(CONFIG, json.dumps(cfg, indent=2))

    # ---- backup and restore: the settings in one file, to put back on this Pi or a new one

    def backup(self, with_key=False):
        cfg = read_json(CONFIG, {})
        timers = self.timers()
        settings = {k: cfg[k] for k in BACKUP_KEYS if k in cfg}
        if "savedLayouts" in settings:
            settings["savedLayouts"] = self.saved(cfg)
        out = {"pi-view-backup": 1, "made": time.strftime("%F %H:%M"), "version": updater().version_of(HERE),
               "settings": settings, "tv": {k: timers[k] for k in ("enabled", "off", "on")}}
        if with_key:
            with contextlib.suppress(OSError), open(KEY) as f:
                out["apiKey"] = f.read().strip()
        try:
            parse_backup(json.loads(json.dumps(out)))  # a file that this program writes is one it can read back
        except Problem:
            raise Problem("The settings on this Pi could not be put in a backup. Check config.json for a hand edit.")
        return out

    def restore_check(self, data):
        """What a backup would change, as the page shows it, without changing anything."""
        b = parse_backup(data)
        s, tv = b["settings"], b["tv"]
        cams = [c for c in s.get("cameras", []) if c]
        same = "console" not in s or s["console"] == read_json(CONFIG, {}).get("console")
        return {"made": b["made"], "version": b["version"], "console": s.get("console", ""),
                "wall": {"tiles": LAYOUT_TILES.get(s.get("layout"), 0), "cameras": len(set(cams)),
                         "fit": len(set(s.get("fit", [])) & set(cams))},
                "saved": [p["name"] for p in s.get("savedLayouts", [])],
                "tv": {**tv, "stopCameras": s.get("stopWhenTvOff") is True},
                "key": "in the file" if b["key"] else "kept" if same and os.path.exists(KEY) else "missing"}

    def restore(self, data):
        b = parse_backup(data)
        s, new_key = b["settings"], b["key"]
        cfg = read_json(CONFIG, {})
        old_console = cfg.get("console")
        for k in BACKUP_KEYS:
            if k in s:
                cfg[k] = s[k]
            elif k not in KEEP_IF_ABSENT:
                cfg.pop(k, None)
        write_private(CONFIG, json.dumps(cfg, indent=2))
        if "console" in s and s["console"] != old_console:  # the saved key and stream addresses belong to the old console
            for path in (KEY, STREAMS):
                with contextlib.suppress(OSError):
                    os.remove(path)
        if new_key:
            write_private(KEY, new_key + "\n")
        self.tv(b["tv"]["enabled"], b["tv"]["off"], b["tv"]["on"], s.get("stopWhenTvOff") is True)
        out = {"restarted": False, "needKey": not os.path.exists(KEY), "lookupError": "", "missing": []}
        if cfg.get("console") and os.path.exists(KEY) and (new_key or not os.path.exists(STREAMS)):
            try:
                r = subprocess.run([sys.executable, "-I", f"{HERE}/discover.py", cfg["console"]], capture_output=True,
                                   text=True, timeout=LOOKUP_TIMEOUT)
                if r.returncode != 0:
                    out["lookupError"] = lookup_message(r.stderr, cfg["console"])
            except subprocess.TimeoutExpired:
                out["lookupError"] = "UniFi Protect took too long to answer."
        if configured() and not out["lookupError"] and not cfg.get("layout") and isinstance(cfg.get("grid"), list):
            self.restart()  # a wall set by hand with a grid has no layout to apply: restart it as it was saved
            out["restarted"] = True
        elif configured() and not out["lookupError"] and str(cfg.get("layout")) in LAYOUT_TILES:
            usable = {c["name"] for c in self.cameras() if c["usable"]}
            wanted = [str(t) for t in cfg.get("cameras") or []]
            out["missing"] = list(dict.fromkeys(t for t in wanted if t and t not in usable))
            tiles = [t if t in usable else "" for t in wanted]
            if any(tiles):  # a camera that is gone leaves its tile empty
                self.apply(str(cfg["layout"]), padded(tiles, LAYOUT_TILES[str(cfg["layout"])]),
                           sorted({str(n) for n in cfg.get("fit") or []} & usable))
                out["restarted"] = True
        return out

    def tv(self, enabled, off, on, stop=False):
        timers = ("pi-view-tv-off.timer", "pi-view-tv-on.timer")
        if enabled:
            for value in (off, on):
                if not re.fullmatch(TIME, str(value)):
                    raise Problem("Times look like 22:00.")
            if off == on:
                raise Problem("The off and on times are the same.")
        cfg = read_json(CONFIG, {})
        cfg["stopWhenTvOff"] = bool(stop)  # the wall reads this each second, so no restart is needed
        write_private(CONFIG, json.dumps(cfg, indent=2))
        os.makedirs(UNITS, exist_ok=True)
        for which, value in (("off", off), ("on", on)):
            with open(f"{HERE}/systemd/pi-view-tv-{which}.timer") as f:
                text = f.read()
            path = f"{UNITS}/pi-view-tv-{which}.timer"
            if enabled:
                text = re.sub(r"OnCalendar=.*", f"OnCalendar=*-*-* {value}:00", text)
                text = re.sub(r"Description=.*", f"Description=pi-view: TV {which} at {value}", text)
                with open(path, "w") as f:
                    f.write(text)
        systemctl("daemon-reload")
        if enabled:
            if systemctl("enable", *timers).returncode or systemctl("restart", *timers).returncode:
                raise Problem("The times were saved, but the timers did not start. Run pi-view status on the Pi.")
        else:
            systemctl("disable", "--now", *timers)
            if os.path.exists(f"{STATE}/tv-off"):  # do not leave the TV dark with nothing to wake it
                subprocess.run([sys.executable, "-I", f"{HERE}/tv.py", "on"], capture_output=True, timeout=120)

    # ---- the TV right now: the same CEC commands as the timers, started by a button

    def tv_now_state(self, cfg):
        with self.tv_lock:
            job = dict(self.tv_job)
        address = cfg.get("cec_address")
        address = address if isinstance(address, str) and re.fullmatch(r"\d{1,2}(\.\d{1,2}){3}", address) else "1.0.0.0"
        port = re.fullmatch(r"([1-4])\.0\.0\.0", address)
        return {"busy": job["busy"], "result": job["result"], "ok": job["ok"], "last": last_tv_change(),
                "port": int(port.group(1)) if port else None, "address": address}

    def tv_now(self, action):
        """Start one of the TV buttons. It runs on its own, because turning the TV on can take a minute."""
        if not isinstance(action, str) or action not in TV_NOW:
            raise Problem("Pick Turn on, Turn off, Switch to this Pi or Check.")
        if not shutil.which("cec-ctl"):
            raise Problem("cec-ctl is not installed, so the Pi cannot talk to the TV. Run install.sh again.")
        with self.tv_lock:
            if self.tv_job["busy"]:
                raise Problem("The TV is busy. Wait for it to finish.")
            self.tv_job = {"busy": action, "result": "", "ok": True}
        threading.Thread(target=self.tv_run, args=(action,), daemon=True).start()

    def tv_run(self, action):
        ok, result = True, ""
        try:
            r = subprocess.run([sys.executable, "-I", f"{HERE}/tv.py", TV_NOW[action]], capture_output=True, text=True,
                               timeout=TV_WAIT, env=dict(os.environ, PI_VIEW_BY="the web page"))
            lines = r.stdout.split()
            if r.returncode:
                ok, result = False, "The TV command failed. Run pi-view tv status on the Pi to see why."
            elif action == "check":
                state = lines[-1] if lines else "no-reply"
                result = {"on": "The TV says it is on.", "standby": "The TV says it is in standby.",
                          "no-reply": "The TV did not answer. Is HDMI-CEC switched on in its settings?"}.get(
                              state, f"The TV says {state}.")
                ok = state != "no-reply"
            else:
                result = last_tv_change() or "Done."
        except subprocess.TimeoutExpired:
            ok, result = False, "The TV did not finish in time. Run pi-view tv status on the Pi."
        except OSError:
            ok, result = False, "The TV command could not be started."
        with self.tv_lock:
            self.tv_job = {"busy": "", "result": result, "ok": ok}

    def tv_port(self, port):
        """Which HDMI port of the TV the Pi is plugged into, for the button that switches the TV to it."""
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 4:
            raise Problem("Pick HDMI 1, 2, 3 or 4.")
        cfg = read_json(CONFIG, {})
        cfg["cec_address"] = f"{port}.0.0.0"
        write_private(CONFIG, json.dumps(cfg, indent=2))

    def auto_restart(self, enabled):
        if not isinstance(enabled, bool):
            raise Problem("Say on or off.")
        cfg = read_json(CONFIG, {})
        cfg["autoRestart"] = bool(enabled)
        write_private(CONFIG, json.dumps(cfg, indent=2))

    def debug_bundle(self):
        try:
            return {"name": os.path.basename(debugger().build("asked for on the page"))}
        except RuntimeError:
            raise Problem("The bundle was not made, because it would have given something away. Run pi-view debug on the Pi.")

    def restart(self):
        self.cache.pop("playing", None)
        r = systemctl("restart", "pi-view.service")
        if r.returncode != 0:
            raise Problem("The wall did not restart.")

    def check_update(self):
        """Look for a new release now, instead of waiting for the next automatic look."""
        self.cache.pop("latest", None)
        error = self.status()["checkError"]
        if error:
            raise Problem(error)

    def upgrade(self, rollback):
        """Run the updater on its own, because it restarts this web server."""
        if systemctl("is-active", "pi-view-update.service").stdout.strip() in ("active", "activating"):
            raise Problem("An upgrade is already running.")
        os.makedirs(STATE, mode=0o700, exist_ok=True)
        log = f"{STATE}/update.log"
        open(log, "w").close()
        r = subprocess.run(
            ["systemd-run", "--user", "--collect", "--unit=pi-view-update", f"--property=StandardOutput=append:{log}",
             f"--property=StandardError=append:{log}", sys.executable, "-I", f"{HOME}/pi-view/update.py",
             *(["rollback"] if rollback else [])], capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            raise Problem("An upgrade is already running, or it could not be started.")


def last_tv_change():
    """The last line of tv.log in plain words, such as: Turned on at 08:00:12, the TV said on."""
    try:
        with open(f"{STATE}/tv.log", "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 4096))
            lines = f.read().decode(errors="replace").splitlines()
    except OSError:
        return ""
    for line in reversed(lines):
        m = re.fullmatch(r"(\d{4}-\d\d-\d\d) (\d\d:\d\d:\d\d) \S+ (on|off|input): (.*)", line)
        if not m:
            continue
        day, at, what, rest = m.groups()
        said = re.match(r"TV reports (\S+) after", rest)
        text = {"on": "Turned on", "off": "Turned off", "input": "Switched the TV to the Pi"}[what] + f" at {at}"
        if day != time.strftime("%F"):
            text += f" on {day}"
        if said and what != "input":
            text += f", the TV said {said.group(1)}"
        return text + (". From this page." if "(from the web page)" in rest else ".")
    return ""


def clock():
    """The clock the TV schedule runs on, which need not be the browser's."""
    time.tzset()  # the zone may have been changed since this server started
    now = time.localtime()
    path = os.path.realpath("/etc/localtime")
    zone = path.split("zoneinfo/", 1)[1] if "zoneinfo/" in path else now.tm_zone
    return {"zone": zone, "short": now.tm_zone, "offset": now.tm_gmtoff // 60, "epoch": int(time.time())}


def browser_name(agent):
    """Something a person can recognise, from the User-Agent header."""
    browser = next((name for mark, name in (("Edg", "Edge"), ("Firefox", "Firefox"), ("Chrome", "Chrome"),
                                            ("Safari", "Safari")) if mark in agent), "other")
    system = next((name for mark, name in (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"),
                                           ("Windows", "Windows"), ("Mac OS", "Mac"), ("Linux", "Linux"))
                   if mark in agent), "")
    return f"{browser} on {system}" if system else browser


class Handler(BaseHTTPRequestHandler):
    server_version = "pi-view"
    sys_version = ""
    timeout = 15  # seconds a connection may sit without sending, so idle or half-sent requests cannot pile up
    pairing: Pairing
    wall: Wall

    def log_message(self, *args):
        pass  # nothing a browser sends belongs in a log

    def reply(self, status, body, kind="application/json", cookie=None, attach=None):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; frame-ancestors 'none'")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        if attach:
            safe = re.sub(r"[^A-Za-z0-9._-]", "", attach)  # no quote, space or line break can get into a header
            self.send_header("Content-Disposition", f'attachment; filename="{safe}"')
        self.end_headers()
        self.wfile.write(data)

    def paired(self):
        m = re.search(r"(?:^|;\s*)pi_view=([A-Za-z0-9_-]+)", self.headers.get("Cookie", ""))
        return self.pairing.known(m.group(1) if m else None)

    def do_GET(self):
        try:
            self.get()
        except Exception as e:
            print(f"{self.path.split('?')[0]}: {type(e).__name__}", file=sys.stderr)
            self.reply(500, {"error": "Something went wrong on the Pi."})

    def get(self):
        if self.path == "/":
            with open(f"{HERE}/web/index.html", "rb") as f:
                return self.reply(200, f.read(), "text/html; charset=utf-8")
        if self.path == "/icon.svg":  # the tab icon and the logo, which a browser asks for before it is paired
            try:
                with open(f"{HERE}/web/icon.svg", "rb") as f:
                    return self.reply(200, f.read(), "image/svg+xml")
            except OSError:
                return self.reply(404, {"error": "not found"})
        if self.path == "/api/state":
            if not self.paired():
                return self.reply(200, {"paired": False})
            return self.reply(200, {"paired": True, **self.wall.state()})
        m = re.fullmatch(r"/api/backup(\?key=1)?", self.path)
        if m:
            if not self.paired():
                return self.reply(401, {"error": "Pair this browser first."})
            try:
                data = json.dumps(self.wall.backup(bool(m.group(1))), indent=2).encode()
            except Problem as e:
                return self.reply(400, {"error": str(e)})
            return self.reply(200, data, "application/json", attach=f"pi-view-backup-{time.strftime('%F')}.json")
        m = re.fullmatch(r"/api/debug/(pi-view-debug-[a-z0-9-]+\.zip)(\?names=0)?", self.path)
        if m:
            if not self.paired():
                return self.reply(401, {"error": "Pair this browser first."})
            d = debugger()
            # the name that is used comes from the list of real bundles, never from the address itself
            name = next((b for b in d.bundles() if b == m.group(1)), None)
            if name is None:
                return self.reply(404, {"error": "That bundle is gone."})
            path = os.path.join(d.REPORTS, name)
            if m.group(2):  # the camera names left out of cameras.txt
                data = d.without_names(path)
            else:
                with open(path, "rb") as f:
                    data = f.read()
            return self.reply(200, data, "application/zip", attach=name)
        self.reply(404, {"error": "not found"})

    def do_POST(self):
        origin = self.headers.get("Origin")
        if origin and origin.split("//", 1)[-1] != self.headers.get("Host"):
            return self.reply(403, {"error": "wrong origin"})
        if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
            return self.reply(415, {"error": "send JSON"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 <= length <= 262144:
                return self.reply(413, {"error": "too large"})
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except (ValueError, RecursionError):  # not JSON, or nested too deeply to read
            return self.reply(400, {"error": "bad request"})
        try:
            if self.path == "/api/show-code":
                self.pairing.show()
                return self.reply(200, {})
            if self.path == "/api/pair":
                who = {"from": self.client_address[0], "browser": browser_name(self.headers.get("User-Agent", ""))}
                token = self.pairing.pair(body.get("code", ""), who)
                return self.reply(200, {}, cookie=f"pi_view={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age=31536000")
            if not self.paired():
                return self.reply(401, {"error": "Pair this browser first."})
            actions = {
                "/api/connect": lambda: self.wall.connect(body.get("console", ""), body.get("key", "")),
                "/api/layout": lambda: self.wall.layout(body.get("layout"), body.get("tiles"), body.get("fit", []),
                                                        body.get("quality")),
                "/api/layout-save": lambda: self.wall.save_layout(body.get("name"), body.get("layout"), body.get("tiles"),
                                                                  body.get("fit", [])),
                "/api/layout-use": lambda: self.wall.use_layout(body.get("name")),
                "/api/layout-delete": lambda: self.wall.delete_layout(body.get("name")),
                "/api/tv-now": lambda: self.wall.tv_now(body.get("action")),
                "/api/tv-port": lambda: self.wall.tv_port(body.get("port")),
                "/api/tv": lambda: self.wall.tv(bool(body.get("enabled")), body.get("off", ""), body.get("on", ""),
                                                bool(body.get("stopCameras"))),
                "/api/restore-check": lambda: self.wall.restore_check(body.get("backup")),
                "/api/restore": lambda: self.wall.restore(body.get("backup")),
                "/api/auto-restart": lambda: self.wall.auto_restart(body.get("enabled")),
                "/api/debug-bundle": self.wall.debug_bundle,
                "/api/bundle-delete": lambda: self.wall.delete_bundle(body.get("name")),
                "/api/problem-delete": lambda: self.wall.delete_problem(body.get("at"), body.get("kind")),
                "/api/bundles-clear": self.wall.clear_bundles,
                "/api/restart": self.wall.restart,
                "/api/check-update": self.wall.check_update,
                "/api/upgrade": lambda: self.wall.upgrade(False),
                "/api/rollback": lambda: self.wall.upgrade(True),
            }
            if self.path not in actions:
                return self.reply(404, {"error": "not found"})
            if not self.wall.lock.acquire(blocking=False):
                return self.reply(409, {"error": "Still working on the last change."})
            try:
                result = actions[self.path]()
            finally:
                self.wall.lock.release()
            self.reply(200, result or {})
        except Problem as e:
            self.reply(400, {"error": str(e)})
        except Exception as e:
            print(f"{self.path}: {type(e).__name__}", file=sys.stderr)  # not the text: it could hold a secret
            self.reply(500, {"error": "Something went wrong on the Pi."})


def command(args):
    """The command line: for someone already logged in to the Pi, who could read all of this anyway."""
    if args == ["code"]:
        code = f"{secrets.randbelow(10**6):06d}"
        write_private(SHELL_CODE, json.dumps({"code": code, "until": time.time() + CODE_LIFE}))
        ips, name = addresses()
        print(f"Code: {code[:3]} {code[3:]}   (works once, within {CODE_LIFE // 60} minutes)")
        print(f"Open: {'  or  '.join([*ips, name])}")
    elif args == ["layouts"]:
        saved = Wall().listing()
        if not saved:
            return print("No layouts are saved. Arrange the wall on the web page, then use Save as layout.")
        width = max(len(p["name"]) for p in saved)
        for p in saved:
            print(f"{p['name']:<{width}}  {p['cameras']} camera{'' if p['cameras'] == 1 else 's'}"
                  f"{'  (showing now)' if p['current'] else ''}")
    elif args[:1] == ["quality"] and len(args) in (1, 3):
        wall = Wall()
        if len(args) == 3:
            if args[2] not in (*QUALITIES, "auto"):
                sys.exit("pi-view quality NAME low|medium|high|auto")
            try:
                name = wall.set_quality(args[1], args[2])
            except Problem as e:
                sys.exit(str(e))
            return print(f"{name} is now on {'Auto' if args[2] == 'auto' else args[2].capitalize()}. The wall is restarting.")
        chosen = read_json(CONFIG, {}).get("quality")
        chosen = chosen if isinstance(chosen, dict) else {}
        cams = [c for c in wall.cameras() if c["usable"]]
        width = max((len(c["name"]) for c in cams), default=0)
        for c in cams:
            print(f"{c['name']:<{width}}  {chosen.get(c['name'], 'auto'):<7}  (has {', '.join(c['qualities'])})")
        if cams:
            print("\nAuto is Medium in a large tile and Low in a small one.")
    elif len(args) >= 2 and args[0] == "layout":
        try:
            done = Wall().use_layout(" ".join(args[1:]))
        except Problem as e:
            sys.exit(str(e))
        print(f"Switched to {done['name']}.")
        if done["missing"]:
            print(f"Not in UniFi Protect now, so those tiles are empty: {', '.join(done['missing'])}")
    elif args and args[0] == "backup":
        rest = [a for a in args[1:] if a != "--with-key"]
        if len(rest) > 1 or any(a.startswith("-") for a in rest):
            sys.exit(__doc__)
        path = os.path.abspath(rest[0] if rest else f"pi-view-backup-{time.strftime('%F')}.json")
        try:
            data = Wall().backup("--with-key" in args)
        except Problem as e:
            sys.exit(str(e))
        write_private(path, json.dumps(data, indent=2) + "\n")
        print(f"Saved {path}")
        print("The UniFi API key is in the file: keep it private." if "apiKey" in data
              else "The UniFi API key is not in the file. Add --with-key to include it.")
    elif args and args[0] == "restore":
        rest = [a for a in args[1:] if a != "--yes"]
        if len(rest) != 1 or rest[0].startswith("-"):
            sys.exit(__doc__)
        try:
            if os.path.getsize(rest[0]) > BACKUP_MAX:
                raise ValueError
            with open(rest[0]) as f:
                data = json.load(f)
            wall = Wall()
            about = wall.restore_check(data)
        except (OSError, ValueError):
            sys.exit("Could not read that file as a pi-view backup.")
        except Problem as e:
            sys.exit(str(e))
        tv = about["tv"]
        print(f"Backup made {about['made'] or '?'} by pi-view {about['version'] or '?'}")
        print(f"  Wall:           {about['wall']['tiles']} tiles, {about['wall']['cameras']} cameras, {about['wall']['fit']} on Fit")
        print(f"  Saved layouts:  {', '.join(about['saved']) or 'none'}")
        print("  TV:             " + (f"off {tv['off']}, on {tv['on']}" if tv["enabled"] else "no schedule")
              + (", cameras stop while off" if tv["stopCameras"] else ""))
        print("  UniFi API key:  " + {"in the file": "in the file", "kept": "not in the file; the one here stays",
                                      "missing": "not in the file; you will be asked for it"}[about["key"]])
        if "--yes" not in args:
            if not sys.stdin.isatty():
                sys.exit("This replaces the settings here and restarts the wall. Add --yes to go ahead.")
            if input("Replace the settings here and restart the wall? [y/N] ").strip().lower() != "y":
                sys.exit("Nothing was changed.")
        try:
            done = wall.restore(data)
        except Problem as e:
            sys.exit(str(e))
        print("Restored." + (" The wall is restarting." if done["restarted"] else ""))
        if done["lookupError"]:
            print(f"The camera lookup did not work: {done['lookupError']} Fix it on the web page.")
        elif done["needKey"]:
            print("Enter the UniFi API key on the web page (pi-view code gives a code to pair a browser).")
        if done["missing"]:
            print(f"Not in UniFi Protect now, so those tiles are empty: {', '.join(done['missing'])}")
    elif args == ["pairings"]:
        known = sessions()
        if not known:
            return print("No browsers are paired.")
        print(f"{'ID':<10}{'Paired':<18}{'From':<17}Browser")
        for key, about in sorted(known.items(), key=lambda item: item[1].get("paired", 0)):
            when = time.strftime("%F %H:%M", time.localtime(about["paired"])) if "paired" in about else "earlier"
            print(f"{key[:8]:<10}{when:<18}{about.get('from', '?'):<17}{about.get('browser', '?')}")
    elif len(args) == 2 and args[0] == "unpair":
        known = sessions()
        drop = list(known) if args[1] == "all" else [k for k in known if len(args[1]) >= 4 and k.startswith(args[1])]
        if args[1] != "all" and len(drop) != 1:
            sys.exit(f"No single pairing has the ID {args[1]}: see web.py pairings")
        write_private(SESSIONS, json.dumps({k: v for k, v in known.items() if k not in drop}, indent=1))
        if args[1] == "all":
            with contextlib.suppress(OSError):
                os.remove(SHELL_CODE)
        print(f"Removed {len(drop)} pairing{'' if len(drop) == 1 else 's'}.")
    else:
        sys.exit(__doc__)


def main():
    if sys.argv[1:]:
        return command(sys.argv[1:])
    with contextlib.suppress(Exception):  # the pi-view command, for a version that was put in place by an older updater
        updater().link_command()
    Handler.pairing = Pairing()
    Handler.wall = Wall()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    screen = TvScreen(Handler.pairing)
    threading.Thread(target=screen.run, daemon=True).start()
    threading.Thread(target=learn_shapes, daemon=True).start()
    server.serve_forever()


if __name__ == "__main__":
    main()
