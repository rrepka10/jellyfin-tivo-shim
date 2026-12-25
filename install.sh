#!/bin/bash
# Installs Jellyfin for TiVo on Ubuntu as a systemd service.
#
#   sudo bash install.sh              install, or update after a git pull
#   sudo bash install.sh --uninstall  remove everything but the settings

set -euo pipefail

NAME=jellyfin-tivo
ROOT=/opt/$NAME
SETTINGS=/etc/$NAME
UNIT=/etc/systemd/system/$NAME.service
PYTHON=$ROOT/python2.7   # a link, which the service runs

PY_VERSION=2.7.18
PY_URL=https://www.python.org/ftp/python/$PY_VERSION/Python-$PY_VERSION.tar.xz
PY_SHA256=b62c0e7937551d0cc02b8fd5cb0f544f9405bafc9a54d3808ed4594812edef43

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
WORK=

say() { echo "==> $*"; }
die() { echo "install.sh: $*" >&2; exit 1; }

# A Python built without its libraries still runs, so check the ones we need.
python_ok() {
    [ -x "$PYTHON" ] &&
        "$PYTHON" -c 'import ctypes, hashlib, json, select, ssl, zlib' \
            2>/dev/null
}

# With pipefail, 'command | grep -q' can fail even on a match, because grep
# leaves before the command has finished writing. So grep the saved output.
apt_has_python() {
    grep -q 'Candidate: [0-9]' <<<"$(apt-cache policy python2.7)"
}

build_python() {
    say "Building Python $PY_VERSION, which this Ubuntu doesn't package"
    apt-get install -y build-essential ca-certificates curl libssl-dev \
        xz-utils zlib1g-dev
    WORK=$(mktemp -d)
    curl -fL --retry 3 -o "$WORK/python.tar.xz" "$PY_URL"
    echo "$PY_SHA256  $WORK/python.tar.xz" | sha256sum -c - ||
        die "the Python download is damaged"
    tar -xJf "$WORK/python.tar.xz" -C "$WORK"
    rm -rf "$ROOT/python"
    say "Compiling. This takes a few minutes. The log is /var/log/$NAME-build.log"
    (
        cd "$WORK/Python-$PY_VERSION"
        # Newer compilers default to a C standard that this code predates.
        ./configure --prefix="$ROOT/python" --with-ensurepip=no \
            CC='gcc -std=gnu11'
        make -j"$(nproc)"
        make install
    ) >"/var/log/$NAME-build.log" 2>&1 ||
        die "Python didn't build. See /var/log/$NAME-build.log"
    rm -rf "$ROOT/python/lib/python2.7/test"
    ln -sfn "$ROOT/python/bin/python2.7" "$PYTHON"
}

install_python() {
    python_ok && return
    apt-get update
    mkdir -p "$ROOT"
    if apt_has_python; then
        say "Installing Ubuntu's Python 2.7"
        apt-get install -y python2.7 ca-certificates
        ln -sfn /usr/bin/python2.7 "$PYTHON"
    else
        build_python
    fi
    python_ok || die "Python 2.7 is missing modules the app needs"
}

install_app() {
    say "Installing the app in $ROOT"
    rm -rf "$ROOT/app"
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
    rm -f "$UNIT" "/var/log/$NAME-build.log"
    systemctl daemon-reload
    rm -rf "$ROOT"
    if getent passwd "$NAME" >/dev/null; then
        userdel "$NAME"
    fi
    say "Removed. Your settings are still in $SETTINGS"
}

trap '[ -z "$WORK" ] || rm -rf "$WORK"' EXIT

[ "$(id -u)" = 0 ] || die "run this with sudo"
[ -d /run/systemd/system ] || die "this needs systemd"

case "${1:-}" in
    --uninstall) uninstall; exit ;;
    '') ;;
    *) die "unknown option: $1" ;;
esac

grep -Eq '^ID=ubuntu$' /etc/os-release || die "this is only for Ubuntu"

export DEBIAN_FRONTEND=noninteractive
install_python
install_app
install_settings
firewall_hint
start_service
