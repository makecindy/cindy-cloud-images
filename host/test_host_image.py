from pathlib import Path
from tempfile import TemporaryDirectory
import importlib.util
import json
import stat
from types import SimpleNamespace
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "host_image", Path(__file__).with_name("prepare-host-image.py")
)
image = importlib.util.module_from_spec(spec)
spec.loader.exec_module(image)


class HostImageTest(unittest.TestCase):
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
                image.require_root_protected(root, browser)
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
                            image.require_root_protected(root, browser)

    @patch.object(image, "require_root_protected")
    def test_verified_release_is_inert_and_repeatable(self, _ownership):
        with TemporaryDirectory() as work:
            root, release = (
                Path(work).resolve() / "root",
                Path(work).resolve() / "artifact",
            )
            (release / "bin").mkdir(parents=True)
            (release / "release.json").write_text(
                json.dumps(dict(region="cn", platform="linux", arch="x64",
                                chromiumExecutable="resources/chromium/chrome"))
            )
            (release / image.CHROMIUM_ENTRY).parent.mkdir(parents=True)
            for name in ("cindy-host", "bin/node", "bin/host.mjs", image.CHROMIUM_ENTRY):
                (release / name).write_text("exit 37")
                (release / name).chmod(0o755)
            files = {
                str(p.relative_to(release)): image.digest(p)
                for p in release.rglob("*")
                if p.is_file()
            }
            manifest = release / "SHA256SUMS.json"
            manifest.write_text(json.dumps(files))
            pin = image.digest(manifest)
            with self.assertRaises(ValueError):
                image.install(release, root, pin, "global", "x64")
            for _ in range(2):
                image.install(release, root, pin, "cn", "x64")
            installed = root / "opt/cindy-cloud-host" / pin
            self.assertEqual(image.digest(installed / "SHA256SUMS.json"), pin)
            profile = root / "etc/apparmor.d" / f"cindy-host-chromium-{pin}"
            self.assertIn(f" /opt/cindy-cloud-host/{pin}/resources/chromium/chrome flags=(unconfined)", profile.read_text())
            self.assertIn("  userns,", profile.read_text())
            self.assertNotIn("*", profile.read_text())
            (installed / "SHA256SUMS.json").unlink()
            image.install(release, root, pin, "cn", "x64")
            self.assertEqual(image.digest(installed / "SHA256SUMS.json"), pin)
            self.assertTrue((root / "usr/local/lib/cindy-cloud-host/check-chromium").stat().st_mode & 0o111)
            self.assertIn(
                pin, (root / "etc/systemd/user/cindy-cloud-host.service").read_text()
            )
            self.assertIn(
                "EnvironmentFile=-/etc/cindy-cloud-host/device-name.env",
                (root / "etc/systemd/user/cindy-cloud-host.service").read_text(),
            )
            name_writer = root / "usr/local/lib/cindy-cloud-host/set-device-name"
            self.assertEqual(name_writer.read_bytes(), Path(__file__).with_name("set-device-name.py").read_bytes())
            self.assertTrue(name_writer.stat().st_mode & 0o111)
            self.assertFalse((root / "etc/cindy-cloud-host/device-name.env").exists())
            self.assertFalse((root / "home").exists())
            self.assertFalse((root / "etc/systemd/user/default.target.wants").exists())
            sshd = root / "etc/ssh/sshd_config.d/00-cindy-cloud-owner.conf"
            self.assertIn("AuthorizedKeysFile .ssh/cindy-owner-authorized-keys", sshd.read_text())
            self.assertIn("ExposeAuthInfo yes", sshd.read_text())
            self.assertTrue((root / "etc/systemd/system/sockets.target.wants/cindy-ssh-access-gate.service").is_symlink())
            outside = Path(work).resolve() / "outside"
            outside.write_text("outside")
            sshd.unlink()
            sshd.symlink_to(outside)
            with self.assertRaises(ValueError):
                image.install(release, root, pin, "cn", "x64")
            self.assertEqual(outside.read_text(), "outside")
            sshd.unlink()
            (root / "opt/cindy-cloud-host" / pin / "extra").touch()
            with self.assertRaises(ValueError):
                image.install(release, root, pin, "cn", "x64")
            (release / "bin/node").write_text("modified")
            with self.assertRaises(ValueError):
                image.install(release, root, pin, "cn", "x64")
