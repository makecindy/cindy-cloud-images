#!/usr/bin/env bash
# Run as root on a fresh Ubuntu machine. The no-argument path installs and starts the desktop.
# One image serves both regions: the official cn and global releases are installed side by side in the
# desktop user's home, and activation keeps the one the deployment provisioned in /etc/cindy-cloud/region.
set -euo pipefail
desktop_dir="$(dirname -- "${BASH_SOURCE[0]}")"
usage() {
  echo 'Usage: install-desktop.sh [--prepare-image CN_SHA256 GLOBAL_SHA256 [CN_DEB GLOBAL_DEB]]' >&2
  echo '       install-desktop.sh --prepare-dev-image DEV_SHA256 DEV_DEB' >&2
  exit 2
}
sha256='^[a-f0-9]{64}$'
prepare_only=false
dev=false
declare -A expected=() local_deb=()
case ${1:-} in
  '') [[ $# -eq 0 ]] || usage ;;
  --prepare-image)
    [[ ($# -eq 3 || $# -eq 5) && $2 =~ $sha256 && $3 =~ $sha256 ]] || usage
    prepare_only=true
    expected=([cn]=$2 [global]=$3)
    if [[ $# -eq 5 ]]; then local_deb=([cn]=$4 [global]=$5); fi
    ;;
  --prepare-dev-image)
    [[ $# -eq 3 && $2 =~ $sha256 ]] || usage
    prepare_only=true
    dev=true
    ;;
  *) usage ;;
esac
. /etc/os-release
[[ $ID = ubuntu && $VERSION_ID = 24.04 ]]
case $(dpkg --print-architecture) in
  amd64) arch=x64 ;;
  arm64) arch=arm64 ;;
  *) echo 'Unsupported package architecture' >&2; exit 1 ;;
esac
if $prepare_only; then
  install -d -m 755 /etc/ssh/sshd_config.d
  # Only the owner's device keys. No user CA either: a cloud's browser SSH (Lightsail adds one to
  # sshd_config at launch) would otherwise sign its own way in. This file is read first, so it wins.
  cat >/etc/ssh/sshd_config.d/00-cindy-cloud-owner.conf <<'SSH'
AuthorizedKeysFile .ssh/cindy-owner-authorized-keys
AuthorizedKeysCommand none
TrustedUserCAKeys none
PermitRootLogin no
PasswordAuthentication no
KbdInteractiveAuthentication no
ExposeAuthInfo yes
SSH
  # Cindy keeps the owner's device keys in that file; recheck them at boot before sshd lets anyone in.
  python3 "$desktop_dir/../common/ssh_access_gate.py" /
  # CPU, memory and disk reports that go on when Cindy is down or the disk is full; idle until provisioned.
  python3 "$desktop_dir/../common/cloud_metrics.py" /
fi
id ubuntu >/dev/null
exec 9>/run/lock/cindy-cloud-desktop-install
flock 9
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y --no-install-recommends \
  xfce4 xfce4-terminal greybird-gtk-theme papirus-icon-theme \
  mousepad evince file-roller xdg-utils \
  dbus-x11 dbus-user-session libglib2.0-bin xauth xvfb x11-utils xclip xdotool \
  openssl gnome-keyring libsecret-tools procps at-spi2-core libxtst6 \
  curl jq ca-certificates gpg gpg-agent libgl1-mesa-dri \
  libarchive-tools desktop-file-utils apparmor \
  fonts-noto-cjk fonts-noto-color-emoji locales tzdata firefox \
  language-pack-en language-pack-gnome-en \
  language-pack-zh-hans language-pack-gnome-zh-hans \
  language-pack-zh-hant language-pack-gnome-zh-hant \
  language-pack-ja language-pack-gnome-ja \
  language-pack-ko language-pack-gnome-ko \
  language-pack-de language-pack-gnome-de \
  language-pack-fr language-pack-gnome-fr \
  language-pack-es language-pack-gnome-es \
  language-pack-pt language-pack-gnome-pt \
  git rsync ripgrep unzip zip ufw
locale-gen en_US.UTF-8 zh_CN.UTF-8 zh_TW.UTF-8 ja_JP.UTF-8 ko_KR.UTF-8 \
  de_DE.UTF-8 fr_FR.UTF-8 es_ES.UTF-8 pt_BR.UTF-8 pt_PT.UTF-8
if $prepare_only; then
  sh "$desktop_dir/../common/configure-host-baseline.sh"
fi
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
chmod 755 "$work"
chrome_home="$work/google-gnupg"
install -d -m 700 "$chrome_home"
curl --fail --silent --show-error --retry 3 \
  https://dl.google.com/linux/linux_signing_key.pub -o "$work/google.asc"
gpg --batch --homedir "$chrome_home" --import "$work/google.asc"
# Export only Google's active primary key and its signing subkeys.
google_key=EB4C1BFD4F042F6DDDCCEC917721F63BD38B4796
gpg --batch --homedir "$chrome_home" --export "$google_key" > "$work/google-chrome.gpg"
test -s "$work/google-chrome.gpg"
install -d -m 755 /etc/apt/keyrings
install -m 644 "$work/google-chrome.gpg" /etc/apt/keyrings/cindy-google-chrome.gpg
cat >/etc/apt/sources.list.d/google-chrome.sources <<CHROME
Types: deb
URIs: https://dl.google.com/linux/chrome/deb/
Suites: stable
Components: main
Architectures: $(dpkg --print-architecture)
Signed-By: /etc/apt/keyrings/cindy-google-chrome.gpg
CHROME
# The vendor's install hook otherwise adds its own APT source and key.
cat >/etc/default/google-chrome <<'CHROME'
repo_add_once="false"
repo_reenable_on_distupgrade="false"
CHROME
apt-get update -qq
apt-get install -y --no-install-recommends google-chrome-stable
dpkg-query -W -f='${Version}\n' google-chrome-stable > "$work/chrome.version"
home=~ubuntu
install -d -m 755 /usr/local/lib/cindy-cloud-desktop /usr/local/lib/cindy-cloud
# Both first-boot scripts read the provisioned region through this reader.
install -m 755 "$desktop_dir/../common/region.sh" /usr/local/lib/cindy-cloud/region
if $dev; then
  # Development builds keep the single system package: the user installer accepts release builds only.
  # Such an image ignores the region file and installs no update at first boot.
  hash=$2
  install -m 644 -- "$3" "$work/cindy.deb"
  echo "$hash  $work/cindy.deb" | sha256sum --check --status
  [[ $(dpkg-deb --field "$work/cindy.deb" Package) == cindydev ]] ||
    { echo 'Unexpected Cindy development package' >&2; exit 1; }
  apt-get install -y pkexec "$work/cindy.deb"
  # Cindy's updater replaces its system package through pkexec. The desktop user already has
  # passwordless sudo on this machine, so let its pkexec requests through without an
  # authentication agent; otherwise unattended updates stop at a password prompt nobody sees.
  cat >"$work/cindy-update.rules" <<'POLKIT'
// Cindy cloud desktop: the desktop user already has passwordless sudo.
// Lets Cindy's updater run pkexec unattended so idle auto-install works.
polkit.addRule(function(action, subject) {
  if (action.id == "org.freedesktop.policykit.exec" && subject.user == "ubuntu") {
    return polkit.Result.YES;
  }
});
POLKIT
  mkdir -p /etc/polkit-1/rules.d
  install -o root -g root -m 644 "$work/cindy-update.rules" /etc/polkit-1/rules.d/49-cindy-cloud-desktop-update.rules
  bash "$desktop_dir/install-appearance.sh" /usr/share/applications/cindydev.desktop
  install -d -o ubuntu -g ubuntu -m 700 ~ubuntu/.config ~ubuntu/.config/autostart
  install -o ubuntu -g ubuntu -m 644 /usr/share/applications/cindydev.desktop ~ubuntu/.config/autostart/cindy.desktop
  echo cindydev >/usr/local/lib/cindy-cloud-desktop/system-package
  printf '%s\n' "$hash" >"$work/installer.sha256"
else
  # Cindy's own per-user layout, which updates itself without pkexec. Nothing from a package runs as root.
  as_ubuntu=(runuser -u ubuntu -- env -i "HOME=$home" USER=ubuntu LOGNAME=ubuntu PATH=/usr/sbin:/usr/bin:/sbin:/bin)
  : >"$work/installer.sha256"
  for region in cn global; do
    deb="$work/cindy-$region.deb"
    if [[ -n ${local_deb[$region]:-} ]]; then
      hash=${expected[$region]}
      install -m 644 -- "${local_deb[$region]}" "$deb"
    else
      case $region in
        cn) cdn=https://hotfix.cindy.com.cn/cindy ;;
        global) cdn=https://hotfix.cindy.app/cindy ;;
      esac
      curl --fail --silent --show-error --retry 3 "$cdn/manifest-linux-$arch.json" -o "$work/manifest"
      file=$(jq -er --arg arch "$arch" '.app.installer.file | select(test("^app/linux-" + $arch + "/[a-zA-Z0-9._-]+[.]deb$"))' "$work/manifest")
      hash=$(jq -er '.app.installer.sha256 | select(test("^[a-f0-9]{64}$"))' "$work/manifest")
      if [[ $prepare_only = true && $hash != "${expected[$region]}" ]]; then
        echo "The $region release digest differs from the image build input" >&2
        exit 1
      fi
      curl --fail --silent --show-error --retry 3 "$cdn/$file" -o "$deb"
    fi
    echo "$hash  $deb" | sha256sum --check --status
    [[ $(dpkg-deb --field "$deb" Package) == cindy ]] || { echo "Unexpected $region Cindy package" >&2; exit 1; }
    # Check the verified package's identity before running its installer.
    payload="$work/payload-$region"
    install -d -m 755 "$payload"
    dpkg-deb --fsys-tarfile "$deb" | tar -xf - -C "$payload" --no-same-owner \
      ./usr/lib/cindy/resources/linux-build-info ./usr/lib/cindy/resources/linux/install-user.sh
    chmod -R go+rX "$payload"
    mapfile -t build <"$payload/usr/lib/cindy/resources/linux-build-info"
    if [[ ${build[0]:-} != cindy-linux-v1 || ${build[3]:-} != "$region" ]]; then
      echo "The $region package is not a $region release" >&2
      exit 1
    fi
    # Cindy lives in the user's home; the libraries its package declares come from the system.
    depends=$(dpkg-deb --field "$deb" Depends)
    [[ -z $depends ]] || apt-get satisfy -y --no-install-recommends "$depends"
    prefix="$home/.local/opt/cindy-$region"
    chmod 644 "$deb"
    (cd "$home" && "${as_ubuntu[@]}" bash "$payload/usr/lib/cindy/resources/linux/install-user.sh" --install "$deb" "$hash" "$prefix")
    mapfile -t build <"$prefix/current/resources/linux-build-info"
    if [[ $(<"$prefix/.cindy-user-install") != "cindy-user-install-v1:$region" || ${build[3]:-} != "$region" ]]; then
      echo "The $region installation holds another region's release" >&2
      exit 1
    fi
    printf '%s %s\n' "$region" "$hash" >>"$work/installer.sha256"
  done
  # Ubuntu only lets applications with an AppArmor profile create user namespaces. A user installation
  # has no setuid sandbox helper, so Cindy's Electron sandbox needs this; the profile grants nothing else.
  cat >/etc/apparmor.d/cindy-cloud-desktop <<APPARMOR
abi <abi/4.0>,
include <tunables/global>

profile cindy-cloud-desktop $home/.local/opt/cindy-{cn,global}/releases/*/Cindy flags=(unconfined) {
  userns,

  include if exists <local/cindy-cloud-desktop>
}
APPARMOR
  if [[ -d /sys/kernel/security/apparmor ]]; then
    apparmor_parser --replace /etc/apparmor.d/cindy-cloud-desktop
  fi
  # Both releases stay until Cindy has signed in on the machine; then the unused region's is removed.
  python3 "$desktop_dir/../common/unselected_release.py" / ubuntu "$home/.local/opt/cindy-cn" "$home/.local/opt/cindy-global"
  systemctl daemon-reload
  if ! $prepare_only; then
    systemctl start --no-block cindy-cloud-remove-unselected.timer
  fi
  # Activation installs the panel launcher of the provisioned region's Cindy.
  bash "$desktop_dir/install-appearance.sh"
  rm -f /usr/local/lib/cindy-cloud-desktop/system-package
fi
install -m 644 "$work/chrome.version" /usr/local/lib/cindy-cloud-desktop/chrome.version
install -d -m 755 /etc/xdg/xfce4
cat >/etc/xdg/xfce-mimeapps.list <<'MIME'
[Default Applications]
x-scheme-handler/http=google-chrome.desktop;
x-scheme-handler/https=google-chrome.desktop;
text/html=google-chrome.desktop;
MIME
cat >/etc/xdg/xfce4/helpers.rc <<'XFCE'
WebBrowser=google-chrome
XFCE
cat >/usr/local/lib/cindy-cloud-desktop/session <<'SESSION'
#!/bin/bash
set -euo pipefail
umask 077
export XDG_SESSION_TYPE=x11 XDG_CURRENT_DESKTOP=XFCE DESKTOP_SESSION=xfce
# Enable GTK's AT-SPI bridge inside this authenticated desktop session.
export GTK_A11Y=atspi
unset NO_AT_BRIDGE
# D-Bus-activated desktop apps need the display, Xauthority, locale and timezone.
dbus-update-activation-environment --systemd DISPLAY XAUTHORITY \
  XDG_SESSION_TYPE XDG_CURRENT_DESKTOP DESKTOP_SESSION GTK_A11Y LANG LANGUAGE TZ
state="$HOME/.local/state/cindy-cloud-desktop"
mkdir -p "$state"
# An existing keyring and its unlock file travel together on a home restore.
# Never generate a replacement for a missing or damaged half of that pair.
secret="$state/keyring-secret"
if [[ ! -e $secret && ! -L $secret && ! -e $HOME/.local/share/keyrings/login.keyring ]]; then
  tmp=$(mktemp "$state/.secret.XXXXXXXX")
  trap 'rm -f -- "$tmp"' EXIT
  openssl rand -hex 32 | tr -d '\n' > "$tmp"
  ln -T "$tmp" "$secret"
  rm -f -- "$tmp"
  trap - EXIT
fi
if [[ ! -f $secret || -L $secret || ! -s $secret || ! -r $secret ]]; then
  echo 'cindy-cloud-desktop: keyring unlock file unavailable' >&2
  exit 78
fi

unlock_keyring() {
  local settings line locked
  # Check the command itself. An empty result used to make eval succeed on failure.
  settings=$(timeout -k 2s 10s gnome-keyring-daemon --unlock --components=secrets 2>/dev/null < "$secret") || {
    case $? in
      124|137) keyring_error=unlock-timeout ;;
      *) keyring_error=unlock-failed ;;
    esac
    return 1
  }
  while IFS= read -r line; do
    case $line in
      GNOME_KEYRING_CONTROL=*) export GNOME_KEYRING_CONTROL="${line#*=}" ;;
    esac
  done <<< "$settings"

  # The daemon may already be running but still locked. Only query the collection
  # status: a request for an item can put up a prompt that nobody can dismiss.
  # Only log fixed categories. Neither program's output belongs in the journal.
  if locked=$(timeout -k 2s 5s gdbus call --session --dest org.freedesktop.secrets \
    --object-path /org/freedesktop/secrets/aliases/default \
    --method org.freedesktop.DBus.Properties.Get org.freedesktop.Secret.Collection Locked 2>&1); then
    case $locked in
      '(<false>,)') return 0 ;;
      '(<true>,)') keyring_error=collection-locked ;;
      *) keyring_error=unexpected-lock-state ;;
    esac
  else
    case "$?:$locked" in
      124:*|137:*) keyring_error=status-timeout ;;
      *org.freedesktop.DBus.Error.UnknownObject*|*org.freedesktop.DBus.Error.UnknownMethod*|*org.freedesktop.Secret.Error.NoSuchObject*)
        keyring_error=default-collection-unavailable ;;
      *org.freedesktop.DBus.Error.ServiceUnknown*|*org.freedesktop.DBus.Error.NameHasNoOwner*)
        keyring_error=secret-service-unavailable ;;
      *) keyring_error=session-bus-query-failed ;;
    esac
  fi
  return 1
}

# --unlock never reuses a running daemon. It starts another one, while the first keeps the bus
# name and answers every check, still locked. So a retry needs all of this user's daemons gone.
stop_keyring() {
  local signal
  # The units go first: their socket or Restart= could bring a daemon back.
  timeout -k 2s 10s systemctl --user stop gnome-keyring-daemon.socket gnome-keyring-daemon.service >/dev/null 2>&1 || :
  for signal in TERM KILL; do
    # The kernel keeps only the first 15 characters of a process name.
    pkill "-$signal" -u "$UID" -x gnome-keyring-d 2>/dev/null || :
    for _ in {1..25}; do
      # Only status 1 means that there is none left.
      pgrep -u "$UID" -x gnome-keyring-d >/dev/null 2>&1 || (( $? > 1 )) || return 0
      sleep 0.2
    done
  done
  keyring_error=old-daemon-running
  return 1
}

# The session starts Cindy once. Cindy's release brings a user service that starts it again whenever it
# stops, and goes back to the previous release when a new one never starts. Cindy sets it up itself;
# doing it here as well covers a release that fails on its very first start. Older releases have none.
start_keepalive() {
  local region prefix keepalive
  [[ ! -e /usr/local/lib/cindy-cloud-desktop/system-package ]] || return 0
  region=$(/usr/local/lib/cindy-cloud/region 2>/dev/null) || return 0
  prefix="$HOME/.local/opt/cindy-$region"
  keepalive="$prefix/current/resources/linux/cloud-keepalive.sh"
  [[ -f $keepalive ]] || return 0
  timeout -k 2s 30s bash "$keepalive" --install "$prefix" >/dev/null 2>&1 ||
    echo 'cindy-cloud-desktop: the Cindy keepalive service is not set up' >&2
}

for delay in 0 2 4 8; do
  if (( delay )); then sleep "$delay"; fi
  if { (( ! delay )) || stop_keyring; } && unlock_keyring; then
    start_keepalive
    exec startxfce4
  fi
  printf 'cindy-cloud-desktop: keyring check failed (%s)\n' "$keyring_error" >&2
done
echo 'cindy-cloud-desktop: keyring not ready after four attempts' >&2
exit 78
SESSION
chmod 755 /usr/local/lib/cindy-cloud-desktop/session
cat >/usr/local/lib/cindy-cloud-desktop/update <<'UPDATE'
#!/usr/bin/env bash
# First boot, once activation has selected the provisioned region's Cindy: install the newest official
# release of that region before the desktop session starts Cindy, so a new machine neither opens an old
# release nor restarts into an update soon after. Any failure keeps the release baked into the image;
# Cindy's own updater installs later releases.
set -uo pipefail
state=/var/lib/cindy-cloud-desktop
home=~ubuntu
log() { printf 'cindy-cloud-desktop-update: %s\n' "$*"; }
# The desktop starts Cindy after 20 minutes at most. Switching releases must never be cut short,
# so it only begins within the first 10 minutes; the unit's own time limit is only a backstop.
install_by=$(( $(date +%s) + 600 ))
install -d -m 755 "$state"
work=$(mktemp -d)
# The desktop session waits for this marker, so write it however the attempt ends.
trap 'rm -rf "$work"; touch "$state/update.done"' EXIT
trap 'exit 1' TERM INT
region=$(/usr/local/lib/cindy-cloud/region) || { log 'Invalid provisioned region; nothing to update'; exit 0; }
# China and international builds use separate releases.
case $region in
  cn) cdn=https://hotfix.cindy.com.cn/cindy ;;
  global) cdn=https://hotfix.cindy.app/cindy ;;
esac
prefix="$home/.local/opt/cindy-$region"
build_info="$prefix/current/resources/linux-build-info"
if [[ $(cat -- "$prefix/.cindy-user-install" 2>/dev/null) != "cindy-user-install-v1:$region" || ! -f $build_info ]]; then
  log "Cindy for region $region is not installed"
  exit 0
fi
mapfile -t build < "$build_info"
[[ ${build[3]:-} == "$region" ]] || { log 'Installed Cindy belongs to another region'; exit 0; }
installed=${build[1]:-}
debian_arch=$(dpkg --print-architecture)
case $debian_arch in amd64) arch=x64 ;; arm64) arch=arm64 ;; *) exit 0 ;; esac
fetch() {
  curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
    --retry 3 --connect-timeout 15 "$@"
}
fetch --max-time 60 "$cdn/manifest-linux-$arch.json" -o "$work/manifest" || { log 'Release manifest unavailable'; exit 0; }
version=$(jq -er '.app.version | select(test("^[0-9]+[.][0-9]+[.][0-9]+$"))' "$work/manifest") &&
  file=$(jq -er --arg arch "$arch" '.app.installer.file | select(test("^app/linux-" + $arch + "/[a-zA-Z0-9._-]+[.]deb$"))' "$work/manifest") &&
  hash=$(jq -er '.app.installer.sha256 | select(test("^[a-f0-9]{64}$"))' "$work/manifest") ||
  { log 'Unrecognized release manifest'; exit 0; }
if ! dpkg --compare-versions "$version" gt "$installed"; then
  log "Cindy $installed is current"
  exit 0
fi
# Abandon a stalled or late download instead of holding the desktop back.
budget=$(( install_by - $(date +%s) ))
(( budget >= 60 )) || { log 'No time left to download; keeping the baked release'; exit 0; }
fetch --retry 0 --max-time "$budget" --speed-limit 51200 --speed-time 60 "$cdn/$file" -o "$work/cindy.deb" ||
  { log 'Download failed'; exit 0; }
actual=$(sha256sum "$work/cindy.deb" | cut -d ' ' -f 1)
[[ $actual == "$hash" ]] || { log 'Digest mismatch'; exit 0; }
field() { dpkg-deb --field "$work/cindy.deb" "$1"; }
if [[ $(field Package) != cindy || $(field Architecture) != "$debian_arch" || $(field Version) != "$version" ]]; then
  log 'Package does not match the release manifest'
  exit 0
fi
# The image only has the libraries the baked releases declare; a newer release may need more. The
# simulation needs no lock, so APT is locked (waiting out unattended upgrades) only to install some.
depends=$(field Depends)
if [[ -n $depends ]]; then
  if ! plan=$(apt-get -s satisfy --no-install-recommends "$depends") ||
    { grep -q '^Inst ' <<<"$plan" &&
      ! apt-get -o DPkg::Lock::Timeout=120 satisfy -y --no-install-recommends "$depends"; }; then
    log 'The libraries this release needs are unavailable; keeping the baked release'
    exit 0
  fi
fi
if (( $(date +%s) > install_by )); then
  log 'Too late to install before the desktop starts; keeping the baked release'
  exit 0
fi
# The installation's own installer checks the package again, including its region, and switches
# releases with one rename. A failure leaves the current release in place.
chmod 755 "$work" && chmod 644 "$work/cindy.deb"
if ! runuser -u ubuntu -- env -i "HOME=$home" USER=ubuntu LOGNAME=ubuntu PATH=/usr/sbin:/usr/bin:/sbin:/bin \
  bash "$prefix/current/resources/linux/install-user.sh" --install "$work/cindy.deb" "$hash" "$prefix"; then
  log "Install failed; keeping Cindy $installed"
  exit 0
fi
log "Installed Cindy $version, replacing $installed"
UPDATE
chmod 755 /usr/local/lib/cindy-cloud-desktop/update
cat >/etc/systemd/system/cindy-cloud-desktop-update.service <<'UNIT'
[Unit]
Description=Install the newest Cindy before the first desktop session
Wants=network-online.target
After=network-online.target
# Activation selects the provisioned region, then starts this unit; a reboot before it finishes resumes it.
ConditionPathExists=/var/lib/cindy-cloud-desktop/region.selected
ConditionPathExists=!/var/lib/cindy-cloud-desktop/update.done
[Service]
Type=oneshot
ExecStart=/usr/local/lib/cindy-cloud-desktop/update
TimeoutStartSec=30min
[Install]
WantedBy=multi-user.target
UNIT
systemctl enable cindy-cloud-desktop-update.service
cat >/usr/local/lib/cindy-cloud-desktop/start <<'START'
#!/usr/bin/env bash
set -euo pipefail
# On the first boot, start Cindy only after the newest release is installed (at most 20 minutes).
if [[ -f /etc/systemd/system/cindy-cloud-desktop-update.service ]]; then
  for _ in $(seq 600); do
    [[ -e /var/lib/cindy-cloud-desktop/update.done ]] && break
    sleep 2
  done
fi
# Snap applications ask the user's systemd manager to create a scope on this bus.
export DBUS_SESSION_BUS_ADDRESS="unix:path=${XDG_RUNTIME_DIR:?}/bus"
exec /usr/bin/xvfb-run --auto-servernum --server-args="-screen 0 ${CINDY_DISPLAY:-1600x1000}x24 -nolisten tcp" /usr/local/lib/cindy-cloud-desktop/session
START
chmod 755 /usr/local/lib/cindy-cloud-desktop/start
install -d -m 755 /etc/systemd/user
cat >/etc/systemd/user/cindy-cloud-desktop.service <<'UNIT'
[Unit]
Description=Cindy cloud desktop
ConditionUser=ubuntu
[Service]
EnvironmentFile=-/etc/cindy-cloud-desktop/defaults
ExecStart=/usr/local/lib/cindy-cloud-desktop/start
Restart=always
# xvfb-run passes through the session exit status. Do not loop on a locked keyring.
RestartPreventExitStatus=78
RestartSec=5
[Install]
WantedBy=default.target
UNIT
# Installed in both paths so a clean image can activate without a package repository or CDN.
cat >/usr/local/lib/cindy-cloud-desktop/activate <<'ACTIVATE'
#!/usr/bin/env bash
set -euo pipefail
# Only the first boot writes defaults. Retrying activation preserves the user's environment.
if [[ $# -ne 0 ]]; then
  [[ $# -eq 3 ]] || exit 2
  case $1 in
    en-US) lang=en_US.UTF-8; language=en_US:en ;;
    zh-CN) lang=zh_CN.UTF-8; language=zh_CN:zh ;;
    zh-TW) lang=zh_TW.UTF-8; language=zh_TW:zh ;;
    ja-JP) lang=ja_JP.UTF-8; language=ja_JP:ja ;;
    ko-KR) lang=ko_KR.UTF-8; language=ko_KR:ko ;;
    de-DE) lang=de_DE.UTF-8; language=de_DE:de ;;
    fr-FR) lang=fr_FR.UTF-8; language=fr_FR:fr ;;
    es-ES) lang=es_ES.UTF-8; language=es_ES:es ;;
    pt-BR) lang=pt_BR.UTF-8; language=pt_BR:pt ;;
    pt-PT) lang=pt_PT.UTF-8; language=pt_PT:pt ;;
    *) exit 2 ;;
  esac
  case $2 in 1600x1000|1920x1080) display=$2 ;; *) exit 2 ;; esac
  [[ $3 =~ ^[A-Za-z0-9_+-]+(/[A-Za-z0-9_+-]+)*$ && -f /usr/share/zoneinfo/$3 ]] || exit 2
  defaults_dir=/etc/cindy-cloud-desktop
  locale_file=/etc/default/locale
  install -d -m 755 "$defaults_dir"
  defaults="$defaults_dir/defaults"
  pending=$(mktemp "$defaults_dir/.defaults.XXXXXX")
  trap 'rm -f "$pending"' EXIT
  printf 'LANG=%s\nLANGUAGE=%s\nCINDY_DISPLAY=%s\nTZ=%s\n' "$lang" "$language" "$display" "$3" >"$pending"
  chmod 644 "$pending"
  if [[ ! -e $defaults ]]; then
    locale_dir=$(dirname -- "$locale_file")
    if [[ -d $locale_dir ]]; then
      locale_pending=$(mktemp "$locale_dir/.locale.XXXXXX")
      trap 'rm -f "$pending" "$locale_pending"' EXIT
      printf 'LANG=%s\nLANGUAGE=%s\n' "$lang" "$language" >"$locale_pending"
      chmod 644 "$locale_pending"
      mv -f "$locale_pending" "$locale_file"
    fi
  fi
  ln "$pending" "$defaults" 2>/dev/null || cmp -s "$pending" "$defaults" || exit 1
fi
state=/var/lib/cindy-cloud-desktop
shared=/usr/local/share/cindy-cloud-desktop
home=~ubuntu
as_ubuntu=(runuser -u ubuntu -- env -i "HOME=$home" USER=ubuntu LOGNAME=ubuntu PATH=/usr/sbin:/usr/bin:/sbin:/bin)
install -d -m 755 "$state" "$shared"
if [[ -e /usr/local/lib/cindy-cloud-desktop/system-package ]]; then
  # A development build is the system package itself: no region and no first-boot update.
  touch "$state/update.done"
else
  # Never start Cindy for a region the deployment did not ask for. The desktop session waits for
  # update.done, so mark the first boot finished either way.
  refuse() {
    printf 'cindy-cloud-desktop: %s; Cindy will not start\n' "$1" >&2
    "${as_ubuntu[@]}" rm -f -- "$home/.config/autostart/cindy.desktop"
    touch "$state/update.done"
    exit 1
  }
  region=$(/usr/local/lib/cindy-cloud/region) || refuse 'Invalid provisioned region'
  prefix="$home/.local/opt/cindy-$region"
  build_info="$prefix/current/resources/linux-build-info"
  [[ $(cat -- "$prefix/.cindy-user-install" 2>/dev/null) == "cindy-user-install-v1:$region" && -f $build_info ]] ||
    refuse "Cindy for region $region is not installed"
  mapfile -t build < "$build_info"
  [[ ${build[3]:-} == "$region" ]] || refuse "The installed Cindy is not a $region release"
  # The other region's release stays until Cindy has signed in; cindy-cloud-remove-unselected.timer
  # then removes it. This machine never launches it.
  "${as_ubuntu[@]}" bash "$prefix/current/resources/linux/register-desktop.sh" "$prefix"
  # register-desktop.sh names the entry after the installation's resolved path.
  entry_id=$(cd -- "$prefix" && pwd -P | tr -d '\n' | sha256sum)
  entry="$home/.local/share/applications/com.xd.cindy.user.h${entry_id:0:16}.desktop"
  [[ -f $entry && ! -L $entry ]] || refuse 'The Cindy desktop entry is missing'
  # The panel launcher and the session's autostart entry both open the selected installation.
  install -m 644 -- "$entry" "$shared/cindy.desktop"
  "${as_ubuntu[@]}" bash -c 'umask 077 && mkdir -p "$1/.config/autostart" &&
    install -m 644 -- "$2" "$1/.config/autostart/cindy.desktop"' _ "$home" "$entry"
  # Nobody sits at a cloud desktop, and nobody can connect before Cindy has linked the device. The
  # first boot turns on installing updates while idle and answers Cindy's first-launch question about
  # the Claude Code and Codex folder with the default one; an open dialog would keep the device from
  # linking. Each file is written only when absent: the user's own choice always stays.
  case ${build[3]} in
    cn) user_data=Cindy ;;
    global) user_data=CindyGlobal ;;
  esac
  runuser -u ubuntu -- bash -c 'umask 077 && set -C && cd "$2" && mkdir -p ".config/$1" &&
    { [[ -e ".config/$1/auto-update-settings.json" ]] ||
      printf "%s\n" "{\"autoRelaunchOnIdle\": true}" > ".config/$1/auto-update-settings.json"; } &&
    { [[ -e ".config/$1/managed-engine-root.json" ]] ||
      printf "%s\n" "{\"root\": \"\"}" > ".config/$1/managed-engine-root.json"; }' _ "$user_data" "$home"
  # A refused activation marked the first boot finished. The first region selection after it must
  # still install the newest release.
  [[ -e $state/region.selected ]] || rm -f -- "$state/update.done"
  printf '%s\n' "$region" >"$state/region.selected"
  systemctl start --no-block cindy-cloud-desktop-update.service
fi
loginctl enable-linger ubuntu
uid=$(id -u ubuntu)
systemctl start "user@$uid.service"
as_user=(runuser -u ubuntu -- env "XDG_RUNTIME_DIR=/run/user/$uid")
"${as_user[@]}" systemctl --user daemon-reload
"${as_user[@]}" systemctl --user --no-block enable --now cindy-cloud-desktop.service
ACTIVATE
chmod 755 /usr/local/lib/cindy-cloud-desktop/activate
if $prepare_only && compgen -G '/var/lib/snapd/device/private-keys-v1/*' >/dev/null; then
  # Firefox on Ubuntu is a snap. Keep the packages and let each clone register itself.
  jq -e '(.data.auth.users // []) | length == 0' /var/lib/snapd/state.json >/dev/null
  curl --noproxy '*' --unix-socket /run/snapd.socket --fail --silent --show-error --max-time 30 \
    -H 'Content-Type: application/json' --data '{"action":"forget","no-registration-until-reboot":true}' \
    http://localhost/v2/model/serial | jq -e '."status-code" == 200' >/dev/null
fi
install -m 644 "$work/installer.sha256" /usr/local/lib/cindy-cloud-desktop/installer.sha256
if [[ $prepare_only = false ]]; then
  # Activation selects the region, then starts the first-boot update.
  /usr/local/lib/cindy-cloud-desktop/activate
fi
