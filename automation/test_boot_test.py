import gzip
import base64
import re
import subprocess
import unittest

from automation import boot_test, releases


class BootTestScriptTest(unittest.TestCase):
    def test_scripts_are_valid_bash_and_name_their_region(self):
        for runtime in releases.RUNTIMES:
            for region in releases.REGIONS:
                script = boot_test.boot_test_script(runtime, region)
                checked = subprocess.run(["bash", "-n"], input=script, text=True, capture_output=True)
                self.assertEqual(checked.returncode, 0, checked.stderr)
                self.assertIn(f"region={region}\n", script)
                self.assertTrue(script.rstrip().endswith(f"passed ({runtime}/{region})'"))
        self.assertIn("cindy-cloud-desktop/activate", boot_test.boot_test_script("desktop", "cn"))
        self.assertIn("check-chromium", boot_test.boot_test_script("host", "cn"))
        with self.assertRaises(ValueError):
            boot_test.boot_test_script("host", "eu")

    def test_a_restarting_or_silent_program_does_not_pass(self):
        # Cindy counts only while one main process stays; the Host must answer for its own region.
        script = boot_test.boot_test_script("desktop", "cn")
        loop = script[script.index("main= up=0"):script.index("(( up == 12 )) || fail")]
        for pids, passed in (("5", True), ("$RANDOM$RANDOM", False), ("", False)):
            stub = f"cindy_main() {{ echo {pids}; }}\npgrep() {{ :; }}\nsleep() {{ :; }}\n"
            run = subprocess.run(["bash", "-c", stub + loop + "(( up == 12 ))"])
            self.assertEqual(run.returncode == 0, passed)

        script = boot_test.boot_test_script("host", "global")
        loop = script[script.index("serving=\n"):script.index("[[ -n $serving ]] ||")]
        for status, passed in (
            ('{"running":true,"region":"global"}', True),
            ('{"running":true,"region":"cn"}', False),
            ('{"running":false}', False),
            ("", False),
        ):
            stub = f"region=global\nhost() {{ echo '{status}'; }}\nsleep() {{ :; }}\n"
            run = subprocess.run(["bash", "-c", stub + loop + "[[ -n $serving ]]"])
            self.assertEqual(run.returncode == 0, passed, status)

    def test_host_release_is_read_from_the_image_runner(self):
        line = next(l for l in boot_test.boot_test_script("host", "global").splitlines() if l.startswith("release=$(sed"))
        digest = "c" * 64
        runner = f"case $region in\n  cn) release=/opt/cindy-cloud-host/{'a' * 64} ;;\n  global) release=/opt/cindy-cloud-host/{digest} ;;\n"
        command = line.replace(" /usr/local/lib/cindy-cloud-host/run)", ")")
        found = subprocess.run(
            ["bash", "-c", f'region=global\n{command}\nprintf %s "$release"'], input=runner, text=True, capture_output=True
        )
        self.assertEqual(found.stdout, f"/opt/cindy-cloud-host/{digest}")

    def test_user_data_powers_off_only_after_the_test_passed(self):
        script = boot_test.user_data_script("desktop", "global")
        self.assertLess(len(script), 16000)
        packed = re.search(r"printf %s '([^']+)'", script).group(1)
        self.assertEqual(
            gzip.decompress(base64.b64decode(packed)).decode(), boot_test.boot_test_script("desktop", "global")
        )
        for body, powered_off in (("exit 0", True), ("exit 1", False)):
            stand_in = base64.b64encode(gzip.compress(body.encode())).decode()
            run = subprocess.run(
                ["sh"],
                input=script.replace(packed, stand_in).replace("systemctl poweroff", "echo off"),
                text=True, capture_output=True,
            )
            self.assertEqual(run.stdout == "off\n", powered_off)

    def test_mark_fits_the_description_and_is_only_the_first_word(self):
        marked = boot_test.tested_description("cindy-desktop cn=0.1.180 gl=0.1.181 fp=016b0748 ref=49b65917ce")
        self.assertEqual(marked, "tested cindy-desktop cn=0.1.180 gl=0.1.181 fp=016b0748")
        self.assertEqual(boot_test.tested_description(marked), marked)
        self.assertTrue(boot_test.is_tested_description(marked))
        for other in (None, "", "cindy-host tested", "untested cindy-host", "testedcindy"):
            self.assertFalse(boot_test.is_tested_description(other))


if __name__ == "__main__":
    unittest.main()
