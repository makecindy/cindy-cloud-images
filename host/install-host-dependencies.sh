#!/bin/sh
# Run as root on the clean Ubuntu 24.04 builder before taking the disk offline.
set -eu

if [ "$(id -u)" -ne 0 ]; then
    echo 'Run the Host dependency installer as root on the image builder.' >&2
    exit 1
fi
. /etc/os-release
if [ "$ID" != ubuntu ] || [ "$VERSION_ID" != 24.04 ]; then
    echo 'This Host dependency list is for Ubuntu 24.04.' >&2
    exit 1
fi

apt-get update
apt-get install -y --no-install-recommends \
    apparmor dbus-user-session gnome-keyring libsecret-tools openssl python3 ufw util-linux \
    libasound2t64 libatk-bridge2.0-0t64 libatk1.0-0t64 libatspi2.0-0t64 \
    libcairo2 libcups2t64 libdbus-1-3 libexpat1 libgbm1 libglib2.0-0t64 \
    libnspr4 libnss3 libpango-1.0-0 libx11-6 libxcb1 libxcomposite1 \
    libxdamage1 libxext6 libxfixes3 libxkbcommon0 libxrandr2
host_dir=$(dirname -- "$0")
bash "$host_dir/../common/install-dev-tools.sh"
sh "$host_dir/../common/configure-host-baseline.sh"
