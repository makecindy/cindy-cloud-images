#!/usr/bin/env bash
# Run as root on a clean Ubuntu 24.04 image builder.
# Preinstalls common developer CLI tools, language runtimes, and Docker Engine
# for both Desktop and Host cloud images (x64 and arm64).
# Deliberately excludes Chinese IME and remote clipboard daemons.
set -euo pipefail

ROOT="${CINDY_DEV_TOOLS_ROOT:-}"
OS_RELEASE_FILE="${CINDY_OS_RELEASE_FILE:-/etc/os-release}"

if [[ $(id -u) -ne 0 ]]; then
  echo 'Run install-dev-tools.sh as root on the image builder.' >&2
  exit 1
fi

# shellcheck source=/dev/null
. "$OS_RELEASE_FILE"
if [[ $ID != ubuntu || $VERSION_ID != 24.04 ]]; then
  echo 'install-dev-tools.sh is for Ubuntu 24.04.' >&2
  exit 1
fi

debian_arch=$(dpkg --print-architecture)
case $debian_arch in
  amd64)
    node_arch=x64
    node_sha256=2fc22187ff0f84142061112bb34fa8e1f5161172f0735b8aa98ba45917fa2369
    uv_arch=x86_64
    uv_sha256=5597970380083a340b7983af05a84824b4db1c62b7059c796935b7fd6dc95fd2
    mise_arch=x64
    mise_sha256=3b2dbc7011bfd96c4b1160db2bca9f0937f226cc61ae5beddfd1fec536e81b2a
    ;;
  arm64)
    node_arch=arm64
    node_sha256=2887a787e600588c0bac69748f8544b5627aff1e6957634225e6f59940297d7b
    uv_arch=aarch64
    uv_sha256=68174084fe40b6300361c5b2038066120dc62c92920c22a0f31f6fc74b066b57
    mise_arch=arm64
    mise_sha256=7a5252b6a4f30baa96486234e9f217c9f9aaef2343f32b744cd1a54fb4248268
    ;;
  *)
    echo "Unsupported package architecture: $debian_arch" >&2
    exit 1
    ;;
esac

NODE_VERSION=v24.23.0
UV_VERSION=0.13.10
MISE_VERSION=v2026.11.14
DOCKER_GPG_FINGERPRINT=9DC858229FC7DD38854AE2D88D81803C0EBFCD88
GH_GPG_FINGERPRINT=2C6106201985B60E6C7AC87323F3D4EA75716059

id ubuntu >/dev/null

export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y --no-install-recommends \
  build-essential pkg-config git curl wget jq ripgrep rsync \
  unzip zip xz-utils bzip2 file patch sqlite3 tmux \
  python3 python3-venv python3-pip ca-certificates gnupg openssh-client

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
chmod 755 "$work"

fetch() {
  curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
    --retry 3 --connect-timeout 20 "$@"
}

install_pinned_keyring() {
  local name=$1 url=$2 fingerprint=$3 dest=$4
  local home="$work/gnupg-$name"
  local raw="$work/$name.key"
  local out="$work/$name.gpg"
  install -d -m 700 "$home"
  fetch "$url" -o "$raw"
  gpg --batch --homedir "$home" --import "$raw"
  gpg --batch --homedir "$home" --export "$fingerprint" >"$out"
  test -s "$out"
  install -d -m 755 "${ROOT}/etc/apt/keyrings"
  install -m 644 "$out" "$dest"
}

# Signed Docker Engine APT repository (pinned primary key fingerprint).
install_pinned_keyring \
  docker \
  https://download.docker.com/linux/ubuntu/gpg \
  "$DOCKER_GPG_FINGERPRINT" \
  "${ROOT}/etc/apt/keyrings/cindy-docker.gpg"

install -d -m 755 "${ROOT}/etc/apt/sources.list.d"
cat >"${ROOT}/etc/apt/sources.list.d/docker.sources" <<DOCKER
Types: deb
URIs: https://download.docker.com/linux/ubuntu
Suites: noble
Components: stable
Architectures: ${debian_arch}
Signed-By: /etc/apt/keyrings/cindy-docker.gpg
DOCKER

# Signed GitHub CLI APT repository (pinned primary key fingerprint).
install_pinned_keyring \
  github-cli \
  https://cli.github.com/packages/githubcli-archive-keyring.gpg \
  "$GH_GPG_FINGERPRINT" \
  "${ROOT}/etc/apt/keyrings/cindy-github-cli.gpg"

cat >"${ROOT}/etc/apt/sources.list.d/github-cli.sources" <<GH
Types: deb
URIs: https://cli.github.com/packages
Suites: stable
Components: main
Architectures: ${debian_arch}
Signed-By: /etc/apt/keyrings/cindy-github-cli.gpg
GH

apt-get update -qq
apt-get install -y --no-install-recommends \
  docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin \
  gh

# Default published container ports to loopback so Docker never exposes host ports on 0.0.0.0
# by default. common/configure-host-baseline.sh also installs persistent DOCKER-USER UFW rules
# so explicit 0.0.0.0 bindings stay blocked from external/VPC hosts unless allowed via UFW.
install -d -m 755 "${ROOT}/etc/docker"
cat >"${ROOT}/etc/docker/daemon.json" <<'DOCKER_DAEMON'
{
  "ip": "127.0.0.1"
}
DOCKER_DAEMON
chmod 644 "${ROOT}/etc/docker/daemon.json"

systemctl enable docker.service
if systemctl is-active --quiet docker.service; then
  systemctl restart docker.service
fi
usermod -aG docker ubuntu

# Node.js LTS (verified SHA-256).
node_tar="node-${NODE_VERSION}-linux-${node_arch}.tar.xz"
fetch "https://nodejs.org/dist/${NODE_VERSION}/${node_tar}" -o "$work/${node_tar}"
printf '%s  %s\n' "$node_sha256" "$work/${node_tar}" | sha256sum --check --status
node_root="${ROOT}/usr/local/lib/nodejs/node-${NODE_VERSION}"
rm -rf "$node_root"
install -d -m 755 "$node_root" "${ROOT}/usr/local/bin"
tar -xJf "$work/${node_tar}" -C "$node_root" --strip-components=1
for bin in node npm npx corepack; do
  ln -sf "/usr/local/lib/nodejs/node-${NODE_VERSION}/bin/${bin}" "${ROOT}/usr/local/bin/${bin}"
done
"${node_root}/bin/corepack" enable --install-directory "${ROOT}/usr/local/bin"

# uv / uvx Python package & project manager (verified SHA-256).
uv_tar="uv-${uv_arch}-unknown-linux-musl.tar.gz"
fetch "https://github.com/astral-sh/uv/releases/download/${UV_VERSION}/${uv_tar}" -o "$work/${uv_tar}"
printf '%s  %s\n' "$uv_sha256" "$work/${uv_tar}" | sha256sum --check --status
install -d -m 755 "$work/uv"
tar -xzf "$work/${uv_tar}" -C "$work/uv" --strip-components=1
install -m 755 "$work/uv/uv" "${ROOT}/usr/local/bin/uv"
install -m 755 "$work/uv/uvx" "${ROOT}/usr/local/bin/uvx"

# mise polyglot runtime version manager (verified SHA-256).
mise_bin="mise-${MISE_VERSION}-linux-${mise_arch}-musl"
fetch "https://github.com/jdx/mise/releases/download/${MISE_VERSION}/${mise_bin}" -o "$work/mise"
printf '%s  %s\n' "$mise_sha256" "$work/mise" | sha256sum --check --status
install -m 755 "$work/mise" "${ROOT}/usr/local/bin/mise"

# User-writable local bin / mise shims / npm prefix so global installs never require sudo.
install -d -m 755 "${ROOT}/etc/profile.d"
cat >"${ROOT}/etc/profile.d/cindy-user-tools.sh" <<'PROFILE'
# Added by Cindy cloud image developer tools setup.
export NPM_CONFIG_PREFIX="${NPM_CONFIG_PREFIX:-$HOME/.local}"
for _cindy_dir in "$HOME/.local/share/mise/shims" "$HOME/.local/bin"; do
  case ":$PATH:" in
    *":$_cindy_dir:"*) ;;
    *) PATH="$_cindy_dir:$PATH" ;;
  esac
done
unset _cindy_dir
export PATH
PROFILE
chmod 644 "${ROOT}/etc/profile.d/cindy-user-tools.sh"

# Also apply the same user-tool environment to lingering systemd --user services
# (both cindy-cloud-desktop.service and cindy-cloud-host.service) and D-Bus-activated apps.
install -d -m 755 "${ROOT}/etc/environment.d"
cat >"${ROOT}/etc/environment.d/60-cindy-user-tools.conf" <<'ENVD'
# Added by Cindy cloud image developer tools setup.
NPM_CONFIG_PREFIX=${HOME}/.local
PATH=${HOME}/.local/share/mise/shims:${HOME}/.local/bin:${PATH:-/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin}
ENVD
chmod 644 "${ROOT}/etc/environment.d/60-cindy-user-tools.conf"
