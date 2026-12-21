#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 Edward Konetzko (konetzed)
"""pi-view: a camera wall made of one mpv window per tile, under labwc.

  tiles.py run                         what the pi-view service does: place, start and supervise the tiles
  tiles.py health                      how many tiles are playing
  tiles.py config                      write ~/.config/labwc/rc.xml (positions, no title bars)
  tiles.py start <medium|low> <hwdec>  start one mpv per camera (hwdec: no | v4l2m2m-copy | auto-copy)
  tiles.py stats [seconds]             CPU, temperature, throttling, decoder and dropped frames
  tiles.py stop                        stop only the players this script started

Settings come from ~/.config/pi-view/config.json, stream URLs from streams.json beside it
(mode 600). The URLs are never printed.
"""
import contextlib
import fcntl
import importlib.util
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time

HOME = os.path.expanduser("~")
UID = os.getuid()
RT = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{UID}"
CONF = f"{HOME}/.config/pi-view"
STREAMS = f"{CONF}/streams.json"
DIR = f"{HOME}/.local/state/pi-view"
PIDS = f"{DIR}/tiles.pids"
MAP = f"{DIR}/tiles.map"
LOGS = f"{DIR}/logs"
IPC = f"{DIR}/ipc"

# Your screen, layout and cameras: the web page writes this file (see also config.example.json).
try:
    with open(f"{CONF}/config.json") as f:
        CFG = json.load(f)
    NAMES = CFG.get("cameras") or []  # one per tile, left to right, top to bottom; "" leaves a tile empty
except (OSError, ValueError, AttributeError) as e:
    sys.exit(f"cannot read {CONF}/config.json ({type(e).__name__}: {e}); open the web page, or see config.example.json")


# Which stream each camera is set to on the web page: low, medium or high. A camera that is not listed is on Auto:
# Medium in a large tile and Low otherwise.
QUALITY = {str(k).strip(): v for k, v in (CFG.get("quality") if isinstance(CFG.get("quality"), dict) else {}).items()
           if v in ("low", "medium", "high")}


def grid(n):
    return [(x * 12 // n, y * 12 // n, 12 // n, 12 // n) for y in range(n) for x in range(n)]


# Named layouts, as (column, row, width, height) on a 12x12 grid over a 16:9 wall. web.py offers the same ones.
LAYOUTS = {
    "1": grid(1),
    "4": grid(2),
    "6": [(0, 0, 8, 8), (8, 0, 4, 4), (8, 4, 4, 4), (0, 8, 4, 4), (4, 8, 4, 4), (8, 8, 4, 4)],
    "9": grid(3),
    "16": grid(4),
}

W, H = CFG.get("screen", [1920, 1080])
if CFG.get("layout"):
    cells = LAYOUTS.get(str(CFG["layout"])) or sys.exit(f"config.json: unknown layout {CFG['layout']!r}")
    AW = min(W, H * 16 // 9)  # the wall is 16:9, centred on the screen
    AH = AW * 9 // 16
    SPOTS = [((W - AW) // 2 + x * AW // 12, (H - AH) // 2 + y * AH // 12, w * AW // 12, h * AH // 12)
             for x, y, w, h in cells]
    BIG = [w > 4 for _, _, w, _ in cells]  # large tiles get the Medium stream
else:  # a plain grid of any size
    COLS, ROWS = CFG.get("grid", [3, 3])
    TW = min(W // COLS, (H // ROWS) * 16 // 9)  # keep every tile 16:9 and the grid on the screen
    TH = TW * 9 // 16
    SPOTS = [((W - COLS * TW) // 2 + (i % COLS) * TW, (H - ROWS * TH) // 2 + (i // COLS) * TH, TW, TH)
             for i in range(COLS * ROWS)]
    BIG = [False] * len(SPOTS)
if len(NAMES) > len(SPOTS):
    sys.exit(f"config.json lists {len(NAMES)} cameras for {len(SPOTS)} tiles")


def streams_known():
    """The names of the cameras that have a stream in streams.json, or None if that file cannot be read yet."""
    try:
        with open(STREAMS) as f:
            return {str(c.get("name", "")).strip() for c in json.load(f)["cameras"] if c.get("streams")}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


HAVE = streams_known()
# A camera that has no stream (it was offline when the cameras were last found) leaves its tile empty. It must never
# stop the other tiles from starting, and so never stop the wall.
SKIPPED = [n for n in NAMES if n and HAVE is not None and n not in HAVE]
TILES = [(n, spot, big) for n, spot, big in zip(NAMES, SPOTS, BIG) if n and n not in SKIPPED]
# Players are numbered 1, 2, 3... with no gaps, but a tile with no camera (or no stream) leaves a gap on the wall. The logs
# and notes say which tile of the wall they mean; the players' own files (t1.sock, t1.log) use their own numbers.
POSITIONS = [k for k, (n, _, _) in enumerate(zip(NAMES, SPOTS, BIG), 1) if n and n not in SKIPPED]
ORDER = [n for n, _, _ in TILES]
RECTS = [spot for _, spot, _ in TILES]
MEDIUM = [big for _, _, big in TILES]
if not ORDER:  # not set up yet: the service has nothing to do, which is not a failure
    reason = ("none of the chosen cameras has a stream: open the web page and find the cameras again" if SKIPPED
              else "no cameras chosen yet: open the web page")
    if sys.argv[1:2] == ["run"]:
        print(reason, file=sys.stderr, flush=True)
        sys.exit(0)
    sys.exit(reason)
DEFAULT_VARIANT = "rtsps+zc"  # encrypted stream, zero-copy decode
os.makedirs(DIR, mode=0o700, exist_ok=True)


_DEBUG, _DEBUG_LOCK = None, threading.Lock()


def debug():
    """debug.py, which sits beside this file (scripts run isolated, so it cannot simply be imported). Loaded once."""
    global _DEBUG
    with _DEBUG_LOCK:
        if _DEBUG is None:
            spec = importlib.util.spec_from_file_location("pi_view_debug", os.path.join(os.path.dirname(os.path.abspath(__file__)), "debug.py"))
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _DEBUG = module
    return _DEBUG


def send(pid, sig):
    """Signal a process that may have ended a moment ago (which is not an error)."""
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, sig)


def alive(pid):
    """True only if the process is running. A finished child nobody has collected (a zombie) is NOT alive."""
    try:
        if os.waitpid(pid, os.WNOHANG)[0] == pid:  # collect it if it is our own finished child
            return False
    except ChildProcessError:
        pass  # not our child: fall through to the state check
    try:
        state = open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()[0]
    except FileNotFoundError:
        return False
    return state != "Z"


def config():
    rules = ['    <windowRule identifier="pi-view-*">\n      <serverDecoration>no</serverDecoration>\n'
             '      <skipTaskbar>yes</skipTaskbar>\n    </windowRule>']
    for i in range(len(ORDER)):
        x, y, w, h = RECTS[i]
        rules.append(
            f'    <windowRule identifier="pi-view-{i + 1}">\n'
            f'      <action name="MoveTo" x="{x}" y="{y}"/>\n'
            f'      <action name="ResizeTo" width="{w}" height="{h}"/>\n'
            f"    </windowRule>"
        )
    xml = '<?xml version="1.0"?>\n<labwc_config>\n  <windowRules>\n' + "\n".join(rules) + "\n  </windowRules>\n</labwc_config>\n"
    d = f"{HOME}/.config/labwc"
    os.makedirs(d, exist_ok=True)
    path = f"{d}/rc.xml"
    if os.path.exists(path):
        with open(path) as f:
            if f.read() == xml:
                return False  # already in place
        os.replace(path, path + ".bak")
    with open(path, "w") as f:
        f.write(xml)
    print("wrote", path)
    return True


def wayland_socket():
    for n in sorted(os.listdir(RT)):
        if n.startswith("wayland-") and not n.endswith(".lock"):
            return n
    return None


def wayland_display():
    return wayland_socket() or sys.exit("no Wayland socket in %s: is labwc running on the console?" % RT)


def labwc_pid():
    r = subprocess.run(["pgrep", "-x", "-u", str(UID), "labwc"], capture_output=True, text=True)
    return int(r.stdout.split()[0]) if r.stdout.strip() else None


def launch(i, quality, hwdec, env, by_name):
    """Start the player for tile i (0-based) and return its pid."""
    cam = by_name[ORDER[i]]
    url = cam["streams"].get(quality) or cam["streams"].get("low") or cam["streams"].get("medium")
    # Optional per-tile experiment, read on every launch: ~/.local/state/pi-view/variants.json  {"2": "udp", "7": "rtsps"}
    default = DEFAULT_VARIANT + ("+med" if MEDIUM[i] else "")
    try:
        variant = json.load(open(f"{DIR}/variants.json")).get(str(i + 1), default)
    except (FileNotFoundError, ValueError):
        variant = default
    tokens = set(variant.split("+"))  # e.g. "rtsps+sw": rtsps = encrypted, sw = software decode, gpu = classic gpu video output
    transport = "udp" if "udp" in tokens else "tcp"
    extra = []
    if "sw" in tokens:  # decode this tile on the CPU instead of the shared hardware decoder
        hwdec = "no"
    if "zc" in tokens:  # zero-copy: decoder buffers go straight to the compositor, no copy through CPU memory
        hwdec = "v4l2m2m"
        extra.append("--vo=dmabuf-wayland")
    if "gpu" in tokens:  # the plain OpenGL output instead of the default (libplacebo/Vulkan) one
        extra.append("--vo=gpu")
    for t in tokens:  # "fps15": show at most 15 frames per second (drops frames before they are drawn)
        if t.startswith("fps") and t[3:].isdigit():
            extra.append(f"--vf=fps={int(t[3:])}")
    chosen = QUALITY.get(ORDER[i])
    if chosen:  # the camera's own setting wins over the tile's size, and over an experiment's "med"
        url = cam["streams"].get(chosen) or url
    elif "med" in tokens:  # this tile uses the Medium stream (more frames per second on cameras whose Low stream is choppy)
        url = cam["streams"].get("medium") or url
    if "rtsps" in tokens:  # encrypted stream: TLS on 7441 with SRTP, as the console offers it
        url = url.replace("rtsp://", "rtsps://", 1).replace(":7447/", ":7441/", 1) + "?enableSrtp"
    cmd = [
        "mpv", f"--wayland-app-id=pi-view-{i + 1}", f"--title=pi-view-{i + 1}",
        "--no-terminal", "--no-audio", "--no-osc", "--no-input-default-bindings",
        "--profile=low-latency", "--cache=no", f"--demuxer-lavf-o=rtsp_transport={transport}",
        f"--hwdec={hwdec}", f"--geometry={RECTS[i][2]}x{RECTS[i][3]}", "--keepaspect=yes",
        # fill the tile by cropping, unless this camera is set to show its whole picture
        "--panscan=0.0" if ORDER[i] in CFG.get("fit", []) else "--panscan=1.0",
        f"--input-ipc-server={IPC}/t{i + 1}.sock",
        f"--log-file={LOGS}/t{i + 1}.log", "--msg-level=all=info,vd=v,vo=v",
        *extra,
        url,
    ]
    return subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True).pid


def setup():
    with open(STREAMS) as f:
        data = json.load(f)
    by_name = {c["name"].strip(): c for c in data["cameras"] if c.get("streams")}
    missing = [n for n in ORDER if n not in by_name]  # streams.json changed since this program started
    if missing:
        sys.exit("no stream for: %s (check the names in config.json, or run discover.py again)" % ", ".join(missing))
    if SKIPPED:
        print("no stream for: %s; those tiles stay empty until the cameras are found again" % ", ".join(SKIPPED),
              file=sys.stderr, flush=True)
    os.makedirs(LOGS, mode=0o700, exist_ok=True)
    os.makedirs(IPC, mode=0o700, exist_ok=True)
    with open(MAP + ".tmp", "w") as f:  # tells the debug bundle which tile each player is
        json.dump(POSITIONS, f)
    os.replace(MAP + ".tmp", MAP)
    env = dict(os.environ, XDG_RUNTIME_DIR=RT, WAYLAND_DISPLAY=wayland_display())
    return by_name, env


def gone_within(pid, seconds):
    deadline = time.time() + seconds
    while alive(pid):
        if time.time() > deadline:
            return False
        time.sleep(0.05)
    return True


def end_players(pids):
    """Close the players one at a time. Closing them all at once has crashed the Pi's video decoder driver."""
    for pid in pids:
        if not alive(pid):
            continue
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGTERM)
            if not gone_within(pid, 5):
                os.kill(pid, signal.SIGKILL)
                gone_within(pid, 2)
        time.sleep(0.3)  # give the driver a moment to finish with that decoder


def start(quality, hwdec):
    by_name, env = setup()
    pids = []
    for i in range(len(ORDER)):
        pids.append(launch(i, quality, hwdec, env, by_name))
        with open(PIDS, "w") as f:  # as they start, so a stop in the middle still finds them
            f.write("\n".join(map(str, pids)))
        time.sleep(0.6)  # stagger so the console is not hit with nine setups at once
    print(f"started {len(pids)} players: quality={quality} hwdec={hwdec}", flush=True)


def restart(n, quality, hwdec):
    """Restart tile n (1-based), killing its old player first if it is still there."""
    by_name, env = setup()
    pids = [int(x) for x in open(PIDS).read().split()]
    old = pids[n - 1]
    if alive(old):
        os.kill(old, signal.SIGTERM)
        time.sleep(1)
    pids[n - 1] = launch(n - 1, quality, hwdec, env, by_name)
    with open(PIDS, "w") as f:
        f.write("\n".join(map(str, pids)))
    print(f"restarted tile {POSITIONS[n - 1]} ({ORDER[n - 1]}): quality={quality} hwdec={hwdec}")


def shutting_down():
    """True while the players are ending because the wall is going away, not because a stream dropped."""
    if labwc_pid() is None:
        return True
    r = subprocess.run(["systemctl", "is-system-running"], capture_output=True, text=True)
    return r.stdout.strip() == "stopping"


WATCH_PID = f"{DIR}/watch.pid"
DROPS = f"{DIR}/drops.log"
TV_LOG = f"{DIR}/tv.log"
# A player's log only grows while that player runs (mpv empties it when it starts), and the other logs only grow.
LOG_MAX = int(os.environ.get("PI_VIEW_LOG_MAX", 50 * 1024 * 1024))  # bytes: a player is restarted when its log is this big
TEXT_MAX = int(os.environ.get("PI_VIEW_TEXT_MAX", 5 * 1024 * 1024))  # bytes: the drop, sample and TV logs are cut to a fifth
TRIM_EVERY = float(os.environ.get("PI_VIEW_TRIM_EVERY", 600))  # seconds between looks at how big the logs are
TV_OFF = f"{DIR}/tv-off"  # exists while tv.py has put the TV in standby
CONSOLE_PORT = int(os.environ.get("PI_VIEW_CONSOLE_PORT", 7441))  # where the UniFi console serves the encrypted streams


def console_reply(timeout=3):
    """How many milliseconds the UniFi console takes to accept a connection for streams, or None if it does not."""
    try:
        with open(STREAMS) as f:
            host = json.load(f)["host"]
        start = time.monotonic()
        with socket.create_connection((host, CONSOLE_PORT), timeout=timeout):
            pass
        return max(1, round((time.monotonic() - start) * 1000))
    except (OSError, ValueError, KeyError, TypeError):
        return None


class Notes:
    """Watches for the Pi's video decoder failing, which takes the whole wall down, and for most tiles stalling at once.

    Either way a debug bundle is saved. If the decoder failed and the wall really is down, the Pi is restarted."""
    PACE = float(os.environ.get("PI_VIEW_PACE", "1"))  # the tests run it faster
    LOOK_EVERY, WAIT = 10 * PACE, 30 * PACE   # seconds between looks at the kernel's log; how long after a fault before judging the wall
    GROUP_MIN = 3                              # this many tiles stalling within a minute is one event, not three
    GROUP_WAIT, GROUP_EVERY = 10 * PACE, 120 * PACE   # seconds to let the rest of the group stall; between lines for a long one

    def __init__(self):
        self.debug = None
        self.next_look, self.fault, self.busy = 0, None, False
        self.stalls = {}   # tile -> when it last stalled
        self.group_at = float("-inf")

    def lib(self):
        self.debug = self.debug or debug()
        return self.debug

    def stalled(self, now, tile):
        self.stalls = {i: t for i, t in self.stalls.items() if now - t < 60}
        self.stalls[tile] = now
        if len(self.stalls) >= self.GROUP_MIN and now - self.group_at >= self.GROUP_EVERY:
            self.group_at = now
            threading.Thread(target=self.report_group, args=(now,), daemon=True).start()

    def report_group(self, started):
        """Several cameras stalling together is rarely the Pi's doing. Write one line that says which, how many tiles
        still play, and whether the console answers, so the next such event shows where to look. Never keeps the wall
        waiting: it runs on its own thread."""
        try:
            time.sleep(self.GROUP_WAIT)  # the last cameras of the group stall a few seconds after the first
            tiles = sorted(i for i, t in dict(self.stalls).items() if t >= started - 60)
            playing = count_playing()
            ms = console_reply()
            answer = f"the UniFi console answered in {ms} ms" if ms is not None else "the UniFi console did not answer"
            names = ", ".join(f"tile {POSITIONS[i]} {ORDER[i]}" for i in tiles)
            with open(DROPS, "a") as f:
                f.write(f"{time.strftime('%F %T')} GROUP {len(tiles)} tiles stalled together: {names}; "
                        f"{playing} of {len(ORDER)} tiles playing; {answer}\n")
        except Exception as e:  # a note about trouble must never be trouble
            print(f"group stall note: {type(e).__name__}: {e}", file=sys.stderr, flush=True)

    def look(self, now, total):
        if self.busy:
            return
        try:
            if now >= self.next_look:
                self.next_look = now + self.LOOK_EVERY
                if self.fault is None:
                    found = self.lib().new_fault()
                    if found:
                        self.fault = (now, *found)
            if self.fault and now - self.fault[0] >= self.WAIT:
                fault, self.fault = self.fault, None
                self.work(self.react, fault)
            elif self.fault is None and len(self.stalls) >= max(2, (total + 1) // 2) \
                    and self.lib().stalled_wall(total, self.lib().problems(), now):
                self.stalls = {}
                self.work(self.save_stalls)
        except Exception as e:  # watching for trouble must never stop the wall
            print(f"watching for decoder trouble: {type(e).__name__}: {e}", file=sys.stderr, flush=True)

    def work(self, job, *args):
        self.busy = True

        def go():
            try:
                job(*args)
            except Exception as e:
                print(f"debug bundle: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
            finally:
                self.busy = False

        threading.Thread(target=go, daemon=True).start()

    def react(self, fault):
        _, kind, what = fault
        d, pace = self.lib(), self.PACE
        d.react(kind, what, wall=lambda: (count_playing(), len(ORDER)), tv_off=lambda: os.path.exists(TV_OFF),
                restart=lambda: d.restart_pi(lambda seconds: time.sleep(seconds * pace)),
                wait=lambda seconds: time.sleep(seconds * pace))

    def save_stalls(self):
        d = self.lib()
        found = d.new_fault()  # the kernel's message may have come in the last few seconds
        if found:
            return self.react((time.time(), *found))
        try:
            bundle = d.build("wall-stalled")
        except (RuntimeError, OSError):  # not safely, or the card is full: the note is still worth keeping
            bundle = None
        d.record("wall-stalled", "Most of the cameras stalled at once", "kept",
                 "The kernel showed no decoder trouble, so this looks like the network or the cameras, and nothing was restarted.",
                 bundle)


def trim(path):
    """Cut a log that has grown past TEXT_MAX down to its newest fifth, in whole lines. Whoever writes to it opens it
    each time, so putting a new file in its place is safe."""
    keep = TEXT_MAX // 5
    try:
        if os.path.getsize(path) <= TEXT_MAX:
            return
        with open(path, "rb") as f:
            f.seek(-keep, os.SEEK_END)
            data = f.read().split(b"\n", 1)[-1]
        with open(path + ".tmp", "wb") as f:
            f.write(data)
        os.replace(path + ".tmp", path)
    except OSError:
        pass


def log_size(i):
    try:
        return os.path.getsize(f"{LOGS}/t{i + 1}.log")
    except OSError:
        return 0


def stop_when_off():
    """True if the settings say the cameras should be stopped while the TV is off (read each time: the page changes it)."""
    try:
        with open(f"{CONF}/config.json") as f:
            return json.load(f).get("stopWhenTvOff") is True
    except (OSError, ValueError, AttributeError):
        return False


def watch(quality, hwdec):
    """Supervisor: restart any tile whose player has ended, log each drop, back off if one keeps failing."""
    by_name, env = setup()
    debug()  # load it now: asking the players needs it, and a failure here should be seen at once, not look like stalls
    with open(WATCH_PID, "w") as f:
        f.write(str(os.getpid()))
    last_start = {}   # tile -> time of last (re)start
    fails = {}        # tile -> consecutive quick failures
    btime = next(int(l.split()[1]) for l in open("/proc/stat") if l.startswith("btime"))
    for i, pid in enumerate(int(x) for x in open(PIDS).read().split()):
        try:  # when the player already running for this tile actually started
            ticks = int(open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()[19])
            last_start[i] = btime + ticks / os.sysconf("SC_CLK_TCK")
        except Exception:
            last_start[i] = time.time()
    pending = {}      # tile -> time at which to restart it (restarts never block detection of other drops)
    # Stall detection: a player that is alive but whose stream clock (mpv time-pos) has stopped is stuck.
    stall_pace = float(os.environ.get("PI_VIEW_STALL_PACE", "1"))  # the tests run it faster
    STALL_EVERY, STALL_AFTER, STALL_WARMUP = 5 * stall_pace, 20 * stall_pace, 20 * stall_pace   # seconds: check interval, no-progress limit, grace after start
    last_pos, moved_at = {}, {}   # tile -> last time-pos seen / when it last changed
    next_check = {}               # tile -> when to query it next
    term_at = {}                  # tile -> when we sent SIGTERM to a stalled player (SIGKILL follows if it lingers)
    SETTLE = 2                    # seconds a player must have been gone before it counts as a drop
    gone = {}                     # tile -> when its player was first seen gone
    notes = Notes()               # decoder crashes and mass stalls: saves a bundle, and may restart the Pi
    asleep = False                # the TV is off and the settings say to stop the cameras meanwhile
    next_trim = 0.0               # when to look at how big the logs have grown
    while True:
        want_sleep = os.path.exists(TV_OFF) and stop_when_off()
        if want_sleep and not asleep:
            pending.clear()
            gone.clear()
            term_at.clear()
            with contextlib.suppress(FileNotFoundError, ValueError):
                end_players([int(x) for x in open(PIDS).read().split()])
            with contextlib.suppress(FileNotFoundError):
                os.remove(PIDS)  # nothing of ours is running, so no stale process number is left to be reused
            asleep = True
            print("TV is off: cameras stopped until it wakes", flush=True)
        if asleep:
            if want_sleep:
                time.sleep(1)
                continue
            start(quality, hwdec)  # the TV is back, or the setting was turned off
            for i in range(len(ORDER)):
                last_start[i] = moved_at[i] = time.time()
            last_pos.clear()
            fails.clear()
            asleep = False
            print("TV is on: cameras started", flush=True)
            continue
        notes.look(time.time(), len(ORDER))
        try:
            pids = [int(x) for x in open(PIDS).read().split()]
        except Exception:
            time.sleep(1)
            continue
        now = time.time()
        changed = False
        if now >= next_trim:
            next_trim = now + TRIM_EVERY
            for path in (DROPS, SAMPLES, TV_LOG):
                trim(path)
            for i, pid in enumerate(pids):  # one player at a time: a player that starts again starts its log again
                if i not in pending and i not in term_at and alive(pid) and log_size(i) > LOG_MAX:
                    print(f"tile {POSITIONS[i]}: its player's log is {log_size(i) // 1048576} MB, so the player is restarted", flush=True)
                    send(pid, signal.SIGTERM)
                    term_at[i] = now
                    break
        due = [] if os.path.exists(TV_OFF) else [
            i for i, pid in enumerate(pids)
            if i not in pending and i not in term_at and now >= next_check.get(i, 0)
            and now - last_start.get(i, 0) > STALL_WARMUP and alive(pid)]
        got = ipc_get_many([i + 1 for i in due], "time-pos") if due else {}
        if due:
            now = time.time()  # the asking took a moment
        for i, pid in enumerate(pids):
            if i in pending:
                continue
            if alive(pid):
                if now - last_start.get(i, 0) > 120:
                    fails[i] = 0  # it has stayed up for two minutes: forget earlier failures
                if i in term_at:
                    if now - term_at[i] > 5:  # ignored SIGTERM: force it
                        send(pid, signal.SIGKILL)
                        term_at[i] = float("inf")
                elif os.path.exists(TV_OFF):
                    moved_at[i] = now  # TV is off on purpose: no stall checks, and a fresh grace period when it wakes
                elif now >= next_check.get(i, 0) and now - last_start.get(i, 0) > STALL_WARMUP:
                    next_check[i] = now + STALL_EVERY
                    pos = got.get(i + 1)
                    if isinstance(pos, (int, float)) and pos != last_pos.get(i):
                        last_pos[i] = pos
                        moved_at[i] = now  # the stream clock moved, so frames are flowing
                    elif now - max(moved_at.get(i, 0), last_start.get(i, 0)) >= STALL_AFTER:
                        idle = now - max(moved_at.get(i, 0), last_start.get(i, 0))
                        with open(DROPS, "a") as f:
                            f.write(f"{time.strftime('%F %T')} tile {POSITIONS[i]} {ORDER[i]} STALLED (no video progress for {idle:.0f}s); stopping player\n")
                        send(pid, signal.SIGTERM)
                        term_at[i] = now
                        notes.stalled(now, i)
                continue
            # A stop or a shutdown ends the players too, sometimes before this process is told. Wait, then check.
            seen = gone.setdefault(i, now)
            if now - seen < SETTLE or shutting_down():
                continue
            del gone[i]
            up = seen - last_start.get(i, seen)
            fails[i] = fails.get(i, 0) + 1 if up < 60 else 1
            delay = min(3 * 2 ** (fails[i] - 1), 60)
            if i in term_at:
                del term_at[i]  # the stall was already logged; this is just the player we stopped
            else:
                with open(DROPS, "a") as f:  # stamped with when it was seen, not when it is restarted
                    at = time.strftime("%F %T", time.localtime(seen))
                    f.write(f"{at} tile {POSITIONS[i]} {ORDER[i]} ended after {up:.0f}s; restart in {delay}s\n")
            pending[i] = seen + delay
        for i, when in list(pending.items()):
            if now >= when:
                pids[i] = launch(i, quality, hwdec, env, by_name)
                last_start[i] = time.time()
                moved_at[i] = last_start[i]
                last_pos.pop(i, None)
                del pending[i]
                changed = True
        if changed:
            tmp = PIDS + ".tmp"
            with open(tmp, "w") as f:
                f.write("\n".join(map(str, pids)))
            os.replace(tmp, PIDS)
        time.sleep(1)


SAMPLE_PID = f"{DIR}/sample.pid"
SAMPLES = f"{DIR}/samples.log"


def meminfo(key):
    for line in open("/proc/meminfo"):
        if line.startswith(key + ":"):
            return int(line.split()[1]) // 1024  # MB
    return -1


def rss_mb(pids):
    kb = 0
    for pid in pids:
        try:
            kb += next(int(l.split()[1]) for l in open(f"/proc/{pid}/status") if l.startswith("VmRSS"))
        except Exception:
            pass
    return kb // 1024


def sample(interval, record_pid=True):
    """Append one line every `interval` seconds: live tiles, average CPU, memory, temperature, throttling."""
    if record_pid:
        with open(SAMPLE_PID, "w") as f:
            f.write(str(os.getpid()))
    t0, i0 = cpu_sample()
    while True:
        time.sleep(interval)
        t1, i1 = cpu_sample()
        busy = 100 * (1 - (i1 - i0) / (t1 - t0))
        t0, i0 = t1, i1
        try:
            pids = [int(x) for x in open(PIDS).read().split()]
        except Exception:
            pids = []
        live = [p for p in pids if alive(p)]
        temp = vc("measure_temp").replace("temp=", "").replace("'C", "")
        with open(SAMPLES, "a") as f:
            f.write(
                f"{time.strftime('%Y-%m-%d %H:%M:%S')} alive={len(live)}/{len(pids)} cpu={busy:.0f}% "
                f"mem_avail={meminfo('MemAvailable')}MB mpv_rss={rss_mb(live)}MB temp={temp}C "
                f"throttled={vc('get_throttled').replace('throttled=', '')}\n"
            )


def stop():
    try:
        os.kill(int(open(SAMPLE_PID).read()), signal.SIGTERM)
        os.remove(SAMPLE_PID)
        print("stopped sampler")
    except (FileNotFoundError, ProcessLookupError, ValueError):
        pass
    try:  # stop the supervisor first so it does not restart what we are about to stop
        supervisor = int(open(WATCH_PID).read())
        os.kill(supervisor, signal.SIGTERM)
        print("stopped supervisor")
        gone_within(supervisor, 90)  # the service's supervisor closes its players before it goes
        os.remove(WATCH_PID)
    except (FileNotFoundError, ProcessLookupError, ValueError):
        pass
    try:
        pids = [int(x) for x in open(PIDS).read().split()]
    except FileNotFoundError:
        return print("no pid file; nothing started by this script")
    end_players(pids)
    with contextlib.suppress(FileNotFoundError):
        os.remove(PIDS)
    print("stopped", len(pids), "players")


def only_one():
    """Hold a lock for as long as this process supervises, so two walls cannot run at once."""
    lock = open(f"{DIR}/lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("the wall is already running (systemctl --user stop pi-view)")
    return lock


def run():
    """The service: wait for the compositor, place the tiles, start them and supervise them."""
    deadline = time.time() + 300
    while not (labwc_pid() and wayland_socket()):
        if time.time() > deadline:
            sys.exit("labwc did not appear")  # systemd tries again
        time.sleep(1)
    for path in (PIDS, WATCH_PID, SAMPLE_PID):  # left over from before a reboot
        with contextlib.suppress(FileNotFoundError):
            os.remove(path)
    if config():
        os.kill(labwc_pid(), signal.SIGHUP)  # have labwc read the new tile positions
        time.sleep(1)

    def quit_wall(*_):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        with contextlib.suppress(FileNotFoundError):
            end_players([int(x) for x in open(PIDS).read().split()])
        for path in (PIDS, WATCH_PID):
            with contextlib.suppress(FileNotFoundError):
                os.remove(path)
        sys.exit(0)

    signal.signal(signal.SIGTERM, quit_wall)
    start("low", "v4l2m2m-copy")  # the default variant replaces the decoder named here
    threading.Thread(target=sample, args=(300, False), daemon=True).start()
    watch("low", "v4l2m2m-copy")


def count_playing():
    """How many tiles have a live player whose stream is advancing."""
    try:
        pids = [int(x) for x in open(PIDS).read().split()]
    except FileNotFoundError:
        pids = []
    before = ipc_get_many([i for i, pid in enumerate(pids, 1) if alive(pid)], "time-pos")
    time.sleep(3)
    after = ipc_get_many(list(before), "time-pos")
    return sum(1 for i, pos in before.items() if pos is not None and after[i] not in (None, pos))


def health():
    """Print how many tiles have a live player whose stream is advancing."""
    print(f"playing {count_playing()} of {len(ORDER)}")


def ipc_get(i, prop):
    """One property of player i, or None if it does not answer (including when it closes without answering)."""
    try:
        return debug().ask_player(f"{IPC}/t{i}.sock", prop, 2)
    except Exception:
        return None


def ipc_get_many(players, prop, wait=3):
    """{player: value or None} for several players, asked at the same time, so that players which do not answer cost
    one wait between them and not one wait each."""
    answers = {}

    def ask(i):
        answers[i] = ipc_get(i, prop)

    threads = [threading.Thread(target=ask, args=(i,), daemon=True) for i in players]
    for t in threads:
        t.start()
    end = time.monotonic() + wait
    for t in threads:
        t.join(max(0.0, end - time.monotonic()))
    return {i: answers.get(i) for i in players}


def cpu_sample():
    t = list(map(int, open("/proc/stat").readline().split()[1:]))
    return sum(t), t[3] + t[4]  # total, idle(+iowait)


def proc_ticks(pids):
    n = 0
    for pid in pids:
        try:
            f = open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()
            n += int(f[11]) + int(f[12])
        except Exception:
            pass
    return n


def vc(*a):
    try:
        return subprocess.check_output(["vcgencmd", *a], text=True).strip()
    except Exception:
        return "?"


def stats(seconds):
    try:
        pids = [int(x) for x in open(PIDS).read().split()]
    except FileNotFoundError:
        return print("No players are running (the cameras are stopped while the TV is off, or the wall is stopped).")
    live = [p for p in pids if alive(p)]
    t0, i0 = cpu_sample()
    p0 = proc_ticks(live)
    time.sleep(seconds)
    t1, i1 = cpu_sample()
    p1 = proc_ticks(live)
    busy = 100 * (1 - (i1 - i0) / (t1 - t0))
    mpv_cores = (p1 - p0) / (t1 - t0) * os.cpu_count()  # in cores' worth of CPU time
    print(f"players alive: {len(live)}/{len(pids)}   window {seconds}s")
    print(f"total CPU busy: {busy:.0f}% of {os.cpu_count()} cores   mpv total: {mpv_cores:.2f} cores")
    print(f"temp: {vc('measure_temp')}   throttled: {vc('get_throttled')}   arm clock: {vc('measure_clock', 'arm')}")
    print(f"{'tile':<5}{'camera':<28}{'video':<10}{'codec':<8}{'hwdec':<16}{'fps':<7}{'dec-drop':<9}{'vo-drop':<8}")
    for i, name in enumerate(ORDER, 1):  # i is the player; the tile is where it is on the wall
        w, h = ipc_get(i, "width"), ipc_get(i, "height")
        fps = ipc_get(i, "estimated-vf-fps")
        print(
            f"{POSITIONS[i - 1]:<5}{name[:27]:<28}{(f'{w}x{h}' if w else '-'):<10}"
            f"{str(ipc_get(i, 'video-codec') or '-').split(' ')[0][:7]:<8}{str(ipc_get(i, 'hwdec-current')):<16}"
            f"{(f'{fps:.1f}' if isinstance(fps, (int, float)) else '-'):<7}"
            f"{str(ipc_get(i, 'decoder-frame-drop-count')):<9}{str(ipc_get(i, 'frame-drop-count')):<8}"
        )


cmd = sys.argv[1] if len(sys.argv) > 1 else ""
if cmd == "run":
    held = only_one()
    run()
elif cmd == "health":
    health()
elif cmd == "config":
    config()
elif cmd == "start":
    only_one().close()
    start(sys.argv[2], sys.argv[3])
elif cmd == "restart":
    restart(int(sys.argv[2]), sys.argv[3], sys.argv[4])
elif cmd == "watch":
    held = only_one()
    watch(sys.argv[2], sys.argv[3])
elif cmd == "sample":
    sample(int(sys.argv[2]) if len(sys.argv) > 2 else 300)
elif cmd == "stop":
    stop()
elif cmd == "stats":
    stats(int(sys.argv[2]) if len(sys.argv) > 2 else 10)
else:
    sys.exit(__doc__)
