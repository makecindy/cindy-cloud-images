#!/usr/bin/env python3
"""Install pinned, clean Cindy Host Linux releases for both regions into an offline image root.

One image serves Chinese (cn) and international (global) deployments. At each start the user unit runs
the release for the region the deployment provisioned in /etc/cindy-cloud/region (see common/region.sh).
After Host's first cloud sign-in, the other region's release is removed (common/unselected_release.py).
"""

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
for COMMON in (Path(__file__).resolve().parent, Path(__file__).resolve().parent.parent / "common"):
    if (COMMON / "ssh_access_gate.py").is_file():
        sys.path.insert(0, str(COMMON))
        break
import ssh_access_gate  # noqa: E402
import cloud_metrics  # noqa: E402
try:
    import unselected_release  # noqa: E402
except ModuleNotFoundError:  # update-host.py bundles only the updater support files
    unselected_release = None

REGIONS = ("cn", "global")
REGION_READER = "usr/local/lib/cindy-cloud/region"
RUNNER = "usr/local/lib/cindy-cloud-host/run"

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


def install_release(release, root, expected, edition, arch):
    """Copy a pinned release into /opt/cindy-cloud-host/<digest> and return its target."""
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
    """Install support files and the exact Chromium AppArmor profile for one release."""
    profile = root / "etc/apparmor.d" / f"cindy-host-chromium-{expected}"
    require_root_protected(root, profile)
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
    ssh_access_gate.write_file(
        root, script.parent / "check-chromium",
        Path(__file__).with_name("check-host-chromium.sh").read_text(), 0o755
    )
    # Only the owner's device keys. No user CA either: a cloud's browser SSH (Lightsail adds one to
    # sshd_config at launch) would otherwise sign its own way in. This file is read first, so it wins.
    ssh_access_gate.write_file(
        root,
        root / "etc/ssh/sshd_config.d/00-cindy-cloud-owner.conf",
        "AuthorizedKeysFile .ssh/cindy-owner-authorized-keys\n"
        "AuthorizedKeysCommand none\nTrustedUserCAKeys none\nPermitRootLogin no\n"
        "PasswordAuthentication no\nKbdInteractiveAuthentication no\n"
        "ExposeAuthInfo yes\n",
        0o644,
    )
    # Cindy keeps the owner's device keys in that file; recheck them at boot before sshd lets anyone in.
    ssh_access_gate.install(root)


def runner(digests):
    """The unit's entry point: runs the release installed for the provisioned region."""
    releases = "".join(
        f"  {region}) release=/opt/cindy-cloud-host/{digests[region]} ;;\n" for region in REGIONS
    )
    return f"""#!/bin/bash
# Runs the Cindy Host release for the region this machine was provisioned for (cindy-cloud-host.service).
# The reader refuses an invalid region file, so the unit fails instead of running the other region.
set -euo pipefail
region=$(/{REGION_READER})
case $region in
{releases}  *) exit 1 ;;
esac
case ${{1:-}} in
  login) exec "$release/cindy-host" login --cloud-guest "--region=$region" ;;
  serve) exec "$release/cindy-host" serve ;;
  *) echo 'usage: run login|serve' >&2; exit 2 ;;
esac
"""


def write_once(root, path, content, mode, conflict):
    """Creates a file the image keeps; refuses to replace a different one from an earlier run."""
    if path.resolve() != path or not path.is_relative_to(root):
        raise ValueError("Unexpected link in offline host image")
    if path.exists() and path.read_text() != content:
        raise ValueError(conflict)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        with path.open("x") as out:
            out.write(content)
    path.chmod(mode)


def install(releases, root, arch, *, history_check=None):
    """releases maps each region to its unpacked release directory and pinned inventory digest."""
    if unselected_release is None:
        raise ValueError("unselected_release.py is required for offline image preparation")
    if set(releases) != set(REGIONS):
        raise ValueError("Supply the cn and global Host releases")
    digests = {region: releases[region][1] for region in REGIONS}
    if digests["cn"] == digests["global"]:
        raise ValueError("The cn and global Host releases must differ")
    installed = []
    for region in REGIONS:
        release, expected = releases[region]
        installed.append(install_release(release, root, expected, region, arch))
    # Read only files covered by the verified inventory. Reject before enabling either release.
    if history_check is not None:
        history_check(installed)
    for expected in digests.values():
        install_support(root, expected)
    # CPU, memory and disk reports that go on when Cindy is down or the disk is full; idle until provisioned.
    # Not in install_support: update-host.py installs them apart, where a problem never holds the update back.
    cloud_metrics.install(root)
    ssh_access_gate.write_file(root, root / REGION_READER, (COMMON / "region.sh").read_text(), 0o755)
    write_once(
        root, root / RUNNER, runner(digests), 0o755, "Different Host releases are already installed"
    )
    unselected_release.install(
        root, "root", *(f"/opt/cindy-cloud-host/{digests[region]}" for region in REGIONS)
    )
    unit = root / "etc/systemd/user/cindy-cloud-host.service"
    require_root_protected(root, unit)
    content = f"""[Unit]
Description=Cindy Cloud Host
ConditionUser=ubuntu
After=dbus.service
[Service]
WorkingDirectory=%h
Environment=DBUS_SESSION_BUS_ADDRESS=unix:path=%t/bus
EnvironmentFile=-/etc/cindy-cloud-host/device-name.env
ExecStartPre=/usr/local/lib/cindy-cloud-host/keyring
ExecStartPre=/{RUNNER} login
ExecStart=/{RUNNER} serve
Restart=on-failure
RestartSec=5
UMask=0077
[Install]
WantedBy=default.target
"""
    write_once(root, unit, content, 0o644, "A different Host unit is already installed")



def unit_text(expected, use_region_runner=False):
    """Return a Host user unit for a direct release or the dual-region runner."""
    if use_region_runner:
        start = f"ExecStartPre=/{RUNNER} login\nExecStart=/{RUNNER} serve"
    else:
        start = (
            f"ExecStartPre=/opt/cindy-cloud-host/{expected}/cindy-host login --cloud-guest\n"
            f"ExecStart=/opt/cindy-cloud-host/{expected}/cindy-host serve"
        )
    return f"""[Unit]
Description=Cindy Cloud Host
ConditionUser=ubuntu
After=dbus.service
[Service]
WorkingDirectory=%h
Environment=DBUS_SESSION_BUS_ADDRESS=unix:path=%t/bus
EnvironmentFile=-/etc/cindy-cloud-host/device-name.env
ExecStartPre=/usr/local/lib/cindy-cloud-host/keyring
{start}
Restart=on-failure
RestartSec=5
UMask=0077
[Install]
WantedBy=default.target
"""


# The Host that first wrote migration 0183 (makecindy/cindy 3cf4b5c1e3).
# Appending migrations is safe. Changing an applied identity needs explicit review.
def verify_restore_history(releases):
    from restore_host import fingerprint, migrations
    for folder in releases:
        rows = migrations(folder)
        if fingerprint(rows[:184]) != "076f3446f6e5f377c11777ea0e6671a1d756fbbbfa0fc9e343d757d09e760319":
            raise ValueError("Host release does not support the published migration history through 0183")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root", type=Path, required=True, help="Mounted clean Ubuntu image"
    )
    for region in REGIONS:
        parser.add_argument(
            f"--{region}-release", type=Path, required=True,
            help=f"Unpacked {region} Host release directory",
        )
        parser.add_argument(
            f"--{region}-inventory-sha256", required=True,
            help=f"Approved SHA-256 of the {region} release's SHA256SUMS.json",
        )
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
        "usr/bin/python3",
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
        {
            "cn": (args.cn_release.resolve(), args.cn_inventory_sha256),
            "global": (args.global_release.resolve(), args.global_inventory_sha256),
        },
        args.root.resolve(),
        args.arch,
        history_check=verify_restore_history,
    )
