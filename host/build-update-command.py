#!/usr/bin/env python3
"""Write the self-contained shell command that runs update-host.py on a cloud computer.

The command carries the exact helper files of this checkout, so the machine downloads nothing but the
Host release. The delivery service sends it as root through the cloud automation agent, whose command
content is limited to 64 KiB after Base64. Arguments after `--` go to update-host.py.

Usage: build-update-command.py [--output FILE] -- --archive URL --archive-sha256 HEX --inventory-sha256 HEX
"""

import argparse
import base64
import gzip
import hashlib
import io
from pathlib import Path
import shlex
import subprocess
import sys
import tarfile

HOST = Path(__file__).resolve().parent
FILES = {
    "update-host.py": HOST / "update-host.py",
    "prepare-host-image.py": HOST / "prepare-host-image.py",
    "host-keyring.sh": HOST / "host-keyring.sh",
    "install-host-dependencies.sh": HOST / "install-host-dependencies.sh",
    "set-device-name.py": HOST / "set-device-name.py",
    "check-host-chromium.sh": HOST / "check-host-chromium.sh",
    "ssh_access_gate.py": HOST.parent / "common" / "ssh_access_gate.py",
    "cloud_metrics.py": HOST.parent / "common" / "cloud_metrics.py",
}
LIMIT = 64 * 1024


def bundle():
    """A reproducible .tar.gz of FILES: fixed order, owner and time."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for name in sorted(FILES):
            data = FILES[name].read_bytes()
            info = tarfile.TarInfo(name)
            info.size, info.mode, info.mtime = len(data), 0o755 if name.endswith((".py", ".sh")) else 0o644, 0
            tar.addfile(info, io.BytesIO(data))
    out = io.BytesIO()
    with gzip.GzipFile(fileobj=out, mode="wb", mtime=0) as gz:
        gz.write(raw.getvalue())
    return out.getvalue()


def source_commit():
    try:
        commit = subprocess.run(["git", "-C", str(HOST), "rev-parse", "HEAD"], capture_output=True,
                                text=True, check=True).stdout.strip()
        dirty = subprocess.run(["git", "-C", str(HOST), "status", "--porcelain", "--", "."],
                               capture_output=True, text=True, check=True).stdout.strip()
        return commit + ("-dirty" if dirty else "")
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def command(update_args, commit=None):
    data = bundle()
    digest = hashlib.sha256(data).hexdigest()
    encoded = base64.encodebytes(data).decode()
    args = " ".join(shlex.quote(arg) for arg in update_args)
    return f"""#!/bin/sh
# Cindy Host in-place update (cindy-cloud-images {commit or source_commit()}).
set -u
dir=$(mktemp -d)
trap 'rm -rf "$dir"' EXIT
base64 -d > "$dir/bundle.tgz" <<'CINDY_HOST_UPDATE_BUNDLE'
{encoded}CINDY_HOST_UPDATE_BUNDLE
echo "{digest}  $dir/bundle.tgz" | sha256sum -c --quiet - || exit 4
tar -xzf "$dir/bundle.tgz" -C "$dir" || exit 4
CINDY_IMAGE_COMMIT={shlex.quote(commit or source_commit())} python3 "$dir/update-host.py" {args}
"""


if __name__ == "__main__":
    argv = sys.argv[1:]
    passed = argv[argv.index("--") + 1:] if "--" in argv else []
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--output", type=Path)
    options = parser.parse_args(argv[: argv.index("--")] if "--" in argv else argv)
    text = command(passed)
    size = len(base64.b64encode(text.encode()))
    if size > LIMIT:
        raise SystemExit(f"The command is {size} bytes after Base64; the automation agent takes {LIMIT}")
    if options.output:
        options.output.write_text(text)
        print(f"{options.output}: {size} bytes after Base64", file=sys.stderr)
    else:
        sys.stdout.write(text)
