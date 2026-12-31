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
import textwrap
import time
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STREAM = "rtsp://192.0.2.1:7447/secretstreamtoken"

# Stands in for UniFi Protect: accepts one key.
FAKE_DISCOVER = f"""
import json, os, sys
conf = os.environ["HOME"] + "/.config/pi-view"
if (os.environ.get("PI_VIEW_KEY") or open(conf + "/api-key").read()).strip() != "good-test-key":
    sys.exit("camera list failed: HTTP 401")
cameras = [{{"name": n, "streams": {{"low": "{STREAM}"}}}} for n in ("Front door", "Driveway", "<b>odd</b>")]
cameras.append({{"name": "Unplugged", "streams": {{}}}})
cameras[0]["size"] = [1600, 1200]
cameras[1]["size"] = [1920, 1080]
cameras[1]["streams"]["medium"] = "{STREAM}-medium"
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
        os.makedirs(f"{self.home}/drm")  # the kernel's list of HDMI ports; a test adds one
        # the TV: remembers what it was last told, answers a power question, and can be made slow
        self.script("cec-ctl", 'echo "$*" >>"$HOME/cec.calls"\n[ -e "$HOME/slow" ] && sleep 2\ncase "$*" in\n'
                    '*--standby*) echo standby >"$HOME/tvstate";;\n*--image-view-on*) echo on >"$HOME/tvstate";;\n'
                    '*--give-device-power-status*) [ -e "$HOME/tvstate" ] && echo "pwr-state: $(cat "$HOME/tvstate")";;\nesac\nexit 0')
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        env = dict(os.environ, HOME=self.home, XDG_RUNTIME_DIR=f"{self.home}/run", PI_VIEW_PORT=str(self.port), PI_VIEW_PACE="0.01", PI_VIEW_DRM=f"{self.home}/drm",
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

    def test_bundles_show_their_sizes_and_can_be_deleted(self):
        for path, body in (("/api/bundle-delete", {"name": "x"}), ("/api/problem-delete", {}), ("/api/bundles-clear", {})):
            self.assertEqual(self.ask(path, body)[0], 401, path)
        self.pair()
        state = lambda: json.loads(self.ask("/api/state")[1])  # noqa: E731
        self.assertEqual((state()["bundles"]["count"], state()["bundles"]["total"]), (0, 0))

        reports = f"{self.home}/.local/state/pi-view/reports"
        os.makedirs(reports, exist_ok=True)
        crash, stall = "pi-view-debug-20261220-000001-decoder-crash.zip", "pi-view-debug-20261220-000002-wall-stalled.zip"
        mine = "pi-view-debug-20261220-000003-asked-for-on-the-page.zip"
        for name, size in ((crash, 100), (stall, 200), (mine, 300)):
            with open(f"{reports}/{name}", "w") as f:
                f.write("x" * size)
        with open(f"{self.home}/.local/state/pi-view/problems.json", "w") as f:
            json.dump([{"at": 1000 + i, "kind": k, "summary": "S", "action": "kept", "note": "N", "bundle": b}
                       for i, (k, b) in enumerate((("decoder-crash", crash), ("wall-stalled", stall)))], f)
        now = state()
        self.assertEqual([(p["bundle"], p["size"]) for p in now["problems"]], [(stall, 200), (crash, 100)])
        self.assertEqual((now["bundles"]["count"], now["bundles"]["total"], now["bundles"]["keep"]), (3, 600, 12))
        self.assertEqual([(b["name"], b["size"]) for b in now["bundles"]["others"]], [(mine, 300)])

        for body in ({"name": "../../config.json"}, {"name": ["x"]}, {}):
            self.assertEqual(self.ask("/api/bundle-delete", body)[0], 400, body)
        for body in ({"at": "1000", "kind": "decoder-crash"}, {"at": 1000, "kind": "other"}, {}):
            self.assertEqual(self.ask("/api/problem-delete", body)[0], 400, body)

        self.assertEqual(self.ask("/api/bundle-delete", {"name": mine})[0], 200)
        self.assertEqual(state()["bundles"]["others"], [])
        self.assertEqual(self.ask("/api/problem-delete", {"at": 1000, "kind": "decoder-crash"})[0], 200)
        self.assertEqual([p["kind"] for p in state()["problems"]], ["wall-stalled"])
        self.assertEqual(os.listdir(reports), [stall])
        self.assertEqual(self.ask("/api/bundles-clear", {})[0], 200)
        now = state()
        self.assertEqual((now["problems"], now["bundles"]["count"], os.listdir(reports)), ([], 0, []))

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

    def test_the_readme_pictures_exist_and_are_left_out_of_what_a_pi_downloads(self):
        with open(f"{REPO}/README.md") as f:
            readme = f.read()
        pictures = set(__import__("re").findall(r'(?:src|srcset)="(docs/images/[^"]+)"', readme))
        self.assertGreaterEqual(len(pictures), 8)
        for path in pictures:
            self.assertTrue(os.path.exists(f"{REPO}/{path}"), path)
            self.assertLess(os.path.getsize(f"{REPO}/{path}"), 200000, path)  # the repository stays small
        for light in [p for p in pictures if not p.endswith("-dark.png")]:
            self.assertIn(light.replace(".png", "-dark.png"), pictures)  # every picture has a dark one
        with open(f"{REPO}/.gitattributes") as f:
            self.assertIn("docs/ export-ignore", f.read())  # the Pi's upgrade archive does not carry them

    def test_a_group_note_is_not_counted_as_a_dropped_tile(self):
        today = time.strftime("%F")
        os.makedirs(f"{self.home}/.local/state/pi-view", exist_ok=True)
        with open(f"{self.home}/.local/state/pi-view/drops.log", "w") as f:
            f.write(f"{today} 10:00:01 tile 2 Driveway STALLED (no video progress for 20s); stopping player\n"
                    f"{today} 10:00:03 tile 3 Garage STALLED (no video progress for 20s); stopping player\n"
                    f"{today} 10:00:12 GROUP 2 tiles stalled together: tile 2 Driveway, tile 3 Garage; 7 of 9 tiles playing; "
                    "the UniFi console answered in 3 ms\n")
        self.pair()
        self.assertEqual(self.status()["drops"], 2)

    def test_guessing_is_stopped(self):
        code = self.tv_code()
        wrong = f"{(int(code) + 1) % 10**6:06d}"
        for _ in range(5):
            self.ask("/api/pair", {"code": wrong})
        status, text = self.ask("/api/pair", {"code": code})
        self.assertEqual(status, 400)
        self.assertIn("Too many", text)

    def pairing_driver(self, body):
        """Run body with a Pairing whose clock is t[0], in the test's own home, and return the dict it fills in as out."""
        driver = textwrap.dedent("""
            import json, sys
            sys.path.insert(0, sys.argv[1])
            import web
            t = [1000.0]
            p = web.Pairing()
            p.clock = lambda: t[0]
            out = {}
            def says(call, *args):
                try:
                    call(*args)
                    return ""
                except web.Problem as e:
                    return str(e)
            def wrong_five_times():
                for _ in range(5):
                    says(p.pair, "000000" if p.current() != "000000" else "000001")
        """) + textwrap.dedent(body) + "\nprint(json.dumps(out))"
        r = subprocess.run([sys.executable, "-c", driver, REPO], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_each_round_of_wrong_codes_makes_the_wait_twice_as_long(self):
        out = self.pairing_driver("""
            waits = []
            for _ in range(8):  # eight rounds of guessing, each as soon as it is allowed
                wrong_five_times()
                waits.append(round(p.wait_until - t[0]))
                t[0] = p.wait_until + 0.5
            out["waits"] = waits
            wrong_five_times()
            out["said"] = says(p.pair, p.current())  # even the right code is refused during the wait
            t[0] = p.wait_until + 0.5
            out["worked"] = bool(p.pair(p.current()))
            wrong_five_times()
            out["after_success"] = round(p.wait_until - t[0])
        """)
        self.assertEqual(out["waits"], [30, 60, 120, 240, 480, 960, 1920, 3600])  # and never more than an hour
        self.assertRegex(out["said"], r"Too many wrong codes\. Wait \d+ (seconds|minutes), then use the new code on the TV\.")
        self.assertTrue(out["worked"])
        self.assertEqual(out["after_success"], 30)  # a right code starts the count again

    def test_the_setup_screen_cannot_keep_covering_a_wall_that_is_set_up(self):
        self.pair()
        self.ask("/api/connect", {"console": "192.0.2.1", "key": "good-test-key"})
        self.ask("/api/layout", {"layout": "4", "tiles": ["Front door", "Driveway", "", ""]})
        out = self.pairing_driver("""
            out["first"] = says(p.show)
            out["still_on"] = says(p.show)  # asking again while it is showing changes nothing
            until = p.show_until
            t[0] += web.SHOW_FOR + 1
            out["unchanged"] = p.show_until == until
            out["too_soon"] = says(p.show)
            t[0] += web.SHOW_EVERY
            out["later"] = says(p.show)
        """)
        self.assertEqual((out["first"], out["still_on"], out["later"]), ("", "", ""))
        self.assertTrue(out["unchanged"])
        self.assertIn("a few minutes ago", out["too_soon"])
        self.assertEqual(self.ask("/api/show-code", {})[0], 200)
        self.assertEqual(self.ask("/api/show-code", {})[0], 200)  # still inside the first showing

    def test_a_wall_that_is_not_set_up_always_shows_its_code_on_request(self):
        out = self.pairing_driver("""
            out["says"] = [says(p.show), (t.__setitem__(0, t[0] + web.SHOW_FOR + 1), says(p.show))[1]]
        """)
        self.assertEqual(out["says"], ["", ""])

    def test_idle_and_half_sent_requests_are_let_go(self):
        quiet = socket.create_connection(("127.0.0.1", self.port))
        half = socket.create_connection(("127.0.0.1", self.port))
        half.sendall(b"POST /api/pair HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: 50\r\n\r\n{")
        for conn in (quiet, half):
            conn.settimeout(25)
        started = time.time()
        for conn in (quiet, half):
            try:
                data = conn.recv(100)  # b"" is the server closing the connection
            except TimeoutError:
                self.fail("the server kept an idle connection open")
            self.assertNotIn(b"200", data)
            conn.close()
        self.assertLess(time.time() - started, 22)
        self.assertEqual(self.ask("/api/state")[0], 200)  # and the page is still there

    def test_odd_requests_get_an_answer_and_do_not_break_the_page(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        conn.request("POST", "/api/pair", "[" * 60000, {"Content-Type": "application/json"})
        self.assertEqual(conn.getresponse().status, 400)  # nested too deeply to read
        conn.close()
        status, text = self.ask("/api/pair", {"code": "000000"}, {"Content-Type": "APPLICATION/JSON; charset=utf-8"})
        self.assertEqual((status, "not the code" in text), (400, True))  # not refused as the wrong kind of request
        self.pair()
        self.assertEqual(self.ask("/api/auto-restart", {"enabled": "false"})[0], 400)  # not turned on by the word false
        self.assertEqual(json.loads(self.ask("/api/state")[1])["autoRestart"]["enabled"], True)
        self.assertEqual(self.ask("/api/connect", {"console": "HTTPS://192.0.2.1/", "key": "good-test-key"})[0], 200)
        with open(f"{self.home}/updating", "w") as f:
            f.write("active\n")
        os.makedirs(f"{self.home}/.local/state/pi-view", exist_ok=True)
        with open(f"{self.home}/.local/state/pi-view/update.log", "w") as f:
            f.write("an upgrade is half way")
        status, text = self.ask("/api/upgrade", {})
        self.assertEqual((status, "already running" in text), (400, True))
        self.assertEqual(self.read(".local/state/pi-view/update.log"), "an upgrade is half way")  # not emptied

    def test_a_lookup_that_runs_out_of_time_leaves_the_key_and_address_as_they_were(self):
        self.pair()
        self.assertEqual(self.ask("/api/connect", {"console": "192.0.2.1", "key": "good-test-key"})[0], 200)
        with open(f"{self.app}/discover.py", "w") as f:  # a console that does not answer in time
            f.write("import time\ntime.sleep(60)\n")
        driver = ("import sys; sys.path.insert(0, sys.argv[1]); import web\n"
                  "try:\n    web.Wall().connect('192.0.2.99', 'second-test-key')\nexcept web.Problem as e:\n    print(e)\n")
        r = subprocess.run([sys.executable, "-c", driver, self.app], env=dict(self.env, PI_VIEW_LOOKUP_TIMEOUT="2"),
                           capture_output=True, text=True, timeout=60)
        self.assertIn("took too long", r.stdout, r.stderr)
        self.assertEqual(self.read(".config/pi-view/api-key").strip(), "good-test-key")
        self.assertEqual(self.config()["console"], "192.0.2.1")
        # so "Find cameras" with the key box empty still sends the old key only to the old address
        status, text = self.ask("/api/connect", {"console": "192.0.2.99", "key": ""})
        self.assertIn("enter the API key again", text)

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

    def set_up_wall(self):
        """A wall with one saved layout and TV times, as a person would have left it."""
        self.pair()
        self.assertEqual(self.ask("/api/connect", {"console": "192.0.2.1", "key": "good-test-key"})[0], 200)
        self.ask("/api/layout", {"layout": "4", "tiles": ["Front door", "Driveway", "", ""], "fit": ["Front door"]})
        self.ask("/api/layout-save", {"name": "Out front", "layout": "4", "tiles": ["Front door", "Driveway", "", ""],
                                      "fit": ["Front door"]})
        self.ask("/api/tv", {"enabled": True, "off": "23:15", "on": "06:30", "stopCameras": True})

    def clear_calls(self):
        open(f"{self.home}/calls", "w").close()

    def test_a_backup_holds_the_settings_and_puts_them_back(self):
        self.set_up_wall()
        status, text, disposition = self.fetch("/api/backup")
        self.assertEqual(status, 200)
        self.assertRegex(disposition, r'^attachment; filename="pi-view-backup-\d{4}-\d\d-\d\d\.json"$')
        backup = json.loads(text)
        self.assertEqual(backup["settings"]["layout"], "4")
        self.assertEqual(backup["settings"]["cameras"], ["Front door", "Driveway", "", ""])
        self.assertEqual(backup["settings"]["fit"], ["Front door"])
        self.assertEqual(backup["settings"]["savedLayouts"][0]["name"], "Out front")
        self.assertEqual(backup["tv"], {"enabled": True, "off": "23:15", "on": "06:30"})
        self.assertTrue(backup["settings"]["stopWhenTvOff"])
        # the key only when asked for, and never a stream address or a pairing
        self.assertNotIn("apiKey", backup)
        for secret in ("good-test-key", "secretstreamtoken", "rtsp", "pi_view"):
            self.assertNotIn(secret, text.decode())
        self.assertEqual(json.loads(self.fetch("/api/backup?key=1")[1])["apiKey"], "good-test-key")

        # change everything, then put it back
        self.ask("/api/layout", {"layout": "1", "tiles": ["Driveway"]})
        self.ask("/api/layout-delete", {"name": "Out front"})
        self.ask("/api/tv", {"enabled": False, "off": "", "on": ""})
        self.clear_calls()
        shown = json.loads(self.ask("/api/restore-check", {"backup": backup})[1])
        self.assertEqual((shown["wall"], shown["saved"], shown["key"]), ({"tiles": 4, "cameras": 2, "fit": 1}, ["Out front"], "kept"))
        self.assertEqual(self.config()["layout"], "1")  # looking changes nothing
        self.assertEqual(self.read("calls"), "")
        done = json.loads(self.ask("/api/restore", {"backup": backup})[1])
        self.assertEqual(done, {"restarted": True, "needKey": False, "lookupError": "", "missing": []})
        self.assertIn("restart pi-view.service", self.read("calls"))
        state = json.loads(self.ask("/api/state")[1])
        self.assertEqual((state["layout"], state["tiles"], state["fit"]), ("4", ["Front door", "Driveway", "", ""], ["Front door"]))
        self.assertEqual([p["name"] for p in state["saved"]], ["Out front"])
        self.assertEqual({k: state["tv"][k] for k in ("enabled", "off", "on", "stopCameras")}, {"enabled": True, "off": "23:15", "on": "06:30", "stopCameras": True})
        with open(f"{self.home}/.config/pi-view/sessions.json") as f:
            self.assertTrue(json.load(f))  # the paired browser is still paired

    def test_each_camera_can_be_set_to_its_own_stream(self):
        self.set_up_wall()
        state = json.loads(self.ask("/api/state")[1])
        have = {c["name"]: c["qualities"] for c in state["cameras"]}
        self.assertEqual((have["Front door"], have["Driveway"], have["Unplugged"]), (["low"], ["low", "medium"], []))
        self.assertEqual(state["quality"], {})
        tiles = ["Front door", "Driveway", "", ""]
        self.clear_calls()
        # Auto is no setting at all; a camera that is gone from Protect keeps nothing
        r = self.ask("/api/layout", {"layout": "4", "tiles": tiles, "quality": {"Driveway": "medium", "Front door": "auto", "Gone": "low"}})
        self.assertEqual(r[0], 200, r)
        self.assertIn("restart pi-view.service", self.read("calls"))
        self.assertEqual(self.config()["quality"], {"Driveway": "medium"})
        self.assertEqual(json.loads(self.ask("/api/state")[1])["quality"], {"Driveway": "medium"})
        # a layout from the page that says nothing about streams leaves them as they were
        self.ask("/api/layout", {"layout": "4", "tiles": tiles})
        self.assertEqual(self.config()["quality"], {"Driveway": "medium"})
        # switching to a saved layout does too
        self.assertEqual(self.ask("/api/layout-use", {"name": "Out front"})[0], 200)
        self.assertEqual(self.config()["quality"], {"Driveway": "medium"})
        for bad in ({"Front door": "high"}, {"Driveway": "ultra"}, {"Driveway": 5}, ["Driveway"], "low"):
            r = self.ask("/api/layout", {"layout": "4", "tiles": tiles, "quality": bad})
            self.assertEqual(r[0], 400, bad)
        self.assertIn("has no high stream", self.ask("/api/layout", {"layout": "4", "tiles": tiles, "quality": {"Front door": "high"}})[1])
        self.assertEqual(self.config()["quality"], {"Driveway": "medium"})  # a refused request changes nothing
        self.assertEqual(self.ask("/api/layout", {"layout": "4", "tiles": tiles, "quality": {}})[0], 200)
        self.assertNotIn("quality", self.config())  # all on Auto leaves nothing behind

    def test_the_stream_choice_goes_into_a_backup_and_comes_back(self):
        self.set_up_wall()
        self.ask("/api/layout", {"layout": "4", "tiles": ["Front door", "Driveway", "", ""], "quality": {"Driveway": "medium"}})
        backup = json.loads(self.fetch("/api/backup")[1])
        self.assertEqual(backup["settings"]["quality"], {"Driveway": "medium"})
        self.ask("/api/layout", {"layout": "4", "tiles": ["Front door", "Driveway", "", ""], "quality": {}})
        self.assertNotIn("quality", self.config())
        self.assertEqual(self.ask("/api/restore", {"backup": backup})[0], 200)
        self.assertEqual(self.config()["quality"], {"Driveway": "medium"})
        for bad in ({"Driveway": "ultra"}, ["Driveway"], {"": "low"}, {"x" * 200: "low"}):
            broken = json.loads(json.dumps(backup))
            broken["settings"]["quality"] = bad
            self.assertEqual(self.ask("/api/restore-check", {"backup": broken})[0], 400, bad)

    def test_streams_from_the_command_line(self):
        self.set_up_wall()
        run = lambda *a: subprocess.run([sys.executable, "-I", f"{self.app}/web.py", *a], env=self.env, capture_output=True, text=True)
        r = run("quality")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertRegex(r.stdout, r"Driveway\s+auto\s+\(has low, medium\)")
        self.assertRegex(r.stdout, r"Front door\s+auto\s+\(has low\)")
        self.assertNotIn("Unplugged", r.stdout)
        self.clear_calls()
        r = run("quality", "driveway", "medium")  # capitals do not matter
        self.assertEqual((r.returncode, r.stdout.splitlines()[0]), (0, "Driveway is now on Medium. The wall is restarting."), r.stderr)
        self.assertEqual(self.config()["quality"], {"Driveway": "medium"})
        self.assertEqual(self.config()["layout"], "4")  # nothing else moved
        self.assertIn("restart pi-view.service", self.read("calls"))
        self.assertRegex(run("quality").stdout, r"Driveway\s+medium")
        for args, said in ((("Front door", "high"), "has no high stream"), (("Nobody", "low"), "No camera called Nobody"),
                           (("Driveway", "ultra"), "pi-view quality NAME")):
            r = run("quality", *args)
            self.assertEqual(r.returncode, 1, args)
            self.assertIn(said, r.stderr)
        self.assertEqual(run("quality", "Driveway", "auto").returncode, 0)
        self.assertNotIn("quality", self.config())

    def test_the_page_and_command_offer_the_stream_choice(self):
        with open(f"{REPO}/web/index.html") as f:
            page = f.read()
        for mark in ("function addQuality", "High is often 2K or 4K", "quality});"):
            self.assertIn(mark, page)
        r = subprocess.run([sys.executable, f"{REPO}/pi-view", "quality", "--help"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0)
        self.assertIn("pi-view quality", r.stdout)
        overview = subprocess.run([sys.executable, f"{REPO}/pi-view", "help"], capture_output=True, text=True).stdout
        self.assertRegex(overview, r"pi-view quality \[NAME low\|medium\|high\|auto\]\s+show or set")

    def test_a_wall_set_by_hand_with_a_grid_is_restarted_by_a_restore(self):
        self.set_up_wall()
        path = f"{self.home}/.config/pi-view/config.json"
        with open(path) as f:
            cfg = json.load(f)
        cfg.pop("layout")
        cfg.update(grid=[2, 2], cameras=["Front door", "Driveway", "", ""])  # as config.example.json shows
        with open(path, "w") as f:
            json.dump(cfg, f)
        backup = json.loads(self.fetch("/api/backup")[1])
        self.assertEqual(backup["settings"]["grid"], [2, 2])
        self.clear_calls()
        done = json.loads(self.ask("/api/restore", {"backup": backup})[1])
        self.assertTrue(done["restarted"], done)
        self.assertIn("restart pi-view.service", self.read("calls"))
        self.assertEqual(self.config()["grid"], [2, 2])  # kept as it was, not turned into a layout

    def test_a_backup_with_no_date_or_version_is_still_a_backup(self):
        self.set_up_wall()
        backup = json.loads(self.fetch("/api/backup")[1])
        del backup["made"], backup["version"]
        status, body = self.ask("/api/restore-check", {"backup": backup})[:2]
        self.assertEqual(status, 200, body)
        shown = json.loads(body)
        self.assertEqual((shown["made"], shown["version"]), ("", ""))

    def test_the_console_cannot_send_the_api_key_elsewhere_with_a_redirect(self):
        import http.server
        import ssl
        import threading
        seen = []

        class Elsewhere(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.headers.get("X-API-Key"))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *args):
                pass

        other = http.server.HTTPServer(("127.0.0.1", 0), Elsewhere)

        class Redirecting(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{other.server_port}/leak")
                self.end_headers()

            def log_message(self, *args):
                pass

        console = http.server.HTTPServer(("127.0.0.1", 0), Redirecting)
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=127.0.0.1", "-days", "1",
                        "-keyout", f"{self.home}/k.pem", "-out", f"{self.home}/c.pem"], capture_output=True, check=True)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2  # no old protocol versions, even in a test
        context.load_cert_chain(f"{self.home}/c.pem", f"{self.home}/k.pem")
        console.socket = context.wrap_socket(console.socket, server_side=True)
        for server in (other, console):
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
        r = subprocess.run([sys.executable, "-I", f"{REPO}/discover.py", f"127.0.0.1:{console.server_port}"],
                           env=dict(self.env, PI_VIEW_KEY="test-key-for-redirect"), capture_output=True, text=True, timeout=60)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(seen, [], "the key went to the address the console redirected to")

    def test_a_backup_must_be_nothing_but_a_backup(self):
        self.set_up_wall()
        good = json.loads(self.fetch("/api/backup")[1])
        before = self.config()

        def bad(change, message):
            data = json.loads(json.dumps(good))
            change(data)
            for path in ("/api/restore-check", "/api/restore"):
                status, text = self.ask(path, {"backup": data})
                self.assertEqual(status, 400, message)
                self.assertIn(message, text)

        bad(lambda d: d.pop("pi-view-backup"), "not a pi-view backup")
        bad(lambda d: d.update({"pi-view-backup": 2}), "newer pi-view")
        bad(lambda d: d.update({"settings": []}), "not a pi-view backup")
        bad(lambda d: d["settings"].update({"layout": "5"}), "(layout)")
        bad(lambda d: d["settings"].update({"cameras": ["a"] * 5}), "(cameras)")
        bad(lambda d: d["settings"].update({"cameras": [["x"]]}), "(cameras)")
        bad(lambda d: d["settings"].update({"console": "http://x/y"}), "(console)")
        bad(lambda d: d["settings"].update({"autoRestart": "yes"}), "(autoRestart)")
        bad(lambda d: d["settings"].update({"cec_device": "/dev/sda"}), "(cec_device)")
        bad(lambda d: d["settings"].update({"savedLayouts": [{"name": "", "layout": "4", "tiles": []}]}), "(savedLayouts)")
        bad(lambda d: d["settings"].update({"savedLayouts": [{"name": "x", "layout": "1", "tiles": ["a", "b"]}]}), "(savedLayouts)")
        bad(lambda d: d["tv"].update({"off": "25:00"}), "(tv)")
        bad(lambda d: d["tv"].update({"off": "06:30"}), "(tv)")
        bad(lambda d: d.update({"apiKey": "short"}), "API key in the backup")
        self.assertEqual(self.ask("/api/restore", {"backup": "text"})[0], 400)
        self.assertEqual(self.ask("/api/restore", {})[0], 400)
        self.assertEqual(self.config(), before)
        # a setting nobody knows is left out, not kept
        good["settings"]["surprise"] = 1
        self.assertEqual(self.ask("/api/restore", {"backup": good})[0], 200)
        self.assertNotIn("surprise", self.config())

    def test_a_backup_needs_a_browser_that_is_paired(self):
        self.assertEqual(self.fetch("/api/backup")[0], 401)
        self.assertEqual(self.fetch("/api/backup?key=1")[0], 401)
        self.assertEqual(self.ask("/api/restore", {"backup": {}})[0], 401)
        self.assertEqual(self.ask("/api/restore-check", {"backup": {}})[0], 401)

    def test_restoring_on_another_console_does_not_keep_the_old_key(self):
        self.set_up_wall()
        backup = json.loads(self.fetch("/api/backup")[1])
        backup["settings"]["console"] = "192.0.2.77"
        self.assertEqual(json.loads(self.ask("/api/restore-check", {"backup": backup})[1])["key"], "missing")
        self.clear_calls()
        done = json.loads(self.ask("/api/restore", {"backup": backup})[1])
        self.assertEqual((done["restarted"], done["needKey"]), (False, True))
        self.assertNotIn("restart pi-view.service", self.read("calls"))
        self.assertEqual(self.config()["console"], "192.0.2.77")
        self.assertFalse(os.path.exists(f"{self.home}/.config/pi-view/api-key"))  # it was entered for the old address
        self.assertFalse(os.path.exists(f"{self.home}/.config/pi-view/streams.json"))
        self.assertFalse(json.loads(self.ask("/api/state")[1])["configured"])

        # with the key in the file, the cameras are found again and the wall starts
        backup["apiKey"] = "good-test-key"
        backup["settings"]["cameras"] = ["Front door", "Gone", "", ""]
        self.assertEqual(json.loads(self.ask("/api/restore-check", {"backup": backup})[1])["key"], "in the file")
        done = json.loads(self.ask("/api/restore", {"backup": backup})[1])
        self.assertEqual(done, {"restarted": True, "needKey": False, "lookupError": "", "missing": ["Gone"]})
        self.assertEqual(self.config()["cameras"], ["Front door", "", "", ""])
        self.assertEqual(oct(os.stat(f"{self.home}/.config/pi-view/api-key").st_mode & 0o777), "0o600")

        # a key that the console refuses is said so, and the wall is left as it is
        backup["apiKey"] = "bad-test-key"
        self.clear_calls()
        done = json.loads(self.ask("/api/restore", {"backup": backup})[1])
        self.assertEqual((done["restarted"], done["lookupError"]), (False, "UniFi Protect did not accept that API key."))
        self.assertNotIn("restart pi-view.service", self.read("calls"))

    def test_backup_and_restore_from_the_command_line(self):
        self.set_up_wall()
        run = lambda *a, **k: subprocess.run([sys.executable, "-I", f"{self.app}/web.py", *a], env=self.env,
                                              capture_output=True, text=True, cwd=self.home, **k)
        r = run("backup", "mine.json")
        self.assertEqual(r.returncode, 0)
        self.assertIn("API key is not in the file", r.stdout)
        path = f"{self.home}/mine.json"
        self.assertEqual(oct(os.stat(path).st_mode & 0o777), "0o600")
        with open(path) as f:
            self.assertNotIn("apiKey", json.load(f))
        self.assertIn("keep it private", run("backup", "keyed.json", "--with-key").stdout)
        with open(f"{self.home}/keyed.json") as f:
            self.assertEqual(json.load(f)["apiKey"], "good-test-key")
        self.assertEqual(run("backup", "a", "b").returncode, 1)

        self.ask("/api/layout", {"layout": "1", "tiles": ["Driveway"]})
        self.clear_calls()
        r = run("restore", "mine.json")  # nobody to ask, so it does nothing
        self.assertEqual(r.returncode, 1)
        self.assertIn("--yes", r.stderr)
        self.assertIn("4 tiles, 2 cameras, 1 on Fit", r.stdout)
        self.assertEqual(self.config()["layout"], "1")
        r = run("restore", "mine.json", "--yes")
        self.assertEqual((r.returncode, "Restored. The wall is restarting." in r.stdout), (0, True))
        self.assertEqual(self.config()["layout"], "4")
        self.assertIn("restart pi-view.service", self.read("calls"))
        with open(f"{self.home}/junk.json", "w") as f:
            f.write("not json")
        for name in ("junk.json", "missing.json"):
            r = run("restore", name, "--yes")
            self.assertEqual(r.returncode, 1)
            self.assertIn("Could not read", r.stderr)
        with open(f"{self.home}/odd.json", "w") as f:
            json.dump({"pi-view-backup": 1, "settings": {"layout": "7"}}, f)
        self.assertIn("(layout)", run("restore", "odd.json", "--yes").stderr)

    def test_the_page_has_the_backup_section_and_the_command_explains_itself(self):
        with open(f"{REPO}/web/index.html") as f:
            page = f.read()
        for mark in ('id="download"', 'id="backupfile"', 'id="dorestore"', "5. Backup and restore"):
            self.assertIn(mark, page)
        for command in ("backup", "restore"):
            r = subprocess.run([sys.executable, f"{REPO}/pi-view", command, "--help"], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0)
            self.assertIn(f"pi-view {command}", r.stdout)
        overview = subprocess.run([sys.executable, f"{REPO}/pi-view", "help"], capture_output=True, text=True).stdout
        self.assertRegex(overview, r"pi-view backup \[FILE\] \[--with-key\]\s+save the settings")

    def test_a_hand_written_grid_is_shown_as_it_is(self):
        os.makedirs(f"{self.home}/.config/pi-view", exist_ok=True)
        with open(f"{self.home}/.config/pi-view/config.json", "w") as f:
            json.dump({"console": "192.0.2.1", "grid": [3, 3], "cameras": ["b", "a"]}, f)
        self.pair()
        state = json.loads(self.ask("/api/state")[1])
        self.assertEqual((state["layout"], state["tiles"]), ("9", ["b", "a"]))

    def screen(self, *states):
        """Make the Pi see HDMI ports in these states, such as screen("disconnected", "disconnected")."""
        shutil.rmtree(f"{self.home}/drm", ignore_errors=True)
        for i, state in enumerate(states, 1):
            os.makedirs(f"{self.home}/drm/card1-HDMI-A-{i}")
            with open(f"{self.home}/drm/card1-HDMI-A-{i}/status", "w") as f:
                f.write(state + "\n")
        os.makedirs(f"{self.home}/drm", exist_ok=True)

    def test_the_page_says_when_no_display_is_detected(self):
        self.pair()
        shown = lambda: json.loads(self.ask("/api/state")[1])["status"]["display"]
        self.assertEqual(shown(), "?")  # no ports to ask: say nothing
        self.screen("disconnected", "disconnected")
        self.assertEqual(shown(), "none")
        self.screen("disconnected", "connected")
        self.assertEqual(shown(), "ok")
        # a TV that was switched off on purpose may stop answering, and that is no problem
        self.screen("disconnected", "disconnected")
        os.makedirs(f"{self.home}/.local/state/pi-view", exist_ok=True)
        open(f"{self.home}/.local/state/pi-view/tv-off", "w").close()
        self.assertEqual(shown(), "?")
        os.remove(f"{self.home}/.local/state/pi-view/tv-off")
        self.assertEqual(shown(), "none")
        with open(f"{REPO}/web/index.html") as f:
            page = f.read()
        for mark in ("No display detected", "check the HDMI cable and that the TV has power"):
            self.assertIn(mark, page)

    def test_pi_view_status_says_when_no_display_is_detected(self):
        self.screen("disconnected", "disconnected")
        status = lambda: subprocess.run([sys.executable, f"{REPO}/pi-view", "status"], env=self.env, capture_output=True, text=True, timeout=120).stdout
        self.assertIn("No display detected on either HDMI port", status())
        self.screen("connected")
        self.assertNotIn("No display", status())
        self.screen("disconnected", "disconnected")
        os.makedirs(f"{self.home}/.local/state/pi-view", exist_ok=True)
        open(f"{self.home}/.local/state/pi-view/tv-off", "w").close()  # off on purpose
        out = status()
        self.assertNotIn("No display", out)
        self.assertIn("The TV is off by the schedule", out)

    def wait_for_tv(self):
        """The state of the TV buttons once the one that was pressed has finished."""
        for _ in range(100):
            now = json.loads(self.ask("/api/state")[1])["tvNow"]
            if not now["busy"]:
                return now
            time.sleep(0.1)
        self.fail("the TV button never finished")

    def test_the_tv_buttons_send_the_cec_commands(self):
        self.pair()
        self.assertEqual(self.wait_for_tv()["last"], "")
        self.assertEqual(self.ask("/api/tv-now", {"action": "on"})[0], 200)
        now = self.wait_for_tv()
        self.assertRegex(now["result"], r"^Turned on at \d\d:\d\d:\d\d, the TV said on\. From this page\.$")
        self.assertEqual((now["ok"], now["last"]), (True, now["result"]))
        calls = self.read("cec.calls")
        self.assertIn("--image-view-on", calls)
        self.assertIn("--active-source phys-addr=1.0.0.0", calls)
        self.assertNotIn("--standby", calls)
        open(f"{self.home}/cec.calls", "w").close()

        self.assertEqual(self.ask("/api/tv-now", {"action": "off"})[0], 200)
        self.assertRegex(self.wait_for_tv()["result"], r"^Turned off at \S+, the TV said standby\. From this page\.$")
        self.assertIn("--standby", self.read("cec.calls"))
        self.assertTrue(os.path.exists(f"{self.home}/.local/state/pi-view/tv-off"))  # the cameras may stop, as with the schedule
        self.assertTrue(json.loads(self.ask("/api/state")[1])["status"]["tvOff"])
        open(f"{self.home}/cec.calls", "w").close()

        # forcing the input sends only the input, and leaves the power alone
        self.assertEqual(self.ask("/api/tv-now", {"action": "input"})[0], 200)
        self.assertRegex(self.wait_for_tv()["result"], r"^Switched the TV to the Pi at \S+\. From this page\.$")
        calls = self.read("cec.calls")
        self.assertEqual(calls.count("--active-source phys-addr=1.0.0.0"), 2)
        for power in ("--standby", "--image-view-on"):
            self.assertNotIn(power, calls)
        self.assertTrue(os.path.exists(f"{self.home}/.local/state/pi-view/tv-off"))

        self.assertEqual(self.ask("/api/tv-now", {"action": "check"})[0], 200)
        self.assertEqual(self.wait_for_tv()["result"], "The TV says it is in standby.")
        os.remove(f"{self.home}/tvstate")  # a TV with HDMI-CEC switched off does not answer
        self.assertEqual(self.ask("/api/tv-now", {"action": "check"})[0], 200)
        now = self.wait_for_tv()
        self.assertEqual(now["ok"], False)
        self.assertIn("did not answer", now["result"])

        self.assertEqual(self.ask("/api/tv-now", {"action": "on"})[0], 200)
        self.wait_for_tv()
        self.assertFalse(os.path.exists(f"{self.home}/.local/state/pi-view/tv-off"))
        for bad in ({}, {"action": "explode"}, {"action": ["on"]}, {"action": 5}):
            self.assertEqual(self.ask("/api/tv-now", bad)[0], 400, bad)

    def test_the_tv_buttons_take_one_press_at_a_time(self):
        self.pair()
        open(f"{self.home}/slow", "w").close()
        self.assertEqual(self.ask("/api/tv-now", {"action": "on"})[0], 200)
        now = json.loads(self.ask("/api/state")[1])["tvNow"]
        self.assertEqual(now["busy"], "on")  # the answer came at once, and the page is told what is happening
        status, text = self.ask("/api/tv-now", {"action": "off"})
        self.assertEqual(status, 400)
        self.assertIn("busy", text)
        self.assertEqual(self.ask("/api/tv-now", {"action": "check"})[0], 400)
        self.wait_for_tv()
        self.assertNotIn("--standby", self.read("cec.calls"))  # the second press did nothing

    def test_the_hdmi_port_is_a_setting_the_input_button_follows(self):
        self.pair()
        self.assertEqual(self.ask("/api/tv-port", {"port": 2})[0], 200)
        self.assertEqual(self.config()["cec_address"], "2.0.0.0")
        now = json.loads(self.ask("/api/state")[1])["tvNow"]
        self.assertEqual((now["port"], now["address"]), (2, "2.0.0.0"))
        self.assertEqual(self.ask("/api/tv-now", {"action": "input"})[0], 200)
        self.wait_for_tv()
        self.assertIn("--active-source phys-addr=2.0.0.0", self.read("cec.calls"))
        for bad in (0, 5, "2", None, True, 1.5, [1]):
            self.assertEqual(self.ask("/api/tv-port", {"port": bad})[0], 400, bad)
        self.assertEqual(self.config()["cec_address"], "2.0.0.0")  # a refused request changes nothing
        # a Pi behind an amplifier has a longer address, which only config.json can hold
        cfg = self.config()
        cfg["cec_address"] = "1.2.0.0"
        with open(f"{self.home}/.config/pi-view/config.json", "w") as f:
            json.dump(cfg, f)
        now = json.loads(self.ask("/api/state")[1])["tvNow"]
        self.assertEqual((now["port"], now["address"]), (None, "1.2.0.0"))
        cfg["cec_address"] = "nonsense"
        with open(f"{self.home}/.config/pi-view/config.json", "w") as f:
            json.dump(cfg, f)
        self.assertEqual(json.loads(self.ask("/api/state")[1])["tvNow"]["address"], "1.0.0.0")

    def test_the_tv_buttons_need_a_paired_browser_and_cec_ctl(self):
        self.pair()
        paired, self.cookie = self.cookie, ""
        for path, body in (("/api/tv-now", {"action": "on"}), ("/api/tv-port", {"port": 2})):
            self.assertEqual(self.ask(path, body)[0], 401, path)
        self.assertEqual(self.read("cec.calls"), "")
        self.cookie = paired
        os.remove(f"{self.home}/bin/cec-ctl")
        status, text = self.ask("/api/tv-now", {"action": "on"})
        self.assertEqual(status, 400)
        self.assertIn("cec-ctl is not installed", text)

    def test_tv_input_from_the_command_line_and_the_help(self):
        run = lambda *a: subprocess.run([sys.executable, f"{REPO}/pi-view", *a], env=self.env, capture_output=True, text=True)
        self.assertEqual(run("tv", "input").returncode, 0)
        self.assertEqual(self.read("cec.calls").count("--active-source phys-addr=1.0.0.0"), 2)
        self.assertNotIn("--standby", self.read("cec.calls"))
        self.assertNotIn("web page)", self.read(".local/state/pi-view/tv.log"))  # a shell is not the page
        r = run("tv", "bogus")
        self.assertEqual(r.returncode, 1)
        self.assertIn("pi-view tv on|off|input|status", r.stderr)
        self.assertIn("input", run("tv", "--help").stdout)
        with open(f"{REPO}/web/index.html") as f:
            page = f.read()
        for mark in ('id="tvnow-input"', "TV right now", 'id="tvport"', "/api/tv-now"):
            self.assertIn(mark, page)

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
