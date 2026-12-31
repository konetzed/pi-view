<h1><img src="web/icon.svg" alt="" width="40" height="40" align="absmiddle"> pi-view</h1>

A camera wall for Raspberry Pi, with UniFi Protect discovery: one `mpv` window per camera, placed
in a grid on the TV, restarted when a stream drops, with the TV switched off and on over HDMI-CEC.

**Status: early.** It starts at boot, is set up from a web page, and can be upgraded and rolled back.

<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/layout-dark.png">
  <img src="docs/images/layout.png" alt="The setup page: saved layouts, the six-camera layout with a camera and a Stream choice in each tile, and Fill or Fit for the 4:3 cameras" width="560">
</picture>
</p>

<p align="center"><sub>The setup page, which you open from your phone or computer. The camera names here are made up.</sub></p>

[What has been tested](#what-has-been-tested) ·
[To do](#to-do) ·
[Setup](#setup) ·
[Running it](#running-it) ·
[The `pi-view` command](#the-pi-view-command) ·
[Upgrading](#upgrading) ·
[When the video decoder crashes](#when-the-video-decoder-crashes) ·
[Debug bundles](#debug-bundles) ·
[TV on and off](#tv-on-and-off) ·
[License](#license)

## What has been tested

On a Raspberry Pi 4 Model B (8 GB), Raspberry Pi OS Lite 64-bit (Trixie), one 1080p TV, H.264 streams
from UniFi Protect:

| Test | Result |
|---|---|
| 9 Low streams | about 21 hours with no drops |
| 12 Low streams | clean for over an hour |
| 16 Low streams | fine in a short test |
| High streams | not tested; most are 2K or 4K |
| 20 Low streams | the last four never started |
| 4K streams | garbage on screen; do not use them |

A fan or heatsink is advisable. Pi 5, H.265 cameras and a second display are untested.

## To do

Help is welcome, especially if you have the hardware. See [Contributing](CONTRIBUTING.md).

Needs testing:

- [ ] Raspberry Pi 5 (it has no H.264 hardware decoder, so it may manage far fewer cameras)
- [ ] Raspberry Pi 3
- [ ] High streams on a Pi 4
- [ ] H.265 cameras
- [ ] The TV buttons on a real TV

Not built yet:

- [ ] A second display on HDMI 2
- [ ] An API for Home Assistant and other tools
- [ ] Camera sources other than UniFi Protect
- [ ] Doorbell package cameras
- [ ] HTTPS for the setup page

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
| a `sudo` rule for rebooting (`systemctl reboot`, and the same with `--force`) and nothing else | so the Pi can restart itself after a video decoder crash |
| the newest release in `~/pi-view` | the wall service, the web page and the TV timers |

Reboot when it asks. Running it again is safe, and `bash /tmp/install.sh --dry-run` only shows what it would do.

### Settings

After the reboot the TV shows an address and a six-digit code. Open the address on your phone or
computer and type the code:

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/pairing-dark.png">
  <img src="docs/images/pairing.png" alt="The pairing screen: a box for the code shown on the TV, a Pair button, and Show code on TV" width="560">
</picture>

Then, on the page:

1. **Connect your cameras:** enter your UniFi Protect address and an Integration API key (create one in
   Protect).

   <picture>
     <source media="(prefers-color-scheme: dark)" srcset="docs/images/connect-dark.png">
     <img src="docs/images/connect.png" alt="Step 1: the UniFi Protect address and API key" width="520">
   </picture>

2. **Lay out the wall:** pick 1, 4, 6, 9 or 16 cameras and choose which goes where. A camera that is not
   16:9, such as a 4:3 doorbell, gets a choice: **Fill** crops it to cover the tile, **Fit** shows the whole
   picture with bars. To keep an arrangement, type a name and click **Save as layout**; it then appears under
   **Saved layouts**, and one click brings it back (the wall restarts). A layout remembers the shape, the camera in
   each tile, and Fill or Fit. If a camera has since gone from Protect, its tile is left empty and the page says so. From a shell: `pi-view layouts` lists them and `pi-view layout NAME` switches. The picture at the top of this page shows this step.

   Each camera also has a **Stream** choice: Auto, Low, Medium or High. Auto is Medium in a large tile and Low
   in a small one. The choice belongs to the camera, so it stays when you move the camera to another tile or switch
   layouts, and a backup holds it. A camera shows only the streams Protect says it has. High is often 2K or 4K, and a
   Pi 4 can decode very few of those (see the table below), so the page warns you. From a shell: `pi-view quality`
   lists the choices and `pi-view quality "Front door" medium` sets one.
3. **TV schedule:** set when the TV goes off and on. Under it, **TV right now** has buttons to turn the TV on, turn it
   off, switch it to this Pi's input, and check what it says its power state is. They send the same HDMI-CEC
   commands as the timers, and a button that is working greys out the others. Which HDMI port the Pi is plugged
   into is set there too (HDMI 1 to 4).

   <picture>
     <source media="(prefers-color-scheme: dark)" srcset="docs/images/tv-schedule-dark.png">
     <img src="docs/images/tv-schedule.png" alt="Step 3: the TV schedule, with the option to stop the cameras while the TV is off, and buttons to control the TV now" width="520">
   </picture>

**Backup and restore** (step 5 on the page) saves the layout, saved layouts, camera positions, Fill or Fit, TV times
and other settings in one file, and puts them back on this Pi or a new one (run `install.sh` and pair a browser
first). The UniFi API key is left out unless you tick the box, because anyone who gets a file with the key in it can
read your cameras. The file holds camera names, and never paired browsers. From a shell: `pi-view backup [FILE]
[--with-key]` and `pi-view restore FILE`.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/backup-dark.png">
  <img src="docs/images/backup.png" alt="Step 5: back up this wall, and restore from a backup file" width="520">
</picture>

The same page shows how many tiles are playing, and can restart, check for updates, upgrade and roll back.
After an upgrade it lists what changed (from `CHANGELOG.md`) and asks you to reload. To pair another
browser later, use "Show code on TV".

If the Pi cannot see a screen on either HDMI port (a loose cable, or a TV with no power), the status box says
**No display detected** in red, and so does `pi-view status`. Nothing can play without a screen, so the wall stays
at 0 tiles, and an upgrade started in that state is rolled back. The message is left out while the TV is off on
purpose, because some TVs stop answering in standby. Debug bundles record it too.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/status-dark.png">
  <img src="docs/images/status.png" alt="The status box: tiles playing, temperature, drops today, version, and the update buttons" width="520">
</picture>

Over SSH you can pair without seeing the TV, and manage the paired browsers:

| To | Run |
|---|---|
| get a one-time pairing code | `pi-view code` |
| list the paired browsers | `pi-view pairings` |
| remove one, or all | `pi-view unpair ID` or `pi-view unpair all` |

The page is for your home network. It speaks plain HTTP, so the API key is not encrypted on its way to
the Pi; do not expose port 8080 to the internet. If your computer is on a different subnet from the Pi,
use the IP address (not the `.local` name) and allow port 8080 in your firewall.

UniFi Protect uses a self-signed certificate, and pi-view does not check it. It does not follow a redirect from the console, so the key goes only to the address you entered. The API key is therefore sent to
whatever answers at the address you entered, and the camera streams are not checked either. That is fine on a
network you trust; do not use pi-view across a network you do not.

Settings are kept in `~/.config/pi-view/`; `config.example.json` shows the format if you would rather
edit `config.json` by hand. Then run `systemctl --user restart pi-view`.

## Running it

| To | Run |
|---|---|
| restart the wall after changing settings | `pi-view restart` |
| stop it, or start it again | `pi-view stop`, `pi-view start` |
| see how it is doing | `pi-view status` |
| count playing tiles | `pi-view health` |
| see each tile | `pi-view stats` |
| see dropped streams (and the note when three or more cameras stall together) | `pi-view drops` |

Each tile uses the encrypted stream and zero-copy decoding. To choose a camera's stream, use **Stream** on the
page or `pi-view quality` (see [Settings](#settings)).

## The `pi-view` command

Everything above and below can be done from a shell with one command. `pi-view` on its own lists what it can do:

```bash
pi-view
```

The first upgrade to 0.3.3 puts it in `~/.local/bin`. Raspberry Pi OS adds that folder to your path when you log
in, so open a new SSH session if the shell says `command not found`. Without it, every command also runs as
`python3 -I ~/pi-view/<script>.py`, for example `python3 -I ~/pi-view/debug.py bundle`.

## Upgrading

Look for a new release without installing it:

```bash
pi-view check
```

Install the newest one:

```bash
pi-view upgrade
```

This installs the newest release and restarts the wall. If fewer tiles play than before, it puts the old
version back. To go back yourself:

```bash
pi-view rollback
```

Settings, the API key and your timer times are kept. Upgrades never change `config.txt`, `~/.profile` or
installed packages; release notes will say if one needs it.

## When the video decoder crashes

On a Pi 4 the video decoder driver has crashed in the kernel while the players were closing, which leaves the wall
black. pi-view reads the kernel log and, when it sees a decoder fault, waits 30 seconds and looks at the wall twice.
If fewer than half the tiles are playing both times, it saves a debug bundle and then restarts the Pi (the Pi's
log is lost at a restart, so the bundle comes first). It does not restart while the TV is off, if you turn it off
on the page, within half an hour of a restart, or more than three times a day. If most cameras stall at once and
the kernel shows nothing wrong, it saves a bundle and leaves the Pi alone, since that points at the network or the
cameras. The page lists what happened under **Problems and debug**, and `pi-view problems` prints the same.

When three or more cameras stall within a minute, `drops.log` gets one `GROUP` line: which tiles, how many tiles
still play, and whether the UniFi console answers the Pi. If it answers and the other tiles keep playing, the Pi's
own network is fine and the trouble is between the console and those cameras. That line is not counted as a drop.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/problems-dark.png">
  <img src="docs/images/problems.png" alt="Problems and debug: the automatic restart option, recent problems and saved bundles with their sizes and delete buttons, and Create debug bundle" width="520">
</picture>

## Debug bundles

When something misbehaves, make a bundle on the page (**Create debug bundle**) or in a shell:

```bash
pi-view debug
```

It is a zip of kernel messages, each tile's player log, the drop log, temperature, throttling and each tile's
current state. Stream addresses and keys, API keys, IP and MAC addresses and the Pi's host and user names are
replaced by labels before anything is written, and the bundle is checked again afterwards: if it would still
give one away, it is not made. Each camera appears as `cam1`, `cam2` and so on (the number of its tile), and
`cameras.txt` says which camera that is, with its picture size and Fill or Fit, so someone helping you can tell which
camera had the trouble (the stream it is set to is there too). Use `pi-view debug --no-names` (or tick "Leave camera names out") to leave the names out of
`cameras.txt` as well. Bundles are kept in `~/.local/state/pi-view/reports/`; the newest 12 stay.

The page shows each bundle's size and the total, and can delete one or all of them. Deleting an entry under
**Recent problems** deletes its bundle too. It cannot be undone, and it does not change the limits on automatic
restarts. From a shell: `pi-view bundles` lists them, `pi-view bundles delete NAME` deletes one and
`pi-view bundles delete all` deletes them all.

## TV on and off

The TV goes off at 22:00 and on at 08:00 unless you change it on the web page. A reboot while the TV is
meant to be off may wake it.

By default the cameras keep playing while the TV is off, so the Pi keeps decoding streams nobody sees. Tick
**Stop the cameras while the TV is off** on the page to close them at night and start them again when the TV
wakes (about ten seconds after). While they are stopped the page says so, and an upgrade is not judged by tiles
playing.

**TV right now** on the page, or `pi-view tv on`, `tv off`, `tv input` and `tv status` in a shell, do the same by
hand. *Turn on* wakes the TV and switches it to the Pi's input; *Turn off* puts it in standby, and stops the cameras
if the box above is ticked; *Switch to this Pi* only sends the input, for a TV that woke on the wrong one. The
input is the HDMI port you pick on the page (`cec_address` in `config.json`: `1.0.0.0` is HDMI 1, `2.0.0.0` HDMI 2,
and so on). A Pi behind an amplifier has a longer address, which only `config.json` can hold. The result of each
press is also a line in `~/.local/state/pi-view/tv.log`.

## Making a release

Change `VERSION`, commit, then push a matching tag such as `v0.2.0`. GitHub runs the tests and publishes
the release. While the project is early, new features and fixes both raise the last number (0.3.x).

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
