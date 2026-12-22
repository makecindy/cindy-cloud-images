#!/usr/bin/env python3
"""Fetch, validate, fingerprint, and download official Cindy Desktop and Host releases.

Reads the official cn and global release manifests published on Cindy's release CDNs,
verifies every field against the same invariants enforced by the image recipes and
delivery service, computes a deterministic build fingerprint, and generates image names
compatible with both Tencent Cloud Lighthouse and AWS Lightsail.
"""

from argparse import ArgumentParser
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import tarfile
import tempfile
import time
import urllib.error
from urllib.parse import urljoin, urlparse
import urllib.request

REPO_ROOT = Path(__file__).resolve().parent.parent
REGIONS = ("cn", "global")
RUNTIMES = ("desktop", "host")
ARCHES = ("x64", "arm64")

DEFAULT_CDNS = {
    "cn": "https://hotfix.cindy.com.cn/cindy",
    "global": "https://hotfix.cindy.app/cindy",
}

VERSION_RE = re.compile(r"^\d{1,4}\.\d{1,4}\.\d{1,6}$")
SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
IMAGE_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{1,59}$")
MAX_IMAGE_NAME_LEN = 60
MAX_DESCRIPTION_LEN = 60
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_ARTIFACT_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB
MAX_HOST_UNPACKED_BYTES = 8 * 1024 * 1024 * 1024  # 8 GiB


class ReleaseManifestError(ValueError):
    """Raised when an official release manifest or downloaded artifact fails validation."""


class _IncompleteDownloadError(OSError):
    """Raised when an HTTP artifact stream ends before its expected byte length."""


@dataclass(frozen=True)
class DesktopRelease:
    region: str
    arch: str
    version: str
    file: str
    url: str
    sha256: str
    manifest_url: str

    def to_dict(self):
        return {
            "region": self.region,
            "arch": self.arch,
            "version": self.version,
            "file": self.file,
            "url": self.url,
            "sha256": self.sha256,
            "manifest_url": self.manifest_url,
        }

    @classmethod
    def from_dict(cls, data):
        return cls(
            region=data["region"],
            arch=data["arch"],
            version=data["version"],
            file=data["file"],
            url=data["url"],
            sha256=data["sha256"],
            manifest_url=data["manifest_url"],
        )


@dataclass(frozen=True)
class HostRelease:
    region: str
    arch: str
    version: str
    file: str
    url: str
    archive_sha256: str
    archive_size: int
    inventory_sha256: str
    published_at: str
    manifest_url: str

    def to_dict(self):
        return {
            "region": self.region,
            "arch": self.arch,
            "version": self.version,
            "file": self.file,
            "url": self.url,
            "archive_sha256": self.archive_sha256,
            "archive_size": self.archive_size,
            "inventory_sha256": self.inventory_sha256,
            "published_at": self.published_at,
            "manifest_url": self.manifest_url,
        }

    @classmethod
    def from_dict(cls, data):
        return cls(
            region=data["region"],
            arch=data["arch"],
            version=data["version"],
            file=data["file"],
            url=data["url"],
            archive_sha256=data["archive_sha256"],
            archive_size=int(data["archive_size"]),
            inventory_sha256=data["inventory_sha256"],
            published_at=data.get("published_at", ""),
            manifest_url=data["manifest_url"],
        )


@dataclass(frozen=True)
class ReleasePair:
    runtime: str
    arch: str
    cn: object
    global_: object
    fingerprint: str
    # Digest of the recipe the image is built with (recipe_digest); part of the fingerprint when known.
    recipe: str = ""

    def to_dict(self):
        return {
            "schema": 1,
            "runtime": self.runtime,
            "arch": self.arch,
            "fingerprint": self.fingerprint,
            "cn": self.cn.to_dict(),
            "global": self.global_.to_dict(),
            **({"recipe": self.recipe} if self.recipe else {}),
        }

    @classmethod
    def from_dict(cls, data):
        if data.get("schema") != 1:
            raise ReleaseManifestError("Unsupported release lock schema")
        runtime = data.get("runtime")
        arch = data.get("arch")
        if runtime not in RUNTIMES or arch not in ARCHES:
            raise ReleaseManifestError("Invalid runtime or architecture in release lock")
        release_cls = DesktopRelease if runtime == "desktop" else HostRelease
        cn = release_cls.from_dict(data["cn"])
        gl = release_cls.from_dict(data["global"])
        recipe = data.get("recipe", "")
        expected_fp = compute_fingerprint(runtime, arch, cn, gl, recipe)
        if data.get("fingerprint") != expected_fp:
            raise ReleaseManifestError("Release lock fingerprint mismatch")
        return cls(runtime=runtime, arch=arch, cn=cn, global_=gl, fingerprint=expected_fp, recipe=recipe)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ReleaseManifestError(f"Unexpected HTTP redirect ({code}) while fetching {req.full_url}")


def _validate_https_same_origin(base_url, rel_path):
    base = urlparse(base_url)
    if base.scheme != "https" or not base.netloc:
        raise ReleaseManifestError(f"Manifest URL must use https: {base_url}")
    resolved = urljoin(base_url, rel_path)
    target = urlparse(resolved)
    if target.scheme != "https" or target.netloc != base.netloc:
        raise ReleaseManifestError(f"Artifact URL escapes manifest origin: {resolved}")
    return resolved


def manifest_url(runtime, region, arch="x64", cdns=None):
    if runtime not in RUNTIMES:
        raise ReleaseManifestError(f"Unsupported runtime: {runtime}")
    if region not in REGIONS:
        raise ReleaseManifestError(f"Unsupported region: {region}")
    if arch not in ARCHES:
        raise ReleaseManifestError(f"Unsupported arch: {arch}")
    base = (cdns or DEFAULT_CDNS)[region].rstrip("/")
    filename = f"manifest-linux-{arch}.json" if runtime == "desktop" else f"manifest-host-linux-{arch}.json"
    return f"{base}/{filename}"


def parse_desktop_manifest(raw, url, region, arch="x64"):
    if not isinstance(raw, dict):
        raise ReleaseManifestError(f"Desktop manifest for {region} is not a JSON object")
    app = raw.get("app")
    if not isinstance(app, dict):
        raise ReleaseManifestError(f"Desktop manifest for {region} is missing 'app'")
    version = app.get("version")
    if not isinstance(version, str) or not VERSION_RE.fullmatch(version):
        raise ReleaseManifestError(f"Invalid desktop version for {region}: {version!r}")
    installer = app.get("installer")
    if not isinstance(installer, dict):
        raise ReleaseManifestError(f"Desktop manifest for {region} is missing 'app.installer'")
    file_path = installer.get("file")
    expected_re = re.compile(rf"^app/linux-{re.escape(arch)}/[a-zA-Z0-9._-]+\.deb$")
    if not isinstance(file_path, str) or not expected_re.fullmatch(file_path):
        raise ReleaseManifestError(f"Invalid desktop installer path for {region}: {file_path!r}")
    sha256 = installer.get("sha256")
    if not isinstance(sha256, str) or not SHA256_RE.fullmatch(sha256):
        raise ReleaseManifestError(f"Invalid desktop installer sha256 for {region}")
    artifact_url = _validate_https_same_origin(url, file_path)
    return DesktopRelease(
        region=region,
        arch=arch,
        version=version,
        file=file_path,
        url=artifact_url,
        sha256=sha256,
        manifest_url=url,
    )


def parse_host_manifest(raw, url, region, arch="x64"):
    if not isinstance(raw, dict):
        raise ReleaseManifestError(f"Host manifest for {region} is not a JSON object")
    if raw.get("schema") != 1:
        raise ReleaseManifestError(f"Unsupported host manifest schema for {region}: {raw.get('schema')!r}")
    version = raw.get("version")
    if not isinstance(version, str) or not VERSION_RE.fullmatch(version):
        raise ReleaseManifestError(f"Invalid host version for {region}: {version!r}")
    if raw.get("edition") != region:
        raise ReleaseManifestError(
            f"Host manifest edition mismatch for {region}: got {raw.get('edition')!r}"
        )
    if raw.get("arch") != arch:
        raise ReleaseManifestError(f"Host manifest arch mismatch for {region}: got {raw.get('arch')!r}")
    archive = raw.get("archive")
    if not isinstance(archive, dict):
        raise ReleaseManifestError(f"Host manifest for {region} is missing 'archive'")
    expected_file = f"host/linux-{arch}/cindy-host-{version}-linux-{arch}-{region}.tar.gz"
    file_path = archive.get("file")
    if file_path != expected_file:
        raise ReleaseManifestError(
            f"Unexpected host archive path for {region}: {file_path!r} (expected {expected_file!r})"
        )
    archive_sha256 = archive.get("sha256")
    if not isinstance(archive_sha256, str) or not SHA256_RE.fullmatch(archive_sha256):
        raise ReleaseManifestError(f"Invalid host archive sha256 for {region}")
    archive_size = archive.get("size")
    if (
        isinstance(archive_size, bool)
        or not isinstance(archive_size, int)
        or archive_size <= 0
        or archive_size > MAX_ARTIFACT_BYTES
    ):
        raise ReleaseManifestError(f"Invalid host archive size for {region}: {archive_size!r}")
    inventory_sha256 = raw.get("inventorySha256")
    if not isinstance(inventory_sha256, str) or not SHA256_RE.fullmatch(inventory_sha256):
        raise ReleaseManifestError(f"Invalid host inventorySha256 for {region}")
    published_at = raw.get("publishedAt", "")
    if not isinstance(published_at, str) or len(published_at) > 40:
        raise ReleaseManifestError(f"Invalid host publishedAt for {region}")
    artifact_url = _validate_https_same_origin(url, file_path)
    return HostRelease(
        region=region,
        arch=arch,
        version=version,
        file=file_path,
        url=artifact_url,
        archive_sha256=archive_sha256,
        archive_size=archive_size,
        inventory_sha256=inventory_sha256,
        published_at=published_at,
        manifest_url=url,
    )


def recipe_digest(runtime, repo_root=REPO_ROOT):
    """Digest of the files that shape an image of this runtime, so a recipe change builds a new image.

    Tests, documentation and the updater of delivered Hosts never reach an image."""
    root = Path(repo_root)
    files = [root / "automation" / "prepare_builder.py"]
    for part in ("common", runtime):
        files.extend(path for path in (root / part).rglob("*") if path.is_file())
    digest = hashlib.sha256()
    for path in sorted(files):
        name = path.relative_to(root).as_posix()
        if (
            path.name.startswith(("test_", "."))
            or path.suffix in {".md", ".pyc"}
            or name in {"host/update-host.py", "host/build-update-command.py"}
        ):
            continue
        digest.update(f"{name}\0{hashlib.sha256(path.read_bytes()).hexdigest()}\n".encode("utf-8"))
    return digest.hexdigest()


def compute_fingerprint(runtime, arch, cn_release, global_release, recipe=""):
    if runtime == "desktop":
        if cn_release.sha256 == global_release.sha256:
            raise ReleaseManifestError("The cn and global Desktop releases must have distinct digests")
        payload = (
            f"desktop:{arch}:cn={cn_release.version}:{cn_release.sha256}"
            f":global={global_release.version}:{global_release.sha256}"
        )
    elif runtime == "host":
        if cn_release.inventory_sha256 == global_release.inventory_sha256:
            raise ReleaseManifestError("The cn and global Host releases must have distinct inventories")
        payload = (
            f"host:{arch}:cn={cn_release.version}:{cn_release.archive_sha256}:{cn_release.inventory_sha256}"
            f":global={global_release.version}:{global_release.archive_sha256}:{global_release.inventory_sha256}"
        )
    else:
        raise ReleaseManifestError(f"Unsupported runtime: {runtime}")
    if recipe:
        payload += f":recipe={recipe}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:8]


def _default_fetch_json(url, timeout=15):
    opener = urllib.request.build_opener(_NoRedirectHandler())
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "cindy-cloud-images"})
    with opener.open(req, timeout=timeout) as response:
        if response.status != 200:
            raise ReleaseManifestError(f"HTTP {response.status} fetching {url}")
        raw_bytes = response.read(MAX_MANIFEST_BYTES + 1)
    if len(raw_bytes) > MAX_MANIFEST_BYTES:
        raise ReleaseManifestError(f"Manifest exceeds size limit: {url}")
    try:
        return json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ReleaseManifestError(f"Invalid JSON in manifest {url}: {error}") from error


def fetch_release_pair(runtime, arch="x64", cdns=None, fetch_json=_default_fetch_json):
    if runtime not in RUNTIMES:
        raise ReleaseManifestError(f"Unsupported runtime: {runtime}")
    parser = parse_desktop_manifest if runtime == "desktop" else parse_host_manifest
    resolved = {}
    for region in REGIONS:
        url = manifest_url(runtime, region, arch=arch, cdns=cdns)
        raw = fetch_json(url)
        resolved[region] = parser(raw, url, region, arch=arch)
    recipe = recipe_digest(runtime)
    fp = compute_fingerprint(runtime, arch, resolved["cn"], resolved["global"], recipe)
    return ReleasePair(
        runtime=runtime,
        arch=arch,
        cn=resolved["cn"],
        global_=resolved["global"],
        fingerprint=fp,
        recipe=recipe,
    )


def format_image_name(pair, build_date=None, existing_names=()):
    """Build a cloud image/snapshot name accepted by Tencent Lighthouse (<= 60 chars),
    AWS Lightsail, and cindy-server's runtime + edition parsers (`cn`, `global`)."""
    date_tag = build_date or datetime.now(timezone.utc).strftime("%y%m%d")
    fp = pair.fingerprint
    cn_v = pair.cn.version
    gl_v = pair.global_.version

    if cn_v == gl_v:
        base = f"cindy-{pair.runtime}-cn-global-{cn_v}-{date_tag}-{fp}"
        compact = f"cindy-{pair.runtime}-cn-global-{cn_v}-{fp}"
    else:
        base = f"cindy-{pair.runtime}-cn-{cn_v}-global-{gl_v}-{date_tag}-{fp}"
        compact = f"cindy-{pair.runtime}-cn-{cn_v}-global-{gl_v}-{fp}"

    candidate = base if len(base) <= MAX_IMAGE_NAME_LEN else compact
    if len(candidate) > MAX_IMAGE_NAME_LEN:
        candidate = f"cindy-{pair.runtime}-cn-global-{date_tag}-{fp}"

    taken = set(existing_names)
    if candidate not in taken:
        if not IMAGE_NAME_RE.fullmatch(candidate):
            raise ReleaseManifestError(f"Generated invalid image name: {candidate}")
        return candidate

    for rev in range(2, 100):
        suffix = f"-r{rev}"
        stem = candidate if len(candidate) + len(suffix) <= MAX_IMAGE_NAME_LEN else compact
        if len(stem) + len(suffix) > MAX_IMAGE_NAME_LEN:
            stem = f"cindy-{pair.runtime}-cn-global-{fp}"
        attempt = f"{stem}{suffix}"
        if attempt not in taken:
            if not IMAGE_NAME_RE.fullmatch(attempt):
                raise ReleaseManifestError(f"Generated invalid image name: {attempt}")
            return attempt
    raise ReleaseManifestError("Too many existing images share the same release fingerprint")


def format_image_description(pair, git_ref=""):
    """Short description within Tencent Lighthouse's 60-character limit."""
    cn_v = pair.cn.version
    gl_v = pair.global_.version
    ver_part = f"v={cn_v}" if cn_v == gl_v else f"cn={cn_v} gl={gl_v}"
    parts = [f"cindy-{pair.runtime}", ver_part, f"fp={pair.fingerprint}"]
    if git_ref:
        parts.append(f"ref={git_ref[:10]}")
    text = " ".join(parts)
    if len(text) <= MAX_DESCRIPTION_LEN:
        return text
    # Drop ref if needed, then truncate safely while keeping fp intact.
    short = " ".join(parts[:3])
    if len(short) <= MAX_DESCRIPTION_LEN:
        return short
    return f"cindy-{pair.runtime} fp={pair.fingerprint}"[:MAX_DESCRIPTION_LEN]


def name_matches_release(image_name, pair):
    """Return True if an existing image/snapshot name represents this exact release pair."""
    if not image_name:
        return False
    tokens = set(re.split(r"[-_.]", image_name.lower()))
    return (
        "cindy" in tokens
        and pair.runtime in tokens
        and "cn" in tokens
        and "global" in tokens
        and pair.fingerprint.lower() in tokens
    )


def file_sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def download_verified(
    url,
    destination,
    expected_sha256,
    expected_size=None,
    opener=None,
    timeout=300,
    max_attempts=3,
    retry_delay=2,
    sleep=time.sleep,
):
    """Download an artifact over HTTPS without redirects and verify its SHA-256 and optional size."""
    parsed = urlparse(url)
    if parsed.scheme != "https" and opener is None:
        raise ReleaseManifestError(f"Refusing non-HTTPS artifact URL: {url}")
    if not SHA256_RE.fullmatch(expected_sha256):
        raise ReleaseManifestError("Invalid expected SHA-256")
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")
    dest = Path(destination)
    dest.parent.mkdir(parents=True, exist_ok=True)
    http_opener = opener or urllib.request.build_opener(_NoRedirectHandler())
    req = urllib.request.Request(url, headers={"User-Agent": "cindy-cloud-images"})

    for attempt in range(1, max_attempts + 1):
        fd, tmp_name = tempfile.mkstemp(prefix=".download-", dir=dest.parent)
        tmp_path = Path(tmp_name)
        try:
            digest = hashlib.sha256()
            total = 0
            content_length = None
            with os.fdopen(fd, "wb") as out, http_opener.open(req, timeout=timeout) as response:
                status = getattr(response, "status", 200)
                if status != 200:
                    raise ReleaseManifestError(f"HTTP {status} downloading {url}")
                headers = getattr(response, "headers", None)
                if headers is not None:
                    raw_length = headers.get("Content-Length")
                    if raw_length is not None and str(raw_length).strip().isdigit():
                        content_length = int(str(raw_length).strip())
                while chunk := response.read(1024 * 1024):
                    total += len(chunk)
                    if total > MAX_ARTIFACT_BYTES:
                        raise ReleaseManifestError(f"Downloaded artifact exceeds size limit: {url}")
                    if expected_size is not None and total > expected_size:
                        raise ReleaseManifestError(
                            f"Downloaded artifact exceeds declared size ({expected_size} bytes): {url}"
                        )
                    digest.update(chunk)
                    out.write(chunk)
            if content_length is not None and total < content_length:
                raise _IncompleteDownloadError(
                    f"Download truncated for {url}: got {total} of {content_length} bytes"
                )
            if expected_size is not None and total != expected_size:
                if content_length is None and total < expected_size:
                    raise _IncompleteDownloadError(
                        f"Downloaded artifact size mismatch for {url}: got {total}, expected {expected_size}"
                    )
                raise ReleaseManifestError(
                    f"Downloaded artifact size mismatch for {url}: got {total}, expected {expected_size}"
                )
            actual_sha = digest.hexdigest()
            if actual_sha != expected_sha256:
                raise ReleaseManifestError(
                    f"Downloaded artifact SHA-256 mismatch for {url}: got {actual_sha}, expected {expected_sha256}"
                )
            tmp_path.replace(dest)
            return dest
        except ReleaseManifestError:
            tmp_path.unlink(missing_ok=True)
            raise
        except _IncompleteDownloadError as err:
            tmp_path.unlink(missing_ok=True)
            if attempt >= max_attempts:
                raise ReleaseManifestError(str(err)) from err
            sleep(retry_delay * attempt)
        except (http.client.HTTPException, urllib.error.URLError, OSError, TimeoutError):
            tmp_path.unlink(missing_ok=True)
            if attempt >= max_attempts:
                raise
            sleep(retry_delay * attempt)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
    return dest


def host_archive_unpacked_size(archive_path, limit=MAX_HOST_UNPACKED_BYTES):
    """Return how many bytes a Host archive's files take once unpacked, refusing archives over the limit."""
    with tarfile.open(archive_path, "r:gz") as tar:
        total = sum(member.size for member in tar.getmembers() if member.isfile())
    if total > limit:
        raise ReleaseManifestError(
            f"Host archive unpacks to {total} bytes, over the {limit}-byte limit: {archive_path}"
        )
    return total


def ensure_free_space(path, needed_bytes, disk_usage=shutil.disk_usage):
    """Refuse to continue when the filesystem holding path has less than needed_bytes free."""
    free = disk_usage(path).free
    if free < needed_bytes:
        raise ReleaseManifestError(
            f"Not enough free disk space at {path}: need {needed_bytes} bytes, {free} available"
        )


def extract_host_archive(
    archive_path,
    extract_dir,
    expected_inventory_sha256,
    limit=MAX_HOST_UNPACKED_BYTES,
    disk_usage=shutil.disk_usage,
):
    """Safely unpack a verified Cindy Host .tar.gz archive and locate the release directory."""
    if not SHA256_RE.fullmatch(expected_inventory_sha256):
        raise ReleaseManifestError("Invalid expected inventory SHA-256")
    dest = Path(extract_dir)
    dest.mkdir(parents=True, exist_ok=True)
    root_real = dest.resolve()

    with tarfile.open(archive_path, "r:gz") as tar:
        members = tar.getmembers()
        if not members:
            raise ReleaseManifestError("Host archive is empty")
        for member in members:
            name = member.name
            if name.startswith("/") or ".." in Path(name).parts:
                raise ReleaseManifestError(f"Unsafe path in Host archive: {name}")
            if not (member.isfile() or member.isdir()):
                raise ReleaseManifestError(f"Disallowed tar entry type in Host archive: {name}")
            target = (dest / name).resolve()
            if target != root_real and not target.is_relative_to(root_real):
                raise ReleaseManifestError(f"Archive entry escapes target directory: {name}")
        unpacked = sum(member.size for member in members if member.isfile())
        if unpacked > limit:
            raise ReleaseManifestError(
                f"Host archive unpacks to {unpacked} bytes, over the {limit}-byte limit: {archive_path}"
            )
        ensure_free_space(dest, unpacked, disk_usage=disk_usage)
        for member in members:
            target = dest / member.name
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                extracted = tar.extractfile(member)
                if extracted is None:
                    raise ReleaseManifestError(f"Cannot read file member from Host archive: {member.name}")
                with extracted, target.open("wb") as out:
                    while chunk := extracted.read(1024 * 1024):
                        out.write(chunk)
                target.chmod(0o755 if member.mode & 0o111 else 0o644)

    # Archives may contain SHA256SUMS.json at root or under a single top-level directory.
    candidates = [dest]
    entries = [p for p in dest.iterdir() if p.is_dir()]
    if len(entries) == 1:
        candidates.append(entries[0])

    for candidate in candidates:
        inventory = candidate / "SHA256SUMS.json"
        if inventory.is_file() and not inventory.is_symlink():
            actual = file_sha256(inventory)
            if actual != expected_inventory_sha256:
                raise ReleaseManifestError(
                    f"Extracted Host SHA256SUMS.json mismatch: got {actual}, expected {expected_inventory_sha256}"
                )
            return candidate
    raise ReleaseManifestError("Extracted Host archive does not contain SHA256SUMS.json")


def main(argv=None):
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", choices=[*RUNTIMES, "both"], default="both")
    parser.add_argument("--arch", choices=ARCHES, default="x64")
    parser.add_argument("--cn-cdn", default=DEFAULT_CDNS["cn"])
    parser.add_argument("--global-cdn", default=DEFAULT_CDNS["global"])
    parser.add_argument("--output", type=Path, help="Write JSON output to file instead of stdout")
    args = parser.parse_args(argv)

    cdns = {"cn": args.cn_cdn, "global": args.global_cdn}
    selected = list(RUNTIMES) if args.runtime == "both" else [args.runtime]
    result = {}
    for runtime in selected:
        pair = fetch_release_pair(runtime, arch=args.arch, cdns=cdns)
        result[runtime] = {
            **pair.to_dict(),
            "suggested_image_name": format_image_name(pair),
            "suggested_description": format_image_description(pair),
        }
    text = json.dumps(result, indent=2) + "\n"
    if args.output:
        args.output.write_text(text)
    else:
        print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
