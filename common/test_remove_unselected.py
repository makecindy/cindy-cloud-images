import importlib.util
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest import mock

HERE = Path(__file__).parent
spec = importlib.util.spec_from_file_location("remove_unselected", HERE / "remove-unselected.py")
remover = importlib.util.module_from_spec(spec)
spec.loader.exec_module(remover)
spec = importlib.util.spec_from_file_location("unselected_release", HERE / "unselected_release.py")
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)
REGION_SOURCE = (HERE / "region.sh").read_text()
REQUEST = "0b7c6f9e-3d5a-4c1b-9e8f-2a6d4c8b1e07"
MEMBERSHIP = "membership-123"


class RemoveUnselectedTest(unittest.TestCase):
    """Runs remove-unselected against a fixture machine, with runuser and systemctl stubbed."""

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        work = Path(temporary.name).resolve()
        self.work = work
        self.home = work / "home/ubuntu"
        self.region_file = work / "etc/cindy-cloud/region"
        self.region_file.parent.mkdir(parents=True)
        self.enrollment = work / "etc/cindy-cloud/enrollment.json"
        self.done = work / "var/lib/cindy-cloud/unselected-removed"
        reader = work / "region"
        reader.write_text(
            "#!/bin/bash\n"
            + REGION_SOURCE.replace("file=/etc/cindy-cloud/region", f"file='{self.region_file}'").replace(
                "-user 0 -group 0", f"-user {os.getuid()} -group {os.getgid()}"
            )
        )
        reader.chmod(0o755)
        bin_dir = work / "bin"
        bin_dir.mkdir()
        self.calls = work / "calls"
        (bin_dir / "runuser").write_text(
            f"""#!/bin/bash
printf 'runuser %s\\n' "$*" >> '{self.calls}'
[[ $1 == -u && $2 == ubuntu && $3 == -- ]] || exit 1
[[ ! -e '{work}/runuser-fails' ]] || exit 1
shift 3
exec "$@"
"""
        )
        (bin_dir / "systemctl").write_text(f"#!/bin/sh\nprintf 'systemctl %s\\n' \"$*\" >> '{self.calls}'\n")
        for stub in bin_dir.iterdir():
            stub.chmod(0o755)
        for name, value in (
            ("REGION_READER", str(reader)),
            ("ENROLLMENT", str(self.enrollment)),
            ("DONE", str(self.done)),
        ):
            patcher = mock.patch.object(remover, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(
            remover, "pwd", SimpleNamespace(getpwnam=lambda user: SimpleNamespace(pw_dir=str(self.home)))
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}")
        patcher.start()
        self.addCleanup(patcher.stop)
        # The Desktop's two user installations and the user's data for both regions.
        self.releases = {}
        for region in ("cn", "global"):
            prefix = self.home / ".local/opt" / ("cindy-" + region)
            (prefix / "releases/0.1.146/resources").mkdir(parents=True)
            (prefix / "current").symlink_to("releases/0.1.146")
            self.releases[region] = prefix
        self.user_data = [self.home / ".config/Cindy/settings.json", self.home / ".config/CindyGlobal/settings.json"]
        for path in self.user_data:
            path.parent.mkdir(parents=True)
            path.write_text("{}")

    def provision(self, content, mode=0o444):
        self.region_file.unlink(missing_ok=True)
        if content is not None:
            self.region_file.write_text(content)
            self.region_file.chmod(mode)

    def enroll(self, membership=MEMBERSHIP):
        self.enrollment.write_text(json.dumps({"requestId": REQUEST, "membershipId": membership}))

    def sign_in(self, content=MEMBERSHIP):
        """What markCloudGuestSaved in Cindy's auth client writes after the first cloud sign-in."""
        marker = self.home / ".local/state/cindy-cloud" / REQUEST / "signed-in"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(content)
        return marker

    def run_removal(self, owner="ubuntu", releases=None):
        releases = releases or self.releases
        with mock.patch("builtins.print") as printed:
            self.assertEqual(remover.main(["remove-unselected", owner, str(releases["cn"]), str(releases["global"])]), 0)
        calls = self.calls.read_text().splitlines() if self.calls.exists() else []
        self.calls.unlink(missing_ok=True)
        return calls, " ".join(str(call.args[0]) for call in printed.call_args_list)

    def assertBothKept(self):
        self.assertTrue(all(prefix.is_dir() for prefix in self.releases.values()), "Both releases stay")
        self.assertFalse(self.done.exists())

    def test_removes_only_the_unused_region_after_sign_in(self):
        for content, region, other in ((None, "cn", "global"), ("cn\n", "cn", "global"), ("global\n", "global", "cn")):
            with self.subTest(region_file=content):
                self.setUp()
                self.provision(content)
                self.enroll()
                self.sign_in()
                calls, output = self.run_removal()
                self.assertFalse(os.path.lexists(self.releases[other]))
                self.assertTrue((self.releases[region] / "current/resources").is_dir(), "The kept release is intact")
                self.assertTrue(all(path.read_text() == "{}" for path in self.user_data), "User data is never touched")
                self.assertEqual(self.done.read_text(), region + "\n")
                self.assertIn(f"Removed the unused {other} release", output)
                self.assertEqual(calls[0].split(" -- ")[0], "runuser -u ubuntu")
                self.assertTrue(calls[0].endswith(f" {self.releases[other]}"), calls[0])
                self.assertIn("HOME=" + str(self.home), calls[0])
                self.assertEqual(calls[-1], "systemctl --no-block stop cindy-cloud-remove-unselected.timer")

    def test_keeps_both_releases_before_sign_in(self):
        cases = {
            "no enrollment": lambda: None,
            "enrolled, not signed in": self.enroll,
            "another membership": lambda: (self.enroll(), self.sign_in("someone-else")),
            "trailing newline": lambda: (self.enroll(), self.sign_in(MEMBERSHIP + "\n")),
            "linked marker": lambda: (
                self.enroll(),
                (self.work / "forged").write_text(MEMBERSHIP),
                self.sign_in().unlink(),
                (self.home / ".local/state/cindy-cloud" / REQUEST / "signed-in").symlink_to(self.work / "forged"),
            ),
            "request outside the state directory": lambda: (
                self.enrollment.write_text(json.dumps({"requestId": "../" + REQUEST, "membershipId": MEMBERSHIP})),
                self.sign_in(),
            ),
            "unreadable enrollment": lambda: (self.enrollment.write_text("{"), self.sign_in()),
        }
        for name, prepare in cases.items():
            with self.subTest(name):
                self.setUp()
                self.provision("global\n")
                prepare()
                calls, output = self.run_removal()
                self.assertBothKept()
                self.assertEqual(calls, [])
                self.assertEqual(output, "", "Waiting for the sign-in is silent")

    def test_an_invalid_region_keeps_both_releases(self):
        for content, mode in (("dev\n", 0o444), ("CN", 0o444), ("global\n\n", 0o444), ("global\n", 0o644)):
            with self.subTest(region_file=content, mode=oct(mode)):
                self.setUp()
                self.provision(content, mode)
                self.enroll()
                self.sign_in()
                calls, output = self.run_removal()
                self.assertBothKept()
                self.assertEqual(calls, [])
                self.assertIn("The provisioned region is invalid; keeping both releases", output)

    def test_never_removes_the_other_release_when_the_kept_one_is_missing(self):
        self.provision("global\n")
        self.enroll()
        self.sign_in()
        shutil.rmtree(self.releases["global"])
        calls, output = self.run_removal()
        self.assertTrue(self.releases["cn"].is_dir())
        self.assertFalse(self.done.exists())
        self.assertIn("The global release is missing; keeping the cn release", output)
        self.assertEqual(calls, [])

    def test_a_failed_removal_is_logged_and_retried(self):
        self.provision("global\n")
        self.enroll()
        self.sign_in()
        (self.work / "runuser-fails").touch()
        calls, output = self.run_removal()
        self.assertBothKept()
        self.assertIn("Could not remove the cn release; trying again later", output)
        self.assertFalse(any(call.startswith("systemctl") for call in calls), "The timer keeps trying")
        (self.work / "runuser-fails").unlink()
        self.run_removal()
        self.assertFalse(self.releases["cn"].exists())
        self.assertEqual(self.done.read_text(), "global\n")

    def test_unexpected_errors_never_fail_the_unit(self):
        self.provision("global\n")
        self.enroll()
        self.sign_in()
        with mock.patch.object(remover, "REGION_READER", str(self.work / "missing-reader")):
            _, output = self.run_removal()
        self.assertBothKept()
        self.assertIn("Keeping both releases after an unexpected error", output)
        for argv in (["remove-unselected"], ["remove-unselected", "nobody", "/a", "/b"],
                     ["remove-unselected", "root", "/opt/x", "/opt/x/y"]):
            with mock.patch("builtins.print"):
                self.assertEqual(remover.main(argv), 0)
        self.assertBothKept()

    def test_repeated_runs_are_idempotent(self):
        self.provision("global\n")
        self.enroll()
        self.sign_in()
        self.run_removal()
        self.assertFalse(self.releases["cn"].exists())
        calls, output = self.run_removal()
        self.assertEqual((calls, output), ([], ""), "Later boots do nothing")
        # Even without the marker (for example a removal interrupted after deleting), a rerun succeeds.
        self.done.unlink()
        calls, output = self.run_removal()
        self.assertEqual(self.done.read_text(), "global\n")
        self.assertEqual(calls, ["systemctl --no-block stop cindy-cloud-remove-unselected.timer"])
        self.assertEqual(output, "")
        self.assertTrue(self.releases["global"].is_dir())

    def test_host_releases_are_removed_by_root_without_following_links(self):
        opt = self.work / "opt/cindy-cloud-host"
        releases = {"cn": opt / ("c" * 64), "global": opt / ("9" * 64)}
        for release in releases.values():
            (release / "bin").mkdir(parents=True)
            (release / "release.json").write_text("{}")
        self.provision(None)
        self.enroll()
        self.sign_in()
        calls, output = self.run_removal("root", releases)
        self.assertTrue((releases["cn"] / "release.json").is_file())
        self.assertFalse(releases["global"].exists())
        self.assertFalse(any(call.startswith("runuser") for call in calls))
        self.assertIn("Removed the unused global release; this machine runs cn", output)
        # A link standing in for the unused release is refused, and what it points to survives.
        self.done.unlink()
        outside = self.work / "outside"
        outside.mkdir()
        (outside / "keep").write_text("keep")
        linked = {"cn": releases["cn"], "global": self.work / "link" / ("9" * 64)}
        (self.work / "link").symlink_to(outside)
        (outside / ("9" * 64)).mkdir()
        _, output = self.run_removal("root", linked)
        self.assertIn("Could not remove the global release", output)
        self.assertTrue((outside / ("9" * 64)).is_dir() and (outside / "keep").exists())
        self.assertFalse(self.done.exists())


class InstallRemovalTest(unittest.TestCase):
    def test_installs_the_timer_into_an_image_root_repeatably(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            releases = ("/home/ubuntu/.local/opt/cindy-cn", "/home/ubuntu/.local/opt/cindy-global")
            for _ in range(2):
                installer.install(root, "ubuntu", *releases)
            script = root / "usr/local/lib/cindy-cloud/remove-unselected"
            self.assertEqual(script.read_text(), (HERE / "remove-unselected.py").read_text())
            self.assertEqual(script.stat().st_mode & 0o777, 0o755)
            system = root / "etc/systemd/system"
            service = (system / "cindy-cloud-remove-unselected.service").read_text()
            self.assertIn(
                "ExecStart=/usr/bin/python3 /usr/local/lib/cindy-cloud/remove-unselected ubuntu "
                + " ".join(releases) + "\n",
                service,
            )
            timer = (system / "cindy-cloud-remove-unselected.timer").read_text()
            for unit in (service, timer):
                self.assertIn("ConditionPathExists=!/var/lib/cindy-cloud/unselected-removed\n", unit)
                # Independent of Cindy: nothing orders after it or requires it, so it never holds back a start.
                for directive in ("Before=", "After=", "Requires=", "RequiredBy=", "BindsTo="):
                    self.assertNotIn(directive, unit)
            self.assertIn("OnUnitInactiveSec=2min\n", timer)
            wants = system / "timers.target.wants/cindy-cloud-remove-unselected.timer"
            self.assertEqual(os.readlink(wants), "/etc/systemd/system/cindy-cloud-remove-unselected.timer")

    def test_refuses_unsafe_release_paths(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            for owner, cn, global_ in (
                ("nobody", "/opt/a", "/opt/b"),
                ("root", "opt/a", "/opt/b"),
                ("root", "/opt/a", "/opt/a"),
                ("root", "/opt/a", "/opt/a/b"),
                ("root", "/opt/a b", "/opt/b"),
                ("root", "/opt/../etc", "/opt/b"),
            ):
                with self.subTest(owner=owner, cn=cn, global_=global_):
                    with self.assertRaises(ValueError):
                        installer.install(root, owner, cn, global_)
            self.assertFalse((root / "etc").exists())


if __name__ == "__main__":
    unittest.main()
