import gzip
import base64
import os
import re
import signal
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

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
        check = script[script.index("stays_up() {"):script.index("stays_up 72 ||")]
        for pids, passed in (("5", True), ("$RANDOM$RANDOM", False), ("", False)):
            stub = f"cindy_main() {{ echo {pids}; }}\npgrep() {{ :; }}\nsleep() {{ :; }}\n"
            run = subprocess.run(["bash", "-c", stub + check + "stays_up 72"])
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

    def test_cindy_must_come_back_and_stay_after_it_stopped(self):
        script = boot_test.boot_test_script("desktop", "cn")
        check = script[script.index("stays_up() {"):script.index("stays_up 72 ||")]
        start = script.index("if [[ -f /home/ubuntu/.local/opt/cindy-$region/current/resources/linux/cloud-keepalive.sh ]]")
        block = script[start:script.index("\nfi\n", start) + 4]
        with tempfile.TemporaryDirectory() as work:
            shipped, checks = Path(work, "cloud-keepalive.sh"), Path(work, "checks")
            block = block.replace(
                "/home/ubuntu/.local/opt/cindy-$region/current/resources/linux/cloud-keepalive.sh", str(shipped)
            )
            # `after` is the main process found by check number $n after the test stopped process 5.
            for name, ships, after, passed in (
                ("release without a keepalive", False, "echo", True),
                ("comes back", True, "(( n < 20 )) || echo 8", True),
                ("comes back at the last moment", True, "(( n < 60 )) || echo 8", True),
                ("never stopped", True, "echo 5", False),
                ("never comes back", True, "echo", False),
                ("comes back and disappears", True, "(( n > 10 )) || echo 8", False),
                ("keeps crashing", True, "echo $((n / 5 + 10))", False),
                ("crashes once, then stays", True, "if (( n < 5 )); then echo 8; elif (( n > 9 )); then echo 9; fi", True),
            ):
                with self.subTest(name):
                    shipped.unlink(missing_ok=True)
                    checks.write_text("")
                    if ships:
                        shipped.touch()
                    stub = (
                        f"main=5\ncindy_main() {{ local n; echo >>'{checks}'; n=$(wc -l <'{checks}'); {after}; }}\n"
                        "kill() { echo \"kill $*\"; }\npgrep() { :; }\nsleep() { :; }\nfail() { exit 1; }\n"
                    )
                    run = subprocess.run(["bash", "-c", stub + check + block + "exit 0"], text=True, capture_output=True)
                    self.assertEqual(run.returncode == 0, passed)
                    self.assertEqual(run.stdout, "kill -KILL 5\n" if ships else "")
            shipped.touch()
            stub = (
                "main=5\ncindy_main() { echo 8; }\nkill() { return 1; }\npgrep() { :; }\nsleep() { :; }\n"
                "fail() { echo \"$*\"; exit 1; }\n"
            )
            run = subprocess.run(["bash", "-c", stub + check + block + "exit 0"], text=True, capture_output=True)
            self.assertEqual((run.returncode, run.stdout), (1, "Cindy stopped by itself before the test could stop it\n"))

    def test_host_release_is_read_from_the_image_runner(self):
        line = next(l for l in boot_test.boot_test_script("host", "global").splitlines() if l.startswith("release=$(sed"))
        digest = "c" * 64
        runner = f"case $region in\n  cn) release=/opt/cindy-cloud-host/{'a' * 64} ;;\n  global) release=/opt/cindy-cloud-host/{digest} ;;\n"
        command = line.replace(" /usr/local/lib/cindy-cloud-host/run)", ")")
        found = subprocess.run(
            ["bash", "-c", f'region=global\n{command}\nprintf %s "$release"'], input=runner, text=True, capture_output=True
        )
        self.assertEqual(found.stdout, f"/opt/cindy-cloud-host/{digest}")

    def test_chromium_gets_more_tries_on_a_cold_disk_but_must_run(self):
        script = boot_test.boot_test_script("host", "cn")
        loop = script[script.index("chromium=\n"):script.index("loginctl enable-linger")]
        for works_on_try, passed in ((1, True), (4, True), (99, False)):
            with tempfile.TemporaryDirectory() as tmp:
                stub = (
                    f"release=/x/{'a' * 64}\nfail() {{ echo \"$*\"; exit 1; }}\n"
                    f"runuser() {{ echo try >>{tmp}/tries; echo 'browser said no'; "
                    f"(( $(wc -l <{tmp}/tries) >= {works_on_try} )); }}\n"
                )
                run = subprocess.run(
                    ["bash", "-c", stub + loop.replace("/run/", f"{tmp}/")], text=True, capture_output=True
                )
                tries = len(Path(tmp, "tries").read_text().splitlines())
            self.assertEqual(run.returncode == 0, passed, run.stderr)
            self.assertEqual(tries, works_on_try if passed else 10)
            self.assertEqual(run.stdout, "" if passed else "browser said no\nChromium does not run\n")

    def test_user_data_powers_off_only_after_the_test_passed(self):
        script = boot_test.user_data_script("desktop", "global")
        self.assertLess(len(script), 16000)
        packed = re.search(r"printf %s '([^']+)'", script).group(1)
        self.assertEqual(
            gzip.decompress(base64.b64decode(packed)).decode(), boot_test.boot_test_script("desktop", "global")
        )
        # A test that hangs is over too: `timeout` ends it.
        limit = f"timeout {boot_test.TEST_TIMEOUTS['desktop']} bash"
        self.assertIn(limit, script)
        for body, powered_off in (("echo fine", True), ("echo 'Cindy \x1b[31mis down'; exit 1", False)):
            with tempfile.TemporaryDirectory() as tmp, socket.socket() as free:
                free.bind(("127.0.0.1", 0))
                port = free.getsockname()[1]
                free.close()
                stand_in = base64.b64encode(gzip.compress(body.encode())).decode()
                machine = subprocess.Popen(
                    ["sh"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                    start_new_session=True,
                )
                try:
                    machine.stdin.write(
                        "systemctl() { echo \"$*\"; }\n"
                        + script.replace(packed, stand_in)
                        .replace(limit, "bash")
                        .replace("/run/", f"{tmp}/")
                        .replace(f'("", {boot_test.REPORT_PORT})', f'("127.0.0.1", {port})')
                    )
                    machine.stdin.close()
                    if powered_off:
                        self.assertEqual(machine.stdout.read(), "poweroff\n")
                        self.assertEqual(machine.wait(timeout=10), 0)
                        continue
                    lines = iter(machine.stdout.readline, "stop ssh.socket ssh.service\n")
                    self.assertNotIn("poweroff\n", list(lines))
                    here = lambda _, timeout: socket.create_connection(("127.0.0.1", port), timeout)  # noqa: E731
                    for _ in range(100):
                        report = boot_test.fetch_report("203.0.113.10", connect=here)
                        if report is not None:
                            break
                        time.sleep(0.1)
                    self.assertEqual(report, "Cindy [31mis down\ncindy-boot-test: did not pass (desktop/global)")
                finally:
                    # The shell and the reporter it started, which would keep its port open.
                    if machine.poll() is None:
                        os.killpg(machine.pid, signal.SIGKILL)
                    machine.wait()
                    machine.stdout.close()

    def test_a_machine_still_running_its_test_has_no_report(self):
        def answering(reply):
            server = socket.create_server(("127.0.0.1", 0))
            self.addCleanup(server.close)

            def serve():
                client, _ = server.accept()
                client.sendall(reply)
                client.close()

            threading.Thread(target=serve, daemon=True).start()
            return lambda _, timeout: socket.create_connection(server.getsockname(), timeout)

        for reply in (b"SSH-2.0-OpenSSH_9.6p1 Ubuntu-3ubuntu13\r\n", b"cindy-boot", b""):
            self.assertIsNone(boot_test.fetch_report("203.0.113.10", connect=answering(reply)))
        header = boot_test.REPORT_HEADER
        self.assertEqual(boot_test.fetch_report("203.0.113.10", connect=answering(header + b"why\n")), "why")
        flood = boot_test.fetch_report("203.0.113.10", connect=answering(header + b"x" * 50000))
        self.assertLess(len(flood), boot_test.REPORT_BYTES + 4096)

        def refused(_, timeout):
            raise ConnectionRefusedError

        self.assertIsNone(boot_test.fetch_report("203.0.113.10", connect=refused))

    def test_mark_fits_the_description_and_is_only_the_first_word(self):
        marked = boot_test.tested_description("cindy-desktop cn=0.1.180 gl=0.1.181 fp=016b0748 ref=49b65917ce")
        self.assertEqual(marked, "tested cindy-desktop cn=0.1.180 gl=0.1.181 fp=016b0748")
        self.assertEqual(boot_test.tested_description(marked), marked)
        self.assertTrue(boot_test.is_tested_description(marked))
        for other in (None, "", "cindy-host tested", "untested cindy-host", "testedcindy"):
            self.assertFalse(boot_test.is_tested_description(other))


if __name__ == "__main__":
    unittest.main()
