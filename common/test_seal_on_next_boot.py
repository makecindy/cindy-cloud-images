import importlib.util
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(filename))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


module = load("seal_on_next_boot", "seal-on-next-boot.py")
fixtures = load("seal_image_fixtures", "test_seal_image.py")

UNIT = "etc/systemd/system/cindy-cloud-seal.service"
WANTS = "etc/systemd/system/sysinit.target.wants/cindy-cloud-seal.service"


def prepared_builder(root):
    """A Host builder that seal-offline-image.py accepts, plus what a build leaves behind."""
    write = fixtures.write_valid_baseline(root)
    fixtures.prepare_host(root)
    write("etc/machine-id", "builder\n")
    write("etc/ssh/ssh_host_ed25519_key")
    write("home/ubuntu/.ssh/authorized_keys")
    write("tmp/cindy-cloud-images/common/seal-offline-image.py")
    write("home/ubuntu/downloads/cindy-host.tar.gz")
    return write


class Machine:
    def __init__(self, root):
        self.root = root
        self.calls = []

    def bind(self):
        self.calls.append("bind")
        return self.root

    def unbind(self):
        self.calls.append("unbind")

    def poweroff(self):
        self.calls.append("poweroff")


class SealOnNextBootTest(unittest.TestCase):
    def test_arms_a_prepared_builder_to_seal_early_in_its_next_boot(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            write = prepared_builder(root)
            write("var/lib/cindy-cloud-seal-refused", "an earlier refusal\n")
            plan = module.arm(root, ["/tmp/cindy-cloud-images", "/home/ubuntu/downloads"])

            self.assertEqual(plan, {"remove": ["/tmp/cindy-cloud-images", "/home/ubuntu/downloads"]})
            unit = (root / UNIT).read_text()
            self.assertIn("DefaultDependencies=no\n", unit)
            self.assertIn("Before=sysinit.target cloud-init-local.service\n", unit)
            self.assertIn("After=local-fs.target systemd-random-seed.service systemd-tmpfiles-setup.service\n", unit)
            self.assertIn("ExecStart=/usr/bin/python3 /var/lib/cindy-cloud-seal/seal-on-next-boot.py --run\n", unit)
            self.assertEqual(os.readlink(root / WANTS), "/etc/systemd/system/cindy-cloud-seal.service")
            stage = root / "var/lib/cindy-cloud-seal"
            self.assertEqual(
                (stage / "seal-offline-image.py").read_bytes(),
                Path(__file__).with_name("seal-offline-image.py").read_bytes(),
            )
            self.assertTrue((stage / "seal-on-next-boot.py").is_file())
            self.assertEqual(json.loads((stage / "plan.json").read_text()), plan)
            self.assertFalse((root / "var/lib/cindy-cloud-seal-refused").exists())

            module.arm(root)
            self.assertEqual(json.loads((stage / "plan.json").read_text()), {"remove": []})

    def test_refuses_to_arm_an_unprepared_builder_or_remove_anything_else(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            fixtures.write_valid_baseline(root)
            with self.assertRaisesRegex(ValueError, "Prepare the Host or desktop image"):
                module.arm(root)
            self.assertFalse((root / UNIT).exists())

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            write = prepared_builder(root)
            write("etc/cindy-keep")
            (root / "tmp/elsewhere").symlink_to(root / "etc")
            for raw in ("/etc/cindy-keep", "/tmp", "/home/ubuntu", "tmp/cindy-cloud-images",
                        "/tmp/missing", "/tmp/elsewhere", "/tmp/../etc/cindy-keep"):
                with self.subTest(raw=raw), self.assertRaises(ValueError):
                    module.arm(root, [raw])
                self.assertFalse((root / UNIT).exists())

    def test_seals_then_powers_off_leaving_no_trace_of_the_seal_or_the_build(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            prepared_builder(root)
            module.arm(root, ["/tmp/cindy-cloud-images", "/home/ubuntu/downloads"])
            machine = Machine(root)

            self.assertEqual(module.run(root, machine.bind, machine.unbind, machine.poweroff), 0)

            self.assertEqual(machine.calls, ["bind", "unbind", "poweroff"])
            for gone in (UNIT, WANTS, "var/lib/cindy-cloud-seal", "tmp/cindy-cloud-images",
                         "home/ubuntu/downloads", "etc/ssh/ssh_host_ed25519_key",
                         "home/ubuntu/.ssh/authorized_keys", "var/lib/cindy-cloud-seal-refused"):
                self.assertFalse((root / gone).exists(), gone)
            self.assertEqual((root / "etc/machine-id").read_text(), "uninitialized\n")

    def test_a_refused_seal_disarms_and_lets_the_builder_boot_to_be_fixed(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            write = prepared_builder(root)
            write("home/ubuntu/.config/Cindy/session")
            module.arm(root, ["/tmp/cindy-cloud-images"])
            machine = Machine(root)

            self.assertEqual(module.run(root, machine.bind, machine.unbind, machine.poweroff), 1)

            self.assertEqual(machine.calls, ["bind", "unbind"])
            self.assertIn("User or enrollment material present in builder",
                          (root / "var/lib/cindy-cloud-seal-refused").read_text())
            for gone in (UNIT, WANTS, "var/lib/cindy-cloud-seal", "tmp/cindy-cloud-images"):
                self.assertFalse((root / gone).exists(), gone)
            build_keys = root / "home/ubuntu/.ssh/authorized_keys"
            owner_keys = root / "home/ubuntu/.ssh/cindy-owner-authorized-keys"
            self.assertTrue(build_keys.exists())
            self.assertEqual(owner_keys.read_bytes(), build_keys.read_bytes())
            self.assertEqual(owner_keys.stat().st_mode & 0o777, 0o600)
            self.assertIn("delete it before arming again", (root / "var/lib/cindy-cloud-seal-refused").read_text())
            self.assertTrue((root / "etc/ssh/ssh_host_ed25519_key").exists())
            self.assertEqual((root / "etc/machine-id").read_text(), "builder\n")

            shutil.rmtree(root / "home/ubuntu/.config/Cindy")
            with self.assertRaisesRegex(ValueError, "cindy-owner-authorized-keys"):
                module.arm(root)
            owner_keys.unlink()
            module.arm(root)
            self.assertEqual(module.run(root, machine.bind, machine.unbind, machine.poweroff), 0)
            self.assertFalse(build_keys.exists())
            self.assertFalse(owner_keys.exists())


    def test_skips_leftovers_already_gone_but_never_follows_a_link(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            prepared_builder(root)
            module.arm(root, ["/tmp/cindy-cloud-images", "/home/ubuntu/downloads"])
            for path in (root / "tmp/cindy-cloud-images").rglob("*"):
                if path.is_file():
                    path.unlink()
            for path in sorted((root / "tmp/cindy-cloud-images").rglob("*"), reverse=True):
                path.rmdir()
            (root / "tmp/cindy-cloud-images").rmdir()
            machine = Machine(root)
            self.assertEqual(module.run(root, machine.bind, machine.unbind, machine.poweroff), 0)
            self.assertEqual(machine.calls, ["bind", "unbind", "poweroff"])
            self.assertFalse((root / "home/ubuntu/downloads").exists())

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            write = prepared_builder(root)
            keep = write("etc/cindy-keep")
            module.arm(root, ["/tmp/cindy-cloud-images"])
            moved = root / "tmp/cindy-cloud-images"
            for path in sorted(moved.rglob("*"), reverse=True):
                path.unlink() if path.is_file() else path.rmdir()
            moved.rmdir()
            moved.symlink_to(root / "etc")
            machine = Machine(root)
            self.assertEqual(module.run(root, machine.bind, machine.unbind, machine.poweroff), 1)
            self.assertEqual(machine.calls, [])
            self.assertTrue(keep.exists())
            self.assertIn("link", (root / "var/lib/cindy-cloud-seal-refused").read_text())
            self.assertFalse((root / UNIT).exists())


if __name__ == "__main__":
    unittest.main()
