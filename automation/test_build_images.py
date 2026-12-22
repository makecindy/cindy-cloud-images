import json
from pathlib import Path
import tempfile
import unittest

from automation import build_images, releases


def _pair(runtime):
    if runtime == "desktop":
        cn = releases.DesktopRelease(
            "cn", "x64", "0.1.147", "app/linux-x64/cindy-0.1.147-amd64.deb",
            "https://hotfix.cindy.com.cn/cindy/app/linux-x64/cindy-0.1.147-amd64.deb",
            "a" * 64, "https://hotfix.cindy.com.cn/cindy/manifest-linux-x64.json",
        )
        gl = releases.DesktopRelease(
            "global", "x64", "0.1.147", "app/linux-x64/cindy-0.1.147-amd64.deb",
            "https://hotfix.cindy.app/cindy/app/linux-x64/cindy-0.1.147-amd64.deb",
            "b" * 64, "https://hotfix.cindy.app/cindy/manifest-linux-x64.json",
        )
    else:
        cn = releases.HostRelease(
            "cn", "x64", "0.1.160", "host/linux-x64/cindy-host-0.1.160-linux-x64-cn.tar.gz",
            "https://hotfix.cindy.com.cn/cindy/host/linux-x64/cindy-host-0.1.160-linux-x64-cn.tar.gz",
            "1" * 64, 2048, "2" * 64, "2026-12-11T00:00:00Z",
            "https://hotfix.cindy.com.cn/cindy/manifest-host-linux-x64.json",
        )
        gl = releases.HostRelease(
            "global", "x64", "0.1.160", "host/linux-x64/cindy-host-0.1.160-linux-x64-global.tar.gz",
            "https://hotfix.cindy.app/cindy/host/linux-x64/cindy-host-0.1.160-linux-x64-global.tar.gz",
            "3" * 64, 2048, "4" * 64, "2026-12-11T00:00:00Z",
            "https://hotfix.cindy.app/cindy/manifest-host-linux-x64.json",
        )
    return releases.ReleasePair(runtime, "x64", cn, gl, releases.compute_fingerprint(runtime, "x64", cn, gl))


class BuildImagesCliTest(unittest.TestCase):
    def test_load_env_file_respects_existing_env_and_strips_quotes(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / "creds.env"
            env_path.write_text(
                "# Ops builder config\n"
                "TENCENT_BUILDER_INSTANCE_ID='lhins-abc123'\n"
                'export AWS_BUILDER_REGION="ap-southeast-1"\n'
                "EXISTING_KEY=from-file\n",
                encoding="utf-8",
            )
            env = {"EXISTING_KEY": "from-env"}
            loaded = build_images.load_env_file(env_path, environ=env)
            self.assertEqual(env["TENCENT_BUILDER_INSTANCE_ID"], "lhins-abc123")
            self.assertEqual(env["AWS_BUILDER_REGION"], "ap-southeast-1")
            self.assertEqual(env["EXISTING_KEY"], "from-env")
            self.assertEqual(loaded, ["TENCENT_BUILDER_INSTANCE_ID", "AWS_BUILDER_REGION"])

    def test_check_only_writes_reports_without_calling_clouds(self):
        with tempfile.TemporaryDirectory() as tmp:
            json_path = Path(tmp) / "report.json"
            md_path = Path(tmp) / "report.md"
            args = build_images.build_parser().parse_args(
                ["--check-only", "--summary-json", str(json_path), "--summary-markdown", str(md_path)]
            )
            report, markdown, code = build_images.execute_build(
                args,
                env={},
                default_env_file=None,
                fetch_pair=lambda runtime, arch, cdns: _pair(runtime),
                tencent_builder=lambda *a, **kw: self.fail("should not call tencent"),
                aws_builder=lambda *a, **kw: self.fail("should not call aws"),
                log=lambda *_: None,
            )
            self.assertEqual(code, 0)
            self.assertEqual(report["results"], [])
            self.assertIn("desktop", report["releases"])
            self.assertIn("host", report["releases"])
            self.assertIn("Official Release Manifests", markdown)
            self.assertEqual(json.loads(json_path.read_text())["schema"], 1)
            self.assertTrue(md_path.is_file())

    def test_execute_build_combines_providers_and_reports_partial_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / "builder.env"
            env_path.write_text("TENCENT_BUILDER_INSTANCE_ID=lhins-builder01\n", encoding="utf-8")
            args = build_images.build_parser().parse_args(
                ["--provider", "both", "--runtime", "host", "--env-file", str(env_path)]
            )

            def fake_tencent(pair, **kw):
                self.assertEqual(kw["instance_id"], "lhins-builder01")
                self.assertIs(kw["boot_test"], True)
                self.assertEqual(len(kw["copy_regions"]), 9)
                self.assertNotIn("ap-singapore", kw["copy_regions"])
                return {
                    "provider": "tencent-lighthouse",
                    "region": "ap-singapore",
                    "runtime": pair.runtime,
                    "status": "built",
                    "fingerprint": pair.fingerprint,
                    "blueprint_id": "lhbp-new01",
                    "boot_test": "passed",
                    "image_name": "cindy-host-cn-global-0.1.160-261211-" + pair.fingerprint,
                }

            def fake_aws(pair, **kw):
                raise RuntimeError("AWS Lightsail quota exceeded")

            report, markdown, code = build_images.execute_build(
                args,
                env={},
                default_env_file=None,
                fetch_pair=lambda runtime, arch, cdns: _pair(runtime),
                tencent_builder=fake_tencent,
                aws_builder=fake_aws,
                log=lambda *_: None,
            )
            self.assertEqual(code, 1)
            self.assertEqual(len(report["results"]), 2)
            self.assertEqual(report["results"][0]["status"], "built")
            self.assertEqual(report["results"][1]["status"], "failed")
            self.assertIn("lhbp-new01", markdown)
            self.assertIn("AWS Lightsail quota exceeded", markdown)
            self.assertIn("boot test passed", markdown)
            self.assertIn("pause the automatic rollout", markdown)

    def test_copy_regions_default_override_and_none(self):
        default = build_images.TENCENT_COPY_REGIONS
        # GitHub Actions passes an unset repository variable as an empty string.
        self.assertEqual(build_images.parse_csv_regions("", default), list(default))
        self.assertEqual(build_images.parse_csv_regions(" ap-tokyo , ap-seoul", default), ["ap-tokyo", "ap-seoul"])
        self.assertEqual(build_images.parse_csv_regions("none", default), [])
        self.assertEqual(build_images.parse_csv_regions(None), [])


if __name__ == "__main__":
    unittest.main()
