#!/bin/sh
# Run on a booted image clone as the same unprivileged user as the Host.
set -eu

fail() { echo "$1" >&2; exit 1; }
[ "$(id -un)" = ubuntu ] || fail 'Run this check as the Host service user (ubuntu).'
[ "$#" -eq 1 ] || fail 'Pass the pinned Host release inventory SHA-256.'
case "$1" in
    *[!a-f0-9]*) fail 'Invalid release inventory SHA-256.' ;;
esac
[ "${#1}" -eq 64 ] || fail 'Invalid release inventory SHA-256.'
chrome="/opt/cindy-cloud-host/$1/resources/chromium/chrome"
[ -x "$chrome" ] || fail 'The pinned Chromium executable is missing.'
[ "$(cat /proc/sys/kernel/apparmor_restrict_unprivileged_userns)" = 1 ] ||
    fail 'The global AppArmor user namespace restriction must be enabled.'

libraries=$(LC_ALL=C timeout 10s ldd "$chrome") || fail 'Cannot inspect Chromium dependencies.'
if printf '%s\n' "$libraries" | grep '=> not found'; then
    fail 'Chromium is missing system libraries.'
fi
data=$(mktemp -d)
trap 'rm -rf -- "$data"' EXIT
# Test the user namespace sandbox explicitly, without allowing setuid fallback.
unset CHROME_DEVEL_SANDBOX
timeout --kill-after=5s 25s "$chrome" --headless --disable-setuid-sandbox \
    --disable-background-networking --no-first-run --no-default-browser-check \
    --user-data-dir="$data" --dump-dom about:blank > "$data/page.html"
grep -q '<html><head></head><body></body></html>' "$data/page.html" ||
    fail 'Sandboxed Chromium did not render about:blank.'
echo 'Chromium dependencies, sandboxed about:blank, and AppArmor userns restriction verified.'
