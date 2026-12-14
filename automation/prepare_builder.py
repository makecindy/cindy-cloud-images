#!/usr/bin/env python3
"""Prepare a clean Ubuntu 24.04 builder machine for Desktop or Host and optionally arm sealing.

Runs as root on the Ubuntu 24.04 builder itself (invoked either directly by an operator or
remotely by the cloud build orchestrators). It fetches or loads a locked cn+global release
manifest pair, verifies every download digest, executes the repository's Desktop or Host
recipe, and optionally arms common/seal-on-next-boot.py so the next boot seals and powers
off cleanly for snapshotting.
"""

from argparse import ArgumentParser
import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from automation.releases import (  # noqa: E402
    ARCHES,
    DEFAULT_CDNS,
    RUNTIMES,
    ReleasePair,
    download_verified,
    ensure_free_space,
    extract_host_archive,
    fetch_release_pair,
    host_archive_unpacked_size,
)

DEFAULT_WORK_DIR = Path("/tmp/cindy-release-stage")
HOST_BIND_MOUNT = Path("/run/cindy-host-build-root")
HOST_INSTALL_ROOT = Path("/")
HOST_FREE_SPACE_MARGIN = 1024 * 1024 * 1024


def detect_arch(run=subprocess.run):
    result = run(["dpkg", "--print-architecture"], check=True, capture_output=True, text=True)
    deb_arch = result.stdout.strip()
    mapping = {"amd64": "x64", "arm64": "arm64"}
    if deb_arch not in mapping:
        raise ValueError(f"Unsupported architecture: {deb_arch}")
    return mapping[deb_arch]


def deduplicate_removals(paths):
    """Return normalized unique removal paths, dropping children covered by a parent path."""
    resolved = []
    for raw in paths:
        p = Path(raw)
        if not p.is_absolute():
            raise ValueError(f"Removal path must be absolute: {raw}")
        resolved.append(p)
    # Sort shortest parents first so nested paths are omitted cleanly.
    ordered = sorted(set(resolved), key=lambda p: (len(p.parts), str(p)))
    kept = []
    for candidate in ordered:
        if any(candidate == parent or candidate.is_relative_to(parent) for parent in kept):
            continue
        kept.append(candidate)
    return [str(p) for p in kept]


def load_or_fetch_pair(runtime, arch, manifest_lock=None, cdns=None, fetch_json=None):
    if manifest_lock is not None:
        raw = json.loads(Path(manifest_lock).read_text(encoding="utf-8"))
        pair = ReleasePair.from_dict(raw)
        if runtime and pair.runtime != runtime:
            raise ValueError(f"Manifest lock is for {pair.runtime}, expected {runtime}")
        if arch and pair.arch != arch:
            raise ValueError(f"Manifest lock is for arch {pair.arch}, expected {arch}")
        return pair
    if not runtime:
        raise ValueError("Provide --runtime or --manifest-lock")
    kwargs = {"arch": arch, "cdns": cdns}
    if fetch_json is not None:
        kwargs["fetch_json"] = fetch_json
    return fetch_release_pair(runtime, **kwargs)


def prepare_desktop(
    pair,
    work_dir,
    repo_root=REPO_ROOT,
    run=subprocess.run,
    downloader=download_verified,
):
    stage = Path(work_dir)
    stage.mkdir(parents=True, exist_ok=True)
    cn_deb = stage / f"cindy-cn-{pair.cn.version}-{pair.arch}.deb"
    gl_deb = stage / f"cindy-global-{pair.global_.version}-{pair.arch}.deb"

    downloader(pair.cn.url, cn_deb, pair.cn.sha256)
    downloader(pair.global_.url, gl_deb, pair.global_.sha256)

    script = Path(repo_root) / "desktop" / "install-desktop.sh"
    run(
        [
            "bash",
            str(script),
            "--prepare-image",
            pair.cn.sha256,
            pair.global_.sha256,
            str(cn_deb),
            str(gl_deb),
        ],
        check=True,
    )
    return {"runtime": "desktop", "cn_deb": str(cn_deb), "global_deb": str(gl_deb)}


def prepare_host(
    pair,
    work_dir,
    repo_root=REPO_ROOT,
    bind_mount=HOST_BIND_MOUNT,
    run=subprocess.run,
    downloader=download_verified,
    extractor=extract_host_archive,
    sizer=host_archive_unpacked_size,
    disk_usage=shutil.disk_usage,
    install_root=HOST_INSTALL_ROOT,
):
    stage = Path(work_dir)
    stage.mkdir(parents=True, exist_ok=True)
    repo = Path(repo_root)

    run(["sh", str(repo / "host" / "install-host-dependencies.sh")], check=True)

    cn_archive = stage / f"cindy-host-cn-{pair.cn.version}-{pair.arch}.tar.gz"
    gl_archive = stage / f"cindy-host-global-{pair.global_.version}-{pair.arch}.tar.gz"
    downloader(pair.cn.url, cn_archive, pair.cn.archive_sha256, expected_size=pair.cn.archive_size)
    downloader(pair.global_.url, gl_archive, pair.global_.archive_sha256, expected_size=pair.global_.archive_size)

    # Both releases are unpacked here and then copied into the image while the archives are still kept.
    unpacked = sizer(cn_archive) + sizer(gl_archive)
    if os.stat(stage).st_dev == os.stat(install_root).st_dev:
        ensure_free_space(stage, 2 * unpacked + HOST_FREE_SPACE_MARGIN, disk_usage=disk_usage)
    else:
        ensure_free_space(stage, unpacked + HOST_FREE_SPACE_MARGIN, disk_usage=disk_usage)
        ensure_free_space(install_root, unpacked + HOST_FREE_SPACE_MARGIN, disk_usage=disk_usage)

    cn_dir = extractor(cn_archive, stage / "unpacked-cn", pair.cn.inventory_sha256)
    gl_dir = extractor(gl_archive, stage / "unpacked-global", pair.global_.inventory_sha256)

    mount_point = Path(bind_mount)
    mount_point.mkdir(parents=True, exist_ok=True)
    mounted = False
    try:
        run(["mount", "--bind", "/", str(mount_point)], check=True)
        mounted = True
        run(
            [
                sys.executable,
                str(repo / "host" / "prepare-host-image.py"),
                "--root",
                str(mount_point),
                "--arch",
                pair.arch,
                "--cn-release",
                str(cn_dir),
                "--cn-inventory-sha256",
                pair.cn.inventory_sha256,
                "--global-release",
                str(gl_dir),
                "--global-inventory-sha256",
                pair.global_.inventory_sha256,
            ],
            check=True,
        )
    finally:
        if mounted:
            run(["umount", str(mount_point)], check=False)
        if mount_point.exists() and not any(mount_point.iterdir()):
            mount_point.rmdir()

    return {"runtime": "host", "cn_dir": str(cn_dir), "global_dir": str(gl_dir)}


class _UnixHttpConnection(http.client.HTTPConnection):
    def __init__(self, socket_path, timeout=30):
        super().__init__("localhost", timeout=timeout)
        self._socket_path = str(socket_path)

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._socket_path)
        self.sock = sock


def forget_snap_device_registration(
    state_path=Path("/var/lib/snapd/state.json"),
    keys_dir=Path("/var/lib/snapd/device/private-keys-v1"),
    socket_path=Path("/run/snapd.socket"),
    post_json=None,
):
    """Clear snapd device serial/keys before arming seal so cloned images re-register cleanly."""
    state_file = Path(state_path)
    device_keys = Path(keys_dir)
    has_device = False
    if state_file.is_file():
        auth = json.loads(state_file.read_text(encoding="utf-8")).get("data", {}).get("auth", {})
        if auth.get("users"):
            raise RuntimeError("Snap account users are present in builder; remove them before sealing")
        device = auth.get("device", {})
        has_device = any(device.get(k) for k in ("key-id", "serial", "session-macaroon"))
    has_keys = device_keys.is_dir() and any(device_keys.iterdir())
    if not (has_device or has_keys):
        return False

    payload = {"action": "forget", "no-registration-until-reboot": True}
    if post_json is None:
        if not Path(socket_path).exists():
            raise RuntimeError(f"Snap device registration exists but {socket_path} is unavailable")
        conn = _UnixHttpConnection(socket_path, timeout=30)
        try:
            conn.request(
                "POST",
                "/v2/model/serial",
                body=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
        finally:
            conn.close()
    else:
        body = post_json("/v2/model/serial", payload)

    if body.get("status-code") != 200:
        raise RuntimeError(f"Failed to forget snap device registration: {body}")
    return True


def arm_seal(removals, repo_root=REPO_ROOT, run=subprocess.run):
    cleaned = deduplicate_removals(removals)
    cmd = [sys.executable, str(Path(repo_root) / "common" / "seal-on-next-boot.py")]
    for path in cleaned:
        cmd.extend(["--remove", path])
    run(cmd, check=True)
    return cleaned


def run_prepare(
    pair,
    work_dir=DEFAULT_WORK_DIR,
    repo_root=REPO_ROOT,
    bind_mount=HOST_BIND_MOUNT,
    should_arm_seal=False,
    extra_removals=(),
    should_reboot=False,
    run=subprocess.run,
    downloader=download_verified,
    extractor=extract_host_archive,
    sizer=host_archive_unpacked_size,
    disk_usage=shutil.disk_usage,
    snapd_forget=forget_snap_device_registration,
):
    stage = Path(work_dir)
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True, exist_ok=True)

    if pair.runtime == "desktop":
        result = prepare_desktop(pair, stage, repo_root=repo_root, run=run, downloader=downloader)
    elif pair.runtime == "host":
        result = prepare_host(
            pair,
            stage,
            repo_root=repo_root,
            bind_mount=bind_mount,
            run=run,
            downloader=downloader,
            extractor=extractor,
            sizer=sizer,
            disk_usage=disk_usage,
        )
    else:
        raise ValueError(f"Unsupported runtime: {pair.runtime}")

    armed_removals = []
    if should_arm_seal:
        snapd_forget()
        armed_removals = arm_seal([stage, *extra_removals], repo_root=repo_root, run=run)
        if should_reboot:
            run(["systemctl", "reboot"], check=True)

    return {
        **result,
        "fingerprint": pair.fingerprint,
        "cn_version": pair.cn.version,
        "global_version": pair.global_.version,
        "armed_seal": should_arm_seal,
        "removals": armed_removals,
    }


def main(argv=None):
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", choices=RUNTIMES, help="Image runtime to prepare (desktop or host)")
    parser.add_argument("--arch", choices=ARCHES, help="Target architecture (defaults to builder dpkg arch)")
    parser.add_argument(
        "--manifest-lock",
        type=Path,
        help="Path to a locked ReleasePair JSON file created by automation/releases.py",
    )
    parser.add_argument("--cn-cdn", default=DEFAULT_CDNS["cn"])
    parser.add_argument("--global-cdn", default=DEFAULT_CDNS["global"])
    parser.add_argument(
        "--work-dir",
        type=Path,
        default=DEFAULT_WORK_DIR,
        help="Staging directory under /tmp, /var/tmp, /root, or /home/ubuntu",
    )
    parser.add_argument(
        "--arm-seal",
        action="store_true",
        help="Arm common/seal-on-next-boot.py after preparing the image",
    )
    parser.add_argument(
        "--remove",
        action="append",
        default=[],
        metavar="PATH",
        help="Extra build leftover path (e.g. repository checkout) to remove during seal",
    )
    parser.add_argument(
        "--reboot",
        action="store_true",
        help="Reboot immediately after arming seal (requires --arm-seal)",
    )
    args = parser.parse_args(argv)

    if args.reboot and not args.arm_seal:
        parser.error("--reboot requires --arm-seal")
    if os.geteuid() != 0:
        parser.error("Run as root on the clean Ubuntu 24.04 builder")

    arch = args.arch or detect_arch()
    cdns = {"cn": args.cn_cdn, "global": args.global_cdn}
    pair = load_or_fetch_pair(args.runtime, arch, manifest_lock=args.manifest_lock, cdns=cdns)
    summary = run_prepare(
        pair,
        work_dir=args.work_dir,
        should_arm_seal=args.arm_seal,
        extra_removals=args.remove,
        should_reboot=args.reboot,
    )
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
