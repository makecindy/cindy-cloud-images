import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest

REGION_SOURCE = (Path(__file__).parent.parent / "common/region.sh").read_text()


class DesktopFirstBootUpdateTest(unittest.TestCase):
    """Runs the generated first-boot update script against stubbed package and network tools."""

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name).resolve()
        self.state = self.work / "state"
        self.home = self.work / "home"
        self.region_file = self.work / "etc/cindy-cloud/region"
        self.region_file.parent.mkdir(parents=True)
        self.reader = self.work / "region"
        self.reader.write_text(
            REGION_SOURCE.replace("file=/etc/cindy-cloud/region", f"file='{self.region_file}'").replace(
                "-user 0 -group 0", f"-user {os.getuid()} -group {os.getgid()}"
            )
        )
        self.calls = self.work / "calls"
        self.cdn = self.work / "cdn"
        self.deb = self.work / "new.deb"
        self.deb.write_bytes(b"cindy 0.1.147 package bytes")
        installer = Path(__file__).with_name("install-desktop.sh").read_text()
        _, start, rest = installer.partition("<<'UPDATE'\n")
        update, end, _ = rest.partition("\nUPDATE\n")
        self.assertTrue(start and end, "The installer must emit the first-boot update script")
        stubs = """
dpkg() {
    case $1 in
        --print-architecture) echo amd64 ;;
        --compare-versions) [[ $(printf '%s\\n%s\\n' "$2" "$4" | sort -V | tail -1) == "$2" && "$2" != "$4" ]] ;;
    esac
}
dpkg-deb() {
    case $3 in
        Package) echo "$TEST_DEB_PACKAGE" ;;
        Architecture) echo amd64 ;;
        Version) echo "$TEST_DEB_VERSION" ;;
        Depends) echo "${TEST_DEB_DEPENDS:-}" ;;
    esac
}
date() {
    local tick=0 times=($TEST_TIMES)
    [[ -f $TEST_CLOCK ]] && tick=$(<"$TEST_CLOCK")
    echo $(( tick + 1 )) > "$TEST_CLOCK"
    echo "${times[tick]:-${times[${#times[@]}-1]}}"
}
curl() {
    local out= url=
    while [[ $# -gt 0 ]]; do
        case $1 in
            -o) out=$2; shift 2 ;;
            --max-time) printf '%s\n' "$2" >> "$TEST_LIMITS"; shift 2 ;;
            --retry|--connect-timeout|--speed-limit|--speed-time|--proto|--proto-redir) shift 2 ;;
            -*) shift ;;
            *) url=$1; shift ;;
        esac
    done
    printf 'curl %s\\n' "$url" >> "$TEST_CALLS"
    local name=${url##*/}
    [[ -f "$TEST_CDN/$name" ]] || return 22
    cp "$TEST_CDN/$name" "$out"
}
runuser() {
    [[ $1 == -u && $2 == ubuntu && $3 == -- ]] || return 1
    printf 'runuser %s\\n' "${*:4}" >> "$TEST_CALLS"
    [[ $TEST_INSTALL_OK == yes ]]
}
apt-get() {
    printf 'apt-get %s\\n' "$*" >> "$TEST_CALLS"
    if [[ $1 == -s ]]; then
        [[ ${TEST_APT_MISSING:-no} == no ]] || echo 'Inst libnss3 (2:3.98-1build1 Ubuntu:24.04/noble [amd64])'
        return
    fi
    [[ ${TEST_APT_OK:-yes} == yes ]]
}
"""
        replacements = {
            "state=/var/lib/cindy-cloud-desktop": 'state="$TEST_STATE"',
            "home=~ubuntu": 'home="$TEST_HOME"',
            "/usr/local/lib/cindy-cloud/region": f"bash '{self.reader}'",
        }
        for old, new in replacements.items():
            self.assertIn(old, update)
            update = update.replace(old, new)
        self.script = stubs + update

    def install(self, region, version="0.1.146"):
        """A release as Cindy's install-user.sh leaves it."""
        prefix = self.home / ".local/opt" / ("cindy-" + region)
        release = prefix / "releases" / (version + "-" + "a" * 64)
        (release / "resources").mkdir(parents=True)
        (prefix / ".cindy-user-install").write_text(f"cindy-user-install-v1:{region}\n")
        (prefix / "current").symlink_to(release.relative_to(prefix))
        (release / "resources/linux-build-info").write_text(
            f"cindy-linux-v1\n{version}\nx64\n{region}\nCindy\n"
        )
        return prefix

    def provision(self, content):
        self.region_file.unlink(missing_ok=True)
        if content is not None:
            self.region_file.write_text(content)
            self.region_file.chmod(0o444)

    def publish(self, version="0.1.147", digest=None, file="app/linux-x64/cindy-0.1.147-amd64.deb"):
        self.cdn.mkdir(exist_ok=True)
        manifest = {
            "app": {
                "version": version,
                "installer": {
                    "file": file,
                    "sha256": digest or hashlib.sha256(self.deb.read_bytes()).hexdigest(),
                    "size": self.deb.stat().st_size,
                },
            }
        }
        (self.cdn / "manifest-linux-x64.json").write_text(json.dumps(manifest))
        (self.cdn / file.rsplit("/", 1)[-1]).write_bytes(self.deb.read_bytes())

    def run_update(self, region="cn", installed="0.1.146", damage=None, **overrides):
        """region is the provisioned region file's content; None leaves the file absent (cn).

        damage(prefixes) may break the baked installations before the update runs.
        """
        if self.home.exists():
            shutil.rmtree(self.home)
        prefixes = {baked: self.install(baked, installed) for baked in ("cn", "global")}
        if damage:
            damage(prefixes)
        self.provision(None if region is None else region + "\n")
        env = dict(
            os.environ,
            TEST_STATE=str(self.state),
            TEST_HOME=str(self.home),
            TEST_CALLS=str(self.calls),
            TEST_CDN=str(self.cdn),
            TEST_DEB_PACKAGE="cindy",
            TEST_DEB_VERSION="0.1.147",
            TEST_INSTALL_OK="yes",
            TEST_TIMES="1000",
            TEST_CLOCK=str(self.work / "clock"),
            TEST_LIMITS=str(self.work / "limits"),
        )
        env.update(overrides)
        result = subprocess.run(["bash", "-c", self.script], env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.state / "update.done").exists(), "The desktop waits for this marker")
        calls = self.calls.read_text().splitlines() if self.calls.exists() else []
        self.calls.unlink(missing_ok=True)
        limits = Path(env["TEST_LIMITS"])
        self.limits = limits.read_text().split() if limits.exists() else []
        limits.unlink(missing_ok=True)
        Path(env["TEST_CLOCK"]).unlink(missing_ok=True)
        (self.state / "update.done").unlink()
        return calls, result.stdout

    def installs(self, calls):
        return [call for call in calls if call.startswith(("runuser ", "apt-get ")) and not call.startswith("apt-get -s ")]

    def test_installs_a_newer_release_of_the_provisioned_region_only(self):
        self.publish()
        digest = hashlib.sha256(self.deb.read_bytes()).hexdigest()
        for region_file, region, cdn in (
            (None, "cn", "https://hotfix.cindy.com.cn/cindy"),
            ("cn", "cn", "https://hotfix.cindy.com.cn/cindy"),
            ("global", "global", "https://hotfix.cindy.app/cindy"),
        ):
            with self.subTest(region_file=region_file):
                calls, output = self.run_update(region=region_file)
                self.assertEqual(calls[0], f"curl {cdn}/manifest-linux-x64.json")
                self.assertEqual(calls[1], f"curl {cdn}/app/linux-x64/cindy-0.1.147-amd64.deb")
                (install,) = self.installs(calls)
                prefix = self.home / ".local/opt" / ("cindy-" + region)
                command, package = install.split(" --install ")
                self.assertEqual(
                    command,
                    f"runuser env -i HOME={self.home} USER=ubuntu LOGNAME=ubuntu "
                    "PATH=/usr/sbin:/usr/bin:/sbin:/bin "
                    f"bash {prefix}/current/resources/linux/install-user.sh",
                )
                self.assertTrue(package.endswith(f"/cindy.deb {digest} {prefix}"), package)
                self.assertIn("Installed Cindy 0.1.147, replacing 0.1.146", output)
                self.assertEqual(self.limits, ["60", "600"], "The download may use the whole install window")

    def test_keeps_a_current_release_without_downloading(self):
        self.publish(version="0.1.146")
        for region in ("cn", "global"):
            with self.subTest(region=region):
                calls, output = self.run_update(region=region, installed="0.1.146")
                self.assertEqual(len(calls), 1, "Only the manifest is fetched")
                self.assertIn("Cindy 0.1.146 is current", output)
                calls, _ = self.run_update(region=region, installed="0.1.150")
                self.assertEqual(self.installs(calls), [])

    def test_keeps_the_baked_release_when_anything_does_not_match(self):
        self.publish()
        cases = {
            "digest": ({}, {"digest": "0" * 64}),
            "package": ({"TEST_DEB_PACKAGE": "cindydev"}, {}),
            "version": ({"TEST_DEB_VERSION": "0.1.145"}, {}),
            "foreign file": ({}, {"file": "app/linux-arm64/cindy-0.1.147-arm64.deb"}),
            "install": ({"TEST_INSTALL_OK": "no"}, {}),
        }
        for name, (env, manifest) in cases.items():
            with self.subTest(name):
                self.publish(**manifest)
                calls, _ = self.run_update(**env)
                if name == "install":
                    self.assertEqual(len(self.installs(calls)), 1)
                else:
                    self.assertEqual(self.installs(calls), [])

    def test_never_starts_replacing_the_package_late(self):
        self.publish()
        calls, output = self.run_update(TEST_TIMES="1000 1560")
        self.assertEqual(len(calls), 1, "Only the manifest is fetched")
        self.assertIn("No time left to download", output)
        calls, output = self.run_update(TEST_TIMES="1000 1000 1601")
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.installs(calls), [])
        self.assertIn("Too late to install", output)
        calls, _ = self.run_update(TEST_TIMES="1000 1300")
        self.assertEqual(self.limits, ["60", "300"], "A late download only gets the rest of the window")
        self.assertEqual(len(self.installs(calls)), 1)

    def test_installs_the_libraries_a_newer_release_needs_first(self):
        self.publish()
        depends = "libgtk-3-0t64, libnss3 (>= 3.26)"
        satisfy = f"apt-get -o DPkg::Lock::Timeout=120 satisfy -y --no-install-recommends {depends}"
        # Already satisfied: only simulated, so a busy package lock never matters.
        calls, output = self.run_update(TEST_DEB_DEPENDS=depends)
        self.assertIn(f"apt-get -s satisfy --no-install-recommends {depends}", calls)
        (install,) = self.installs(calls)
        self.assertTrue(install.startswith("runuser "))
        calls, output = self.run_update(TEST_DEB_DEPENDS=depends, TEST_APT_MISSING="yes")
        self.assertEqual(self.installs(calls)[0], satisfy)
        self.assertTrue(self.installs(calls)[1].startswith("runuser "))
        self.assertIn("Installed Cindy 0.1.147", output)
        calls, output = self.run_update(TEST_DEB_DEPENDS=depends, TEST_APT_MISSING="yes", TEST_APT_OK="no")
        self.assertEqual(self.installs(calls), [satisfy])
        self.assertIn("The libraries this release needs are unavailable; keeping the baked release", output)

    def test_a_failed_install_keeps_the_baked_release(self):
        self.publish()
        calls, output = self.run_update(TEST_INSTALL_OK="no")
        self.assertEqual(len(self.installs(calls)), 1)
        self.assertIn("Install failed; keeping Cindy 0.1.146", output)

    def test_skips_without_a_manifest_installation_or_valid_region(self):
        calls, output = self.run_update()
        self.assertEqual(self.installs(calls), [])
        self.assertIn("Release manifest unavailable", output)
        self.publish()
        for region in ("unknown", "CN", "global\n"):
            with self.subTest(region=region):
                calls, output = self.run_update(region=region)
                self.assertEqual(calls, [], "Neither region's CDN is contacted")
                self.assertIn("Invalid provisioned region", output)
        for name, damage in {
            "missing": lambda prefixes: shutil.rmtree(prefixes["global"]),
            "marker": lambda prefixes: (prefixes["global"] / ".cindy-user-install").write_text(
                "cindy-user-install-v1:cn\n"
            ),
            "build": lambda prefixes: (prefixes["global"] / "current/resources/linux-build-info").write_text(
                "cindy-linux-v1\n0.1.146\nx64\ncn\nCindy\n"
            ),
        }.items():
            with self.subTest(installation=name):
                calls, output = self.run_update(region="global", damage=damage)
                self.assertEqual(calls, [], "The other region's installation is never updated instead")
                self.assertIn("not installed" if name != "build" else "another region", output)


class DesktopInstallStartupTest(unittest.TestCase):
    def test_direct_install_activates_which_queues_the_update(self):
        installer = Path(__file__).with_name("install-desktop.sh").read_text()
        branch = 'if [[ $prepare_only = false ]]; then'
        _, marker, code = installer.rpartition(branch)
        self.assertTrue(marker, "The installer must have a direct-install branch")
        script = """
set -euo pipefail
systemctl() { echo "$*"; }
activate() { echo activate; }
""" + branch + code.replace("/usr/local/lib/cindy-cloud-desktop/activate", "activate")
        # Activation starts the update after selecting the region (see test_desktop_activation).
        for prepare_only, expected in (
            ("false", ["activate"]),
            ("true", []),
        ):
            with self.subTest(prepare_only=prepare_only):
                result = subprocess.run(
                    ["bash", "-c", script],
                    env=dict(os.environ, prepare_only=prepare_only),
                    check=True, capture_output=True, text=True,
                )
                self.assertEqual(result.stdout.splitlines(), expected)


if __name__ == "__main__":
    unittest.main()
