#!/bin/bash
# Installs Jellyfin for TiVo as a systemd service, on Ubuntu, Debian or
# Raspberry Pi OS.
#
#   sudo bash install.sh              install, or update after a git pull
#   sudo bash install.sh --uninstall  remove everything but the settings

set -euo pipefail

NAME=jellyfin-tivo
ROOT=/opt/$NAME
SETTINGS=/etc/$NAME
UNIT=/etc/systemd/system/$NAME.service

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)

say() { echo "==> $*"; }
die() { echo "install.sh: $*" >&2; exit 1; }

install_python() {
    # Most systems have all of these already.
    if [ ! -x /usr/bin/python3 ] || ! command -v ss >/dev/null ||
        [ ! -e /etc/ssl/certs/ca-certificates.crt ]; then
        say "Installing Python 3 and what it needs"
        apt-get update
        apt-get install -y python3 ca-certificates iproute2
    fi
    /usr/bin/python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' ||
        die "this needs Python 3.10, which comes with Ubuntu 22.04,
    Debian 13, Raspberry Pi OS (trixie), and newer versions"
}

install_app() {
    say "Installing the app in $ROOT"
    # This also clears out the Python 2.7 that earlier versions built here.
    rm -rf "$ROOT" "/var/log/$NAME-build.log"
    mkdir -p "$ROOT/app/jellyfin"
    install -m 644 "$HERE"/{start,hme,zeroconf}.py "$HERE"/LICENSE* "$ROOT/app/"
    install -m 644 "$HERE"/jellyfin/*.py "$ROOT/app/jellyfin/"
    # The app looks for its settings next to start.py.
    ln -s "$SETTINGS/jellyfin.ini" "$ROOT/app/jellyfin.ini"
}

install_settings() {
    getent passwd "$NAME" >/dev/null ||
        useradd --system --user-group --no-create-home --home-dir /nonexistent \
            --shell /usr/sbin/nologin "$NAME"
    mkdir -p "$SETTINGS"
    if [ ! -e "$SETTINGS/jellyfin.ini" ]; then
        local from=$HERE/jellyfin.ini
        [ -e "$from" ] || from=$HERE/jellyfin.ini.example
        say "Copying $(basename "$from") to $SETTINGS/jellyfin.ini"
        install -m 640 "$from" "$SETTINGS/jellyfin.ini"
    fi
    # The API key is in here. Only root and the service may read it.
    chown root:"$NAME" "$SETTINGS/jellyfin.ini"
    chmod 640 "$SETTINGS/jellyfin.ini"
}

start_service() {
    install -m 644 "$HERE/$NAME.service" "$UNIT"
    systemctl daemon-reload
    systemctl enable "$NAME"

    if grep -Eq '^key *= *your-api-key' "$SETTINGS/jellyfin.ini"; then
        say "Installed, but not started. Fill in the settings, then start it:"
        echo "    sudo nano $SETTINGS/jellyfin.ini"
        echo "    sudo systemctl restart $NAME"
        return
    fi

    systemctl stop "$NAME"
    if [ -n "$(ss -Hltn 'sport = :80')" ]; then
        ss -ltnp 'sport = :80' >&2
        die "something else is using TCP port 80. Stop it, then run:
    sudo systemctl restart $NAME"
    fi
    systemctl start "$NAME"
    for _ in $(seq 20); do
        if [ -n "$(ss -Hltn 'sport = :80')" ]; then
            say "Running. To see what it's doing: journalctl -u $NAME -f"
            return
        fi
        sleep 0.5
    done
    die "it didn't start. See: journalctl -u $NAME"
}

firewall_hint() {
    if command -v ufw >/dev/null &&
        grep -q '^Status: active' <<<"$(ufw status)"; then
        say "The firewall is on. If you haven't yet, let the TiVo in:"
        echo "    sudo ufw allow 80/tcp"
        echo "    sudo ufw allow 5353/udp"
    fi
}

uninstall() {
    systemctl disable --now "$NAME" 2>/dev/null || true
    rm -f "$UNIT"
    systemctl daemon-reload
    rm -rf "$ROOT" "/var/log/$NAME-build.log"
    if getent passwd "$NAME" >/dev/null; then
        userdel "$NAME"
    fi
    say "Removed. Your settings are still in $SETTINGS"
}

[ "$(id -u)" = 0 ] || die "run this with sudo"
[ -d /run/systemd/system ] || die "this needs systemd"

case "${1:-}" in
    --uninstall) uninstall; exit ;;
    '') ;;
    *) die "unknown option: $1" ;;
esac

# 32-bit Raspberry Pi OS calls itself raspbian. The 64-bit one says debian.
grep -Eq '^ID="?(ubuntu|debian|raspbian)"?$' /etc/os-release ||
    die "this is only for Ubuntu, Debian and Raspberry Pi OS"

export DEBIAN_FRONTEND=noninteractive
install_python
install_app
install_settings
firewall_hint
start_service
