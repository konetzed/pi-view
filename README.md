# pi-view

A camera wall for Raspberry Pi, with UniFi Protect discovery: one `mpv` window per camera, placed
in a grid on the TV, restarted when a stream drops, with the TV switched off and on over HDMI-CEC.

**Status: early.** It starts at boot and can be upgraded and rolled back. There is no web setup page yet.

## What has been tested

On a Raspberry Pi 4 Model B (8 GB), Raspberry Pi OS Lite 64-bit (Trixie), one 1080p TV, H.264 streams
from UniFi Protect:

| Test | Result |
|---|---|
| 9 Low streams | about 21 hours with no drops |
| 12 Low streams | clean for over an hour |
| 16 Low streams | fine in a short test |
| 20 Low streams | the last four never started |
| 4K streams | garbage on screen; do not use them |

A fan or heatsink is advisable. Pi 5, H.265 cameras and a second display are untested.

## Setup

On a fresh Raspberry Pi OS Lite install with SSH turned on:

```bash
sudo apt update
```

```bash
sudo apt install -y mpv labwc wlr-randr v4l-utils
```

Log in automatically on the console:

```bash
sudo raspi-config nonint do_boot_behaviour B2
```

### GPU memory (required)

The video decoder takes its buffers from the GPU's share of memory, and the default share is too small
for a wall: extra tiles stay black. Set it to 256 MB (this does nothing if `gpu_mem` is already set):

```bash
grep -q '^gpu_mem=' /boot/firmware/config.txt || printf '\n[all]\ngpu_mem=256\n' | sudo tee -a /boot/firmware/config.txt
```

It takes effect after a reboot. To check it, this should print `reloc_total=236M`:

```bash
vcgencmd get_mem reloc_total
```

### Start the desktop on the console

Add this to `~/.profile` to start the compositor on the first console:

```sh
if [ -z "$WAYLAND_DISPLAY" ] && [ "$(tty)" = "/dev/tty1" ]; then
    exec labwc
fi
```

Then reboot, and install the newest release:

```bash
curl -fsSLo /tmp/update.py https://raw.githubusercontent.com/konetzed/pi-view/main/update.py && python3 -I /tmp/update.py
```

This puts the code in `~/pi-view`, and sets up the service that starts the wall at boot and the TV timers.

### Settings

```bash
mkdir -p ~/.config/pi-view && cp ~/pi-view/config.example.json ~/.config/pi-view/config.json
```

Edit `config.json`: `console` is your UniFi Protect address, `grid` is columns and rows, and `cameras`
lists camera names as Protect spells them, left to right and top to bottom.

Create an Integration API key in Protect and store it without it showing on screen:

```bash
(umask 077; read -rsp "API key: " K && printf '%s\n' "$K" > ~/.config/pi-view/api-key)
```

```bash
python3 -I ~/pi-view/discover.py
```

Discovery only reads from Protect, and it finds streams that are already enabled there. Then start the wall:

```bash
systemctl --user restart pi-view
```

## Running it

| To | Run |
|---|---|
| restart the wall after changing settings | `systemctl --user restart pi-view` |
| stop it | `systemctl --user stop pi-view` |
| count playing tiles | `python3 -I ~/pi-view/tiles.py health` |
| see each tile | `python3 -I ~/pi-view/tiles.py stats` |
| see dropped streams | `cat ~/.local/state/pi-view/drops.log` |

Each tile uses the encrypted stream and zero-copy decoding. To give a tile the Medium stream, put
`{"6": "rtsps+zc+med"}` in `~/.local/state/pi-view/variants.json` and restart.

## Upgrading

```bash
python3 -I ~/pi-view/update.py
```

This installs the newest release and restarts the wall. If fewer tiles play than before, it puts the old
version back. To go back yourself:

```bash
python3 -I ~/pi-view/update.py rollback
```

Settings, the API key and your timer times are kept. Upgrades never change `config.txt`, `~/.profile` or
installed packages; release notes will say if one needs it.

## TV on and off

The TV goes off at 22:00 and on at 08:00. To change that, edit `OnCalendar` in the `pi-view-tv-*.timer`
files in `~/.config/systemd/user/`, then run `systemctl --user daemon-reload`. A reboot while the TV is
meant to be off may wake it.

## Making a release

Change `VERSION`, commit, then push a matching tag such as `v0.2.0`. GitHub runs the tests and publishes
the release. Features get a new minor number, fixes a new last number.

```bash
python3 -m unittest discover -s tests
```

## Keep these private

`streams.json` and the files in `~/.local/state/pi-view/logs/` contain stream addresses that let
anyone on your network watch the cameras. Remove them before sharing a log.

## License

Copyright (C) 2026 Edward Konetzko (konetzed). Licensed under the
[GNU Affero General Public License v3.0](LICENSE), version 3 only. It comes with no warranty.

The license covers the code, not the name. "pi-view" is the name of this project, so please give a
changed version that you distribute a different name.

pi-view is not affiliated with or endorsed by Ubiquiti or Raspberry Pi.
