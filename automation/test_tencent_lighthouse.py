import base64
from pathlib import Path
import shutil
import subprocess
import tempfile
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
        self.region = "ap-singapore"
        self.regional = {}
        self._instance = instance or {
            "InstanceId": "lhins-builder01",
            "InstanceName": "cindy-image-builder-sg",
            "InstanceState": "RUNNING",
            "BlueprintId": base_bp,
            "LatestOperationState": "SUCCESS",
            "Tags": [{"Key": "Project", "Value": "CindyImageBuilder"}],
        }
        self.calls = []

    def with_region(self, region):
        child = _FakeTencentClient(self._handler, private_bps=self.regional.get(region), instance=self._instance)
        child.region, child.calls = region, self.calls
        return child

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

    def test_skips_a_tested_blueprint_and_reports_missing_copies_without_syncing_it(self):
        pair = _host_pair()
        existing_name = releases.format_image_name(pair, build_date="261211")
        private_bps = [
            {"BlueprintId": f"lhbp-old{i}", "BlueprintName": f"other-{i}", "BlueprintState": "NORMAL"}
            for i in range(4)
        ] + [
            {
                "BlueprintId": "lhbp-current", "BlueprintName": existing_name, "BlueprintState": "NORMAL",
                "Description": "tested cindy-host v=0.1.160",
            }
        ]
        api = _FakeTencentClient(lambda a, p, inst: {}, private_bps=private_bps)
        api.regional["ap-tokyo"] = [
            {"BlueprintId": "lhbp-tokyo", "BlueprintName": existing_name, "BlueprintState": "NORMAL"}
        ]
        result = tl.build_tencent_image(
            pair,
            instance_id="lhins-builder01",
            copy_regions=["ap-tokyo", "ap-singapore", "ap-tokyo", "ap-hongkong"],
            client=api,
            log=lambda *_: None,
        )
        self.assertEqual((result["status"], result["blueprint_id"]), ("skipped", "lhbp-current"))
        self.assertEqual(result["boot_test"], "passed")
        self.assertIn("free quota is 5", result["quota_warning"])
        self.assertEqual(result["missing_copy_regions"], ["ap-hongkong"])
        self.assertEqual(result["copied_blueprints"], [{"Region": "ap-tokyo", "BlueprintId": "lhbp-tokyo"}])
        # An image on sale is never synced again: that would take it out of the NORMAL state.
        self.assertEqual(api.calls, [])

    def _boot_tests(self, description, exit_code=0, **options):
        """Runs a build that finds the release already built, so only its boot test is left to do."""
        pair = _host_pair()
        clock = _Clock()
        name = releases.format_image_name(pair, build_date="261211")
        machine = {}
        scripts = []

        def handler(action, params, inst):
            if action == "DescribeInstances":
                return {**inst, **machine}
            if action == "ResetInstance":
                machine["BlueprintId"] = params["BlueprintId"]
                return {}
            if action == "RunCommand":
                scripts.append((params["CommandName"], base64.b64decode(params["Content"]).decode()))
                return {"InvocationId": "inv-test"}
            if action == "DescribeInvocationTasks":
                output = base64.b64encode(b"cindy-boot-test: FAILED: Chromium does not run").decode()
                status = "FAILED" if exit_code else "SUCCESS"
                return {
                    "InvocationTaskSet": [
                        {"TaskStatus": status, "TaskResult": {"ExitCode": exit_code, "Output": output}}
                    ]
                }
            if action == "SyncBlueprint":
                return {
                    "DestinationRegionBlueprintSet": [
                        {"Region": region, "BlueprintId": f"lhbp-{region}"} for region in params["DestinationRegions"]
                    ]
                }
            if action == "DescribeBlueprints":
                return {"BlueprintSet": [{"BlueprintId": params["BlueprintIds"][0], "BlueprintState": "NORMAL"}]}
            if action == "ModifyBlueprintAttribute":
                return {}
            raise AssertionError(f"Unexpected action: {action}")

        api = _FakeTencentClient(
            handler,
            private_bps=[
                {"BlueprintId": "lhbp-older", "BlueprintName": name, "BlueprintState": "NORMAL",
                 "Description": "tested old", "CreatedTime": "2026-12-10T02:00:00Z"},
                {"BlueprintId": "lhbp-built", "BlueprintName": f"{name}-r2", "BlueprintState": "NORMAL",
                 "Description": description, "CreatedTime": "2026-12-11T02:00:00Z"},
            ],
        )
        run = lambda: tl.build_tencent_image(  # noqa: E731
            pair, instance_id="lhins-builder01", client=api, poll_interval=1, sleep=clock.sleep,
            monotonic=clock.now, log=lambda *_: None, **options,
        )
        return api, scripts, run

    def test_untested_blueprint_is_tested_in_both_regions_then_copied_then_marked(self):
        api, scripts, run = self._boot_tests("cindy-host v=0.1.160", copy_regions=["ap-tokyo", "ap-seoul"])
        result = run()
        self.assertEqual(result["boot_test"], "passed")
        self.assertEqual([name for name, _ in scripts], ["cindy-boot-test-host"] * 2)
        self.assertIn("region=cn\n", scripts[0][1])
        self.assertIn("region=global\n", scripts[1][1])
        actions = [action for _, action, _ in api.calls]
        # A fresh system for each region, started from the image itself.
        self.assertEqual(
            [p["BlueprintId"] for _, action, p in api.calls if action == "ResetInstance"], ["lhbp-built"] * 2
        )
        # One sync for all regions, and the mark last: cindy-server acts on it at once.
        self.assertEqual(
            [p["DestinationRegions"] for _, action, p in api.calls if action == "SyncBlueprint"],
            [["ap-tokyo", "ap-seoul"]],
        )
        self.assertEqual(actions[-1], "ModifyBlueprintAttribute")
        self.assertEqual(api.calls[-1][2], {"BlueprintId": "lhbp-built", "Description": "tested cindy-host v=0.1.160"})

    def test_failed_boot_test_leaves_the_blueprint_unmarked_and_uncopied(self):
        api, _, run = self._boot_tests("cindy-host v=0.1.160", exit_code=1, copy_regions=["ap-tokyo"])
        with self.assertRaises(RuntimeError) as ctx:
            run()
        self.assertIn("Chromium does not run", str(ctx.exception))
        actions = [action for _, action, _ in api.calls]
        self.assertNotIn("ModifyBlueprintAttribute", actions)
        self.assertNotIn("SyncBlueprint", actions)

    def test_boot_test_can_be_skipped_and_dry_run_never_starts_one(self):
        for options in ({"boot_test": False}, {"dry_run": True}):
            api, _, run = self._boot_tests("cindy-host v=0.1.160", **options)
            self.assertEqual(run()["boot_test"], "not_run")
            self.assertEqual(api.calls, [])

    def test_boot_test_refuses_a_user_machine(self):
        api, _, run = self._boot_tests("cindy-host v=0.1.160")
        api._instance = {**api._instance, "Tags": [{"Key": "CindyOrder", "Value": "x"}]}
        with self.assertRaises(RuntimeError):
            run()
        self.assertEqual(api.calls, [])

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
        state = {"phase": "init", "tat_attempts": 0, "blueprint": None}

        def handler(action, params, inst):
            if action == "DescribeInstances":
                if state["phase"] == "rebooted":
                    return {**inst, "InstanceState": "STOPPED"}
                return {**inst, "BlueprintId": state["blueprint"]}
            if action == "ResetInstance":
                state["phase"] = "reset"
                state["blueprint"] = params["BlueprintId"]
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
            if action == "ModifyBlueprintAttribute":
                self.assertTrue(params["Description"].startswith("tested cindy-host "))
                self.assertLessEqual(len(params["Description"]), 60)
                return {}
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
        self.assertEqual(result["boot_test"], "passed")
        # One retry while the agent was booting, the build, and a boot test per region.
        self.assertEqual(state["tat_attempts"], 4)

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

    def _run_tat(self, tasks, **options):
        """Runs one command; every send gets the next of the given tasks as its outcome, the last one repeatedly."""
        clock = _Clock()
        sent, logged = [], []

        def handler(action, params, inst):
            if action == "RunCommand":
                sent.append(params)
                return {"InvocationId": f"inv-{len(sent)}"}
            if action == "DescribeInvocationTasks":
                clock.t += 65
                return {"InvocationTaskSet": [tasks[min(len(sent), len(tasks)) - 1]]}
            raise AssertionError(f"Unexpected action: {action}")

        result = tl._run_tat_command(
            _FakeTencentClient(handler), "lhins-builder01", "cindy-boot-test-host", "true", 600,
            sleep=clock.sleep, monotonic=clock.now, log=logged.append, **options,
        )
        return result, sent, logged

    def test_a_command_tat_did_not_deliver_is_sent_again(self):
        passed = {"TaskStatus": "SUCCESS", "TaskResult": {"ExitCode": 0, "Output": base64.b64encode(b"ok").decode()}}
        # What TAT answered right after a reset: an exit code of 0, but the command never started.
        undelivered = {"TaskStatus": "DELIVER_FAILED", "StartTime": None, "TaskResult": {"ExitCode": 0, "Output": ""}}
        result, sent, logged = self._run_tat([undelivered, undelivered, passed])
        self.assertEqual((result["status"], result["output"], result["invocation_id"]), ("SUCCESS", "ok", "inv-3"))
        self.assertEqual(sent, [sent[0]] * 3)
        self.assertEqual(len(logged), 2)
        self.assertIn("inv-1", logged[0])

    def test_an_undelivered_command_fails_once_the_agent_had_time_to_start(self):
        undelivered = {"TaskStatus": "DELIVER_FAILED", "StartTime": None, "TaskResult": {"ExitCode": 0, "Output": ""}}
        result, sent, _ = self._run_tat([undelivered], agent_wait_seconds=300)
        self.assertEqual(result["status"], "DELIVER_FAILED")
        self.assertEqual(len(sent), 5)

    def test_a_command_that_may_have_run_is_never_sent_again(self):
        started = "2026-12-31T02:32:40Z"
        for task in (
            {"TaskStatus": "DELIVER_FAILED", "StartTime": started, "TaskResult": {"ExitCode": 0}},
            {"TaskStatus": "DELIVER_FAILED", "TaskResult": {"ExitCode": 0, "ExecStartTime": started}},
            {"TaskStatus": "FAILED", "TaskResult": {"ExitCode": 1}},
            {"TaskStatus": "START_FAILED", "TaskResult": {"ExitCode": 0}},
            {"TaskStatus": "TIMEOUT", "TaskResult": {"ExitCode": 0}},
            {"TaskStatus": "TASK_TIMEOUT", "TaskResult": {"ExitCode": 0}},
        ):
            with self.subTest(task=task):
                result, sent, logged = self._run_tat([task])
                self.assertEqual(result["status"], task["TaskStatus"])
                self.assertEqual((len(sent), logged), (1, []))

    def test_tat_stops_a_command_only_after_the_commands_own_time_limit(self):
        _, sent, _ = self._run_tat([{"TaskStatus": "SUCCESS", "TaskResult": {"ExitCode": 0}}])
        script = base64.b64decode(sent[0]["Content"]).decode()
        self.assertIn("timeout --kill-after=30 600 bash ", script)
        self.assertGreater(sent[0]["Timeout"], 600 + 30)

    def _run_wrapped(self, script, timeout_seconds=60):
        if not shutil.which("timeout"):
            self.skipTest("needs coreutils' timeout, which the builder's Ubuntu has")
        with tempfile.TemporaryDirectory() as temporary:
            wrapped = tl._with_output_tail(script, timeout_seconds, work_dir=Path(temporary) / "a work dir")
            return subprocess.run(["bash", "-c", wrapped], capture_output=True, timeout=120)

    def test_the_reason_of_a_failed_build_survives_the_output_limit(self):
        # dpkg reports the package that failed, goes on with hundreds of others, and only then gives up.
        result = self._run_wrapped(
            "for i in $(seq 3000); do echo \"Get:$i http://mirror/ubuntu noble/main amd64 package-$i [1 kB]\"; done\n"
            "echo 'dpkg: error processing package firefox (--configure):' >&2\n"
            "echo ' installed firefox package post-installation script subprocess returned error exit status 1' >&2\n"
            "for i in $(seq 3000); do echo \"Setting up package-$i (1.0-1) ...\"; done\n"
            "echo 'E: Sub-process /usr/bin/dpkg returned an error code (1)' >&2\n"
            "exit 100\n"
        )
        self.assertEqual(result.returncode, 100)
        self.assertEqual(
            result.stdout.decode().splitlines(),
            [
                "dpkg: error processing package firefox (--configure):",
                " installed firefox package post-installation script subprocess returned error exit status 1",
                "E: Sub-process /usr/bin/dpkg returned an error code (1)",
            ],
        )

    def test_only_the_end_of_a_long_output_is_returned(self):
        result = self._run_wrapped("for i in $(seq 9000); do echo \"line $i\"; done\nprintf 'last \\377 line\\n'\nexit 3\n")
        self.assertEqual(result.returncode, 3)
        self.assertEqual(len(result.stdout), tl.TAT_OUTPUT_BYTES)
        self.assertLess(tl.TAT_OUTPUT_BYTES, 24 * 1024)
        self.assertTrue(result.stdout.endswith(b"line 9000\nlast \xff line\n"))

    def test_a_quiet_success_stays_a_success(self):
        result = self._run_wrapped("true")
        self.assertEqual((result.returncode, result.stdout), (0, b""))

    def test_a_command_stopped_at_its_time_limit_still_hands_out_its_output(self):
        result = self._run_wrapped("echo 'waiting for the snap store'\nexec sleep 30\n", timeout_seconds=1)
        self.assertEqual(result.returncode, 124)
        self.assertEqual(
            result.stdout.decode().splitlines(),
            ["waiting for the snap store", "cindy-tat: stopped at the time limit of 1s"],
        )

    def test_a_script_that_would_end_its_own_quoting_is_refused(self):
        with self.assertRaises(ValueError):
            tl._with_output_tail(f"echo\n{tl.TAT_SCRIPT_END}\nreboot\n", 60)


if __name__ == "__main__":
    unittest.main()
