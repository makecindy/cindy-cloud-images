import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
from tempfile import TemporaryDirectory
import unittest

INSTALLER = Path(__file__).with_name("install-desktop.sh").read_text()
CDNS = {"cn": "https://hotfix.cindy.com.cn/cindy", "global": "https://hotfix.cindy.app/cindy"}


def fake_install_user(calls, marker_region=None):
    """Stands in for the release's install-user.sh: records its call and lays out a user install."""
    return f"""set -eu
printf 'install-user %s HOME=%s\\n' "$*" "$HOME" >> '{calls}'
prefix=$4
region=$(sed -n 4p "$(dirname "$0")/../linux-build-info")
mkdir -p "$prefix/releases/0.1.146-$3/resources"
cp "$(dirname "$0")/../linux-build-info" "$prefix/releases/0.1.146-$3/resources/"
ln -sfn "releases/0.1.146-$3" "$prefix/current"
printf 'cindy-user-install-v1:%s\\n' "{marker_region or '$region'}" > "$prefix/.cindy-user-install"
"""


class DesktopImageTest(unittest.TestCase):
    """Runs the image build's Cindy installation for both regions against stubbed package tools."""

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name).resolve()
        self.build = self.work / "build"
        self.build.mkdir()
        self.home = self.work / "home"
        self.home.mkdir()
        self.calls = self.work / "calls"
        self.cdn = self.work / "cdn"
        start = INSTALLER.index("  as_ubuntu=(")
        end = INSTALLER.index("\n  done\n", start) + len("\n  done\n")
        self.script = """
set -euo pipefail
work=$TEST_BUILD
home=$TEST_HOME
arch=x64
prepare_only=true
declare -A expected=([cn]=$CN_SHA [global]=$GLOBAL_SHA) local_deb=()
if [[ -n ${CN_DEB:-} ]]; then local_deb=([cn]=$CN_DEB [global]=$GLOBAL_DEB); fi
runuser() {
    [[ $1 == -u && $2 == ubuntu && $3 == -- ]] || return 1
    shift 3
    "$@"
}
dpkg-deb() {
    case $1 in
        --fsys-tarfile) cat "$2" ;;
        --field) local region=${2##*/cindy-}; region=${region%.deb}
            case $3 in
                Package) local name="TEST_PACKAGE_$region"; echo "${!name:-cindy}" ;;
                Depends) echo 'libgtk-3-0 | libgtk-3-0t64, libnss3' ;;
            esac ;;
    esac
}
apt-get() { printf 'apt-get %s\\n' "$*" >> "$TEST_CALLS"; }
sha256sum() {  # GNU's --check --status, also where the system's sha256sum differs
    [[ $1 == --check && $2 == --status ]] || return 2
    local hash file
    read -r hash file
    [[ $(python3 -c 'import hashlib, sys; print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())' "$file") == "$hash" ]]
}
curl() {
    local out= url=
    while [[ $# -gt 0 ]]; do
        case $1 in
            -o) out=$2; shift 2 ;;
            --retry) shift 2 ;;
            -*) shift ;;
            *) url=$1; shift ;;
        esac
    done
    printf 'curl %s\\n' "$url" >> "$TEST_CALLS"
    case $url in
        https://hotfix.cindy.com.cn/cindy/*) cp "$TEST_CDN/cn/${url##*/}" "$out" ;;
        https://hotfix.cindy.app/cindy/*) cp "$TEST_CDN/global/${url##*/}" "$out" ;;
        *) return 22 ;;
    esac
}
""" + INSTALLER[start:end]

    def package(self, region, build_region=None, marker_region=None):
        """A stand-in .deb whose payload holds the build identity and the user installer."""
        payload = io.BytesIO()
        with tarfile.open(fileobj=payload, mode="w") as archive:
            for name, text in (
                ("linux-build-info", f"cindy-linux-v1\n0.1.146\nx64\n{build_region or region}\nCindy\n"),
                ("linux/install-user.sh", fake_install_user(self.calls, marker_region)),
            ):
                data = text.encode()
                info = tarfile.TarInfo("./usr/lib/cindy/resources/" + name)
                info.size = len(data)
                info.mode = 0o644
                archive.addfile(info, io.BytesIO(data))
        deb = self.work / f"{region}-input.deb"
        deb.write_bytes(payload.getvalue())
        return deb, hashlib.sha256(deb.read_bytes()).hexdigest()

    def prepare(self, debs, digests=None, local=True, **env):
        digests = digests or {region: debs[region][1] for region in debs}
        variables = dict(
            os.environ,
            TEST_BUILD=str(self.build),
            TEST_HOME=str(self.home),
            TEST_CALLS=str(self.calls),
            TEST_CDN=str(self.cdn),
            CN_SHA=digests["cn"],
            GLOBAL_SHA=digests["global"],
            **env,
        )
        if local:
            variables.update(CN_DEB=str(debs["cn"][0]), GLOBAL_DEB=str(debs["global"][0]))
        result = subprocess.run(["bash", "-c", self.script], env=variables, capture_output=True, text=True)
        calls = self.calls.read_text().splitlines() if self.calls.exists() else []
        return result, calls

    def test_installs_both_regions_as_the_desktop_user(self):
        debs = {region: self.package(region) for region in ("cn", "global")}
        result, calls = self.prepare(debs)
        self.assertEqual(result.returncode, 0, result.stderr)
        installs = [call for call in calls if call.startswith("install-user ")]
        self.assertEqual(
            installs,
            [
                f"install-user --install {self.build}/cindy-{region}.deb {debs[region][1]} "
                f"{self.home}/.local/opt/cindy-{region} HOME={self.home}"
                for region in ("cn", "global")
            ],
        )
        for region in ("cn", "global"):
            prefix = self.home / ".local/opt" / ("cindy-" + region)
            self.assertEqual((prefix / ".cindy-user-install").read_text(), f"cindy-user-install-v1:{region}\n")
        self.assertIn(
            "apt-get satisfy -y --no-install-recommends libgtk-3-0 | libgtk-3-0t64, libnss3", calls
        )
        self.assertFalse(any(call.startswith("apt-get install") for call in calls), "No system Cindy package")
        self.assertEqual(
            (self.build / "installer.sha256").read_text(),
            f"cn {debs['cn'][1]}\nglobal {debs['global'][1]}\n",
        )

    def test_each_package_must_match_its_digest_and_region(self):
        cn, global_ = self.package("cn"), self.package("global")
        cases = {
            "digest": ({"cn": cn, "global": global_}, {"cn": global_[1], "global": global_[1]}, {}, ""),
            "swapped": ({"cn": global_, "global": cn}, None, {}, "The cn package is not a cn release"),
            "development build": (
                {"cn": cn, "global": global_}, None, {"TEST_PACKAGE_cn": "cindydev"}, "Unexpected cn Cindy package"
            ),
        }
        for name, (debs, digests, env, message) in cases.items():
            with self.subTest(name):
                self.calls.unlink(missing_ok=True)
                result, calls = self.prepare(debs, digests, **env)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
                self.assertEqual([c for c in calls if c.startswith(("install-user ", "apt-get "))], [])
                self.assertFalse((self.home / ".local").exists())

    def test_refuses_an_installation_marked_for_the_other_region(self):
        debs = {"cn": self.package("cn", marker_region="global"), "global": self.package("global")}
        result, _ = self.prepare(debs)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("The cn installation holds another region's release", result.stderr)

    def test_fetches_each_region_from_its_own_cdn(self):
        debs = {region: self.package(region) for region in ("cn", "global")}
        for region, (deb, digest) in debs.items():
            (self.cdn / region).mkdir(parents=True)
            (self.cdn / region / f"cindy-0.1.146-{region}.deb").write_bytes(deb.read_bytes())
            (self.cdn / region / "manifest-linux-x64.json").write_text(json.dumps({
                "app": {"installer": {"file": f"app/linux-x64/cindy-0.1.146-{region}.deb", "sha256": digest}}
            }))
        result, calls = self.prepare(debs, local=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([call for call in calls if call.startswith("curl ")], [
            f"curl {CDNS['cn']}/manifest-linux-x64.json",
            f"curl {CDNS['cn']}/app/linux-x64/cindy-0.1.146-cn.deb",
            f"curl {CDNS['global']}/manifest-linux-x64.json",
            f"curl {CDNS['global']}/app/linux-x64/cindy-0.1.146-global.deb",
        ])
        self.calls.unlink()
        for path in self.home.iterdir():
            subprocess.run(["rm", "-rf", str(path)], check=True)
        result, calls = self.prepare(debs, {"cn": debs["cn"][1], "global": "0" * 64}, local=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("The global release digest differs from the image build input", result.stderr)
        self.assertFalse((self.home / ".local/opt/cindy-global").exists())


class DesktopImageRecipeTest(unittest.TestCase):
    def test_release_images_have_no_system_cindy_or_pkexec_rule(self):
        release = INSTALLER[INSTALLER.index("\nelse\n  # Cindy's own per-user layout"):]
        release = release[:release.index("\nfi\n")]
        development = INSTALLER[INSTALLER.index("if $dev; then"):INSTALLER.index("\nelse\n  # Cindy's own per-user layout")]
        self.assertNotIn("polkit", release)
        self.assertNotIn("apt-get install", release)
        self.assertIn("49-cindy-cloud-desktop-update.rules", development)
        shared_packages = INSTALLER[INSTALLER.index("apt-get install -y --no-install-recommends \\"):INSTALLER.index("locale-gen")]
        self.assertNotIn("pkexec", shared_packages)
        for tool in ("libarchive-tools", "desktop-file-utils", "apparmor"):
            self.assertIn(tool, shared_packages)

    def test_ssh_accepts_only_the_owners_keys(self):
        drop_in = INSTALLER[INSTALLER.index("cat >/etc/ssh/sshd_config.d/00-cindy-cloud-owner.conf <<'SSH'\n"):]
        drop_in = drop_in[:drop_in.index("\nSSH\n")].splitlines()[1:]
        for line in (
            "AuthorizedKeysFile .ssh/cindy-owner-authorized-keys",
            "AuthorizedKeysCommand none",
            "TrustedUserCAKeys none",
        ):
            self.assertIn(line, drop_in)

    def test_the_image_reports_cpu_memory_and_disk_apart_from_cindy(self):
        prepare = INSTALLER[INSTALLER.index("if $prepare_only; then\n"):]
        prepare = prepare[:prepare.index("\nfi\n")]
        self.assertIn('python3 "$desktop_dir/../common/cloud_metrics.py" /', prepare)

    def test_the_user_installs_may_use_the_electron_sandbox(self):
        self.assertIn(
            "profile cindy-cloud-desktop $home/.local/opt/cindy-{cn,global}/releases/*/Cindy flags=(unconfined) {\n"
            "  userns,\n",
            INSTALLER,
        )

    def test_the_unused_region_is_removed_only_after_sign_in(self):
        release = INSTALLER[INSTALLER.index("\nelse\n  # Cindy's own per-user layout"):]
        release = release[:release.index("\nfi\n")]
        development = INSTALLER[INSTALLER.index("if $dev; then"):INSTALLER.index("\nelse\n  # Cindy's own per-user layout")]
        install = ('python3 "$desktop_dir/../common/unselected_release.py" / ubuntu '
                   '"$home/.local/opt/cindy-cn" "$home/.local/opt/cindy-global"\n')
        self.assertIn(install, release)
        self.assertNotIn("unselected_release", development, "A development image has one system package")
        activate = INSTALLER[INSTALLER.index("<<'ACTIVATE'\n"):INSTALLER.index("\nACTIVATE\n")]
        self.assertNotIn("rm -rf", activate, "Activation keeps both releases (common/remove-unselected.py)")

    def test_the_first_boot_update_waits_for_region_selection(self):
        unit = INSTALLER[INSTALLER.index("cindy-cloud-desktop-update.service <<'UNIT'"):]
        unit = unit[:unit.index("\nUNIT\n")]
        self.assertIn("ConditionPathExists=/var/lib/cindy-cloud-desktop/region.selected\n", unit)
        self.assertIn("ConditionPathExists=!/var/lib/cindy-cloud-desktop/update.done\n", unit)


if __name__ == "__main__":
    unittest.main()
