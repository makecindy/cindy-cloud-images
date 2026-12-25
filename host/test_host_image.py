from pathlib import Path
from tempfile import TemporaryDirectory
import importlib.util
import json
import os
import subprocess
import stat
from types import SimpleNamespace
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "host_image", Path(__file__).with_name("prepare-host-image.py")
)
image = importlib.util.module_from_spec(spec)
spec.loader.exec_module(image)
REGION_SOURCE = (Path(__file__).parent.parent / "common/region.sh").read_text()
ROOT_PROTECTED = image.require_root_protected


def make_release(directory, region, build="exit 37"):
    (directory / "bin").mkdir(parents=True)
    (directory / "release.json").write_text(
        json.dumps(dict(region=region, platform="linux", arch="x64", chromiumExecutable=image.CHROMIUM_ENTRY))
    )
    # The launcher reports which release ran and with which arguments.
    (directory / "cindy-host").write_text(f'#!/bin/sh\nprintf "%s\\n" {region} "$@"\n')
    (directory / image.CHROMIUM_ENTRY).parent.mkdir(parents=True)
    for name in ("bin/node", "bin/host.mjs", image.CHROMIUM_ENTRY):
        (directory / name).write_text(build)
    for name in ("cindy-host", "bin/node", "bin/host.mjs", image.CHROMIUM_ENTRY):
        (directory / name).chmod(0o755)
    files = {
        str(p.relative_to(directory)): image.digest(p)
        for p in directory.rglob("*")
        if p.is_file()
    }
    manifest = directory / "SHA256SUMS.json"
    manifest.write_text(json.dumps(files))
    return image.digest(manifest)


class HostImageTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name).resolve()
        self.root = self.work / "root"
        protection = patch.object(image, "require_root_protected")
        protection.start()
        self.addCleanup(protection.stop)
        self.pins = {}
        self.releases = {}
        for region in ("cn", "global"):
            self.releases[region] = self.work / ("artifact-" + region)
            self.pins[region] = make_release(self.releases[region], region)

    def inputs(self, **changes):
        inputs = {region: (self.releases[region], self.pins[region]) for region in ("cn", "global")}
        inputs.update(changes)
        return inputs

    def test_history_check_reads_installed_files_before_enabling_the_runner(self):
        checked = []

        def check(releases):
            checked.extend(releases)
            raise ValueError("history mismatch")

        with self.assertRaisesRegex(ValueError, "history mismatch"):
            image.install(self.inputs(), self.root, "x64", history_check=check)
        self.assertEqual(set(checked), {self.root / "opt/cindy-cloud-host" / pin for pin in self.pins.values()})
        self.assertFalse((self.root / image.RUNNER).exists())

    def test_verified_releases_are_inert_and_repeatable(self):
        root, pins = self.root, self.pins
        with self.assertRaises(ValueError):
            image.install(self.inputs(cn=(self.releases["global"], pins["global"])), root, "x64")
        with self.assertRaises(ValueError):
            image.install(self.inputs(), root, "arm64")
        with self.assertRaises(ValueError):
            image.install({"cn": self.inputs()["cn"]}, root, "x64")
        for _ in range(2):
            image.install(self.inputs(), root, "x64")
        for region in ("cn", "global"):
            installed = root / "opt/cindy-cloud-host" / pins[region]
            self.assertIn(f'"region": "{region}"', (installed / "release.json").read_text())
            profile = root / "etc/apparmor.d" / f"cindy-host-chromium-{pins[region]}"
            self.assertIn(f"/opt/cindy-cloud-host/{pins[region]}/{image.CHROMIUM_ENTRY} flags=(unconfined)", profile.read_text())
            self.assertIn("  userns,", profile.read_text())
            self.assertNotIn("*", profile.read_text())
        self.assertTrue((root / "usr/local/lib/cindy-cloud-host/check-chromium").stat().st_mode & 0o111)
        unit = (root / "etc/systemd/user/cindy-cloud-host.service").read_text()
        self.assertIn("ExecStartPre=/usr/local/lib/cindy-cloud-host/run login\n", unit)
        self.assertIn("ExecStart=/usr/local/lib/cindy-cloud-host/run serve\n", unit)
        self.assertNotIn("/opt/cindy-cloud-host", unit, "The unit no longer names one release")
        self.assertIn("EnvironmentFile=-/etc/cindy-cloud-host/device-name.env", unit)
        runner = root / "usr/local/lib/cindy-cloud-host/run"
        for region in ("cn", "global"):
            self.assertIn(f"  {region}) release=/opt/cindy-cloud-host/{pins[region]} ;;\n", runner.read_text())
        self.assertEqual(runner.stat().st_mode & 0o777, 0o755)
        # After Host's first cloud sign-in, root removes the release of the region the machine does not run.
        removal = (root / "etc/systemd/system/cindy-cloud-remove-unselected.service").read_text()
        self.assertIn(
            "ExecStart=/usr/bin/python3 /usr/local/lib/cindy-cloud/remove-unselected root "
            f"/opt/cindy-cloud-host/{pins['cn']} /opt/cindy-cloud-host/{pins['global']}\n",
            removal,
        )
        self.assertTrue((root / "usr/local/lib/cindy-cloud/remove-unselected").is_file())
        self.assertTrue((root / "etc/systemd/system/timers.target.wants/cindy-cloud-remove-unselected.timer").is_symlink())
        self.assertNotIn("remove-unselected", unit, "Starting Host never waits for the removal")
        reader = root / "usr/local/lib/cindy-cloud/region"
        self.assertEqual(reader.read_text(), REGION_SOURCE)
        self.assertEqual(reader.stat().st_mode & 0o777, 0o755)
        name_writer = root / "usr/local/lib/cindy-cloud-host/set-device-name"
        self.assertEqual(name_writer.read_bytes(), Path(__file__).with_name("set-device-name.py").read_bytes())
        self.assertTrue(name_writer.stat().st_mode & 0o111)
        self.assertFalse((root / "etc/cindy-cloud-host/device-name.env").exists())
        self.assertFalse((root / "etc/cindy-cloud/region").exists(), "Only provisioning writes the region")
        self.assertFalse((root / "home").exists())
        self.assertFalse((root / "etc/systemd/user/default.target.wants").exists())
        sshd = root / "etc/ssh/sshd_config.d/00-cindy-cloud-owner.conf"
        self.assertIn("AuthorizedKeysFile .ssh/cindy-owner-authorized-keys", sshd.read_text())
        self.assertIn("ExposeAuthInfo yes", sshd.read_text())
        self.assertIn("TrustedUserCAKeys none\n", sshd.read_text())
        self.assertTrue((root / "etc/systemd/system/sockets.target.wants/cindy-ssh-access-gate.service").is_symlink())
        self.assertTrue((root / "usr/local/lib/cindy-cloud-metrics/agent").is_file())
        self.assertTrue((root / "etc/systemd/system/multi-user.target.wants/cindy-cloud-metrics.service").is_symlink())
        self.assertFalse((root / "etc/cindy-cloud/metrics.json").exists(), "Only provisioning configures reports")
        outside = self.work / "outside"
        outside.write_text("outside")
        sshd.unlink()
        sshd.symlink_to(outside)
        with self.assertRaises(ValueError):
            image.install(self.inputs(), root, "x64")
        self.assertEqual(outside.read_text(), "outside")
        sshd.unlink()
        (root / "opt/cindy-cloud-host" / pins["global"] / "extra").touch()
        with self.assertRaises(ValueError):
            image.install(self.inputs(), root, "x64")
        (root / "opt/cindy-cloud-host" / pins["global"] / "extra").unlink()
        (self.releases["cn"] / "bin/node").write_text("modified")
        with self.assertRaises(ValueError):
            image.install(self.inputs(), root, "x64")

    def test_a_different_release_pair_is_not_mixed_into_the_image(self):
        image.install(self.inputs(), self.root, "x64")
        other = self.work / "artifact-cn-next"
        pin = make_release(other, "cn", build="exit 38")
        with self.assertRaisesRegex(ValueError, "Different Host releases"):
            image.install(self.inputs(cn=(other, pin)), self.root, "x64")
        runner = (self.root / "usr/local/lib/cindy-cloud-host/run").read_text()
        self.assertIn(self.pins["cn"], runner)
        self.assertNotIn(pin, runner)

    def test_the_unit_runs_the_provisioned_region(self):
        image.install(self.inputs(), self.root, "x64")
        region_file = self.work / "etc/cindy-cloud/region"
        region_file.parent.mkdir(parents=True)
        reader = self.work / "region"
        reader.write_text(
            REGION_SOURCE.replace("file=/etc/cindy-cloud/region", f"file='{region_file}'").replace(
                "-user 0 -group 0", f"-user {os.getuid()} -group {os.getgid()}"
            )
        )
        runner = (self.root / "usr/local/lib/cindy-cloud-host/run").read_text().replace(
            "/usr/local/lib/cindy-cloud/region", f"bash '{reader}'"
        ).replace("/opt/cindy-cloud-host/", f"{self.root}/opt/cindy-cloud-host/")

        def run(command, region=None, mode=0o444):
            region_file.unlink(missing_ok=True)
            if region is not None:
                region_file.write_text(region)
                region_file.chmod(mode)
            return subprocess.run(["bash", "-c", runner, "run", command], capture_output=True, text=True)

        for region, expected in ((None, "cn"), ("cn\n", "cn"), ("global", "global"), ("global\n", "global")):
            with self.subTest(region=region):
                login = run("login", region)
                self.assertEqual(login.returncode, 0, login.stderr)
                self.assertEqual(login.stdout.splitlines(), [expected, "login", "--cloud-guest", "--region=" + expected])
                serve = run("serve", region)
                self.assertEqual(serve.stdout.splitlines(), [expected, "serve"])
        for region, mode in (("other\n", 0o444), ("CN", 0o444), ("global\n", 0o644)):
            with self.subTest(invalid=region, mode=oct(mode)):
                for command in ("login", "serve"):
                    result = run(command, region, mode)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(result.stdout, "", "Neither release may run")
                    self.assertIn("Cindy will not start", result.stderr)
        region_file.unlink()
        region_file.symlink_to(self.work / "outside-region")
        result = subprocess.run(["bash", "-c", runner, "run", "login"], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertEqual(run("status").returncode, 2)

    def test_only_root_protected_chromium_paths_are_accepted(self):
        with TemporaryDirectory() as work:
            root = Path(work).resolve()
            parent = root / "release"
            parent.mkdir()
            browser = parent / "chrome"
            browser.touch()
            protected = {
                root: SimpleNamespace(st_uid=0, st_mode=stat.S_IFDIR | 0o755),
                parent: SimpleNamespace(st_uid=0, st_mode=stat.S_IFDIR | 0o755),
                browser: SimpleNamespace(st_uid=0, st_mode=stat.S_IFREG | 0o755),
            }
            with patch.object(Path, "lstat", autospec=True, side_effect=protected.__getitem__):
                ROOT_PROTECTED(root, browser)
            for target, uid, mode in (
                (browser, 1000, stat.S_IFREG | 0o755),
                (browser, 0, stat.S_IFREG | 0o775),
                (browser, 0, stat.S_IFLNK | 0o555),
                (parent, 0, stat.S_IFDIR | 0o777),
            ):
                with self.subTest(target=target.name, uid=uid, mode=mode):
                    bad = {**protected, target: SimpleNamespace(st_uid=uid, st_mode=mode)}
                    with patch.object(Path, "lstat", autospec=True, side_effect=bad.__getitem__):
                        with self.assertRaisesRegex(ValueError, "root-owned and not writable"):
                            ROOT_PROTECTED(root, browser)



if __name__ == "__main__":
    unittest.main()
