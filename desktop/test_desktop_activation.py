import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
from tempfile import TemporaryDirectory
import unittest

REGION_SOURCE = (Path(__file__).parent.parent / "common/region.sh").read_text()
RELEASE = "releases/0.1.146-" + "a" * 64


def make_user_install(home, region, calls, build_region=None):
    """A release as Cindy's install-user.sh leaves it, with a register-desktop.sh that records its call."""
    prefix = home / ".local/opt" / ("cindy-" + region)
    resources = prefix / RELEASE / "resources"
    (resources / "linux").mkdir(parents=True)
    (prefix / ".cindy-user-install").write_text(f"cindy-user-install-v1:{region}\n")
    (prefix / "current").symlink_to(RELEASE)
    (prefix / "launch").write_text(f"#!/bin/sh\nexec '{prefix}/current/Cindy' \"$@\"\n")
    (resources / "linux-build-info").write_text(
        f"cindy-linux-v1\n0.1.146\nx64\n{build_region or region}\nCindy\n"
    )
    # The real script names the entry after the sha256 of the resolved prefix.
    entry_id = hashlib.sha256(os.path.realpath(prefix).encode()).hexdigest()[:16]
    entry = home / f".local/share/applications/com.xd.cindy.user.h{entry_id}.desktop"
    (resources / "linux/register-desktop.sh").write_text(
        f"""set -eu
printf 'register %s HOME=%s\\n' "$*" "$HOME" >> '{calls}'
mkdir -p '{entry.parent}'
printf '[Desktop Entry]\\nExec="%s/launch" %%U\\n' "$1" > '{entry}'
"""
    )
    return prefix, entry


class DesktopActivationTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        work = Path(temporary.name).resolve()
        self.work = work
        self.home = work / "home"
        self.home.mkdir()
        self.calls = work / "calls"
        self.state = work / "var/lib/cindy-cloud-desktop"
        self.shared = work / "usr/local/share/cindy-cloud-desktop"
        self.lib = work / "usr/local/lib/cindy-cloud-desktop"
        self.lib.mkdir(parents=True)
        self.defaults_dir = work / "etc/cindy-cloud-desktop"
        self.locale_file = work / "etc/default/locale"
        self.locale_file.parent.mkdir(parents=True)
        self.region_file = work / "etc/cindy-cloud/region"
        self.region_file.parent.mkdir(parents=True)
        self.reader = work / "region"
        self.reader.write_text(
            REGION_SOURCE.replace("file=/etc/cindy-cloud/region", f"file='{self.region_file}'").replace(
                "-user 0 -group 0", f"-user {os.getuid()} -group {os.getgid()}"
            )
        )
        self.prefixes, self.entries = {}, {}
        for region in ("cn", "global"):
            self.prefixes[region], self.entries[region] = make_user_install(self.home, region, self.calls)
        installer = Path(__file__).with_name("install-desktop.sh").read_text()
        self.installer = installer
        _, start, rest = installer.partition("<<'ACTIVATE'\n")
        activate, end, _ = rest.partition("\nACTIVATE\n")
        self.assertTrue(start and end, "The installer must emit the activation script")

        # Run the generated script without root or systemd. Redirect only the
        # machine-specific paths into the temporary guest fixture.
        replacements = {
            "defaults_dir=/etc/cindy-cloud-desktop": 'defaults_dir="$TEST_DEFAULTS_DIR"',
            "locale_file=/etc/default/locale": 'locale_file="$TEST_LOCALE_FILE"',
            "state=/var/lib/cindy-cloud-desktop": f"state='{self.state}'",
            "shared=/usr/local/share/cindy-cloud-desktop": f"shared='{self.shared}'",
            "/usr/local/lib/cindy-cloud-desktop/system-package": f"'{self.lib}/system-package'",
            "/usr/local/lib/cindy-cloud/region": f"bash '{self.reader}'",
            "home=~ubuntu": 'home="$TEST_HOME"',
        }
        for old, new in replacements.items():
            self.assertIn(old, activate)
            activate = activate.replace(old, new)
        self.activate = """
loginctl() { :; }
systemctl() { printf 'systemctl %s\\n' "$*" >> "$TEST_CALLS"; }
id() { printf '%s\\n' "$UID"; }
runuser() {
    [[ $1 == -u && $2 == ubuntu && $3 == -- ]] || return 1
    shift 3
    if [[ $1 == env && $2 == XDG_RUNTIME_DIR=* ]]; then
        shift 2
        printf '%s\\n' "$*" >> "$TEST_CALLS"  # systemctl --user
        return
    fi
    "$@"
}
""" + activate

    def activate_desktop(self, *args, check=True):
        result = subprocess.run(
            ["bash", "-c", self.activate, "activate", *args],
            env=dict(
                os.environ,
                TEST_HOME=str(self.home),
                TEST_CALLS=str(self.calls),
                TEST_DEFAULTS_DIR=str(self.defaults_dir),
                TEST_LOCALE_FILE=str(self.locale_file),
            ),
            capture_output=True,
            text=True,
        )
        if check:
            self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls.read_text().splitlines() if self.calls.exists() else []
        self.calls.unlink(missing_ok=True)
        return result, calls

    def provision(self, content, mode=0o444):
        self.region_file.unlink(missing_ok=True)
        if content is not None:
            self.region_file.write_text(content)
            self.region_file.chmod(mode)

    def test_selects_the_provisioned_region_and_keeps_the_other_until_sign_in(self):
        for content, region, other in (
            (None, "cn", "global"),
            ("cn\n", "cn", "global"),
            ("global\n", "global", "cn"),
            ("global", "global", "cn"),
        ):
            with self.subTest(region_file=content):
                self.setUp()
                self.provision(content)
                _, calls = self.activate_desktop()
                prefix, entry = self.prefixes[region], self.entries[region]
                self.assertTrue(prefix.is_dir())
                # cindy-cloud-remove-unselected.timer removes it after Cindy's first cloud sign-in.
                self.assertTrue(self.prefixes[other].is_dir(), "Activation never removes the other region")
                self.assertNotIn(f"register {self.prefixes[other]} HOME={self.home}", calls)
                self.assertIn(f"register {prefix} HOME={self.home}", calls)
                self.assertEqual(entry.read_text(), f'[Desktop Entry]\nExec="{prefix}/launch" %U\n')
                autostart = self.home / ".config/autostart/cindy.desktop"
                self.assertEqual(autostart.read_text(), entry.read_text())
                self.assertEqual(stat.S_IMODE(autostart.stat().st_mode), 0o644)
                self.assertEqual((self.shared / "cindy.desktop").read_text(), entry.read_text())
                self.assertEqual((self.state / "region.selected").read_text(), region + "\n")
                self.assertFalse((self.state / "update.done").exists(), "The first-boot update still runs")
                update = calls.index("systemctl start --no-block cindy-cloud-desktop-update.service")
                session = calls.index("systemctl --user --no-block enable --now cindy-cloud-desktop.service")
                self.assertLess(update, session)

    def test_defaults_follow_the_selected_region_and_keep_user_choice(self):
        for content, directory in ((None, "Cindy"), ("cn\n", "Cindy"), ("global\n", "CindyGlobal")):
            with self.subTest(region_file=content):
                self.setUp()
                self.provision(content)
                self.activate_desktop()
                config_dir = self.home / ".config" / directory
                settings = config_dir / "auto-update-settings.json"
                self.assertEqual(json.loads(settings.read_text()), {"autoRelaunchOnIdle": True})
                self.assertEqual(stat.S_IMODE(config_dir.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(settings.stat().st_mode), 0o600)
                # Without this file Cindy's first launch waits for someone to pick the engine folder.
                engine_root = config_dir / "managed-engine-root.json"
                self.assertEqual(json.loads(engine_root.read_text()), {"root": ""})
                self.assertEqual(stat.S_IMODE(engine_root.stat().st_mode), 0o600)
                self.assertEqual(
                    sorted(p.name for p in (self.home / ".config").iterdir()), sorted(["autostart", directory])
                )

                disabled = '{"autoRelaunchOnIdle": false}\n'
                settings.write_text(disabled)
                chosen = '{"root":"/data/engines"}'
                engine_root.write_text(chosen)
                self.activate_desktop()
                self.assertEqual(settings.read_text(), disabled)
                self.assertEqual(engine_root.read_text(), chosen)

    def test_an_invalid_region_never_starts_cindy(self):
        target = self.work / "elsewhere"
        target.write_text("global\n")
        target.chmod(0o444)
        cases = {
            "unknown value": lambda: self.provision("dev\n"),
            "uppercase": lambda: self.provision("CN\n"),
            "two newlines": lambda: self.provision("global\n\n"),
            "writable": lambda: self.provision("global\n", 0o644),
            "symlink": lambda: (self.provision(None), self.region_file.symlink_to(target)),
        }
        for name, provision in cases.items():
            with self.subTest(name):
                self.setUp()
                provision()
                autostart = self.home / ".config/autostart/cindy.desktop"
                autostart.parent.mkdir(parents=True)
                autostart.write_text("stale")
                result, calls = self.activate_desktop(check=False)
                self.assertEqual(result.returncode, 1)
                self.assertIn("Cindy will not start", result.stderr)
                self.assertTrue(self.prefixes["cn"].is_dir() and self.prefixes["global"].is_dir())
                self.assertFalse(autostart.exists())
                self.assertFalse((self.shared / "cindy.desktop").exists())
                self.assertFalse((self.state / "region.selected").exists())
                self.assertTrue((self.state / "update.done").exists(), "Nothing waits for an update")
                self.assertEqual(calls, [], "Neither the update nor the session is started")
                self.assertFalse((self.home / ".config/Cindy").exists())
                self.assertFalse((self.home / ".config/CindyGlobal").exists())

    def test_a_retried_activation_still_installs_the_newest_release(self):
        self.provision("dev\n")
        result, _ = self.activate_desktop(check=False)
        self.assertEqual(result.returncode, 1)
        self.assertTrue((self.state / "update.done").exists())
        # Provisioning fixes the region file and retries.
        self.provision("global\n")
        _, calls = self.activate_desktop()
        self.assertFalse((self.state / "update.done").exists(), "The first-boot update must still run")
        self.assertIn("systemctl start --no-block cindy-cloud-desktop-update.service", calls)
        # Once it has run, a later activation keeps its result.
        (self.state / "update.done").touch()
        self.activate_desktop()
        self.assertTrue((self.state / "update.done").exists())

    def test_never_falls_back_to_the_other_installation(self):
        cases = {
            "missing": lambda: __import__("shutil").rmtree(self.prefixes["global"]),
            "wrong marker": lambda: (self.prefixes["global"] / ".cindy-user-install").write_text(
                "cindy-user-install-v1:cn\n"
            ),
            "wrong build": lambda: (self.prefixes["global"] / RELEASE / "resources/linux-build-info").write_text(
                "cindy-linux-v1\n0.1.146\nx64\ncn\nCindy\n"
            ),
        }
        for name, damage in cases.items():
            with self.subTest(name):
                self.setUp()
                self.provision("global\n")
                damage()
                result, calls = self.activate_desktop(check=False)
                self.assertEqual(result.returncode, 1)
                self.assertIn("Cindy will not start", result.stderr)
                self.assertTrue(self.prefixes["cn"].is_dir())
                self.assertEqual(calls, [])
                self.assertFalse((self.home / ".config/autostart/cindy.desktop").exists())
                self.assertTrue((self.state / "update.done").exists())

    def test_a_development_image_keeps_its_system_package(self):
        (self.lib / "system-package").write_text("cindydev\n")
        self.provision("invalid\n")
        _, calls = self.activate_desktop()
        self.assertTrue(self.prefixes["cn"].is_dir() and self.prefixes["global"].is_dir())
        self.assertTrue((self.state / "update.done").exists())
        self.assertFalse((self.home / ".config").exists())
        self.assertEqual(calls, ["systemctl start user@%d.service" % os.getuid(),
                                 "systemctl --user daemon-reload",
                                 "systemctl --user --no-block enable --now cindy-cloud-desktop.service"])

    def test_activation_writes_os_locale_and_session_defaults_for_all_supported_languages(self):
        expected = {
            "en-US": ("en_US.UTF-8", "en_US:en"),
            "zh-CN": ("zh_CN.UTF-8", "zh_CN:zh"),
            "zh-TW": ("zh_TW.UTF-8", "zh_TW:zh"),
            "ja-JP": ("ja_JP.UTF-8", "ja_JP:ja"),
            "ko-KR": ("ko_KR.UTF-8", "ko_KR:ko"),
            "de-DE": ("de_DE.UTF-8", "de_DE:de"),
            "fr-FR": ("fr_FR.UTF-8", "fr_FR:fr"),
            "es-ES": ("es_ES.UTF-8", "es_ES:es"),
            "pt-BR": ("pt_BR.UTF-8", "pt_BR:pt"),
            "pt-PT": ("pt_PT.UTF-8", "pt_PT:pt"),
        }
        defaults_path = self.defaults_dir / "defaults"
        for tag, (lang, language) in expected.items():
            with self.subTest(language=tag):
                if defaults_path.exists():
                    defaults_path.unlink()
                if self.locale_file.exists():
                    self.locale_file.unlink()
                self.activate_desktop(tag, "1920x1080", "UTC")
                self.assertEqual(
                    defaults_path.read_text(),
                    f"LANG={lang}\nLANGUAGE={language}\nCINDY_DISPLAY=1920x1080\nTZ=UTC\n",
                )
                self.assertEqual(
                    self.locale_file.read_text(),
                    f"LANG={lang}\nLANGUAGE={language}\n",
                )
                # Retrying activation with the same arguments preserves user edits to /etc/default/locale.
                self.locale_file.write_text("LANG=en_US.UTF-8\n")
                self.activate_desktop(tag, "1920x1080", "UTC")
                self.assertEqual(self.locale_file.read_text(), "LANG=en_US.UTF-8\n")
                # Conflicting activation arguments fail closed.
                conflict, _ = self.activate_desktop(tag, "1600x1000", "UTC", check=False)
                self.assertEqual(conflict.returncode, 1)

        invalid, _ = self.activate_desktop("xx-YY", "1920x1080", "UTC", check=False)
        self.assertEqual(invalid.returncode, 2)

        # Verify every supported locale is explicitly passed to locale-gen (not merely present in activate).
        joined_installer = self.installer.replace("\\\n", " ")
        locale_gen_lines = [
            line.strip() for line in joined_installer.splitlines() if line.strip().startswith("locale-gen ")
        ]
        self.assertEqual(len(locale_gen_lines), 1)
        locale_gen_args = set(locale_gen_lines[0].split()[1:])
        for lang, _ in expected.values():
            self.assertIn(lang, locale_gen_args)
        apt_install_lines = [
            line.strip() for line in joined_installer.splitlines() if line.strip().startswith("apt-get install ")
        ]
        apt_packages = {token for line in apt_install_lines for token in line.split()}
        for pkg in (
            "language-pack-en",
            "language-pack-gnome-en",
            "language-pack-zh-hans",
            "language-pack-gnome-zh-hans",
            "language-pack-zh-hant",
            "language-pack-gnome-zh-hant",
            "language-pack-ja",
            "language-pack-gnome-ja",
            "language-pack-ko",
            "language-pack-gnome-ko",
            "language-pack-de",
            "language-pack-gnome-de",
            "language-pack-fr",
            "language-pack-gnome-fr",
            "language-pack-es",
            "language-pack-gnome-es",
            "language-pack-pt",
            "language-pack-gnome-pt",
        ):
            self.assertIn(pkg, apt_packages)
        self.assertIn("GTK_A11Y LANG LANGUAGE TZ", self.installer)


if __name__ == "__main__":
    unittest.main()
