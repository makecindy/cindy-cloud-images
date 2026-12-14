#!/usr/bin/env python3
"""Automated Tencent Cloud Lighthouse image builder using TC3-HMAC-SHA256 + TAT.

Resets the dedicated builder instance to a clean Ubuntu 24.04 OS blueprint, runs
automation/prepare_builder.py via TAT RunCommand to install both cn and global Cindy
releases and arm common/seal-on-next-boot.py, reboots the builder so it seals itself
and powers off cleanly, and creates a private Lighthouse blueprint.
"""

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.request

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from automation.releases import (  # noqa: E402
    format_image_description,
    format_image_name,
    name_matches_release,
)

LIGHTHOUSE_HOST = "lighthouse.tencentcloudapi.com"
LIGHTHOUSE_VERSION = "2020-03-24"
TAT_HOST = "tat.tencentcloudapi.com"
TAT_VERSION = "2020-10-28"

FREE_BLUEPRINT_QUOTA = 5
KEYCHAIN_SERVICE = "cindy-tencent-image-builder"
REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
REPO_REF_RE = re.compile(r"^[A-Za-z0-9_./-]+$")
INSTANCE_ID_RE = re.compile(r"^lhins-[a-z0-9]+$")
FORBIDDEN_USER_TAGS = {"DesktopEntitlement", "CindyOrder"}
UNFINISHED_TAT_STATES = {"PENDING", "DELIVERING", "DELIVER_DELAYED", "RUNNING", "CANCELLING"}


class TencentApiError(RuntimeError):
    """Raised when a Tencent Cloud API returns an error response."""

    def __init__(self, code, message, request_id=""):
        self.code = code
        self.api_message = message
        self.request_id = request_id
        super().__init__(f"Tencent Cloud API error {code}: {message} (RequestId: {request_id})")


@dataclass(frozen=True)
class TencentCredentials:
    secret_id: str
    secret_key: str
    token: str = ""

    def __repr__(self):
        return "TencentCredentials(secret_id='***', secret_key='***', token='***')"


def _read_keychain_secret(account, run=subprocess.run):
    result = run(
        ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", account, "-w"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return ""
    return result.stdout.strip()


def load_tencent_credentials(env=None, use_keychain=True, platform=None, run=subprocess.run):
    source = env if env is not None else os.environ
    secret_id = (source.get("TENCENTCLOUD_SECRET_ID") or "").strip()
    secret_key = (source.get("TENCENTCLOUD_SECRET_KEY") or "").strip()
    token = (source.get("TENCENTCLOUD_TOKEN") or "").strip()
    if secret_id and secret_key:
        return TencentCredentials(secret_id=secret_id, secret_key=secret_key, token=token)
    if secret_id or secret_key:
        raise ValueError("Both TENCENTCLOUD_SECRET_ID and TENCENTCLOUD_SECRET_KEY must be set")

    current_platform = platform if platform is not None else sys.platform
    if use_keychain and current_platform == "darwin":
        kc_id = _read_keychain_secret("secret-id", run=run)
        kc_key = _read_keychain_secret("secret-key", run=run)
        if kc_id and kc_key:
            return TencentCredentials(secret_id=kc_id, secret_key=kc_key)

    raise ValueError(
        "Tencent Cloud credentials not found. Configure TENCENTCLOUD_SECRET_ID and "
        "TENCENTCLOUD_SECRET_KEY in the builder machine environment (or macOS Keychain "
        f"service '{KEYCHAIN_SERVICE}')."
    )


def sign_tc3_request(credentials, service, host, action, version, region, payload_bytes, timestamp=None):
    """Build signed TC3-HMAC-SHA256 HTTP headers for Tencent Cloud API v3."""
    ts = int(timestamp if timestamp is not None else time.time())
    date = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
    content_type = "application/json; charset=utf-8"

    canonical_headers = f"content-type:{content_type}\nhost:{host}\nx-tc-action:{action.lower()}\n"
    signed_headers = "content-type;host;x-tc-action"
    hashed_payload = hashlib.sha256(payload_bytes).hexdigest()
    canonical_request = (
        f"POST\n/\n\n{canonical_headers}\n{signed_headers}\n{hashed_payload}"
    )

    credential_scope = f"{date}/{service}/tc3_request"
    string_to_sign = (
        f"TC3-HMAC-SHA256\n{ts}\n{credential_scope}\n"
        f"{hashlib.sha256(canonical_request.encode('utf-8')).hexdigest()}"
    )

    def _hmac(key, msg):
        return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()

    secret_date = _hmac(("TC3" + credentials.secret_key).encode("utf-8"), date)
    secret_service = _hmac(secret_date, service)
    secret_signing = _hmac(secret_service, "tc3_request")
    signature = hmac.new(secret_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    headers = {
        "Authorization": (
            f"TC3-HMAC-SHA256 Credential={credentials.secret_id}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        ),
        "Content-Type": content_type,
        "Host": host,
        "X-TC-Action": action,
        "X-TC-Timestamp": str(ts),
        "X-TC-Version": version,
        "X-TC-Region": region,
    }
    if credentials.token:
        headers["X-TC-Token"] = credentials.token
    return headers


class TencentCloudClient:
    """Minimal zero-dependency client for Tencent Cloud Lighthouse and TAT APIs."""

    def __init__(self, credentials, region, opener=None, timeout=30):
        self.credentials = credentials
        self.region = region
        self._opener = opener or urllib.request.urlopen
        self._timeout = timeout

    def call(self, service, action, params=None):
        if service == "lighthouse":
            host, version = LIGHTHOUSE_HOST, LIGHTHOUSE_VERSION
        elif service == "tat":
            host, version = TAT_HOST, TAT_VERSION
        else:
            raise ValueError(f"Unsupported Tencent Cloud service: {service}")

        payload_bytes = json.dumps(params or {}, separators=(",", ":")).encode("utf-8")
        headers = sign_tc3_request(
            self.credentials, service, host, action, version, self.region, payload_bytes
        )
        req = urllib.request.Request(f"https://{host}/", data=payload_bytes, headers=headers, method="POST")
        try:
            with self._opener(req, timeout=self._timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            raise RuntimeError(f"Tencent Cloud HTTP {error.code} calling {service}:{action}") from error

        response = body.get("Response")
        if not isinstance(response, dict):
            raise RuntimeError(f"Malformed Tencent Cloud response for {service}:{action}")
        err = response.get("Error")
        if isinstance(err, dict):
            raise TencentApiError(
                err.get("Code", "Unknown"),
                err.get("Message", ""),
                response.get("RequestId", ""),
            )
        return response

    def list_private_blueprints(self):
        found = []
        offset = 0
        limit = 100
        while True:
            resp = self.call(
                "lighthouse",
                "DescribeBlueprints",
                {
                    "Filters": [{"Name": "blueprint-type", "Values": ["PRIVATE"]}],
                    "Offset": offset,
                    "Limit": limit,
                },
            )
            batch = resp.get("BlueprintSet") or []
            found.extend(batch)
            total = resp.get("TotalCount", 0)
            if not batch or len(found) >= total:
                break
            offset += limit
        return found

    def resolve_ubuntu_2404_blueprint(self):
        offset = 0
        limit = 100
        candidates = []
        while True:
            resp = self.call(
                "lighthouse",
                "DescribeBlueprints",
                {
                    "Filters": [{"Name": "blueprint-type", "Values": ["PURE_OS"]}],
                    "Offset": offset,
                    "Limit": limit,
                },
            )
            batch = resp.get("BlueprintSet") or []
            for bp in batch:
                if bp.get("BlueprintState") != "NORMAL":
                    continue
                label = f"{bp.get('BlueprintName', '')} {bp.get('OsName', '')}".lower()
                if "ubuntu" in label and "24.04" in label and "arm" not in label:
                    candidates.append(bp)
            total = resp.get("TotalCount", 0)
            if not batch or offset + limit >= total:
                break
            offset += limit
        if not candidates:
            raise RuntimeError(
                "Could not auto-discover an Ubuntu 24.04 PURE_OS blueprint; pass --tencent-base-blueprint-id"
            )
        # Prefer LTS image without extra suffixes.
        candidates.sort(key=lambda bp: (len(bp.get("BlueprintName", "")), bp.get("BlueprintId", "")))
        return candidates[0]["BlueprintId"]

    def describe_instance(self, instance_id):
        resp = self.call("lighthouse", "DescribeInstances", {"InstanceIds": [instance_id]})
        instances = resp.get("InstanceSet") or []
        if len(instances) != 1:
            raise RuntimeError(f"Builder instance {instance_id} not found in {self.region}")
        return instances[0]


def verify_builder_instance(instance, expected_id):
    """Guard against accidentally resetting a user's Cindy cloud computer."""
    if instance.get("InstanceId") != expected_id:
        raise RuntimeError(f"Unexpected instance returned: {instance.get('InstanceId')}")
    tags = instance.get("Tags") or []
    for tag in tags:
        key = tag.get("Key") or tag.get("TagKey")
        if key in FORBIDDEN_USER_TAGS:
            raise RuntimeError(
                f"Refusing to operate on instance {expected_id}: it carries user tag '{key}'"
            )
    name = (instance.get("InstanceName") or "").lower()
    if name.startswith("cindy-desktop-") or name.startswith("cindy-host-"):
        raise RuntimeError(
            f"Refusing to operate on instance {expected_id}: name '{name}' looks like a user machine"
        )


def build_remote_prepare_script(pair, repo_slug, repo_ref):
    """Generate the root shell script executed via TAT on the freshly reset Ubuntu 24.04 builder."""
    if not REPO_SLUG_RE.fullmatch(repo_slug):
        raise ValueError(f"Invalid GitHub repository slug: {repo_slug!r}")
    if not REPO_REF_RE.fullmatch(repo_ref):
        raise ValueError(f"Invalid Git ref: {repo_ref!r}")
    lock_b64 = base64.b64encode(json.dumps(pair.to_dict()).encode("utf-8")).decode("ascii")
    tarball_url = f"https://codeload.github.com/{repo_slug}/tar.gz/{repo_ref}"
    return "\n".join(
        [
            "#!/usr/bin/env bash",
            "set -euo pipefail",
            "rm -rf /tmp/cindy-build",
            "mkdir -p /tmp/cindy-build/repo /tmp/cindy-build/stage",
            "cd /tmp",
            f"printf '%s' {shlex.quote(lock_b64)} | base64 -d > /tmp/cindy-build/lock.json",
            f"curl --fail --silent --show-error --retry 3 --location {shlex.quote(tarball_url)} "
            "| tar -xzf - --strip-components=1 -C /tmp/cindy-build/repo",
            "python3 /tmp/cindy-build/repo/automation/prepare_builder.py "
            f"--runtime {shlex.quote(pair.runtime)} "
            f"--arch {shlex.quote(pair.arch)} "
            "--manifest-lock /tmp/cindy-build/lock.json "
            "--work-dir /tmp/cindy-build/stage "
            "--arm-seal "
            "--remove /tmp/cindy-build",
        ]
    )


def _decode_tat_output(raw):
    if not raw:
        return ""
    try:
        return base64.b64decode(raw).decode("utf-8", errors="replace")
    except Exception:
        return str(raw)


def _run_tat_command(
    client,
    instance_id,
    command_name,
    script,
    timeout_seconds,
    agent_wait_seconds=300,
    poll_interval=10,
    sleep=time.sleep,
    monotonic=time.monotonic,
):
    content_b64 = base64.b64encode(script.encode("utf-8")).decode("ascii")
    deadline = monotonic() + agent_wait_seconds
    invocation_id = None
    while True:
        try:
            resp = client.call(
                "tat",
                "RunCommand",
                {
                    "InstanceIds": [instance_id],
                    "Content": content_b64,
                    "CommandType": "SHELL",
                    "CommandName": command_name,
                    "Username": "root",
                    "Timeout": timeout_seconds,
                    "SaveCommand": False,
                },
            )
            invocation_id = resp.get("InvocationId")
            if not invocation_id:
                raise RuntimeError("TAT RunCommand returned no InvocationId")
            break
        except TencentApiError as error:
            if error.code.startswith(("UnauthorizedOperation", "AuthFailure")):
                raise
            if monotonic() >= deadline:
                raise RuntimeError(
                    f"TAT agent on {instance_id} did not become ready within {agent_wait_seconds}s: {error}"
                ) from error
            sleep(poll_interval)

    task_deadline = monotonic() + timeout_seconds + 120
    while True:
        resp = client.call(
            "tat",
            "DescribeInvocationTasks",
            {
                "Filters": [
                    {"Name": "invocation-id", "Values": [invocation_id]},
                    {"Name": "instance-id", "Values": [instance_id]},
                ],
                "HideOutput": False,
                "Limit": 2,
            },
        )
        tasks = resp.get("InvocationTaskSet") or []
        if tasks:
            task = tasks[0]
            status = task.get("TaskStatus", "")
            if status not in UNFINISHED_TAT_STATES:
                result = task.get("TaskResult") or {}
                output = _decode_tat_output(result.get("Output", ""))
                exit_code = result.get("ExitCode")
                return {
                    "invocation_id": invocation_id,
                    "status": status,
                    "exit_code": exit_code,
                    "output": output,
                }
        if monotonic() >= task_deadline:
            raise TimeoutError(f"TAT invocation {invocation_id} timed out after {timeout_seconds}s")
        sleep(poll_interval)


def _wait_for_instance(client, instance_id, predicate, timeout_seconds, poll_interval, sleep, monotonic, label):
    deadline = monotonic() + timeout_seconds
    last = None
    while True:
        last = client.describe_instance(instance_id)
        if predicate(last):
            return last
        if monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out waiting for {instance_id} ({label}); last state="
                f"{last.get('InstanceState')} op={last.get('LatestOperation')}/{last.get('LatestOperationState')}"
            )
        sleep(poll_interval)


def build_tencent_image(
    pair,
    instance_id,
    region="ap-singapore",
    base_blueprint_id="",
    repo_slug="makecindy/cindy-cloud-images",
    repo_ref="main",
    force=False,
    dry_run=False,
    copy_regions=(),
    client=None,
    credentials=None,
    build_date=None,
    poll_interval=10,
    build_timeout=2400,
    seal_timeout=600,
    seal_refusal_check_after=120,
    sleep=time.sleep,
    monotonic=time.monotonic,
    log=print,
):
    """Orchestrate a full Tencent Cloud Lighthouse image build for one runtime."""
    if not INSTANCE_ID_RE.fullmatch(instance_id or ""):
        raise ValueError(f"Invalid Tencent Lighthouse builder instance ID: {instance_id!r}")

    api = client or TencentCloudClient(credentials or load_tencent_credentials(), region=region)
    existing = api.list_private_blueprints()
    normal_private = [bp for bp in existing if bp.get("BlueprintState") == "NORMAL"]
    existing_names = [bp.get("BlueprintName", "") for bp in existing if bp.get("BlueprintName")]
    quota_warning = (
        f"Region {region} already has {len(normal_private)} private blueprints "
        f"(free quota is {FREE_BLUEPRINT_QUOTA}; extra blueprints are billed hourly)."
        if len(normal_private) >= FREE_BLUEPRINT_QUOTA
        else ""
    )

    if not force:
        for bp in normal_private:
            if name_matches_release(bp.get("BlueprintName", ""), pair):
                unchecked = [r for r in dict.fromkeys(copy_regions) if r and r != region]
                if unchecked:
                    log(
                        f"[tencent/{pair.runtime}] {bp.get('BlueprintName')} is already built; not syncing it again "
                        f"to {', '.join(unchecked)}. Lighthouse does not report which regions an image was synced "
                        "to, so check those regions and sync by hand if a copy is missing."
                    )
                return {
                    "provider": "tencent-lighthouse",
                    "region": region,
                    "runtime": pair.runtime,
                    "status": "skipped",
                    "reason": "up_to_date",
                    "fingerprint": pair.fingerprint,
                    "cn_version": pair.cn.version,
                    "global_version": pair.global_.version,
                    "blueprint_id": bp.get("BlueprintId"),
                    "image_name": bp.get("BlueprintName"),
                    "private_blueprint_count": len(normal_private),
                    "quota_warning": quota_warning,
                    "unchecked_copy_regions": unchecked,
                }

    image_name = format_image_name(pair, build_date=build_date, existing_names=existing_names)
    description = format_image_description(pair, git_ref=repo_ref)

    if dry_run:
        return {
            "provider": "tencent-lighthouse",
            "region": region,
            "runtime": pair.runtime,
            "status": "dry_run",
            "fingerprint": pair.fingerprint,
            "cn_version": pair.cn.version,
            "global_version": pair.global_.version,
            "planned_image_name": image_name,
            "planned_description": description,
            "builder_instance_id": instance_id,
            "private_blueprint_count": len(normal_private),
            "quota_warning": quota_warning,
        }

    instance = api.describe_instance(instance_id)
    verify_builder_instance(instance, instance_id)
    os_blueprint = base_blueprint_id or api.resolve_ubuntu_2404_blueprint()

    log(f"[tencent/{pair.runtime}] Resetting builder {instance_id} to Ubuntu 24.04 ({os_blueprint})...")
    api.call("lighthouse", "ResetInstance", {"InstanceId": instance_id, "BlueprintId": os_blueprint})
    _wait_for_instance(
        api,
        instance_id,
        lambda inst: inst.get("InstanceState") == "RUNNING"
        and inst.get("BlueprintId") == os_blueprint
        and inst.get("LatestOperationState") == "SUCCESS",
        timeout_seconds=600,
        poll_interval=poll_interval,
        sleep=sleep,
        monotonic=monotonic,
        label="ResetInstance",
    )

    log(f"[tencent/{pair.runtime}] Running recipe & arming next-boot seal via TAT...")
    script = build_remote_prepare_script(pair, repo_slug=repo_slug, repo_ref=repo_ref)
    tat_res = _run_tat_command(
        api,
        instance_id,
        command_name=f"cindy-build-{pair.runtime}",
        script=script,
        timeout_seconds=build_timeout,
        poll_interval=poll_interval,
        sleep=sleep,
        monotonic=monotonic,
    )
    if tat_res["status"] != "SUCCESS" or tat_res["exit_code"] != 0:
        tail = tat_res["output"][-4000:]
        raise RuntimeError(
            f"Builder preparation failed on {instance_id} "
            f"(status={tat_res['status']} exit={tat_res['exit_code']}):\n{tail}"
        )

    log(f"[tencent/{pair.runtime}] Rebooting {instance_id} to trigger next-boot seal & poweroff...")
    api.call("lighthouse", "RebootInstances", {"InstanceIds": [instance_id]})
    seal_start = monotonic()
    seal_deadline = seal_start + seal_timeout
    checked_refusal = False
    while True:
        inst = api.describe_instance(instance_id)
        state = inst.get("InstanceState")
        if state == "STOPPED":
            break
        if (
            not checked_refusal
            and state == "RUNNING"
            and monotonic() - seal_start >= seal_refusal_check_after
        ):
            checked_refusal = True
            probe = _run_tat_command(
                api,
                instance_id,
                command_name="cindy-check-seal-refused",
                script="if [ -f /var/lib/cindy-cloud-seal-refused ]; then cat /var/lib/cindy-cloud-seal-refused; exit 42; fi",
                timeout_seconds=30,
                agent_wait_seconds=30,
                poll_interval=poll_interval,
                sleep=sleep,
                monotonic=monotonic,
            )
            if probe["exit_code"] == 42:
                raise RuntimeError(f"Next-boot seal refused image on {instance_id}:\n{probe['output'].strip()}")
        if monotonic() >= seal_deadline:
            raise TimeoutError(
                f"Builder {instance_id} did not power off after next-boot seal within {seal_timeout}s "
                f"(last state={state})"
            )
        sleep(poll_interval)

    log(f"[tencent/{pair.runtime}] Creating blueprint '{image_name}' from stopped builder...")
    created = api.call(
        "lighthouse",
        "CreateBlueprint",
        {
            "BlueprintName": image_name,
            "Description": description,
            "InstanceId": instance_id,
            "ForcePowerOff": False,
        },
    )
    blueprint_id = created.get("BlueprintId")
    if not blueprint_id:
        raise RuntimeError("CreateBlueprint returned no BlueprintId")

    bp_deadline = monotonic() + 1800
    while True:
        bp_resp = api.call("lighthouse", "DescribeBlueprints", {"BlueprintIds": [blueprint_id]})
        bp_set = bp_resp.get("BlueprintSet") or []
        bp_state = bp_set[0].get("BlueprintState") if bp_set else ""
        if bp_state == "NORMAL":
            break
        if bp_state in {"CREATE_FAILED", "SYNC_FAILED"}:
            raise RuntimeError(f"Blueprint {blueprint_id} entered failed state: {bp_state}")
        if monotonic() >= bp_deadline:
            raise TimeoutError(f"Timed out waiting for blueprint {blueprint_id} to become NORMAL")
        sleep(poll_interval)

    copied = []
    targets = [r for r in copy_regions if r and r != region]
    if targets:
        log(f"[tencent/{pair.runtime}] Syncing blueprint {blueprint_id} to {', '.join(targets)}...")
        sync_resp = api.call(
            "lighthouse",
            "SyncBlueprint",
            {"BlueprintId": blueprint_id, "DestinationRegions": targets},
        )
        copied = sync_resp.get("DestinationRegionBlueprintSet") or []

    return {
        "provider": "tencent-lighthouse",
        "region": region,
        "runtime": pair.runtime,
        "status": "built",
        "fingerprint": pair.fingerprint,
        "cn_version": pair.cn.version,
        "global_version": pair.global_.version,
        "blueprint_id": blueprint_id,
        "image_name": image_name,
        "description": description,
        "copied_blueprints": copied,
        "private_blueprint_count": len(normal_private) + 1,
        "quota_warning": quota_warning,
    }
