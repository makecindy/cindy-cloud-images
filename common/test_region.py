import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

SOURCE = Path(__file__).with_name("region.sh").read_text()


def region_reader(region_file, owner=None):
    """The installed reader with the region file moved into a fixture.

    owner replaces root:root so a test can create a valid file without root; None keeps root:root.
    """
    script = SOURCE.replace("file=/etc/cindy-cloud/region", f"file='{region_file}'", 1)
    if owner is not None:
        script = script.replace("-user 0 -group 0", f"-user {owner[0]} -group {owner[1]}", 1)
    return script


class RegionFileTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.dir = Path(temporary.name) / "etc/cindy-cloud"
        self.dir.mkdir(parents=True)
        self.file = self.dir / "region"
        self.owner = (os.getuid(), os.getgid())

    def read(self, owner="self"):
        script = region_reader(self.file, self.owner if owner == "self" else owner)
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True)

    def provision(self, content, mode=0o444):
        self.file.write_bytes(content)
        self.file.chmod(mode)

    def assertRegion(self, expected, **kwargs):
        result = self.read(**kwargs)
        self.assertEqual((result.returncode, result.stdout), (0, expected + "\n"), result.stderr)

    def assertRefused(self, reason, **kwargs):
        result = self.read(**kwargs)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn(reason, result.stderr)
        self.assertIn("Cindy will not start", result.stderr)

    def test_missing_file_means_cn(self):
        self.assertRegion("cn")
        self.dir.rmdir()
        self.assertRegion("cn")

    def test_provisioned_regions(self):
        for content, region in (
            (b"cn", "cn"),
            (b"cn\n", "cn"),
            (b"global", "global"),
            (b"global\n", "global"),
        ):
            with self.subTest(content=content):
                self.file.unlink(missing_ok=True)
                self.provision(content)
                self.assertRegion(region)

    def test_file_as_the_deployment_writes_it(self):
        # The deployment's own line for non-CN machines: "global" without a newline, mode 0444.
        subprocess.run(["sh", "-c", '(umask 222;printf global>"$1")', "sh", str(self.file)], check=True)
        self.assertEqual(self.file.read_bytes(), b"global")
        self.assertEqual(self.file.stat().st_mode & 0o7777, 0o444)
        self.assertRegion("global")

    def test_any_other_value_is_refused_not_replaced(self):
        for content in (
            b"", b"\n", b"CN", b"Global", b" cn", b"cn ", b"cn\n\n", b"cn\r\n", b"c\0n",
            b"dev", b"cn\nglobal\n", b"global" * 4,
        ):
            with self.subTest(content=content):
                self.file.unlink(missing_ok=True)
                self.provision(content)
                self.assertRefused("must contain cn or global")

    def test_file_must_be_read_only_and_root_owned(self):
        for mode in (0o644, 0o400, 0o666, 0o555):
            with self.subTest(mode=oct(mode)):
                self.file.unlink(missing_ok=True)
                self.provision(b"global\n", mode)
                self.assertRefused("owned by root:root with mode 0444")
        self.file.unlink()
        self.provision(b"global\n")
        if os.getuid() != 0:
            # The unmodified reader requires root:root, which this test's own file is not.
            self.assertRefused("owned by root:root with mode 0444", owner=None)

    def test_links_and_special_files_are_refused(self):
        target = self.dir.parent / "elsewhere"
        target.write_text("global\n")
        target.chmod(0o444)
        self.file.symlink_to(target)
        self.assertRefused("must not be a symbolic link")
        self.file.unlink()
        self.file.symlink_to(self.dir / "missing")
        self.assertRefused("must not be a symbolic link")
        self.file.unlink()
        self.file.mkdir()
        self.assertRefused("must be a regular file")
        self.file.rmdir()
        real_dir = self.dir.parent / "real"
        real_dir.mkdir()
        self.dir.rmdir()
        self.dir.symlink_to(real_dir)
        self.assertRefused("must not be a symbolic link")


if __name__ == "__main__":
    unittest.main()
