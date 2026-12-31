from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import base64
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import threading
from tempfile import TemporaryDirectory, mkdtemp
import unittest
from unittest.mock import patch

HOST = Path(__file__).resolve().parent


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, HOST / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


updater = load("update_host", "update-host.py")
builder = load("build_update_command", "build-update-command.py")

OLD = "b" * 64
GROUP = "user.slice/user-1000.slice/user@1000.service/app.slice/cindy-cloud-host.service"
OLD_UNIT = f"""[Unit]
Description=Cindy Cloud Host
ConditionUser=ubuntu
After=dbus.service
[Service]
WorkingDirectory=%h
Environment=DBUS_SESSION_BUS_ADDRESS=unix:path=%t/bus
ExecStartPre=/usr/local/lib/cindy-cloud-host/keyring
ExecStartPre=/opt/cindy-cloud-host/{OLD}/cindy-host login --cloud-guest
ExecStart=/opt/cindy-cloud-host/{OLD}/cindy-host serve
Restart=on-failure
RestartSec=5
UMask=0077
[Install]
WantedBy=default.target
"""


METRICS_CALLS = [["systemctl", "daemon-reload"], ["systemctl", "restart", "cindy-cloud-metrics.service"]]
METRICS_CURRENT_CALLS = [["systemctl", "start", "cindy-cloud-metrics.service"]]
METRICS_CONFIG = json.dumps({"endpoint": "https://auth.example.test/api/auth/cloud-computers",
                             "requestId": "0f8fad5b-d9cb-469f-a165-70867728950e", "identity": "aws-iid"})


class Clock:
    def __init__(self):
        self.now = 0.0

    def sleep(self, seconds):
        self.now += seconds

    def monotonic(self):
        return self.now


class FakeSystem:
    """The commands update-host.py runs, acting on a scratch root."""

    def __init__(self, root):
        self.root = root
        self.calls = []
        self.running = OLD
        self.pid = 100
        self.healthy = {OLD}
        self.on_start = {}
        self.chromium_status = 0
        self.extra_processes = []
        # What the running Host answers; None: it does not answer.
        self.report = {"runtime": "ready", "remote": "online", "busy": False}
        self.on_report = lambda: None
        self.missing_packages = set()
        self.apt_status = 0
        self.apt_plan_extra = []
        self.failing_stops = 0  # stops after the first that fail
        self.stops = 0
        self.interrupt_copy = False
        self.ssh_reload_status = 0
        self.online_while_stopping = False
        self.metrics_status = 0
        self.write_cgroup()

    def write_cgroup(self):
        procs = self.root / "sys/fs/cgroup" / GROUP / "cgroup.procs"
        procs.parent.mkdir(parents=True, exist_ok=True)
        pids = [str(self.pid), "200", *(str(300 + i) for i in range(len(self.extra_processes)))]
        procs.write_text("\n".join(pids) + "\n")
        for pid, name in [(self.pid, "node"), (200, "gnome-keyring-d"),
                          *((300 + i, n) for i, n in enumerate(self.extra_processes))]:
            comm = self.root / "proc" / str(pid) / "comm"
            comm.parent.mkdir(parents=True, exist_ok=True)
            comm.write_text(name + "\n")

    def __call__(self, argv, timeout):
        if argv[0] == "runuser":
            argv = argv[argv.index("HOME=/home/ubuntu") + 1:]
        self.calls.append(argv)
        ok = lambda out="": subprocess.CompletedProcess(argv, 0, out, "")  # noqa: E731
        service = "cindy-cloud-host.service"
        if argv[:2] == ["systemctl", "--user"]:
            action = argv[2:]
            if action == ["show", "-p", "MainPID", "-p", "ControlGroup", service]:
                return ok(f"MainPID={self.pid}\nControlGroup=/{GROUP}\n")
            if action == ["show", "-p", "MainPID", "--value", service]:
                return ok(f"{self.pid}\n")
            if action == ["stop", service]:
                self.stops += 1
                if self.stops > 1 and self.failing_stops:
                    self.failing_stops -= 1
                    return subprocess.CompletedProcess(argv, 1, "", "Job timed out")
                if self.online_while_stopping and self.running:
                    self.log_online()  # the old Host reconnected just before it stopped
                self.running = None
                return ok()
            if action == ["start", "--no-block", service]:
                unit = (self.root / "etc/systemd/user" / service).read_text()
                found = updater.SERVE.findall(unit)
                if found:
                    self.running = found[0]
                else:
                    region = "cn"
                    region_file = self.root / updater.REGION
                    if region_file.is_file() and not region_file.is_symlink():
                        region = region_file.read_text().strip()
                    line = next(
                        line for line in (self.root / updater.RUNNER).read_text().splitlines()
                        if line.strip().startswith(region + ") release=/opt/cindy-cloud-host/")
                    )
                    self.running = line.split("/opt/cindy-cloud-host/", 1)[1].split(" ", 1)[0]
                self.pid += 1
                self.write_cgroup()
                self.on_start.get(self.running, lambda: None)()
                if self.running in self.healthy:
                    self.log_online()
                return ok()
            if action == ["is-active", service]:
                return ok("active\n" if self.running else "inactive\n")
            if action == ["daemon-reload"]:
                return ok()
        if argv[:4] == ["python3", "-I", "-c", updater.HOST_REPORT]:
            assert argv[4] == str(self.root / updater.DATA / "cn"), argv[4]
            self.on_report()
            if self.report is None:
                return subprocess.CompletedProcess(argv, 1, "", "Connection refused")
            return ok(json.dumps(self.report) + "\n")
        if argv[0].startswith("/opt/cindy-cloud-host/") and argv[1:] == ["status", "--json"]:
            ready = self.running is not None and argv[0].split("/")[3] == self.running
            return ok(json.dumps({"running": ready, "runtime": {"state": "ready"}}) + "\n")
        if argv[0] == "/usr/local/lib/cindy-cloud-host/check-chromium":
            lacking = self.missing_packages & {"libasound2t64", "libgbm1"}
            return subprocess.CompletedProcess(argv, 1 if lacking else self.chromium_status, "", "sandbox failed")
        if argv[0] == "dpkg-query":
            if argv[-1] in self.missing_packages:
                return subprocess.CompletedProcess(argv, 1, "", "no packages found")
            return ok("install ok installed")
        if argv[:3] == ["env", "DEBIAN_FRONTEND=noninteractive", "apt-get"]:
            if "install" in argv:
                names = argv[argv.index("--no-install-recommends") + 1:]
                if "-s" in argv:
                    plan = [f"Inst {name} (1.0 Ubuntu:24.04/noble [amd64])" for name in names]
                    return ok("\n".join([*self.apt_plan_extra, *plan]) + "\n")
                if self.apt_status:
                    return subprocess.CompletedProcess(argv, self.apt_status, "", "E: Unable to fetch")
                self.missing_packages -= set(names)
            return ok()
        if argv[:2] == ["cp", "-a"]:
            if self.interrupt_copy:
                raise KeyboardInterrupt  # the automation agent killed the run mid-backup
            shutil.copytree(argv[3], argv[4], symlinks=True)
            return ok()
        if argv == ["systemctl", "restart", "cindy-cloud-metrics.service"]:
            return subprocess.CompletedProcess(argv, self.metrics_status, "", "Unit failed")
        if argv == ["systemctl", "try-reload-or-restart", "ssh.service"]:
            return subprocess.CompletedProcess(argv, self.ssh_reload_status, "", "Failed to reload ssh.service")
        if argv[0] in ("sshd", "apparmor_parser") or argv[0] == "systemctl":
            return ok()
        raise AssertionError(f"unexpected command {argv}")

    def log_online(self):
        with (self.root / updater.DATA / "cn/logs/main-2026-12-07.log").open("a") as out:
            out.write("[INFO ] [host-device-link] device-link online (protocol=v1)\n")

    def ran(self, *argv):
        return list(argv) in self.calls


def release_archive(work, version="0.1.160"):
    name = f"cindy-host-{version}-linux-x64-cn"
    release = work / name
    (release / "bin").mkdir(parents=True)
    (release / "release.json").write_text(json.dumps(dict(
        version=version, region="cn", platform="linux", arch="x64",
        chromiumExecutable="resources/chromium/chrome")))
    (release / "resources/chromium").mkdir(parents=True)
    for file in ("cindy-host", "bin/node", "bin/host.mjs", "resources/chromium/chrome"):
        (release / file).write_text("#!/bin/sh\nexit 0\n")
        (release / file).chmod(0o755)
    sums = {str(p.relative_to(release)): updater.image.digest(p) for p in release.rglob("*") if p.is_file()}
    (release / "SHA256SUMS.json").write_text(json.dumps(sums))
    inventory = updater.image.digest(release / "SHA256SUMS.json")
    archive = work / f"{name}.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(release, arcname=name)
    shutil.rmtree(release)
    return archive, updater.image.digest(archive), inventory


def machine_root(root):
    (root / "etc/systemd/user").mkdir(parents=True)
    (root / "etc/systemd/user/cindy-cloud-host.service").write_text(OLD_UNIT)
    old = root / updater.RELEASES / OLD
    old.mkdir(parents=True)
    (old / "cindy-host").write_text("#!/bin/sh\n")
    (old / "release.json").write_text(json.dumps(dict(version="0.1.146", region="cn", arch="x64")))
    logs = root / updater.DATA / "cn/logs"
    logs.mkdir(parents=True)
    # An earlier start already logged the phrase; only lines after the switch may count.
    (logs / "main-2026-12-07.log").write_text("[INFO ] device-link online (protocol=v1)\n")
    (root / updater.DATA / "cn/state.db").write_text("old-data")
    (root / "run/lock").mkdir(parents=True)


@patch.object(updater.image, "require_root_protected", lambda root, path: None)
class UpdateHostTest(unittest.TestCase):
    def setUp(self):
        self.work = Path(mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.work, True)
        self.root = self.work / "root"
        machine_root(self.root)
        self.archive, self.archive_sha, self.inventory = release_archive(self.work)
        self.system = FakeSystem(self.root)
        self.system.healthy = {OLD, self.inventory}
        self.clock = Clock()
        self.machine = updater.Machine(self.root, run=self.system, uid=1000,
                                       sleep=self.clock.sleep, clock=self.clock.monotonic)

    def run_update(self, *extra, archive_sha=None, inventory=None):
        args = ["--archive", str(self.archive), "--archive-sha256", archive_sha or self.archive_sha,
                "--inventory-sha256", inventory or self.inventory, *extra]
        return self.invoke(args)

    def invoke(self, args):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            status = updater.main(args, machine=self.machine)
        line = out.getvalue().strip().splitlines()[-1]
        self.assertTrue(line.startswith("CINDY_HOST_UPDATE_RESULT "))
        return status, json.loads(line.split(" ", 1)[1])

    def unit(self):
        return (self.root / updater.UNIT).read_text()

    def data(self):
        return (self.root / updater.DATA / "cn/state.db").read_text()

    def dual_region_runner(self):
        return (
            "#!/bin/bash\n"
            "case $region in\n"
            f"  cn) release=/opt/cindy-cloud-host/{OLD} ;;\n"
            f"  global) release=/opt/cindy-cloud-host/{'c' * 64} ;;\n"
            "esac\n"
        )

    def prepare_dual_region_unit(self):
        runner = self.root / updater.RUNNER
        runner.parent.mkdir(parents=True, exist_ok=True)
        runner.write_text(self.dual_region_runner())
        runner.chmod(0o755)
        (self.root / updater.UNIT).write_text(updater.image.unit_text(OLD, True))
        return runner

    def test_dual_region_update_switches_selected_runner_digest(self):
        runner = self.prepare_dual_region_unit()
        status, report = self.run_update()
        self.assertEqual((status, report["result"]), (0, "updated"))
        self.assertIn(f"cn) release=/opt/cindy-cloud-host/{self.inventory} ;;", runner.read_text())
        self.assertIn(f"global) release=/opt/cindy-cloud-host/{'c' * 64} ;;", runner.read_text())
        self.assertIn("ExecStart=/" + updater.RUNNER + " serve", self.unit())
        state = json.loads((self.root / updater.STATE).read_text())
        self.assertTrue((self.root / state["backup"] / updater.RUNNER_BACKUP).is_file())

    def test_dual_region_failed_update_restores_selected_runner_digest(self):
        runner = self.prepare_dual_region_unit()
        self.system.healthy = {OLD}
        status, report = self.run_update()
        self.assertEqual((status, report["result"]), (5, "rolled-back"))
        self.assertIn(f"cn) release=/opt/cindy-cloud-host/{OLD} ;;", runner.read_text())
        self.assertIn(f"global) release=/opt/cindy-cloud-host/{'c' * 64} ;;", runner.read_text())

    def test_update_switches_release_and_keeps_the_previous_one(self):
        status, report = self.run_update()
        self.assertEqual((status, report["result"]), (0, "updated"))
        self.assertEqual((report["from"]["version"], report["to"]["version"]), ("0.1.146", "0.1.160"))
        self.assertEqual(self.system.running, self.inventory)
        self.assertIn(f"ExecStart=/opt/cindy-cloud-host/{self.inventory}/cindy-host serve", self.unit())
        self.assertIn("EnvironmentFile=-/etc/cindy-cloud-host/device-name.env", self.unit())
        self.assertTrue((self.root / updater.RELEASES / OLD / "cindy-host").is_file())
        self.assertTrue((self.root / f"etc/apparmor.d/cindy-host-chromium-{self.inventory}").is_file())
        self.assertIn("ExposeAuthInfo yes", (self.root / updater.SSHD).read_text())
        self.assertTrue((self.root / "etc/systemd/system/cindy-ssh-access-gate.service").is_file())
        state = json.loads((self.root / updater.STATE).read_text())
        self.assertEqual((state["phase"], state["previous"]), ("done", OLD))
        backup = self.root / state["backup"]
        self.assertEqual((backup / "CindyHost/cn/state.db").read_text(), "old-data")
        self.assertEqual((backup / "cindy-cloud-host.service").read_text(), OLD_UNIT)
        self.assertFalse((self.root / updater.CACHE).exists())
        self.assertTrue(self.system.ran("apparmor_parser", "-r",
                                        f"/etc/apparmor.d/cindy-host-chromium-{self.inventory}"))
        self.assertEqual((report["installedPackages"], report["upgradedPackages"]), ([], []))
        self.assertFalse(any(call[0] == "env" for call in self.system.calls))
        self.assertTrue(state["backupComplete"])

    def test_packages_an_older_image_lacks_are_installed_before_the_switch(self):
        self.system.missing_packages = {"libgbm1", "libasound2t64"}
        status, report = self.run_update()
        self.assertEqual((status, report["result"]), (0, "updated"))
        self.assertEqual(report["installedPackages"], ["libasound2t64", "libgbm1"])
        installs = [i for i, call in enumerate(self.system.calls) if "install" in call]
        self.assertIn("-s", self.system.calls[installs[0]])  # planned before installing
        install = installs[1]
        stop = self.system.calls.index(["systemctl", "--user", "stop", "cindy-cloud-host.service"])
        self.assertLess(install, stop)
        self.assertEqual(self.system.calls[install][-2:], ["libasound2t64", "libgbm1"])

    def test_dependency_upgrades_the_packages_need_are_reported(self):
        self.system.missing_packages = {"libgbm1"}
        self.system.apt_plan_extra = ["Inst libdrm2 [2.4.125-1] (2.4.125-2 Ubuntu:24.04/noble-updates [amd64])"]
        status, report = self.run_update()
        self.assertEqual((status, report["result"]), (0, "updated"))
        self.assertEqual((report["installedPackages"], report["upgradedPackages"]), (["libgbm1"], ["libdrm2"]))

    def test_package_plan_that_removes_a_package_changes_nothing(self):
        self.system.missing_packages = {"libgbm1"}
        self.system.apt_plan_extra = ["Remv libegl-mesa0 [24.0.5-1]"]
        status, report = self.run_update()
        self.assertEqual((status, report["result"]), (4, "not-changed"))
        self.assertIn("libegl-mesa0", report["message"])
        self.assertFalse([call for call in self.system.calls if "install" in call and "-s" not in call])
        self.assertEqual(self.unit(), OLD_UNIT)

    def test_failed_package_install_keeps_the_running_host(self):
        self.system.missing_packages = {"libgbm1"}
        self.system.apt_status = 100
        status, report = self.run_update()
        self.assertEqual((status, report["result"]), (4, "not-changed"))
        self.assertIn("system packages", report["message"])
        self.assertEqual(self.unit(), OLD_UNIT)
        self.assertFalse(self.system.ran("systemctl", "--user", "stop", "cindy-cloud-host.service"))

    def test_package_list_is_the_image_recipe(self):
        packages = updater.host_packages()
        self.assertEqual((packages[0], packages[-1], len(packages)), ("apparmor", "libxrandr2", 29))
        self.assertIn("libgbm1", packages)
        self.assertFalse([name for name in packages if name.startswith("-") or "\\" in name])

    def test_release_that_does_not_come_online_restores_previous_release_and_data(self):
        self.system.healthy = {OLD}
        migrate = lambda: (self.root / updater.DATA / "cn/state.db").write_text("migrated")  # noqa: E731
        self.system.on_start[self.inventory] = migrate
        status, report = self.run_update()
        self.assertEqual((status, report["result"]), (5, "rolled-back"))
        self.assertEqual(self.unit(), OLD_UNIT)
        self.assertEqual(self.system.running, OLD)
        self.assertEqual(self.data(), "old-data")
        aside = [p for p in (self.root / updater.BACKUPS).iterdir() if "-failed-" in p.name]
        self.assertEqual((aside[0] / "CindyHost/cn/state.db").read_text(), "migrated")
        self.assertEqual(json.loads((self.root / updater.STATE).read_text())["phase"], "rolled-back")

    def test_old_host_coming_online_while_stopping_does_not_count_for_the_new_release(self):
        self.system.healthy = {OLD}
        self.system.online_while_stopping = True
        status, report = self.run_update()
        self.assertEqual((status, report["result"]), (5, "rolled-back"))
        self.assertEqual(self.unit(), OLD_UNIT)

    def test_previous_release_that_does_not_come_back_needs_a_person(self):
        self.system.healthy = set()
        status, report = self.run_update()
        self.assertEqual((status, report["result"]), (6, "failed"))
        self.assertEqual(self.unit(), OLD_UNIT)

    def metrics_installed(self):
        unit = self.root / "etc/systemd/system/cindy-cloud-metrics.service"
        link = self.root / "etc/systemd/system/multi-user.target.wants/cindy-cloud-metrics.service"
        return (self.root / "usr/local/lib/cindy-cloud-metrics/agent").is_file() and unit.is_file() and link.is_symlink()

    def test_update_installs_the_metrics_service_with_the_deployments_configuration(self):
        status, report = self.run_update("--metrics-config", METRICS_CONFIG)
        self.assertEqual((status, report["result"], report["metrics"]), (0, "updated", "installed"))
        self.assertTrue(self.metrics_installed())
        written = json.loads((self.root / "etc/cindy-cloud/metrics.json").read_text())
        self.assertEqual(written, json.loads(METRICS_CONFIG))
        self.assertEqual(self.system.calls[-2:], METRICS_CALLS)

    def test_unchanged_metrics_service_is_not_restarted(self):
        self.run_update("--metrics-config", METRICS_CONFIG)
        self.system.calls.clear()
        status, report = self.run_update("--metrics-config", METRICS_CONFIG)
        self.assertEqual((report["result"], report["metrics"]), ("already-current", "current"))
        # Only started if it was not running: a restart would drop the samples it holds during an outage.
        self.assertEqual(self.system.calls, METRICS_CURRENT_CALLS)

    def test_masked_metrics_service_is_left_alone_and_never_holds_the_update_back(self):
        unit = self.root / "etc/systemd/system/cindy-cloud-metrics.service"
        unit.parent.mkdir(parents=True, exist_ok=True)
        unit.symlink_to("/dev/null")
        status, report = self.run_update("--metrics-config", METRICS_CONFIG)
        self.assertEqual((status, report["result"], report["metrics"]), (0, "updated", "masked"))
        self.assertEqual(os.readlink(unit), "/dev/null")
        self.assertFalse((self.root / "usr/local/lib/cindy-cloud-metrics/agent").exists())
        self.assertFalse(self.system.ran("systemctl", "restart", "cindy-cloud-metrics.service"))

    def test_unexpected_metrics_files_never_hold_the_update_back(self):
        link = self.root / "etc/systemd/system/multi-user.target.wants/cindy-cloud-metrics.service"
        link.parent.mkdir(parents=True, exist_ok=True)
        link.write_text("not a link")
        status, report = self.run_update()
        self.assertEqual((status, report["result"]), (0, "updated"))
        self.assertIn("Unexpected file in image root", report["metrics"])

    def test_a_metrics_problem_never_changes_the_update_result(self):
        self.system.metrics_status = 1
        status, report = self.run_update()
        self.assertEqual((status, report["result"]), (0, "updated"))
        self.assertIn("Starting the metrics service failed", report["metrics"])
        self.assertFalse((self.root / "etc/cindy-cloud/metrics.json").exists())

    def test_an_invalid_metrics_configuration_is_refused_before_anything_runs(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            updater.main(["--archive", str(self.archive), "--archive-sha256", self.archive_sha,
                          "--inventory-sha256", self.inventory, "--metrics-config", "{}"], machine=self.machine)
        self.assertEqual(self.system.calls, [])

    def test_rollback_leaves_the_metrics_service_alone(self):
        status, report = self.invoke(["--rollback"])
        self.assertEqual(report["result"], "not-changed")
        self.assertNotIn("metrics", report)
        self.assertFalse(self.metrics_installed())

    def test_busy_host_is_left_alone(self):
        self.system.extra_processes = ["claude"]
        self.system.write_cgroup()
        status, report = self.run_update("--metrics-config", METRICS_CONFIG)
        self.assertEqual((status, report["result"], report["busy"]), (3, "busy", ["claude"]))
        self.assertEqual(report["from"]["version"], "0.1.146")
        # The metrics service never stops the Host, so a busy one gets it too.
        self.assertEqual(report["metrics"], "installed")
        self.assertTrue(self.metrics_installed())
        self.assertFalse((self.root / updater.RELEASES / self.inventory).exists())
        self.assertFalse(self.system.ran("systemctl", "--user", "stop", "cindy-cloud-host.service"))

    def test_force_updates_a_busy_host(self):
        self.system.extra_processes = ["claude"]
        self.system.write_cgroup()
        status, report = self.run_update("--force")
        self.assertEqual((status, report["result"]), (0, "updated"))

    def assert_left_alone(self):
        self.assertFalse((self.root / updater.RELEASES / self.inventory).exists())
        self.assertFalse(self.system.ran("systemctl", "--user", "stop", "cindy-cloud-host.service"))
        self.assertEqual(self.system.running, OLD)

    def test_task_without_a_process_here_keeps_the_host_running(self):
        self.system.report["busy"] = True
        for extra in ([], ["--unattended"]):
            status, report = self.run_update(*extra)
            self.assertEqual((status, report["result"], report["busy"]), (3, "busy", ["task"]))
        self.assert_left_alone()
        self.assertEqual(self.run_update("--force")[1]["result"], "updated")

    def test_unattended_update_needs_the_host_to_say_it_is_online_and_idle(self):
        ready = {"runtime": "ready", "remote": "online", "busy": False}
        for answer, result in [
            (None, "not-ready"),
            ({**ready, "remote": "offline"}, "not-ready"),
            ({**ready, "runtime": "blocked"}, "not-ready"),
            ({**ready, "busy": "unknown"}, "busy"),
            # A release before 0.1.166 cannot say whether it runs a task.
            ({**ready, "busy": None}, "not-ready"),
            # What a signed-out Host, or one whose keyring is locked, really answers.
            ({"runtime": "error", "remote": "offline", "busy": "unknown"}, "not-ready"),
        ]:
            with self.subTest(answer=answer):
                self.system.report = answer
                status, report = self.run_update("--unattended")
                self.assertEqual((status, report["result"]), (updater.EXIT[result], result))
                self.assertEqual(report["from"]["version"], "0.1.146")
        self.assert_left_alone()

    def test_owner_update_does_not_need_the_host_to_answer(self):
        self.system.report = None
        self.assertEqual(self.run_update()[1]["result"], "updated")

    def test_owner_updates_a_release_that_cannot_say_whether_it_is_busy(self):
        self.system.report["busy"] = None
        self.assertEqual(self.run_update()[1]["result"], "updated")

    def test_host_that_stops_saying_it_is_idle_during_the_download_is_left_running(self):
        asked = []

        def on_report():
            asked.append(1)
            self.system.report["busy"] = None if len(asked) > 1 else False

        self.system.on_report = on_report
        status, report = self.run_update("--unattended")
        self.assertEqual((status, report["result"], len(asked)), (8, "not-ready", 2))
        self.assertFalse(self.system.ran("systemctl", "--user", "stop", "cindy-cloud-host.service"))
        self.assertEqual(self.unit(), OLD_UNIT)

    def test_task_started_during_the_download_keeps_the_host_running(self):
        asked = []

        def on_report():
            asked.append(1)
            self.system.report["busy"] = len(asked) > 1

        self.system.on_report = on_report
        status, report = self.run_update("--unattended")
        self.assertEqual((status, report["result"], len(asked)), (3, "busy", 2))
        self.assertFalse(self.system.ran("systemctl", "--user", "stop", "cindy-cloud-host.service"))
        self.assertEqual(self.unit(), OLD_UNIT)

    def test_unattended_never_forces(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.run_update("--unattended", "--force")
        self.assertEqual(self.system.calls, [])

    def test_archive_with_wrong_digest_changes_nothing(self):
        status, report = self.run_update(archive_sha="0" * 64)
        self.assertEqual((status, report["result"]), (4, "not-changed"))
        self.assertFalse((self.root / updater.RELEASES / self.inventory).exists())
        self.assertEqual(self.unit(), OLD_UNIT)

    def test_release_not_matching_its_pin_changes_nothing(self):
        status, report = self.run_update(inventory="c" * 64)
        self.assertEqual((status, report["result"]), (4, "not-changed"))
        self.assertIn("verification", report["message"])
        self.assertEqual(self.unit(), OLD_UNIT)

    def test_failed_chromium_check_keeps_the_running_host(self):
        self.system.chromium_status = 1
        status, report = self.run_update()
        self.assertEqual((status, report["result"]), (4, "not-changed"))
        self.assertEqual(self.unit(), OLD_UNIT)
        self.assertFalse(self.system.ran("systemctl", "--user", "stop", "cindy-cloud-host.service"))

    def test_linked_data_directory_changes_nothing(self):
        data = self.root / updater.DATA
        moved = self.work / "elsewhere"
        shutil.move(str(data), str(moved))
        data.symlink_to(moved)
        status, report = self.run_update()
        self.assertEqual((status, report["result"]), (4, "not-changed"))
        self.assertFalse(self.system.ran("systemctl", "--user", "stop", "cindy-cloud-host.service"))

    def test_update_interrupted_while_backing_up_can_be_rolled_back(self):
        self.system.interrupt_copy = True
        with self.assertRaises(KeyboardInterrupt), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            updater.main(["--archive", str(self.archive), "--archive-sha256", self.archive_sha,
                          "--inventory-sha256", self.inventory], machine=self.machine)
        state = json.loads((self.root / updater.STATE).read_text())
        self.assertEqual((state["phase"], state["previous"], state["backupComplete"]), ("switching", OLD, False))
        self.assertIsNone(self.system.running)  # the Host was left stopped
        self.assertEqual(self.unit(), OLD_UNIT)
        self.system.interrupt_copy = False
        self.assertEqual(self.run_update()[1]["result"], "not-changed")  # must roll back first
        status, report = self.invoke(["--rollback"])
        self.assertEqual((status, report["result"]), (0, "rolled-back-on-request"))
        self.assertEqual(self.system.running, OLD)
        self.assertEqual(self.data(), "old-data")
        self.assertFalse([p for p in (self.root / updater.BACKUPS).iterdir() if "-replaced-" in p.name])

    def test_host_that_will_not_stop_is_not_restored_over(self):
        self.system.healthy = {OLD}
        self.system.on_start[self.inventory] = lambda: (self.root / updater.DATA / "cn/state.db").write_text("migrated")
        self.system.failing_stops = 1
        status, report = self.run_update()
        self.assertEqual((status, report["result"]), (6, "failed"))
        self.assertEqual(self.data(), "migrated")  # nothing moved while the Host may still run
        self.assertFalse([p for p in (self.root / updater.BACKUPS).iterdir() if "-failed-" in p.name])
        state = json.loads((self.root / updater.STATE).read_text())
        self.assertEqual((state["phase"], state["backupComplete"]), ("switching", True))
        status, report = self.invoke(["--rollback"])
        self.assertEqual((status, report["result"]), (0, "rolled-back-on-request"))
        self.assertEqual((self.unit(), self.data()), (OLD_UNIT, "old-data"))

    def test_failed_cleanup_keeps_the_healthy_update(self):
        with patch.object(updater, "prune", side_effect=OSError("read-only file system")):
            status, report = self.run_update()
        self.assertEqual((status, report["result"]), (0, "updated"))
        self.assertIn("read-only file system", report["cleanup"])
        self.assertEqual(self.system.running, self.inventory)

    def test_failed_sshd_reload_puts_the_ssh_settings_back(self):
        sshd = self.root / updater.SSHD
        sshd.parent.mkdir(parents=True)
        sshd.write_text("AuthorizedKeysFile .ssh/cindy-owner-authorized-keys\n")
        self.system.ssh_reload_status = 1
        status, report = self.run_update()
        self.assertEqual((status, report["result"]), (4, "not-changed"))
        self.assertIn("Reloading sshd failed", report["message"])
        self.assertEqual(sshd.read_text(), "AuthorizedKeysFile .ssh/cindy-owner-authorized-keys\n")
        self.assertEqual(self.unit(), OLD_UNIT)
        self.assertFalse(self.system.ran("systemctl", "--user", "stop", "cindy-cloud-host.service"))

    def running_version(self, version):
        release = self.root / updater.RELEASES / OLD / "release.json"
        release.write_text(json.dumps(dict(version=version, region="cn", arch="x64")))

    def test_newer_running_release_is_not_replaced_by_an_older_one(self):
        self.running_version("0.1.170")
        status, report = self.run_update()
        self.assertEqual((status, report["result"]), (0, "already-current"))
        self.assertEqual((report["from"]["version"], report["to"]["version"]), ("0.1.170", "0.1.170"))
        self.assertIn("newer than 0.1.160", report["message"])
        self.assertFalse((self.root / updater.RELEASES / self.inventory).exists())
        self.assertEqual(self.unit(), OLD_UNIT)
        self.assertFalse(self.system.ran("systemctl", "--user", "stop", "cindy-cloud-host.service"))

    def test_named_version_lets_a_newer_host_skip_the_download(self):
        self.running_version("0.1.170")
        missing = str(self.work / "never-downloaded.tar.gz")
        status, report = self.invoke(["--archive", missing, "--archive-sha256", self.archive_sha,
                                      "--inventory-sha256", self.inventory, "--version", "0.1.160"])
        self.assertEqual((status, report["result"]), (0, "already-current"))
        self.assertEqual(self.system.calls, METRICS_CALLS, "Only the metrics service is installed")
        self.assertFalse((self.root / updater.CACHE).exists())

    def test_allow_downgrade_installs_an_older_release(self):
        self.running_version("0.1.170")
        status, report = self.run_update("--version", "0.1.160", "--allow-downgrade")
        self.assertEqual((status, report["result"]), (0, "updated"))
        self.assertEqual((report["from"]["version"], report["to"]["version"]), ("0.1.170", "0.1.160"))

    def test_versions_compare_by_number_and_unknown_ones_never_block(self):
        self.assertTrue(updater.newer_running("0.1.165-beta.2", "0.1.160"))
        self.assertTrue(updater.newer_running("0.2.0", "0.1.999"))
        self.assertFalse(updater.newer_running("0.1.9", "0.1.10"))
        self.assertFalse(updater.newer_running("0.1.160", "0.1.160-beta.1"))
        self.assertFalse(updater.newer_running("dev", "0.1.160"))
        self.assertFalse(updater.newer_running("0.1.170", None))
        self.running_version("dev")
        self.assertEqual(self.run_update()[1]["result"], "updated")

    def test_announced_size_bounds_the_download(self):
        body = self.archive.read_bytes()

        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *_):
                self.close()

        def served(extra=b""):
            return lambda *_args, **_kwargs: Response(body + extra)

        url = "https://releases.example.invalid/cindy-host.tar.gz"
        with patch.object(updater.urllib.request, "urlopen", served(b"x" * (2 << 20))):
            status, report = self.run_update_from(url, "--archive-size", str(len(body)))
        self.assertEqual(report["result"], "not-changed")
        self.assertIn("larger than", report["message"])
        self.assertFalse((self.root / updater.CACHE).exists())
        self.assertEqual(self.unit(), OLD_UNIT)
        with patch.object(updater.urllib.request, "urlopen", served()):
            status, report = self.run_update_from(url, "--archive-size", str(len(body)))
        self.assertEqual((status, report["result"]), (0, "updated"))

    def test_announced_size_is_checked_before_downloading(self):
        with patch.object(updater.urllib.request, "urlopen", side_effect=AssertionError("downloaded")):
            status, report = self.run_update_from("https://releases.example.invalid/a.tar.gz",
                                                  "--archive-size", str(1 << 50))
        self.assertEqual(report["result"], "not-changed")
        self.assertIn("Not enough disk space", report["message"])
        status, report = self.run_update("--archive-size", str(self.archive.stat().st_size + 1))
        self.assertEqual(report["result"], "not-changed")
        self.assertIn("not the", report["message"])

    def run_update_from(self, source, *extra):
        return self.invoke(["--archive", source, "--archive-sha256", self.archive_sha,
                            "--inventory-sha256", self.inventory, *extra])

    def test_running_release_is_already_current(self):
        status, report = self.run_update(inventory=OLD)
        self.assertEqual((status, report["result"]), (0, "already-current"))
        self.assertEqual(self.system.calls, METRICS_CALLS, "Only the metrics service is installed")

    def test_rollback_on_request_returns_to_previous_release_and_data(self):
        self.assertEqual(self.run_update()[0], 0)
        (self.root / updater.DATA / "cn/state.db").write_text("new-data")
        status, report = self.invoke(["--rollback"])
        self.assertEqual((status, report["result"]), (0, "rolled-back-on-request"))
        self.assertEqual(self.unit(), OLD_UNIT)
        self.assertEqual(self.system.running, OLD)
        self.assertEqual(self.data(), "old-data")
        aside = [p for p in (self.root / updater.BACKUPS).iterdir() if "-replaced-" in p.name]
        self.assertEqual((aside[0] / "CindyHost/cn/state.db").read_text(), "new-data")
        self.assertEqual(self.invoke(["--rollback"])[1]["result"], "not-changed")

    def test_unfinished_update_must_be_rolled_back_first(self):
        updater.save_state(self.machine, phase="switching", previous=OLD, current="c" * 64, backup="x")
        status, report = self.run_update()
        self.assertEqual((status, report["result"]), (4, "not-changed"))
        self.assertIn("--rollback", report["message"])


class HostReportTest(unittest.TestCase):
    """HOST_REPORT against a local server that answers like the Host's own API."""

    def ask(self, activity, base_url=None, remote="online", redirect=None):
        """`redirect` is (path, status, target): what the Host answers there instead."""
        seen = []

        class Host(BaseHTTPRequestHandler):
            def answer(self, status, body):
                data = json.dumps(body).encode()
                if redirect and self.path == redirect[0]:
                    self.send_response(redirect[1])
                    self.send_header("location", redirect[2])
                else:
                    self.send_response(status)
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                seen.append((self.path, self.headers["authorization"], self.headers["x-cindy-host-instance"]))
                self.answer(200, {"runtime": {"state": "ready"}, "remote": {"status": remote}, "account": "private"})

            def do_POST(self):
                self.rfile.read(int(self.headers["content-length"]))
                seen.append((self.path, self.headers["authorization"], self.headers["x-cindy-host-instance"]))
                self.answer(*activity)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Host)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with TemporaryDirectory() as profile:
                (Path(profile) / "host-api-token").write_text("placeholder\n")
                (Path(profile) / "host-endpoint.json").write_text(json.dumps(
                    {"baseUrl": base_url or f"http://127.0.0.1:{server.server_port}", "instanceId": "one", "pid": 1}))
                result = subprocess.run([sys.executable, "-I", "-c", updater.HOST_REPORT, profile],
                                        capture_output=True, text=True, timeout=60,
                                        env={**os.environ, "http_proxy": "http://127.0.0.1:9"})
        finally:
            server.shutdown()
            server.server_close()
        return result, seen

    def test_reports_only_readiness_and_activity(self):
        for activity, busy in [((200, {"busy": True}), True), ((200, {"busy": False}), False),
                               ((404, {"error": "not_found"}), None), ((409, {"error": "x"}), "unknown"),
                               ((200, {}), "unknown")]:
            with self.subTest(activity=activity):
                result, seen = self.ask(activity)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), {"runtime": "ready", "remote": "online", "busy": busy})
                self.assertEqual(seen, [("/health", "Bearer placeholder", "one"),
                                        ("/api/relaunch/blocking-activity", "Bearer placeholder", "one")])

    def test_sends_the_token_to_the_local_host_only(self):
        result, seen = self.ask((200, {"busy": False}), base_url="http://192.0.2.1:80")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((result.stdout, seen), ("", []))

    def test_follows_no_redirect_with_the_token(self):
        reached = []

        class Elsewhere(BaseHTTPRequestHandler):
            def do_GET(self):
                reached.append(self.headers["authorization"])
                self.send_response(200)
                self.send_header("content-length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            do_POST = do_GET

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Elsewhere)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        target = f"http://127.0.0.1:{server.server_port}/"
        try:
            for code in (301, 302, 303, 307, 308):
                with self.subTest(code=code):
                    result, _ = self.ask((200, {"busy": False}), redirect=("/health", code, target))
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(result.stdout, "")
                    result, _ = self.ask((200, {"busy": False}),
                                         redirect=("/api/relaunch/blocking-activity", code, target))
                    self.assertEqual(json.loads(result.stdout)["busy"], "unknown")
            self.assertEqual(reached, [])
        finally:
            server.shutdown()
            server.server_close()


class UpdateCommandTest(unittest.TestCase):
    def test_command_fits_the_automation_agent_and_carries_the_helpers(self):
        text = builder.command(["--archive", "https://example.invalid/a b.tar.gz"], commit="abc")
        self.assertLessEqual(len(base64.b64encode(text.encode())), builder.LIMIT)
        self.assertIn("'https://example.invalid/a b.tar.gz'", text)
        self.assertIn("CINDY_IMAGE_COMMIT=abc", text)
        encoded = text.split("<<'CINDY_HOST_UPDATE_BUNDLE'\n", 1)[1].split("CINDY_HOST_UPDATE_BUNDLE", 1)[0]
        data = base64.b64decode(encoded)
        self.assertIn(hashlib.sha256(data).hexdigest(), text)
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            self.assertEqual(sorted(tar.getnames()), sorted(builder.FILES))
        self.assertEqual(builder.bundle(), builder.bundle())

    @unittest.skipUnless(shutil.which("sha256sum") and shutil.which("base64"), "needs GNU coreutils")
    def test_command_runs_the_bundled_updater(self):
        with TemporaryDirectory() as work:
            script = Path(work) / "update.sh"
            script.write_text(builder.command(["--help"], commit="abc"))
            result = subprocess.run(["sh", str(script)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--rollback", result.stdout)


if __name__ == "__main__":
    unittest.main()
