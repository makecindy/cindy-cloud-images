#!/usr/bin/python3
"""Removes the Cindy release of the region this machine does not run, once Cindy has signed in.

Each image carries the cn and the global release, and a machine only ever runs the one its deployment
provisioned in /etc/cindy-cloud/region. The other is deleted to give the user back its disk space, but
only after the region file is valid and the kept release has completed this machine's first cloud
sign-in, which proves it works. Until then both stay. The kept release and all user data are never
touched. Every outcome exits 0 and is only logged: removal must never hold back Cindy.

Usage: remove-unselected OWNER CN_RELEASE GLOBAL_RELEASE
  OWNER owns both release directories and removes the other one: ubuntu for the Desktop's user
  installations, root for the Host releases under /opt.
Run as root by cindy-cloud-remove-unselected.service, which its timer starts until DONE exists
(installed by common/unselected_release.py).
"""

import json
import os
import pwd
import re
import stat
import subprocess
import sys

REGION_READER = "/usr/local/lib/cindy-cloud/region"
ENROLLMENT = "/etc/cindy-cloud/enrollment.json"
DONE = "/var/lib/cindy-cloud/unselected-removed"
USER = "ubuntu"
TIMER = "cindy-cloud-remove-unselected.timer"
OWNERS = ("ubuntu", "root")
UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def log(message):
    print("cindy-cloud-remove-unselected: " + message, flush=True)


def read_file(path, limit=4096):
    """A small regular file's bytes, never through a symbolic link."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError("not a regular file: " + path)
        return os.read(descriptor, limit + 1)
    finally:
        os.close(descriptor)


def signed_in(home):
    """Whether Cindy completed this machine's first cloud sign-in.

    Cindy's auth client (markCloudGuestSaved) then writes the enrollment's membershipId, without a newline,
    to ~/.local/state/cindy-cloud/<requestId>/signed-in; cloudGuestSaved compares the same values.
    """
    try:
        guest = json.loads(read_file(ENROLLMENT))
        request, membership = guest["requestId"], guest["membershipId"]
    except (OSError, ValueError, KeyError, TypeError):
        return False
    if not (isinstance(request, str) and UUID.fullmatch(request) and isinstance(membership, str) and membership):
        return False
    try:
        return read_file(os.path.join(home, ".local/state/cindy-cloud", request, "signed-in")) == membership.encode()
    except OSError:
        return False


# Deletes a release directory without following links; a link standing in for it is only unlinked.
DELETE = "import os, shutil, sys; p = sys.argv[1]; os.unlink(p) if os.path.islink(p) else shutil.rmtree(p)"


def remove(owner, path):
    if owner == "root":
        # Root-owned releases: refuse a path that a link would redirect.
        if os.path.realpath(path) != path:
            raise OSError("unexpected link in " + path)
        command = [sys.executable, "-I", "-c", DELETE, path]
    else:
        # The user's own files: removed with the user's rights, so a link it planted reaches nothing else.
        home = pwd.getpwnam(owner).pw_dir
        command = ["runuser", "-u", owner, "--", "env", "-i", "HOME=" + home, "PATH=/usr/bin:/bin",
                   "python3", "-I", "-c", DELETE, path]
    result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    if result.returncode != 0 or os.path.lexists(path):
        error = result.stderr.strip().splitlines()
        raise OSError(error[-1] if error else "still present: " + path)


def run(argv):
    if len(argv) != 4 or argv[1] not in OWNERS or not all(os.path.isabs(path) for path in argv[2:]):
        log("usage: remove-unselected ubuntu|root CN_RELEASE GLOBAL_RELEASE")
        return
    owner, releases = argv[1], {"cn": os.path.normpath(argv[2]), "global": os.path.normpath(argv[3])}
    if os.path.commonpath(releases.values()) in releases.values():
        log("The two releases must be separate directories")
        return
    if os.path.lexists(DONE):
        return
    reader = subprocess.run([REGION_READER], stdin=subprocess.DEVNULL, capture_output=True, text=True)
    region = reader.stdout.strip()
    if reader.returncode != 0 or region not in releases:
        log("The provisioned region is invalid; keeping both releases")
        return
    other = "global" if region == "cn" else "cn"
    keep, unused = releases[region], releases[other]
    if os.path.islink(keep) or not os.path.isdir(keep):
        log(f"The {region} release is missing; keeping the {other} release")
        return
    if not signed_in(pwd.getpwnam(USER).pw_dir):
        return  # Checked again by the next timer run.
    if os.path.lexists(unused):
        try:
            remove(owner, unused)
        except OSError as error:
            log(f"Could not remove the {other} release; trying again later: {error}")
            return
        log(f"Removed the unused {other} release; this machine runs {region}")
    os.makedirs(os.path.dirname(DONE), mode=0o755, exist_ok=True)
    with open(DONE, "w") as marker:
        marker.write(region + "\n")
    # Nothing is left to do on this machine; later boots skip the timer by DONE.
    subprocess.run(["systemctl", "--no-block", "stop", TIMER], stdin=subprocess.DEVNULL, capture_output=True)


def main(argv):
    try:
        run(argv)
    except Exception as error:  # Housekeeping: never fail the unit, only log.
        log(f"Keeping both releases after an unexpected error: {error!r}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
