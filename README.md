# pi-view

A camera wall for Raspberry Pi, with UniFi Protect discovery: one `mpv` window per camera, placed
in a grid on the TV, restarted when a stream drops, with the TV switched off and on over HDMI-CEC.

**Status: early.** It starts at boot, is set up from a web page, and can be upgraded and rolled back.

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

Write Raspberry Pi OS Lite (64-bit) to a card, turn on SSH, log in as your normal user and run:

```bash
curl -fsSLo /tmp/install.sh https://raw.githubusercontent.com/konetzed/pi-view/main/install.sh && bash /tmp/install.sh
```

It checks the Pi, lists what it would change, and asks before doing it. It uses `sudo` only for those changes:

| It sets up | Why |
|---|---|
| `mpv`, `labwc`, `wlr-randr`, `v4l-utils` | the players, the compositor and TV control |
| console login at boot | so the wall can start without a keyboard |
| `gpu_mem=256` in `/boot/firmware/config.txt` (the old file is kept) | without it, extra tiles stay black |
| `video` and `render` groups | access to the video hardware |
| a few lines in `~/.profile` | start the compositor on the first console |
| the newest release in `~/pi-view` | the wall service, the web page and the TV timers |

Reboot when it asks. Running it again is safe, and `bash /tmp/install.sh --dry-run` only shows what it would do.

### Settings

After the reboot the TV shows an address and a six-digit code. Open the address on your phone or
computer, type the code, then:

1. **Connect your cameras:** enter your UniFi Protect address and an Integration API key (create one in
   Protect).
2. **Lay out the wall:** pick 1, 4, 6, 9 or 16 cameras and choose which goes where. A camera that is not
   16:9, such as a 4:3 doorbell, gets a choice: **Fill** crops it to cover the tile, **Fit** shows the whole
   picture with bars.
3. **TV schedule:** set when the TV goes off and on.

The same page shows how many tiles are playing, and can restart, check for updates, upgrade and roll back.
After an upgrade it lists what changed (from `CHANGELOG.md`) and asks you to reload. To pair another
browser later, use "Show code on TV".

Over SSH you can pair without seeing the TV, and manage the paired browsers:

| To | Run |
|---|---|
| get a one-time pairing code | `python3 -I ~/pi-view/web.py code` |
| list the paired browsers | `python3 -I ~/pi-view/web.py pairings` |
| remove one, or all | `python3 -I ~/pi-view/web.py unpair ID` or `unpair all` |

The page is for your home network. It speaks plain HTTP, so the API key is not encrypted on its way to
the Pi; do not expose port 8080 to the internet. If your computer is on a different subnet from the Pi,
use the IP address (not the `.local` name) and allow port 8080 in your firewall.

Settings are kept in `~/.config/pi-view/`; `config.example.json` shows the format if you would rather
edit `config.json` by hand. Then run `systemctl --user restart pi-view`.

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

The TV goes off at 22:00 and on at 08:00 unless you change it on the web page. A reboot while the TV is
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
