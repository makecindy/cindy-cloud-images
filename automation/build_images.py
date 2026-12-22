#!/usr/bin/env python3
"""Top-level CLI for scheduled and on-demand Cindy cloud image builds.

Fetches the latest official cn and global Desktop/Host release manifests, compares their
deterministic fingerprints against existing Tencent Cloud Lighthouse blueprints and/or
AWS Lightsail snapshots, builds only what changed (unless --force is set), and writes a
non-secret JSON + Markdown report for ops and GitHub Actions Step Summary.
"""

from argparse import ArgumentParser
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from automation.aws_lightsail import DEFAULT_BUNDLES, DEFAULT_REGION as AWS_DEFAULT_REGION, build_aws_lightsail_image  # noqa: E402
from automation.releases import (  # noqa: E402
    ARCHES,
    DEFAULT_CDNS,
    RUNTIMES,
    fetch_release_pair,
)
from automation.tencent_lighthouse import build_tencent_image  # noqa: E402

PROVIDERS = ("tencent", "aws")
TENCENT_DEFAULT_REGION = "ap-singapore"
# Every region cindy-server sells Tencent machines in (tencentSites): an image goes on sale in all of them at once.
TENCENT_COPY_REGIONS = (
    "ap-hongkong", "ap-tokyo", "ap-seoul", "ap-jakarta", "ap-johorbahru",
    "na-siliconvalley", "na-ashburn", "sa-saopaulo", "eu-frankfurt",
)
DEFAULT_REPO_SLUG = "makecindy/cindy-cloud-images"
DEFAULT_ENV_FILE = Path("/etc/cindy-image-builder/credentials.env")


def load_env_file(path, environ=None):
    """Load KEY=VALUE pairs from a local ops env file without overriding already-set env vars."""
    target = environ if environ is not None else os.environ
    file_path = Path(path)
    if not file_path.is_file():
        raise FileNotFoundError(f"Credentials/config env file not found: {file_path}")
    loaded_keys = []
    for raw_line in file_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            raise ValueError(f"Invalid line in env file {file_path}")
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key and key not in target:
            target[key] = value
            loaded_keys.append(key)
    return loaded_keys


def detect_git_ref(repo_root=REPO_ROOT, run=subprocess.run):
    try:
        res = run(
            ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        )
        sha = res.stdout.strip()
        if sha:
            return sha
    except Exception:
        pass
    return "main"


def parse_csv_regions(raw, default=()):
    """Comma-separated regions; unset or empty is the default, and "none" is no region."""
    if not (raw or "").strip():
        return list(default)
    if raw.strip().lower() == "none":
        return []
    return [item.strip() for item in raw.split(",") if item.strip()]


def render_markdown_summary(report):
    lines = [
        "# Cindy Cloud Image Build Report",
        "",
        f"- **Timestamp (UTC)**: `{report['generated_at']}`",
        f"- **Architecture**: `{report['arch']}`",
        f"- **Mode**: `{'check-only' if report['check_only'] else 'dry-run' if report['dry_run'] else 'build'}`"
        + (" (`--force`)" if report["force"] else ""),
        "",
        "## Official Release Manifests",
        "",
        "| Runtime | CN Version | Global Version | Fingerprint |",
        "| --- | --- | --- | --- |",
    ]
    for runtime, info in report["releases"].items():
        lines.append(
            f"| `{runtime}` | `{info['cn']['version']}` | `{info['global']['version']}` | `{info['fingerprint']}` |"
        )

    if report["results"]:
        lines.extend(
            [
                "",
                "## Cloud Build Results",
                "",
                "| Provider | Region | Runtime | Status | Artifact | Notes |",
                "| --- | --- | --- | --- | --- | --- |",
            ]
        )
        for item in report["results"]:
            artifact = (
                item.get("blueprint_id")
                or item.get("snapshot_name")
                or item.get("planned_image_name")
                or item.get("planned_snapshot_name")
                or "—"
            )
            notes = []
            if item.get("image_name") and item.get("blueprint_id"):
                notes.append(f"`{item['image_name']}`")
            if item.get("snapshot_arn"):
                notes.append(f"ARN: `{item['snapshot_arn']}`")
            if item.get("reason"):
                notes.append(item["reason"])
            if item.get("quota_warning"):
                notes.append(item["quota_warning"])
            if item.get("missing_copy_regions"):
                notes.append(f"copy missing in: {', '.join(item['missing_copy_regions'])}")
            if item.get("boot_test"):
                notes.append("boot test passed" if item["boot_test"] == "passed" else "boot test not run: will not roll out by itself")
            if item.get("error"):
                notes.append(item["error"].splitlines()[0][:160])
            lines.append(
                f"| `{item['provider']}` | `{item.get('region', '—')}` | `{item['runtime']}` "
                f"| `{item['status']}` | `{artifact}` | {'; '.join(notes) or '—'} |"
            )

    if any(r.get("boot_test") == "passed" for r in report["results"]):
        lines.extend(
            [
                "",
                "## Rollout",
                "",
                "Images whose boot test passed are marked, and cindy-server puts them on sale by itself: first in "
                "Singapore, then in every other region. To hold an image back, pause the automatic rollout on "
                "Platform's cloud computer images page. Signing in to Cindy is not part of the boot test: check it on "
                "a new machine with `docs/cindy-readiness.md`.",
            ]
        )
    return "\n".join(lines) + "\n"


def execute_build(
    args,
    env=None,
    default_env_file=DEFAULT_ENV_FILE,
    fetch_pair=fetch_release_pair,
    tencent_builder=build_tencent_image,
    aws_builder=build_aws_lightsail_image,
    log=print,
):
    environ = env if env is not None else os.environ
    env_file = args.env_file or environ.get("CINDY_BUILDER_ENV_FILE", "")
    if env_file:
        load_env_file(env_file, environ=environ)
    elif default_env_file and Path(default_env_file).is_file():
        load_env_file(default_env_file, environ=environ)

    selected_runtimes = list(RUNTIMES) if args.runtime == "both" else [args.runtime]
    selected_providers = list(PROVIDERS) if args.provider == "both" else [args.provider]
    cdns = {"cn": args.cn_cdn, "global": args.global_cdn}

    pairs = {}
    for runtime in selected_runtimes:
        pairs[runtime] = fetch_pair(runtime, arch=args.arch, cdns=cdns)

    results = []
    failed = False

    if not args.check_only:
        tencent_region = args.tencent_region or environ.get("TENCENT_BUILDER_REGION") or TENCENT_DEFAULT_REGION
        tencent_instance = args.tencent_instance_id or environ.get("TENCENT_BUILDER_INSTANCE_ID", "")
        tencent_base_bp = args.tencent_base_blueprint_id or environ.get("TENCENT_BASE_BLUEPRINT_ID", "")
        tencent_repo = args.tencent_repo_slug or environ.get("CINDY_CLOUD_IMAGES_REPO") or DEFAULT_REPO_SLUG
        tencent_ref = args.tencent_repo_ref or environ.get("CINDY_CLOUD_IMAGES_REF") or detect_git_ref()
        tencent_copy = parse_csv_regions(args.tencent_copy_regions or environ.get("TENCENT_COPY_REGIONS", ""), TENCENT_COPY_REGIONS)

        aws_region = args.aws_region or environ.get("AWS_BUILDER_REGION") or AWS_DEFAULT_REGION
        aws_az = args.aws_az or environ.get("AWS_BUILDER_AZ", "")
        aws_bundles = {
            "host": args.aws_host_bundle or environ.get("AWS_HOST_BUNDLE_ID") or DEFAULT_BUNDLES["host"],
            "desktop": args.aws_desktop_bundle or environ.get("AWS_DESKTOP_BUNDLE_ID") or DEFAULT_BUNDLES["desktop"],
        }
        aws_copy = parse_csv_regions(args.aws_copy_regions or environ.get("AWS_COPY_REGIONS", ""))

        for provider in selected_providers:
            for runtime in selected_runtimes:
                pair = pairs[runtime]
                try:
                    if provider == "tencent":
                        if not tencent_instance:
                            raise ValueError(
                                "TENCENT_BUILDER_INSTANCE_ID (or --tencent-instance-id) is required for Tencent builds"
                            )
                        outcome = tencent_builder(
                            pair,
                            instance_id=tencent_instance,
                            region=tencent_region,
                            base_blueprint_id=tencent_base_bp,
                            repo_slug=tencent_repo,
                            repo_ref=tencent_ref,
                            force=args.force,
                            dry_run=args.dry_run,
                            copy_regions=tencent_copy,
                            boot_test=not args.skip_boot_test,
                            log=log,
                        )
                    elif provider == "aws":
                        outcome = aws_builder(
                            pair,
                            region=aws_region,
                            availability_zone=aws_az,
                            bundle_id=aws_bundles[runtime],
                            force=args.force,
                            dry_run=args.dry_run,
                            copy_regions=aws_copy,
                            boot_test=not args.skip_boot_test,
                            keep_builder_on_failure=args.keep_builder_on_failure,
                            log=log,
                        )
                    else:
                        raise ValueError(f"Unsupported provider: {provider}")
                    results.append(outcome)
                except Exception as error:
                    failed = True
                    log(f"[{provider}/{runtime}] FAILED: {error}")
                    results.append(
                        {
                            "provider": "tencent-lighthouse" if provider == "tencent" else "aws-lightsail",
                            "region": tencent_region if provider == "tencent" else aws_region,
                            "runtime": runtime,
                            "status": "failed",
                            "fingerprint": pair.fingerprint,
                            "cn_version": pair.cn.version,
                            "global_version": pair.global_.version,
                            "error": str(error),
                        }
                    )

    report = {
        "schema": 1,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "arch": args.arch,
        "check_only": args.check_only,
        "dry_run": args.dry_run,
        "force": args.force,
        "releases": {runtime: pair.to_dict() for runtime, pair in pairs.items()},
        "results": results,
    }
    markdown = render_markdown_summary(report)

    if args.summary_json:
        Path(args.summary_json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.summary_json).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    if args.summary_markdown:
        Path(args.summary_markdown).parent.mkdir(parents=True, exist_ok=True)
        Path(args.summary_markdown).write_text(markdown, encoding="utf-8")

    return report, markdown, (1 if failed else 0)


def build_parser():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--provider", choices=[*PROVIDERS, "both"], default="both")
    parser.add_argument("--runtime", choices=[*RUNTIMES, "both"], default="both")
    parser.add_argument("--arch", choices=ARCHES, default="x64")
    parser.add_argument("--force", action="store_true", help="Rebuild even if a matching image/snapshot exists")
    parser.add_argument("--dry-run", action="store_true", help="Inspect releases and cloud state without building")
    parser.add_argument("--check-only", action="store_true", help="Only fetch and validate official release manifests")
    parser.add_argument("--env-file", help="Path to local KEY=VALUE file with builder credentials and instance IDs")
    parser.add_argument("--cn-cdn", default=DEFAULT_CDNS["cn"])
    parser.add_argument("--global-cdn", default=DEFAULT_CDNS["global"])
    parser.add_argument("--summary-json", help="Write structured JSON build report to this path")
    parser.add_argument("--summary-markdown", help="Write Markdown build summary to this path")
    parser.add_argument("--tencent-region", default="")
    parser.add_argument("--tencent-instance-id", default="")
    parser.add_argument("--tencent-base-blueprint-id", default="")
    parser.add_argument("--tencent-repo-slug", default="")
    parser.add_argument("--tencent-repo-ref", default="")
    parser.add_argument("--tencent-copy-regions", default="")
    parser.add_argument("--aws-region", default="")
    parser.add_argument("--aws-az", default="")
    parser.add_argument("--aws-host-bundle", default="")
    parser.add_argument("--aws-desktop-bundle", default="")
    parser.add_argument("--aws-copy-regions", default="")
    parser.add_argument(
        "--skip-boot-test",
        action="store_true",
        help="Do not start a machine from the image; it is then not marked and never rolls out by itself",
    )
    parser.add_argument(
        "--keep-builder-on-failure",
        action="store_true",
        help="Keep the temporary AWS Lightsail builder instance if a build fails (for debugging)",
    )
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    report, markdown, code = execute_build(args)
    print(markdown, end="")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
