# pi-view

A live camera wall on a TV from a Raspberry Pi: one `mpv` window per camera under `labwc`, set up from a web
page on port 8080, with UniFi Protect discovery. The repository is public. `README.md` says what it does for
users and what has been tested on real hardware.

## Layout

| File | What it is |
|---|---|
| `tiles.py` | the wall service: places, starts and watches one player per camera; restarts stalled ones |
| `web.py`, `web/index.html` | the setup and status page: pairing, setup, saved layouts, backup, TV, upgrade |
| `discover.py` | asks UniFi Protect for cameras and stream addresses (GET only) |
| `tv.py` | TV power and input over HDMI-CEC |
| `debug.py` | debug bundles, problem records, the decoder-crash restart rule |
| `update.py` | installs, upgrades and rolls back from GitHub releases |
| `pi-view` | the shell command that fronts all of the above |
| `install.sh` | first-time setup of a Pi |
| `systemd/` | user units; `update.py` installs every file in it |

On a Pi, `~/pi-view` is a link to a release in `~/.local/share/pi-view/releases/`. Settings are in
`~/.config/pi-view/` and logs and state in `~/.local/state/pi-view/`. Neither is part of the repository.

## Rules

- **Python standard library only.** No pip packages. An upgrade never installs system packages, so a new one
  means changing `install.sh` and saying so in the release notes.
- **Secrets stay on the Pi.** The API key and stream addresses never reach a browser, the terminal or a debug
  bundle. A stream address alone lets anyone on the network watch that camera. The player logs on a Pi do hold
  stream addresses, so mask them before you print or copy any of one.
- **Scripts run isolated** (`python3 -I`), so they cannot import each other the normal way. Use `sibling()` in
  `web.py` or `debug()` in `tiles.py`. Do not add folders to the import path.
- **The page builds its content with `textContent`**, never `innerHTML`: camera and layout names are not trusted.
- **Upgrades can be rolled back**, so an older version must be able to read the same settings. Make new settings
  optional. An upgrade that gets fewer tiles playing puts the old version back.
- **A new setting** in `config.json` also goes in `BACKUP_KEYS` and its check in `web.py`, and, if it helps find
  faults, in `sanitized_config()` in `debug.py` with camera names replaced by labels.
- **Layout shapes are written three times:** `LAYOUTS` in `tiles.py`, `LAYOUT_TILES` in `web.py` and `LAYOUTS`
  in `web/index.html`. Change them together.
- **Never make the Pi restart in a loop.** `debug.py` limits automatic restarts; keep those limits.

## Checks

```bash
python3 -m unittest discover -s tests                     # everything, about 10 minutes
python3 -m unittest discover -s tests -p test_web.py      # one file
ruff check --select F,E9 .                                # if ruff is installed
bash -n install.sh
```

Tests run the real scripts against a temporary home folder, with stand-ins for `mpv`, `systemctl`, the TV and
UniFi Protect, so they need no Pi. They need Linux, and `openssl` for one of them. Timing and file locations
can be changed for tests with the `PI_VIEW_*` environment variables.

The stand-ins cannot show how a real Pi, decoder or TV behaves. Say plainly which parts of a change were only
tried against them.

Do not run `web.py` or `tiles.py` against your own home folder to try something: they call `systemctl`, and
some buttons on the page restart things.

## Changes

- Keep private details out of code, docs, tests and commit messages: no real addresses, host names, camera
  names or keys. Use `192.0.2.x` for example addresses and made-up camera names.
- A change users will notice gets a line under its version in `CHANGELOG.md`. The page shows these lines after
  an upgrade, so keep them short and in plain words. A test checks that `VERSION` has an entry.
- The maintainer picks version numbers and makes releases. While the project is early, features also ship as
  0.3.x. Do not bump `VERSION`, tag or release unless the maintainer asks.
- For a new or rearranged part of the page, show a mockup and get agreement before building it.
- README pictures live in `docs/images/`, each under 200 KB with a `-dark` twin, with made-up camera names.
- New source files start with the SPDX line the others have (AGPL-3.0-only).
