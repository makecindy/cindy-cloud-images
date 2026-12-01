#!/bin/sh
# Configure the Ubuntu 24.04 cloud image security baseline on the running builder:
# - Disable password login for the ubuntu user without locking out SSH key auth or passwordless sudo.
# - Enable ufw with default deny incoming, allow outgoing, and allow TCP 22 for SSH.
set -eu

if [ "$(id -u)" -ne 0 ]; then
    echo 'Run common/configure-host-baseline.sh as root on the Ubuntu 24.04 image builder.' >&2
    exit 1
fi

id ubuntu >/dev/null 2>&1 || {
    echo 'Expected ubuntu user on the image builder.' >&2
    exit 1
}

# Set /etc/shadow password hash to "*" (Ubuntu cloud-init lock_passwd convention) instead of
# `passwd -l` ("!"), so password auth is impossible while OpenSSH pubkey login and NOPASSWD sudo work.
usermod -p '*' ubuntu

ufw --force reset
ufw default deny incoming
ufw default allow outgoing
ufw allow 22/tcp
ufw --force enable
systemctl enable ufw.service

# Remove timestamped backup rules created by `ufw --force reset` so the sealed image stays clean.
ufw_etc_dir="${UFW_ETC_DIR:-/etc/ufw}"
if [ -d "$ufw_etc_dir" ]; then
    find "$ufw_etc_dir" -maxdepth 1 -type f -name '*.rules.[0-9]*_[0-9]*' -delete
fi
