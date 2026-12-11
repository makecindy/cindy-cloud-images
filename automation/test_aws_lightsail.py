from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace
import unittest

from automation import aws_lightsail as al, releases


def _desktop_pair():
    cn = releases.DesktopRelease(
        region="cn",
        arch="x64",
        version="0.1.147",
        file="app/linux-x64/cindy-0.1.147-amd64.deb",
        url="https://hotfix.cindy.com.cn/cindy/app/linux-x64/cindy-0.1.147-amd64.deb",
        sha256="a" * 64,
        manifest_url="https://hotfix.cindy.com.cn/cindy/manifest-linux-x64.json",
    )
    gl = releases.DesktopRelease(
        region="global",
        arch="x64",
        version="0.1.147",
        file="app/linux-x64/cindy-0.1.147-amd64.deb",
        url="https://hotfix.cindy.app/cindy/app/linux-x64/cindy-0.1.147-amd64.deb",
        sha256="b" * 64,
        manifest_url="https://hotfix.cindy.app/cindy/manifest-linux-x64.json",
    )
    return releases.ReleasePair("desktop", "x64", cn, gl, releases.compute_fingerprint("desktop", "x64", cn, gl))


class _Clock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


class _FakeLightsailClient:
    def __init__(self, handler, region="ap-southeast-1", snapshots=None):
        self.region = region
        self._handler = handler
        self._snapshots = snapshots or []
        self.calls = []

    def with_region(self, region):
        child = _FakeLightsailClient(self._handler, region=region)
        child.calls = self.calls
        return child

    def list_instance_snapshots(self):
        return list(self._snapshots)

    def call(self, action, params=None):
        self.calls.append((self.region, action, params or {}))
        return self._handler(self.region, action, params or {})


class AwsLightsailTest(unittest.TestCase):
    def test_sigv4_signing_and_cli_kebab_translation(self):
        creds = al.AwsCredentials("AKIATEST", "SECRETTEST", session_token="SESSIONTOK")
        self.assertNotIn("SECRETTEST", repr(creds))
        headers = al.sign_aws_sigv4(
            creds, "ap-southeast-1", "GetInstanceSnapshots", b"{}",
            now=datetime(2026, 12, 11, 2, 0, 0, tzinfo=timezone.utc),
        )
        self.assertTrue(headers["Authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKIATEST/20261211/ap-southeast-1/lightsail/aws4_request"))
        self.assertEqual(headers["X-Amz-Target"], "Lightsail_20161128.GetInstanceSnapshots")
        self.assertEqual(headers["X-Amz-Security-Token"], "SESSIONTOK")

        captured = []

        def fake_run(cmd, capture_output=True, text=True, env=None, timeout=None):
            captured.append(cmd)
            return SimpleNamespace(returncode=0, stdout=json.dumps({"instanceSnapshots": []}), stderr="")

        client = al.LightsailClient(region="ap-southeast-1", aws_bin="/usr/bin/aws", run=fake_run)
        self.assertEqual(client.list_instance_snapshots(), [])
        self.assertEqual(captured[0][:5], ["/usr/bin/aws", "lightsail", "get-instance-snapshots", "--region", "ap-southeast-1"])

    def test_skips_when_matching_snapshot_exists(self):
        pair = _desktop_pair()
        existing = releases.format_image_name(pair, build_date="261211")
        snaps = [
            {
                "name": existing,
                "arn": f"arn:aws:lightsail:ap-southeast-1:123456789012:InstanceSnapshot/{existing}",
                "state": "available",
                "fromBlueprintId": "ubuntu_24_04",
                "isFromAutoSnapshot": False,
                "location": {"regionName": "ap-southeast-1"},
            }
        ]
        api = _FakeLightsailClient(lambda r, a, p: {}, snapshots=snaps)
        res = al.build_aws_lightsail_image(pair, client=api, log=lambda *_: None)
        self.assertEqual(res["status"], "skipped")
        self.assertEqual(res["snapshot_name"], existing)
        self.assertEqual(api.calls, [])

    def test_dry_run_selects_minimum_bundle_without_creating_instance(self):
        pair = _desktop_pair()
        api = _FakeLightsailClient(lambda r, a, p: {})
        res = al.build_aws_lightsail_image(pair, dry_run=True, build_date="261211", client=api, log=lambda *_: None)
        self.assertEqual(res["status"], "dry_run")
        self.assertEqual(res["bundle_id"], "medium_3_0")
        self.assertEqual(api.calls, [])

    def test_full_build_lifecycle_copies_and_cleans_up_builder(self):
        pair = _desktop_pair()
        clock = _Clock()
        state = {"rebooted": False}

        def handler(region, action, params):
            if action == "ImportKeyPair":
                self.assertTrue(params["publicKeyBase64"].startswith("ssh-rsa "))
                return {}
            if action == "CreateInstances":
                self.assertEqual(params["blueprintId"], "ubuntu_24_04")
                self.assertEqual(params["bundleId"], "medium_3_0")
                self.assertIn({"key": "Project", "value": "CindyImageBuilder"}, params["tags"])
                return {}
            if action == "GetInstance":
                return {"instance": {"state": {"name": "running"}, "publicIpAddress": "203.0.113.10"}}
            if action == "RebootInstance":
                state["rebooted"] = True
                return {}
            if action == "GetInstanceState":
                return {"state": {"name": "stopped" if state["rebooted"] else "running"}}
            if action == "CreateInstanceSnapshot":
                return {}
            if action == "GetInstanceSnapshot":
                name = params["instanceSnapshotName"]
                return {
                    "instanceSnapshot": {
                        "name": name,
                        "arn": f"arn:aws:lightsail:{region}:123456789012:InstanceSnapshot/{name}",
                        "state": "available",
                        "sizeInGb": 80,
                    }
                }
            if action == "CopySnapshot":
                return {}
            if action in ("DeleteInstance", "DeleteKeyPair"):
                return {}
            raise AssertionError(f"Unexpected action: {action}")

        def fake_run(cmd, **kwargs):
            if cmd[0] == "ssh-keygen":
                key_path = Path(cmd[cmd.index("-f") + 1])
                key_path.write_text("PRIVATE")
                Path(f"{key_path}.pub").write_text("ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQ test@builder\n")
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if cmd[0] == "ssh":
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            raise AssertionError(f"Unexpected subprocess: {cmd}")

        api = _FakeLightsailClient(handler)
        res = al.build_aws_lightsail_image(
            pair,
            copy_regions=["ap-northeast-1"],
            build_date="261211",
            client=api,
            poll_interval=1,
            run=fake_run,
            sleep=clock.sleep,
            monotonic=clock.now,
            log=lambda *_: None,
        )
        self.assertEqual(res["status"], "built")
        self.assertEqual(res["size_in_gb"], 80)
        self.assertEqual(len(res["copied_snapshots"]), 1)
        self.assertEqual(res["copied_snapshots"][0]["region"], "ap-northeast-1")
        actions = [a for _, a, _ in api.calls]
        self.assertIn("DeleteInstance", actions)
        self.assertIn("DeleteKeyPair", actions)

    def test_cleanup_runs_when_seal_refuses_image(self):
        pair = _desktop_pair()
        clock = _Clock()

        def handler(region, action, params):
            if action in ("ImportKeyPair", "CreateInstances", "RebootInstance", "DeleteInstance", "DeleteKeyPair"):
                return {}
            if action == "GetInstance":
                return {"instance": {"state": {"name": "running"}, "publicIpAddress": "203.0.113.10"}}
            if action == "GetInstanceState":
                return {"state": {"name": "running"}}
            raise AssertionError(f"Unexpected action: {action}")

        def fake_run(cmd, **kwargs):
            if cmd[0] == "ssh-keygen":
                key_path = Path(cmd[cmd.index("-f") + 1])
                key_path.write_text("PRIVATE")
                Path(f"{key_path}.pub").write_text("ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQ test@builder\n")
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if cmd[0] == "ssh":
                remote = cmd[-1]
                if "cindy-cloud-seal-refused" in remote:
                    return SimpleNamespace(returncode=42, stdout="ValueError: sshd allows password auth\n", stderr="")
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            raise AssertionError(f"Unexpected subprocess: {cmd}")

        api = _FakeLightsailClient(handler)
        with self.assertRaises(RuntimeError) as ctx:
            al.build_aws_lightsail_image(
                pair,
                client=api,
                poll_interval=10,
                seal_refusal_check_after=15,
                seal_timeout=60,
                run=fake_run,
                sleep=clock.sleep,
                monotonic=clock.now,
                log=lambda *_: None,
            )
        self.assertIn("sshd allows password auth", str(ctx.exception))
        actions = [a for _, a, _ in api.calls]
        self.assertIn("DeleteInstance", actions)
        self.assertIn("DeleteKeyPair", actions)


if __name__ == "__main__":
    unittest.main()
