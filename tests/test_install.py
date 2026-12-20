# SPDX-License-Identifier: AGPL-3.0-only
"""install.sh against a made-up Raspberry Pi: what it changes, and that a second run changes nothing."""
import os
import shutil
import subprocess
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Stand-ins write what they were asked to do to $HOME/calls, and change the made-up system the way the real ones would.
FAKES = {
    "uname": 'echo aarch64',
    "id": 'case "$1" in -u) echo 1000;; -un) echo pi;; -nG) cat "$HOME/groups";; esac',
    "sudo": '''case "$1" in -v) exit 0;; -n) [ -e "$PI_VIEW_ROOT/etc/sudoers.d/pi-view" ]; exit $?;; esac; exec "$@"''',
    "visudo": 'echo "visudo $*" >>"$HOME/calls"; grep -q "NOPASSWD: /usr/bin/systemctl reboot," "$2"',
    "dpkg-query": 'for p; do :; done; grep -qx "$p" "$HOME/installed" 2>/dev/null && echo "install ok installed" || exit 1',
    "apt-get": 'echo "apt-get $*" >>"$HOME/calls"; [ "$1" = install ] && { shift 2; printf "%s\\n" "$@" >>"$HOME/installed"; }; exit 0',
    "raspi-config": '''echo "raspi-config $*" >>"$HOME/calls"; d="$PI_VIEW_ROOT/etc/systemd/system/getty@tty1.service.d"
mkdir -p "$d"; echo "ExecStart=-/sbin/agetty --autologin pi --noclear %I" >"$d/autologin.conf"''',
    "usermod": 'echo "usermod $*" >>"$HOME/calls"; echo "pi sudo video render" >"$HOME/groups"',
    "timedatectl": 'echo America/Chicago',
    "reboot": 'echo reboot >>"$HOME/calls"',
    "curl": '''echo "curl" >>"$HOME/calls"
cat >"$3" <<'PY'
import os
os.makedirs(os.environ["HOME"] + "/pi-view", exist_ok=True)
open(os.environ["HOME"] + "/pi-view/VERSION", "w").write("9.9.9")
PY''',
}


class Install(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        self.root = f"{self.home}/root"
        os.makedirs(f"{self.home}/bin")
        os.makedirs(f"{self.root}/boot/firmware")
        os.makedirs(f"{self.root}/etc/sudoers.d")
        os.makedirs(f"{self.root}/proc/device-tree")
        self.boot = f"{self.root}/boot/firmware/config.txt"
        self.write(self.boot, "dtparam=audio=on\n[cm4]\notg_mode=1\n")
        self.write(f"{self.root}/etc/os-release", "VERSION_CODENAME=trixie\n")
        self.write(f"{self.root}/proc/device-tree/model", "Raspberry Pi 4 Model B Rev 1.4\0")
        self.write(f"{self.home}/groups", "pi sudo\n")
        self.write(f"{self.home}/.profile", "# mine\n")
        for name, body in FAKES.items():
            self.write(f"{self.home}/bin/{name}", f"#!/bin/sh\n{body}\n")
            os.chmod(f"{self.home}/bin/{name}", 0o755)

    def write(self, path, text):
        with open(path, "w") as f:
            f.write(text)

    def read(self, path):
        try:
            with open(path) as f:
                return f.read()
        except FileNotFoundError:
            return ""

    def install(self, *args):
        env = dict(os.environ, HOME=self.home, PI_VIEW_ROOT=self.root, PATH=f"{self.home}/bin:{os.environ['PATH']}")
        return subprocess.run(["bash", f"{REPO}/install.sh", *args], env=env, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=60)

    def test_dry_run_changes_nothing(self):
        r = self.install("--dry-run")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(r.stdout.count("  todo  "), 7, r.stdout)
        self.assertEqual(self.read(f"{self.home}/calls"), "")
        self.assertEqual(self.read(f"{self.home}/.profile"), "# mine\n")
        self.assertEqual(r.stdout.count("would run:"), 7, r.stdout)

    def test_will_not_change_things_without_a_yes(self):
        r = self.install()
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.read(f"{self.home}/calls"), "")

    def test_sets_up_a_fresh_pi_once(self):
        r = self.install("--yes")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        calls = self.read(f"{self.home}/calls")
        self.assertIn("apt-get install -y mpv labwc wlr-randr v4l-utils", calls)
        self.assertIn("do_boot_behaviour B2", calls)
        self.assertIn("usermod -aG video,render pi", calls)
        self.assertNotIn("reboot", calls)  # never without being asked
        self.assertIn("Reboot to finish", r.stdout)
        self.assertTrue(self.read(self.boot).endswith("[all]\ngpu_mem=256\n"))
        self.assertNotIn("gpu_mem", self.read(self.boot + ".before-pi-view"))
        self.assertEqual(self.read(f"{self.home}/.profile").count("exec labwc"), 1)
        self.assertEqual(self.read(f"{self.home}/pi-view/VERSION"), "9.9.9")
        rule = self.read(f"{self.root}/etc/sudoers.d/pi-view")  # restarting is the only thing it allows
        self.assertIn("pi ALL=(root) NOPASSWD: /usr/bin/systemctl reboot, /usr/bin/systemctl reboot --force --force\n", rule)
        self.assertEqual(len([l for l in rule.splitlines() if l and not l.startswith("#")]), 1)
        self.assertEqual(oct(os.stat(f"{self.root}/etc/sudoers.d/pi-view").st_mode & 0o777), "0o440")

        profile, boot = self.read(f"{self.home}/.profile"), self.read(self.boot)
        r = self.install("--yes")
        self.assertIn("nothing to do", r.stdout)
        self.assertEqual(self.read(f"{self.home}/calls"), calls)
        self.assertEqual((self.read(f"{self.home}/.profile"), self.read(self.boot)), (profile, boot))
        self.assertEqual(self.install("--dry-run").returncode, 0)

    def test_refuses_other_machines(self):
        self.write(f"{self.root}/proc/device-tree/model", "Some PC")
        r = self.install("--yes")
        self.assertIn("does not look like a Raspberry Pi", r.stderr)
        self.assertEqual(self.read(f"{self.home}/calls"), "")


if __name__ == "__main__":
    unittest.main()
