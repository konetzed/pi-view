#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 Edward Konetzko (konetzed)
"""TV power over HDMI-CEC for pi-view.

  tv.py off      put the TV in standby (and tell the supervisor the TV is off on purpose)
  tv.py on       wake the TV, switch it to this Pi's input, retry until it reports 'on'
  tv.py input    switch the TV to this Pi's input, without changing its power
  tv.py status   print the TV's reported power state

Every run appends a line to ~/.local/state/pi-view/tv.log in local time.
"""
import json
import os
import re
import subprocess
import sys
import time

DIR = os.path.expanduser("~/.local/state/pi-view")
os.makedirs(DIR, mode=0o700, exist_ok=True)
try:
    with open(os.path.expanduser("~/.config/pi-view/config.json")) as f:
        CFG = json.load(f)
except (OSError, ValueError):
    CFG = {}
FLAG = f"{DIR}/tv-off"
LOG = f"{DIR}/tv.log"
DEV = CFG.get("cec_device", "/dev/cec0")   # cec0 is the HDMI port next to USB-C
PHYS = CFG.get("cec_address", "1.0.0.0")   # the TV input the Pi is plugged into (1.0.0.0 = HDMI 1)
PACE = float(os.environ.get("PI_VIEW_PACE", "1"))  # the tests shorten the waits
BY = " (from the web page)" if os.environ.get("PI_VIEW_BY") else ""  # the page says so when it runs this


def log(msg):
    with open(LOG, "a") as f:
        f.write(f"{time.strftime('%F %T %Z')} {msg}\n")


def cec(*args):
    r = subprocess.run(["cec-ctl", "-d", DEV, *args], capture_output=True, text=True, timeout=20)
    return r.stdout + r.stderr


def configure():
    # The adapter comes up empty after every boot; claiming an address is harmless if already claimed.
    cec("--playback", "--osd-name", "pi-view")


def power():
    m = re.search(r"pwr-state:\s*([\w-]+)", cec("--to", "0", "--give-device-power-status"))
    return m.group(1) if m else "no-reply"


def off():
    open(FLAG, "w").close()
    configure()
    state = "?"
    for attempt in range(1, 4):
        cec("--to", "0", "--standby")
        time.sleep(8 * PACE)
        state = power()
        if state == "standby":
            break
    log(f"off: TV reports {state} after {attempt} attempt(s){BY}")


def on():
    configure()
    state = "?"
    for attempt in range(1, 7):
        cec("--to", "0", "--image-view-on")
        time.sleep(6 * PACE)
        cec("--active-source", f"phys-addr={PHYS}")
        time.sleep(4 * PACE)
        state = power()
        if state == "on":
            break
    cec("--active-source", f"phys-addr={PHYS}")  # some TVs fall back to their old input as they finish waking
    try:
        os.remove(FLAG)
    except FileNotFoundError:
        pass
    log(f"on: TV reports {state} after {attempt} attempt(s){BY}")


def switch_input():
    configure()
    cec("--active-source", f"phys-addr={PHYS}")
    time.sleep(2 * PACE)
    cec("--active-source", f"phys-addr={PHYS}")  # some TVs ignore the first one
    log(f"input: sent active source for {PHYS}{BY}")


cmd = sys.argv[1] if len(sys.argv) > 1 else ""
if cmd == "off":
    off()
elif cmd == "on":
    on()
elif cmd == "input":
    switch_input()
elif cmd == "status":
    configure()
    print(power())
else:
    sys.exit(__doc__)
