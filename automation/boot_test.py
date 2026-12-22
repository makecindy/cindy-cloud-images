"""Boot test of a finished cloud image, run on a real machine started from it.

A build only proves that the recipe ran. Before an image may go on sale by itself, a disposable machine is
started from it once per region and this module's script, run there as root, does what the deployment's
bootstrap does short of enrolling: it provisions the region, activates the desktop, and checks that what
the owner relies on works. Without an order there is no enrollment receipt, so signing in to Cindy and
reporting to the deployment are not covered.

An image that passed for every region is marked in the cloud itself. cindy-server only rolls out marked
images on its own, so a build whose test failed or never ran stays off sale.
"""

import base64
import gzip

from automation.releases import MAX_DESCRIPTION_LEN, REGIONS, RUNTIMES

# Tencent Lighthouse images carry no tags: the mark is the first word of the description. cindy-server reads
# both forms (tencentDriver.ts and awsLightsailDriver.ts), so changing them needs a change there first.
TESTED_WORD = "tested"
TESTED_TAG_KEY = "CindyBootTest"
TESTED_TAG_VALUE = "passed"

# The desktop's first boot may spend up to 20 minutes installing the newest Cindy.
TEST_TIMEOUTS = {"host": 600, "desktop": 2100}

_COMMON = r"""
fail() { printf 'cindy-boot-test: FAILED: %s\n' "$*"; exit 1; }
agent=/usr/local/lib/cindy-cloud-metrics/agent
install -d -o root -g ubuntu -m 0750 /etc/cindy-cloud || fail 'cannot create /etc/cindy-cloud'
# As the deployment does: no file on Chinese machines.
if [[ $region != cn ]]; then (umask 222; printf %s "$region" >/etc/cindy-cloud/region); fi
[[ $(/usr/local/lib/cindy-cloud/region) == "$region" ]] || fail "the image does not start region $region"
# It starts once the network is up, which may be after this script.
for _ in $(seq 30); do systemctl is-active --quiet cindy-cloud-metrics.service && break; sleep 2; done
systemctl is-active --quiet cindy-cloud-metrics.service || fail 'cindy-cloud-metrics.service is not running'
"$agent" sample >/run/cindy-boot-sample.json || fail 'the machine status collector took no sample'
python3 - /run/cindy-boot-sample.json <<'PY' || fail 'the machine status sample is incomplete'
import json, sys
sample = json.load(open(sys.argv[1]))
busy = sample["cpu"].get("busy")
ok = isinstance(busy, (int, float)) and sample["memory"]["total"] > 0 and sample["disk"]["total"] > 0
sys.exit(0 if ok else 1)
PY
"""

_HOST = r"""
release=$(sed -nE "s#^ *${region}\) release=(/opt/cindy-cloud-host/[a-f0-9]{64}) ;;\$#\1#p" /usr/local/lib/cindy-cloud-host/run)
[[ -n $release && -d $release ]] || fail "no Host release for region $region"
[[ $(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["region"])' "$release/release.json") == "$region" ]] ||
  fail 'the Host release is for another region'
"$release/bin/node" --check "$release/bin/host.mjs" || fail 'the Host program does not load'
runuser -u ubuntu -- /usr/local/lib/cindy-cloud-host/check-chromium "${release##*/}" || fail 'Chromium does not run'
loginctl enable-linger ubuntu || fail 'cannot keep the ubuntu session'
uid=$(id -u ubuntu)
systemctl start "user@$uid.service" || fail 'the ubuntu user session does not start'
runuser -u ubuntu -- env "XDG_RUNTIME_DIR=/run/user/$uid" "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$uid/bus" \
  timeout 60 /usr/local/lib/cindy-cloud-host/keyring || fail 'the keyring does not open'
# The Host itself, started without signing in, on a data directory of its own.
cd /
profile=$(runuser -u ubuntu -- mktemp -d /tmp/cindy-boot-test.XXXXXX) || fail 'no directory for the Host'
host() {
  local limit=$1; shift
  runuser -u ubuntu -- env "HOME=$profile/home" "CINDY_HOST_DATA_DIR=$profile" "CINDY_HOST_APP_DATA_DIR=$profile/app-data" \
    CINDY_HOST_PORT=0 XDT_DEVICE_ID_OVERRIDE=cindy-boot-test \
    "XDG_RUNTIME_DIR=/run/user/$uid" "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$uid/bus" \
    timeout "$limit" "$release/bin/node" "$release/bin/host.mjs" "$@"
}
runuser -u ubuntu -- mkdir "$profile/home"
host 180 serve >/run/cindy-boot-host.log 2>&1 &
serving=
for _ in $(seq 45); do
  if host 10 status --json 2>/dev/null | python3 -c 'import json, sys
status = json.load(sys.stdin)
sys.exit(not (status.get("running") is True and status.get("region") == sys.argv[1]))' "$region" 2>/dev/null; then serving=1; break; fi
  sleep 2
done
[[ -n $serving ]] || { tail -n 20 /run/cindy-boot-host.log; fail 'the Host does not start'; }
host 30 stop >/dev/null 2>&1
"""

_DESKTOP = r"""
/usr/local/lib/cindy-cloud-desktop/activate en-US 1600x1000 Etc/UTC || fail 'activation failed'
for _ in $(seq 780); do
  [[ -e /var/lib/cindy-cloud-desktop/update.done ]] && break
  sleep 2
done
[[ -e /var/lib/cindy-cloud-desktop/update.done ]] || fail 'the first-boot update did not finish'
# Cindy of the provisioned region, the same main process for a minute: a crash loop does not count.
cindy_main() {
  local dir exe
  for dir in $(printf '%s\n' /proc/[0-9]* | sort -V); do
    exe=$(readlink "$dir/exe" 2>/dev/null) || continue
    [[ $exe == "/home/ubuntu/.local/opt/cindy-$region/"* && $exe != *crashpad* ]] || continue
    # Electron's helper processes.
    grep -qz -- '^--type=' "$dir/cmdline" 2>/dev/null && continue
    echo "${dir#/proc/}"
    return
  done
}
main= up=0
for _ in $(seq 72); do
  now=$(cindy_main)
  if [[ -n $now && $now == "$main" ]] && pgrep -u ubuntu -x xfce4-session >/dev/null; then up=$((up + 1)); else up=0; fi
  main=$now
  (( up == 12 )) && break
  sleep 5
done
(( up == 12 )) || fail 'Cindy or the desktop session did not stay up'
"""


def boot_test_script(runtime, region):
    """The Bash script that checks a machine just started from the image, as the deployment would provision it."""
    if runtime not in RUNTIMES or region not in REGIONS:
        raise ValueError(f"No boot test for {runtime}/{region}")
    return (
        "#!/bin/bash\nset -uo pipefail\n"
        f"region={region}\n"
        + _COMMON
        + (_DESKTOP if runtime == "desktop" else _HOST)
        + f"echo 'cindy-boot-test: passed ({runtime}/{region})'\n"
    )


def user_data_script(runtime, region):
    """The test as Lightsail user data. The machine has no SSH login and no agent, so it answers by powering off.

    cloud-init runs user data with dash; Bash gets the test whole."""
    packed = base64.b64encode(gzip.compress(boot_test_script(runtime, region).encode("utf-8"), 9, mtime=0)).decode("ascii")
    return (
        "#!/bin/sh\nset -eu\n"
        f"test_script=$(printf %s '{packed}' | base64 --decode | gzip -d)\n"
        "printf '%s\\n' \"$test_script\" | bash\n"
        "systemctl poweroff\n"
    )


def is_tested_description(description):
    return (description or "").split(" ", 1)[0] == TESTED_WORD


def tested_description(description):
    """The image's description with the mark in front, within Lighthouse's length limit."""
    if is_tested_description(description):
        return description
    words = [TESTED_WORD, *(description or "").split()]
    while len(" ".join(words)) > MAX_DESCRIPTION_LEN and len(words) > 1:
        words.pop()
    return " ".join(words)


def is_tested_snapshot(snapshot):
    return any(
        tag.get("key") == TESTED_TAG_KEY and tag.get("value") == TESTED_TAG_VALUE
        for tag in snapshot.get("tags") or []
    )
