# pi-view

A camera wall for Raspberry Pi, with UniFi Protect discovery: one `mpv` window per camera, placed
in a grid on the TV, restarted when a stream drops, with the TV switched off and on over HDMI-CEC.

**Status: early.** These are working scripts, not yet an app. There is no web setup page, installer
or start at boot.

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
sudo apt install -y git mpv labwc wlr-randr v4l-utils
```

```bash
git clone https://github.com/konetzed/pi-view ~/pi-view
```

Log in automatically on the console:

```bash
sudo raspi-config nonint do_boot_behaviour B2
```

In `/boot/firmware/config.txt`, add `gpu_mem=256` under the last `[all]` line. Without it, extra
tiles stay black.

Start the compositor on the first console by adding this to `~/.profile`:

```sh
if [ -z "$WAYLAND_DISPLAY" ] && [ "$(tty)" = "/dev/tty1" ]; then
    exec labwc
fi
```

Then reboot.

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

Discovery only reads from Protect, and it finds streams that are already enabled there.

### Start the wall

Over SSH, after each boot:

```bash
LABWC_PID=$(pgrep -x labwc) python3 -I ~/pi-view/tiles.py config && LABWC_PID=$(pgrep -x labwc) labwc --reconfigure
```

```bash
python3 -I ~/pi-view/tiles.py start low v4l2m2m-copy
```

```bash
setsid nohup python3 -I ~/pi-view/tiles.py watch low v4l2m2m-copy >/dev/null 2>&1 </dev/null &
```

Each tile uses the encrypted stream and zero-copy decoding, which replaces the `v4l2m2m-copy`
argument. To give a tile the Medium stream, put `{"6": "rtsps+zc+med"}` in
`~/.local/state/pi-view/variants.json`.

`tiles.py stats` shows what each tile is doing and `tiles.py stop` stops the wall. Dropped streams
are listed in `~/.local/state/pi-view/drops.log`.

### TV on and off

Edit the times in the `.timer` files (the defaults are off at 22:00 and on at 08:00), then:

```bash
mkdir -p ~/.config/systemd/user && cp ~/pi-view/systemd/* ~/.config/systemd/user/
```

```bash
systemctl --user daemon-reload && systemctl --user enable --now pi-view-tv-off.timer pi-view-tv-on.timer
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
