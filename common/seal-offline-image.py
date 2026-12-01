"""Seal a mounted, unbooted Ubuntu image for delivery. Never operates on the running root."""

from argparse import ArgumentParser
from pathlib import Path
import json
import os
import re
import shutil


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


def seal(root):
    root = root.resolve(strict=True)
    if root == Path("/"):
        raise ValueError("An offline image root is required")

    def checked(name):
        path = root / name
        if path.parent.resolve() != path.parent or path.is_symlink():
            raise ValueError("Unexpected image link: " + name)
        return path

    if (
        not checked("etc/systemd/user/cindy-cloud-host.service").is_file()
        and not checked("etc/systemd/user/cindy-cloud-desktop.service").is_file()
    ):
        raise ValueError("Prepared cloud runtime missing")
    _verify_host_baseline(root, checked)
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
        entry.name.startswith((".instance-key.", ".enroll."))
        or entry.name in ("instance-key.pem", "enrollment.json")
        for entry in identity_dir.iterdir()
    ):
        raise ValueError("Guest enrollment is present")
    removals = [
        checked("root/.ssh/authorized_keys"),
        checked("home/ubuntu/.ssh/authorized_keys"),
        checked("var/lib/systemd/random-seed"),
        checked("var/log/cloud-init.log"),
        checked("var/log/cloud-init-output.log"),
        # Each clone installs the newest Cindy on its own first boot (desktop/install-desktop.sh).
        checked("var/lib/cindy-cloud-desktop/update.done"),
        # Each clone generates its own Docker Engine ID on first startup.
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
