#!/usr/bin/env python3
"""Automated AWS Lightsail image snapshot builder.

Launches a temporary Ubuntu 24.04 Lightsail instance in the minimum supported bundle
(small_3_0 for Host, medium_3_0 for Desktop) tagged Project=CindyImageBuilder, streams
the checked-out recipe repository and locked cn+global release manifest over an ephemeral
SSH keypair (checking the builder's host keys as Lightsail recorded them), prepares the
image and arms common/seal-on-next-boot.py, reboots until the builder seals and powers off,
snapshots the stopped instance, and deletes the temporary builder and keypair.
"""

import base64
import binascii
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from automation.boot_test import (  # noqa: E402
    TEST_TIMEOUTS,
    fetch_report,
    TESTED_TAG_KEY,
    TESTED_TAG_VALUE,
    is_tested_snapshot,
    user_data_script,
)
from automation.releases import (  # noqa: E402
    REGIONS,
    format_image_name,
    name_matches_release,
)

UBUNTU_2404_BLUEPRINT = "ubuntu_24_04"
DEFAULT_BUNDLES = {
    "host": "small_3_0",      # 2 GB RAM / 60 GB SSD
    "desktop": "medium_3_0",  # 4 GB RAM / 80 GB SSD
}
DEFAULT_REGION = "ap-southeast-1"
LIGHTSAIL_TARGET_PREFIX = "Lightsail_20161128."
EXCLUDED_TAR_PARTS = {".git", "__pycache__", ".pytest_cache", ".mypy_cache"}
HOST_KEY_ALGORITHM_RE = re.compile(r"[a-z0-9][a-z0-9@.-]*")


class LightsailApiError(RuntimeError):
    """Raised when an AWS Lightsail API call fails."""

    def __init__(self, code, message):
        self.code = code
        self.api_message = message
        super().__init__(f"AWS Lightsail API error {code}: {message}")


@dataclass(frozen=True)
class AwsCredentials:
    access_key_id: str
    secret_access_key: str
    session_token: str = ""

    def __repr__(self):
        return "AwsCredentials(access_key_id='***', secret_access_key='***', session_token='***')"


def _camel_to_kebab(action):
    step1 = re.sub(r"(.)([A-Z][a-z]+)", r"\1-\2", action)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1-\2", step1).lower()


def sign_aws_sigv4(credentials, region, action, payload_bytes, now=None):
    """Build AWS Signature Version 4 headers for a Lightsail JSON 1.1 POST request."""
    dt = now or datetime.now(timezone.utc)
    amz_date = dt.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = dt.strftime("%Y%m%d")
    service = "lightsail"
    host = f"lightsail.{region}.amazonaws.com"
    target = LIGHTSAIL_TARGET_PREFIX + action
    content_type = "application/x-amz-json-1.1"
    payload_hash = hashlib.sha256(payload_bytes).hexdigest()

    headers = {
        "content-type": content_type,
        "host": host,
        "x-amz-date": amz_date,
        "x-amz-target": target,
    }
    if credentials.session_token:
        headers["x-amz-security-token"] = credentials.session_token

    sorted_keys = sorted(headers)
    canonical_headers = "".join(f"{k}:{headers[k]}\n" for k in sorted_keys)
    signed_headers = ";".join(sorted_keys)
    canonical_request = f"POST\n/\n\n{canonical_headers}\n{signed_headers}\n{payload_hash}"

    credential_scope = f"{date_stamp}/{region}/{service}/aws4_request"
    string_to_sign = (
        f"AWS4-HMAC-SHA256\n{amz_date}\n{credential_scope}\n"
        f"{hashlib.sha256(canonical_request.encode('utf-8')).hexdigest()}"
    )

    def _hmac(key, msg):
        return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()

    k_date = _hmac(("AWS4" + credentials.secret_access_key).encode("utf-8"), date_stamp)
    k_region = _hmac(k_date, region)
    k_service = _hmac(k_region, service)
    k_signing = _hmac(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    result = {
        "Authorization": (
            f"AWS4-HMAC-SHA256 Credential={credentials.access_key_id}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        ),
        "Content-Type": content_type,
        "Host": host,
        "X-Amz-Date": amz_date,
        "X-Amz-Target": target,
    }
    if credentials.session_token:
        result["X-Amz-Security-Token"] = credentials.session_token
    return result


class LightsailClient:
    """AWS Lightsail client using AWS CLI (supporting profiles/roles/env) with SigV4 fallback."""

    def __init__(
        self,
        region=DEFAULT_REGION,
        aws_bin=None,
        env=None,
        run=subprocess.run,
        opener=None,
        timeout=60,
    ):
        self.region = region
        self._env = dict(env) if env is not None else None
        self._run = run
        self._opener = opener or urllib.request.urlopen
        self._timeout = timeout
        self._aws_bin = aws_bin if aws_bin is not None else shutil.which("aws")

    def with_region(self, region):
        return LightsailClient(
            region=region,
            aws_bin=self._aws_bin,
            env=self._env,
            run=self._run,
            opener=self._opener,
            timeout=self._timeout,
        )

    def call(self, action, params=None):
        payload = params or {}
        if self._aws_bin:
            return self._call_cli(action, payload)
        return self._call_sigv4(action, payload)

    def _call_cli(self, action, payload):
        cmd = [
            self._aws_bin,
            "lightsail",
            _camel_to_kebab(action),
            "--region",
            self.region,
            "--output",
            "json",
        ]
        if payload:
            cmd.extend(["--cli-input-json", json.dumps(payload, separators=(",", ":"))])
        result = self._run(
            cmd,
            capture_output=True,
            text=True,
            env=self._env,
            timeout=self._timeout,
        )
        if result.returncode != 0:
            stderr = (result.stderr or "").strip()
            match = re.search(r"\(([A-Za-z0-9_]+)\)", stderr)
            code = match.group(1) if match else "AwsCliError"
            raise LightsailApiError(code, stderr or f"aws lightsail {_camel_to_kebab(action)} failed")
        out = (result.stdout or "").strip()
        return json.loads(out) if out else {}

    def _call_sigv4(self, action, payload):
        source = self._env if self._env is not None else os.environ
        access_key = (source.get("AWS_ACCESS_KEY_ID") or "").strip()
        secret_key = (source.get("AWS_SECRET_ACCESS_KEY") or "").strip()
        session_token = (source.get("AWS_SESSION_TOKEN") or "").strip()
        if not access_key or not secret_key:
            raise ValueError(
                "AWS credentials not found. Install and configure AWS CLI (profile/IAM role) "
                "or set AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY."
            )
        creds = AwsCredentials(access_key, secret_key, session_token)
        payload_bytes = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        headers = sign_aws_sigv4(creds, self.region, action, payload_bytes)
        url = f"https://lightsail.{self.region}.amazonaws.com/"
        req = urllib.request.Request(url, data=payload_bytes, headers=headers, method="POST")
        try:
            with self._opener(req, timeout=self._timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as error:
            body = error.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(body)
                code = parsed.get("__type") or parsed.get("code") or f"HTTP{error.code}"
                msg = parsed.get("message") or parsed.get("Message") or body
            except json.JSONDecodeError:
                code, msg = f"HTTP{error.code}", body
            raise LightsailApiError(code, msg) from error

    def list_instance_snapshots(self):
        snapshots = []
        page_token = None
        for _ in range(20):
            params = {"pageToken": page_token} if page_token else {}
            resp = self.call("GetInstanceSnapshots", params)
            snapshots.extend(resp.get("instanceSnapshots") or [])
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return snapshots


def create_repo_tarball_bytes(repo_root=REPO_ROOT):
    """Create a deterministic in-memory tar.gz of the repository excluding VCS and cache dirs."""
    root = Path(repo_root).resolve()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for path in sorted(root.rglob("*")):
            rel = path.relative_to(root)
            if any(part in EXCLUDED_TAR_PARTS for part in rel.parts):
                continue
            if path.is_symlink():
                continue
            tar.add(path, arcname=str(rel), recursive=False)
    return buf.getvalue()


def _ssh_base_args(key_path, host, known_hosts, connect_timeout=15):
    return [
        "ssh",
        "-i",
        str(key_path),
        "-o",
        "BatchMode=yes",
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        f"UserKnownHostsFile={known_hosts}",
        "-o",
        "GlobalKnownHostsFile=/dev/null",
        "-o",
        f"ConnectTimeout={connect_timeout}",
        f"ubuntu@{host}",
    ]


def _known_host_line(host, host_key):
    algorithm = (host_key.get("algorithm") or "").strip()
    fields = (host_key.get("publicKey") or "").split()
    if not HOST_KEY_ALGORITHM_RE.fullmatch(algorithm) or not fields:
        return None
    blob = fields[1] if len(fields) > 1 and fields[0] == algorithm else fields[0]
    try:
        raw = base64.b64decode(blob, validate=True)
    except (binascii.Error, ValueError):
        return None
    if len(raw) < 4:
        return None
    name_len = int.from_bytes(raw[:4], "big")
    if raw[4 : 4 + name_len] != algorithm.encode("ascii"):
        return None
    return f"{host} {algorithm} {blob}"


def _pin_builder_host_keys(
    api,
    instance_name,
    host,
    known_hosts,
    timeout_seconds=300,
    poll_interval=5,
    sleep=time.sleep,
    monotonic=time.monotonic,
):
    """Write the builder's SSH host keys, as recorded by Lightsail, to a private known_hosts file."""
    deadline = monotonic() + timeout_seconds
    while True:
        details = (
            api.call("GetInstanceAccessDetails", {"instanceName": instance_name, "protocol": "ssh"}).get(
                "accessDetails"
            )
            or {}
        )
        lines = [
            line
            for line in (_known_host_line(host, key) for key in details.get("hostKeys") or [])
            if line
        ]
        if lines:
            path = Path(known_hosts)
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            os.chmod(path, 0o600)
            return len(lines)
        if monotonic() >= deadline:
            raise TimeoutError(
                f"Lightsail reported no usable SSH host keys for {instance_name} within {timeout_seconds}s"
            )
        sleep(poll_interval)


def _generate_ephemeral_rsa_keypair(temp_dir, run=subprocess.run):
    key_path = Path(temp_dir) / "builder_rsa"
    run(
        [
            "ssh-keygen",
            "-q",
            "-t",
            "rsa",
            "-b",
            "3072",
            "-N",
            "",
            "-C",
            "cindy-image-builder",
            "-f",
            str(key_path),
        ],
        check=True,
    )
    os.chmod(key_path, 0o600)
    pub_text = Path(f"{key_path}.pub").read_text(encoding="utf-8").strip()
    return key_path, pub_text


def _wait_for_ssh(key_path, ip, known_hosts, timeout_seconds=300, poll_interval=5, run=subprocess.run, sleep=time.sleep, monotonic=time.monotonic):
    deadline = monotonic() + timeout_seconds
    while True:
        res = run(
            [*_ssh_base_args(key_path, ip, known_hosts, connect_timeout=10), "true"],
            capture_output=True,
            text=True,
        )
        if res.returncode == 0:
            return
        if monotonic() >= deadline:
            raise TimeoutError(f"SSH on {ip} did not become ready within {timeout_seconds}s")
        sleep(poll_interval)


def _upload_and_prepare_via_ssh(key_path, ip, known_hosts, pair, repo_root=REPO_ROOT, run=subprocess.run):
    tar_bytes = create_repo_tarball_bytes(repo_root)
    lock_bytes = (json.dumps(pair.to_dict(), indent=2) + "\n").encode("utf-8")

    # 1. Stream repository tarball into /tmp/cindy-build/repo
    run(
        [
            *_ssh_base_args(key_path, ip, known_hosts),
            "rm -rf /tmp/cindy-build && mkdir -p /tmp/cindy-build/repo /tmp/cindy-build/stage && "
            "tar -xzf - -C /tmp/cindy-build/repo",
        ],
        input=tar_bytes,
        check=True,
    )
    # 2. Write locked release manifest
    run(
        [
            *_ssh_base_args(key_path, ip, known_hosts),
            "cat > /tmp/cindy-build/lock.json",
        ],
        input=lock_bytes,
        check=True,
    )
    # 3. Execute on-builder preparation + arm next-boot seal
    prepare_cmd = (
        "sudo python3 /tmp/cindy-build/repo/automation/prepare_builder.py "
        f"--runtime {shlex.quote(pair.runtime)} "
        f"--arch {shlex.quote(pair.arch)} "
        "--manifest-lock /tmp/cindy-build/lock.json "
        "--work-dir /tmp/cindy-build/stage "
        "--arm-seal "
        "--remove /tmp/cindy-build"
    )
    run([*_ssh_base_args(key_path, ip, known_hosts), prepare_cmd], check=True)


def _wait_for_snapshot(api, snapshot_name, timeout_seconds=1800, poll_interval=15, sleep=time.sleep, monotonic=time.monotonic):
    deadline = monotonic() + timeout_seconds
    while True:
        resp = api.call("GetInstanceSnapshot", {"instanceSnapshotName": snapshot_name})
        snap = resp.get("instanceSnapshot") or {}
        state = snap.get("state")
        if state == "available":
            return snap
        if state == "error":
            raise RuntimeError(f"Lightsail snapshot '{snapshot_name}' entered error state")
        if monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out waiting for snapshot '{snapshot_name}' to become available (state={state})"
            )
        sleep(poll_interval)


def _find_snapshot(api, snapshot_name):
    try:
        resp = api.call("GetInstanceSnapshot", {"instanceSnapshotName": snapshot_name})
    except LightsailApiError as error:
        if error.code.rsplit("#", 1)[-1] == "NotFoundException":
            return None
        raise
    return resp.get("instanceSnapshot") or None


def _ensure_snapshot_copies(
    api,
    region,
    snapshot_name,
    copy_regions,
    runtime,
    dry_run=False,
    poll_interval=10,
    sleep=time.sleep,
    monotonic=time.monotonic,
    log=print,
):
    """Copy the snapshot to every requested region that lacks it, and wait for each copy."""
    copied = []
    missing = []
    for target_region in dict.fromkeys(copy_regions):
        if not target_region or target_region == region:
            continue
        target_api = api.with_region(target_region)
        existing = _find_snapshot(target_api, snapshot_name)
        if existing and existing.get("state") == "error":
            raise RuntimeError(
                f"Lightsail snapshot '{snapshot_name}' in {target_region} is in error state; "
                "delete it there before copying again"
            )
        if existing is None:
            if dry_run:
                missing.append(target_region)
                continue
            log(f"[aws/{runtime}] Copying snapshot '{snapshot_name}' to {target_region}...")
            target_api.call(
                "CopySnapshot",
                {
                    "sourceRegion": region,
                    "sourceSnapshotName": snapshot_name,
                    "targetSnapshotName": snapshot_name,
                },
            )
        elif dry_run or existing.get("state") == "available":
            copied.append(
                {"region": target_region, "snapshot_name": snapshot_name, "snapshot_arn": existing.get("arn")}
            )
            continue
        copied_snap = _wait_for_snapshot(
            target_api, snapshot_name, poll_interval=poll_interval, sleep=sleep, monotonic=monotonic
        )
        copied.append(
            {
                "region": target_region,
                "snapshot_name": copied_snap.get("name", snapshot_name),
                "snapshot_arn": copied_snap.get("arn"),
            }
        )
    return copied, missing


DEFINITE_CREATE_REJECTIONS = {
    "AccessDeniedException",
    "InvalidInputException",
    "InvalidParameterException",
    "NotFoundException",
    "UnauthenticatedException",
}


def _is_definite_create_rejection(error):
    return isinstance(error, LightsailApiError) and (
        error.code.rsplit("#", 1)[-1] in DEFINITE_CREATE_REJECTIONS
    )


def _instance_exists(api, instance_name):
    """Return True if Lightsail reports the instance exists, False on NotFoundException."""
    try:
        api.call("GetInstanceState", {"instanceName": instance_name})
        return True
    except LightsailApiError as error:
        if error.code.rsplit("#", 1)[-1] == "NotFoundException":
            return False
        raise


def _wait_for_instance_deleted(
    api, instance_name, timeout_seconds=300, poll_interval=5, sleep=time.sleep, monotonic=time.monotonic
):
    """Wait until Lightsail reports the instance no longer exists so it stops counting against quotas."""
    deadline = monotonic() + timeout_seconds
    while True:
        try:
            api.call("GetInstanceState", {"instanceName": instance_name})
        except LightsailApiError as error:
            if error.code.rsplit("#", 1)[-1] == "NotFoundException":
                return
            raise
        if monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out waiting for Lightsail instance '{instance_name}' to be deleted within {timeout_seconds}s"
            )
        sleep(poll_interval)


def _boot_test(
    api, snapshot_name, runtime, bundle_id, availability_zone, poll_interval, sleep, monotonic, log,
    keep=False, read_report=fetch_report,
):
    """Starts a throwaway machine from the snapshot, once per region, and waits for its boot test.

    The test runs as user data and powers the machine off once everything passed; otherwise the machine stays on
    and hands out the test's output (see boot_test.py)."""
    for region in REGIONS:
        name = f"cindy-builder-test-{runtime}-{region}-{secrets.token_hex(4)}"
        log(f"[aws/{runtime}] Boot test ({region}): starting {name} from {snapshot_name}...")
        created = False
        create_error = None
        passed = False
        try:
            try:
                api.call(
                    "CreateInstancesFromSnapshot",
                    {
                        "instanceNames": [name],
                        "availabilityZone": availability_zone,
                        "instanceSnapshotName": snapshot_name,
                        "bundleId": bundle_id,
                        "userData": user_data_script(runtime, region),
                        "tags": [
                            {"key": "Project", "value": "CindyImageBuilder"},
                            {"key": "CindyBuilderRuntime", "value": runtime},
                        ],
                    },
                )
            except Exception as error:
                create_error = error
                raise
            created = True
            started = False
            address = ""
            # Creating the disk from the snapshot and booting come on top of the test itself.
            deadline = monotonic() + TEST_TIMEOUTS[runtime] + 900
            while True:
                try:
                    state = (api.call("GetInstanceState", {"instanceName": name}).get("state") or {}).get("name")
                except LightsailApiError as error:
                    # A machine just asked for may not show yet.
                    if error.code.rsplit("#", 1)[-1] != "NotFoundException":
                        raise
                    state = None
                started = started or state == "running"
                if started and state == "stopped":
                    passed = True
                    break
                if state == "running":
                    if not address:
                        found = api.call("GetInstance", {"instanceName": name}).get("instance") or {}
                        address = found.get("publicIpAddress") or ""
                    report = read_report(address) if address else None
                    if report is not None:
                        raise RuntimeError(
                            f"Boot test of {snapshot_name} did not pass for {region}; it stays off sale:\n{report}"
                        )
                if monotonic() >= deadline:
                    raise RuntimeError(
                        f"Boot test of {snapshot_name} did not pass for {region} (machine state={state}); it stays off "
                        "sale. The machine neither powered off nor reported why."
                    )
                sleep(poll_interval)
        finally:
            should_delete = created
            if not should_delete and create_error is not None and not _is_definite_create_rejection(create_error):
                try:
                    should_delete = _instance_exists(api, name)
                except Exception as lookup_error:
                    log(f"[aws/{runtime}] Warning: failed to check whether {name} was created: {lookup_error}")
            if should_delete and (passed or not keep):
                if passed:
                    api.call("DeleteInstance", {"instanceName": name, "forceDeleteAddOns": True})
                    _wait_for_instance_deleted(
                        api, name, poll_interval=poll_interval, sleep=sleep, monotonic=monotonic
                    )
                else:
                    try:
                        api.call("DeleteInstance", {"instanceName": name, "forceDeleteAddOns": True})
                    except Exception as cleanup_error:
                        log(f"[aws/{runtime}] Warning: failed to delete {name}: {cleanup_error}")
    api.call(
        "TagResource",
        {"resourceName": snapshot_name, "tags": [{"key": TESTED_TAG_KEY, "value": TESTED_TAG_VALUE}]},
    )
    log(f"[aws/{runtime}] {snapshot_name} passed its boot test and is marked for rollout.")


def build_aws_lightsail_image(
    pair,
    region=DEFAULT_REGION,
    availability_zone="",
    bundle_id="",
    force=False,
    dry_run=False,
    copy_regions=(),
    boot_test=True,
    keep_builder_on_failure=False,
    repo_root=REPO_ROOT,
    client=None,
    build_date=None,
    poll_interval=10,
    seal_timeout=600,
    seal_refusal_check_after=120,
    run=subprocess.run,
    sleep=time.sleep,
    monotonic=time.monotonic,
    log=print,
    read_report=fetch_report,
):
    """Orchestrate a full AWS Lightsail snapshot build for one runtime."""
    api = client or LightsailClient(region=region, run=run)
    az = availability_zone or f"{region}a"
    selected_bundle = bundle_id or DEFAULT_BUNDLES[pair.runtime]

    snapshots = api.list_instance_snapshots()
    regional_snaps = [
        s
        for s in snapshots
        if (s.get("location") or {}).get("regionName") == region
        and not s.get("isFromAutoSnapshot")
    ]
    existing_names = [s.get("name", "") for s in regional_snaps if s.get("name")]

    def run_boot_test(name):
        _boot_test(
            api, name, pair.runtime, selected_bundle, az, poll_interval, sleep, monotonic, log,
            keep=keep_builder_on_failure, read_report=read_report,
        )

    if not force:
        # A forced rebuild leaves several snapshots of one release: the newest is the one that counts.
        for snap in sorted(regional_snaps, key=lambda s: str(s.get("createdAt") or ""), reverse=True):
            if (
                snap.get("state") == "available"
                and snap.get("fromBlueprintId") == UBUNTU_2404_BLUEPRINT
                and not snap.get("fromAttachedDisks")
                and name_matches_release(snap.get("name", ""), pair)
            ):
                tested = is_tested_snapshot(snap)
                if not tested and boot_test and not dry_run:
                    # Built by an earlier run whose test failed or never finished.
                    run_boot_test(snap.get("name"))
                    tested = True
                copied, missing = _ensure_snapshot_copies(
                    api,
                    region,
                    snap.get("name"),
                    copy_regions,
                    pair.runtime,
                    dry_run=dry_run,
                    poll_interval=poll_interval,
                    sleep=sleep,
                    monotonic=monotonic,
                    log=log,
                )
                return {
                    "provider": "aws-lightsail",
                    "region": region,
                    "runtime": pair.runtime,
                    "status": "skipped",
                    "reason": "up_to_date",
                    "fingerprint": pair.fingerprint,
                    "cn_version": pair.cn.version,
                    "global_version": pair.global_.version,
                    "snapshot_name": snap.get("name"),
                    "snapshot_arn": snap.get("arn"),
                    "boot_test": "passed" if tested else "not_run",
                    "copied_snapshots": copied,
                    "missing_copy_regions": missing,
                }

    snapshot_name = format_image_name(pair, build_date=build_date, existing_names=existing_names)
    if dry_run:
        return {
            "provider": "aws-lightsail",
            "region": region,
            "runtime": pair.runtime,
            "status": "dry_run",
            "fingerprint": pair.fingerprint,
            "cn_version": pair.cn.version,
            "global_version": pair.global_.version,
            "planned_snapshot_name": snapshot_name,
            "bundle_id": selected_bundle,
            "availability_zone": az,
        }

    run_id = secrets.token_hex(4)
    instance_name = f"cindy-builder-{pair.runtime}-{run_id}"
    key_pair_name = f"cindy-builder-key-{run_id}"
    created_instance = False
    imported_key = False
    succeeded = False

    with tempfile.TemporaryDirectory(prefix="cindy-aws-builder-") as tmp_dir:
        os.chmod(tmp_dir, 0o700)
        known_hosts = Path(tmp_dir) / "known_hosts"
        try:
            key_path, pub_key = _generate_ephemeral_rsa_keypair(tmp_dir, run=run)
            log(f"[aws/{pair.runtime}] Importing ephemeral Lightsail keypair {key_pair_name}...")
            api.call(
                "ImportKeyPair",
                {"keyPairName": key_pair_name, "publicKeyBase64": pub_key},
            )
            imported_key = True

            log(
                f"[aws/{pair.runtime}] Launching temporary builder {instance_name} "
                f"({selected_bundle} in {az})..."
            )
            api.call(
                "CreateInstances",
                {
                    "instanceNames": [instance_name],
                    "availabilityZone": az,
                    "blueprintId": UBUNTU_2404_BLUEPRINT,
                    "bundleId": selected_bundle,
                    "keyPairName": key_pair_name,
                    "tags": [
                        {"key": "Project", "value": "CindyImageBuilder"},
                        {"key": "CindyBuilderRuntime", "value": pair.runtime},
                    ],
                },
            )
            created_instance = True

            boot_deadline = monotonic() + 600
            public_ip = ""
            while True:
                inst = (api.call("GetInstance", {"instanceName": instance_name}).get("instance")) or {}
                state = (inst.get("state") or {}).get("name")
                public_ip = inst.get("publicIpAddress") or ""
                if state == "running" and public_ip:
                    break
                if monotonic() >= boot_deadline:
                    raise TimeoutError(
                        f"Lightsail builder {instance_name} did not reach running state (last={state})"
                    )
                sleep(poll_interval)

            log(f"[aws/{pair.runtime}] Fetching SSH host keys of {instance_name} from Lightsail...")
            _pin_builder_host_keys(
                api,
                instance_name,
                public_ip,
                known_hosts,
                poll_interval=poll_interval,
                sleep=sleep,
                monotonic=monotonic,
            )

            log(f"[aws/{pair.runtime}] Waiting for SSH on {public_ip}...")
            _wait_for_ssh(
                key_path, public_ip, known_hosts, poll_interval=poll_interval, run=run, sleep=sleep, monotonic=monotonic
            )

            log(f"[aws/{pair.runtime}] Streaming recipe and preparing {pair.runtime} image...")
            _upload_and_prepare_via_ssh(key_path, public_ip, known_hosts, pair, repo_root=repo_root, run=run)

            log(f"[aws/{pair.runtime}] Rebooting {instance_name} to trigger next-boot seal & poweroff...")
            api.call("RebootInstance", {"instanceName": instance_name})

            seal_start = monotonic()
            seal_deadline = seal_start + seal_timeout
            checked_refusal = False
            while True:
                state = (
                    api.call("GetInstanceState", {"instanceName": instance_name}).get("state") or {}
                ).get("name")
                if state == "stopped":
                    break
                if (
                    not checked_refusal
                    and state == "running"
                    and monotonic() - seal_start >= seal_refusal_check_after
                ):
                    checked_refusal = True
                    probe = run(
                        [
                            *_ssh_base_args(key_path, public_ip, known_hosts, connect_timeout=10),
                            "if [ -f /var/lib/cindy-cloud-seal-refused ]; then cat /var/lib/cindy-cloud-seal-refused; exit 42; fi",
                        ],
                        capture_output=True,
                        text=True,
                    )
                    if probe.returncode == 42:
                        raise RuntimeError(
                            f"Next-boot seal refused image on {instance_name}:\n{probe.stdout.strip()}"
                        )
                if monotonic() >= seal_deadline:
                    raise TimeoutError(
                        f"Lightsail builder {instance_name} did not power off after seal within {seal_timeout}s "
                        f"(last state={state})"
                    )
                sleep(poll_interval)

            log(f"[aws/{pair.runtime}] Creating snapshot '{snapshot_name}' from stopped builder...")
            api.call(
                "CreateInstanceSnapshot",
                {"instanceSnapshotName": snapshot_name, "instanceName": instance_name},
            )
            snap = _wait_for_snapshot(
                api, snapshot_name, poll_interval=poll_interval, sleep=sleep, monotonic=monotonic
            )
            log(f"[aws/{pair.runtime}] Deleting temporary builder {instance_name} before boot test...")
            api.call("DeleteInstance", {"instanceName": instance_name, "forceDeleteAddOns": True})
            created_instance = False
            _wait_for_instance_deleted(
                api, instance_name, poll_interval=poll_interval, sleep=sleep, monotonic=monotonic
            )
            if boot_test:
                run_boot_test(snapshot_name)

            copied, _ = _ensure_snapshot_copies(
                api,
                region,
                snapshot_name,
                copy_regions,
                pair.runtime,
                poll_interval=poll_interval,
                sleep=sleep,
                monotonic=monotonic,
                log=log,
            )

            succeeded = True
            return {
                "provider": "aws-lightsail",
                "region": region,
                "runtime": pair.runtime,
                "status": "built",
                "fingerprint": pair.fingerprint,
                "cn_version": pair.cn.version,
                "global_version": pair.global_.version,
                "snapshot_name": snap.get("name", snapshot_name),
                "snapshot_arn": snap.get("arn"),
                "size_in_gb": snap.get("sizeInGb"),
                "bundle_id": selected_bundle,
                "boot_test": "passed" if boot_test else "not_run",
                "copied_snapshots": copied,
            }
        finally:
            if created_instance and (succeeded or not keep_builder_on_failure):
                try:
                    log(f"[aws/{pair.runtime}] Cleaning up temporary builder {instance_name}...")
                    api.call("DeleteInstance", {"instanceName": instance_name, "forceDeleteAddOns": True})
                except Exception as cleanup_error:
                    log(f"[aws/{pair.runtime}] Warning: failed to delete {instance_name}: {cleanup_error}")
            if imported_key and (succeeded or not keep_builder_on_failure):
                try:
                    api.call("DeleteKeyPair", {"keyPairName": key_pair_name})
                except Exception as cleanup_error:
                    log(f"[aws/{pair.runtime}] Warning: failed to delete keypair {key_pair_name}: {cleanup_error}")
