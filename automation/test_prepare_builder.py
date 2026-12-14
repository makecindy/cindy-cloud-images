from pathlib import Path
from types import SimpleNamespace
import json
import sys
import tempfile
import unittest

from automation import prepare_builder, releases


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
        version="0.1.148",
        file="app/linux-x64/cindy-0.1.148-amd64.deb",
        url="https://hotfix.cindy.app/cindy/app/linux-x64/cindy-0.1.148-amd64.deb",
        sha256="b" * 64,
        manifest_url="https://hotfix.cindy.app/cindy/manifest-linux-x64.json",
    )
    return releases.ReleasePair("desktop", "x64", cn, gl, releases.compute_fingerprint("desktop", "x64", cn, gl))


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


def _plenty(path):
    return SimpleNamespace(free=1 << 50)


class PrepareBuilderTest(unittest.TestCase):
    def test_deduplicate_removals_collapses_nested_paths(self):
        result = prepare_builder.deduplicate_removals(
            ["/tmp/cindy-build/stage", "/tmp/cindy-build", "/var/tmp/other", "/tmp/cindy-build/repo"]
        )
        self.assertEqual(result, ["/tmp/cindy-build", "/var/tmp/other"])

        with self.assertRaises(ValueError):
            prepare_builder.deduplicate_removals(["relative/path"])

    def test_run_prepare_desktop_downloads_installs_and_arms_seal(self):
        pair = _desktop_pair()
        commands = []
        downloads = []

        def fake_download(url, dest, sha, expected_size=None):
            downloads.append((url, Path(dest).name, sha))
            Path(dest).write_bytes(b"deb")
            return Path(dest)

        def fake_run(cmd, check=False, **kwargs):
            commands.append(cmd)

        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp) / "build" / "stage"
            summary = prepare_builder.run_prepare(
                pair,
                work_dir=stage,
                repo_root=Path("/repo"),
                should_arm_seal=True,
                extra_removals=[Path(tmp) / "build"],
                should_reboot=False,
                run=fake_run,
                downloader=fake_download,
                snapd_forget=lambda: False,
            )

        self.assertEqual(len(downloads), 2)
        self.assertEqual(downloads[0][2], "a" * 64)
        self.assertEqual(downloads[1][2], "b" * 64)
        self.assertEqual(commands[0][:4], ["bash", "/repo/desktop/install-desktop.sh", "--prepare-image", "a" * 64])
        self.assertEqual(commands[0][4], "b" * 64)
        self.assertEqual(
            commands[1],
            [sys.executable, "/repo/common/seal-on-next-boot.py", "--remove", str(Path(tmp) / "build")],
        )
        self.assertTrue(summary["armed_seal"])

    def test_run_prepare_host_mounts_and_unmounts_even_on_failure(self):
        pair = _host_pair()
        commands = []

        def fake_download(url, dest, sha, expected_size=None):
            Path(dest).write_bytes(b"tar")
            return Path(dest)

        def fake_extract(archive, dest, inv_sha):
            d = Path(dest)
            d.mkdir(parents=True, exist_ok=True)
            return d

        def fake_run_ok(cmd, check=False, **kwargs):
            commands.append(cmd)

        with tempfile.TemporaryDirectory() as tmp:
            mount = Path(tmp) / "mnt"
            stage = Path(tmp) / "stage"
            prepare_builder.run_prepare(
                pair,
                work_dir=stage,
                repo_root=Path("/repo"),
                bind_mount=mount,
                should_arm_seal=True,
                should_reboot=True,
                run=fake_run_ok,
                downloader=fake_download,
                extractor=fake_extract,
                sizer=lambda archive: 1,
                disk_usage=_plenty,
                snapd_forget=lambda: False,
            )
            self.assertFalse(mount.exists())

        self.assertEqual(commands[0], ["sh", "/repo/host/install-host-dependencies.sh"])
        self.assertEqual(commands[1][:3], ["mount", "--bind", "/"])
        self.assertEqual(commands[2][1], "/repo/host/prepare-host-image.py")
        self.assertEqual(commands[3][0], "umount")
        self.assertEqual(commands[4][1], "/repo/common/seal-on-next-boot.py")
        self.assertEqual(commands[5], ["systemctl", "reboot"])

        # Failure inside prepare-host-image.py must still unmount.
        fail_cmds = []

        def fake_run_fail(cmd, check=False, **kwargs):
            fail_cmds.append(cmd)
            if len(cmd) > 1 and cmd[1] == "/repo/host/prepare-host-image.py":
                raise RuntimeError("boom")

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(RuntimeError):
                prepare_builder.prepare_host(
                    pair,
                    Path(tmp) / "stage",
                    repo_root=Path("/repo"),
                    bind_mount=Path(tmp) / "mnt",
                    run=fake_run_fail,
                    downloader=fake_download,
                    extractor=fake_extract,
                    sizer=lambda archive: 1,
                    disk_usage=_plenty,
                )
        self.assertEqual([c[0] for c in fail_cmds], ["sh", "mount", sys.executable, "umount"])

    def test_prepare_host_refuses_to_unpack_without_room_for_both_releases_and_their_copies(self):
        pair = _host_pair()
        gib = 1024 ** 3
        extracted = []
        asked = []

        def fake_download(url, dest, sha, expected_size=None):
            Path(dest).write_bytes(b"tar")
            return Path(dest)

        def fake_extract(archive, dest, inv_sha):
            extracted.append(archive)
            Path(dest).mkdir(parents=True, exist_ok=True)
            return Path(dest)

        def disk_usage_with(free):
            def disk_usage(path):
                asked.append(Path(path))
                return SimpleNamespace(free=free)
            return disk_usage

        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp) / "stage"
            common = dict(
                repo_root=Path("/repo"),
                bind_mount=Path(tmp) / "mnt",
                run=lambda cmd, check=False, **kwargs: None,
                downloader=fake_download,
                extractor=fake_extract,
                sizer=lambda archive: 2 * gib,
                install_root=Path(tmp),
            )
            with self.assertRaises(releases.ReleaseManifestError) as ctx:
                prepare_builder.prepare_host(pair, stage, disk_usage=disk_usage_with(9 * gib - 1), **common)
            self.assertIn(str(9 * gib), str(ctx.exception))
            self.assertEqual(extracted, [])

            prepare_builder.prepare_host(pair, stage, disk_usage=disk_usage_with(9 * gib), **common)
            self.assertEqual(len(extracted), 2)
            self.assertEqual(asked[-1], stage)

    def test_forget_snap_device_registration_clears_device_and_rejects_users(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "state.json"
            keys = root / "private-keys-v1"
            keys.mkdir()

            # No device registration or keys -> no-op.
            self.assertFalse(prepare_builder.forget_snap_device_registration(state, keys))

            # Device serial present -> posts forget action.
            state.write_text(json.dumps({"data": {"auth": {"device": {"serial": "abc"}, "users": []}}}))
            calls = []

            def fake_post(path, payload):
                calls.append((path, payload))
                return {"status-code": 200}

            self.assertTrue(
                prepare_builder.forget_snap_device_registration(state, keys, post_json=fake_post)
            )
            self.assertEqual(calls, [("/v2/model/serial", {"action": "forget", "no-registration-until-reboot": True})])

            # Logged-in snap user -> refused.
            state.write_text(json.dumps({"data": {"auth": {"users": [{"id": 1}], "device": {}}}}))
            with self.assertRaises(RuntimeError):
                prepare_builder.forget_snap_device_registration(state, keys, post_json=fake_post)


if __name__ == "__main__":
    unittest.main()
