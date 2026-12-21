# SPDX-License-Identifier: AGPL-3.0-only
"""The web page's server: pairing from the code on the TV, setup, and what it refuses."""
import hashlib
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STREAM = "rtsp://192.0.2.1:7447/secretstreamtoken"

# Stands in for UniFi Protect: accepts one key.
FAKE_DISCOVER = f"""
import json, os, sys
conf = os.environ["HOME"] + "/.config/pi-view"
if open(conf + "/api-key").read().strip() != "good-test-key":
    sys.exit("camera list failed: HTTP 401")
cameras = [{{"name": n, "streams": {{"low": "{STREAM}"}}}} for n in ("Front door", "Driveway", "<b>odd</b>")]
cameras.append({{"name": "Unplugged", "streams": {{}}}})
cameras[0]["size"] = [1600, 1200]
cameras[1]["size"] = [1920, 1080]
json.dump({{"cameras": cameras}}, open(conf + "/streams.json", "w"))
"""

# Stands in for GitHub's "latest release": a tag, or "limited" for its hourly limit.
FAKE_LATEST = """
def latest_tag():
    import os, urllib.error
    said = open(os.path.expanduser("~/latest")).read()
    if said == "limited":
        headers = {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1797792723"}
        raise urllib.error.HTTPError("u", 403, "limit", headers, None)
    return said
"""


class Web(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        app = f"{self.home}/pi-view"
        shutil.copytree(REPO, app, ignore=shutil.ignore_patterns(".git", "tests", "__pycache__"))
        with open(f"{app}/discover.py", "w") as f:
            f.write(FAKE_DISCOVER)
        with open(f"{app}/update.py", "a") as f:  # no test asks the real GitHub
            f.write(FAKE_LATEST)
        with open(f"{self.home}/latest", "w") as f:
            f.write("v9.9.9")
        os.makedirs(f"{self.home}/bin")
        os.makedirs(f"{self.home}/run")
        open(f"{self.home}/run/wayland-0", "w").close()
        record = 'printf "%%s\\n" "$0 $*" >>"$HOME/%s"'
        self.script("mpv", record % "screen" + "\nexec sleep 60")
        self.script("systemctl", record % "calls" + '\ncase "$*" in *is-active*pi-view-update*) cat "$HOME/updating" 2>/dev/null;; *is-active*) echo active;; *is-enabled*) echo enabled;; esac')
        self.script("systemd-run", record % "calls")
        self.script("hostname", 'echo "192.0.2.50 10.0.0.5 fd00::1"')
        self.script("sudo", '[ ! -e "$HOME/no-sudo" ]')  # may restart the Pi without a password, unless that file is there
        self.script("dmesg", 'echo "[    1.000000] boot"')
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        env = dict(os.environ, HOME=self.home, XDG_RUNTIME_DIR=f"{self.home}/run", PI_VIEW_PORT=str(self.port),
                   PATH=f"{self.home}/bin:{os.environ['PATH']}")
        self.app, self.env = app, env
        self.server = subprocess.Popen([sys.executable, "-I", f"{app}/web.py"], env=env, start_new_session=True)
        self.addCleanup(self.stop)
        self.cookie = ""
        for _ in range(50):
            try:
                socket.create_connection(("127.0.0.1", self.port), 0.2).close()
                break
            except OSError:
                time.sleep(0.1)

    def stop(self):
        os.killpg(self.server.pid, 9)  # the server and the stand-in screen it started
        self.server.wait()

    def script(self, name, body):
        with open(f"{self.home}/bin/{name}", "w") as f:
            f.write(f"#!/bin/sh\n{body}\n")
        os.chmod(f"{self.home}/bin/{name}", 0o755)

    def read(self, name):
        try:
            with open(f"{self.home}/{name}") as f:
                return f.read()
        except FileNotFoundError:
            return ""

    def ask(self, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        send = {"Cookie": self.cookie, **({"Content-Type": "application/json"} if body is not None else {}), **(headers or {})}
        conn.request("GET" if body is None else "POST", path, None if body is None else json.dumps(body), send)
        r = conn.getresponse()
        data = r.read()
        if r.getheader("Set-Cookie"):
            self.cookie = r.getheader("Set-Cookie").split(";")[0]
        conn.close()
        return r.status, data.decode()

    def fetch(self, path):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        conn.request("GET", path, headers={"Cookie": self.cookie})
        r = conn.getresponse()
        data = r.read()
        conn.close()
        return r.status, data, r.getheader("Content-Disposition")

    def tv_code(self):
        for _ in range(60):
            lines = self.read("screen").split("and enter this code\n")
            if len(lines) > 1:
                return lines[-1].splitlines()[0].replace(" ", "")
            time.sleep(0.1)
        self.fail("no code appeared on the TV")

    def pair(self):
        self.assertEqual(self.ask("/api/pair", {"code": self.tv_code()})[0], 200)

    def test_only_the_tv_code_lets_a_browser_in(self):
        code = self.tv_code()
        screen = self.read("screen")
        for expected in (f"http://192.0.2.50:{self.port}", f"http://10.0.0.5:{self.port}", ".local:"):
            self.assertIn(expected, screen)
        self.assertNotIn("fd00", screen)
        self.assertEqual(json.loads(self.ask("/api/state")[1]), {"paired": False})
        for path in ("/api/connect", "/api/layout", "/api/tv", "/api/restart", "/api/upgrade", "/api/rollback"):
            self.assertEqual(self.ask(path, {})[0], 401, path)
        wrong = f"{(int(code) + 1) % 10**6:06d}"
        self.assertEqual(self.ask("/api/pair", {"code": wrong})[0], 400)
        self.assertEqual(self.ask("/api/pair", {"code": code}, {"Origin": "http://elsewhere.example"})[0], 403)
        self.assertEqual(self.ask("/api/pair", {"code": code}, {"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.ask("/api/pair", {"code": code})[0], 200)
        self.assertTrue(json.loads(self.ask("/api/state")[1])["paired"])
        self.cookie = ""
        self.assertEqual(self.ask("/api/pair", {"code": code})[0], 400, "a code works once")

    def shell(self, *args):
        return subprocess.run([sys.executable, "-I", f"{self.app}/web.py", *args], env=self.env, capture_output=True,
                              text=True, timeout=30)

    def test_problems_and_debug_bundles(self):
        import io
        import zipfile
        self.assertEqual(self.fetch("/api/debug/pi-view-debug-x.zip")[0], 401)  # not for a browser that is not paired
        self.pair()
        state = lambda: json.loads(self.ask("/api/state")[1])  # noqa: E731
        self.assertEqual(state()["problems"], [])
        self.assertEqual(state()["autoRestart"], {"enabled": True, "allowed": True})
        self.assertEqual(self.ask("/api/auto-restart", {"enabled": False})[0], 200)
        self.assertEqual(state()["autoRestart"]["enabled"], False)

        code, body = self.ask("/api/debug-bundle", {})
        self.assertEqual(code, 200, body)
        name = json.loads(body)["name"]
        status, data, disposition = self.fetch(f"/api/debug/{name}")
        self.assertEqual(status, 200)
        self.assertIn(name, disposition)
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            self.assertIn("summary.txt", z.namelist())

        # a recorded problem is listed, newest first, with its bundle
        record = [{"at": int(time.time()) - 60, "kind": "decoder-crash", "summary": "The kernel reported a fault",
                   "action": "restarted", "note": "The Pi was restarted.", "bundle": name},
                  {"at": int(time.time()), "kind": "wall-stalled", "summary": "Most cameras stalled", "action": "kept",
                   "note": "Nothing was restarted.", "bundle": "pi-view-debug-gone.zip"}]
        with open(f"{self.home}/.local/state/pi-view/problems.json", "w") as f:
            json.dump(record, f)
        listed = state()["problems"]
        self.assertEqual([p["kind"] for p in listed], ["wall-stalled", "decoder-crash"])
        self.assertEqual([p["bundle"] for p in listed], [None, name])  # a bundle that was pruned is not offered

        self.assertEqual(self.fetch("/api/debug/pi-view-debug-gone.zip")[0], 404)
        self.assertEqual(self.fetch("/api/debug/..%2Fconfig.json")[0], 404)
        self.assertEqual(self.fetch("/api/debug/pi-view-debug-x.zip/../../x")[0], 404)

    def test_the_page_says_when_the_pi_may_not_restart_itself(self):
        open(f"{self.home}/no-sudo", "w").close()
        self.pair()
        self.assertEqual(json.loads(self.ask("/api/state")[1])["autoRestart"], {"enabled": True, "allowed": False})

    def test_bundle_download_can_leave_camera_names_out(self):
        import io
        import zipfile
        self.pair()
        self.ask("/api/connect", {"console": "192.0.2.1", "key": "good-test-key"})
        self.ask("/api/layout", {"layout": "4", "tiles": ["Front door", "Driveway", "", ""]})
        name = json.loads(self.ask("/api/debug-bundle", {})[1])["name"]
        for query, shown in (("", True), ("?names=0", False)):
            with zipfile.ZipFile(io.BytesIO(self.fetch(f"/api/debug/{name}{query}")[1])) as z:
                legend = z.read("cameras.txt").decode()
            self.assertIn("cam1 | tile 1 |", legend)
            self.assertEqual("Front door" in legend, shown, legend)

    def test_stopping_the_cameras_with_the_tv_is_a_setting(self):
        self.pair()
        state = lambda: json.loads(self.ask("/api/state")[1])["tv"]  # noqa: E731
        self.assertFalse(state()["stopCameras"])  # off unless asked for
        self.assertEqual(self.ask("/api/tv", {"enabled": True, "off": "23:15", "on": "06:30", "stopCameras": True})[0], 200)
        self.assertTrue(state()["stopCameras"])
        self.assertEqual(self.ask("/api/tv", {"enabled": True, "off": "23:15", "on": "06:30"})[0], 200)
        self.assertFalse(state()["stopCameras"])

    def test_the_server_makes_the_pi_view_command(self):
        command = f"{self.home}/.local/bin/pi-view"  # for a Pi whose updater did not know about it
        self.assertEqual(os.readlink(command), f"{self.home}/pi-view/pi-view")
        r = subprocess.run([command, "code"], env=self.env, capture_output=True, text=True)
        self.assertIn("Code: ", r.stdout, r.stderr)

    def test_pairing_and_unpairing_from_the_command_line(self):
        out = self.shell("code").stdout
        code = out.split("Code: ")[1][:7]
        self.assertIn(f"http://192.0.2.50:{self.port}", out)
        self.assertEqual(self.ask("/api/pair", {"code": code}, {"User-Agent": "Mozilla/5.0 (iPhone) Safari/1"})[0], 200)
        first, self.cookie = self.cookie, ""
        self.assertEqual(self.ask("/api/pair", {"code": code})[0], 400, "a code works once")
        self.pair()  # the one on the TV
        listed = self.shell("pairings").stdout.splitlines()
        self.assertEqual(len(listed), 3, listed)
        iphone = next(line for line in listed if "Safari on iPhone" in line)
        self.assertNotIn(first.split("=")[1], "\n".join(listed))

        self.assertNotEqual(self.shell("unpair", "zzzz").returncode, 0)
        self.assertIn("Removed 1 pairing.", self.shell("unpair", iphone.split()[0]).stdout)
        self.assertTrue(json.loads(self.ask("/api/state")[1])["paired"])
        second, self.cookie = self.cookie, first
        self.assertEqual(json.loads(self.ask("/api/state")[1]), {"paired": False})
        self.assertIn("Removed 1 pairing.", self.shell("unpair", "all").stdout)
        self.cookie = second
        self.assertEqual(json.loads(self.ask("/api/state")[1]), {"paired": False})

    def test_a_browser_paired_under_0_3_0_stays_paired(self):
        os.makedirs(f"{self.home}/.config/pi-view", exist_ok=True)
        with open(f"{self.home}/.config/pi-view/sessions.json", "w") as f:
            json.dump([hashlib.sha256(b"old-token").hexdigest()], f)
        self.cookie = "pi_view=old-token"
        self.assertTrue(json.loads(self.ask("/api/state")[1])["paired"])
        self.assertIn("earlier", self.shell("pairings").stdout)

    def status(self):
        return json.loads(self.ask("/api/state")[1])["status"]

    def test_checking_for_updates_says_why_it_failed(self):
        self.pair()
        self.assertEqual(self.status()["latest"], "v9.9.9")
        with open(f"{self.home}/latest", "w") as f:
            f.write("limited")
        self.assertEqual(self.status()["latest"], "v9.9.9", "the last answer is kept for a few minutes")
        code, reply = self.ask("/api/check-update", {})
        self.assertEqual(code, 400)
        self.assertIn("Try again after", reply)
        status = self.status()
        self.assertEqual((status["latest"], bool(status["checkError"])), (None, True))
        with open(f"{self.home}/latest", "w") as f:
            f.write("v9.9.10")
        self.assertEqual(self.ask("/api/check-update", {})[0], 200)
        self.assertEqual((self.status()["latest"], self.status()["checkError"]), ("v9.9.10", ""))

    def test_what_changed_since_the_earlier_version(self):
        self.pair()
        status = self.status()
        self.assertEqual((status["from"], status["changes"], status["updating"]), (None, [], False))
        store = f"{self.home}/.local/share/pi-view"
        os.makedirs(f"{store}/releases/old")
        with open(f"{store}/releases/old/VERSION", "w") as f:
            f.write("0.3.0\n")
        os.symlink(f"{store}/releases/old", f"{store}/previous")
        with open(f"{self.app}/CHANGELOG.md", "w") as f:
            f.write("# x\n\n## 99.0.0\n- not installed\n\n## 0.3.2\n- newer\n\n## 0.3.1\n- between\n\n## 0.3.0\n- had it\n")
        with open(f"{self.app}/VERSION", "w") as f:
            f.write("0.3.2\n")
        with open(f"{self.home}/updating", "w") as f:
            f.write("active\n")
        status = self.status()
        self.assertEqual((status["from"], status["version"]), ("v0.3.0", "v0.3.2"))
        self.assertEqual(status["changes"], ["newer", "between"])
        self.assertTrue(status["updating"])

    def test_the_page_is_told_the_pis_clock(self):
        self.pair()
        clock = json.loads(self.ask("/api/state")[1])["clock"]
        self.assertEqual(clock["offset"], time.localtime().tm_gmtoff // 60)
        self.assertLess(abs(clock["epoch"] - time.time()), 60)
        self.assertTrue(clock["zone"])

    def test_the_release_has_its_changelog_entry(self):
        with open(f"{REPO}/VERSION") as f:
            version = f.read().strip()
        with open(f"{REPO}/CHANGELOG.md") as f:
            self.assertIn(f"\n## {version}\n- ", f.read())

    def test_guessing_is_stopped(self):
        code = self.tv_code()
        wrong = f"{(int(code) + 1) % 10**6:06d}"
        for _ in range(5):
            self.ask("/api/pair", {"code": wrong})
        status, text = self.ask("/api/pair", {"code": code})
        self.assertEqual(status, 400)
        self.assertIn("Too many", text)

    def test_setup_from_key_to_wall(self):
        self.pair()
        status, text = self.ask("/api/connect", {"console": "192.0.2.1", "key": "wrong-test-key"})
        self.assertIn("did not accept", text)
        self.assertFalse(os.path.exists(f"{self.home}/.config/pi-view/api-key"))
        self.assertEqual(self.ask("/api/connect", {"console": "bad address; rm", "key": "good-test-key"})[0], 400)
        self.assertEqual(self.ask("/api/connect", {"console": "https://192.0.2.1/", "key": "good-test-key"})[0], 200)
        self.assertEqual(os.stat(f"{self.home}/.config/pi-view/api-key").st_mode & 0o777, 0o600)
        self.assertEqual(self.ask("/api/connect", {"console": "192.0.2.1", "key": ""})[0], 200)
        status, text = self.ask("/api/connect", {"console": "attacker.example", "key": ""})
        self.assertIn("enter the API key again", text)

        self.assertIn("No stream", self.ask("/api/layout", {"layout": "4", "tiles": ["Unplugged"]})[1])
        self.assertEqual(self.ask("/api/layout", {"layout": "1", "tiles": ["Front door", "Driveway"]})[0], 400)
        self.assertEqual(self.ask("/api/layout", {"layout": "4", "tiles": ["", "", "", ""]})[0], 400)
        self.assertNotIn("restart pi-view.service", self.read("calls"))
        shapes = {c["name"]: c["shape"] for c in json.loads(self.ask("/api/state")[1])["cameras"]}
        self.assertEqual((shapes["Front door"], shapes["Driveway"]), (1.333, None))
        self.assertEqual(self.ask("/api/layout", {"layout": "4", "tiles": ["Front door", "", "<b>odd</b>"],
                                                  "fit": ["Front door", "nobody"]})[0], 200)
        with open(f"{self.home}/.config/pi-view/config.json") as f:
            self.assertEqual(json.load(f), {"console": "192.0.2.1", "layout": "4",
                                            "cameras": ["Front door", "", "<b>odd</b>", ""], "fit": ["Front door"]})
        self.assertIn("restart pi-view.service", self.read("calls"))

        status, text = self.ask("/api/state")
        state = json.loads(text)
        self.assertTrue(state["configured"])
        self.assertEqual([c["name"] for c in state["cameras"] if c["usable"]], ["Front door", "Driveway", "<b>odd</b>"])
        self.assertNotIn("good-test-key", text)
        self.assertNotIn("secretstreamtoken", text)

    def config(self):
        with open(f"{self.home}/.config/pi-view/config.json") as f:
            return json.load(f)

    def test_the_icon_is_served_before_pairing_and_the_title_links_to_the_project(self):
        self.cookie = ""
        status, data, _ = self.fetch("/icon.svg")
        self.assertEqual(status, 200)
        self.assertIn(b"<svg", data)
        page = self.fetch("/")[1].decode()
        self.assertIn('rel="icon" href="/icon.svg"', page)
        self.assertIn('<a href="https://github.com/konetzed/pi-view"', page)
        os.remove(f"{self.app}/web/icon.svg")  # an earlier release has no icon: that is a 404, not a crash
        self.assertEqual(self.fetch("/icon.svg")[0], 404)

    def test_saved_layouts_are_saved_switched_replaced_and_deleted(self):
        self.pair()
        self.assertEqual(self.ask("/api/connect", {"console": "192.0.2.1", "key": "good-test-key"})[0], 200)
        self.assertEqual(json.loads(self.ask("/api/state")[1])["saved"], [])
        pair = {"layout": "4", "tiles": ["Front door", "Driveway", "", ""], "fit": ["Front door", "nobody"]}
        self.assertEqual(self.ask("/api/layout-save", {"name": "  Out   front ", **pair})[0], 200)
        self.assertNotIn("restart pi-view.service", self.read("calls"))  # saving a layout leaves the wall alone
        self.assertNotIn("layout", self.config())
        self.assertEqual(self.config()["savedLayouts"], [{"name": "Out front", "layout": "4", "fit": ["Front door"],
                                                         "tiles": ["Front door", "Driveway", "", ""]}])
        everything = {"layout": "9", "tiles": ["Driveway", "Front door", "<b>odd</b>"]}
        self.assertEqual(self.ask("/api/layout-save", {"name": "All three", **everything})[0], 200)
        # the same name, in other capitals, replaces the first where it stands
        self.assertEqual(self.ask("/api/layout-save", {"name": "OUT FRONT", "layout": "1", "tiles": ["Driveway"]})[0], 200)
        names = [(p["name"], p["layout"]) for p in self.config()["savedLayouts"]]
        self.assertEqual(names, [("OUT FRONT", "1"), ("All three", "9")])

        # what the page needs: a count, and which one is showing now
        self.assertEqual(self.ask("/api/layout-use", {"name": "all three"})[0], 200)
        self.assertIn("restart pi-view.service", self.read("calls"))
        saved = json.loads(self.ask("/api/state")[1])["saved"]
        self.assertEqual(saved, [{"name": "OUT FRONT", "layout": "1", "cameras": 1, "current": False},
                                 {"name": "All three", "layout": "9", "cameras": 3, "current": True}])
        self.assertEqual(self.config()["layout"], "9")
        self.assertEqual(self.config()["cameras"], ["Driveway", "Front door", "<b>odd</b>"] + [""] * 6)
        # changing the wall by hand means none of them is showing
        self.ask("/api/layout", {"layout": "9", "tiles": ["Front door", "Driveway", "<b>odd</b>"]})
        self.assertFalse(any(p["current"] for p in json.loads(self.ask("/api/state")[1])["saved"]))

        for bad in ({"name": ""}, {"name": "x" * 41}, {"name": "A", "layout": "7", "tiles": ["Driveway"]},
                    {"name": "A", "layout": "4", "tiles": ["", "", "", ""]}, {"name": "A", "layout": "4", "tiles": ["Gone"]}):
            self.assertEqual(self.ask("/api/layout-save", {"layout": "4", "tiles": ["Driveway"], **bad})[0], 400, bad)
        self.assertIn("No saved layout", self.ask("/api/layout-use", {"name": "nothing"})[1])
        self.assertEqual(self.ask("/api/layout-delete", {"name": "out front"})[0], 200)
        self.assertEqual([p["name"] for p in self.config()["savedLayouts"]], ["All three"])
        self.assertEqual(self.ask("/api/layout-delete", {"name": "out front"})[0], 400)
        for path in ("/api/layout-save", "/api/layout-use", "/api/layout-delete"):
            self.cookie = ""
            self.assertEqual(self.ask(path, {"name": "All three"})[0], 401)

    def test_a_saved_layout_tells_which_camera_is_gone(self):
        self.pair()
        self.ask("/api/connect", {"console": "192.0.2.1", "key": "good-test-key"})
        cfg = self.config()
        cfg["savedLayouts"] = [
            {"name": "Old", "layout": "4", "tiles": ["Driveway", "Side door", "Front door", "Garage"], "fit": ["Side door", "Front door"]},
            {"name": "Lost", "layout": "4", "tiles": ["Side door", "", "", ""], "fit": []},
            {"name": "Broken", "layout": "42", "tiles": []}, "junk"]
        with open(f"{self.home}/.config/pi-view/config.json", "w") as f:
            json.dump(cfg, f)
        self.assertEqual([p["name"] for p in json.loads(self.ask("/api/state")[1])["saved"]], ["Old", "Lost"])
        status, text = self.ask("/api/layout-use", {"name": "Old"})
        self.assertEqual((status, json.loads(text)["missing"]), (200, ["Side door", "Garage"]))
        self.assertEqual(self.config()["cameras"], ["Driveway", "", "Front door", ""])
        self.assertEqual(self.config()["fit"], ["Front door"])
        shown = {p["name"]: (p["cameras"], p["current"]) for p in json.loads(self.ask("/api/state")[1])["saved"]}
        self.assertEqual(shown, {"Old": (2, True), "Lost": (0, False)})  # a camera that is gone is not counted
        before = self.read("calls")
        status, text = self.ask("/api/layout-use", {"name": "Lost"})
        self.assertEqual(status, 400)
        self.assertIn("None of that layout", text)
        self.assertEqual(self.read("calls"), before)  # nothing to show, so the wall is left as it was

    def test_saved_layouts_from_the_command_line(self):
        self.pair()
        self.ask("/api/connect", {"console": "192.0.2.1", "key": "good-test-key"})
        run = lambda *a: subprocess.run([sys.executable, "-I", f"{self.app}/web.py", *a], env=self.env, capture_output=True, text=True)
        self.assertIn("No layouts are saved", run("layouts").stdout)
        self.ask("/api/layout-save", {"name": "Out front", "layout": "4", "tiles": ["Front door", "Driveway", "", ""]})
        r = run("layouts")
        self.assertIn("Out front", r.stdout)
        self.assertIn("2 cameras", r.stdout)
        self.assertNotIn("showing now", r.stdout)
        r = run("layout", "out", "front")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "Switched to Out front."))
        self.assertIn("(showing now)", run("layouts").stdout)
        self.assertIn("restart pi-view.service", self.read("calls"))
        r = run("layout", "nothing")
        self.assertEqual(r.returncode, 1)
        self.assertIn("No saved layout", r.stderr)

    def test_a_hand_written_grid_is_shown_as_it_is(self):
        os.makedirs(f"{self.home}/.config/pi-view", exist_ok=True)
        with open(f"{self.home}/.config/pi-view/config.json", "w") as f:
            json.dump({"console": "192.0.2.1", "grid": [3, 3], "cameras": ["b", "a"]}, f)
        self.pair()
        state = json.loads(self.ask("/api/state")[1])
        self.assertEqual((state["layout"], state["tiles"]), ("9", ["b", "a"]))

    def test_tv_times_and_upgrade(self):
        self.pair()
        self.assertEqual(self.ask("/api/tv", {"enabled": True, "off": "25:00", "on": "08:00"})[0], 400)
        self.assertEqual(self.ask("/api/tv", {"enabled": True, "off": "23:15", "on": "06:30"})[0], 200)
        with open(f"{self.home}/.config/systemd/user/pi-view-tv-off.timer") as f:
            self.assertIn("OnCalendar=*-*-* 23:15:00", f.read())
        self.assertEqual(json.loads(self.ask("/api/state")[1])["tv"], {"off": "23:15", "on": "06:30", "enabled": True, "stopCameras": False})
        self.assertEqual(self.ask("/api/tv", {"enabled": False, "off": "23:15", "on": "06:30"})[0], 200)
        self.assertIn("disable --now pi-view-tv-off.timer", self.read("calls"))
        self.assertEqual(self.ask("/api/upgrade", {})[0], 200)
        self.assertRegex(self.read("calls"), r"systemd-run --user .*--unit=pi-view-update .*/pi-view/update.py")


if __name__ == "__main__":
    unittest.main()
