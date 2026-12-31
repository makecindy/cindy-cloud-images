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
import socket

from automation.releases import MAX_DESCRIPTION_LEN, REGIONS, RUNTIMES

# Tencent Lighthouse images carry no tags: the mark is the first word of the description. cindy-server reads
# both forms (tencentDriver.ts and awsLightsailDriver.ts), so changing them needs a change there first.
TESTED_WORD = "tested"
TESTED_TAG_KEY = "CindyBootTest"
TESTED_TAG_VALUE = "passed"

# The desktop's first boot may spend up to 20 minutes installing the newest Cindy, and Cindy gets 5 minutes to
# come back after the test stopped it, then has to stay for one. The Host reads its programs from a disk that is still being filled from
# the image.
TEST_TIMEOUTS = {"host": 1500, "desktop": 2460}

# How a Lightsail machine whose test failed answers: this line, then the end of the test's output, to whoever
# connects. Port 22 is the one port open on it, in Lightsail and in the image's own firewall.
REPORT_PORT = 22
REPORT_HEADER = b"cindy-boot-test-report\n"
REPORT_BYTES = 8000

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
# A machine started from an image fetches each part of its disk when it is first read. Chromium needs hundreds of
# megabytes to start and the check gives it 10 seconds, so a try may run out of time; the next finds what it read in memory.
chromium=
for _ in $(seq 10); do
  if runuser -u ubuntu -- /usr/local/lib/cindy-cloud-host/check-chromium "${release##*/}" >/run/cindy-boot-chromium.log 2>&1
  then chromium=1; break; fi
done
[[ -n $chromium ]] || { tail -n 20 /run/cindy-boot-chromium.log; fail 'Chromium does not run'; }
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
host 1200 serve >/run/cindy-boot-host.log 2>&1 &
serving=
for _ in $(seq 45); do
  if host 20 status --json 2>/dev/null | python3 -c 'import json, sys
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
# Checks every 5 seconds, $1 times at most, until one main process other than $2 has stayed with the session for a minute.
main=
stays_up() {
  local now up=0
  main=
  for _ in $(seq "$1"); do
    now=$(cindy_main)
    if [[ -n $now && $now == "$main" && $now != "${2:-}" ]] && pgrep -u ubuntu -x xfce4-session >/dev/null
    then up=$((up + 1)); else up=0; fi
    main=$now
    (( up == 12 )) && return
    sleep 5
  done
  return 1
}
stays_up 72 || fail 'Cindy or the desktop session did not stay up'
# Nobody can open Cindy on a cloud desktop, so it must come back by itself. Older releases cannot do that.
if [[ -f /home/ubuntu/.local/opt/cindy-$region/current/resources/linux/cloud-keepalive.sh ]]; then
  stopped=$main
  kill -KILL "$stopped" || fail 'Cindy stopped by itself before the test could stop it'
  stays_up 72 "$stopped" || fail 'Cindy did not come back and stay up after it stopped'
fi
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


# Runs on the test machine, whose SSH server is off by then.
_REPORTER = f"""
import socket
with open("/run/cindy-boot-test.log", "rb") as log:
    report = {REPORT_HEADER!r} + log.read()[-{REPORT_BYTES}:]
server = socket.create_server(("", {REPORT_PORT}))
while True:
    client, _ = server.accept()
    try:
        client.sendall(report)
    except OSError:
        pass
    client.close()
"""


def user_data_script(runtime, region):
    """The test as Lightsail user data. The machine has no SSH login and no agent, so it answers by powering off.

    When the test failed or hangs, it stays on and hands out the test's output instead (see fetch_report).
    cloud-init runs user data with dash; Bash gets the test whole."""
    packed = base64.b64encode(gzip.compress(boot_test_script(runtime, region).encode("utf-8"), 9, mtime=0)).decode("ascii")
    return (
        "#!/bin/sh\nset -eu\n"
        f"test_script=$(printf %s '{packed}' | base64 --decode | gzip -d)\n"
        f"if printf '%s\\n' \"$test_script\" | timeout {TEST_TIMEOUTS[runtime]} bash >/run/cindy-boot-test.log 2>&1; then\n"
        "  systemctl poweroff\n"
        "  exit\n"
        "fi\n"
        f"echo 'cindy-boot-test: did not pass ({runtime}/{region})' >>/run/cindy-boot-test.log\n"
        "cat /run/cindy-boot-test.log\n"
        "while :; do\n"
        "  systemctl stop ssh.socket ssh.service || :\n"
        f"  python3 - <<'PY' || sleep 2{_REPORTER}PY\n"
        "done\n"
    )


def fetch_report(address, connect=socket.create_connection):
    """The test's output from a machine whose test failed; None while the test is still running.

    Anyone who reaches the machine can read it and anything could answer there, so it only ever fails a test."""
    received = b""
    try:
        with connect((address, REPORT_PORT), timeout=5) as connection:
            while len(received) < len(REPORT_HEADER) + REPORT_BYTES:
                chunk = connection.recv(4096)
                if not chunk:
                    break
                received += chunk
                # The SSH server greets with its version and then waits.
                if not received.startswith(REPORT_HEADER[: len(received)]):
                    return None
    except OSError:
        return None
    if not received.startswith(REPORT_HEADER):
        return None
    text = received[len(REPORT_HEADER) :].decode("utf-8", "replace")
    return "".join(char for char in text if char == "\n" or char.isprintable()).strip()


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
