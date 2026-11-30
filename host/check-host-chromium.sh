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
release="/opt/cindy-cloud-host/$1"
chrome="$release/resources/chromium/chrome"
[ -x "$chrome" ] || fail 'The pinned Chromium executable is missing.'
[ -x "$release/bin/node" ] || fail 'The pinned Host Node executable is missing.'
[ "$(cat /proc/sys/kernel/apparmor_restrict_unprivileged_userns)" = 1 ] ||
    fail 'The global AppArmor user namespace restriction must be enabled.'

libraries=$(LC_ALL=C timeout 10s ldd "$chrome") || fail 'Cannot inspect Chromium dependencies.'
if printf '%s\n' "$libraries" | grep '=> not found'; then
    fail 'Chromium is missing system libraries.'
fi
data=$(mktemp -d)
trap 'rm -rf -- "$data"' EXIT
# Test the user namespace sandbox explicitly, without allowing setuid fallback.
unset CHROME_DEVEL_SANDBOX NODE_OPTIONS NODE_PATH
# Use the Host's Playwright/CDP path. The timeout also bounds page creation and browser shutdown.
HOME="$data" TMPDIR="$data" timeout --kill-after=5s 25s "$release/bin/node" - "$release" "$chrome" <<'NODE'
const [release, executablePath] = process.argv.slice(2);
const { chromium } = require(release + '/node_modules/playwright-core');

async function check() {
    const browser = await chromium.launch({
        executablePath,
        headless: true,
        chromiumSandbox: true,
        args: ['--disable-setuid-sandbox'],
        timeout: 10_000,
    });
    let screenshotBytes;
    try {
        const page = await browser.newPage();
        page.setDefaultTimeout(5_000);
        await page.goto('data:text/html,<p>ok</p>');
        if (await page.locator('p').textContent() !== 'ok') {
            throw new Error('Sandboxed Chromium did not render the expected text.');
        }
        screenshotBytes = (await page.screenshot()).length;
        if (screenshotBytes === 0) {
            throw new Error('Sandboxed Chromium returned an empty screenshot.');
        }
    } finally {
        await browser.close();
    }
    console.log(`Chromium dependencies, AppArmor userns restriction, and sandboxed render verified (screenshot: ${screenshotBytes} bytes).`);
}

check().catch(error => {
    console.error(error);
    process.exitCode = 1;
});
NODE
