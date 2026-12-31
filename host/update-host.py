#!/usr/bin/env python3
"""Update Cindy Host on a delivered cloud computer in place, keeping its data and device identity.

Runs as root on the machine. The delivery service sends it through the cloud automation agent when
the owner asks for an update from their own Cindy, or by itself with --unattended. It follows the
Host upgrade order in docs/cindy-readiness.md:

1. Download the release archive and check its digest, then install the release next to the running
   one, checking every file against the pinned inventory.
2. Install what the release needs from the image: system packages the image recipe lists but an
   older image lacks (with the dependency upgrades APT needs for them, never a removal), the
   Chromium AppArmor profile, helper scripts, owner-only sshd settings and the SSH access gate.
   Then run the sandboxed Chromium check as the service user. Up to here the running Host is
   untouched.
3. Record the update, stop the Host, back up its data, point the service at the new release and
   start it. An update interrupted from here on can always be undone with --rollback.
4. Keep it only when the service stays up, its runtime is ready and it is back online on Device Link.
   Otherwise put back the previous release and the backed-up data.

The update refuses to stop a Host that is running a task unless --force is given, and never replaces a
newer running release with an older one unless --allow-downgrade is given. --rollback returns
to the release and data saved by the last update.

With --unattended nobody asked for the update, so it only goes ahead when the Host itself answers that it is
online and idle. A Host that is signed out or offline is left alone (`not-ready`): it could not prove the new
release healthy, which needs Device Link, and would be put back for nothing. So is a release before 0.1.166, which
cannot say whether it runs a task: someone has to ask for its next update.

Apart from the Host, every run except --rollback also installs (or refreshes) the CPU, memory and disk reports
(common/cloud_metrics.py) and writes the deployment's --metrics-config, whatever became of the Host update: they
never stop the Host, so a busy or already current Host gets them too, and a problem with them is reported under
`metrics` without changing the result. The last line on stdout is
`CINDY_HOST_UPDATE_RESULT {json}`; the exit status follows EXIT below.
"""

import argparse
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("prepare_host_image", HERE / "prepare-host-image.py")
image = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(image)
write_file = image.ssh_access_gate.write_file

USER = "ubuntu"
SERVICE = "cindy-cloud-host.service"
UNIT = "etc/systemd/user/cindy-cloud-host.service"
REGION = "etc/cindy-cloud/region"
RUNNER = "usr/local/lib/cindy-cloud-host/run"
RUNNER_BACKUP = "cindy-cloud-host-run"
RELEASES = "opt/cindy-cloud-host"
DATA = "home/ubuntu/.config/CindyHost"
SSHD = "etc/ssh/sshd_config.d/00-cindy-cloud-owner.conf"
STATE = "var/lib/cindy-cloud-host/update-state.json"
BACKUPS = "var/backups/cindy-cloud-host"
CACHE = "var/cache/cindy-cloud-host"
LOCK = "run/lock/cindy-cloud-host-update.lock"
SAFE_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

DIGEST = re.compile(r"[a-f0-9]{64}")
# The x.y.z a release version starts with; a suffix such as -beta.2 is ignored when comparing.
RELEASE_VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)")
SERVE = re.compile(r"^ExecStart=/opt/cindy-cloud-host/([a-f0-9]{64})/cindy-host serve$", re.M)
# Logged by the Device Link client once the server accepts the device (same text since 0.1.146).
ONLINE = b"device-link online"
# Processes that stay in the Host service while it is idle.
IDLE_PROCESSES = {"gnome-keyring-d"}
HEALTH_TIMEOUT = 180
STEADY_SECONDS = 15
KEPT_BACKUPS = 2
GIB = 1 << 30

EXIT = {
    "updated": 0, "already-current": 0, "rolled-back-on-request": 0,
    "busy": 3,          # a task is running; nothing changed
    "not-changed": 4,   # stopped before the switch; the running Host was not touched
    "rolled-back": 5,   # the new release failed; the previous release and data are back
    "failed": 6,        # the previous release did not come back either; needs a person
    "in-progress": 7,   # another update holds the lock
    "not-ready": 8,     # --unattended only: the Host is not online or cannot say it is idle; nothing changed
}

# Asks the running Host about itself over its own loopback API, run as the service user who owns the API token.
# Prints only these fields. `busy` is null for a release before 0.1.166, which cannot say, and "unknown" when a
# release that should know did not answer.
HOST_REPORT = r"""
import json, pathlib, sys, urllib.error, urllib.parse, urllib.request
profile = pathlib.Path(sys.argv[1])
endpoint = json.loads((profile / "host-endpoint.json").read_text())
base = urllib.parse.urlsplit(endpoint["baseUrl"])
if base.scheme != "http" or base.hostname not in ("127.0.0.1", "::1"):
    raise SystemExit("The Host endpoint is not local")
headers = {"authorization": "Bearer " + (profile / "host-api-token").read_text().strip(),
           "x-cindy-host-instance": str(endpoint.get("instanceId") or ""), "content-type": "application/json"}
class Direct(urllib.request.HTTPRedirectHandler):
    # Follows no redirect: the request would take the token along, even off this machine.
    def redirect_request(self, *args):
        return None
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), Direct)
def ask(path, body=None):
    request = urllib.request.Request(f"http://{base.netloc}{path}", data=body, headers=headers)
    with opener.open(request, timeout=20) as response:
        return json.loads(response.read())
health = ask("/health")
try:
    busy = ask("/api/relaunch/blocking-activity", b"{}").get("busy")
    busy = busy if isinstance(busy, bool) else "unknown"
except urllib.error.HTTPError as error:
    busy = None if error.code == 404 else "unknown"
except (OSError, ValueError):
    busy = "unknown"
print(json.dumps({"runtime": (health.get("runtime") or {}).get("state"),
                  "remote": (health.get("remote") or {}).get("status"), "busy": busy}))
"""


class Stop(Exception):
    """Ends the run with one of the EXIT results."""

    def __init__(self, result, message, **extra):
        super().__init__(message)
        self.result, self.extra = result, extra


def log(message):
    print(time.strftime("%H:%M:%S ") + message, file=sys.stderr, flush=True)


class Machine:
    """Every effect on the machine goes through here, so tests can run against a scratch root."""

    def __init__(self, root="/", run=None, uid=None, sleep=time.sleep, clock=time.monotonic):
        self.root = Path(root)
        self._run = run or _run_process
        self._uid = uid
        self.sleep, self.clock = sleep, clock

    def path(self, relative):
        return self.root / relative

    @property
    def uid(self):
        if self._uid is None:
            self._uid = pwd.getpwnam(USER).pw_uid
        return self._uid

    def run(self, argv, timeout=120):
        return self._run([str(arg) for arg in argv], timeout)

    def user(self, argv, timeout=120):
        """Runs as the Host's service user on its systemd user manager."""
        runtime = f"/run/user/{self.uid}"
        return self.run(["runuser", "-u", USER, "--", "env", f"XDG_RUNTIME_DIR={runtime}",
                         f"DBUS_SESSION_BUS_ADDRESS=unix:path={runtime}/bus", f"HOME=/home/{USER}",
                         *argv], timeout)

    def user_systemctl(self, *args, timeout=120):
        return self.user(["systemctl", "--user", *args], timeout)


def _run_process(argv, timeout):
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, "", f"timed out after {timeout}s")


def must(result, what):
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()[-300:]
        raise RuntimeError(f"{what} failed ({result.returncode}): {detail}")
    return result.stdout


def stamp():
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())


# ---- reading the machine ---------------------------------------------------------------------------

def running_release(m):
    """Return the active release and unit, supporting both legacy and dual-region units."""
    unit = m.path(UNIT)
    if unit.is_symlink() or not unit.is_file():
        raise Stop("not-changed", "The Host service file is missing")
    content = unit.read_bytes()
    found = SERVE.findall(content.decode())
    if len(found) == 1:
        return found[0], content
    if b"ExecStart=/usr/local/lib/cindy-cloud-host/run serve" not in content:
        raise Stop("not-changed", "The Host service does not start a release from /opt/cindy-cloud-host")
    runner = m.path(RUNNER)
    if runner.is_symlink() or not runner.is_file():
        raise Stop("not-changed", "The dual-region Host runner is missing")
    region_file = m.path(REGION)
    if not region_file.exists():
        region = "cn"
    elif region_file.is_symlink() or not region_file.is_file():
        raise Stop("not-changed", "The Host region file is invalid")
    else:
        region = region_file.read_text().strip()
        if region not in ("cn", "global"):
            raise Stop("not-changed", "The Host region file is invalid")
    pattern = re.compile(rf"^\s+{re.escape(region)}\) release=/opt/cindy-cloud-host/([a-f0-9]{{64}}) ;;$", re.M)
    found = pattern.findall(runner.read_text())
    if len(found) != 1:
        raise Stop("not-changed", "The dual-region Host runner has no release for the region")
    return found[0], content


def switch_runner(m, edition, inventory):
    """Point the selected region in the dual-region runner at the newly installed release."""
    path = m.path(RUNNER)
    if path.is_symlink() or not path.is_file():
        raise Stop("not-changed", "The dual-region Host runner is missing")
    content = path.read_text()
    pattern = re.compile(
        rf"(^\s+{re.escape(edition)}\) release=/opt/cindy-cloud-host/)[a-f0-9]{{64}}( ;;$)",
        re.M,
    )
    updated, count = pattern.subn(rf"\g<1>{inventory}\g<2>", content)
    if count != 1:
        raise Stop("not-changed", "The dual-region Host runner has no selected release")
    write_file(m.root, path, updated, 0o755)
    return updated


def restore_runner(m, backup):
    """Restore the runner mapping saved before an update, if this was a dual-region Host."""
    saved = backup / RUNNER_BACKUP
    if not saved.is_file():
        return
    write_file(m.root, m.path(RUNNER), saved.read_text(), 0o755)


def release_metadata(m, inventory):
    try:
        return json.loads(m.path(RELEASES).joinpath(inventory, "release.json").read_text())
    except (OSError, ValueError) as error:
        raise Stop("not-changed", f"Cannot read the release {inventory[:12]}: {error}")


def describe(m, inventory):
    return {"version": release_metadata(m, inventory).get("version"), "inventory": inventory}


def busy_processes(m):
    """Names of processes in the Host service besides its main process and the keyring daemon."""
    shown = must(m.user_systemctl("show", "-p", "MainPID", "-p", "ControlGroup", SERVICE),
                 "Reading the Host service")
    fields = dict(line.split("=", 1) for line in shown.splitlines() if "=" in line)
    group = fields.get("ControlGroup", "").strip().lstrip("/")
    if not group:
        return []
    main = fields.get("MainPID", "").strip()
    names = set()
    for procs in sorted(m.path("sys/fs/cgroup").joinpath(group).rglob("cgroup.procs")):
        for pid in procs.read_text().split():
            if pid == main:
                continue
            try:
                name = m.path("proc").joinpath(pid, "comm").read_text().strip()
            except OSError:
                continue  # exited meanwhile
            if name not in IDLE_PROCESSES:
                names.add(name)
    return sorted(names)


def host_report(m, edition):
    """What the running Host says about itself (HOST_REPORT), or None when it does not answer."""
    result = m.user(["python3", "-I", "-c", HOST_REPORT, m.path(DATA) / str(edition)], timeout=60)
    if result.returncode != 0:
        return None
    try:
        report = json.loads(result.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return None
    return report if isinstance(report, dict) else None


def refuse_if_busy(m, force, edition, unattended=False, origin=None):
    """Ends the run while the Host works: its processes show most tasks, the Host itself knows them all."""
    if force:
        return
    known = {"from": origin} if origin else {}
    try:
        busy = busy_processes(m)
    except (RuntimeError, OSError) as error:
        raise Stop("not-changed", str(error))
    report = None if busy else host_report(m, edition)
    if report and report.get("busy") is True:
        # A task without a process of its own here, such as one whose engine runs on another device.
        busy = ["task"]
    if not busy and unattended:
        # Before the "unknown" below: a Host that is signed out or failed to start cannot say whether it is busy.
        if not (report and report.get("runtime") == "ready" and report.get("remote") == "online"):
            raise Stop("not-ready", "The Host is not online; an unattended update leaves it alone", **known)
        if report.get("busy") is None:
            # Since 0.1.101 a task's engine may run on another device, with no process here to see.
            raise Stop("not-ready", "This Host release cannot say whether it runs a task; "
                                    "an unattended update leaves it alone", **known)
        if report["busy"] is not False:
            busy = ["unknown"]
    if busy:
        raise Stop("busy", "The Host is running a task; try again when it is idle or force the update",
                   busy=busy, **known)


def version_key(text):
    """(major, minor, patch) of a release version, or None when it does not start with x.y.z."""
    found = RELEASE_VERSION.match(str(text or ""))
    return tuple(int(part) for part in found.groups()) if found else None


def newer_running(running, offered):
    """Whether the running release is newer than the one offered. Unknown versions never block an update."""
    run, new = version_key(running), version_key(offered)
    return run is not None and new is not None and run > new


def newer_running_result(origin, offered):
    return {"result": "already-current",
            "message": f"The Host runs {origin['version']}, newer than {offered}; nothing changed "
                       "(--allow-downgrade installs it anyway)",
            "from": origin, "to": origin}


def tree_size(path):
    if not path.exists():
        return 0
    return sum(p.lstat().st_size for p in path.rglob("*") if p.is_file() and not p.is_symlink())


def require_space(m, needed, what):
    free = shutil.disk_usage(m.path(RELEASES) if m.path(RELEASES).exists() else m.root).free
    if free < needed:
        raise Stop("not-changed", f"Not enough disk space to {what}: needs {needed >> 20} MiB, "
                                  f"{free >> 20} MiB free")


# ---- preparing the new release (the running Host is untouched) ----------------------------------------

def fetch(source, expected, cache, size=None):
    """The release archive, checked against its SHA-256. A download stops as soon as it passes the announced size."""
    if source.startswith("https://"):
        archive = cache / "host.tar.gz"
        digest = hashlib.sha256()
        received = 0
        try:
            with urllib.request.urlopen(source, timeout=60) as response, archive.open("xb") as out:
                while chunk := response.read(1 << 20):
                    received += len(chunk)
                    if size is not None and received > size:
                        raise Stop("not-changed", f"The release archive is larger than the {size} bytes announced")
                    digest.update(chunk)
                    out.write(chunk)
        except (OSError, urllib.error.URLError) as error:
            raise Stop("not-changed", f"Downloading the release failed: {error}")
        actual = digest.hexdigest()
    elif "://" in source:
        raise Stop("not-changed", "The release archive must be an HTTPS URL or a local file")
    else:
        archive = Path(source)
        if not archive.is_file():
            raise Stop("not-changed", "The release archive is missing")
        actual = image.digest(archive)
    if size is not None and archive.stat().st_size != size:
        raise Stop("not-changed", f"The release archive is not the {size} bytes announced")
    if actual != expected:
        raise Stop("not-changed", "Release archive SHA-256 mismatch")
    return archive


def extract(archive, into):
    try:
        with tarfile.open(archive, "r:gz") as tar:
            members = tar.getmembers()
            for member in members:
                target = (into / member.name).resolve()
                if not target.is_relative_to(into):
                    raise Stop("not-changed", "The release archive contains a path outside its directory")
                if member.issym() or member.islnk() or not (member.isdir() or member.isreg()):
                    raise Stop("not-changed", "The release archive contains an unsupported entry")
            # Python 3.12 provides the hardened data filter; older Ubuntu images
            # get the equivalent path/link/type checks above.
            if hasattr(tarfile, "data_filter"):
                tar.extractall(into, filter="data")
            else:
                for member in members:
                    tar.extract(member, into)
    except Stop:
        raise
    except (tarfile.TarError, OSError) as error:
        raise Stop("not-changed", f"Unpacking the release failed: {error}")
    found = [p for p in into.iterdir()
             if p.is_dir() and not p.is_symlink() and (p / image.INVENTORY).is_file()]
    if len(found) != 1:
        raise Stop("not-changed", "The archive must hold exactly one Host release")
    return found[0]


def host_packages():
    """The packages host/install-host-dependencies.sh installs on the image builder (one list)."""
    block = (HERE / "install-host-dependencies.sh").read_text().split("--no-install-recommends", 1)[1]
    names = []
    for line in block.splitlines():
        names += line.replace("\\", " ").split()
        if not line.rstrip().endswith("\\"):
            break
    return names


def install_missing_packages(m):
    """Images built before a package joined the recipe lack it (0.1.146 Hosts lack Chromium's
    libasound2t64 and libgbm1). Installs what is missing together with the dependency upgrades APT
    needs for it (on 0.1.146: libdrm2 and libx11-6 updates), and refuses a plan that removes a package.
    Returns the installed and upgraded package names."""
    missing = [name for name in host_packages()
               if "install ok installed" not in m.run(["dpkg-query", "-W", "-f=${Status}", name]).stdout]
    if not missing:
        return {"installed": [], "upgraded": []}
    apt = ["env", "DEBIAN_FRONTEND=noninteractive", "apt-get", "-o", "DPkg::Lock::Timeout=180"]
    if m.run([*apt, "update"], timeout=600).returncode != 0:
        log("apt-get update reported errors; trying the install with the current lists")
    command = ["install", "-y", "--no-install-recommends", *missing]
    plan = must(m.run([*apt, "-s", *command], timeout=300), "Planning the package install")
    removed = re.findall(r"^Remv (\S+)", plan, re.M)
    if removed:
        raise Stop("not-changed", f"Installing {' '.join(missing)} would remove {' '.join(removed)}; "
                                  "nothing was installed")
    upgraded = re.findall(r"^Inst (\S+) \[", plan, re.M)
    log("Installing missing system packages: " + " ".join(missing)
        + (f" (upgrading {' '.join(upgraded)})" if upgraded else ""))
    must(m.run([*apt, *command], timeout=900), "Installing system packages")
    return {"installed": missing, "upgraded": upgraded}


def install_support(m, inventory):
    sshd = m.path(SSHD)
    before = sshd.read_text() if sshd.is_file() and not sshd.is_symlink() else None
    image.install_support(m.root, inventory)

    def put_back_sshd():
        if before is None:
            sshd.unlink(missing_ok=True)
        else:
            write_file(m.root, sshd, before, 0o644)

    if m.run(["sshd", "-t"]).returncode != 0:
        put_back_sshd()
        raise Stop("not-changed", "sshd rejected the Cindy SSH settings; they were put back")
    must(m.run(["systemctl", "daemon-reload"]), "Reloading systemd")
    # Applies to new SSH connections only; open sessions are kept. A running sshd that cannot reload
    # would keep the old settings, so the file goes back to match it.
    if m.run(["systemctl", "try-reload-or-restart", "ssh.service"]).returncode != 0:
        put_back_sshd()
        m.run(["systemctl", "try-reload-or-restart", "ssh.service"])
        raise Stop("not-changed", "Reloading sshd failed; the Cindy SSH settings were put back")
    must(m.run(["apparmor_parser", "-r", f"/etc/apparmor.d/cindy-host-chromium-{inventory}"]),
         "Loading the Chromium AppArmor profile")


METRICS_SERVICE = "cindy-cloud-metrics.service"


def ensure_metrics(m, config):
    """Installs the CPU, memory and disk reports and starts them on their current version; never raises.

    A masked service is left alone. An unchanged one is only started if it is not running: a restart would drop the
    samples it holds while the deployment cannot take them. The agent rereads metrics.json every minute."""
    try:
        if image.cloud_metrics.masked(m.root):
            return "masked"
        changed = image.cloud_metrics.install(m.root)
        if config is not None:
            image.cloud_metrics.write_config(m.root, config)
        if not changed:
            must(m.run(["systemctl", "start", METRICS_SERVICE]), "Starting the metrics service")
            return "current"
        must(m.run(["systemctl", "daemon-reload"]), "Reloading systemd")
        must(m.run(["systemctl", "restart", METRICS_SERVICE]), "Starting the metrics service")
        return "installed"
    except Exception as error:  # noqa: BLE001 - reported; the Host update stands either way
        return f"failed: {type(error).__name__}: {error}"


def check_chromium(m, inventory):
    result = m.user(["/usr/local/lib/cindy-cloud-host/check-chromium", inventory], timeout=120)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()[-300:]
        raise Stop("not-changed", f"The new release's sandboxed Chromium check failed: {detail}")


def prepare(m, source, archive_sha256, inventory, edition, arch, origin=None, allow_downgrade=False, size=None):
    cache = m.path(CACHE)
    shutil.rmtree(cache, ignore_errors=True)
    cache.mkdir(parents=True, mode=0o700)
    try:
        if size is not None:
            # Known up front: a machine without room is told before anything is downloaded.
            require_space(m, 4 * size, "download and unpack the release")
        log("Downloading and checking the release")
        archive = fetch(source, archive_sha256, cache, size)
        require_space(m, 4 * archive.stat().st_size, "unpack the release")
        staging = cache / "unpacked"
        staging.mkdir()
        release = extract(archive, staging)
        # The release itself says which version it is, whatever the caller named.
        try:
            offered = json.loads((release / "release.json").read_text()).get("version")
        except (OSError, ValueError, AttributeError):
            offered = None
        if origin and not allow_downgrade and newer_running(origin.get("version"), offered):
            result = newer_running_result(origin, offered)
            raise Stop(result["result"], result["message"], **{"from": origin, "to": origin})
        require_space(m, tree_size(release) + tree_size(m.path(DATA)) + GIB,
                      "install the release and back up the Host data")
        log("Installing the release next to the running one")
        try:
            image.install_release(release, m.root, inventory, edition, arch)
        except ValueError as error:
            raise Stop("not-changed", f"The release failed verification: {error}")
    finally:
        shutil.rmtree(cache, ignore_errors=True)
    log("Installing the image support files and checking sandboxed Chromium")
    packages = install_missing_packages(m)
    install_support(m, inventory)
    check_chromium(m, inventory)
    return packages


# ---- switching ----------------------------------------------------------------------------------

def log_marks(m, edition):
    logs = m.path(DATA) / edition / "logs"
    return {p.name: p.stat().st_size for p in logs.glob("main-*.log")} if logs.is_dir() else {}


def came_online(m, edition, marks):
    logs = m.path(DATA) / edition / "logs"
    for path in sorted(logs.glob("main-*.log")) if logs.is_dir() else ():
        with path.open("rb") as stream:
            stream.seek(marks.get(path.name, 0))
            if ONLINE in stream.read():
                return True
    return False


def main_pid(m):
    return m.user_systemctl("show", "-p", "MainPID", "--value", SERVICE).stdout.strip()


def healthy(m, inventory, edition, marks):
    """The service stays up, its runtime is ready and it came back online on Device Link."""
    deadline = m.clock() + HEALTH_TIMEOUT
    while m.clock() < deadline:
        m.sleep(5)
        if m.user_systemctl("is-active", SERVICE).stdout.strip() != "active":
            continue
        if not came_online(m, edition, marks):
            continue
        status = m.user([f"/opt/cindy-cloud-host/{inventory}/cindy-host", "status", "--json"], timeout=30)
        try:
            state = json.loads(status.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            continue
        runtime = state.get("runtime") if isinstance(state.get("runtime"), dict) else {}
        if state.get("running") is not True or runtime.get("state", "ready") != "ready":
            continue
        pid = main_pid(m)
        m.sleep(STEADY_SECONDS)
        if m.user_systemctl("is-active", SERVICE).stdout.strip() == "active" and main_pid(m) == pid:
            return True
    return False


def start_host(m):
    must(m.user_systemctl("daemon-reload"), "Reloading the Host service")
    must(m.user_systemctl("start", "--no-block", SERVICE), "Starting the Host")


def stop_host(m):
    must(m.user_systemctl("stop", SERVICE, timeout=180), "Stopping the Host")


def copy_tree(m, source, dest):
    # cp -a keeps the service user's ownership and modes.
    must(m.run(["cp", "-a", "--", source, dest], timeout=1800), f"Copying {source}")


def new_backup_dir(m, label):
    base = m.path(BACKUPS)
    base.mkdir(parents=True, exist_ok=True)
    base.chmod(0o700)
    return Path(tempfile.mkdtemp(prefix=f"{stamp()}-{label}-", dir=base))


def save_state(m, **state):
    write_file(m.root, m.path(STATE), json.dumps(state, indent=1) + "\n", 0o600)


def load_state(m):
    path = m.path(STATE)
    return json.loads(path.read_text()) if path.is_file() else {}


def put_back(m, inventory, unit_content, backup, edition, aside_label, runner_backup=None):
    """Starts `inventory` again with the given unit, restoring the data saved in `backup` if any.
    Changes nothing unless the Host has stopped; the recorded update then stays for --rollback."""
    if m.user_systemctl("stop", SERVICE, timeout=180).returncode != 0:
        raise Stop("failed", "Could not stop the Host to put the previous release back; nothing was "
                             "restored and the update stays recorded for --rollback")
    data = m.path(DATA)
    if backup is not None and (backup / "CindyHost").is_dir():
        aside = new_backup_dir(m, aside_label)
        if data.exists():
            shutil.move(str(data), str(aside / "CindyHost"))
        copy_tree(m, backup / "CindyHost", data)
    if runner_backup is not None:
        restore_runner(m, runner_backup)
    write_file(m.root, m.path(UNIT), unit_content.decode(), 0o644)
    marks = log_marks(m, edition)
    start_host(m)
    return healthy(m, inventory, edition, marks)


def prune(m, keep_releases, keep_backup):
    for entry in m.path(RELEASES).iterdir():
        if entry.name in keep_releases or not DIGEST.fullmatch(entry.name) or entry.is_symlink():
            continue
        profile = m.path("etc/apparmor.d") / f"cindy-host-chromium-{entry.name}"
        if profile.is_file():
            m.run(["apparmor_parser", "-R", f"/etc/apparmor.d/{profile.name}"])
            profile.unlink()
        shutil.rmtree(entry)
    backups = sorted(p for p in m.path(BACKUPS).iterdir() if p.is_dir()) if m.path(BACKUPS).is_dir() else []
    for old in backups[:-KEPT_BACKUPS]:
        if str(old.relative_to(m.root)) != keep_backup:
            shutil.rmtree(old)


def update(m, source, archive_sha256, inventory, force, edition=None, arch=None, version=None,
           allow_downgrade=False, archive_size=None, unattended=False):
    if not DIGEST.fullmatch(archive_sha256) or not DIGEST.fullmatch(inventory):
        raise Stop("not-changed", "Invalid SHA-256")
    if load_state(m).get("phase") == "switching":
        raise Stop("not-changed", "An earlier update did not finish; run with --rollback first")
    current, unit_content = running_release(m)
    meta = release_metadata(m, current)
    edition, arch = edition or meta.get("region"), arch or meta.get("arch")
    origin = {"version": meta.get("version"), "inventory": current}
    if inventory == current:
        return {"result": "already-current", "message": "The Host already runs this release",
                "from": origin, "to": origin}
    # A caller that names the offered version lets a newer Host skip the download altogether.
    if version and not allow_downgrade and newer_running(origin["version"], version):
        return newer_running_result(origin, version)
    data = m.path(DATA)
    if data.is_symlink() or (data.exists() and not data.is_dir()):
        # cp -a would back up the link, not the data it points to.
        raise Stop("not-changed", "~/.config/CindyHost is not a plain directory; it cannot be backed up")
    refuse_if_busy(m, force, meta.get("region"), unattended, origin)
    try:
        packages = prepare(m, source, archive_sha256, inventory, edition, arch, origin, allow_downgrade, archive_size)
    except (RuntimeError, OSError, ValueError) as error:
        raise Stop("not-changed", str(error))
    target = describe(m, inventory)
    refuse_if_busy(m, force, meta.get("region"), unattended, origin)

    log(f"Switching the Host from {origin['version']} to {target['version']}")
    dual_region = b"ExecStart=/usr/local/lib/cindy-cloud-host/run serve" in unit_content
    runner_path = m.path(RUNNER)
    if dual_region and (runner_path.is_symlink() or not runner_path.is_file()):
        raise Stop("not-changed", "The dual-region Host runner is missing")
    runner_before = runner_path.read_bytes() if dual_region else None
    try:
        backup = new_backup_dir(m, current[:12])
        (backup / "cindy-cloud-host.service").write_bytes(unit_content)
        if runner_before is not None:
            (backup / RUNNER_BACKUP).write_bytes(runner_before)
        relative = str(backup.relative_to(m.root))
        # Recorded before the Host stops: if this run is killed from here on, --rollback restarts the
        # previous release, restoring the data only once the backup is complete.
        switching = dict(phase="switching", previous=current, current=inventory, backup=relative)
        save_state(m, **switching, backupComplete=False)
    except OSError as error:
        raise Stop("not-changed", f"Could not prepare the backup: {error}")
    failure = None
    runner_changed = False
    try:
        stop_host(m)
        # Taken once the old Host has stopped, so only the new release's lines can show it online.
        marks = log_marks(m, edition)
        if data.exists():
            copy_tree(m, data, backup / "CindyHost")
        save_state(m, **switching, backupComplete=True)
        if dual_region:
            switch_runner(m, edition, inventory)
            runner_changed = True
        write_file(m.root, m.path(UNIT), image.unit_text(inventory, dual_region), 0o644)
        start_host(m)
        log("Waiting for the new Host to come back online")
        if not healthy(m, inventory, edition, marks):
            failure = "the new release did not come back online"
    except Exception as error:  # noqa: BLE001 - whatever failed, the previous release goes back
        failure = str(error)

    if failure is None:
        save_state(m, phase="done", previous=current, current=inventory, backup=relative,
                   backupComplete=True)
        report = {"result": "updated", "message": "The Host runs the new release", "from": origin,
                  "to": target, "installedPackages": packages["installed"],
                  "upgradedPackages": packages["upgraded"]}
        try:
            prune(m, {current, inventory}, relative)
        except Exception as error:  # noqa: BLE001 - a failed cleanup never undoes a healthy update
            report["cleanup"] = f"Removing old releases or backups failed: {error}"
        return report

    log(f"Putting the previous release back: {failure}")
    # The data needs restoring only if the new release may have started; the backup is complete by then.
    switched = m.path(UNIT).read_bytes() != unit_content or runner_changed
    back = put_back(
        m, current, unit_content, backup if switched else None, edition, "failed",
        backup if dual_region else None,
    )
    save_state(m, phase="rolled-back", previous=None, current=current, backup=None)
    if back:
        raise Stop("rolled-back", f"Update failed ({failure}); the previous release and data are back",
                   **{"from": origin, "to": target})
    raise Stop("failed", f"Update failed ({failure}) and the previous release did not come back online",
               **{"from": origin, "to": target})


def rollback(m, force):
    state = load_state(m)
    previous, backup = state.get("previous"), state.get("backup")
    if state.get("phase") not in ("done", "switching") or not previous or not backup:
        raise Stop("not-changed", "There is no update to roll back")
    backup = m.path(backup)
    saved_unit = backup / "cindy-cloud-host.service"
    if not m.path(RELEASES).joinpath(previous, "cindy-host").is_file() or not saved_unit.is_file():
        raise Stop("not-changed", "The previous release or its backup is gone")
    edition = release_metadata(m, previous).get("region")
    refuse_if_busy(m, force, edition)
    target = describe(m, previous)
    log(f"Rolling back to {target['version']}; data since the update is kept aside")
    # An update interrupted while backing up never switched the service or touched the data.
    restore = backup if state.get("backupComplete", True) else None
    runner_backup = backup if (backup / RUNNER_BACKUP).is_file() else None
    back = put_back(m, previous, saved_unit.read_bytes(), restore, edition, "replaced", runner_backup)
    save_state(m, phase="rolled-back", previous=None, current=previous, backup=None)
    if not back:
        raise Stop("failed", "The previous release did not come back online", to=target)
    return {"result": "rolled-back-on-request", "message": "The Host runs the previous release",
            "to": target}


def acquire_lock(m):
    path = m.path(LOCK)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        raise Stop("in-progress", "Another Host update is running")
    return handle


def main(argv=None, machine=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--archive", help="HTTPS URL or local path of the release .tar.gz")
    parser.add_argument("--archive-sha256")
    parser.add_argument("--inventory-sha256", help="SHA-256 of SHA256SUMS.json in the release")
    parser.add_argument("--edition", choices=["cn", "global"], help="default: the running release's")
    parser.add_argument("--arch", choices=["x64", "arm64"], help="default: the running release's")
    parser.add_argument("--archive-size", type=int,
                        help="size of the archive in bytes; the download stops once it passes it")
    parser.add_argument("--version", help="version of the offered release; a newer running Host skips the download")
    parser.add_argument("--allow-downgrade", action="store_true",
                        help="install the release even when the running one is newer")
    when = parser.add_mutually_exclusive_group()
    when.add_argument("--force", action="store_true", help="stop the Host even while it runs a task")
    when.add_argument("--unattended", action="store_true",
                      help="nobody asked for this update: go ahead only when the Host answers that it is online and idle")
    parser.add_argument("--rollback", action="store_true", help="return to the release before the last update")
    parser.add_argument("--metrics-config", help="the deployment's metrics.json for the CPU, memory and disk reports")
    args = parser.parse_args(argv)
    if args.archive_size is not None and args.archive_size <= 0:
        parser.error("--archive-size must be a positive number of bytes")
    if not args.rollback and not (args.archive and args.archive_sha256 and args.inventory_sha256):
        parser.error("--archive, --archive-sha256 and --inventory-sha256 are required")
    if args.metrics_config is not None and image.cloud_metrics.parse_config(args.metrics_config) is None:
        parser.error("--metrics-config is not a valid metrics configuration")
    if machine is None:
        if os.geteuid() != 0:
            parser.error("Run as root on the cloud computer")
        if sys.version_info < (3, 12):
            parser.error("Needs Python 3.12 (Ubuntu 24.04)")
        os.environ["PATH"] = SAFE_PATH
        os.umask(0o022)
    m = machine or Machine()
    report = {"script": os.environ.get("CINDY_IMAGE_COMMIT") or None}
    try:
        lock = acquire_lock(m)
        try:
            if args.rollback:
                report.update(rollback(m, args.force))
            else:
                try:
                    report.update(update(m, args.archive, args.archive_sha256, args.inventory_sha256,
                                         args.force, args.edition, args.arch, args.version, args.allow_downgrade,
                                         args.archive_size, args.unattended))
                finally:
                    report["metrics"] = ensure_metrics(m, args.metrics_config)
        finally:
            lock.close()
    except Stop as stop:
        report.update(result=stop.result, message=str(stop), **stop.extra)
    except Exception as error:  # noqa: BLE001 - reported, and the machine needs a person
        report.update(result="failed", message=f"{type(error).__name__}: {error}")
    print("CINDY_HOST_UPDATE_RESULT " + json.dumps(report, ensure_ascii=False), flush=True)
    return EXIT[report["result"]]


if __name__ == "__main__":
    sys.exit(main())
