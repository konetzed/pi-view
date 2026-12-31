# SPDX-License-Identifier: AGPL-3.0-only
"""The service, the updater and rollback, with stand-ins for mpv, labwc and systemctl."""
import io
import json
import os
import shutil
import socket
import signal
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import time
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

FAKE_MPV = """
import json, socket, sys, time
path = next(a.split("=", 1)[1] for a in sys.argv if a.startswith("--input-ipc-server="))
import os
with open(os.environ["HOME"] + "/mpv.args", "a") as f:
    f.write(" ".join(sys.argv[1:]) + "\\n")
if os.path.exists(path):
    os.remove(path)
import signal
def note(what):
    with open(os.environ["HOME"] + "/ends", "a") as f:
        f.write(f"{what} {path}\\n")
def end(*_):
    note("asked")
    time.sleep(0.3)  # closing a decoder takes a moment
    note("gone")
    sys.exit(0)
signal.signal(signal.SIGTERM, end)
server = socket.socket(socket.AF_UNIX)
server.bind(path)
server.listen()
while True:
    client, _ = server.accept()
    client.recv(4096)
    if os.path.exists(os.environ["HOME"] + "/closing"):  # a player that is shutting down closes without answering
        client.close()
        continue
    if os.path.exists(os.environ["HOME"] + "/hang"):  # a player that takes the request and never answers
        time.sleep(10)
        client.close()
        continue
    stuck = os.path.exists(os.environ["HOME"] + "/frozen") or os.path.exists(os.environ["HOME"] + "/frozen-" + os.path.basename(path))  # a player whose decoder has hung shows the same time for ever
    reply = (json.dumps({"data": 1.0 if stuck else time.monotonic(), "error": "success", "request_id": 7}) + "\\n").encode()
    if os.path.exists(os.environ["HOME"] + "/split"):  # the reply may arrive in pieces, cut anywhere
        client.sendall(reply[:20])
        time.sleep(0.3)
        client.sendall(reply[20:])
    else:
        client.sendall(reply)
    client.close()
"""

# Only what update.py asks of systemd: restart starts "tiles.py run" from ~/pi-view.
FAKE_SYSTEMCTL = """
import os, signal, subprocess, sys, time
home = os.environ["HOME"]
pidfile = home + "/service.pid"
args = [a for a in sys.argv[1:] if a != "--user"]
def running():
    try:
        pid = int(open(pidfile).read())
        return pid if open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()[0] != "Z" else None
    except (OSError, ValueError):
        return None
def stop():
    pid = running()
    if pid:
        os.kill(pid, signal.SIGTERM)
        for _ in range(50):
            if not running():
                break
            time.sleep(0.1)
webflag = home + "/web-running"
if "pi-view-web.service" in args:
    if args[0] == "restart":
        open(webflag, "w").close()
    elif args[0] == "disable" and os.path.exists(webflag):
        os.remove(webflag)
    elif args[0] == "is-active":
        print("active" if os.path.exists(webflag) else "inactive")
elif args[0] == "stop":
    stop()
elif args[0] == "restart":
    stop()
    p = subprocess.Popen([sys.executable, "-I", home + "/pi-view/tiles.py", "run"], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    open(pidfile, "w").write(str(p.pid))
elif args[0] == "is-active":
    time.sleep(0.5)
    print("active" if running() else "failed")
"""

DRIVER = """
import os, sys
sys.path.insert(0, os.environ["REPO"])
import update
update.WAIT = 12
update.download = lambda tag: open(os.environ["HOME"] + "/dl/" + tag + ".tar.gz", "rb").read()
update.latest_tag = lambda: os.environ["LATEST"]
update.main(sys.argv[1:])
"""


def alive(pid):
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


class PiView(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        for d in ("bin", "run", "dl", ".config/pi-view"):
            os.makedirs(f"{self.home}/{d}")
        open(f"{self.home}/run/wayland-0", "w").close()
        self.labwc = subprocess.Popen(
            [sys.executable, "-c", "import signal,time; signal.signal(signal.SIGHUP, signal.SIG_IGN); time.sleep(600)"])
        self.addCleanup(self.labwc.wait)
        self.addCleanup(self.labwc.kill)
        self.script("mpv", FAKE_MPV)
        self.script("systemctl", FAKE_SYSTEMCTL)
        with open(f"{self.home}/kernel", "w") as f:
            f.write("[    1.000000] boot\n")
        self.script("dmesg", f'import sys; sys.stdout.write(open("{self.home}/kernel").read())')
        self.script("sudo", f'''import sys
with open("{self.home}/sudo.calls", "a") as f:
    f.write(" ".join(sys.argv[1:]) + "\\n")''')
        self.script("pgrep", f"""
            try:
                if open("/proc/{self.labwc.pid}/stat").read().rsplit(")", 1)[1].split()[0] != "Z":
                    print({self.labwc.pid})
            except OSError:
                pass
            """)
        self.env = dict(os.environ, HOME=self.home, XDG_RUNTIME_DIR=f"{self.home}/run", REPO=REPO, PI_VIEW_PACE="0.1",
                        PATH=f"{self.home}/bin:{os.environ['PATH']}")
        names = [f"cam {i}" for i in range(4)]
        with open(f"{self.home}/.config/pi-view/config.json", "w") as f:
            json.dump({"grid": [2, 2], "cameras": names}, f)
        with open(f"{self.home}/.config/pi-view/streams.json", "w") as f:
            json.dump({"cameras": [{"name": n, "streams": {"low": "rtsp://192.0.2.1:7447/x"}} for n in names]}, f)
        self.addCleanup(self.stop_service)

    def script(self, name, body):
        path = f"{self.home}/bin/{name}"
        with open(path, "w") as f:
            f.write(f"#!{sys.executable}\n" + textwrap.dedent(body))
        os.chmod(path, 0o755)

    def stop_service(self):
        subprocess.run([f"{self.home}/bin/systemctl", "--user", "stop", "pi-view.service"], env=self.env)

    def release(self, tag, broken=False, web=True):
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w:gz") as archive:
            def add(name, data, mode=0o644):
                info = tarfile.TarInfo(f"pi-view-{tag[1:]}/{name}")
                info.size, info.mode = len(data), mode
                archive.addfile(info, io.BytesIO(data))
            add("VERSION", f"{tag[1:]}\n".encode())
            with open(f"{REPO}/pi-view", "rb") as f:
                add("pi-view", f.read(), 0o644)  # a release file need not arrive executable; the updater makes it so
            if web:
                for name in ("web.py", "web/index.html"):
                    with open(f"{REPO}/{name}", "rb") as f:
                        add(name, f.read())
            for name in ("tiles.py", "debug.py", "discover.py", "tv.py", "update.py"):
                with open(f"{REPO}/{name}", "rb") as f:
                    add(name, b"raise SystemExit(1)\n" if broken and name == "tiles.py" else f.read())
            for name in os.listdir(f"{REPO}/systemd"):
                if not web and name == "pi-view-web.service":
                    continue
                with open(f"{REPO}/systemd/{name}", "rb") as f:
                    add(f"systemd/{name}", f.read())
        with open(f"{self.home}/dl/{tag}.tar.gz", "wb") as f:
            f.write(out.getvalue())

    def update(self, *args, latest="v0.1.0"):
        return subprocess.run([sys.executable, "-c", DRIVER, *args], env=dict(self.env, LATEST=latest),
                              capture_output=True, text=True, timeout=120)

    def tiles(self, *args):
        return subprocess.run([sys.executable, "-I", f"{REPO}/tiles.py", *args], env=self.env,
                              capture_output=True, text=True, timeout=60)

    def test_service_runs_and_stops_cleanly(self):
        service = subprocess.Popen([sys.executable, "-I", f"{REPO}/tiles.py", "run"], env=self.env,
                                   stdout=subprocess.DEVNULL)
        self.addCleanup(service.kill)
        time.sleep(5)
        self.assertIn("playing 4 of 4", self.tiles("health").stdout)
        self.assertIn("already running", self.tiles("start", "low", "no").stderr)
        with open(f"{self.home}/.local/state/pi-view/tiles.pids") as f:
            pids = f.read().split()
        service.send_signal(signal.SIGTERM)
        self.assertEqual(service.wait(10), 0)
        time.sleep(1)
        for pid in pids:
            self.assertFalse(alive(pid), f"player {pid} is still running")

    def test_players_are_closed_one_at_a_time(self):
        service = subprocess.Popen([sys.executable, "-I", f"{REPO}/tiles.py", "run"], env=self.env,
                                   stdout=subprocess.DEVNULL)
        self.addCleanup(service.kill)
        time.sleep(5)
        service.send_signal(signal.SIGTERM)
        self.assertEqual(service.wait(20), 0)
        with open(f"{self.home}/ends") as f:
            lines = [line.split() for line in f]
        self.assertEqual([what for what, _ in lines], ["asked", "gone"] * 4, lines)
        for asked, closed in zip(lines[::2], lines[1::2]):
            self.assertEqual(asked[1], closed[1], "the next is asked only when the last has gone")

    def test_only_real_drops_are_logged(self):
        service = subprocess.Popen([sys.executable, "-I", f"{REPO}/tiles.py", "run"], env=self.env,
                                   stdout=subprocess.DEVNULL)
        self.addCleanup(service.kill)
        time.sleep(5)
        state = f"{self.home}/.local/state/pi-view"

        def players():
            with open(f"{state}/tiles.pids") as f:
                return [int(x) for x in f.read().split()]

        def drops():
            try:
                with open(f"{state}/drops.log") as f:
                    return f.read().splitlines()
            except FileNotFoundError:
                return []

        first = players()[0]
        os.kill(first, signal.SIGKILL)  # one stream drops while everything else is fine
        time.sleep(7)
        self.assertEqual(len(drops()), 1, drops())
        self.assertNotEqual(players()[0], first)

        for pid in players():  # a stop: the players end just before the service is told
            os.kill(pid, signal.SIGKILL)
        time.sleep(0.5)
        service.send_signal(signal.SIGTERM)
        service.wait(10)
        self.assertEqual(len(drops()), 1, drops())

    def test_no_drops_logged_when_the_compositor_goes(self):
        service = subprocess.Popen([sys.executable, "-I", f"{REPO}/tiles.py", "run"], env=self.env,
                                   stdout=subprocess.DEVNULL)
        self.addCleanup(service.kill)
        time.sleep(5)
        with open(f"{self.home}/.local/state/pi-view/tiles.pids") as f:
            pids = [int(x) for x in f.read().split()]
        self.labwc.kill()  # what a reboot does first: the screen goes, then the players
        self.labwc.wait()
        for pid in pids:
            os.kill(pid, signal.SIGKILL)
        time.sleep(5)
        self.assertFalse(os.path.exists(f"{self.home}/.local/state/pi-view/drops.log"))
        service.send_signal(signal.SIGTERM)
        service.wait(10)

    def test_the_pi_view_command_lists_what_it_can_do(self):
        shutil.copytree(REPO, f"{self.home}/pi-view", ignore=shutil.ignore_patterns(".git", "tests"))
        run = lambda *a: subprocess.run([f"{self.home}/pi-view/pi-view", *a], env=self.env, capture_output=True, text=True)  # noqa: E731
        listed = run().stdout
        for word in ("status", "debug", "problems", "upgrade", "rollback", "check", "code", "unpair", "restart", "tv on|off"):
            self.assertIn(f"pi-view {word}", listed)
        self.assertEqual(run("help").stdout, listed)
        bad = run("nonsense")
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("unknown command", bad.stderr)
        self.assertNotEqual(run("unpair").returncode, 0)  # needs an ID or "all"
        self.assertNotEqual(run("bundles", "delete").returncode, 0)  # needs a name or "all"
        self.assertNotEqual(run("tv", "sideways").returncode, 0)
        self.assertEqual(run("drops").stdout.strip(), "No drops have been logged.")

        commands = [line.split()[1] for line in listed.splitlines() if line.startswith("  pi-view ") and "COMMAND" not in line]
        self.assertGreaterEqual(len(commands), 18)
        for name in commands:  # every command explains itself, both ways, and does nothing else when asked
            self.assertEqual(run("help", name).stdout, run(name, "--help").stdout, name)
            self.assertTrue(run("help", name).stdout.startswith(f"pi-view {name}"), name)
        self.assertNotEqual(run("help", "nonsense").returncode, 0)
        self.assertFalse(os.path.exists(f"{self.home}/.local/state/pi-view/reports"), "--help made a bundle")

    def run_wall_with_tv(self, stop):
        path = f"{self.home}/.config/pi-view/config.json"
        with open(path) as f:
            cfg = json.load(f)
        with open(path, "w") as f:
            json.dump({**cfg, "stopWhenTvOff": stop}, f)
        service = subprocess.Popen([sys.executable, "-I", f"{REPO}/tiles.py", "run"], env=self.env,
                                   stdout=subprocess.DEVNULL)
        self.addCleanup(service.kill)
        time.sleep(5)
        state = f"{self.home}/.local/state/pi-view"
        with open(f"{state}/tiles.pids") as f:
            before = [int(x) for x in f.read().split()]
        return service, state, before

    def test_cameras_stop_while_the_tv_is_off_and_start_when_it_wakes(self):
        service, state, before = self.run_wall_with_tv(True)
        flag = f"{state}/tv-off"
        open(flag, "w").close()  # what tv.py off does
        time.sleep(6)
        self.assertFalse([p for p in before if alive(p)], "players are still running with the TV off")
        self.assertFalse(os.path.exists(f"{state}/tiles.pids"))
        self.assertIn("playing 0 of 4", self.tiles("health").stdout)
        self.assertIn("stopped", self.tiles("stats", "1").stdout)
        os.remove(flag)  # what tv.py on does
        time.sleep(8)
        self.assertIn("playing 4 of 4", self.tiles("health").stdout)
        self.assertFalse(os.path.exists(f"{state}/drops.log"), "stopping them on purpose is not a drop")
        service.send_signal(signal.SIGTERM)
        self.assertEqual(service.wait(20), 0)

    def test_cameras_keep_playing_with_the_tv_off_unless_told_to_stop(self):
        service, state, before = self.run_wall_with_tv(False)
        open(f"{state}/tv-off", "w").close()
        time.sleep(4)
        self.assertEqual([p for p in before if alive(p)], before)
        service.send_signal(signal.SIGTERM)
        service.wait(20)

    def test_an_upgrade_while_the_tv_is_off_is_not_judged_by_tiles_playing(self):
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import update; print(update.cameras_stopped())")
        ask = lambda: subprocess.run([sys.executable, "-c", code, REPO], env=self.env, capture_output=True, text=True).stdout.strip()  # noqa: E731
        os.makedirs(f"{self.home}/.local/state/pi-view", exist_ok=True)
        self.assertEqual(ask(), "False")
        open(f"{self.home}/.local/state/pi-view/tv-off", "w").close()
        self.assertEqual(ask(), "False")  # off by the schedule, but the setting is not on
        with open(f"{self.home}/.config/pi-view/config.json", "w") as f:
            json.dump({"grid": [2, 2], "cameras": ["cam 0"], "stopWhenTvOff": True}, f)
        self.assertEqual(ask(), "True")

    def decoder_fault(self, wall_works):
        """Start the wall, then have the kernel report a decoder crash. Returns (problems recorded, sudo calls)."""
        service = subprocess.Popen([sys.executable, "-I", f"{REPO}/tiles.py", "run"], env=self.env,
                                   stdout=subprocess.DEVNULL)
        self.addCleanup(service.kill)
        time.sleep(5)
        with open(f"{self.home}/kernel", "a") as f:
            f.write("[   99.000000] Unable to handle kernel NULL pointer dereference\n"
                    "[   99.000100] pc : buffer_from_host+0x40 [bcm2835_mmal_vchiq]\n")
        if not wall_works:
            open(f"{self.home}/frozen", "w").close()  # the players stay alive but show nothing new
        time.sleep(25)
        service.send_signal(signal.SIGTERM)
        service.wait(20)
        try:
            with open(f"{self.home}/.local/state/pi-view/problems.json") as f:
                found = json.load(f)
        except FileNotFoundError:
            found = []
        try:
            with open(f"{self.home}/sudo.calls") as f:
                calls = f.read().splitlines()
        except FileNotFoundError:
            calls = []
        return found, calls

    def test_decoder_crash_with_a_dead_wall_saves_a_bundle_and_restarts_the_pi(self):
        found, calls = self.decoder_fault(wall_works=False)
        self.assertEqual([p["action"] for p in found], ["restarted"], found)
        self.assertEqual(found[0]["kind"], "decoder-crash")
        self.assertTrue(os.path.exists(f"{self.home}/.local/state/pi-view/reports/{found[0]['bundle']}"))
        self.assertEqual([c for c in calls if c.endswith("reboot") and not c.startswith("-n -l")],
                         ["-n /usr/bin/systemctl reboot"], calls)
        self.assertIn("-n /usr/bin/systemctl reboot --force --force", calls)  # the ordinary restart never happened here

    def test_decoder_crash_that_the_wall_survives_only_saves_a_bundle(self):
        found, calls = self.decoder_fault(wall_works=True)
        self.assertEqual([p["action"] for p in found], ["kept"], found)
        self.assertTrue(os.path.exists(f"{self.home}/.local/state/pi-view/reports/{found[0]['bundle']}"))
        self.assertFalse([c for c in calls if "-l" not in c.split()], calls)  # nothing was restarted

    def test_the_same_kernel_message_does_not_restart_the_pi_twice(self):
        found, _ = self.decoder_fault(wall_works=True)
        self.assertEqual(len(found), 1)  # one crash message, one record, though it stays in the log

    def test_named_layout_with_an_empty_tile(self):
        path = f"{self.home}/.config/pi-view/config.json"
        with open(path, "w") as f:
            json.dump({"layout": "6", "cameras": ["cam 0", "", "cam 1", "cam 2"]}, f)
        r = self.tiles("config")
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(f"{self.home}/.config/labwc/rc.xml") as f:
            xml = f.read()
        self.assertEqual(xml.count("MoveTo"), 3)
        self.assertIn('<action name="MoveTo" x="0" y="0"/>\n      <action name="ResizeTo" width="1280" height="720"/>', xml)
        self.assertIn('<action name="MoveTo" x="1280" y="360"/>\n      <action name="ResizeTo" width="640" height="360"/>', xml)

    def test_a_camera_set_to_fit_is_not_cropped(self):
        path = f"{self.home}/.config/pi-view/config.json"
        with open(path) as f:
            cfg = json.load(f)
        with open(path, "w") as f:
            json.dump({**cfg, "fit": ["cam 1"]}, f)
        r = self.tiles("start", "low", "no")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.addCleanup(self.tiles, "stop")
        time.sleep(1)
        with open(f"{self.home}/mpv.args") as f:
            lines = f.read().splitlines()
        cropped = {line.split("--title=pi-view-")[1].split()[0]: "--panscan=1.0" in line for line in lines}
        self.assertEqual(cropped, {"1": True, "2": False, "3": True, "4": True})

    def players_urls(self, quality):
        """Start the six-tile wall (cam 0 in the large tile) and return what each tile plays, as a part of its address."""
        base = f"{self.home}/.config/pi-view"
        with open(f"{base}/config.json", "w") as f:
            json.dump({"layout": "6", "cameras": ["cam 0", "cam 1", "cam 2", "cam 3", "", ""], **quality}, f)
        with open(f"{base}/streams.json", "w") as f:
            json.dump({"cameras": [{"name": f"cam {i}", "streams": {q: f"rtsp://192.0.2.1:7447/c{i}-{q}" for q in
                                   (("low", "medium", "high") if i < 3 else ("low",))}} for i in range(4)]}, f)
        r = self.tiles("start", "low", "no")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.addCleanup(self.tiles, "stop")
        time.sleep(1)
        with open(f"{self.home}/mpv.args") as f:
            lines = f.read().splitlines()
        return {line.split("--title=pi-view-")[1].split()[0]: line.split()[-1].split("/")[-1].split("?")[0] for line in lines}

    def test_auto_is_medium_in_a_large_tile_and_low_in_a_small_one(self):
        self.assertEqual(self.players_urls({}), {"1": "c0-medium", "2": "c1-low", "3": "c2-low", "4": "c3-low"})

    def test_a_camera_plays_the_stream_it_is_set_to(self):
        urls = self.players_urls({"quality": {"cam 0": "low", "cam 1": "high", "cam 2": "medium", "cam 3": "high"}})
        # cam 0 is in the large tile but chose Low; cam 3 has no High stream, so it keeps what it has
        self.assertEqual(urls, {"1": "c0-low", "2": "c1-high", "3": "c2-medium", "4": "c3-low"})

    def test_a_setting_that_is_not_a_stream_is_ignored(self):
        urls = self.players_urls({"quality": {"cam 0": "ultra", "cam 1": 5}})
        self.assertEqual(urls, {"1": "c0-medium", "2": "c1-low", "3": "c2-low", "4": "c3-low"})
        urls_again = self.players_urls({"quality": ["cam 0"]})
        self.assertEqual(urls_again["1"], "c0-medium")

    def test_picture_sizes_are_read_from_snapshots(self):
        with open(f"{self.home}/.config/pi-view/api-key", "w") as f:
            f.write("test-key\n")
        with open(f"{self.home}/.config/pi-view/streams.json", "w") as f:
            json.dump({"cameras": [{"id": "a", "name": "Door", "streams": {"low": "x"}},
                                   {"id": "b", "name": "Gone", "streams": {}}]}, f)
        driver = textwrap.dedent("""
            import io, runpy, sys, time, urllib.request
            time.sleep = lambda s: None
            jpeg = bytes.fromhex("ffd8ffe000040000ffc0000b0804b00640030000")  # says 1600x1200
            def fake(request, **kw):
                assert request.full_url.endswith("/cameras/a/snapshot"), request.full_url
                r = io.BytesIO(jpeg)
                r.status = 200
                return r
            urllib.request.OpenerDirector.open = lambda self, request, data=None, timeout=None: fake(request)  # the console is reached through discover's own opener
            sys.argv = [sys.argv[1], "192.0.2.1", "--shapes"]
            runpy.run_path(sys.argv[0], run_name="__main__")
        """)
        r = subprocess.run([sys.executable, "-c", driver, f"{REPO}/discover.py"], env=self.env, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(f"{self.home}/.config/pi-view/streams.json") as f:
            cameras = json.load(f)["cameras"]
        self.assertEqual([c.get("size") for c in cameras], [[1600, 1200], None])

    def test_nothing_chosen_yet_is_not_a_failure(self):
        with open(f"{self.home}/.config/pi-view/config.json", "w") as f:
            json.dump({"console": "192.0.2.1"}, f)
        self.assertEqual(self.tiles("run").returncode, 0)
        self.assertIn("open the web page", self.tiles("config").stderr)

    def streams(self, **missing):
        """streams.json for cam 0 to cam 3, with no stream for the ones named (as cam_2=True)."""
        with open(f"{self.home}/.config/pi-view/streams.json", "w") as f:
            json.dump({"cameras": [{"name": f"cam {i}", "streams": {} if missing.get(f"cam_{i}") else {"low": "rtsp://192.0.2.1:7447/x"}}
                                   for i in range(4)]}, f)

    def test_a_camera_with_no_stream_leaves_its_tile_empty_and_the_wall_starts(self):
        self.streams(cam_2=True)  # offline when the cameras were last found
        r = self.tiles("start", "low", "no")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.addCleanup(self.tiles, "stop")
        self.assertIn("no stream for: cam 2", r.stderr)
        time.sleep(1)
        with open(f"{self.home}/mpv.args") as f:
            titles = sorted(line.split("--title=")[1].split()[0] for line in f.read().splitlines())
        self.assertEqual(titles, ["pi-view-1", "pi-view-2", "pi-view-3"])
        self.assertIn("playing 3 of 3", self.tiles("health").stdout)

    def test_a_wall_where_no_camera_has_a_stream_waits_instead_of_failing(self):
        self.streams(cam_0=True, cam_1=True, cam_2=True, cam_3=True)
        r = self.tiles("run")
        self.assertEqual(r.returncode, 0)
        self.assertIn("none of the chosen cameras has a stream", r.stderr)
        self.assertIn("none of the chosen cameras has a stream", self.tiles("config").stderr)

    def test_a_camera_that_is_offline_keeps_the_streams_it_had(self):
        with open(f"{self.home}/.config/pi-view/api-key", "w") as f:
            f.write("test-key\n")
        with open(f"{self.home}/.config/pi-view/streams.json", "w") as f:
            json.dump({"host": "192.0.2.1", "cameras": [
                {"id": "a", "name": "Door", "streams": {"low": "rtsp://192.0.2.1:7447/old-a"}},
                {"id": "b", "name": "Garage", "streams": {"low": "rtsp://192.0.2.1:7447/old-b"}, "size": [1600, 1200]},
                {"id": "c", "name": "Shed", "streams": {}}]}, f)
        driver = textwrap.dedent("""
            import io, json, runpy, sys, time, urllib.request
            time.sleep = lambda s: None
            def fake(request, **kw):
                path = request.full_url.split("/v1", 1)[1]
                if path == "/cameras":
                    body = [{"id": "a", "name": "Door", "state": "CONNECTED"}, {"id": "b", "name": "Garage", "state": "DISCONNECTED"},
                            {"id": "c", "name": "Shed", "state": "DISCONNECTED"}, {"name": "No id", "state": "CONNECTED"},
                            {"id": "d", "name": ["not", "text"], "state": "CONNECTED"}]
                elif path == "/cameras/a/rtsps-stream":
                    body = {"low": "rtsps://192.0.2.1:7441/new-a?enableSrtp"}
                else:
                    raise AssertionError(path)
                r = io.BytesIO(json.dumps(body).encode())
                r.status = 200
                return r
            urllib.request.OpenerDirector.open = lambda self, request, data=None, timeout=None: fake(request)  # the console is reached through discover's own opener
            sys.argv = [sys.argv[1], "192.0.2.1"]
            runpy.run_path(sys.argv[0], run_name="__main__")
        """)
        r = subprocess.run([sys.executable, "-c", driver, f"{REPO}/discover.py"], env=self.env, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("old-b", r.stdout)  # stream paths stay out of what it prints
        with open(f"{self.home}/.config/pi-view/streams.json") as f:
            cameras = {c["name"]: c for c in json.load(f)["cameras"]}
        self.assertEqual(sorted(cameras), ["Door", "Garage", "Shed"])
        self.assertEqual(cameras["Door"]["streams"], {"low": "rtsp://192.0.2.1:7447/new-a"})
        self.assertEqual((cameras["Garage"]["streams"], cameras["Garage"]["size"]),
                         ({"low": "rtsp://192.0.2.1:7447/old-b"}, [1600, 1200]))
        self.assertEqual(cameras["Shed"]["streams"], {})  # nothing was known before, so there is nothing to keep
        self.assertEqual(oct(os.stat(f"{self.home}/.config/pi-view/streams.json").st_mode & 0o777), "0o600")
        self.assertFalse(os.path.exists(f"{self.home}/.config/pi-view/streams.json.tmp"))

    def test_a_player_that_closes_without_answering_does_not_hang_anything(self):
        r = self.tiles("start", "low", "no")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.addCleanup(self.tiles, "stop")
        time.sleep(1)
        open(f"{self.home}/closing", "w").close()
        started = time.time()
        self.assertIn("playing 0 of 4", self.tiles("health").stdout)  # this hung for ever, using a whole core
        self.assertIn("-", self.tiles("stats", "1").stdout)
        driver = ("import json, sys; sys.path.insert(0, sys.argv[1]); import debug; print(json.dumps(debug.tile_state(1)))")
        r = subprocess.run([sys.executable, "-c", driver, REPO], env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(all(v is None for v in json.loads(r.stdout).values()), r.stdout)
        self.assertLess(time.time() - started, 40)

    def test_logs_that_grow_without_limit_are_kept_in_check(self):
        env = dict(self.env, PI_VIEW_LOG_MAX="2000", PI_VIEW_TEXT_MAX="5000", PI_VIEW_TRIM_EVERY="2")
        state = f"{self.home}/.local/state/pi-view"
        os.makedirs(f"{state}/logs", exist_ok=True)
        service = subprocess.Popen([sys.executable, "-I", f"{REPO}/tiles.py", "run"], env=env, stdout=subprocess.DEVNULL)
        self.addCleanup(service.kill)
        time.sleep(4)
        with open(f"{state}/drops.log", "w") as f:  # too long: the newest fifth is kept, in whole lines
            f.writelines(f"2026-12-20 13:00:{i % 60:02d} line {i:04d}\n" for i in range(400))
        with open(f"{state}/logs/t2.log", "w") as f:  # a player's log that has grown too big
            f.write("x" * 5000)
        def ends():
            if not os.path.exists(f"{self.home}/ends"):
                return 0
            with open(f"{self.home}/ends") as f:
                return f.read().count("asked")

        before = ends()
        for _ in range(40):
            time.sleep(0.5)
            with open(f"{self.home}/mpv.args") as f:
                if len(f.read().splitlines()) >= 5:
                    break
        os.remove(f"{state}/logs/t2.log")  # the new player empties its log; the stand-in does not
        with open(f"{self.home}/mpv.args") as f:
            lines = f.read().splitlines()
        self.assertEqual(len(lines), 5)
        self.assertIn("--title=pi-view-2", lines[-1])  # that player alone was restarted
        self.assertEqual(ends() - before, 1)
        with open(f"{state}/drops.log") as f:
            kept = f.read().splitlines()
        self.assertTrue(0 < len(kept) < 400 and kept[-1].endswith("line 0399") and kept[0].startswith("2026-"), kept[:2])
        self.assertLessEqual(sum(len(l) + 1 for l in kept), 1100)
        self.assertEqual(self.tiles("health").returncode, 0)

    def freeze_and_read_drops(self, freeze, console_listening, wait=14):
        """Start the wall with fast stall checks, freeze the named players, and return the drop log's lines."""
        console = socket.socket()
        console.bind(("127.0.0.1", 0))
        console.listen()
        port = console.getsockname()[1]
        if not console_listening:
            console.close()
        self.addCleanup(console.close)
        with open(f"{self.home}/.config/pi-view/streams.json") as f:
            streams = json.load(f)
        streams["host"] = "127.0.0.1"
        with open(f"{self.home}/.config/pi-view/streams.json", "w") as f:
            json.dump(streams, f)
        env = dict(self.env, PI_VIEW_STALL_PACE="0.05", PI_VIEW_CONSOLE_PORT=str(port))
        service = subprocess.Popen([sys.executable, "-I", f"{REPO}/tiles.py", "run"], env=env, stdout=subprocess.DEVNULL)
        self.addCleanup(service.kill)
        time.sleep(5)
        for name in freeze:
            open(f"{self.home}/{name}", "w").close()
        time.sleep(wait)
        service.send_signal(signal.SIGTERM)
        service.wait(20)
        with open(f"{self.home}/.local/state/pi-view/drops.log") as f:
            return f.read().splitlines()

    def test_several_cameras_stalling_together_are_noted_with_what_the_pi_can_see(self):
        lines = self.freeze_and_read_drops(["frozen"], console_listening=True)
        group = [x for x in lines if " GROUP " in x]
        self.assertTrue(group, lines)
        self.assertRegex(group[0], r"GROUP 4 tiles stalled together: tile 1 cam 0, tile 2 cam 1, tile 3 cam 2, tile 4 cam 3; "
                                   r"\d of 4 tiles playing; the UniFi console answered in \d+ ms$")
        self.assertNotIn("127.0.0.1", group[0])  # the console's address is never written to a log

    def test_the_note_says_when_the_console_does_not_answer(self):
        lines = self.freeze_and_read_drops(["frozen"], console_listening=False)
        group = [x for x in lines if " GROUP " in x]
        self.assertTrue(group, lines)
        self.assertTrue(group[0].endswith("the UniFi console did not answer"), group[0])

    def test_two_stalled_cameras_are_not_a_group(self):
        lines = self.freeze_and_read_drops(["frozen-t1.sock", "frozen-t2.sock"], console_listening=True)
        self.assertEqual(len([x for x in lines if " STALLED " in x and ("tile 1 " in x or "tile 2 " in x)]) >= 2, True, lines)
        self.assertFalse([x for x in lines if " GROUP " in x], lines)

    def test_a_player_whose_reply_arrives_in_pieces_still_counts_as_playing(self):
        open(f"{self.home}/split", "w").close()
        service = subprocess.Popen([sys.executable, "-I", f"{REPO}/tiles.py", "run"], env=self.env, stdout=subprocess.DEVNULL)
        self.addCleanup(service.kill)
        time.sleep(5)
        self.assertIn("playing 4 of 4", self.tiles("health").stdout)

    def test_the_wall_asks_its_players_together_so_a_few_that_do_not_answer_cost_one_wait(self):
        service = subprocess.Popen([sys.executable, "-I", f"{REPO}/tiles.py", "run"], env=self.env, stdout=subprocess.DEVNULL)
        self.addCleanup(service.kill)
        time.sleep(5)
        open(f"{self.home}/hang", "w").close()  # every player now takes a request and never answers
        started = time.monotonic()
        self.assertIn("playing 0 of 4", self.tiles("health").stdout)
        # asked one after another, two looks at four players that each cost two seconds would take 19 seconds
        self.assertLess(time.monotonic() - started, 12)

    def test_logs_and_notes_say_which_tile_a_player_is_on_when_a_tile_has_no_camera(self):
        with open(f"{self.home}/.config/pi-view/config.json", "w") as f:
            json.dump({"grid": [2, 2], "cameras": ["", "cam 1", "", "cam 3"]}, f)
        lines = self.freeze_and_read_drops(["frozen-t1.sock"], console_listening=True, wait=8)
        stalled = [x for x in lines if " STALLED " in x]
        self.assertTrue(stalled, lines)
        self.assertIn(" tile 2 cam 1 STALLED", stalled[0])  # the first player is on the second tile
        with open(f"{self.home}/.local/state/pi-view/tiles.map") as f:
            self.assertEqual(json.load(f), [2, 4])

    def test_the_web_page_comes_and_goes_with_the_version(self):
        self.release("v0.1.0", web=False)
        self.release("v0.3.0")
        unit = f"{self.home}/.config/systemd/user/pi-view-web.service"
        self.assertIn("v0.1.0 is running", self.update().stdout)
        self.assertFalse(os.path.exists(unit))
        r = self.update(latest="v0.3.0")
        self.assertIn("v0.3.0 is running", r.stdout, r.stderr)
        self.assertTrue(os.path.exists(unit) and os.path.exists(f"{self.home}/web-running"))
        r = self.update("rollback")
        self.assertIn("v0.1.0 is running", r.stdout, r.stderr)
        self.assertFalse(os.path.exists(unit) or os.path.exists(f"{self.home}/web-running"))

    def test_install_upgrade_rollback_and_bad_release(self):
        for tag in ("v0.1.0", "v0.1.1"):
            self.release(tag)
        self.release("v0.2.0", broken=True)
        shutil.copytree(REPO, f"{self.home}/pi-view", ignore=shutil.ignore_patterns(".git", "VERSION"))

        r = self.update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("v0.1.0 is running, 4 tiles playing", r.stdout)
        command = f"{self.home}/.local/bin/pi-view"  # the pi-view command, which follows every upgrade
        self.assertEqual(os.readlink(command), f"{self.home}/pi-view/pi-view")
        said = subprocess.run([command, "version"], env=self.env, capture_output=True, text=True)
        self.assertEqual(said.stdout.strip(), "v0.1.0", said.stderr)
        timer = f"{self.home}/.config/systemd/user/pi-view-tv-off.timer"
        with open(timer, "a") as f:
            f.write("# my own time\n")

        r = self.update(latest="v0.1.1")
        self.assertIn("v0.1.1 is running", r.stdout, r.stderr)
        with open(timer) as f:
            self.assertIn("# my own time", f.read())
        self.assertIn("already on v0.1.1", self.update(latest="v0.1.1").stdout)

        r = self.update("rollback")
        self.assertIn("v0.1.0 is running", r.stdout, r.stderr)

        r = self.update(latest="v0.2.0")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("putting v0.1.0 back", r.stdout)
        self.assertEqual(self.update("version").stdout.strip(), "v0.1.0")
        self.assertIn("playing 4 of 4", self.tiles("health").stdout)

        r = self.update("check", latest="v0.1.1")  # looks, and installs nothing
        self.assertIn("v0.1.0 is installed; v0.1.1 is available", r.stdout)
        self.assertEqual(self.update("version").stdout.strip(), "v0.1.0")
        self.assertIn("v0.1.0 is the newest release", self.update("check", latest="v0.1.0").stdout)


if __name__ == "__main__":
    unittest.main()
