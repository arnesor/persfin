#!/usr/bin/env bash
# Install persfin for unattended syncs. Run with sudo from a clone on the Pi.
set -euo pipefail

if [[ $EUID -ne 0 || -z ${SUDO_USER:-} ]]; then
    echo "Run this with sudo from your normal user." >&2
    exit 1
fi
if [[ $(dpkg --print-architecture) != arm64 && $(dpkg --print-architecture) != amd64 ]]; then
    echo "persfin needs a 64-bit system." >&2
    exit 1
fi

source_dir=$(cd "$(dirname "$0")/.." && pwd)
branch=$(sudo -u "$SUDO_USER" git -C "$source_dir" branch --show-current)
url=$(sudo -u "$SUDO_USER" git -C "$source_dir" remote get-url origin)
keys=$(getent passwd "$SUDO_USER" | cut -d: -f6)/.ssh/authorized_keys

id persfin &>/dev/null || adduser --disabled-password --gecos "" persfin
install -d -m 700 -o persfin -g persfin /home/persfin/.persfin /home/persfin/.ssh
if [[ -f $keys && ! -f /home/persfin/.ssh/authorized_keys ]]; then
    install -m 600 -o persfin -g persfin "$keys" /home/persfin/.ssh/authorized_keys
fi

sudo -iu persfin bash -s -- "$url" "$branch" <<'SETUP'
set -euo pipefail
command -v ~/.local/bin/uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | sh
[[ -d ~/persfin ]] || git clone --branch "$2" "$1" ~/persfin
cd ~/persfin
~/.local/bin/uv sync --locked --no-dev
SETUP

install -m 644 "$source_dir"/deploy/persfin-sync.{service,timer} /etc/systemd/system/
systemctl daemon-reload
echo "Installed. The timer is not started yet; continue with step 2 in the README."
