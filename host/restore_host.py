"""Host restore guard, shipped by the delivery service even to older images.

Run before saving a system and again after restoring home, before login. Only the
unprivileged child opens SQLite. Never start the service or edit the database.
This file is self-contained for Lightsail user data.
"""
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import sqlite3
import platform
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.request

BASE = Path("/opt/cindy-cloud-host")
UNIT = Path("/etc/systemd/user/cindy-cloud-host.service")
RUN = Path("/usr/local/lib/cindy-cloud-host/run")
CHROME = "resources/chromium/chrome"
HEX = r"[0-9a-f]{64}"
INVENTORY = "SHA256SUMS.json"
PREFIX = "CINDY_HOST_RESTORE_RESULT "


class Refused(Exception):
    """Only fixed categories may leave the machine."""


def require(ok, reason="host-history"):
    if not ok:
        raise Refused(reason)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def fingerprint(rows):
    return digest(json.dumps(rows, separators=(",", ":")).encode())


def migrations(release):
    """Same identity as migrationRunner.ts, including optional TypeScript and CRLF normalization."""
    folder = release / "resources/drizzle"

    def identity(path):
        return digest(path.read_bytes().replace(b"\r\n", b"\n"))

    rows = []
    for sql in sorted(folder.glob("[0-9][0-9][0-9][0-9]_*.sql")):
        script = folder / "scripts" / (sql.stem + ".ts")
        seq = int(sql.name[:4])
        require(seq == len(rows))
        rows.append([seq, sql.name, identity(sql), identity(script) if script.exists() else None])
    require(rows)
    return rows


def database(path, available):
    for suffix in ("", "-wal", "-shm", "-journal", ".migration-runtime.json"):
        item = Path(str(path) + suffix)
        require(not item.is_symlink() and (not item.exists() or item.is_file()))
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)
    try:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        require(db.execute("SELECT count(*) FROM sqlite_schema WHERE type='table' AND name IN "
                           "('migration_meta','migration_history')").fetchone()[0] == 2)
        value, = db.execute("SELECT value FROM migration_meta WHERE key='schema_version'").fetchone()
        require(re.fullmatch(r"[0-9]{1,4}", str(value)))
        last = int(value)
        require(last < len(available), "host-too-old")
        history = db.execute("SELECT seq,file_name,content_hash FROM migration_history ORDER BY seq LIMIT 10001")
        applied = available[:last + 1]
        require([list(row) for row in history] == [row[:3] for row in applied])
        sidecar = Path(str(path) + ".migration-runtime.json")
        require(sidecar.stat().st_size <= 4 * 1024 * 1024)
        meta = json.loads(sidecar.read_bytes())
        require(meta["version"] in (1, 2) and type(meta["version"]) is int)
        recorded = []
        for entry in meta["migrations"]:
            seq = entry["seq"]
            require(type(seq) is int and seq >= 0)
            if seq > last:
                continue
            row = [seq, entry["fileName"], entry["sqlHash"], entry["scriptHash"]]
            # The one historical TypeScript repair accepted by migrationRunner.ts.
            if row == [62, "0062_flaky_mimic.sql",
                       "77b8741ac31c159eb422746c0165d102ad65693236c80d0ff055fd70cd43fe68",
                       "0ea82003cac0419a4a483b0afc1743d6fdba0b50085104720d5b2561e721072d"]:
                if available[62][3] == "0a72ba2d89237b4b7322ffbbeb644c94e01be7d159851e220f51c03edfa80b78":
                    row[3] = available[62][3]
            recorded.append(row)
        require(recorded == applied)
        return last, fingerprint(applied), meta["version"]
    finally:
        db.close()


def inspect_home(home, edition, available):
    directory = home / ".config/CindyHost" / edition
    require(directory.resolve(strict=True) == directory)
    proofs = sorted(database(path, available) for path in directory.glob("cindy-*.db") if ".lock" not in path.name)
    require(proofs, "host-no-profile")
    return {"schema": proofs[-1][0], "history": fingerprint(proofs)}


def probe(edition, available):
    # A private script directory and staging release are deliberately inaccessible to ubuntu.
    # Feed only the trusted code and computed migration identities to an isolated interpreter.
    owner = pwd.getpwnam("ubuntu")
    child = subprocess.run(
        [sys.executable, "-I", "-c", Path(__file__).read_text(), "inspect", edition],
        cwd="/", env={}, user=owner.pw_uid, group=owner.pw_gid, extra_groups=[],
        input=json.dumps(available), text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=45)
    require(child.returncode == 0, "host-too-old" if child.returncode == 2 else "host-history")
    proof = json.loads(child.stdout)
    require(type(proof["schema"]) is int and 0 <= proof["schema"] < len(available)
            and re.fullmatch(HEX, proof["history"]))
    return {"schema": proof["schema"], "history": proof["history"]}


def protected(path):
    for item in (path, *path.parents):
        if item.exists() or item.is_symlink():
            info = item.lstat()
            require(info.st_uid == 0 and not (info.st_mode & 0o022 or stat.S_ISLNK(info.st_mode)), "host-path")


def active(edition):
    protected(UNIT)
    path = UNIT
    text = UNIT.read_text()
    if "ExecStart=/usr/local/lib/cindy-cloud-host/run serve" in text:
        protected(RUN)
        path = RUN
        text = RUN.read_text()
        pattern = rf"^\s+{edition}\) release=/opt/cindy-cloud-host/({HEX}) ;;$"
    else:
        pattern = rf"^ExecStart=/opt/cindy-cloud-host/({HEX})/cindy-host serve$"
    found = re.findall(pattern, text, re.M)
    require(len(found) == 1, "host-launcher")
    return path, text, found[0]


def verify(folder, inventory, edition, version=None, manifest_folder=None):
    manifest_file = (manifest_folder or folder) / INVENTORY
    protected(manifest_file)
    manifest = manifest_file.read_bytes()
    require(digest(manifest) == inventory, "host-inventory")
    files = json.loads(manifest)
    require({"release.json", "bin/node", "bin/host.mjs", "cindy-host", CHROME} <= files.keys(), "host-inventory")
    actual = set()
    for path in folder.rglob("*"):
        require(not path.is_symlink(), "host-path")
        info = path.lstat()
        require(info.st_uid == os.geteuid() and not info.st_mode & 0o022, "host-path")
        if path.is_dir() or path == folder / INVENTORY:
            continue
        name = str(path.relative_to(folder))
        require(path.is_file() and name in files, "host-inventory")
        with path.open("rb") as source:
            sha = hashlib.sha256()
            while chunk := source.read(1024 * 1024):
                sha.update(chunk)
        require(sha.hexdigest() == files[name], "host-inventory")
        if name in ("cindy-host", "bin/node", CHROME):
            require(path.stat().st_mode & 0o111, "host-inventory")
        actual.add(name)
    require(actual == set(files), "host-inventory")
    return metadata(folder, edition, version)


def metadata(folder, edition, version=None):
    protected(folder / "release.json")
    meta = json.loads((folder / "release.json").read_bytes())
    require((meta["region"], meta["arch"], meta["platform"], meta["chromiumExecutable"])
            == (edition, "x64", "linux", CHROME), "host-edition")
    require(not version or meta["version"] == version, "host-version")
    return tuple(map(int, meta["version"].split(".")))


class Direct(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise Refused("host-download")


def download(pin, temp):
    size = pin["archiveSize"]
    require(0 < size <= 2 * 1024**3 and pin["archiveUrl"].startswith("https://"), "host-release")
    require(shutil.disk_usage(temp).free >= 4 * size, "host-space")
    archive = temp / "host.tgz"
    sha = hashlib.sha256()
    with urllib.request.build_opener(Direct).open(pin["archiveUrl"], timeout=60) as response, archive.open("xb") as out:
        while chunk := response.read(1024 * 1024):
            require(out.tell() + len(chunk) <= size, "host-archive")
            out.write(chunk)
            sha.update(chunk)
        require(out.tell() == size and sha.hexdigest() == pin["archiveSha256"], "host-archive")
    stage = temp / "unpack"
    stage.mkdir()
    with tarfile.open(archive, "r:gz") as tar:
        total = 0
        for item in tar:
            total += item.size
            require(total <= 8 * 1024**3 and (item.isdir() or item.isreg()), "host-archive")
            require(not item.name.startswith("/") and ".." not in Path(item.name).parts, "host-archive")
            if item.isdir():
                continue
            target = stage / item.name
            target.parent.mkdir(parents=True, exist_ok=True)
            with tar.extractfile(item) as source, target.open("xb") as out:
                shutil.copyfileobj(source, out)
            target.chmod(0o755 if item.mode & 0o111 else 0o644)
    roots = list(stage.iterdir())
    require(len(roots) == 1 and roots[0].is_dir(), "host-archive")
    return roots[0]


def atomic(path, text, mode):
    protected(path)
    with tempfile.TemporaryDirectory(dir=path.parent) as temporary:
        new = Path(temporary) / "new"
        new.write_text(text)
        new.chmod(mode)
        new.replace(path)


def switch(path, text, old, inventory):
    # The new release needs its own exact Chromium profile. Leave SSH and all identities alone.
    profile = Path("/etc/apparmor.d") / ("cindy-host-chromium-" + inventory)
    atomic(profile, f"""abi <abi/4.0>,
include <tunables/global>
profile cindy-host-chromium-{inventory} /opt/cindy-cloud-host/{inventory}/{CHROME} flags=(unconfined) {{
  userns,
}}
""", 0o644)
    subprocess.run(["/usr/sbin/apparmor_parser", "-r", profile], check=True, timeout=60)
    require(text.count(old) == (1 if path == RUN else 2), "host-launcher")
    atomic(path, text.replace(old, inventory), 0o755 if path == RUN else 0o644)


def refresh_unit(path):
    # The region runner changes in place and leaves ExecStart alone. Older units
    # contain the release path, which a running user manager can still have cached.
    if path != UNIT:
        return
    owner = pwd.getpwnam("ubuntu")
    manager = subprocess.run(
        ["/usr/bin/systemctl", "show", f"user@{owner.pw_uid}.service", "--property=ActiveState", "--value"],
        text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30)
    require(manager.returncode == 0 and manager.stdout.strip(), "host-reload")
    if manager.stdout.strip() in ("inactive", "failed"):
        return  # The next user manager will read the unit from disk.
    runtime = f"/run/user/{owner.pw_uid}"
    result = subprocess.run(
        ["/usr/bin/systemctl", "--user", "daemon-reload"], cwd="/",
        user=owner.pw_uid, group=owner.pw_gid, extra_groups=[],
        env={"XDG_RUNTIME_DIR": runtime, "DBUS_SESSION_BUS_ADDRESS": f"unix:path={runtime}/bus"},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
    require(result.returncode == 0, "host-reload")


def prepare(plan, restoring):
    edition, pin = plan["edition"], plan["release"]
    inventory = pin["inventorySha256"]
    require(edition in ("cn", "global") and re.fullmatch(HEX, inventory), "host-release")
    require(platform.machine() in ("x86_64", "amd64"), "host-arch")
    protected(BASE)
    path, text, old = active(edition)
    current = BASE / old
    protected(current)
    # Early offline installers omitted SHA256SUMS.json. Use protected metadata only
    # to prevent downgrades. Never accept that release without verifying every file.
    omitted = not (current / INVENTORY).exists()
    version = metadata(current, edition) if omitted else verify(current, old, edition)
    offered = tuple(map(int, pin["version"].split(".")))
    if not omitted and (restoring or old == inventory):
        try:
            proof = probe(edition, migrations(current))
            if restoring:
                require(proof == plan["proof"], "host-backup-changed")
                # A previous attempt may have stopped after writing the unit but before reloading it.
                refresh_unit(path)
            else:
                require(version == offered, "host-version")
            return proof
        except Refused as error:
            if old == inventory or str(error) not in ("host-too-old", "host-history"):
                raise
    require(offered >= version, "host-downgrade")
    target = BASE / inventory
    protected(target)
    # A preflight never installs, switches or starts anything on the source machine.
    with tempfile.TemporaryDirectory(dir=BASE) as directory:
        candidate = target if (target / INVENTORY).exists() else download(pin, Path(directory))
        verify(candidate, inventory, edition, pin["version"])
        if candidate != target and target.exists():
            # Older installation of exactly the selected artifact. Validate it in place
            # with the downloaded pin. The read-only preflight never repairs source files.
            verify(target, inventory, edition, pin["version"], manifest_folder=candidate)
            candidate = target
        proof = probe(edition, migrations(candidate))
        if restoring:
            require(proof == plan["proof"], "host-backup-changed")
            if candidate != target:
                candidate.rename(target)
            if old != inventory:
                switch(path, text, old, inventory)
            refresh_unit(path)
            os.sync()
        return proof


def main():
    os.umask(0o022)
    if sys.argv[1] == "inspect":
        try:
            proof = inspect_home(Path("/home/ubuntu"), sys.argv[2], json.load(sys.stdin))
            print(json.dumps(proof))
            return 0
        except Refused as error:
            return 2 if str(error) == "host-too-old" else 1
        except Exception:
            return 1
    try:
        require(os.geteuid() == 0 and sys.argv[1] in ("restore", "check"), "host-mode")
        proof = prepare(json.load(sys.stdin), sys.argv[1] == "restore")
        result = {"result": "compatible", "proof": proof}
    except Refused as error:
        result = {"result": "failed", "reason": str(error)}
    except Exception:
        result = {"result": "failed", "reason": "host-unavailable"}
    print(PREFIX + json.dumps(result))
    return int(result["result"] == "failed")


if __name__ == "__main__":
    sys.exit(main())
