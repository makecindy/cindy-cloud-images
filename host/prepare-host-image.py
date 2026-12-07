#!/usr/bin/env python3
"""Install a pinned, clean Cindy Host Linux release into an offline image root."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import sys

# Shipped next to this script on the builder; common/ in the repository.
for _dir in (Path(__file__).resolve().parent, Path(__file__).resolve().parent.parent / "common"):
    if (_dir / "ssh_access_gate.py").is_file():
        sys.path.insert(0, str(_dir))
        break
import ssh_access_gate  # noqa: E402

CHROMIUM_ENTRY = "resources/chromium/chrome"
INVENTORY = "SHA256SUMS.json"


def require_root_protected(root, path):
    """The userns exception must never attach to a service-writable path."""
    for part in (path, *path.parents):
        if not part.is_relative_to(root):
            break
        if not part.exists() and not part.is_symlink():
            continue
        info = part.lstat()
        if info.st_uid != 0 or info.st_mode & 0o022 or stat.S_ISLNK(info.st_mode):
            raise ValueError("Chromium image paths must be root-owned and not writable by the service user")


def digest(path):
    with path.open("rb") as stream:
        result = hashlib.sha256()
        while chunk := stream.read(1024 * 1024):
            result.update(chunk)
        return result.hexdigest()


def install(release, root, expected, edition, arch):
    unit = root / "etc/systemd/user/cindy-cloud-host.service"
    if unit.resolve() != unit or not unit.is_relative_to(root):
        raise ValueError("Unexpected link in image root")
    install_release(release, root, expected, edition, arch)
    install_support(root, expected)
    unit.parent.mkdir(parents=True, exist_ok=True)
    content = unit_text(expected)
    if unit.exists() and unit.read_text() != content:
        raise ValueError("A different Host release is already installed")
    if not unit.exists():
        with unit.open("x") as out:
            out.write(content)


def install_release(release, root, expected, edition, arch):
    """Copies the pinned release to /opt/cindy-cloud-host/<inventory digest>, checking every file.

    Also used by update-host.py on a running machine, where root is /."""
    manifest = release / INVENTORY
    if (
        not re.fullmatch(r"[a-f0-9]{64}", expected)
        or manifest.is_symlink()
        or digest(manifest) != expected
    ):
        raise ValueError("Release inventory digest mismatch")
    inventory = json.loads(manifest.read_text())
    required = {"release.json", "cindy-host", "bin/host.mjs", "bin/node", CHROMIUM_ENTRY}
    if not isinstance(inventory, dict) or not required <= inventory.keys() or INVENTORY in inventory:
        raise ValueError("Incomplete Host release")
    base = root / "opt/cindy-cloud-host"
    if base.resolve() != base or not base.is_relative_to(root):
        raise ValueError("Unexpected link in image root")
    require_root_protected(root, base)
    base.mkdir(parents=True, exist_ok=True)
    target = base / expected
    with tempfile.TemporaryDirectory(dir=base) as temporary:
        stage = Path(temporary) / "release"
        stage.mkdir()
        for name, checksum in inventory.items():
            parts = name.split("/")
            if any(part in ("", ".", "..") for part in parts) or not re.fullmatch(
                r"[a-f0-9]{64}", checksum
            ):
                raise ValueError("Invalid release inventory")
            origin = release / name
            if not origin.is_file() or any(
                path.is_symlink()
                for path in [origin, *origin.parents]
                if path.is_relative_to(release)
            ):
                raise ValueError("Unexpected link or special file in Host release")
            dest = stage / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            with origin.open("rb") as source, dest.open("xb") as out:
                while chunk := source.read(1024 * 1024):
                    out.write(chunk)
            if digest(dest) != checksum:
                raise ValueError("Host release file digest mismatch")
            dest.chmod(0o755 if origin.stat().st_mode & 0o111 else 0o644)
        metadata = json.loads((stage / "release.json").read_text())
        if (metadata.get("region"), metadata.get("platform"), metadata.get("arch")) != (
            edition,
            "linux",
            arch,
        ):
            raise ValueError("Host release edition or architecture mismatch")
        if metadata.get("chromiumExecutable") != CHROMIUM_ENTRY:
            raise ValueError("Unsupported Linux Chromium executable path")
        for executable in ("cindy-host", "bin/node", CHROMIUM_ENTRY):
            if not (stage / executable).stat().st_mode & 0o111:
                raise ValueError("Host launcher must be executable")
        (stage / INVENTORY).write_bytes(manifest.read_bytes())
        if digest(stage / INVENTORY) != expected:
            raise ValueError("Release inventory digest changed")
        (stage / INVENTORY).chmod(0o644)
        if target.exists():
            require_root_protected(root, target)
            paths = list(target.rglob("*"))
            if (
                target.is_symlink()
                or any(path.is_symlink() for path in paths)
                or {
                    str(path.relative_to(target)) for path in paths if not path.is_dir()
                }
                not in (set(inventory), {*inventory, INVENTORY})
                or any(
                    not (target / name).is_file() or digest(target / name) != sha
                    for name, sha in inventory.items()
                )
            ):
                raise ValueError(
                    "Installed release does not match the pinned inventory"
                )
            for entry in paths:
                require_root_protected(root, entry)
            # An earlier offline installer did not copy the inventory. Only
            # restore it after confirming every existing file against the pin.
            target_inventory = target / INVENTORY
            if target_inventory.exists():
                if digest(target_inventory) != expected:
                    raise ValueError("Installed release inventory digest mismatch")
            else:
                os.rename(stage / INVENTORY, target_inventory)
        else:
            os.rename(stage, target)
    return target


def install_support(root, expected):
    """Installs what the release needs from the image: its Chromium AppArmor profile, the helper
    scripts, the owner-only sshd settings and the SSH access gate. Repeatable."""
    profile = root / "etc/apparmor.d" / f"cindy-host-chromium-{expected}"
    require_root_protected(root, profile)
    # The profile names one verified executable under /opt, never a wildcard
    # in the Host user's home. AppArmor loads this on the image's own boot.
    ssh_access_gate.write_file(root, profile, f"""abi <abi/4.0>,
include <tunables/global>

profile cindy-host-chromium-{expected} /opt/cindy-cloud-host/{expected}/{CHROMIUM_ENTRY} flags=(unconfined) {{
  userns,
}}
""", 0o644)
    script = root / "usr/local/lib/cindy-cloud-host/keyring"
    if script.resolve() != script:
        raise ValueError("Unexpected link in offline host image")
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_bytes(Path(__file__).with_name("host-keyring.sh").read_bytes())
    script.chmod(0o755)
    name_writer = script.parent / "set-device-name"
    if name_writer.resolve() != name_writer:
        raise ValueError("Unexpected link in offline host image")
    name_writer.write_bytes(Path(__file__).with_name("set-device-name.py").read_bytes())
    name_writer.chmod(0o755)
    ssh_access_gate.write_file(root, script.parent / "check-chromium",
        Path(__file__).with_name("check-host-chromium.sh").read_text(), 0o755)
    ssh_access_gate.write_file(
        root,
        root / "etc/ssh/sshd_config.d/00-cindy-cloud-owner.conf",
        "AuthorizedKeysFile .ssh/cindy-owner-authorized-keys\nAuthorizedKeysCommand none\nPermitRootLogin no\nPasswordAuthentication no\nKbdInteractiveAuthentication no\nExposeAuthInfo yes\n",
        0o644,
    )
    # Cindy keeps the owner's device keys in that file; recheck them at boot before sshd lets anyone in.
    ssh_access_gate.install(root)


def unit_text(expected):
    """The Host user service for one installed release."""
    return f"""[Unit]
Description=Cindy Cloud Host
ConditionUser=ubuntu
After=dbus.service
[Service]
WorkingDirectory=%h
Environment=DBUS_SESSION_BUS_ADDRESS=unix:path=%t/bus
EnvironmentFile=-/etc/cindy-cloud-host/device-name.env
ExecStartPre=/usr/local/lib/cindy-cloud-host/keyring
ExecStartPre=/opt/cindy-cloud-host/{expected}/cindy-host login --cloud-guest
ExecStart=/opt/cindy-cloud-host/{expected}/cindy-host serve
Restart=on-failure
RestartSec=5
UMask=0077
[Install]
WantedBy=default.target
"""


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("release", type=Path)
    parser.add_argument(
        "--root", type=Path, required=True, help="Mounted clean Ubuntu image"
    )
    parser.add_argument("--inventory-sha256", required=True)
    parser.add_argument("--edition", choices=["cn", "global"], required=True)
    parser.add_argument("--arch", choices=["x64", "arm64"], required=True)
    args = parser.parse_args()
    if args.root.resolve() == Path("/") or not (args.root / "etc/os-release").is_file():
        parser.error("Supply the mounted offline image root")
    if os.geteuid() != 0:
        parser.error("Run as root to install and protect the release and its AppArmor profile")
    os.umask(0o022)
    tools = (
        "usr/bin/secret-tool",
        "usr/bin/gnome-keyring-daemon",
        "usr/bin/dbus-daemon",
        "usr/bin/openssl",
        "usr/bin/flock",
        "usr/sbin/apparmor_parser",
        "usr/sbin/ufw",
    )
    triplet = {"x64": "x86_64-linux-gnu", "arm64": "aarch64-linux-gnu"}[args.arch]
    libraries = tuple(f"usr/lib/{triplet}/{name}" for name in ("libasound.so.2", "libgbm.so.1"))
    if any(not (args.root / name).is_file() for name in (*tools, *libraries)):
        parser.error(
            "Run host/install-host-dependencies.sh on the Ubuntu 24.04 image builder first"
        )
    install(
        args.release.resolve(),
        args.root.resolve(),
        args.inventory_sha256,
        args.edition,
        args.arch,
    )
