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

    def test_only_the_newest_bundles_are_kept(self):
        os.makedirs(self.d.REPORTS, exist_ok=True)
        for i in range(self.d.KEEP_BUNDLES + 3):
            put(f"{self.d.REPORTS}/pi-view-debug-20260101-0000{i:02d}-x.zip", "")
        self.d.prune()
        self.assertEqual(len(self.d.bundles()), self.d.KEEP_BUNDLES)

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
