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

LAYOUT_TILES = {"1": 1, "4": 4, "6": 6, "9": 9, "16": 16}  # the shapes are in tiles.py and web/index.html
NAME_MAX = 40  # longest name for a saved layout
MAX_SAVED = 30  # most saved layouts
CODE_LIFE = 600  # seconds a pairing code works
SHOW_FOR = 120  # seconds the code stays on a set-up TV after someone asks for it
TRIES = 5  # wrong codes before a new one is made


def padded(tiles, n):
    """A tile list made exactly n long, with "" for an empty tile."""
    return (list(tiles) + [""] * n)[:n]


class Problem(Exception):
    """Something to tell the person using the page."""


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

    def __init__(self):
        self.lock = threading.Lock()
        self.code, self.made, self.wrong, self.wait_until = "", 0.0, 0, 0.0
        self.show_until = 0.0

    def current(self):
        with self.lock:
            if not self.code or time.time() - self.made > CODE_LIFE:
                self._new()
            return self.code

    def _new(self):
        self.code, self.made, self.wrong = f"{secrets.randbelow(10**6):06d}", time.time(), 0

    def pair(self, code, who=None):
        """Return a new session token if the code is right: the one on the TV, or one from the command line."""
        right = self.current()
        given = str(code).replace(" ", "")
        with self.lock:
            if time.time() < self.wait_until:
                raise Problem("Too many wrong codes. Wait half a minute and use the new code on the TV.")
            shell = read_json(SHELL_CODE, {})
            from_shell = shell.get("until", 0) > time.time() and same(given, shell.get("code"))
            if not from_shell and not same(given, right):
                self.wrong += 1
                if self.wrong >= TRIES:
                    self._new()
                    self.wait_until = time.time() + 30
                    with contextlib.suppress(OSError):
                        os.remove(SHELL_CODE)
                raise Problem("That is not the code.")
            token = secrets.token_urlsafe(32)
            known = sessions()
            known[digest(token)] = {"paired": int(time.time()), **(who or {})}
            write_private(SESSIONS, json.dumps(known, indent=1))
            if from_shell:  # each code lets one browser in
                with contextlib.suppress(OSError):
                    os.remove(SHELL_CODE)
            else:
                self._new()
                self.show_until = 0
            return token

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


def updater():
    spec = importlib.util.spec_from_file_location("pi_view_update", f"{HERE}/update.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def debugger():
    spec = importlib.util.spec_from_file_location("pi_view_debug", f"{HERE}/debug.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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

    def cached(self, name, life, work):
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
            out.append({"name": c.get("name", "").strip(), "usable": bool(c.get("streams")), "shape": shape})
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
        with contextlib.suppress(OSError), open(f"{STATE}/drops.log") as f:
            today = time.strftime("%F")
            drops = sum(line.startswith(today) for line in f)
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
        have = set(d.bundles())
        return [{**{k: p.get(k) for k in ("at", "kind", "summary", "note", "action")},
                 "bundle": p["bundle"] if p.get("bundle") in have else None}
                for p in reversed(d.problems()[-10:])]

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
            "saved": self.listing(cfg),
            "cameras": self.cameras(),
            "tv": self.timers(),
            "clock": clock(),
            "status": self.status(),
            "problems": self.problems(),
            "autoRestart": {"enabled": cfg.get("autoRestart", True) is not False,
                            "allowed": self.cached("may-restart", 60, debugger().can_restart)},
        }

    # ---- changing

    def connect(self, console, key):
        console = re.sub(r"^https?://", "", str(console).strip()).strip("/")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}", console):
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
        if not re.fullmatch(r"[\x21-\x7e]{8,200}", key):
            raise Problem("That does not look like an API key.")
        write_private(KEY, key + "\n")
        r = subprocess.run([sys.executable, "-I", f"{HERE}/discover.py", console], capture_output=True, text=True,
                           timeout=300)
        if r.returncode != 0 or not any(c["usable"] for c in self.cameras()):
            if old_key:
                write_private(KEY, old_key + "\n")
            else:
                with contextlib.suppress(OSError):
                    os.remove(KEY)
            if "HTTP 401" in r.stderr or "HTTP 403" in r.stderr:
                raise Problem("UniFi Protect did not accept that API key.")
            if "HTTP 0" in r.stderr:
                raise Problem(f"Could not reach UniFi Protect at {console}.")
            raise Problem("No cameras with streams were found there.")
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

    def apply(self, layout, tiles, fit):
        cfg = read_json(CONFIG, {})
        cfg.update(layout=layout, cameras=tiles, fit=fit)
        cfg.pop("grid", None)
        write_private(CONFIG, json.dumps(cfg, indent=2))
        with contextlib.suppress(OSError):  # per-tile overrides belong to the old arrangement
            os.replace(f"{STATE}/variants.json", f"{STATE}/variants.json.old")
        self.restart()

    def layout(self, layout, tiles, fit=()):
        self.apply(*self.checked(layout, tiles, fit))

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

    def tv(self, enabled, off, on, stop=False):
        timers = ("pi-view-tv-off.timer", "pi-view-tv-on.timer")
        if enabled:
            for value in (off, on):
                if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(value)):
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
            systemctl("enable", *timers)
            systemctl("restart", *timers)
        else:
            systemctl("disable", "--now", *timers)
            if os.path.exists(f"{STATE}/tv-off"):  # do not leave the TV dark with nothing to wake it
                subprocess.run([sys.executable, "-I", f"{HERE}/tv.py", "on"], capture_output=True, timeout=120)

    def auto_restart(self, enabled):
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
        os.makedirs(STATE, mode=0o700, exist_ok=True)
        log = f"{STATE}/update.log"
        open(log, "w").close()
        r = subprocess.run(
            ["systemd-run", "--user", "--collect", "--unit=pi-view-update", f"--property=StandardOutput=append:{log}",
             f"--property=StandardError=append:{log}", sys.executable, "-I", f"{HOME}/pi-view/update.py",
             *(["rollback"] if rollback else [])], capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            raise Problem("An upgrade is already running, or it could not be started.")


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
        if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
            return self.reply(415, {"error": "send JSON"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 <= length <= 65536:
                return self.reply(413, {"error": "too large"})
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self.reply(400, {"error": "bad request"})
        try:
            if self.path == "/api/show-code":
                self.pairing.show_until = time.time() + SHOW_FOR
                return self.reply(200, {})
            if self.path == "/api/pair":
                who = {"from": self.client_address[0], "browser": browser_name(self.headers.get("User-Agent", ""))}
                token = self.pairing.pair(body.get("code", ""), who)
                return self.reply(200, {}, cookie=f"pi_view={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age=31536000")
            if not self.paired():
                return self.reply(401, {"error": "Pair this browser first."})
            actions = {
                "/api/connect": lambda: self.wall.connect(body.get("console", ""), body.get("key", "")),
                "/api/layout": lambda: self.wall.layout(body.get("layout"), body.get("tiles"), body.get("fit", [])),
                "/api/layout-save": lambda: self.wall.save_layout(body.get("name"), body.get("layout"), body.get("tiles"),
                                                                  body.get("fit", [])),
                "/api/layout-use": lambda: self.wall.use_layout(body.get("name")),
                "/api/layout-delete": lambda: self.wall.delete_layout(body.get("name")),
                "/api/tv": lambda: self.wall.tv(bool(body.get("enabled")), body.get("off", ""), body.get("on", ""),
                                                bool(body.get("stopCameras"))),
                "/api/auto-restart": lambda: self.wall.auto_restart(body.get("enabled")),
                "/api/debug-bundle": self.wall.debug_bundle,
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
    elif len(args) >= 2 and args[0] == "layout":
        try:
            done = Wall().use_layout(" ".join(args[1:]))
        except Problem as e:
            sys.exit(str(e))
        print(f"Switched to {done['name']}.")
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
