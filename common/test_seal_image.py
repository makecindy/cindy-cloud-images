import importlib.util
import os
import tempfile
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "seal_image", Path(__file__).with_name("seal-offline-image.py")
)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def ufw_rules(prefix, *extra_rules, ssh=True):
    return "\n".join([
        "*filter",
        f":{prefix}-user-input - [0:0]",
        f":{prefix}-user-limit-accept - [0:0]",
        "### RULES ###",
        *([f"-A {prefix}-user-input -p tcp --dport 22 -j ACCEPT"] if ssh else []),
        *extra_rules,
        "### END RULES ###",
        f"-A {prefix}-user-limit-accept -j ACCEPT",
        "COMMIT",
        "",
    ])


def write_valid_baseline(root):
    def write(name, data="fixture"):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data)
        return path

    write("etc/shadow", "root:*:19000:0:99999:7:::\nubuntu:*:19000:0:99999:7:::\n")
    write("etc/ufw/ufw.conf", "ENABLED=yes\nLOGLEVEL=low\n")
    write("etc/default/ufw", 'IPV6=yes\nDEFAULT_INPUT_POLICY="DROP"\nDEFAULT_OUTPUT_POLICY="ACCEPT"\n')
    write("etc/ufw/user.rules", ufw_rules("ufw"))
    write("etc/ufw/user6.rules", ufw_rules("ufw6"))
    wants = root / "etc/systemd/system/multi-user.target.wants"
    wants.mkdir(parents=True, exist_ok=True)
    link = wants / "ufw.service"
    if link.exists() or link.is_symlink():
        link.unlink()
    link.symlink_to("/usr/lib/systemd/system/ufw.service")
    return write


class SealImageTest(unittest.TestCase):
    def test_retains_user_data_and_only_seals_clean_offline_image(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            write = write_valid_baseline(root)

            write("etc/systemd/user/cindy-cloud-host.service")
            user = write("home/ubuntu/.config/Cindy/session")
            host_key = write("etc/ssh/ssh_host_ed25519_key")
            with self.assertRaises(ValueError):
                module.seal(root)
            self.assertTrue(user.exists() and host_key.exists())
            user.unlink()
            user.parent.rmdir()
            for name in (
                ".config/CindyGlobal/auto-update-settings.json",
                ".config/CindyDev/auto-update-settings.json",
                ".config/google-chrome/Default/History",
                ".cache/google-chrome/Default/Cache_Data/index",
                ".docker/config.json",
                ".config/gh/hosts.yml",
                ".pki/nssdb/cert9.db",
                ".mozilla/firefox/profiles.ini",
                "snap/firefox/common/.mozilla/firefox/profiles.ini",
                ".ssh/cindy-owner-authorized-keys.held",
            ):
                browser_state = write("home/ubuntu/" + name)
                with self.assertRaisesRegex(ValueError, "User or enrollment material"):
                    module.seal(root)
                self.assertTrue(browser_state.exists() and host_key.exists())
                browser_state.unlink()
                parent = browser_state.parent
                while parent != root / "home/ubuntu" and not any(parent.iterdir()):
                    parent.rmdir()
                    parent = parent.parent
            snap_state = write("var/lib/snapd/state.json", '{"data":{"auth":{"device":{"key-id":"builder"}}}}')
            with self.assertRaisesRegex(ValueError, "Snap account or device"):
                module.seal(root)
            snap_state.write_text('{"data":{"auth":{"device":{"brand":"generic"}}}}')
            snap_key = write("var/lib/snapd/device/private-keys-v1/fixture")
            with self.assertRaisesRegex(ValueError, "Snap device private keys"):
                module.seal(root)
            self.assertTrue(host_key.exists())
            snap_key.unlink()
            for name in ("instance-key.pem", ".instance-key.leftover", ".enroll.leftover"):
                identity = write("etc/cindy-cloud/" + name)
                with self.assertRaisesRegex(ValueError, "Guest enrollment"):
                    module.seal(root)
                self.assertTrue(identity.exists())
                identity.unlink()
            provisioned_name = write("etc/cindy-cloud-host/device-name.env", 'CINDY_HOST_DEVICE_NAME="builder"\n')
            with self.assertRaisesRegex(ValueError, "Per-machine Host device name"):
                module.seal(root)
            self.assertTrue(provisioned_name.exists() and host_key.exists())
            provisioned_name.unlink()
            staged_name = write(
                "etc/cindy-cloud-host/.device-name.orphan",
                'CINDY_HOST_DEVICE_NAME="builder"\n',
            )
            with self.assertRaisesRegex(ValueError, "Per-machine Host device name"):
                module.seal(root)
            self.assertTrue(staged_name.exists() and host_key.exists())
            staged_name.unlink()
            cloud = write("var/lib/cloud/instances/test-id/user-data.txt")
            first_boot_update = write("var/lib/cindy-cloud-desktop/update.done")
            ufw_backup = write("etc/ufw/user.rules.20261202_010000")
            docker_key = write("etc/docker/key.json", '{"kty":"EC"}')
            write("etc/machine-id")
            module.seal(root)
            self.assertEqual((root / "etc/machine-id").read_text(), "uninitialized\n")
            self.assertFalse(
                host_key.exists()
                or cloud.exists()
                or first_boot_update.exists()
                or ufw_backup.exists()
                or docker_key.exists()
            )
            self.assertTrue((root / "etc/ufw/user.rules").is_file())

    def test_refuses_image_without_disabled_ubuntu_password_or_ufw_baseline(self):
        cases = [
            ("active hash", "etc/shadow", "ubuntu:$y$j9T$abc:19000:0:99999:7:::\n", "ubuntu password"),
            ("empty password", "etc/shadow", "ubuntu::19000:0:99999:7:::\n", "ubuntu password"),
            ("bang-locked password", "etc/shadow", "ubuntu:!$y$j9T$abc:19000:0:99999:7:::\n", "ubuntu password"),
            ("ufw disabled", "etc/ufw/ufw.conf", "ENABLED=no\n", "ufw must be enabled"),
            (
                "ufw allow incoming",
                "etc/default/ufw",
                'DEFAULT_INPUT_POLICY="ACCEPT"\nDEFAULT_OUTPUT_POLICY="ACCEPT"\n',
                "default policy",
            ),
            ("ufw missing IPv4 SSH", "etc/ufw/user.rules", ufw_rules("ufw", ssh=False), "TCP 22"),
            ("ufw missing IPv6 SSH", "etc/ufw/user6.rules", ufw_rules("ufw6", ssh=False), "TCP 22"),
        ]
        for label, rel, content, pattern in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as temp:
                root = Path(temp).resolve()
                write = write_valid_baseline(root)
                write("etc/systemd/user/cindy-cloud-host.service")
                write("etc/machine-id")
                host_key = write("etc/ssh/ssh_host_ed25519_key")
                write(rel, content)
                with self.assertRaisesRegex(ValueError, pattern):
                    module.seal(root)
                self.assertTrue(host_key.exists())

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            write = write_valid_baseline(root)
            write("etc/systemd/user/cindy-cloud-host.service")
            write("etc/machine-id")
            (root / "etc/systemd/system/multi-user.target.wants/ufw.service").unlink()
            with self.assertRaisesRegex(ValueError, "ufw.service must be enabled"):
                module.seal(root)

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            write = write_valid_baseline(root)
            write("etc/systemd/user/cindy-cloud-host.service")
            write("etc/machine-id")
            link = root / "etc/systemd/system/multi-user.target.wants/ufw.service"
            link.unlink()
            link.symlink_to("/lib/systemd/system/ufw.service")
            module.seal(root)
            self.assertEqual(os.readlink(link), "/lib/systemd/system/ufw.service")

    def test_refuses_extra_ufw_inbound_rules_before_sealing(self):
        for filename, prefix in (("user.rules", "ufw"), ("user6.rules", "ufw6")):
            for rule in (
                f"-A {prefix}-user-input -p tcp --dport 8080 -j ACCEPT",
                f"-A {prefix}-user-input -j {prefix}-user-limit-accept",
                "-I INPUT -j ACCEPT",
            ):
                with self.subTest(filename=filename, rule=rule), tempfile.TemporaryDirectory() as temp:
                    root = Path(temp).resolve()
                    write = write_valid_baseline(root)
                    write("etc/systemd/user/cindy-cloud-host.service")
                    host_key = write("etc/ssh/ssh_host_ed25519_key")
                    write(f"etc/ufw/{filename}", ufw_rules(prefix, rule))
                    with self.assertRaisesRegex(ValueError, filename):
                        module.seal(root)
                    self.assertTrue(host_key.exists())
