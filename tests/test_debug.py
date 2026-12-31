# SPDX-License-Identifier: AGPL-3.0-only
"""Debug bundles (nothing private in them, every camera still identifiable) and the decoder-crash handling."""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import zipfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOKEN_A, TOKEN_B = "AbCdEfGh12345678", "ZyXwVuTs98765432"
KEY = "test-api-key-value-123"
SECRET_BITS = [TOKEN_A, TOKEN_B, KEY, "192.0.2.77", "aa:bb:cc:dd:ee:ff", "rtsps://"]
NAMES = ["Front door", "Driveway", "Spare"]


def put(path, text):
    with open(path, "w") as f:
        f.write(text)


class Debug(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        conf, state = f"{self.home}/.config/pi-view", f"{self.home}/.local/state/pi-view"
        for d in (conf, f"{state}/logs", f"{self.home}/bin"):
            os.makedirs(d)
        cams = [
            {"name": "Front door", "size": [1600, 1200], "streams": {"low": f"rtsp://192.0.2.77:7447/{TOKEN_A}"}},
            {"name": "Driveway", "size": [1920, 1080], "streams": {"low": f"rtsp://192.0.2.77:7447/{TOKEN_B}"}},
            {"name": "Spare", "streams": {"low": "rtsp://192.0.2.77:7447/SpareToken12345678"}},
        ]
        put(f"{conf}/streams.json", json.dumps({"cameras": cams}))
        put(f"{conf}/config.json", json.dumps({"layout": "4", "cameras": ["Driveway", "Front door"], "fit": ["Front door"]}))
        put(f"{conf}/api-key", KEY + "\n")
        put(f"{state}/drops.log",
            f"2026-12-20 13:00:01 tile 2 Front door STALLED (no video progress for 20s); stopping player\n"
            f"2026-12-20 13:00:02 tile 1 Driveway ended; see rtsps://192.0.2.77:7441/{TOKEN_B}?enableSrtp\n")
        put(f"{state}/logs/t1.log",
            f"[ 1.0][i][cplayer] Playing: rtsps://192.0.2.77:7441/{TOKEN_B}?enableSrtp\n"
            "[ 1.1][v][ipc_3] Client connected\n[ 1.2][e][ffmpeg] connection to 192.0.2.77:7441 reset\n")
        put(f"{state}/logs/t2.log", f"[ 2.0][i][cplayer] Playing: rtsps://192.0.2.77:7441/{TOKEN_A}\n")
        self.dmesg = [
            "[    1.000000] eth0: Link is Up, mac aa:bb:cc:dd:ee:ff",
            "[   50.000000] bcm2835-codec bcm2835-codec: Mutex fail",
        ]
        self.script("dmesg", f'import sys; sys.stdout.write(open("{self.home}/kernel").read())')
        self.write_kernel()
        self.script("sudo", f'''import sys
open("{self.home}/sudo.calls", "a").write(" ".join(sys.argv[1:]) + "\\n")''')
        env = dict(os.environ, HOME=self.home, PATH=f"{self.home}/bin:{os.environ['PATH']}")
        self.env = env
        old = dict(os.environ)
        os.environ.update(HOME=self.home, PATH=env["PATH"])
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(old)))
        spec = importlib.util.spec_from_file_location("debug_under_test", f"{REPO}/debug.py")
        self.d = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.d)
        self.d.boot_id = lambda: "boot-one"

    def script(self, name, body):
        path = f"{self.home}/bin/{name}"
        with open(path, "w") as f:
            f.write(f"#!{sys.executable}\n" + textwrap.dedent(body))
        os.chmod(path, 0o755)

    def write_kernel(self, extra=()):
        put(f"{self.home}/kernel", "\n".join([*self.dmesg, *extra]) + "\n")

    def bundle(self, **kw):
        path = self.d.build("a test", **kw)
        with zipfile.ZipFile(path) as z:
            return path, {n: z.read(n).decode() for n in z.namelist()}

    # ---- hiding things

    def test_mask_keeps_the_camera_but_not_the_address(self):
        m = self.d.Mask(self.home)
        out = m.text(f"open rtsps://192.0.2.77:7441/{TOKEN_B}?enableSrtp then {TOKEN_A} on aa:bb:cc:dd:ee:ff "
                     f"{KEY} to 192.0.2.77 for Driveway in {self.home}/x, fe80::1ff:fe23:4567:890a")
        self.assertIn("<url cam1>", out)  # Driveway is on tile 1
        self.assertIn("<key cam2>", out)  # Front door is on tile 2
        self.assertEqual(m.leaks(out), [])
        self.assertIn("cam1 in ~/x", out)
        self.assertNotIn("fe80", out)

    def test_mask_labels_cameras_that_are_not_on_the_wall(self):
        self.assertEqual(self.d.Mask(self.home).text("Spare: rtsp://h/SpareToken12345678"), "other1: <url other1>")

    def test_times_are_not_taken_for_addresses(self):
        text = "2026-12-20 13:00:01 up 1:25:43 [  12.345] version 6.18.65 libavcodec 61.19.101"
        self.assertEqual(self.d.Mask(self.home).text(text), text)

    # ---- the bundle

    def test_bundle_has_no_secrets_but_names_the_cameras(self):
        _, files = self.bundle()
        everything = "\n".join(v for k, v in files.items() if k != "cameras.txt")
        for bit in SECRET_BITS:
            self.assertNotIn(bit, "\n".join(files.values()), bit)
        for name in NAMES:
            self.assertNotIn(name, everything, name)
        self.assertIn("tile 2 cam2 STALLED", files["drops.log"])
        self.assertIn("<url cam1>", files["drops.log"])
        self.assertIn("cam2 | tile 2 | Front door | 1600x1200 | Fit", files["cameras.txt"])
        self.assertIn("cam1 | tile 1 | Driveway | 1920x1080 | Fill", files["cameras.txt"])
        self.assertIn("other1 | not on the wall | Spare", files["cameras.txt"])
        self.assertNotIn("Client connected", files["players/cam1.log"])  # status checks are not what went wrong
        self.assertIn("reset", files["players/cam1.log"])
        self.assertIn("Mutex fail", files["kernel-problems.txt"])
        self.assertNotIn("Link is Up", files["kernel-problems.txt"])
        self.assertEqual(json.loads(files["config.txt"])["tiles"], ["cam1", "cam2"])

    def test_the_bundle_says_which_stream_each_camera_is_set_to(self):
        path = f"{self.home}/.config/pi-view/config.json"
        with open(path) as f:
            cfg = json.load(f)
        with open(path, "w") as f:
            json.dump({**cfg, "quality": {"Driveway": "medium"}}, f)
        _, files = self.bundle()
        self.assertIn("cam1 | tile 1 | Driveway | 1920x1080 | Fill | medium", files["cameras.txt"])
        self.assertIn("cam2 | tile 2 | Front door | 1600x1200 | Fit | auto", files["cameras.txt"])
        self.assertEqual(json.loads(files["config.txt"])["quality"], {"cam1": "medium"})
        for name in NAMES:
            self.assertNotIn(name, files["config.txt"])

    def screens(self, **ports):
        """HDMI ports as the kernel lists them, such as screens(**{"card1-HDMI-A-1": "connected"})."""
        drm = f"{self.home}/drm"
        shutil.rmtree(drm, ignore_errors=True)
        os.makedirs(drm)
        for port, state in ports.items():
            os.makedirs(f"{drm}/{port}")
            put(f"{drm}/{port}/status", state + "\n")
        os.environ["PI_VIEW_DRM"] = drm
        self.addCleanup(os.environ.pop, "PI_VIEW_DRM", None)

    def test_the_pi_knows_whether_it_can_see_a_screen(self):
        self.screens()  # nothing to ask, as on a computer that is not a Pi
        self.assertEqual(self.d.display(), "?")
        self.screens(**{"card1-HDMI-A-1": "disconnected", "card1-HDMI-A-2": "disconnected"})
        self.assertEqual(self.d.display(), "none")
        self.screens(**{"card1-HDMI-A-1": "disconnected", "card1-HDMI-A-2": "connected"})
        self.assertEqual(self.d.display(), "ok")
        self.screens(**{"card1-HDMI-A-1": "unknown"})
        self.assertEqual(self.d.display(), "?")  # not being sure is not a warning
        self.screens(**{"card1-DSI-1": "disconnected"})
        self.assertEqual(self.d.display(), "?")  # only HDMI ports count
        r = subprocess.run([sys.executable, "-I", f"{REPO}/debug.py", "display"], env=dict(self.env, PI_VIEW_DRM=f"{self.home}/drm"),
                           capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "?"))

    def test_a_bundle_says_whether_a_screen_was_seen(self):
        self.screens(**{"card1-HDMI-A-1": "disconnected", "card1-HDMI-A-2": "disconnected"})
        self.assertIn("screen: none seen on any HDMI port", self.bundle()[1]["summary.txt"])
        self.screens(**{"card1-HDMI-A-1": "connected"})
        self.assertIn("screen: seen on an HDMI port", self.bundle()[1]["summary.txt"])

    def test_bundle_can_leave_the_names_out(self):
        path, files = self.bundle(names=False)
        for name in NAMES:
            self.assertNotIn(name, "\n".join(files.values()), name)
        self.assertIn("cam2 | tile 2 | (left out) | 1600x1200 | Fit", files["cameras.txt"])
        with_names = self.bundle()[0]
        with zipfile.ZipFile(__import__("io").BytesIO(self.d.without_names(with_names))) as z:
            self.assertNotIn("Front door", z.read("cameras.txt").decode())
            self.assertIn("cam2", z.read("cameras.txt").decode())

    def test_a_bundle_that_would_leak_is_not_made(self):
        self.write_kernel(["[   60.000000] something printed http://nas.example/secret"])
        # an address in the kernel log is masked, so that is fine
        self.assertTrue(os.path.exists(self.bundle()[0]))
        original = self.d.Mask.text
        self.d.Mask.text = lambda self, s: s  # a masking that does nothing must be caught by the check
        self.addCleanup(setattr, self.d.Mask, "text", original)
        with self.assertRaises(RuntimeError):
            self.d.build("a test")

    def cameras(self, names, tiles=None):
        """Replace the cameras with ones of these names, all on the wall (tiles in the order given, or as told)."""
        conf = f"{self.home}/.config/pi-view"
        cams = [{"name": n, "streams": {"low": f"rtsp://192.0.2.77:7447/Token{i}Token{i}{i}"}} for i, n in enumerate(names)]
        put(f"{conf}/streams.json", json.dumps({"cameras": cams}))
        put(f"{conf}/config.json", json.dumps({"layout": "4", "cameras": tiles or list(names)}))

    def test_a_camera_whose_name_is_a_label_does_not_stop_the_bundle(self):
        for names in (["cam1", "cam2"], ["cam2", "cam1"], ["1", "2"], ["Front", "cam"], ["a", "Driveway"]):
            self.cameras(names)
            path, files = self.bundle()
            self.assertTrue(os.path.exists(path), names)
            self.assertIn(f"cam1 | tile 1 | {names[0]} |", files["cameras.txt"])
        # each name is replaced once, so two cameras with each other's labels for names are not mixed up
        self.cameras(["cam2", "cam1"])
        self.assertEqual(self.d.Mask(self.home).text("cam1 and cam2"), "cam2 and cam1")
        self.cameras(["a", "Driveway"])
        m = self.d.Mask(self.home)
        self.assertEqual(m.text("banana a Driveway"), "banana cam1 cam2")  # whole words only
        self.assertEqual(m.leaks("banana cam1 cam2"), [])
        self.assertEqual(m.leaks("a Driveway"), ["the name of cam1", "the name of cam2"])

    def test_stray_punctuation_in_a_log_does_not_stop_the_bundle(self):
        self.write_kernel(["[   60.000000] odd :// text and ftp:/ no"])
        self.assertTrue(os.path.exists(self.bundle()[0]))

    def test_more_of_what_identifies_an_installation_is_hidden(self):
        put(f"{self.home}/.config/pi-view/config.json",
            json.dumps({"console": "protect.example.lan", "layout": "4", "cameras": ["Driveway", "Front door"]}))
        user = os.path.basename(self.home)
        m = self.d.Mask(self.home)
        for text in ("my address is 192.0.2.50.", "192.0.2.50.lan", "50.2.0.192.in-addr.arpa", "to 192.0.2.50, 192.0.2.51",
                     "Failed to resolve hostname protect.example.lan", "Protect.Example.LAN:443",
                     f"{user} : TTY=pts/0 ; PWD=/ ; COMMAND=/bin/ls", f"session opened by {user}(uid=1000)",
                     "DCA632AABBCC", "dca6.32aa.bbcc", "SerialNumber: 10000000abcdef12", "Serial : 10000000abcdef12"):
            out = m.text(text)
            self.assertEqual(m.leaks(out), [], text)
            for bit in ("192.0.2.5", "protect.example", "DCA632", "dca6.32", "10000000abcdef12", f"{user} :", f"{user}("):
                self.assertNotIn(bit, out, text)
        self.assertEqual(m.leaks("resolve protect.example.lan"), ["the console's name"])
        # what looks like these but is not stays as it is
        text = "libavcodec 61.19.101 version 1.2.3.4.5 at 2026-12-20 13:00:01 pi-view and Raspberry Pi 4"
        self.assertEqual(m.text(text), text)

    def test_a_camera_name_with_a_bar_is_still_left_out(self):
        self.cameras(["Front | Door", "Driveway"])
        path, files = self.bundle(names=False)
        self.assertNotIn("Door", "\n".join(files.values()))
        self.assertIn("cam1 | tile 1 | (left out) | ", files["cameras.txt"])
        put(f"{self.home}/.config/pi-view/config.json", json.dumps({"layout": "4", "cameras": ["Driveway"]}))
        path, files = self.bundle(names=False)
        self.assertNotIn("Door", "\n".join(files.values()))  # one that is not on the wall, as well

    def test_the_end_of_a_huge_log_is_read_without_reading_all_of_it(self):
        path = f"{self.home}/big.log"
        chatter = "[ 1.1][v][ipc_3] Client connected\n"
        put(path, "".join(f"real {i}\n" for i in range(300)) + chatter * 300000)
        started = time.time()
        out = self.d.tail(path, 5, self.d.CHATTER)
        self.assertEqual(out, "".join(f"real {i}\n" for i in range(295, 300)))
        self.assertEqual(self.d.tail(path, 5), chatter * 5)
        self.assertLess(time.time() - started, 5)
        self.assertEqual(self.d.tail(path, 5, self.d.CHATTER, most=1 << 20), "(empty)\n")  # gave up looking, did not hang
        put(path, "no newline at the end")
        self.assertEqual(self.d.tail(path, 5), "no newline at the end\n")
        put(path, "")
        self.assertEqual(self.d.tail(path, 5), "(empty)\n")
        self.assertEqual(self.d.tail(f"{self.home}/nothing", 5), "(not there)\n")

    def test_only_the_newest_bundles_are_kept(self):
        os.makedirs(self.d.REPORTS, exist_ok=True)
        for i in range(self.d.KEEP_BUNDLES + 3):
            put(f"{self.d.REPORTS}/pi-view-debug-20260101-0000{i:02d}-x.zip", "")
        self.d.prune()
        self.assertEqual(len(self.d.bundles()), self.d.KEEP_BUNDLES)

    def saved(self, *names):
        """Stand-in bundles of the given sizes, and a problem entry for each one that is not asked for by hand."""
        os.makedirs(self.d.REPORTS, exist_ok=True)
        for name, size in names:
            put(f"{self.d.REPORTS}/{name}", "x" * size)

    def test_bundles_are_listed_with_their_sizes_and_reasons(self):
        self.assertEqual(self.d.bundle_info(), [])
        self.saved(("pi-view-debug-20261220-174639-decoder-crash.zip", 30790),
                   ("pi-view-debug-20261229-150157-asked-for-on-the-page.zip", 38016))
        found = self.d.bundle_info()
        self.assertEqual([(b["size"], b["reason"]) for b in found],
                         [(38016, "Asked for on this page"), (30790, "Video decoder crash")])
        self.assertEqual([self.d.size_text(n) for n in (0, 12, 30790, 68806, 2_500_000)],
                         ["0 KB", "1 KB", "31 KB", "69 KB", "2.5 MB"])

    def test_a_deleted_bundle_takes_its_entry_along_and_the_restart_limits_stay(self):
        one, two = "pi-view-debug-20261220-000001-decoder-crash.zip", "pi-view-debug-20261220-000002-wall-stalled.zip"
        self.saved((one, 10), (two, 20))
        self.d.record("decoder-crash", "A fault", "restarted", "The Pi was restarted.", one)
        self.d.record("wall-stalled", "A stall", "kept", "Nothing was restarted.", two)
        self.assertFalse(self.d.delete_bundle("../config.json"))  # only a name from the folder's own list
        self.assertTrue(os.path.exists(f"{self.home}/.config/pi-view/config.json"))

        self.assertTrue(self.d.delete_bundle(one))
        self.assertEqual(self.d.bundles(), [two])
        self.assertEqual([p["kind"] for p in self.d.shown_problems()], ["wall-stalled"])
        self.assertFalse(self.d.may_restart(self.d.problems())[0])  # the restart still counts
        self.assertFalse(self.d.delete_bundle(one))

        at = self.d.shown_problems()[0]["at"]
        self.assertFalse(self.d.delete_problem(at, "decoder-crash"))
        self.assertTrue(self.d.delete_problem(at, "wall-stalled"))
        self.assertEqual((self.d.bundles(), self.d.shown_problems(), len(self.d.problems())), ([], [], 2))

    def test_delete_all_empties_the_folder_and_the_list(self):
        self.saved(("pi-view-debug-20261220-000001-decoder-crash.zip", 10), ("pi-view-debug-20261220-000002-asked-for.zip", 10))
        self.d.record("decoder-crash", "A fault", "restarted", "The Pi was restarted.", "pi-view-debug-20261220-000001-decoder-crash.zip")
        self.d.delete_all()
        self.assertEqual((self.d.bundles(), self.d.shown_problems()), ([], []))
        self.assertFalse(self.d.may_restart(self.d.problems())[0])

    def test_bundles_from_the_command_line(self):
        def run(*args):
            return subprocess.run([sys.executable, "-I", f"{REPO}/debug.py", "bundles", *args], env=self.env,
                                  capture_output=True, text=True, timeout=60)

        self.assertIn("No debug bundles", run().stdout)
        one, two = "pi-view-debug-20261220-000001-asked-for.zip", "pi-view-debug-20261220-000002-asked-for.zip"
        self.saved((one, 30790), (two, 38016))
        listed = run().stdout
        for word in (one, two, "31 KB", "38 KB", "2 bundles, 69 KB in total"):
            self.assertIn(word, listed)
        self.assertNotEqual(run("delete", "nothing.zip").returncode, 0)
        self.assertEqual(run("delete", one).returncode, 0)
        self.assertEqual(self.d.bundles(), [two])
        self.assertEqual(run("delete", "all").returncode, 0)
        self.assertEqual(self.d.bundles(), [])

    def test_command_line_makes_a_bundle_without_the_web_page(self):
        r = subprocess.run([sys.executable, "-I", f"{REPO}/debug.py", "bundle"], env=self.env, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(zipfile.is_zipfile(r.stdout.strip()))
        r = subprocess.run([sys.executable, "-I", f"{REPO}/debug.py", "problems"], env=self.env, capture_output=True, text=True)
        self.assertIn("Nothing has gone wrong", r.stdout)

    # ---- noticing a crash

    def test_decoder_faults_are_told_from_other_messages(self):
        c = self.d.classify
        oops = [(1, "Unable to handle kernel NULL pointer dereference"), (2, "pc : buffer_from_host+0x40 [bcm2835_mmal_vchiq]")]
        self.assertEqual(c(oops)[0], "decoder-crash")
        self.assertEqual(c([(i, "bcm2835-codec: Mutex fail") for i in range(3)])[0], "decoder-stuck")
        self.assertIsNone(c([(1, "bcm2835-codec: Mutex fail")]))  # once is not enough
        self.assertIsNone(c([(1, "Oops: wifi driver"), (2, "brcmfmac: something")]))  # not the decoder
        self.assertIsNone(c([(1, "usb 1-1: new high-speed USB device")]))
        # a whole boot log names the video drivers, so an unrelated warning in it is not a decoder crash
        boot = [(3.0, "v4l2: registered as /dev/video10"), (4.0, "vc_sm_cma: loaded"), (60.0, "brcmfmac: Call trace:")]
        self.assertIsNone(c(boot))
        self.assertEqual(c(boot + [(61.0, "pc : vchiq_something [vchiq]")])[0], "decoder-crash")

    def test_each_kernel_message_is_looked_at_once(self):
        self.write_kernel([f"[   {50 + i}.000000] bcm2835-codec bcm2835-codec: Mutex fail" for i in range(1, 4)])
        self.assertEqual(self.d.new_fault()[0], "decoder-stuck")
        self.assertIsNone(self.d.new_fault())
        self.write_kernel([f"[   {50 + i}.000000] bcm2835-codec bcm2835-codec: Mutex fail" for i in range(1, 4)] +
                          ["[  90.000000] Unable to handle kernel paging request", "[  90.100000] mmal: x"])
        self.assertEqual(self.d.new_fault()[0], "decoder-crash")
        self.d.boot_id = lambda: "boot-two"  # after a restart the kernel's log starts again
        self.write_kernel(["[    5.000000] hello"])
        self.assertIsNone(self.d.new_fault())

    def test_restarts_are_limited(self):
        now = time.time()
        done = lambda ago: {"action": "restarted", "at": now - ago}  # noqa: E731
        self.assertEqual(self.d.may_restart([], now), (True, ""))
        self.assertFalse(self.d.may_restart([done(600)], now)[0])
        self.assertTrue(self.d.may_restart([done(3600)], now)[0])
        self.assertFalse(self.d.may_restart([done(3600), done(7200), done(9000)], now)[0])
        self.assertTrue(self.d.may_restart([{"action": "kept", "at": now - 10}], now)[0])

    def react(self, playing, tv_off=False, allowed=True, config=None):
        self.d.can_restart = lambda: allowed
        if config is not None:
            path = f"{self.home}/.config/pi-view/config.json"
            with open(path) as f:
                cfg = json.load(f)
            put(path, json.dumps({**cfg, **config}))
        restarted = []
        waits = []
        action = self.d.react("decoder-crash", "The kernel reported a fault", wall=lambda: (playing, 6),
                              tv_off=lambda: tv_off, restart=lambda: restarted.append(1), wait=waits.append)
        return action, restarted, self.d.problems()

    def test_a_dead_wall_is_restarted_after_the_bundle_is_saved(self):
        action, restarted, problems = self.react(0)
        self.assertEqual((action, len(restarted)), ("restarted", 1))
        self.assertEqual(problems[-1]["action"], "restarted")
        self.assertTrue(os.path.exists(f"{self.d.REPORTS}/{problems[-1]['bundle']}"))  # saved before the restart

    def test_a_dead_wall_is_restarted_even_when_no_bundle_can_be_made(self):
        def refuse(*args, **kw):
            raise RuntimeError("it would give something away")
        self.d.build = refuse
        action, restarted, problems = self.react(0)
        self.assertEqual((action, len(restarted)), ("restarted", 1))
        self.assertEqual((problems[-1]["action"], problems[-1]["bundle"]), ("restarted", None))

    def test_a_dead_wall_is_restarted_when_the_card_is_full(self):
        def full(*args, **kw):
            raise OSError(28, "No space left on device")
        self.d.build = full  # no bundle
        self.d.write_private = full  # and no record, so the limits cannot be enforced
        self.d.uptime = lambda: 7200.0  # but the Pi has been up long enough that this cannot be a loop
        action, restarted, _ = self.react(0)
        self.assertEqual((action, len(restarted)), ("restarted", 1))

    def test_with_no_record_a_restart_is_held_back_soon_after_booting(self):
        def full(*args, **kw):
            raise OSError(28, "No space left on device")
        self.d.write_private = full
        self.d.uptime = lambda: 300.0  # it may have restarted itself five minutes ago: this could be a loop
        action, restarted, _ = self.react(0)
        self.assertEqual((action, restarted), ("limit", []))

    def test_a_kernel_fault_is_still_seen_when_the_cursor_cannot_be_written(self):
        def full(*args, **kw):
            raise OSError(28, "No space left on device")
        self.d.write_private = full
        self.write_kernel(["[   99.000000] Unable to handle kernel NULL pointer dereference",
                           "[   99.000100] pc : buffer_from_host+0x40 [bcm2835_mmal_vchiq]"])
        first = self.d.new_fault()
        self.assertEqual(first[0], "decoder-crash")
        self.assertIsNone(self.d.new_fault())  # and not seen again on every look

    def test_players_and_tiles_are_numbered_apart_when_there_are_gaps(self):
        conf = f"{self.home}/.config/pi-view/config.json"
        put(conf, json.dumps({"layout": "4", "cameras": ["", "Driveway", "", "Front door"], "fit": []}))
        self.assertEqual(self.d.players(), [(1, 2, "Driveway"), (2, 4, "Front door")])
        # a camera with no stream leaves its tile empty as well, so the players after it move up
        put(f"{self.home}/.config/pi-view/streams.json", json.dumps({"cameras": [
            {"name": "Driveway", "streams": {}}, {"name": "Front door", "streams": {"low": "rtsp://192.0.2.77:7447/x"}}]}))
        self.assertEqual(self.d.players(), [(1, 4, "Front door")])
        # the wall says which tiles it really started, and that is what counts
        put(f"{self.home}/.local/state/pi-view/tiles.map", json.dumps([2, 4]))
        self.assertEqual(self.d.players(), [(1, 2, "Driveway"), (2, 4, "Front door")])
        put(f"{self.home}/.local/state/pi-view/tiles.map", "[9, 12]")  # nonsense is ignored
        self.assertEqual(self.d.players(), [(1, 4, "Front door")])

    def test_a_bundle_takes_each_players_log_from_its_own_file_under_the_tile_it_is_on(self):
        put(f"{self.home}/.config/pi-view/config.json",
            json.dumps({"layout": "4", "cameras": ["", "Driveway", "", "Front door"], "fit": []}))
        put(f"{self.home}/.local/state/pi-view/logs/t1.log", "[ 1.0][i][cplayer] the first player\n")
        put(f"{self.home}/.local/state/pi-view/logs/t2.log", "[ 2.0][i][cplayer] the second player\n")
        files = dict(self.d.parts("test"))
        self.assertIn("first player", files["players/cam2.log"])  # Driveway is tile 2 and the first player
        self.assertIn("second player", files["players/cam4.log"])
        self.assertNotIn("players/cam1.log", files)

    def reply_server(self, *pieces):
        """A control socket that answers the first request with these pieces, a moment apart."""
        import socket
        import threading
        path = f"{self.home}/p.sock"
        server = socket.socket(socket.AF_UNIX)
        server.bind(path)
        server.listen()
        self.addCleanup(server.close)

        def serve():
            client, _ = server.accept()
            client.recv(4096)
            for piece in pieces:
                if piece is None:
                    break
                client.sendall(piece)
                time.sleep(0.2)
            client.close()
        threading.Thread(target=serve, daemon=True).start()
        return path

    def test_a_reply_that_arrives_in_pieces_is_read_whole(self):
        path = self.reply_server(b'{"data": ', b'42, "request_id": 7, "error": "success"}\n')
        self.assertEqual(self.d.ask_player(path, "time-pos"), 42)

    def test_other_lines_from_a_player_are_skipped(self):
        path = self.reply_server(b'{"event": "tick"}\n{"data": 1.5, "request_id": 3, "error": "success"}\n'
                                 b'{"data": 8, "request_id": 7, "error": "success"}\n')
        self.assertEqual(self.d.ask_player(path, "time-pos"), 8)

    def test_a_player_that_never_finishes_its_reply_gives_up_on_time(self):
        path = self.reply_server(b'{"data": 4')
        started = time.monotonic()
        with self.assertRaises(OSError):
            self.d.ask_player(path, "time-pos", timeout=1)
        self.assertLess(time.monotonic() - started, 3)

    def test_a_working_wall_is_left_alone(self):
        self.assertEqual(self.react(5)[:2], ("kept", []))

    def test_no_restart_while_the_tv_is_off_or_when_switched_off_or_not_allowed(self):
        self.assertEqual(self.react(0, tv_off=True)[:2], ("tv-off", []))
        self.assertEqual(self.react(0, config={"autoRestart": False})[:2], ("disabled", []))
        self.assertEqual(self.react(0, config={"autoRestart": True}, allowed=False)[:2], ("not-allowed", []))
        self.assertEqual(len(self.d.problems()), 3)  # each is still recorded, with its bundle

    def test_it_does_not_restart_in_a_loop(self):
        self.assertEqual(self.react(0)[0], "restarted")
        self.assertEqual(self.react(0)[:2], ("limit", []))

    def test_the_wall_must_be_down_on_both_looks(self):
        looks = iter([(0, 6), (6, 6)])
        self.d.can_restart = lambda: True
        action = self.d.react("decoder-crash", "x", wall=lambda: next(looks), tv_off=lambda: False,
                              restart=lambda: self.fail("restarted a wall that recovered"), wait=lambda s: None)
        self.assertEqual(action, "kept")

    def test_restart_is_forced_if_the_ordinary_one_does_not_happen(self):
        self.d.restart_pi(sleep=lambda s: None)
        with open(f"{self.home}/sudo.calls") as f:
            calls = f.read().splitlines()
        self.assertEqual(calls, ["-n /usr/bin/systemctl reboot", "-n /usr/bin/systemctl reboot --force --force"])

    def test_a_stalled_wall_is_saved_once_in_half_an_hour(self):
        self.assertTrue(self.d.stalled_wall(4, [], 1000))
        self.assertFalse(self.d.stalled_wall(1, [], 1000))  # one camera cannot be a wall
        self.assertFalse(self.d.stalled_wall(4, [{"kind": "wall-stalled", "at": 500}], 1000))
        self.assertTrue(self.d.stalled_wall(4, [{"kind": "wall-stalled", "at": 500}], 5000))


if __name__ == "__main__":
    unittest.main()
