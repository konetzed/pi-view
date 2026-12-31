#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 Edward Konetzko (konetzed)
"""pi-view debug bundles, and the record of what went wrong with the Pi.

  debug.py bundle [--no-names]   save a debug bundle (a zip) and print where it is
  debug.py problems              list what pi-view has noticed, and what it did about it
  debug.py bundles               list the saved bundles and their sizes
  debug.py bundles delete NAME|all   delete one bundle, or all of them and the problem list
  debug.py restart-check         say whether this Pi may restart itself
  debug.py display               say whether the Pi can see a screen on its HDMI ports

These are what "pi-view debug", "pi-view problems" and "pi-view restart-check" run.

A bundle holds logs, kernel messages and the state of every tile, for finding out why the wall misbehaved. Every stream
address, key, network address and name in it is replaced by a label such as <url cam3>, so it is safe to post. cameras.txt
says which camera each label is; leave that file out (or use --no-names) to keep the camera names to yourself.
"""
import contextlib
import fcntl
import glob
import json
import os
import re
import socket
import subprocess
import sys
import time
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
CONF = f"{HOME}/.config/pi-view"
STATE = f"{HOME}/.local/state/pi-view"
REPORTS = f"{STATE}/reports"
PROBLEMS = f"{STATE}/problems.json"
CURSOR = f"{STATE}/kernel-seen"
KEEP_BUNDLES = 12
KEEP_PROBLEMS = 50
REBOOT = ["/usr/bin/systemctl", "reboot"]
FORCE = ["/usr/bin/systemctl", "reboot", "--force", "--force"]


def display():
    """Whether the Pi can see a screen: "ok", "none" (every HDMI port says disconnected) or "?" (nothing to ask)."""
    states = []
    for path in sorted(glob.glob(f"{os.environ.get('PI_VIEW_DRM', '/sys/class/drm')}/card*-HDMI-A-*/status")):
        with contextlib.suppress(OSError), open(path) as f:
            states.append(f.read().strip())
    if "connected" in states:
        return "ok"
    return "none" if states and all(s == "disconnected" for s in states) else "?"


def read_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_private(path, text):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())  # a restart may follow at once
    os.replace(path + ".tmp", path)


# ---- hiding what must not leave the Pi

URL = re.compile(r"""[A-Za-z][A-Za-z0-9+.-]*://[^\s'"<>)\]]+""")
OCTET = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
IPV4 = re.compile(rf"(?<![\w.]){OCTET}(?:\.{OCTET}){{3}}(?!\w|\.\d)")  # also at the end of a sentence, and in a host name
MAC = re.compile(r"(?i)(?<![\w:-])(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}(?![\w:-])"
                 r"|(?<![\w:.-])(?:[0-9a-f]{4}\.){2}[0-9a-f]{4}(?![\w:.-])"  # dca6.32aa.bbcc
                 r"|(?<!\w)(?=[0-9a-f]*[a-f])(?=[0-9a-f]*\d)[0-9a-f]{12}(?!\w)")  # dca632aabbcc
SERIAL = re.compile(r"(?i)\b(serial(?:\s*number)?\s*[:=]\s*)[0-9a-z]{8,}")  # the Pi's serial number
IPV6 = re.compile(r"(?i)(?<![\w:])(?:[0-9a-f]{1,4}:){1,7}:?(?:[0-9a-f]{1,4}:?){0,6}(?![\w:])")


class Mask:
    """Replaces what identifies this installation. Cameras become cam<tile>, or other<n> if they are not on the wall."""

    def __init__(self, home=HOME):
        self.home = home
        self.user = os.path.basename(home.rstrip("/"))
        self.host = socket.gethostname()
        streams = read_json(f"{CONF}/streams.json", {}).get("cameras", [])
        tiles = [str(n) for n in (read_json(f"{CONF}/config.json", {}).get("cameras") or [])]
        console = str(read_json(f"{CONF}/config.json", {}).get("console") or "")
        # the console's name, unless it is an address, which is masked as one
        self.console = re.compile(rf"(?i)(?<![\w-]){re.escape(console)}(?![\w-])") if console and not IPV4.fullmatch(console) else None
        self.who = re.compile(rf"(?<![\w-]){re.escape(self.user)}(?=\s*:\s|\(uid=)") if self.user else None  # sudo and login lines
        self.label, self.names, self.tokens = {}, {}, {}
        others = 0
        for cam in streams:
            name = str(cam.get("name", "")).strip()
            if name in tiles:
                label = f"cam{tiles.index(name) + 1}"
            else:
                others += 1
                label = f"other{others}"
            self.label[name] = label
            if name:
                self.names[name] = label
            for url in (cam.get("streams") or {}).values():
                token = str(url).split("?")[0].rstrip("/").rsplit("/", 1)[-1]
                if len(token) >= 8:
                    self.tokens[token] = label
        try:
            with open(f"{CONF}/api-key") as f:
                self.key = f.read().strip()
        except OSError:
            self.key = ""
        # One pass over the text, whole words only: a name that sits inside a label (a camera called cam1) or inside
        # another word (a camera called a) cannot be replaced twice or cut a word in two.
        edge = lambda words: re.compile("|".join(rf"(?<!\w){re.escape(w)}(?!\w)" for w in sorted(words, key=len, reverse=True)))
        self.name_re = edge(self.names) if self.names else None
        self.label_re = edge(set(self.names.values()) | set(self.label.values())) if self.label else None

    def url(self, m):
        label = next((lab for token, lab in self.tokens.items() if token in m.group(0)), "")
        return f"<url {label}>" if label else "<url>"

    def text(self, s):
        s = URL.sub(self.url, s)
        for token, label in self.tokens.items():
            s = s.replace(token, f"<key {label}>")
        if len(self.key) >= 8:
            s = s.replace(self.key, "<api-key>")
        s = IPV4.sub("<ip>", s)
        s = MAC.sub("<mac>", s)
        s = SERIAL.sub(r"\1<serial>", s)
        if self.console:
            s = self.console.sub("<console>", s)
        if self.who:
            s = self.who.sub("<user>", s)
        s = IPV6.sub(lambda m: "<ip6>" if "::" in m.group(0) or m.group(0).count(":") >= 5 else m.group(0), s)
        if self.home and self.home != "/":
            s = s.replace(self.home, "~")
        if self.user:
            s = re.sub(rf"(?<![\w-]){re.escape(self.user)}@", "<user>@", s)
        if self.host:
            s = re.sub(rf"(?<![\w-]){re.escape(self.host)}(?![\w-])", "<host>", s)
        if self.name_re:
            s = self.name_re.sub(lambda m: self.names[m.group(0)], s)
        return s

    def leaks(self, s):
        """What is still in the text that should not be: an empty list means it is clean."""
        found = []
        if URL.search(s):
            found.append("an address")
        found += [f"a stream key ({label})" for token, label in self.tokens.items() if token in s]
        if len(self.key) >= 8 and self.key in s:
            found.append("the API key")
        if IPV4.search(s):
            found.append("an IP address")
        if MAC.search(s):
            found.append("a MAC address")
        if SERIAL.search(s):
            found.append("a serial number")
        if self.console and self.console.search(s):
            found.append("the console's name")
        if self.who and self.who.search(s):
            found.append("the user name")
        if self.name_re:  # the labels themselves are not a leak, even when a label is also a camera's name
            bare = self.label_re.sub("", s) if self.label_re else s
            found += [f"the name of {label}" for label in sorted({self.names[m.group(0)] for m in self.name_re.finditer(bare)})]
        return found


# ---- reading the machine

def run(cmd, timeout=5):
    """What a command printed, or a note saying why it printed nothing. Never raises."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, errors="replace")
    except (OSError, subprocess.SubprocessError) as e:
        return f"(could not run {cmd[0]}: {type(e).__name__})\n"
    out = r.stdout if r.stdout.strip() else r.stderr
    return out if out.strip() else f"({cmd[0]} printed nothing)\n"


def tail(path, lines, skip=None, most=16 * 1024 * 1024):
    """The last lines of a file, leaving out the ones that match skip. It reads from the end, and no more than `most`
    bytes, because a player's log can be very big and most of it is the lines that are skipped."""
    try:
        with open(path, "rb") as f:
            size = f.seek(0, os.SEEK_END)
            start, data, step = size, b"", 65536
            while True:
                step = min(step, start)
                start -= step
                f.seek(start)
                data = f.read(step) + data
                whole = data.decode(errors="replace").split("\n")
                if start > 0:
                    whole = whole[1:]  # the first line is cut off
                kept = [l for l in whole if l and not (skip and skip.search(l))]
                if len(kept) >= lines or start == 0 or size - start >= most:
                    return "".join(l + "\n" for l in kept[-lines:]) or "(empty)\n"
                step *= 2
    except OSError:
        return "(not there)\n"


def boot_id():
    with contextlib.suppress(OSError), open("/proc/sys/kernel/random/boot_id") as f:
        return f.read().strip()
    return ""


CHATTER = re.compile(r"\]\[ipc_\d+\]")  # a player's note of every status check, which is most of its log


def kernel_lines():
    """[(seconds since boot, text)] from the kernel's log, the same on any Pi whichever way it lets us read it."""
    for cmd in (["dmesg"], ["journalctl", "-k", "-b", "-o", "short-monotonic", "--no-pager"], ["sudo", "-n", "dmesg"]):
        out = run(cmd, 30)
        found = [(float(m.group(1)), m.group(2)) for m in (re.match(r"\[\s*(\d+\.\d+)\]\s*(.*)", l) for l in out.splitlines()) if m]
        if found:
            return found
    return []


def ask_player(path, prop, timeout=3.0):
    """One property of a player, asked through its control socket. Raises OSError if it does not answer in time (it was
    not there, it closed without answering, or it never finished). The answer is read only once a whole line has
    arrived, since a stream socket may hand it over in pieces, and lines that are not the answer are skipped."""
    deadline = time.monotonic() + timeout
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(timeout)
        s.connect(path)
        s.sendall((json.dumps({"command": ["get_property", prop], "request_id": 7}) + "\n").encode())
        buf = b""
        while len(buf) < 262144:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            s.settimeout(left)
            chunk = s.recv(4096)
            if not chunk:
                raise OSError("closed without answering")
            *lines, buf = (buf + chunk).split(b"\n")
            for line in lines:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict) and r.get("request_id") == 7:
                    return r.get("data") if r.get("error") == "success" else None
    raise OSError("no answer")


def players():
    """[(player number, tile on the wall, camera name)] for the players that are running. A tile with no camera, or one
    whose camera had no stream, has no player, so the numbers of the players and of the tiles can differ."""
    data = read_json(f"{STATE}/tiles.map", None)
    cams = [str(n) for n in (read_json(f"{CONF}/config.json", {}).get("cameras") or [])]
    if isinstance(data, list) and all(isinstance(x, int) and not isinstance(x, bool) and 1 <= x <= len(cams) for x in data):
        positions = data  # written by the wall when it started its players
    else:  # an older wall, or none yet: work it out as the wall does
        have = {str(c.get("name", "")).strip() for c in read_json(f"{CONF}/streams.json", {}).get("cameras", []) if c.get("streams")}
        positions = [k for k, n in enumerate(cams, 1) if n and (not have or n in have)]
    return [(i, k, cams[k - 1]) for i, k in enumerate(positions, 1)]


def tile_state(n, props=("width", "height", "video-codec", "hwdec-current", "estimated-vf-fps",
                          "decoder-frame-drop-count", "frame-drop-count", "time-pos")):
    """Ask tile n's player about itself through its control socket."""
    out = {}
    for prop in props:
        try:
            out[prop] = ask_player(f"{STATE}/ipc/t{n}.sock", prop, 1.5)
        except (OSError, ValueError):
            out[prop] = None
            if prop == "width":
                break  # nothing is answering: do not wait for each of the others
    return out


def legend():
    """One line per camera: its label, tile, name, picture size and how it is shown."""
    cfg = read_json(f"{CONF}/config.json", {})
    streams = {str(c.get("name", "")).strip(): c for c in read_json(f"{CONF}/streams.json", {}).get("cameras", [])}
    tiles = [str(n) for n in (cfg.get("cameras") or [])]
    fit = set(cfg.get("fit") or [])
    chosen = cfg.get("quality") if isinstance(cfg.get("quality"), dict) else {}
    mask = Mask()
    rows = []
    for i, name in enumerate(tiles, 1):
        if not name:
            continue
        size = streams.get(name, {}).get("size") or ["?", "?"]
        rows.append(f"{mask.label.get(name, '?')} | tile {i} | {name} | {size[0]}x{size[1]} | {'Fit' if name in fit else 'Fill'} | {chosen.get(name, 'auto')}")
    for name, label in mask.label.items():
        if name and name not in tiles:
            rows.append(f"{label} | not on the wall | {name} | |")
    return rows


def sanitized_config():
    cfg = read_json(f"{CONF}/config.json", {})
    keep = {k: cfg[k] for k in ("layout", "grid", "screen", "autoRestart") if k in cfg}
    keep["tiles"] = [("cam%d" % i if n else "") for i, n in enumerate(cfg.get("cameras") or [], 1)]
    keep["fit"] = sorted(Mask().label.get(n, "?") for n in cfg.get("fit") or [])
    if isinstance(cfg.get("quality"), dict):
        label = Mask().label
        keep["quality"] = {label.get(n, "?"): v for n, v in sorted(cfg["quality"].items())}
    return json.dumps(keep, indent=1) + "\n"


def summary(reason):
    version = tail(f"{HERE}/VERSION", 1).strip()
    model = ""
    with contextlib.suppress(OSError), open("/proc/device-tree/model", "rb") as f:
        model = f.read().decode(errors="replace").strip("\0 \n")
    os_name = next((l.split("=", 1)[1].strip('"\n') for l in tail("/etc/os-release", 20).splitlines() if l.startswith("PRETTY_NAME=")), "?")
    lines = [
        f"reason: {reason}",
        f"time: {time.strftime('%F %T %Z')}",
        f"pi-view: {version}",
        f"pi: {model}",
        f"os: {os_name}",
        f"kernel: {run(['uname', '-r']).strip()}",
        f"uptime: {run(['uptime', '-p']).strip()}",
        f"load: {tail('/proc/loadavg', 1).strip()}",
        f"temperature and throttling: {run(['vcgencmd', 'measure_temp']).strip()}  {run(['vcgencmd', 'get_throttled']).strip()}",
        f"mpv: {(run(['mpv', '--version']).splitlines() or ['?'])[0]}",
        "",
        run(["free", "-m"]).rstrip(),
        run(["df", "-h", "/"]).rstrip(),
        "",
        "services: " + "  ".join(f"{u}={run(['systemctl', '--user', 'is-active', u + '.service']).strip()}"
                                 for u in ("pi-view", "pi-view-web")),
        "tv off now: " + ("yes" if os.path.exists(f"{STATE}/tv-off") else "no"),
        {"ok": "screen: seen on an HDMI port", "none": "screen: none seen on any HDMI port (check the cable and the TV's power)",
         "?": "screen: unknown"}[display()],
        "",
        "tiles now:",
    ]
    for player, tile, _ in players():
        lines.append(f"  cam{tile}: " + json.dumps(tile_state(player)))
    return "\n".join(lines) + "\n"


def parts(reason):
    """Every file of a bundle as (name, text), before anything is hidden."""
    kernel = "".join(f"[{ts:10.3f}] {text}\n" for ts, text in kernel_lines()[-2500:]) or "(could not read the kernel log)\n"
    trouble = re.compile(r"(?i)oops|bug:|call trace|unable to handle|mutex fail|thrott|under-?voltage|out of memory|"
                         r"oom-kill|i/o error|ext4-fs.*error|(?:vchiq|mmal|codec|v4l2|rpivid|usb|mmc\d?).*(?:fail|error|time ?out|reset)")
    out = [
        ("summary.txt", summary(reason)),
        ("cameras.txt", "label | tile | name | picture | shown | stream\n" + "\n".join(legend()) + "\n"),
        ("config.txt", sanitized_config()),
        ("kernel-problems.txt", "".join(l + "\n" for l in kernel.splitlines() if trouble.search(l)) or "(none)\n"),
        ("kernel.log", kernel),
        ("services.log", run(["journalctl", "-b", "--no-pager", "-n", "400", "_SYSTEMD_USER_UNIT=pi-view.service", "+",
                              "_SYSTEMD_USER_UNIT=pi-view-web.service", "+", "_SYSTEMD_USER_UNIT=pi-view-update.service"], 30)),
        ("drops.log", tail(f"{STATE}/drops.log", 500)),
        ("samples.log", tail(f"{STATE}/samples.log", 300)),
        ("update.log", tail(f"{STATE}/update.log", 100)),
        ("tv.log", tail(f"{STATE}/tv.log", 100)),
        ("problems.txt", describe(shown_problems()) or "(none)\n"),
        ("drivers.txt", run(["sh", "-c", "lsmod | grep -E 'bcm2835|v4l2|vc4|rpivid|videodev'; ls /dev/video* 2>&1"])),
    ]
    for player, tile, _ in players():
        out.append((f"players/cam{tile}.log", tail(f"{STATE}/logs/t{player}.log", 200, CHATTER)))
    out.insert(0, ("README.txt", readme(reason)))
    return out


def readme(reason):
    return (
        "pi-view debug bundle\n\n"
        f"Made {time.strftime('%F %T %Z')}. Reason: {reason}.\n\n"
        "Stream addresses, keys, network addresses, MAC addresses and the Pi's host and user names have been replaced\n"
        "by labels, so this is safe to post. A camera shows up as cam<tile number>, e.g. <url cam3> is a stream address\n"
        "of the camera on tile 3. cameras.txt says which camera each label is; delete that file before sharing if you\n"
        "want to keep your camera names private.\n\n"
        "summary.txt        the Pi, its load and temperature, and what every tile's player says about itself\n"
        "kernel-problems.txt  the kernel messages most likely to matter (the full log is kernel.log)\n"
        "drops.log          each time a tile stopped, stalled or was restarted\n"
        "players/           the end of each tile's player log\n"
        "problems.txt       crashes and restarts pi-view has recorded\n")


def build(reason="asked for", names=True):
    """Write a bundle to REPORTS and return its path. Raises RuntimeError rather than write one that gives anything away."""
    mask = Mask()
    os.makedirs(REPORTS, mode=0o700, exist_ok=True)
    files = []
    for name, text in parts(reason):
        if name == "cameras.txt":  # the one file that says which camera is which, so it keeps the names
            shown = text if names else blank_names(text) + "\n"
            problems_found = mask.leaks(mask.text(blank_names(text)))
        else:
            shown = mask.text(text)
            problems_found = mask.leaks(shown)
        if problems_found:
            raise RuntimeError(f"{name} still holds {', '.join(problems_found)}; no bundle was made")
        files.append((name, shown))
    slug = re.sub(r"[^a-z0-9]+", "-", reason.lower()).strip("-")[:30] or "bundle"
    path = f"{REPORTS}/pi-view-debug-{time.strftime('%Y%m%d-%H%M%S')}-{slug}.zip"
    with zipfile.ZipFile(path + ".tmp", "w", zipfile.ZIP_DEFLATED) as z:
        for name, text in files:
            z.writestr(name, text)
    os.chmod(path + ".tmp", 0o600)
    os.replace(path + ".tmp", path)
    prune()
    return path


def blank_name(line):
    """A line of cameras.txt with the camera's name left out, whatever the name holds (even a " | ")."""
    cells = line.split(" | ")
    if len(cells) >= 4 and cells[0] != "label":
        end = -1 if cells[1] == "not on the wall" else -3  # "label | tile N | NAME | size | shown | stream", or "... | NAME | |"
        cells[2:end] = ["(left out)"]
    return " | ".join(cells)


def blank_names(text):
    return "\n".join(blank_name(l) for l in text.splitlines())


def without_names(path):
    """The bytes of a copy of a bundle with the camera names left out of cameras.txt."""
    import io
    out = io.BytesIO()
    with zipfile.ZipFile(path) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for item in src.infolist():
            data = src.read(item.filename)
            if item.filename == "cameras.txt":
                data = (blank_names(data.decode()) + "\n").encode()
            dst.writestr(item.filename, data)
    return out.getvalue()


def bundles():
    with contextlib.suppress(OSError):
        return sorted((n for n in os.listdir(REPORTS) if n.endswith(".zip")), reverse=True)
    return []


def prune():
    for old in bundles()[KEEP_BUNDLES:]:
        with contextlib.suppress(OSError):
            os.remove(f"{REPORTS}/{old}")


REASONS = {"asked-for": "Asked for from a shell", "asked-for-on-the-page": "Asked for on this page",
           "decoder-crash": "Video decoder crash", "decoder-stuck": "Video decoder errors", "wall-stalled": "Cameras stalled"}


def bundle_info():
    """Each saved bundle, newest first: its name, when it was made, its size in bytes and why."""
    found = []
    for name in bundles():
        with contextlib.suppress(OSError):
            st = os.stat(f"{REPORTS}/{name}")
            slug = re.sub(r"^pi-view-debug-\d{8}-\d{6}-|\.zip$", "", name)
            found.append({"name": name, "at": int(st.st_mtime), "size": st.st_size,
                          "reason": REASONS.get(slug, slug.replace("-", " ").capitalize())})
    return found


def size_text(n):
    """38016 -> "38 KB"."""
    return f"{n / 1e6:.1f} MB" if n >= 1e6 else f"{max(1, round(n / 1000)) if n else 0} KB"


# ---- what went wrong, and what was done about it

def problems():
    """Every entry, deleted ones too: the restart limits count them all."""
    data = read_json(PROBLEMS, [])
    return data if isinstance(data, list) else []


def shown_problems():
    return [p for p in problems() if not p.get("hidden")]


@contextlib.contextmanager
def problems_lock():
    """One writer of the problem list at a time: the wall, the web page and the shell all change it."""
    os.makedirs(STATE, mode=0o700, exist_ok=True)
    with open(f"{PROBLEMS}.lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def hide(which):
    """Take entries off the list. They stay in the file, unseen, so deleting never loosens the restart limits."""
    with problems_lock():
        items = problems()
        hit = [p for p in items if not p.get("hidden") and which(p)]
        if hit:
            for p in hit:
                p["hidden"] = True
            write_private(PROBLEMS, json.dumps(items, indent=1))
    return hit


def remove_bundles(names):
    have = set(bundles())  # only a name from the folder's own list is ever removed
    for name in have.intersection(names):
        with contextlib.suppress(FileNotFoundError):
            os.remove(f"{REPORTS}/{name}")


def delete_bundle(name):
    """Delete a bundle, and its entry in the problem list. False if there is no such bundle."""
    if name not in bundles():
        return False
    remove_bundles([name])  # first: on a full card this makes the room to write the list
    hide(lambda p: p.get("bundle") == name)
    return True


def delete_problem(at, kind):
    """Delete an entry of the problem list, and its bundle. False if there is no such entry."""
    def same(p):
        return p.get("at") == at and p.get("kind") == kind

    remove_bundles([p.get("bundle") for p in shown_problems() if same(p)])
    return bool(hide(same))


def delete_all():
    """Delete every bundle and clear the problem list."""
    remove_bundles(bundles())
    hide(lambda p: True)


def record(kind, summary_text, action, note, bundle=None):
    item = {"at": int(time.time()), "kind": kind, "summary": summary_text, "action": action, "note": note,
            "bundle": os.path.basename(bundle) if bundle else None, "boot": boot_id()}
    with problems_lock():
        write_private(PROBLEMS, json.dumps((problems() + [item])[-KEEP_PROBLEMS:], indent=1))
    return item


def describe(items):
    return "".join(f"{time.strftime('%F %T', time.localtime(p['at']))}  {p['summary']}  ->  {p['note']}\n" for p in items)


# Kernel messages that mean the video decoder driver has failed (the Pi 4 has crashed this way as players closed).
OOPS = re.compile(r"Oops|Unable to handle kernel|Internal error|kernel BUG|BUG:|Call trace", re.I)
DRIVER = re.compile(r"bcm2835[-_](?:codec|mmal)\w*|mmal\w*|vchiq\w*|rpivid|v4l2\w*|vc_sm\w*|buffer_from_host", re.I)
STUCK = re.compile(r"Mutex fail|(?:vchiq|mmal).*(?:time(?:d )?out|failed)", re.I)


def classify(lines):
    """(kind, what happened) if these new kernel lines show the video decoder driver failing, else None."""
    texts = [t for _, t in lines]
    for at, t in lines:
        if OOPS.search(t):  # the driver is named in the fault's own lines, which come within a moment of it
            for near, other in lines:
                m = DRIVER.search(other) if abs(near - at) <= 5 else None
                if m:
                    return "decoder-crash", f"The kernel reported an error in the video decoder driver ({m.group(0)})"
    stuck = sum(bool(STUCK.search(t)) for t in texts)
    if stuck >= 3:
        return "decoder-stuck", f"The video decoder driver reported {stuck} errors in a row"
    return None


_LOOKED = {"boot": None, "at": 0}


def new_fault():
    """Look at the kernel messages that appeared since the last look. Returns classify's answer."""
    seen = read_json(CURSOR, {})
    boot = boot_id()
    after = seen.get("at", 0) if seen.get("boot") == boot else 0
    if _LOOKED["boot"] == boot:
        after = max(after, _LOOKED["at"])  # what this process saw, in case the cursor cannot be written
    lines = kernel_lines()
    fresh = [(ts, t) for ts, t in lines if ts > after]
    if lines:
        _LOOKED.update(boot=boot, at=max(ts for ts, _ in lines))
        with contextlib.suppress(OSError):  # a full card must not hide a fault
            write_private(CURSOR, json.dumps({"boot": boot, "at": _LOOKED["at"]}))
    return classify(fresh) if fresh else None


def may_restart(history, now=None):
    """(True, "") or (False, why not): never twice in half an hour, nor more than three times in a day."""
    now = now or time.time()
    done = [p["at"] for p in history if p.get("action") == "restarted"]
    if any(now - at < 1800 for at in done):
        return False, "The Pi already restarted itself less than half an hour ago, so it was not restarted again."
    if sum(now - at < 86400 for at in done) >= 3:
        return False, "The Pi has restarted itself three times today, so it was not restarted again."
    return True, ""


UNSAVED_UPTIME = 3600  # seconds the Pi must have been up before it restarts itself with no record of the last time


def uptime():
    with contextlib.suppress(OSError, ValueError), open("/proc/uptime") as f:
        return float(f.read().split()[0])
    return 0.0


def can_restart():
    """True if this user may restart the Pi without a password (install.sh sets that up)."""
    r = subprocess.run(["sudo", "-n", "-l", *REBOOT], capture_output=True, text=True)
    return r.returncode == 0


def restart_pi(sleep=time.sleep):
    """Restart the Pi, and force it if the ordinary restart has not happened a minute later."""
    r = subprocess.run(["sudo", "-n", *REBOOT], capture_output=True, text=True)
    if r.returncode != 0:
        return False
    sleep(60)  # still running: the shutdown is stuck, as it was after the decoder crash
    subprocess.run(["sudo", "-n", *FORCE], capture_output=True, text=True)
    return True


def react(kind, what, wall, tv_off, restart=restart_pi, wait=time.sleep, now=time.time):
    """A decoder fault was seen. Save a bundle, then restart the Pi only if the wall is really not working.

    wall() returns (tiles playing, tiles expected). Both of two looks, 15 seconds apart, must be bad."""
    cfg = read_json(f"{CONF}/config.json", {})
    bad = True
    for look in range(2):
        playing, total = wall()
        bad = bad and total > 0 and playing * 2 < total
        if look == 0:
            wait(15)
    try:
        bundle = build(kind)
    except (RuntimeError, OSError):  # a bundle that cannot be made (not safely, or the card is full) is no reason to leave a dead wall as it is
        bundle = None
    if not bad:
        note, action = "The wall kept playing, so nothing was restarted.", "kept"
    elif tv_off():
        note, action = "The TV was off, so nothing was restarted.", "tv-off"
    elif cfg.get("autoRestart", True) is False:
        note, action = "Restarting the Pi automatically is switched off.", "disabled"
    elif not can_restart():
        note, action = "This Pi is not allowed to restart itself yet. Run install.sh again to allow it.", "not-allowed"
    else:
        ok, why = may_restart(problems(), now())
        note, action = (f"Most tiles had stopped, so the Pi was restarted ({playing} of {total} were playing).", "restarted") \
            if ok else (why, "limit")
    saved = True
    try:
        record(kind, what, action, note, bundle)
    except OSError:  # the card is full or read-only
        saved = False
    if action == "restarted":
        if saved or uptime() >= UNSAVED_UPTIME:
            restart()
        else:  # no record could be kept, so the limits above cannot be enforced: restart at most once an hour
            action = "limit"
    return action


def stalled_wall(total, history, now=None):
    """True if a bundle should be saved because most of the wall stalled at once and nothing else explains it."""
    now = now or time.time()
    return total >= 2 and not any(p.get("kind") == "wall-stalled" and now - p["at"] < 1800 for p in history)


def main(args):
    if args[:1] == ["bundle"] and args[1:] in ([], ["--no-names"]):
        try:
            print(build("asked for", names=not args[1:]))
        except RuntimeError as e:
            sys.exit(f"pi-view: {e}")
    elif args == ["problems"]:
        print(describe(shown_problems()) or "Nothing has gone wrong that pi-view noticed.", end="")
    elif args == ["bundles"]:
        found = bundle_info()
        if not found:
            return print("No debug bundles are saved.")
        for b in found:
            print(f"{time.strftime('%b %d %H:%M', time.localtime(b['at']))}  {size_text(b['size']):>7}  {b['name']}")
        print(f"{len(found)} bundle{'' if len(found) == 1 else 's'}, {size_text(sum(b['size'] for b in found))} in total. "
              f"The newest {KEEP_BUNDLES} are kept.")
        print("Delete one with: pi-view bundles delete NAME (or all)")
    elif args[:2] == ["bundles", "delete"] and len(args) == 3:
        if args[2] == "all":
            delete_all()
            print("Deleted every bundle and cleared the problem list.")
        elif delete_bundle(args[2]):
            print(f"Deleted {args[2]}.")
        else:
            sys.exit(f"pi-view: no bundle called {args[2]!r} (see pi-view bundles)")
    elif args == ["display"]:
        print(display())
    elif args == ["restart-check"]:
        print("This Pi may restart itself." if can_restart() else "This Pi may not restart itself yet: run install.sh again.")
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
