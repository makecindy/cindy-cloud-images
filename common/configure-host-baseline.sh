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

ufw_etc_dir="${UFW_ETC_DIR:-/etc/ufw}"

install_docker_ufw_rules() {
    rules_file="$1"
    forward_chain="$2"
    tmp_file="${rules_file}.cindy.tmp.$$"
    if [ -f "$rules_file" ]; then
        awk '
            /^# BEGIN CINDY DOCKER UFW RULES$/ { skip = 1; next }
            /^# END CINDY DOCKER UFW RULES$/ { skip = 0; next }
            !skip { print }
        ' "$rules_file" > "$tmp_file"
    else
        : > "$tmp_file"
    fi
    cat >> "$tmp_file" <<EOF
# BEGIN CINDY DOCKER UFW RULES
*filter
:${forward_chain} - [0:0]
:DOCKER-USER - [0:0]
-F DOCKER-USER
-A DOCKER-USER -m conntrack --ctstate RELATED,ESTABLISHED -j RETURN
-A DOCKER-USER -i lo -j RETURN
-A DOCKER-USER -i docker0 -j RETURN
-A DOCKER-USER -i br-+ -j RETURN
-A DOCKER-USER -j ${forward_chain}
-A DOCKER-USER -j DROP
COMMIT
# END CINDY DOCKER UFW RULES
EOF
    chmod 640 "$tmp_file"
    mv -f "$tmp_file" "$rules_file"
}

ufw --force reset
# Install persistent DOCKER-USER rules after `ufw --force reset` (which restores default after*.rules)
# and before `ufw --force enable` so container port publishing cannot bypass UFW from outside or VPC peers.
# Users who explicitly want to expose a container port can run `ufw route allow ...`.
if [ -d "$ufw_etc_dir" ]; then
    install_docker_ufw_rules "$ufw_etc_dir/after.rules" "ufw-user-forward"
    install_docker_ufw_rules "$ufw_etc_dir/after6.rules" "ufw6-user-forward"
fi
ufw default deny incoming
ufw default allow outgoing
ufw allow 22/tcp
ufw --force enable
systemctl enable ufw.service

# Remove timestamped backup rules created by `ufw --force reset` so the sealed image stays clean.
if [ -d "$ufw_etc_dir" ]; then
    find "$ufw_etc_dir" -maxdepth 1 -type f -name '*.rules.[0-9]*_[0-9]*' -delete
fi
