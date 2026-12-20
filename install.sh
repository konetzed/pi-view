#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 Edward Konetzko (konetzed)
#
# Get a Raspberry Pi ready for pi-view and install the newest release.
#
#   bash install.sh           check, show what will change, ask, then do it
#   bash install.sh --dry-run list what is missing and the commands that would fix it; change nothing
#                             (exit 1 if something is missing)
#   bash install.sh --yes     do not ask questions (rebooting is left to you)
#
# Run it as your normal user. It asks for sudo only for the changes that need it. Running it again is safe.
set -euo pipefail

REPO=konetzed/pi-view
PACKAGES="mpv labwc wlr-randr v4l-utils"
GPU_MEM=256
REBOOT=/usr/bin/systemctl

say() { printf '%s\n' "$*"; }
ok() { printf '  ok    %s\n' "$*"; }
need() { printf '  todo  %s\n' "$*"; }
warn() { printf '  note  %s\n' "$*"; }
die() { printf 'pi-view install: %s\n' "$*" >&2; exit 1; }
would() { [ "$dry" -eq 0 ] || printf '          would run: %s\n' "$*"; }

ask() { # ask "question" default(y|n)
    local reply
    read -r -p "$1 " reply || return 1
    reply=${reply:-$2}
    [[ $reply == [Yy]* ]]
}

main() {
    local dry=0 yes=0 arg
    for arg in "$@"; do
        case $arg in
            --dry-run) dry=1 ;;
            --yes) yes=1 ;;
            *) die "unknown option $arg (use --dry-run or --yes)" ;;
        esac
    done

    local root=${PI_VIEW_ROOT:-} # only the tests set this
    local boot=$root/boot/firmware/config.txt
    local autologin=$root/etc/systemd/system/getty@tty1.service.d/autologin.conf
    local me model codename

    # ---- things this script cannot fix
    [ "$(id -u)" -ne 0 ] || die "run this as your normal user, without sudo"
    [ "$(uname -m)" = aarch64 ] || die "this needs the 64-bit Raspberry Pi OS"
    model=$(tr -d '\0' 2>/dev/null <"$root/proc/device-tree/model" || true)
    [[ $model == "Raspberry Pi"* ]] || die "this does not look like a Raspberry Pi"
    [ -f "$boot" ] || die "$boot not found: is this Raspberry Pi OS?"
    command -v sudo >/dev/null || die "sudo is not installed"
    command -v python3 >/dev/null || die "python3 is not installed"
    me=$(id -un)
    codename=$(. "$root/etc/os-release" && echo "${VERSION_CODENAME:-unknown}")

    say "pi-view: checking this Pi ($model)"
    [[ $model == "Raspberry Pi 4"* ]] || warn "pi-view has only been tested on a Raspberry Pi 4"
    [ "$codename" = trixie ] || warn "pi-view has only been tested on Raspberry Pi OS Trixie, this is $codename"

    # ---- things it can
    local missing=() groups=() p g gpu profile
    local want_login=0 want_gpu=0 want_profile=0 want_app=0 want_restart=0 changes=0

    for p in $PACKAGES; do
        dpkg-query -W -f='${Status}' "$p" 2>/dev/null | grep -q "install ok installed" || missing+=("$p")
    done
    if [ ${#missing[@]} -eq 0 ]; then ok "packages: $PACKAGES"; else need "install packages: ${missing[*]}"; would "sudo apt-get update && sudo apt-get install -y ${missing[*]}"; changes=1; fi

    if grep -qsE -- "--autologin $me( |$)" "$autologin"; then
        ok "the console logs in $me by itself"
    else
        need "log in $me on the console at boot"; want_login=1; changes=1
        would "sudo raspi-config nonint do_boot_behaviour B2"
        [ ! -e "$root/etc/systemd/system/display-manager.service" ] ||
            warn "this Pi has a desktop; it will no longer start at boot"
    fi

    gpu=$(sed -n 's/^gpu_mem=\([0-9]*\).*/\1/p' "$boot" | tail -n 1)
    if [ "${gpu:-0}" -ge $GPU_MEM ]; then
        ok "GPU memory is ${gpu} MB"
    else
        need "set GPU memory to $GPU_MEM MB in $boot"; want_gpu=1; changes=1
        would "add gpu_mem=$GPU_MEM to $boot (copy kept as $boot.before-pi-view)"
    fi

    for g in video render; do
        id -nG | grep -qw "$g" || groups+=("$g")
    done
    if [ ${#groups[@]} -eq 0 ]; then ok "$me may use the video hardware"; else need "add $me to: ${groups[*]}"; would "sudo usermod -aG $(IFS=,; echo "${groups[*]}") $me"; changes=1; fi

    # bash reads only the first of these that exists
    profile=$HOME/.profile
    [ ! -f "$HOME/.bash_login" ] || profile=$HOME/.bash_login
    [ ! -f "$HOME/.bash_profile" ] || profile=$HOME/.bash_profile
    if grep -qs "exec labwc" "$profile"; then
        ok "the compositor starts on the first console"
    else
        need "start the compositor from $profile"; want_profile=1; changes=1
        would "append to $profile: exec labwc on the first console"
    fi

    # pi-view restarts the Pi by itself if the video decoder crashes; only that one command is allowed without a password
    if sudo -n -l $REBOOT reboot >/dev/null 2>&1; then
        ok "$me may restart the Pi without a password (for crash recovery)"
    else
        need "let $me restart the Pi without a password, for crash recovery (only that command)"; want_restart=1; changes=1
        would "write $root/etc/sudoers.d/pi-view allowing: $REBOOT reboot"
    fi

    if [ -f "$HOME/pi-view/VERSION" ]; then
        ok "pi-view $(cat "$HOME/pi-view/VERSION") is installed (upgrade with: python3 -I ~/pi-view/update.py)"
    else
        need "install the newest pi-view release"; want_app=1; changes=1
        would "download update.py from github.com/$REPO and run it"
    fi

    if [ $dry -eq 1 ]; then
        [ $changes -eq 0 ] && { say "Everything is in place."; return 0; }
        say "Nothing was changed."
        return 1
    fi
    if [ $changes -eq 0 ]; then
        say "Everything is in place; nothing to do."
        return 0
    fi
    if [ $yes -eq 0 ]; then
        [ -t 0 ] || die "no terminal to ask on; run it again with --yes"
        ask "Make these changes? [Y/n]" y || die "nothing was changed"
    fi

    local reboot=0
    sudo -v || die "sudo is needed for these changes"

    if [ ${#missing[@]} -gt 0 ]; then
        say "Installing ${missing[*]} ..."
        sudo apt-get update
        sudo apt-get install -y "${missing[@]}"
    fi
    if [ $want_login -eq 1 ]; then
        sudo raspi-config nonint do_boot_behaviour B2
        reboot=1
    fi
    if [ $want_gpu -eq 1 ]; then
        [ -e "$boot.before-pi-view" ] || sudo cp "$boot" "$boot.before-pi-view"
        printf '\n[all]\ngpu_mem=%s\n' "$GPU_MEM" | sudo tee -a "$boot" >/dev/null
        reboot=1
    fi
    if [ ${#groups[@]} -gt 0 ]; then
        sudo usermod -aG "$(IFS=,; echo "${groups[*]}")" "$me"
        reboot=1
    fi
    if [ $want_profile -eq 1 ]; then
        cat >>"$profile" <<'EOF'

# pi-view: start the compositor on the first console (SSH logins are unaffected)
if [ -z "$WAYLAND_DISPLAY" ] && [ "$(tty)" = "/dev/tty1" ]; then
    exec labwc
fi
EOF
        reboot=1
    fi
    if [ $want_restart -eq 1 ]; then
        local rule
        rule=$(mktemp)
        printf '# pi-view may restart the Pi if its video decoder crashes\n%s ALL=(root) NOPASSWD: %s reboot, %s reboot --force --force\n' \
            "$me" "$REBOOT" "$REBOOT" >"$rule"
        if sudo visudo -cf "$rule" >/dev/null; then
            sudo tee "$root/etc/sudoers.d/pi-view" <"$rule" >/dev/null
            sudo chmod 0440 "$root/etc/sudoers.d/pi-view"
        else
            warn "could not check the sudo rule, so it was not installed"
        fi
        rm -f "$rule"
    fi
    if [ $want_app -eq 1 ]; then
        local tmp
        tmp=$(mktemp -d)
        curl -fsSL -o "$tmp/update.py" "https://raw.githubusercontent.com/$REPO/main/update.py" ||
            die "could not download from GitHub; check the network and run this again"
        python3 -I "$tmp/update.py"
        rm -rf "$tmp"
    fi

    say ""
    say "Done. The TV timers use this Pi's time zone: $(timedatectl show -p Timezone --value 2>/dev/null || echo unknown)"
    if [ ! -f "$HOME/.config/pi-view/streams.json" ]; then
        local ip
        ip=$(hostname -I 2>/dev/null | awk '{print $1}')
        say "Next, open http://${ip:-ADDRESS-OF-THIS-PI}:8080 and type the code shown on the TV."
    fi
    if [ $reboot -eq 1 ]; then
        if [ $yes -eq 0 ] && ask "A reboot is needed to finish. Reboot now? [y/N]" n; then
            sudo reboot
        else
            say "Reboot to finish:  sudo reboot"
        fi
    fi
}

# Everything runs from here, so a half-downloaded copy of this file does nothing.
main "$@"
