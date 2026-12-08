#!/usr/bin/env python3
"""Install the first-boot removal of the region a machine does not run into an image root.

Both images carry the cn and the global Cindy release. After the machine's first cloud sign-in,
cindy-cloud-remove-unselected.timer has remove-unselected (common/remove-unselected.py) delete the release
of the region the machine was not provisioned for. Cindy names its sign-in marker after the machine's
enrollment request, so the timer looks for it every two minutes until the removal has finished once.

Usage: unselected_release.py ROOT OWNER CN_RELEASE GLOBAL_RELEASE
  ROOT is / on a running builder, or an offline image root. OWNER owns both release directories
  (ubuntu for the Desktop's user installations, root for the Host releases).
"""

import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ssh_access_gate  # noqa: E402

SCRIPT = "usr/local/lib/cindy-cloud/remove-unselected"
DONE = "/var/lib/cindy-cloud/unselected-removed"
SERVICE = "cindy-cloud-remove-unselected.service"
TIMER = "cindy-cloud-remove-unselected.timer"
OWNERS = ("ubuntu", "root")


def exec_start(owner, cn, global_):
    return f"ExecStart=/usr/bin/python3 /{SCRIPT} {owner} {cn} {global_}\n"


def units(owner, cn, global_):
    return {
        SERVICE: f"""[Unit]
Description=Remove the Cindy release of the region this machine does not run
ConditionPathExists=!{DONE}
[Service]
Type=oneshot
{exec_start(owner, cn, global_)}Nice=10
IOSchedulingClass=idle
""",
        TIMER: f"""[Unit]
Description=Remove the unused region's Cindy release after Cindy has signed in
ConditionPathExists=!{DONE}
[Timer]
OnBootSec=2min
OnUnitInactiveSec=2min
[Install]
WantedBy=timers.target
""",
    }


def install(root, owner, cn, global_):
    root = Path(root).resolve()
    if owner not in OWNERS:
        raise ValueError("Releases are owned by ubuntu or root")
    paths = (cn, global_)
    if any(
        not path.startswith("/") or os.path.normpath(path) != path or any(c.isspace() or c in "%\\\"'" for c in path)
        for path in paths
    ) or os.path.commonpath(paths) in paths:
        raise ValueError("The two releases must be separate, plain absolute paths")
    source = Path(__file__).with_name("remove-unselected.py").read_text()
    ssh_access_gate.write_file(root, root / SCRIPT, source, 0o755)
    system = root / "etc/systemd/system"
    for name, text in units(owner, cn, global_).items():
        ssh_access_gate.write_file(root, system / name, text, 0o644)
    link = system / "timers.target.wants" / TIMER
    target = "/etc/systemd/system/" + TIMER
    ssh_access_gate._inside(root, link)
    if not (link.is_symlink() and os.readlink(link) == target):
        if link.exists() or link.is_symlink():
            raise ValueError("Unexpected file in image root: %s" % link)
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(target)


if __name__ == "__main__":
    if len(sys.argv) != 5:
        raise SystemExit(__doc__)
    install(*sys.argv[1:])
