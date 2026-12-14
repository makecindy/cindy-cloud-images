import base64
from types import SimpleNamespace
import unittest

from automation import releases, tencent_lighthouse as tl


def _host_pair():
    cn = releases.HostRelease(
        region="cn",
        arch="x64",
        version="0.1.160",
        file="host/linux-x64/cindy-host-0.1.160-linux-x64-cn.tar.gz",
        url="https://hotfix.cindy.com.cn/cindy/host/linux-x64/cindy-host-0.1.160-linux-x64-cn.tar.gz",
        archive_sha256="1" * 64,
        archive_size=2048,
        inventory_sha256="2" * 64,
        published_at="2026-12-11T00:00:00Z",
        manifest_url="https://hotfix.cindy.com.cn/cindy/manifest-host-linux-x64.json",
    )
    gl = releases.HostRelease(
        region="global",
        arch="x64",
        version="0.1.160",
        file="host/linux-x64/cindy-host-0.1.160-linux-x64-global.tar.gz",
        url="https://hotfix.cindy.app/cindy/host/linux-x64/cindy-host-0.1.160-linux-x64-global.tar.gz",
        archive_sha256="3" * 64,
        archive_size=2048,
        inventory_sha256="4" * 64,
        published_at="2026-12-11T00:00:00Z",
        manifest_url="https://hotfix.cindy.app/cindy/manifest-host-linux-x64.json",
    )
    return releases.ReleasePair("host", "x64", cn, gl, releases.compute_fingerprint("host", "x64", cn, gl))


class _Clock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


class _FakeTencentClient:
    def __init__(self, handler, private_bps=None, base_bp="lhbp-ubuntu2404", instance=None):
        self._handler = handler
        self._private_bps = private_bps or []
        self._base_bp = base_bp
        self._instance = instance or {
            "InstanceId": "lhins-builder01",
            "InstanceName": "cindy-image-builder-sg",
            "InstanceState": "RUNNING",
            "BlueprintId": base_bp,
            "LatestOperationState": "SUCCESS",
            "Tags": [{"Key": "Project", "Value": "CindyImageBuilder"}],
        }
        self.calls = []

    def list_private_blueprints(self):
        return list(self._private_bps)

    def resolve_ubuntu_2404_blueprint(self):
        return self._base_bp

    def describe_instance(self, instance_id):
        return self._handler("DescribeInstances", {"InstanceIds": [instance_id]}, self._instance)

    def call(self, service, action, params=None):
        self.calls.append((service, action, params or {}))
        return self._handler(action, params or {}, self._instance)


class TencentLighthouseTest(unittest.TestCase):
    def test_tc3_signing_is_deterministic_and_includes_token(self):
        creds = tl.TencentCredentials("AKIDTEST", "SECRETKEYTEST", token="TOK123")
        self.assertNotIn("SECRETKEYTEST", repr(creds))
        headers = tl.sign_tc3_request(
            creds, "lighthouse", tl.LIGHTHOUSE_HOST, "DescribeBlueprints", tl.LIGHTHOUSE_VERSION,
            "ap-singapore", b"{}", timestamp=1700000000
        )
        self.assertTrue(headers["Authorization"].startswith("TC3-HMAC-SHA256 Credential=AKIDTEST/2023-11-14/lighthouse/tc3_request"))
        self.assertEqual(headers["X-TC-Token"], "TOK123")
        self.assertEqual(headers["X-TC-Region"], "ap-singapore")

    def test_load_credentials_env_and_keychain_fallback(self):
        creds = tl.load_tencent_credentials(
            env={"TENCENTCLOUD_SECRET_ID": "id1", "TENCENTCLOUD_SECRET_KEY": "key1"},
            use_keychain=False,
        )
        self.assertEqual((creds.secret_id, creds.secret_key), ("id1", "key1"))

        def fake_security(cmd, capture_output=True, text=True):
            account = cmd[cmd.index("-a") + 1]
            return SimpleNamespace(returncode=0, stdout=f"kc-{account}\n")

        kc = tl.load_tencent_credentials(env={}, use_keychain=True, platform="darwin", run=fake_security)
        self.assertEqual((kc.secret_id, kc.secret_key), ("kc-secret-id", "kc-secret-key"))

        with self.assertRaises(ValueError):
            tl.load_tencent_credentials(env={}, use_keychain=False)

    def test_verify_builder_instance_refuses_user_machines(self):
        with self.assertRaises(RuntimeError):
            tl.verify_builder_instance(
                {"InstanceId": "lhins-abc123", "InstanceName": "builder", "Tags": [{"Key": "DesktopEntitlement", "Value": "x"}]},
                "lhins-abc123",
            )
        with self.assertRaises(RuntimeError):
            tl.verify_builder_instance(
                {"InstanceId": "lhins-abc123", "InstanceName": "cindy-desktop-user1", "Tags": []},
                "lhins-abc123",
            )

    def test_skips_when_matching_blueprint_already_exists(self):
        pair = _host_pair()
        existing_name = releases.format_image_name(pair, build_date="261211")
        private_bps = [
            {"BlueprintId": f"lhbp-old{i}", "BlueprintName": f"other-{i}", "BlueprintState": "NORMAL"}
            for i in range(4)
        ] + [{"BlueprintId": "lhbp-current", "BlueprintName": existing_name, "BlueprintState": "NORMAL"}]

        api = _FakeTencentClient(lambda a, p, inst: {}, private_bps=private_bps)
        result = tl.build_tencent_image(pair, instance_id="lhins-builder01", client=api, log=lambda *_: None)
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["blueprint_id"], "lhbp-current")
        self.assertIn("free quota is 5", result["quota_warning"])
        self.assertEqual(result["unchecked_copy_regions"], [])
        self.assertEqual(api.calls, [])

        logs = []
        result = tl.build_tencent_image(
            pair,
            instance_id="lhins-builder01",
            copy_regions=["ap-tokyo", "ap-singapore", "ap-tokyo", "ap-hongkong"],
            client=api,
            log=logs.append,
        )
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["unchecked_copy_regions"], ["ap-tokyo", "ap-hongkong"])
        self.assertEqual(api.calls, [])
        self.assertIn("ap-tokyo, ap-hongkong", logs[0])

    def test_dry_run_does_not_mutate_cloud(self):
        pair = _host_pair()
        api = _FakeTencentClient(lambda a, p, inst: {})
        result = tl.build_tencent_image(
            pair, instance_id="lhins-builder01", dry_run=True, build_date="261211", client=api, log=lambda *_: None
        )
        self.assertEqual(result["status"], "dry_run")
        self.assertIn(pair.fingerprint, result["planned_image_name"])
        self.assertEqual(api.calls, [])

    def test_remote_prepare_script_leaves_root_working_directory(self):
        pair = _host_pair()
        script = tl.build_remote_prepare_script(pair, "makecindy/cindy-cloud-images", "main")
        lines = script.splitlines()
        self.assertIn("cd /tmp", lines)
        self.assertLess(lines.index("cd /tmp"), next(i for i, l in enumerate(lines) if "prepare_builder.py" in l))

    def test_full_build_lifecycle_with_tat_retry_and_sync(self):
        pair = _host_pair()
        clock = _Clock()
        state = {"phase": "init", "tat_attempts": 0}

        def handler(action, params, inst):
            if action == "DescribeInstances":
                if state["phase"] == "rebooted":
                    return {**inst, "InstanceState": "STOPPED"}
                return dict(inst)
            if action == "ResetInstance":
                state["phase"] = "reset"
                return {"RequestId": "req-reset"}
            if action == "RunCommand":
                state["tat_attempts"] += 1
                if state["tat_attempts"] == 1:
                    raise tl.TencentApiError("ResourceUnavailable.AgentNotOnline", "agent booting")
                return {"InvocationId": "inv-abc123"}
            if action == "DescribeInvocationTasks":
                return {
                    "TotalCount": 1,
                    "InvocationTaskSet": [
                        {
                            "InvocationId": "inv-abc123",
                            "InstanceId": "lhins-builder01",
                            "TaskStatus": "SUCCESS",
                            "TaskResult": {"ExitCode": 0, "Output": base64.b64encode(b"ok").decode()},
                        }
                    ],
                }
            if action == "RebootInstances":
                state["phase"] = "rebooted"
                return {"RequestId": "req-reboot"}
            if action == "CreateBlueprint":
                self.assertIs(params["ForcePowerOff"], False)
                return {"BlueprintId": "lhbp-new123"}
            if action == "DescribeBlueprints":
                return {"BlueprintSet": [{"BlueprintId": "lhbp-new123", "BlueprintState": "NORMAL"}]}
            if action == "SyncBlueprint":
                return {
                    "DestinationRegionBlueprintSet": [
                        {"Region": "ap-tokyo", "BlueprintId": "lhbp-tokyo123"}
                    ]
                }
            raise AssertionError(f"Unexpected action: {action}")

        api = _FakeTencentClient(handler)
        result = tl.build_tencent_image(
            pair,
            instance_id="lhins-builder01",
            copy_regions=["ap-tokyo"],
            build_date="261211",
            client=api,
            poll_interval=1,
            sleep=clock.sleep,
            monotonic=clock.now,
            log=lambda *_: None,
        )
        self.assertEqual(result["status"], "built")
        self.assertEqual(result["blueprint_id"], "lhbp-new123")
        self.assertEqual(result["copied_blueprints"], [{"Region": "ap-tokyo", "BlueprintId": "lhbp-tokyo123"}])
        self.assertEqual(state["tat_attempts"], 2)

    def test_surfaces_seal_refusal_reason(self):
        pair = _host_pair()
        clock = _Clock()

        def handler(action, params, inst):
            if action == "DescribeInstances":
                return dict(inst)  # Never transitions to STOPPED because seal refused
            if action == "ResetInstance":
                return {}
            if action == "RunCommand":
                if params["CommandName"] == "cindy-check-seal-refused":
                    return {"InvocationId": "inv-refused"}
                return {"InvocationId": "inv-build"}
            if action == "DescribeInvocationTasks":
                inv = params["Filters"][0]["Values"][0]
                if inv == "inv-refused":
                    return {
                        "TotalCount": 1,
                        "InvocationTaskSet": [
                            {
                                "TaskStatus": "FAILED",
                                "TaskResult": {
                                    "ExitCode": 42,
                                    "Output": base64.b64encode(b"ValueError: enrollment file left behind").decode(),
                                },
                            }
                        ],
                    }
                return {
                    "TotalCount": 1,
                    "InvocationTaskSet": [{"TaskStatus": "SUCCESS", "TaskResult": {"ExitCode": 0, "Output": ""}}],
                }
            if action == "RebootInstances":
                return {}
            raise AssertionError(f"Unexpected action: {action}")

        api = _FakeTencentClient(handler)
        with self.assertRaises(RuntimeError) as ctx:
            tl.build_tencent_image(
                pair,
                instance_id="lhins-builder01",
                client=api,
                poll_interval=10,
                seal_refusal_check_after=15,
                seal_timeout=60,
                sleep=clock.sleep,
                monotonic=clock.now,
                log=lambda *_: None,
            )
        self.assertIn("enrollment file left behind", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
