"""Seal a mounted, unbooted Ubuntu image for delivery. Never operates on the running root."""

from argparse import ArgumentParser
from pathlib import Path
import json
import os
import re
import shutil

REGIONS = ("cn", "global")
# What Cindy's install-user.sh keeps in an installation prefix. User data lives elsewhere.
USER_INSTALL_ENTRIES = {".cindy-user-install", ".install.lock", "releases", "current", "previous", "launch"}
USER_RELEASE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+([+-][A-Za-z0-9.-]+)?-[a-f0-9]{64}(-[A-Za-z0-9]{8})?")
REMOVAL_SERVICE = "etc/systemd/system/cindy-cloud-remove-unselected.service"
REMOVAL_TIMER = "cindy-cloud-remove-unselected.timer"
HOST_RELEASE = re.compile(r"^  (cn|global)\) release=/opt/cindy-cloud-host/([a-f0-9]{64}) ;;$", re.M)
# common/cloud_metrics.py: the service, and where it keeps the AWS signing key each machine creates for itself.
METRICS_AGENT = "usr/local/lib/cindy-cloud-metrics/agent"
METRICS_UNIT = "cindy-cloud-metrics.service"
METRICS_STATE = "var/lib/cindy-cloud-metrics"


def check_user_installs(owner):
    """Desktop images carry both regions' releases for activation to choose from, and nothing else."""
    opt = owner / ".local/opt"
    if opt.is_symlink() or not opt.is_dir():
        raise ValueError("Cindy user installations missing")
    stray = sorted(
        entry.name
        for entry in opt.iterdir()
        if entry.name.startswith("cindy") and entry.name not in ("cindy-cn", "cindy-global")
    )
    if stray:
        raise ValueError("Unexpected Cindy installation: " + ", ".join(stray))
    uid = owner.stat().st_uid
    for region in REGIONS:
        prefix = opt / ("cindy-" + region)

        def refuse(problem):
            raise ValueError(f"Cindy {region} user installation {problem}")

        if prefix.is_symlink() or not prefix.is_dir():
            refuse("missing")
        names = {entry.name for entry in prefix.iterdir()}
        if not names <= USER_INSTALL_ENTRIES:
            refuse("holds more than releases: " + ", ".join(sorted(names - USER_INSTALL_ENTRIES)))
        marker, releases, launch = (prefix / name for name in (".cindy-user-install", "releases", "launch"))
        if marker.is_symlink() or not marker.is_file() or marker.read_text() != f"cindy-user-install-v1:{region}\n":
            refuse("has no matching marker")
        if releases.is_symlink() or not releases.is_dir() or launch.is_symlink() or not launch.is_file():
            refuse("is incomplete")
        lock = prefix / ".install.lock"
        if lock.is_symlink() or (lock.exists() and not lock.is_file()):
            refuse("has an unexpected lock")
        installed = set()
        for entry in releases.iterdir():
            if entry.is_symlink() or not entry.is_dir() or not USER_RELEASE.fullmatch(entry.name):
                refuse("holds more than releases: releases/" + entry.name)
            installed.add(entry.name)
        for name in ("current", "previous"):
            link = prefix / name
            if name == "previous" and not link.is_symlink() and not link.exists():
                continue
            target = os.readlink(link) if link.is_symlink() else ""
            if not target.startswith("releases/") or target[len("releases/"):] not in installed:
                refuse(f"has an invalid {name} release")
        info = prefix / "current/resources/linux-build-info"
        inside = info.is_file() and info.resolve().is_relative_to(releases.resolve())
        build = info.read_text().splitlines() if inside else []
        if len(build) != 5 or build[0] != "cindy-linux-v1" or build[3] != region:
            refuse(f"is not a {region} release")
        if any(path.lstat().st_uid != uid for path in (prefix, marker, releases)):
            refuse("is not owned by the desktop user")


def check_removal(root, checked, owner, releases):
    """The unused region's release is removed only on each machine, after its first cloud sign-in
    (common/unselected_release.py), so the image keeps both."""
    service = checked(REMOVAL_SERVICE)
    expected = (
        f"ExecStart=/usr/bin/python3 /usr/local/lib/cindy-cloud/remove-unselected "
        f"{owner} {releases['cn']} {releases['global']}\n"
    )
    # The timer is enabled by a link, the only link checked here.
    wants = root / "etc/systemd/system/timers.target.wants" / REMOVAL_TIMER
    if wants.parent.resolve() != wants.parent:
        raise ValueError("Unexpected image link: " + str(wants.parent.relative_to(root)))
    if (
        not checked("usr/local/lib/cindy-cloud/remove-unselected").is_file()
        or not service.is_file()
        or expected not in service.read_text()
        or not checked("etc/systemd/system/" + REMOVAL_TIMER).is_file()
        or not wants.is_symlink()
        or os.readlink(wants) != "/etc/systemd/system/" + REMOVAL_TIMER
    ):
        raise ValueError("The unused region's release removal is not installed for both releases")


# What sshd must end up using, for every login. A certificate from a cloud's user CA (Lightsail's
# browser SSH) would otherwise get past the owner's keys.
OWNER_SSH = {
    "authorizedkeysfile": ".ssh/cindy-owner-authorized-keys",
    "trustedusercakeys": "none",
}
SSHD_SETTING = re.compile(r"(\S+?)(?:\s*=\s*|\s+)(.*)$")


def _sshd_settings(path):
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            match = SSHD_SETTING.match(line)
            key, value = (match.group(1), match.group(2).strip()) if match else (line, "")
            yield key.lower(), value


def _verify_owner_ssh(root, checked):
    """Reads the image's sshd configuration the way sshd does: the first value of a setting wins,
    Include expands in place in name order, and a setting under Match applies only to some logins."""
    effective = {}

    def read(name, conditional, depth):
        if depth > 8:
            raise ValueError("sshd configuration includes nest too deeply")
        path = checked(name)
        if not path.is_file():
            raise ValueError("sshd must accept only the owner's keys, and no user CA, before sealing")
        for key, value in _sshd_settings(path):
            if key == "match":
                conditional = True
            elif key == "include":
                for pattern in value.split():
                    pattern = pattern.strip('"')
                    pattern = pattern[1:] if pattern.startswith("/") else "etc/ssh/" + pattern
                    for found in sorted(root.glob(pattern)):
                        read(str(found.relative_to(root)), conditional, depth + 1)
            elif key in OWNER_SSH:
                if conditional:
                    raise ValueError(f"sshd sets {key} under Match; it must hold for every login")
                effective.setdefault(key, value.strip('"'))

    read("etc/ssh/sshd_config", False, 0)
    if (
        effective.get("authorizedkeysfile") != OWNER_SSH["authorizedkeysfile"]
        or effective.get("trustedusercakeys", "").lower() != OWNER_SSH["trustedusercakeys"]
    ):
        raise ValueError("sshd must accept only the owner's keys, and no user CA, before sealing")


def _verify_host_baseline(root, checked):
    shadow = checked("etc/shadow")
    if not shadow.is_file():
        raise ValueError("ubuntu password must be disabled (*) before sealing")
    ubuntu_hash = None
    for line in shadow.read_text().splitlines():
        if line.startswith("ubuntu:"):
            parts = line.split(":")
            if len(parts) >= 2:
                ubuntu_hash = parts[1]
            break
    if ubuntu_hash != "*":
        raise ValueError("ubuntu password must be disabled (*) before sealing")

    ufw_conf = checked("etc/ufw/ufw.conf")
    if not ufw_conf.is_file() or not re.search(r"^ENABLED=yes\s*$", ufw_conf.read_text(), re.M):
        raise ValueError("ufw must be enabled in etc/ufw/ufw.conf before sealing")

    ufw_default = checked("etc/default/ufw")
    default_text = ufw_default.read_text() if ufw_default.is_file() else ""
    if not (
        re.search(r'^DEFAULT_INPUT_POLICY="?DROP"?\s*$', default_text, re.M)
        and re.search(r'^DEFAULT_OUTPUT_POLICY="?ACCEPT"?\s*$', default_text, re.M)
    ):
        raise ValueError("ufw default policy must deny incoming and allow outgoing")

    for name, chain in (("user.rules", "ufw-user-input"), ("user6.rules", "ufw6-user-input")):
        rules = checked(f"etc/ufw/{name}")
        incoming = []
        if rules.is_file():
            for line in rules.read_text().splitlines():
                fields = line.split()
                if fields and re.fullmatch(r"\[\d+:\d+\]", fields[0]):
                    fields = fields[1:]
                if len(fields) >= 2 and fields[0].startswith("-") and fields[1] in (chain, "INPUT"):
                    incoming.append(fields)
        if incoming != [["-A", chain, "-p", "tcp", "--dport", "22", "-j", "ACCEPT"]]:
            raise ValueError(f"ufw must allow only inbound TCP 22 in etc/ufw/{name} before sealing")

    ufw_want = root / "etc/systemd/system/multi-user.target.wants/ufw.service"
    parent = ufw_want.parent
    while not parent.exists():
        parent = parent.parent
    if parent.resolve() != parent or not ufw_want.is_relative_to(root):
        raise ValueError("Unexpected systemd wants directory")
    if not ufw_want.is_symlink() or os.readlink(ufw_want) not in (
        "/lib/systemd/system/ufw.service",
        "/usr/lib/systemd/system/ufw.service",
    ):
        raise ValueError("ufw.service must be enabled before sealing")

    for name, forward_chain in (("after.rules", "ufw-user-forward"), ("after6.rules", "ufw6-user-forward")):
        after_rules = checked(f"etc/ufw/{name}")
        text = after_rules.read_text() if after_rules.is_file() else ""
        lines = [line.strip() for line in text.splitlines()]
        declared = f":{forward_chain} - [0:0]"
        jump = f"-A DOCKER-USER -j {forward_chain}"
        if (
            declared not in lines
            or jump not in lines
            or "-A DOCKER-USER -j DROP" not in lines
            or lines.index(declared) > lines.index(jump)
            or lines.index(jump) > lines.index("-A DOCKER-USER -j DROP")
        ):
            raise ValueError(f"ufw DOCKER-USER deny policy missing in etc/ufw/{name} before sealing")

    docker_want = root / "etc/systemd/system/multi-user.target.wants/docker.service"
    docker_daemon = checked("etc/docker/daemon.json")
    if docker_want.is_symlink() or docker_daemon.exists():
        if not docker_daemon.is_file():
            raise ValueError("etc/docker/daemon.json must bind Docker to 127.0.0.1 before sealing")
        try:
            daemon_cfg = json.loads(docker_daemon.read_text())
        except json.JSONDecodeError as exc:
            raise ValueError("etc/docker/daemon.json is not valid JSON") from exc
        if not isinstance(daemon_cfg, dict) or daemon_cfg.get("ip") != "127.0.0.1":
            raise ValueError("etc/docker/daemon.json must set \"ip\": \"127.0.0.1\" before sealing")


def _verify_metrics(root, checked):
    """The CPU, memory and disk reports are installed and enabled, and no machine's signing key came along."""
    unit = checked("etc/systemd/system/" + METRICS_UNIT)
    if not checked(METRICS_AGENT).is_file() or not unit.is_file():
        raise ValueError("Cloud metrics service missing")
    link = root / "etc/systemd/system/multi-user.target.wants" / METRICS_UNIT
    if link.parent.resolve() != link.parent:
        raise ValueError("Unexpected image link: " + str(link.parent.relative_to(root)))
    if not link.is_symlink() or os.readlink(link) != "/etc/systemd/system/" + METRICS_UNIT:
        raise ValueError("Cloud metrics service is not enabled")
    state = checked(METRICS_STATE)
    if state.exists() and (not state.is_dir() or any(state.iterdir())):
        raise ValueError("Cloud metrics signing key is present in builder")


def seal(root):
    root = root.resolve(strict=True)
    if root == Path("/"):
        raise ValueError("An offline image root is required")

    def checked(name):
        path = root / name
        if path.parent.resolve() != path.parent or path.is_symlink():
            raise ValueError("Unexpected image link: " + name)
        return path

    host = checked("etc/systemd/user/cindy-cloud-host.service").is_file()
    desktop = checked("etc/systemd/user/cindy-cloud-desktop.service").is_file()
    if not host and not desktop:
        raise ValueError("Prepared cloud runtime missing")
    # The region comes from each machine's provisioning; the image serves both.
    if checked("etc/cindy-cloud/region").exists():
        raise ValueError("Provisioned region is present in builder")
    if not checked("usr/local/lib/cindy-cloud/region").is_file():
        raise ValueError("Region reader missing")
    _verify_host_baseline(root, checked)
    _verify_owner_ssh(root, checked)
    _verify_metrics(root, checked)
    owner = checked("home/ubuntu")
    for name in (
        ".local/share/keyrings",
        ".local/state/cindy-cloud",
        ".local/state/cindy-cloud-desktop",
        ".local/state/cindy-cloud-host",
        ".cindy",
        ".config/Cindy",
        ".config/CindyDev",
        ".config/CindyGlobal",
        ".config/google-chrome",
        ".config/systemd/user/cindy-keepalive.service",
        ".cache/google-chrome",
        ".docker/config.json",
        ".config/gh",
        ".pki/nssdb",
        ".mozilla/firefox",
        "snap/firefox",
        ".ssh/cindy-owner-authorized-keys",
        ".ssh/cindy-owner-authorized-keys.held",
    ):
        if checked(str(owner.relative_to(root) / name)).exists():
            raise ValueError("User or enrollment material present in builder: " + name)
    # docker and gh are installed for root too; an authenticated builder leaves credentials there.
    root_owner = checked("root")
    for name in (".docker/config.json", ".config/gh"):
        if checked(str(root_owner.relative_to(root) / name)).exists():
            raise ValueError("Root credentials present in builder: " + name)
    # Any Cindy profile, and desktop entries activation registers for the selected region only.
    for pattern in (".config/Cindy*", ".local/share/applications/com.xd.cindy.user.*"):
        found = sorted(owner.glob(pattern))
        if found:
            raise ValueError(
                "User or enrollment material present in builder: " + str(found[0].relative_to(owner))
            )
    if desktop and not checked("usr/local/lib/cindy-cloud-desktop/system-package").exists():
        check_user_installs(owner)
        check_removal(
            root, checked, "ubuntu", {region: f"/home/ubuntu/.local/opt/cindy-{region}" for region in REGIONS}
        )
    if host:
        unit = checked("etc/systemd/user/cindy-cloud-host.service").read_text()
        runner = checked("usr/local/lib/cindy-cloud-host/run")
        if "ExecStart=/usr/local/lib/cindy-cloud-host/run serve\n" not in unit or not runner.is_file():
            raise ValueError("Host does not select the provisioned region's release")
        releases = dict(HOST_RELEASE.findall(runner.read_text()))
        if set(releases) != set(REGIONS) or releases["cn"] == releases["global"]:
            raise ValueError("Host image needs a cn and a global release")
        for region, digest in releases.items():
            metadata = checked("opt/cindy-cloud-host/" + digest) / "release.json"
            if not metadata.is_file() or json.loads(metadata.read_text()).get("region") != region:
                raise ValueError(f"Host {region} release missing")
        check_removal(
            root, checked, "root", {region: f"/opt/cindy-cloud-host/{digest}" for region, digest in releases.items()}
        )
    identity_dir = checked("etc/cindy-cloud")
    host_name_dir = checked("etc/cindy-cloud-host")
    if checked("etc/cindy-cloud-host/device-name.env").exists() or any(
        host_name_dir.glob(".device-name.*")
    ):
        raise ValueError("Per-machine Host device name is present in builder")
    snap_state = checked("var/lib/snapd/state.json")
    snap_keys = checked("var/lib/snapd/device/private-keys-v1")
    if snap_state.is_file():
        auth = json.loads(snap_state.read_text()).get("data", {}).get("auth", {})
        device = auth.get("device", {})
        if auth.get("users") or any(device.get(k) for k in ("key-id", "serial", "session-macaroon")):
            raise ValueError("Snap account or device registration is present")
    if snap_keys.exists() and any(snap_keys.iterdir()):
        raise ValueError("Snap device private keys are present")
    if identity_dir.exists() and any(
        entry.name.startswith((".instance-key.", ".enroll.", ".metrics.json."))
        or entry.name in ("instance-key.pem", "enrollment.json", "metrics.json")
        for entry in identity_dir.iterdir()
    ):
        raise ValueError("Guest enrollment is present")
    removals = [
        checked("root/.ssh/authorized_keys"),
        checked("home/ubuntu/.ssh/authorized_keys"),
        checked("var/lib/systemd/random-seed"),
        checked("var/log/cloud-init.log"),
        checked("var/log/cloud-init-output.log"),
        # Each clone selects its region and installs the newest Cindy on its own first boot
        # (desktop/install-desktop.sh).
        checked("var/lib/cindy-cloud-desktop/region.selected"),
        checked("var/lib/cindy-cloud-desktop/update.done"),
        # Each clone removes its unused region's release after its own first sign-in.
        checked("var/lib/cindy-cloud/unselected-removed"),
        # Each clone generates its own Docker Engine ID on first startup (modern Moby stores
        # it in /var/lib/docker/engine-id; legacy versions used /etc/docker/key.json).
        checked("var/lib/docker/engine-id"),
        checked("etc/docker/key.json"),
    ]
    removals.extend(
        checked(str(p.relative_to(root)))
        for p in checked("etc/ssh").glob("ssh_host_*_key*")
    )
    removals.extend(
        checked(str(p.relative_to(root)))
        for p in checked("etc/ufw").glob("*.rules.[0-9]*_[0-9]*")
    )
    machine_id = checked("etc/machine-id")
    dbus_id = root / "var/lib/dbus/machine-id"
    if dbus_id.parent.resolve() != dbus_id.parent:
        raise ValueError("Unexpected D-Bus directory")
    dbus_link = dbus_id.is_symlink()
    if dbus_link and os.readlink(dbus_id) not in (
        "/etc/machine-id",
        "../../../etc/machine-id",
    ):
        raise ValueError("Unexpected D-Bus machine-id link")
    cloud = checked("var/lib/cloud")
    for path in removals:
        path.unlink(missing_ok=True)
    if not dbus_link:
        dbus_id.unlink(missing_ok=True)
    if cloud.exists():
        shutil.rmtree(cloud)
    machine_id.write_text("uninitialized\n")


if __name__ == "__main__":
    p = ArgumentParser(description=__doc__)
    p.add_argument("--offline-root", required=True, type=Path)
    image = p.parse_args().offline_root.resolve(strict=True)
    if not image.is_mount() or image == Path("/"):
        p.error("Mount the powered-off clean builder image on a separate filesystem")
    seal(image)
