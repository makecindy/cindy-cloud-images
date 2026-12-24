import base64
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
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


def _host_key(algorithm="ssh-ed25519", key_bytes=b"k" * 32):
    name = algorithm.encode("ascii")
    blob = len(name).to_bytes(4, "big") + name + len(key_bytes).to_bytes(4, "big") + key_bytes
    return {"algorithm": algorithm, "publicKey": base64.b64encode(blob).decode("ascii")}


def _not_found():
    return al.LightsailApiError("NotFoundException", "The InstanceSnapshot does not exist.")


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
                "tags": [{"key": "CindyBootTest", "value": "passed"}],
            }
        ]
        api = _FakeLightsailClient(lambda r, a, p: {}, snapshots=snaps)
        res = al.build_aws_lightsail_image(pair, client=api, log=lambda *_: None)
        self.assertEqual(res["status"], "skipped")
        self.assertEqual(res["snapshot_name"], existing)
        self.assertEqual(api.calls, [])

    def test_up_to_date_snapshot_still_completes_missing_copies(self):
        pair = _desktop_pair()
        clock = _Clock()
        existing = releases.format_image_name(pair, build_date="261211")
        snaps = [
            {
                "name": existing,
                "arn": f"arn:aws:lightsail:ap-southeast-1:123456789012:InstanceSnapshot/{existing}",
                "state": "available",
                "fromBlueprintId": "ubuntu_24_04",
                "isFromAutoSnapshot": False,
                "location": {"regionName": "ap-southeast-1"},
                "tags": [{"key": "CindyBootTest", "value": "passed"}],
            }
        ]
        regional = {"ap-northeast-1": "available", "eu-west-2": "pending"}

        def handler(region, action, params):
            if action == "GetInstanceSnapshot":
                self.assertEqual(params["instanceSnapshotName"], existing)
                if region not in regional:
                    raise _not_found()
                state = regional[region]
                if state == "pending":
                    regional[region] = "available"
                return {
                    "instanceSnapshot": {
                        "name": existing,
                        "state": state,
                        "arn": f"arn:aws:lightsail:{region}:123456789012:InstanceSnapshot/{region}-copy",
                    }
                }
            if action == "CopySnapshot":
                self.assertEqual(
                    params,
                    {"sourceRegion": "ap-southeast-1", "sourceSnapshotName": existing, "targetSnapshotName": existing},
                )
                regional[region] = "pending"
                return {}
            raise AssertionError(f"Unexpected action: {action}")

        targets = ["ap-northeast-1", "eu-west-2", "us-east-1", "ap-southeast-1", "us-east-1"]
        api = _FakeLightsailClient(handler, snapshots=snaps)
        planned = al.build_aws_lightsail_image(pair, copy_regions=targets, dry_run=True, client=api, log=lambda *_: None)
        self.assertEqual(planned["status"], "skipped")
        self.assertEqual(planned["missing_copy_regions"], ["us-east-1"])
        self.assertEqual([c["region"] for c in planned["copied_snapshots"]], ["ap-northeast-1", "eu-west-2"])
        self.assertNotIn("CopySnapshot", [a for _, a, _ in api.calls])

        res = al.build_aws_lightsail_image(
            pair,
            copy_regions=targets,
            client=api,
            poll_interval=1,
            sleep=clock.sleep,
            monotonic=clock.now,
            log=lambda *_: None,
        )
        self.assertEqual(res["status"], "skipped")
        self.assertEqual(res["missing_copy_regions"], [])
        self.assertEqual(
            [(c["region"], c["snapshot_arn"].rsplit("/", 1)[-1]) for c in res["copied_snapshots"]],
            [("ap-northeast-1", "ap-northeast-1-copy"), ("eu-west-2", "eu-west-2-copy"), ("us-east-1", "us-east-1-copy")],
        )
        self.assertEqual([(r, a) for r, a, _ in api.calls if a == "CopySnapshot"], [("us-east-1", "CopySnapshot")])

        regional["us-east-1"] = "error"
        with self.assertRaises(RuntimeError) as ctx:
            al.build_aws_lightsail_image(pair, copy_regions=["us-east-1"], client=api, log=lambda *_: None)
        self.assertIn("error state", str(ctx.exception))

    def _boot_tests(self, final_state="stopped", read_report=lambda address: None, **options):
        pair = _desktop_pair()
        clock = _Clock()
        name = releases.format_image_name(pair, build_date="261211")
        states = {}

        def handler(region, action, params):
            if action == "CreateInstancesFromSnapshot":
                states[params["instanceNames"][0]] = ["pending", "running", final_state]
                return {}
            if action == "GetInstanceState":
                instance_name = params["instanceName"]
                if instance_name not in states:
                    raise _not_found()
                seen = states[instance_name]
                return {"state": {"name": seen.pop(0) if len(seen) > 1 else seen[0]}}
            if action == "GetInstance":
                return {"instance": {"publicIpAddress": "203.0.113.10"}}
            if action == "DeleteInstance":
                states.pop(params["instanceName"], None)
                return {}
            if action == "TagResource":
                return {}
            raise AssertionError(f"Unexpected action: {action}")

        api = _FakeLightsailClient(
            handler,
            snapshots=[
                {
                    "name": name, "state": "available", "fromBlueprintId": "ubuntu_24_04",
                    "location": {"regionName": "ap-southeast-1"},
                }
            ],
        )
        run = lambda: al.build_aws_lightsail_image(  # noqa: E731
            pair, client=api, poll_interval=30, sleep=clock.sleep, monotonic=clock.now, log=lambda *_: None,
            read_report=read_report, **options,
        )
        return name, api, run

    def test_untested_snapshot_is_tested_in_both_regions_and_tagged(self):
        name, api, run = self._boot_tests()
        self.assertEqual(run()["boot_test"], "passed")
        created = [p for _, a, p in api.calls if a == "CreateInstancesFromSnapshot"]
        self.assertEqual([p["instanceSnapshotName"] for p in created], [name, name])
        self.assertIn({"key": "Project", "value": "CindyImageBuilder"}, created[0]["tags"])
        self.assertTrue(created[0]["userData"].startswith("#!/bin/sh\n"))
        self.assertNotEqual(created[0]["userData"], created[1]["userData"])
        deleted = [p["instanceName"] for _, a, p in api.calls if a == "DeleteInstance"]
        self.assertEqual(deleted, [p["instanceNames"][0] for p in created])
        self.assertEqual(
            api.calls[-1][1:],
            ("TagResource", {"resourceName": name, "tags": [{"key": "CindyBootTest", "value": "passed"}]}),
        )

    def test_machine_that_never_powers_off_fails_the_test_and_is_deleted(self):
        _, api, run = self._boot_tests(final_state="running")
        with self.assertRaises(RuntimeError) as ctx:
            run()
        self.assertIn("did not pass for cn", str(ctx.exception))
        actions = [a for _, a, _ in api.calls]
        self.assertEqual(actions.count("DeleteInstance"), 1)
        self.assertNotIn("TagResource", actions)

        _, api, run = self._boot_tests(final_state="running", keep_builder_on_failure=True)
        with self.assertRaises(RuntimeError):
            run()
        self.assertNotIn("DeleteInstance", [a for _, a, _ in api.calls])

    def test_machine_that_reports_a_failure_ends_the_test_with_its_reason(self):
        answers = iter([None, "cindy-boot-test: FAILED: Chromium does not run"])
        asked = []

        def read_report(address):
            asked.append(address)
            return next(answers)

        _, api, run = self._boot_tests(final_state="running", read_report=read_report)
        with self.assertRaises(RuntimeError) as ctx:
            run()
        self.assertIn("did not pass for cn", str(ctx.exception))
        self.assertIn("Chromium does not run", str(ctx.exception))
        self.assertEqual(asked, ["203.0.113.10"] * 2)
        actions = [a for _, a, _ in api.calls]
        self.assertEqual(actions.count("DeleteInstance"), 1)
        self.assertNotIn("TagResource", actions)

    def test_boot_test_can_be_skipped(self):
        _, api, run = self._boot_tests(boot_test=False)
        self.assertEqual(run()["boot_test"], "not_run")
        self.assertEqual(api.calls, [])

    def test_host_keys_come_from_lightsail_and_are_pinned(self):
        clock = _Clock()
        answers = [
            {"accessDetails": {"hostKeys": []}},
            {
                "accessDetails": {
                    "privateKey": "NOT-USED",
                    "hostKeys": [
                        {"algorithm": "ssh-ed25519", "publicKey": "not base64!"},
                        {"algorithm": "ssh-rsa", "publicKey": _host_key()["publicKey"]},
                        _host_key(),
                        {**_host_key("ecdsa-sha2-nistp256"), "publicKey": "ecdsa-sha2-nistp256 " + _host_key("ecdsa-sha2-nistp256")["publicKey"]},
                    ],
                }
            },
        ]
        calls = []

        def handler(region, action, params):
            calls.append((action, params))
            return answers.pop(0)

        with tempfile.TemporaryDirectory() as tmp:
            known_hosts = Path(tmp) / "known_hosts"
            count = al._pin_builder_host_keys(
                _FakeLightsailClient(handler), "cindy-builder-desktop-1", "203.0.113.10", known_hosts,
                poll_interval=5, sleep=clock.sleep, monotonic=clock.now,
            )
            lines = known_hosts.read_text().splitlines()
            self.assertEqual(oct(known_hosts.stat().st_mode & 0o777), "0o600")
        self.assertEqual(count, 2)
        self.assertEqual(
            lines,
            [
                f"203.0.113.10 ssh-ed25519 {_host_key()['publicKey']}",
                f"203.0.113.10 ecdsa-sha2-nistp256 {_host_key('ecdsa-sha2-nistp256')['publicKey']}",
            ],
        )
        self.assertEqual(calls[0], ("GetInstanceAccessDetails", {"instanceName": "cindy-builder-desktop-1", "protocol": "ssh"}))
        self.assertNotIn("NOT-USED", "\n".join(lines))

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(TimeoutError):
                al._pin_builder_host_keys(
                    _FakeLightsailClient(lambda r, a, p: {"accessDetails": {"hostKeys": []}}),
                    "cindy-builder-desktop-1", "203.0.113.10", Path(tmp) / "known_hosts",
                    timeout_seconds=30, poll_interval=10, sleep=clock.sleep, monotonic=clock.now,
                )

        args = al._ssh_base_args("/k", "203.0.113.10", "/tmp/kh")
        self.assertIn("StrictHostKeyChecking=yes", args)
        self.assertIn("UserKnownHostsFile=/tmp/kh", args)
        self.assertIn("GlobalKnownHostsFile=/dev/null", args)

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
        state = {"rebooted": False, "live": set(), "max_live": 0}

        def handler(region, action, params):
            if action == "ImportKeyPair":
                self.assertTrue(params["publicKeyBase64"].startswith("ssh-rsa "))
                return {}
            if action == "CreateInstances":
                self.assertEqual(params["blueprintId"], "ubuntu_24_04")
                self.assertEqual(params["bundleId"], "medium_3_0")
                self.assertIn({"key": "Project", "value": "CindyImageBuilder"}, params["tags"])
                state["live"].add(params["instanceNames"][0])
                state["max_live"] = max(state["max_live"], len(state["live"]))
                return {}
            if action == "GetInstance":
                return {"instance": {"state": {"name": "running"}, "publicIpAddress": "203.0.113.10"}}
            if action == "GetInstanceAccessDetails":
                return {"accessDetails": {"hostKeys": [_host_key()]}}
            if action == "RebootInstance":
                state["rebooted"] = True
                return {}
            if action == "GetInstanceState":
                instance_name = params["instanceName"]
                if instance_name not in state["live"]:
                    raise _not_found()
                if instance_name.startswith("cindy-builder-test-"):
                    return {"state": {"name": state["testing"].pop(0)}}
                return {"state": {"name": "stopped" if state["rebooted"] else "running"}}
            if action == "CreateInstanceSnapshot":
                return {}
            if action == "CreateInstancesFromSnapshot":
                self.assertEqual(state["live"], set())
                state["live"].add(params["instanceNames"][0])
                state["max_live"] = max(state["max_live"], len(state["live"]))
                state["testing"] = ["running", "stopped"]
                return {}
            if action == "TagResource":
                state["tagged"] = params["resourceName"]
                return {}
            if action == "GetInstanceSnapshot":
                name = params["instanceSnapshotName"]
                if region != "ap-southeast-1" and region not in state.get("copied", set()):
                    raise _not_found()
                return {
                    "instanceSnapshot": {
                        "name": name,
                        "arn": f"arn:aws:lightsail:{region}:123456789012:InstanceSnapshot/{name}",
                        "state": "available",
                        "sizeInGb": 80,
                    }
                }
            if action == "CopySnapshot":
                state.setdefault("copied", set()).add(region)
                return {}
            if action == "DeleteInstance":
                state["live"].discard(params["instanceName"])
                return {}
            if action == "DeleteKeyPair":
                return {}
            raise AssertionError(f"Unexpected action: {action}")

        def fake_run(cmd, **kwargs):
            if cmd[0] == "ssh-keygen":
                key_path = Path(cmd[cmd.index("-f") + 1])
                key_path.write_text("PRIVATE")
                Path(f"{key_path}.pub").write_text("ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQ test@builder\n")
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if cmd[0] == "ssh":
                option = next(a for a in cmd if a.startswith("UserKnownHostsFile="))
                known_hosts = Path(option.split("=", 1)[1])
                self.assertIn("StrictHostKeyChecking=yes", cmd)
                self.assertEqual(
                    known_hosts.read_text().split(), ["203.0.113.10", "ssh-ed25519", _host_key()["publicKey"]]
                )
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
            read_report=lambda address: None,
        )
        self.assertEqual(res["status"], "built")
        self.assertEqual(res["size_in_gb"], 80)
        self.assertEqual((res["boot_test"], state["tagged"]), ("passed", res["snapshot_name"]))
        self.assertEqual(len(res["copied_snapshots"]), 1)
        self.assertEqual(res["copied_snapshots"][0]["region"], "ap-northeast-1")
        self.assertEqual(state["max_live"], 1)
        self.assertEqual(state["live"], set())
        actions = [a for _, a, _ in api.calls]
        self.assertIn(("ap-northeast-1", "CopySnapshot"), [(r, a) for r, a, _ in api.calls])
        self.assertLess(actions.index("GetInstanceAccessDetails"), actions.index("RebootInstance"))
        builder_name = next(p["instanceNames"][0] for _, a, p in api.calls if a == "CreateInstances")
        builder_deletes = [i for i, (_, a, p) in enumerate(api.calls) if a == "DeleteInstance" and p["instanceName"] == builder_name]
        self.assertEqual(len(builder_deletes), 1)
        first_boot_test = actions.index("CreateInstancesFromSnapshot")
        self.assertLess(builder_deletes[0], first_boot_test)
        self.assertIn("DeleteKeyPair", actions)

    def test_create_failure_does_not_call_delete_instance(self):
        pair = _desktop_pair()
        clock = _Clock()
        existing = releases.format_image_name(pair, build_date="261211")
        quota_error = al.LightsailApiError(
            "InvalidInputException", "Sorry, you've reached your maximum limit of Lightsail Instances : 3."
        )

        # 1. Boot test CreateInstancesFromSnapshot failure must not call DeleteInstance.
        def boot_fail_handler(region, action, params):
            if action == "CreateInstancesFromSnapshot":
                raise quota_error
            raise AssertionError(f"Unexpected action: {action}")

        boot_api = _FakeLightsailClient(
            boot_fail_handler,
            snapshots=[
                {
                    "name": existing, "state": "available", "fromBlueprintId": "ubuntu_24_04",
                    "location": {"regionName": "ap-southeast-1"},
                }
            ],
        )
        with self.assertRaises(al.LightsailApiError):
            al.build_aws_lightsail_image(
                pair, client=boot_api, poll_interval=1, sleep=clock.sleep, monotonic=clock.now, log=lambda *_: None
            )
        self.assertNotIn("DeleteInstance", [a for _, a, _ in boot_api.calls])

        # 2. Builder CreateInstances failure must not call DeleteInstance, while still deleting the keypair.
        def builder_fail_handler(region, action, params):
            if action in ("ImportKeyPair", "DeleteKeyPair"):
                return {}
            if action == "CreateInstances":
                raise quota_error
            raise AssertionError(f"Unexpected action: {action}")

        def fake_keygen(cmd, **kwargs):
            key_path = Path(cmd[cmd.index("-f") + 1])
            key_path.write_text("PRIVATE")
            Path(f"{key_path}.pub").write_text("ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQ test@builder\n")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        builder_api = _FakeLightsailClient(builder_fail_handler)
        with self.assertRaises(al.LightsailApiError):
            al.build_aws_lightsail_image(
                pair, client=builder_api, run=fake_keygen, poll_interval=1, sleep=clock.sleep, monotonic=clock.now,
                log=lambda *_: None,
            )
        actions = [a for _, a, _ in builder_api.calls]
        self.assertNotIn("DeleteInstance", actions)
        self.assertIn("DeleteKeyPair", actions)

    def test_boot_test_aborts_before_next_region_if_deletion_not_confirmed(self):
        pair = _desktop_pair()
        clock = _Clock()
        existing = releases.format_image_name(pair, build_date="261211")
        states = {}

        def handler(region, action, params):
            if action == "CreateInstancesFromSnapshot":
                states[params["instanceNames"][0]] = ["running", "stopped"]
                return {}
            if action == "GetInstanceState":
                seen = states[params["instanceName"]]
                return {"state": {"name": seen.pop(0) if len(seen) > 1 else seen[0]}}
            if action == "GetInstance":
                return {"instance": {"publicIpAddress": "203.0.113.10"}}
            if action == "DeleteInstance":
                # Simulate AWS accepting DeleteInstance while instance stays visible past timeout.
                return {}
            raise AssertionError(f"Unexpected action: {action}")

        api = _FakeLightsailClient(
            handler,
            snapshots=[
                {
                    "name": existing, "state": "available", "fromBlueprintId": "ubuntu_24_04",
                    "location": {"regionName": "ap-southeast-1"},
                }
            ],
        )
        with self.assertRaises(TimeoutError):
            al.build_aws_lightsail_image(
                pair, client=api, poll_interval=30, sleep=clock.sleep, monotonic=clock.now, log=lambda *_: None,
                read_report=lambda address: None,
            )
        created = [a for _, a, _ in api.calls if a == "CreateInstancesFromSnapshot"]
        self.assertEqual(len(created), 1)
        self.assertNotIn("TagResource", [a for _, a, _ in api.calls])

    def test_ambiguous_create_failure_checks_and_cleans_up_if_instance_exists(self):
        pair = _desktop_pair()
        clock = _Clock()
        existing = releases.format_image_name(pair, build_date="261211")

        # 1. Create times out after AWS actually created the instance -> DeleteInstance IS called.
        def exists_handler(region, action, params):
            if action == "CreateInstancesFromSnapshot":
                raise TimeoutError("request timed out after send")
            if action == "GetInstanceState":
                return {"state": {"name": "pending"}}
            if action == "DeleteInstance":
                return {}
            raise AssertionError(f"Unexpected action: {action}")

        exists_api = _FakeLightsailClient(
            exists_handler,
            snapshots=[
                {
                    "name": existing, "state": "available", "fromBlueprintId": "ubuntu_24_04",
                    "location": {"regionName": "ap-southeast-1"},
                }
            ],
        )
        with self.assertRaises(TimeoutError):
            al.build_aws_lightsail_image(
                pair, client=exists_api, poll_interval=1, sleep=clock.sleep, monotonic=clock.now, log=lambda *_: None
            )
        self.assertEqual([a for _, a, _ in exists_api.calls], ["CreateInstancesFromSnapshot", "GetInstanceState", "DeleteInstance"])

        # 2. Create times out and AWS never created the instance -> DeleteInstance is skipped.
        def missing_handler(region, action, params):
            if action == "CreateInstancesFromSnapshot":
                raise TimeoutError("request timed out before send")
            if action == "GetInstanceState":
                raise _not_found()
            raise AssertionError(f"Unexpected action: {action}")

        missing_api = _FakeLightsailClient(
            missing_handler,
            snapshots=[
                {
                    "name": existing, "state": "available", "fromBlueprintId": "ubuntu_24_04",
                    "location": {"regionName": "ap-southeast-1"},
                }
            ],
        )
        with self.assertRaises(TimeoutError):
            al.build_aws_lightsail_image(
                pair, client=missing_api, poll_interval=1, sleep=clock.sleep, monotonic=clock.now, log=lambda *_: None
            )
        self.assertEqual([a for _, a, _ in missing_api.calls], ["CreateInstancesFromSnapshot", "GetInstanceState"])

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
            if action == "GetInstanceAccessDetails":
                return {"accessDetails": {"hostKeys": [_host_key()]}}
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
