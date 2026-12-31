import importlib.util
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "seal_image", Path(__file__).with_name("seal-offline-image.py")
)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
spec = importlib.util.spec_from_file_location(
    "unselected_release", Path(__file__).with_name("unselected_release.py")
)
removal = importlib.util.module_from_spec(spec)
spec.loader.exec_module(removal)
spec = importlib.util.spec_from_file_location("cloud_metrics", Path(__file__).with_name("cloud_metrics.py"))
cloud_metrics = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cloud_metrics)


HOST_DIGESTS = {"cn": "c" * 64, "global": "9" * 64}
RELEASE = "0.1.146-" + "a" * 64
# Ubuntu 24.04 cloud image layout, with the line Lightsail appends for its browser SSH.
SSHD_CONFIG = (
    "Include /etc/ssh/sshd_config.d/*.conf\n\n#PermitRootLogin prohibit-password\n"
    "KbdInteractiveAuthentication no\nUsePAM yes\nSubsystem sftp /usr/lib/openssh/sftp-server\n"
    "TrustedUserCAKeys /etc/ssh/lightsail_instance_ca.pub\n"
)
OWNER_SSH = (
    "AuthorizedKeysFile .ssh/cindy-owner-authorized-keys\nAuthorizedKeysCommand none\n"
    "TrustedUserCAKeys none\nPermitRootLogin no\nPasswordAuthentication no\n"
    "KbdInteractiveAuthentication no\nExposeAuthInfo yes\n"
)


def write(root, name, data="fixture"):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data)
    return path


def prepare_host(root):
    """The files host/prepare-host-image.py leaves for region selection."""
    write(root, "etc/systemd/user/cindy-cloud-host.service",
          "[Service]\nExecStartPre=/usr/local/lib/cindy-cloud-host/run login\n"
          "ExecStart=/usr/local/lib/cindy-cloud-host/run serve\n")
    write(root, "usr/local/lib/cindy-cloud/region", "#!/bin/bash\n")
    write(root, "usr/local/lib/cindy-cloud-host/run", "".join(
        f"  {region}) release=/opt/cindy-cloud-host/{digest} ;;\n" for region, digest in HOST_DIGESTS.items()
    ))
    for region, digest in HOST_DIGESTS.items():
        write(root, f"opt/cindy-cloud-host/{digest}/release.json", json.dumps({"region": region}))
    removal.install(root, "root", *(f"/opt/cindy-cloud-host/{HOST_DIGESTS[r]}" for r in ("cn", "global")))


def prepare_desktop(root):
    """The files desktop/install-desktop.sh leaves: both regions installed as Cindy's user installer does."""
    write(root, "etc/systemd/user/cindy-cloud-desktop.service")
    write(root, "usr/local/lib/cindy-cloud/region", "#!/bin/bash\n")
    prefixes = {}
    for region in ("cn", "global"):
        prefix = root / "home/ubuntu/.local/opt" / ("cindy-" + region)
        write(root, str(prefix.relative_to(root) / ".cindy-user-install"), f"cindy-user-install-v1:{region}\n")
        write(root, str(prefix.relative_to(root) / ".install.lock"), "")
        write(root, str(prefix.relative_to(root) / "launch"), "#!/bin/sh\n")
        write(root, str(prefix.relative_to(root) / f"releases/{RELEASE}/resources/linux-build-info"),
              f"cindy-linux-v1\n0.1.146\nx64\n{region}\nCindy\n")
        (prefix / "current").symlink_to("releases/" + RELEASE)
        prefixes[region] = prefix
    removal.install(root, "ubuntu", "/home/ubuntu/.local/opt/cindy-cn", "/home/ubuntu/.local/opt/cindy-global")
    return prefixes


def damage_removal(root, releases):
    """Ways an image could lose the removal of the unused region's release, or aim it elsewhere."""
    service = root / "etc/systemd/system/cindy-cloud-remove-unselected.service"
    return {
        "no removal script": lambda: (root / "usr/local/lib/cindy-cloud/remove-unselected").unlink(),
        "timer not enabled": lambda: (root / "etc/systemd/system/timers.target.wants/cindy-cloud-remove-unselected.timer").unlink(),
        "no timer": lambda: (root / "etc/systemd/system/cindy-cloud-remove-unselected.timer").unlink(),
        "other releases": lambda: service.write_text(service.read_text().replace(releases[1], releases[0] + "-old")),
    }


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


def ufw_after_rules(forward_chain):
    return "\n".join([
        "# BEGIN CINDY DOCKER UFW RULES",
        "*filter",
        f":{forward_chain} - [0:0]",
        ":DOCKER-USER - [0:0]",
        "-F DOCKER-USER",
        "-A DOCKER-USER -m conntrack --ctstate RELATED,ESTABLISHED -j RETURN",
        "-A DOCKER-USER -i lo -j RETURN",
        "-A DOCKER-USER -i docker0 -j RETURN",
        "-A DOCKER-USER -i br-+ -j RETURN",
        f"-A DOCKER-USER -j {forward_chain}",
        "-A DOCKER-USER -j DROP",
        "COMMIT",
        "# END CINDY DOCKER UFW RULES",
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
    write("etc/ufw/after.rules", ufw_after_rules("ufw-user-forward"))
    write("etc/ufw/after6.rules", ufw_after_rules("ufw6-user-forward"))
    write("etc/docker/daemon.json", '{"ip": "127.0.0.1"}\n')
    write("etc/ssh/sshd_config", SSHD_CONFIG)
    write("etc/ssh/sshd_config.d/00-cindy-cloud-owner.conf", OWNER_SSH)
    write("etc/ssh/sshd_config.d/60-cloudimg-settings.conf", "PasswordAuthentication no\n")
    wants = root / "etc/systemd/system/multi-user.target.wants"
    wants.mkdir(parents=True, exist_ok=True)
    link = wants / "ufw.service"
    if link.exists() or link.is_symlink():
        link.unlink()
    link.symlink_to("/usr/lib/systemd/system/ufw.service")
    cloud_metrics.install(root)
    return write


class SealImageTest(unittest.TestCase):
    def test_retains_user_data_and_only_seals_clean_offline_image(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            write = write_valid_baseline(root)

            prepare_host(root)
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
                ".config/systemd/user/cindy-keepalive.service",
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
            # Installed for root as well: docker login and gh auth login leave credentials there.
            for name in ("root/.docker/config.json", "root/.config/gh/hosts.yml"):
                root_state = write(name)
                with self.assertRaisesRegex(ValueError, "Root credentials"):
                    module.seal(root)
                self.assertTrue(root_state.exists() and host_key.exists())
                root_state.unlink()
                parent = root_state.parent
                while parent != root / "root" and not any(parent.iterdir()):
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
            for name in ("instance-key.pem", ".instance-key.leftover", ".enroll.leftover", "metrics.json",
                         ".metrics.json.leftover"):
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
            region = write("etc/cindy-cloud/region", "global\n")
            with self.assertRaisesRegex(ValueError, "Provisioned region is present"):
                module.seal(root)
            region.unlink()
            region.symlink_to(root / "elsewhere")
            with self.assertRaisesRegex(ValueError, "Unexpected image link"):
                module.seal(root)
            self.assertTrue(host_key.exists())
            region.unlink()
            cloud = write("var/lib/cloud/instances/test-id/user-data.txt")
            first_boot_update = write("var/lib/cindy-cloud-desktop/update.done")
            ufw_backup = write("etc/ufw/user.rules.20261202_010000")
            docker_engine_id = write("var/lib/docker/engine-id", "builder-engine-id\n")
            docker_key = write("etc/docker/key.json", '{"kty":"EC"}')
            selected = write("var/lib/cindy-cloud-desktop/region.selected", "cn\n")
            removed = write("var/lib/cindy-cloud/unselected-removed", "cn\n")
            write("etc/machine-id")
            module.seal(root)
            self.assertEqual((root / "etc/machine-id").read_text(), "uninitialized\n")
            self.assertFalse(
                host_key.exists()
                or cloud.exists()
                or first_boot_update.exists()
                or selected.exists()
                or docker_engine_id.exists()
                or docker_key.exists()
            )
            self.assertFalse(removed.exists(), "Each clone removes its unused release after its own sign-in")
            self.assertFalse(ufw_backup.exists())
            self.assertTrue((root / "etc/ufw/user.rules").is_file())

    def test_refuses_image_without_metrics_service_or_with_a_signing_key(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            write = write_valid_baseline(root)
            prepare_host(root)
            host_key = write("etc/ssh/ssh_host_ed25519_key")
            link = root / "etc/systemd/system/multi-user.target.wants/cindy-cloud-metrics.service"
            link.unlink()
            with self.assertRaisesRegex(ValueError, "Cloud metrics service is not enabled"):
                module.seal(root)
            link.symlink_to("/etc/systemd/system/cindy-cloud-metrics.service")
            agent = root / module.METRICS_AGENT
            agent.unlink()
            with self.assertRaisesRegex(ValueError, "Cloud metrics service missing"):
                module.seal(root)
            cloud_metrics.install(root)
            state = root / module.METRICS_STATE
            state.mkdir(parents=True)
            for name in ("key.pem", ".key.123"):
                key = write(module.METRICS_STATE + "/" + name)
                with self.assertRaisesRegex(ValueError, "Cloud metrics signing key"):
                    module.seal(root)
                self.assertTrue(key.exists() and host_key.exists())
                key.unlink()
            # The empty directory the service leaves on a builder it started on is fine.
            module.seal(root)
            self.assertFalse(host_key.exists())

    def test_host_image_selects_between_both_regions(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            write_valid_baseline(root)
            prepare_host(root)
            write(root, "etc/machine-id")
            runner = root / "usr/local/lib/cindy-cloud-host/run"
            unit = root / "etc/systemd/user/cindy-cloud-host.service"
            sound = runner.read_text(), unit.read_text()
            cases = {
                "one region": lambda: runner.write_text(sound[0].splitlines(True)[0]),
                "same release twice": lambda: runner.write_text(sound[0].replace(HOST_DIGESTS["global"], HOST_DIGESTS["cn"])),
                "hardcoded unit": lambda: unit.write_text(
                    f"ExecStart=/opt/cindy-cloud-host/{HOST_DIGESTS['cn']}/cindy-host serve\n"
                ),
                "missing release": lambda: shutil.rmtree(root / "opt/cindy-cloud-host" / HOST_DIGESTS["global"]),
                "swapped release": lambda: (root / f"opt/cindy-cloud-host/{HOST_DIGESTS['global']}/release.json").write_text(
                    json.dumps({"region": "cn"})
                ),
                "no reader": lambda: (root / "usr/local/lib/cindy-cloud/region").unlink(),
                **damage_removal(root, [f"/opt/cindy-cloud-host/{HOST_DIGESTS[r]}" for r in ("cn", "global")]),
            }
            for name, damage in cases.items():
                with self.subTest(name):
                    damage()
                    with self.assertRaises(ValueError):
                        module.seal(root)
                    runner.write_text(sound[0])
                    unit.write_text(sound[1])
                    prepare_host(root)
            module.seal(root)
            for digest in HOST_DIGESTS.values():
                self.assertTrue((root / "opt/cindy-cloud-host" / digest / "release.json").is_file(),
                                "The sealed image keeps both releases")

    def test_desktop_image_carries_both_clean_user_installs(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            write_valid_baseline(root)
            write(root, "etc/machine-id")
            prefixes = prepare_desktop(root)
            home = root / "home/ubuntu"
            cases = {
                "missing region": (lambda: shutil.rmtree(prefixes["global"]), "global user installation missing"),
                "user data inside": (lambda: write(root, str(prefixes["cn"].relative_to(root) / "Local Storage/leveldb")),
                                     "holds more than releases: Local Storage"),
                "unfinished release": (lambda: (prefixes["cn"] / "releases/.stage.ABCDEFGH").mkdir(),
                                       "holds more than releases: releases/.stage.ABCDEFGH"),
                "file among releases": (lambda: write(root, str(prefixes["cn"].relative_to(root) / "releases/notes")),
                                        "holds more than releases"),
                "wrong marker": (lambda: (prefixes["cn"] / ".cindy-user-install").write_text("cindy-user-install-v1:global\n"),
                                 "no matching marker"),
                "pending marker": (lambda: (prefixes["cn"] / ".cindy-user-install").write_text("cindy-user-install-v1:pending\n"),
                                   "no matching marker"),
                "wrong build": (lambda: (prefixes["global"] / "current/resources/linux-build-info").write_text(
                    "cindy-linux-v1\n0.1.146\nx64\ncn\nCindy\n"), "is not a global release"),
                "current outside": (lambda: ((prefixes["cn"] / "current").unlink(), (prefixes["cn"] / "current").symlink_to(root)),
                                    "invalid current release"),
                "previous outside": (lambda: (prefixes["cn"] / "previous").symlink_to("/tmp"), "invalid previous release"),
                "no launcher": (lambda: (prefixes["global"] / "launch").unlink(), "is incomplete"),
                "another prefix": (lambda: (home / ".local/opt/cindy").mkdir(), "Unexpected Cindy installation: cindy"),
                "registered entry": (lambda: write(root, "home/ubuntu/.local/share/applications/com.xd.cindy.user.h0123456789abcdef.desktop"),
                                     "User or enrollment material"),
                "profile": (lambda: write(root, "home/ubuntu/.config/CindyBeta/Preferences"), "User or enrollment material"),
                "user state": (lambda: write(root, "home/ubuntu/.local/state/cindy-cloud-desktop/keyring-secret"),
                               "User or enrollment material"),
                "sign-in marker": (lambda: write(root, "home/ubuntu/.local/state/cindy-cloud/"
                                                 "0b7c6f9e-3d5a-4c1b-9e8f-2a6d4c8b1e07/signed-in", "membership"),
                                   "User or enrollment material"),
                **{
                    name: (damage, "removal is not installed")
                    for name, damage in damage_removal(
                        root, ["/home/ubuntu/.local/opt/cindy-cn", "/home/ubuntu/.local/opt/cindy-global"]
                    ).items()
                },
            }
            for name, (damage, message) in cases.items():
                with self.subTest(name):
                    damage()
                    with self.assertRaisesRegex(ValueError, message):
                        module.seal(root)
                    for path in (home / ".local", home / ".config"):
                        shutil.rmtree(path, ignore_errors=True)
                    prefixes = prepare_desktop(root)
            module.seal(root)
            self.assertTrue(all(prefix.is_dir() for prefix in prefixes.values()), "Sealing keeps the releases")

    def test_a_development_desktop_image_has_no_user_installs(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            write_valid_baseline(root)
            write(root, "etc/systemd/user/cindy-cloud-desktop.service")
            write(root, "usr/local/lib/cindy-cloud/region", "#!/bin/bash\n")
            write(root, "etc/machine-id")
            with self.assertRaisesRegex(ValueError, "user installations missing"):
                module.seal(root)
            write(root, "usr/local/lib/cindy-cloud-desktop/system-package", "cindydev\n")
            module.seal(root)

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
            ("ufw missing IPv4 DOCKER-USER", "etc/ufw/after.rules", "# empty\n", "DOCKER-USER"),
            (
                "ufw undeclared IPv4 forward chain",
                "etc/ufw/after.rules",
                ufw_after_rules("ufw-user-forward").replace(":ufw-user-forward - [0:0]\n", ""),
                "DOCKER-USER",
            ),
            ("ufw missing IPv6 DOCKER-USER", "etc/ufw/after6.rules", "# empty\n", "DOCKER-USER"),
            ("docker non-loopback bind", "etc/docker/daemon.json", '{"ip": "0.0.0.0"}\n', "127.0.0.1"),
            ("docker invalid json", "etc/docker/daemon.json", "{not-json\n", "not valid JSON"),
        ]
        for label, rel, content, pattern in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as temp:
                root = Path(temp).resolve()
                write = write_valid_baseline(root)
                prepare_host(root)
                write("etc/machine-id")
                host_key = write("etc/ssh/ssh_host_ed25519_key")
                write(rel, content)
                with self.assertRaisesRegex(ValueError, pattern):
                    module.seal(root)
                self.assertTrue(host_key.exists())

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            write = write_valid_baseline(root)
            prepare_host(root)
            write("etc/machine-id")
            (root / "etc/systemd/system/multi-user.target.wants/ufw.service").unlink()
            with self.assertRaisesRegex(ValueError, "ufw.service must be enabled"):
                module.seal(root)

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            write = write_valid_baseline(root)
            prepare_host(root)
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
                    prepare_host(root)
                    host_key = write("etc/ssh/ssh_host_ed25519_key")
                    write(f"etc/ufw/{filename}", ufw_rules(prefix, rule))
                    with self.assertRaisesRegex(ValueError, filename):
                        module.seal(root)
                    self.assertTrue(host_key.exists())

    def test_refuses_image_that_would_accept_more_than_the_owners_keys(self):
        conf = "etc/ssh/sshd_config.d/00-cindy-cloud-owner.conf"
        cases = {
            "a cloud's user CA": OWNER_SSH.replace("TrustedUserCAKeys none\n", ""),
            "the default key list": OWNER_SSH.replace("AuthorizedKeysFile .ssh/cindy-owner-authorized-keys\n", ""),
            "a commented-out CA line": OWNER_SSH.replace("TrustedUserCAKeys none", "# TrustedUserCAKeys none"),
        }
        for label, content in cases.items():
            for prepare in (prepare_host, prepare_desktop):
                with self.subTest(label=label, runtime=prepare.__name__), tempfile.TemporaryDirectory() as temp:
                    root = Path(temp).resolve()
                    write = write_valid_baseline(root)
                    prepare(root)
                    write("etc/machine-id")
                    host_key = write("etc/ssh/ssh_host_ed25519_key")
                    write(conf, content)
                    with self.assertRaisesRegex(ValueError, "only the owner's keys"):
                        module.seal(root)
                    self.assertTrue(host_key.exists())

        main = "etc/ssh/sshd_config"
        include = "Include /etc/ssh/sshd_config.d/*.conf\n"
        effective = {
            "an earlier CA in the same file": (conf, "TrustedUserCAKeys /etc/ssh/ca.pub\n" + OWNER_SSH),
            "an earlier key list in the same file": (
                conf, "AuthorizedKeysFile .ssh/authorized_keys\n" + OWNER_SSH),
            "a drop-in read before the owner's": (
                "etc/ssh/sshd_config.d/00-a-cloud.conf", "TrustedUserCAKeys /etc/ssh/ca.pub\n"),
            "a CA before the Include": (main, "TrustedUserCAKeys /etc/ssh/ca.pub\n" + SSHD_CONFIG),
            "the owner list only for some logins": (
                main, SSHD_CONFIG.replace(include, "Match User ubuntu\n" + include)),
            "a Match block of its own": (conf, "Match Address 10.0.0.0/8\n" + OWNER_SSH),
        }
        for label, (name, content) in effective.items():
            with self.subTest(label=label), tempfile.TemporaryDirectory() as temp:
                root = Path(temp).resolve()
                write = write_valid_baseline(root)
                prepare_host(root)
                write("etc/machine-id")
                host_key = write("etc/ssh/ssh_host_ed25519_key")
                write(name, content)
                with self.assertRaisesRegex(ValueError, "owner's keys|under Match"):
                    module.seal(root)
                self.assertTrue(host_key.exists())

        for label, (name, content) in {
            "keywords in any case and with =": (conf, OWNER_SSH.replace(
                "TrustedUserCAKeys none", "trustedusercakeys=None")),
            "the owner settings in the main file": (main, OWNER_SSH + SSHD_CONFIG),
        }.items():
            with self.subTest(label=label), tempfile.TemporaryDirectory() as temp:
                root = Path(temp).resolve()
                write = write_valid_baseline(root)
                prepare_host(root)
                write("etc/machine-id")
                write(name, content)
                module.seal(root)

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            write = write_valid_baseline(root)
            prepare_host(root)
            write("etc/machine-id")
            (root / main).unlink()
            with self.assertRaisesRegex(ValueError, "only the owner's keys"):
                module.seal(root)

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            write = write_valid_baseline(root)
            prepare_host(root)
            write("etc/machine-id")
            (root / conf).unlink()
            with self.assertRaisesRegex(ValueError, "only the owner's keys"):
                module.seal(root)
            outside = write("etc/ssh/elsewhere.conf", OWNER_SSH)
            (root / conf).symlink_to(outside)
            with self.assertRaisesRegex(ValueError, "Unexpected image link"):
                module.seal(root)
