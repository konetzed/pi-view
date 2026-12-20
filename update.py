#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 Edward Konetzko (konetzed)
"""Install, upgrade or roll back pi-view from its GitHub releases.

  update.py check       say whether a newer release exists, without installing it
  update.py             install the newest release
  update.py v0.2.0      install that release
  update.py rollback    go back to the version that was running before
  update.py version     show what is installed

~/pi-view is a link to the version in use. Settings, the API key and logs live elsewhere and are not touched.
If the new version plays fewer tiles than the old one did, the old one is put back.
"""
import contextlib
import glob
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request

REPO = "konetzed/pi-view"
HOME = os.path.expanduser("~")
APP = f"{HOME}/pi-view"
COMMAND = f"{HOME}/.local/bin/pi-view"  # on the PATH of a new login shell, because Pi OS adds ~/.local/bin when it exists
STORE = f"{HOME}/.local/share/pi-view"
RELEASES = f"{STORE}/releases"
PREVIOUS = f"{STORE}/previous"
UNITS = f"{HOME}/.config/systemd/user"
CONF = f"{HOME}/.config/pi-view"
WAIT = 90  # seconds a new version has to get its tiles playing


def http_get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "pi-view-update"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read()


def latest_tag():
    return json.loads(http_get(f"https://api.github.com/repos/{REPO}/releases/latest"))["tag_name"]


def download(tag):
    return http_get(f"https://github.com/{REPO}/archive/refs/tags/{tag}.tar.gz")


def version_of(path):
    try:
        with open(f"{path}/VERSION") as f:
            return "v" + f.read().strip()
    except OSError:
        return "unreleased"


def unpack(tag):
    """Download a release into its own folder and check it before anything uses it."""
    target = f"{RELEASES}/{tag}"
    if os.path.isdir(target):
        return target
    tmp = tempfile.mkdtemp(dir=RELEASES, prefix=".new-")
    try:
        with tarfile.open(fileobj=io.BytesIO(download(tag)), mode="r:gz") as archive:
            archive.extractall(tmp, filter="data")
        (top,) = os.listdir(tmp)
        source = f"{tmp}/{top}"
        if version_of(source) != tag:
            sys.exit(f"the {tag} download says it is {version_of(source)}; nothing changed")
        for script in glob.glob(f"{source}/*.py"):
            with open(script) as f:
                compile(f.read(), script, "exec")
        with contextlib.suppress(OSError):
            os.chmod(f"{source}/pi-view", 0o755)
        os.rename(source, target)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return target


def link(path, target):
    tmp = path + ".tmp"
    if os.path.lexists(tmp):
        os.remove(tmp)
    os.symlink(target, tmp)
    os.replace(tmp, path)


def link_command():
    """Make "pi-view" a command: ~/.local/bin/pi-view points at the script in ~/pi-view, so it follows upgrades."""
    if not os.path.exists(f"{APP}/pi-view"):  # a version from before the command
        return
    if os.path.islink(COMMAND) and os.readlink(COMMAND) == f"{APP}/pi-view":
        return
    if os.path.lexists(COMMAND) and not os.path.islink(COMMAND):  # something of yours with that name
        return
    os.makedirs(os.path.dirname(COMMAND), exist_ok=True)
    link(COMMAND, f"{APP}/pi-view")


def adopt():
    """A copy of pi-view put in ~/pi-view by hand becomes the first stored version."""
    if os.path.isdir(APP) and not os.path.islink(APP):
        kept = f"{RELEASES}/copied-{time.strftime('%Y%m%d-%H%M%S')}"
        os.rename(APP, kept)
        link(APP, kept)


def systemctl(*args):
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True)


def playing():
    """Tiles the installed version reports as playing (0 if it cannot say)."""
    r = subprocess.run([sys.executable, "-I", f"{APP}/tiles.py", "health"], capture_output=True, text=True, timeout=120)
    m = re.search(r"playing (\d+) of", r.stdout)
    return int(m.group(1)) if m else 0


def configured():
    """True once there is something for the wall to show."""
    try:
        with open(f"{CONF}/config.json") as f:
            return bool(json.load(f).get("cameras")) and os.path.exists(f"{CONF}/streams.json")
    except (OSError, ValueError, AttributeError):
        return False


def has_web(path):
    return os.path.exists(f"{path}/systemd/pi-view-web.service")


def stop_wall():
    systemctl("stop", "pi-view.service")
    if os.path.exists(f"{APP}/tiles.py"):  # a wall that was started by hand
        subprocess.run([sys.executable, "-I", f"{APP}/tiles.py", "stop"], capture_output=True, timeout=60)


def activate(target):
    """Point ~/pi-view at a stored version, install its units and start it."""
    stop_wall()
    link(APP, target)
    link_command()
    os.makedirs(UNITS, exist_ok=True)
    new_timers = []
    for unit in sorted(glob.glob(f"{target}/systemd/*")):
        name = os.path.basename(unit)
        if name.endswith(".timer"):
            if os.path.exists(f"{UNITS}/{name}"):
                continue  # your on and off times are kept
            new_timers.append(name)
        shutil.copy(unit, f"{UNITS}/{name}")
    web = f"{UNITS}/pi-view-web.service"
    if not has_web(target) and os.path.exists(web):  # going back to a version without the web page
        systemctl("disable", "--now", "pi-view-web.service")
        os.remove(web)
    systemctl("daemon-reload")
    if has_web(target):
        systemctl("enable", "pi-view-web.service")
        systemctl("restart", "pi-view-web.service")
    if new_timers:
        systemctl("enable", "--now", *new_timers)
    if os.path.exists(f"{target}/systemd/pi-view.service"):
        systemctl("enable", "pi-view.service")
        if configured():
            systemctl("restart", "pi-view.service")


def cameras_stopped():
    """True while the TV is off and the settings say the cameras stay stopped until it wakes."""
    try:
        with open(f"{HOME}/.config/pi-view/config.json") as f:
            return os.path.exists(f"{HOME}/.local/state/pi-view/tv-off") and json.load(f).get("stopWhenTvOff") is True
    except (OSError, ValueError, AttributeError):
        return False


def healthy(need):
    if cameras_stopped():  # nothing is meant to be playing, so only the services can be checked
        need = 0
    deadline = time.time() + WAIT
    while True:
        web = not has_web(APP) or systemctl("is-active", "pi-view-web.service").stdout.strip() == "active"
        if web and systemctl("is-active", "pi-view.service").stdout.strip() == "active" and playing() >= need:
            return True
        if time.time() > deadline:
            return False
        time.sleep(3)


def switch(target):
    old = os.path.realpath(APP) if os.path.islink(APP) else None
    before = playing() if old and os.path.exists(f"{old}/tiles.py") else 0
    activate(target)
    if not configured():
        if has_web(target):
            print(f"installed {version_of(target)}. Finish setup in a browser: http://<this Pi's address>:8080\n"
                  "The TV shows the address and a code (after the reboot, on a new Pi).")
        else:
            print(f"installed {version_of(target)}. Add your settings and run discover.py, then:\n  systemctl --user restart pi-view")
    elif healthy(max(before, 1)):
        print(f"{version_of(target)} is running, " + ("the cameras are stopped while the TV is off"
                                                      if cameras_stopped() else f"{playing()} tiles playing"))
    elif old and os.path.exists(f"{old}/systemd/pi-view.service"):
        print(f"{version_of(target)} did not get the tiles playing; putting {version_of(old)} back")
        activate(old)
        if not healthy(max(before, 1)):
            print("the earlier version is not playing either: see journalctl --user -u pi-view")
        sys.exit(1)
    else:
        sys.exit(f"{version_of(target)} is installed but the tiles are not playing: see journalctl --user -u pi-view")
    if old and old != os.path.realpath(target):
        link(PREVIOUS, old)


def prune():
    keep = {os.path.realpath(APP), os.path.realpath(PREVIOUS)}
    for name in os.listdir(RELEASES):
        path = os.path.realpath(f"{RELEASES}/{name}")
        if path not in keep:
            shutil.rmtree(path, ignore_errors=True)


def main(argv):
    what = argv[0] if argv else None
    if what == "version":
        print(version_of(APP))
        return
    if what == "check":
        try:
            newest = latest_tag()
        except urllib.error.HTTPError as e:
            sys.exit(f"could not look for updates: GitHub answered with error {e.code}"
                     + (" (it allows only so many checks an hour; try later)" if e.code in (403, 429) else ""))
        except OSError:
            sys.exit("could not look for updates: is the Pi online?")
        mine = version_of(APP)
        print(f"{mine} is the newest release" if newest == mine else
              f"{mine} is installed; {newest} is available (install it with: python3 -I ~/pi-view/update.py)")
        return
    if what == "rollback":
        if not os.path.islink(PREVIOUS):
            sys.exit("there is no earlier version to go back to")
        earlier = os.path.realpath(PREVIOUS)
        if not os.path.exists(f"{earlier}/systemd/pi-view.service"):
            sys.exit("the earlier copy was not a release and cannot run as a service; nothing changed")
        switch(earlier)
        return
    tag = what or latest_tag()
    if not re.fullmatch(r"v\d+\.\d+\.\d+", tag):
        sys.exit(__doc__)
    if version_of(APP) == tag:
        print(f"already on {tag}")
        return
    os.makedirs(RELEASES, exist_ok=True)
    target = unpack(tag)
    adopt()
    switch(target)
    prune()


if __name__ == "__main__":
    main(sys.argv[1:])
