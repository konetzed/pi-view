# SPDX-License-Identifier: AGPL-3.0-only
"""The service, the updater and rollback, with stand-ins for mpv, labwc and systemctl."""
import io
import json
import os
import shutil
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
    client.sendall((json.dumps({"data": time.monotonic(), "error": "success", "request_id": 7}) + "\\n").encode())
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
        self.script("pgrep", f"""
            try:
                if open("/proc/{self.labwc.pid}/stat").read().rsplit(")", 1)[1].split()[0] != "Z":
                    print({self.labwc.pid})
            except OSError:
                pass
            """)
        self.env = dict(os.environ, HOME=self.home, XDG_RUNTIME_DIR=f"{self.home}/run", REPO=REPO,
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
            def add(name, data):
                info = tarfile.TarInfo(f"pi-view-{tag[1:]}/{name}")
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
            add("VERSION", f"{tag[1:]}\n".encode())
            if web:
                for name in ("web.py", "web/index.html"):
                    with open(f"{REPO}/{name}", "rb") as f:
                        add(name, f.read())
            for name in ("tiles.py", "discover.py", "tv.py", "update.py"):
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
            urllib.request.urlopen = fake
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


if __name__ == "__main__":
    unittest.main()
