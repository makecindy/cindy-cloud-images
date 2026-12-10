#!/usr/bin/env python3
"""Seal this builder's own disk early in its next boot, then power it off for a snapshot.

For clouds whose system disk can be neither detached nor reached from a rescue system (AWS
Lightsail). Arm it on the prepared builder and reboot. Before cloud-init, networking or any
session starts, a one-shot unit removes itself and the listed build leftovers, bind-mounts the
root filesystem on a mount point of its own, runs seal-offline-image.py there, and powers off
without stopping services, so nothing writes builder state back. Snapshot the stopped instance.
When sealing refuses the image, the builder boots normally, /var/lib/cindy-cloud-seal-refused says
why, and the build's own SSH key is let back in through the owner key list so it can be fixed.
"""

from argparse import SUPPRESS, ArgumentParser
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

HERE = Path(__file__).resolve().parent
UNIT = "cindy-cloud-seal.service"
STAGE = "var/lib/cindy-cloud-seal"
REFUSED = "var/lib/cindy-cloud-seal-refused"
BUILD_KEYS = "home/ubuntu/.ssh/authorized_keys"
OWNER_KEYS = "home/ubuntu/.ssh/cindy-owner-authorized-keys"
MOUNT = Path("/run/cindy-cloud-seal/root")
# Where a build keeps its checkout and downloads. Nothing else is removed on its behalf.
REMOVABLE = ("tmp", "var/tmp", "root", "home/ubuntu")
# After the boot's random seed is refreshed and /tmp is set up, before cloud-init and sysinit.
UNIT_TEXT = f"""[Unit]
Description=Seal this Cindy image builder before anything else starts, then power off
DefaultDependencies=no
After=local-fs.target systemd-random-seed.service systemd-tmpfiles-setup.service
Before=sysinit.target cloud-init-local.service
ConditionPathExists=/{STAGE}/plan.json

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 /{STAGE}/seal-on-next-boot.py --run
StandardOutput=journal+console
StandardError=journal+console
"""


def _inside(root, name):
    """A path under root whose parent directories are not links."""
    path = root / name
    if path.parent.resolve() != path.parent:
        raise ValueError("Unexpected builder link: /" + name)
    return path


def removable(root, raw):
    path = Path(raw)
    if not path.is_absolute():
        raise ValueError("Give build leftovers as absolute paths: " + raw)
    target = root / path.relative_to("/")
    if target.is_symlink() or not target.exists():
        raise ValueError("Build leftover is missing or a link: " + raw)
    real = target.resolve()
    for prefix in REMOVABLE:
        base = (root / prefix).resolve()
        if real != base and real.is_relative_to(base):
            return "/" + str(real.relative_to(root.resolve()))
    raise ValueError("Only leftovers under /tmp, /var/tmp, /root or /home/ubuntu can be removed: " + raw)


def arm(root, removals=()):
    root = Path(root)
    if not any(
        _inside(root, f"etc/systemd/user/cindy-cloud-{runtime}.service").is_file()
        for runtime in ("host", "desktop")
    ):
        raise ValueError("Prepare the Host or desktop image before arming the seal")
    owner_keys = _inside(root, OWNER_KEYS)
    if owner_keys.exists() or owner_keys.is_symlink():
        raise ValueError("Delete /" + OWNER_KEYS + " (it let you back into a refused builder) before arming")
    plan = {"remove": [removable(root, raw) for raw in removals]}
    stage = _inside(root, STAGE)
    if stage.is_symlink():
        raise ValueError("Unexpected builder link: /" + STAGE)
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(mode=0o700, parents=True)
    shutil.copyfile(HERE / "seal-offline-image.py", stage / "seal-offline-image.py")
    shutil.copyfile(Path(__file__).resolve(), stage / "seal-on-next-boot.py")
    (stage / "plan.json").write_text(json.dumps(plan) + "\n")
    _inside(root, "etc/systemd/system/" + UNIT).write_text(UNIT_TEXT)
    wants = _inside(root, "etc/systemd/system/sysinit.target.wants/" + UNIT)
    wants.parent.mkdir(parents=True, exist_ok=True)
    if wants.is_symlink() or wants.exists():
        wants.unlink()
    wants.symlink_to("/etc/systemd/system/" + UNIT)
    _inside(root, REFUSED).unlink(missing_ok=True)
    return plan


def disarm(root):
    """The sealed image keeps no trace of the seal, and a refused seal does not run again."""
    _inside(root, "etc/systemd/system/sysinit.target.wants/" + UNIT).unlink(missing_ok=True)
    _inside(root, "etc/systemd/system/" + UNIT).unlink(missing_ok=True)
    stage = _inside(root, STAGE)
    if stage.is_symlink():
        stage.unlink()
    elif stage.exists():
        shutil.rmtree(stage)


def _load_seal(path):
    spec = importlib.util.spec_from_file_location("seal_offline_image", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.seal


def _remove(root, raw):
    target = root / Path(raw).relative_to("/")
    if not target.exists() and not target.is_symlink():
        return  # Already gone, for example from /tmp at boot.
    target = root / Path(removable(root, raw)).relative_to("/")
    if target.is_dir():
        shutil.rmtree(target)
    else:
        target.unlink()


def _readmit_build_key(root):
    """The prepared builder's sshd accepts only the owner key list, which is still empty. Without
    this, a refused builder could not be reached to fix it. Sealing refuses the list."""
    keys = _inside(root, BUILD_KEYS)
    owner_keys = _inside(root, OWNER_KEYS)
    if keys.is_symlink() or not keys.is_file() or owner_keys.exists() or owner_keys.is_symlink():
        return False
    stat = keys.stat()
    shutil.copyfile(keys, owner_keys)
    os.chmod(owner_keys, 0o600)
    if os.geteuid() == 0:
        os.chown(owner_keys, stat.st_uid, stat.st_gid)
    return True


def run(root, bind, unbind, poweroff):
    stage = _inside(root, STAGE)
    plan = json.loads((stage / "plan.json").read_text())
    seal = _load_seal(stage / "seal-offline-image.py")
    disarm(root)
    refused = _inside(root, REFUSED)
    refused.unlink(missing_ok=True)
    bound = False
    try:
        for raw in plan["remove"]:
            _remove(root, raw)
        image = bind()
        bound = True
        seal(image)
    except Exception as error:
        if bound:
            unbind()
        reason = f"{type(error).__name__}: {error}"
        if _readmit_build_key(root):
            reason += f"\nThe build's SSH key can sign in again through /{OWNER_KEYS}; delete it before arming again."
        refused.write_text(reason + "\n")
        print("Sealing refused the image; the builder boots normally. " + reason, file=sys.stderr)
        return 1
    unbind()
    os.sync()
    print("Sealed. Powering off for the snapshot.")
    poweroff()
    return 0


def _bind():
    MOUNT.mkdir(parents=True, exist_ok=True)
    subprocess.run(["mount", "--bind", "/", str(MOUNT)], check=True)
    return MOUNT


def _unbind():
    subprocess.run(["umount", str(MOUNT)], check=False)


def _poweroff():
    # Without stopping units: nothing gets to save the random seed or other builder state again.
    subprocess.run(["systemctl", "poweroff", "--force"], check=True)


if __name__ == "__main__":
    p = ArgumentParser(description=__doc__)
    p.add_argument(
        "--remove", action="append", default=[], metavar="PATH",
        help="Build leftover (checkout, downloads) to delete before sealing; repeatable",
    )
    p.add_argument("--run", action="store_true", help=SUPPRESS)
    args = p.parse_args()
    if os.geteuid() != 0:
        p.error("Run as root on the prepared builder")
    if args.run:
        sys.exit(run(Path("/"), _bind, _unbind, _poweroff))
    try:
        arm(Path("/"), args.remove)
    except ValueError as error:
        p.error(str(error))
    print(
        "Armed. Reboot now: early in the next boot the builder seals itself and powers off; then "
        "snapshot the stopped instance. If sealing refuses the image, the builder boots normally, "
        "/" + REFUSED + " says why, and your SSH key still signs in."
    )
