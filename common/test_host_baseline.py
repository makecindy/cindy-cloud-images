import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "common/configure-host-baseline.sh"


class HostBaselineTest(unittest.TestCase):
    def _write_fake_tools(self, bin_dir, log_file, uid="0", has_ubuntu=True):
        bin_dir.mkdir(parents=True, exist_ok=True)

        id_script = (
            "#!/bin/sh\n"
            f'if [ "${{1:-}}" = "-u" ]; then echo "{uid}"; exit 0; fi\n'
            f'if [ "${{1:-}}" = "ubuntu" ]; then exit {0 if has_ubuntu else 1}; fi\n'
            "exit 1\n"
        )
        (bin_dir / "id").write_text(id_script)
        (bin_dir / "id").chmod(0o755)

        for tool in ("usermod", "ufw", "systemctl"):
            (bin_dir / tool).write_text(
                f'#!/bin/sh\nprintf "%s %s\\n" "{tool}" "$*" >> "{log_file}"\n'
            )
            (bin_dir / tool).chmod(0o755)

    def test_requires_root_and_ubuntu_user(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            log_file = root / "commands.log"
            bin_dir = root / "bin"
            self._write_fake_tools(bin_dir, log_file, uid="1000")
            env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}")
            result = subprocess.run(["sh", str(SCRIPT)], env=env, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("as root", result.stderr)
            self.assertFalse(log_file.exists())

            self._write_fake_tools(bin_dir, log_file, uid="0", has_ubuntu=False)
            result = subprocess.run(["sh", str(SCRIPT)], env=env, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("ubuntu", result.stderr)
            self.assertFalse(log_file.exists())

    def test_disables_password_enables_ufw_ssh_only_and_cleans_reset_backups(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            log_file = root / "commands.log"
            bin_dir = root / "bin"
            ufw_dir = root / "etc_ufw"
            ufw_dir.mkdir()
            (ufw_dir / "ufw.conf").write_text("ENABLED=yes\n")
            (ufw_dir / "user.rules").write_text("active rules\n")
            (ufw_dir / "user6.rules").write_text("active rules6\n")
            (ufw_dir / "after.rules").write_text("# stock after.rules\n*filter\n:ufw-after-input - [0:0]\nCOMMIT\n")
            (ufw_dir / "after6.rules").write_text("# stock after6.rules\n*filter\n:ufw6-after-input - [0:0]\nCOMMIT\n")
            backup1 = ufw_dir / "user.rules.20261202_010000"
            backup2 = ufw_dir / "before.rules.20261202_010000"
            backup1.write_text("backup\n")
            backup2.write_text("backup\n")

            self._write_fake_tools(bin_dir, log_file, uid="0", has_ubuntu=True)
            env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", UFW_ETC_DIR=str(ufw_dir))
            subprocess.run(["sh", str(SCRIPT)], env=env, check=True)
            # Re-running is idempotent and does not duplicate the DOCKER-USER block.
            subprocess.run(["sh", str(SCRIPT)], env=env, check=True)

            expected_run = [
                "usermod -p * ubuntu",
                "ufw --force reset",
                "ufw default deny incoming",
                "ufw default allow outgoing",
                "ufw allow 22/tcp",
                "ufw --force enable",
                "systemctl enable ufw.service",
            ]
            self.assertEqual(log_file.read_text().splitlines(), expected_run * 2)
            self.assertFalse(backup1.exists())
            self.assertFalse(backup2.exists())
            self.assertTrue((ufw_dir / "user.rules").exists())
            self.assertTrue((ufw_dir / "user6.rules").exists())
            self.assertTrue((ufw_dir / "ufw.conf").exists())

            for filename, forward_chain in (("after.rules", "ufw-user-forward"), ("after6.rules", "ufw6-user-forward")):
                after_path = ufw_dir / filename
                content = after_path.read_text()
                self.assertEqual(content.count("# BEGIN CINDY DOCKER UFW RULES"), 1)
                self.assertIn(f"# stock {filename}", content)
                self.assertIn(":DOCKER-USER - [0:0]", content)
                self.assertIn("-F DOCKER-USER", content)
                self.assertIn(f":{forward_chain} - [0:0]", content)
                self.assertLess(
                    content.index(f":{forward_chain} - [0:0]"),
                    content.index(f"-A DOCKER-USER -j {forward_chain}"),
                    "ufw lists after*.rules before it creates its user chains, so the jump needs a declaration",
                )
                self.assertIn(f"-A DOCKER-USER -j {forward_chain}", content)
                self.assertIn("-A DOCKER-USER -j DROP", content)
                self.assertEqual(after_path.stat().st_mode & 0o777, 0o640)

    def test_desktop_and_host_recipes_install_ufw_and_call_baseline(self):
        desktop = (REPO / "desktop/install-desktop.sh").read_text()
        host = (REPO / "host/install-host-dependencies.sh").read_text()
        self.assertIn(" ufw", desktop)
        self.assertIn("common/configure-host-baseline.sh", desktop)
        self.assertIn(" ufw ", host)
        self.assertIn("common/configure-host-baseline.sh", host)


if __name__ == "__main__":
    unittest.main()
