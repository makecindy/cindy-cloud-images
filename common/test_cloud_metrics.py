import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cloud_metrics  # noqa: E402

REQUEST = "0f8fad5b-d9cb-469f-a165-70867728950e"
STAT = "cpu  {user} 0 {system} {idle} {iowait} 0 0 {steal} 0 0\ncpu0 1 0 1 1 0 0 0 0 0 0\ncpu1 1 0 1 1 0 0 0 0 0 0\nintr 1\n"
MEMINFO = "MemTotal:        4000000 kB\nMemFree:          100000 kB\nMemAvailable:    1000000 kB\nSwapTotal:        500000 kB\nSwapFree:         400000 kB\n"


def fake_proc(root, user=100, system=50, idle=800, iowait=30, steal=20):
    proc = root / "proc"
    proc.mkdir(exist_ok=True)
    (proc / "stat").write_text(STAT.format(user=user, system=system, idle=idle, iowait=iowait, steal=steal))
    (proc / "meminfo").write_text(MEMINFO)
    (proc / "loadavg").write_text("0.50 0.25 0.10 1/200 4242\n")
    (proc / "uptime").write_text("3600.25 7000.00\n")


def fake_process(root, pid, exe, rss_kb):
    entry = root / "proc" / str(pid)
    entry.mkdir(parents=True)
    (entry / "exe").symlink_to(exe)
    (entry / "status").write_text(f"Name:\tx\nVmRSS:\t   {rss_kb} kB\n")


def config(identity="instance-key", endpoint="https://auth.example.test/api/auth/cloud-computers"):
    return json.dumps({"endpoint": endpoint, "requestId": REQUEST, "identity": identity})


class InstallTest(unittest.TestCase):
    def test_install_writes_the_agent_and_an_enabled_unit_and_is_repeatable(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.assertTrue(cloud_metrics.install(root))
            self.assertFalse(cloud_metrics.install(root), "Nothing new the second time")
            agent = root / cloud_metrics.AGENT
            self.assertEqual(agent.stat().st_mode & 0o777, 0o755)
            self.assertEqual(agent.read_text(), Path(cloud_metrics.__file__).read_text())
            unit = root / "etc/systemd/system" / cloud_metrics.UNIT_NAME
            self.assertEqual(unit.stat().st_mode & 0o777, 0o644)
            text = unit.read_text()
            self.assertIn(f"ExecStart=/usr/bin/python3 -I /{cloud_metrics.AGENT} run\n", text)
            self.assertIn("ProtectSystem=strict\n", text)
            self.assertIn("StateDirectory=cindy-cloud-metrics\n", text)
            self.assertNotIn("User=", text)
            link = root / "etc/systemd/system" / cloud_metrics.WANTS / cloud_metrics.UNIT_NAME
            self.assertEqual(os.readlink(link), "/etc/systemd/system/" + cloud_metrics.UNIT_NAME)
            agent.write_text("older agent")
            self.assertTrue(cloud_metrics.install(root), "New code")
            self.assertFalse(cloud_metrics.masked(root))
            link.unlink()
            link.write_text("not a link")
            with self.assertRaises(ValueError):
                cloud_metrics.install(root)

    def test_install_refuses_a_link_out_of_the_root(self):
        with TemporaryDirectory() as temporary, TemporaryDirectory() as outside:
            root = Path(temporary)
            (root / "usr/local").mkdir(parents=True)
            (root / "usr/local/lib").symlink_to(outside)
            with self.assertRaises(ValueError):
                cloud_metrics.install(root)
            self.assertEqual(list(Path(outside).iterdir()), [])

    def test_installed_agent_runs_without_the_repository(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            cloud_metrics.install(root)
            agent = root / cloud_metrics.AGENT
            result = subprocess.run([sys.executable, "-I", str(agent)], capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Usage", result.stderr)


class ConfigTest(unittest.TestCase):
    def test_accepts_the_deployments_configuration(self):
        self.assertEqual(cloud_metrics.parse_config(config(endpoint="https://a.example/x/")), {
            "endpoint": "https://a.example/x", "requestId": REQUEST, "identity": "instance-key",
        })
        self.assertEqual(cloud_metrics.parse_config(config("aws-iid"))["identity"], "aws-iid")

    def test_refuses_anything_else(self):
        for text in (
            "not json",
            "[]",
            config(endpoint="http://a.example/x"),
            config(endpoint="https://user:pass@a.example/x"),
            config(endpoint="https://a.example/x?y=1"),
            config(endpoint="https://a.example/x y"),
            config(identity="password"),
            json.dumps({"endpoint": "https://a.example", "requestId": "not-a-uuid", "identity": "aws-iid"}),
            json.dumps({"endpoint": "https://a.example", "requestId": REQUEST, "identity": "aws-iid", "x": 1}),
        ):
            self.assertIsNone(cloud_metrics.parse_config(text), text)

    def test_write_config_checks_and_normalises(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            cloud_metrics.write_config(root, config(endpoint="https://a.example/x/"))
            written = root / cloud_metrics.CONFIG
            self.assertEqual(written.stat().st_mode & 0o777, 0o644)
            self.assertEqual(json.loads(written.read_text())["endpoint"], "https://a.example/x")
            with self.assertRaises(ValueError):
                cloud_metrics.write_config(root, config(endpoint="http://a.example"))


class SampleTest(unittest.TestCase):
    def test_reads_cpu_memory_disk_load_and_cindy(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            fake_proc(root)
            before, cores = cloud_metrics.read_cpu(root)
            self.assertEqual(cores, 2)
            fake_proc(root, user=150, system=70, idle=880, iowait=40, steal=40)
            fake_process(root, 10, "/opt/cindy-cloud-host/" + "a" * 64 + "/node", 2048)
            fake_process(root, 11, "/home/ubuntu/.local/opt/cindy-global/releases/x/cindy", 1024)
            fake_process(root, 12, "/usr/bin/bash", 99999)
            (root / "proc/13").mkdir()  # a kernel thread: no exe
            sample, after = cloud_metrics.take_sample(root, before, 1700000000.7)
            self.assertEqual(sample["t"], 1700000000)
            # 180 jiffies: 80 idle, 10 iowait, 20 steal, the other 70 busy.
            self.assertEqual(sample["cpu"], {"busy": 38.9, "iowait": 5.6, "steal": 11.1, "cores": 2})
            self.assertEqual(sample["memory"], {
                "total": 4000000 * 1024, "used": 3000000 * 1024, "swapTotal": 500000 * 1024, "swapUsed": 100000 * 1024,
            })
            self.assertEqual(set(sample["disk"]), {"total", "used", "available", "inodesTotal", "inodesAvailable"})
            self.assertGreater(sample["disk"]["total"], 0)
            self.assertEqual(sample["load"], [0.5, 0.25, 0.1])
            self.assertEqual(sample["uptime"], 3600)
            self.assertEqual(sample["cindy"], {"running": True, "processes": 2, "rss": 3072 * 1024})
            self.assertEqual(after, cloud_metrics.read_cpu(root)[0])

    def test_no_cpu_figures_when_no_time_passed(self):
        self.assertIsNone(cloud_metrics.cpu_usage((10, 5, 0, 0), (10, 5, 0, 0)))


class FakeDeployment:
    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = []

    def post(self, url, body, headers):
        self.calls.append((url, json.loads(body), headers))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


class ReporterTest(unittest.TestCase):
    def reporter(self, root, deployment, identity="instance-key"):
        fake_proc(root)
        (root / "etc/cindy-cloud").mkdir(parents=True, exist_ok=True)
        (root / cloud_metrics.CONFIG).write_text(config(identity))
        self.signed = []
        self.keys = []

        def signer(key, message):
            self.signed.append((key, message))
            return "c2ln"

        def keys(path):
            self.keys.append(path)
            return path

        return cloud_metrics.Reporter(
            root, post=deployment.post, signer=signer, publisher=lambda key: "cHVi", keys=keys,
            identity=lambda: ('{"instanceId":"i-1"}', "aWlk"), log=lambda message: None,
        )

    def test_waits_until_provisioned(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            deployment = FakeDeployment([])
            reporter = self.reporter(root, deployment)
            (root / cloud_metrics.CONFIG).unlink()
            for now in (0, 60, 120):
                reporter.tick(now)
            self.assertEqual(deployment.calls, [])
            self.assertEqual(len(reporter.backlog), 0)

    def test_signs_each_report_with_the_instance_key(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            deployment = FakeDeployment([204])
            reporter = self.reporter(root, deployment)
            reporter.tick(0)
            reporter.tick(60)
            [(url, body, headers)] = deployment.calls
            self.assertEqual(url, f"https://auth.example.test/api/auth/cloud-computers/{REQUEST}/metrics")
            self.assertEqual(body["v"], 1)
            self.assertEqual(len(body["samples"]), 1)
            self.assertEqual(headers["X-Cindy-Metrics-Signature"], "c2ln")
            [(key, message)] = self.signed
            self.assertEqual(key, root / cloud_metrics.INSTANCE_KEY)
            lines = message.decode().split("\n")
            self.assertEqual(lines[:3], [cloud_metrics.SIGNED, "metrics", REQUEST])
            self.assertEqual(lines[3], headers["X-Cindy-Metrics-Timestamp"])
            self.assertEqual(len(lines[4]), 64)
            self.assertEqual(len(reporter.backlog), 0)
            self.assertEqual(self.keys, [])

    def test_keeps_samples_while_the_deployment_is_unreachable(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            deployment = FakeDeployment([OSError("unreachable"), 503, 204])
            reporter = self.reporter(root, deployment)
            reporter.tick(0)
            reporter.tick(60)    # fails, retry after 60 s
            reporter.tick(120)   # fails, retry after 120 s
            reporter.tick(180)   # waits
            reporter.tick(240)
            self.assertEqual([len(body["samples"]) for _, body, _ in deployment.calls], [1, 2, 4])
            self.assertEqual(len(reporter.backlog), 0)

    def test_backlog_is_bounded_and_sent_in_batches(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            deployment = FakeDeployment([204, 204])
            reporter = self.reporter(root, deployment)
            reporter.tick(0)
            reporter.config = cloud_metrics.parse_config(config())
            reporter.next_send = 10 ** 9
            for i in range(1, cloud_metrics.BACKLOG + 21):
                reporter.tick(i * 60)
            self.assertEqual(len(reporter.backlog), cloud_metrics.BACKLOG)
            reporter.next_send = 0
            reporter.tick(10 ** 6)
            self.assertEqual(len(deployment.calls[0][1]["samples"]), cloud_metrics.BATCH)
            self.assertEqual(len(reporter.backlog), cloud_metrics.BACKLOG - cloud_metrics.BATCH)

    def test_binds_the_aws_key_when_the_deployment_asks(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            deployment = FakeDeployment([428, 204, 204])
            reporter = self.reporter(root, deployment, "aws-iid")
            reporter.tick(0)
            reporter.tick(60)
            urls = [url.rsplit("/", 1)[1] for url, _, _ in deployment.calls]
            self.assertEqual(urls, ["metrics", "metrics-key", "metrics"])
            self.assertEqual(deployment.calls[1][1], {"publicKey": "cHVi", "document": '{"instanceId":"i-1"}',
                                                      "signature": "aWlk"})
            self.assertEqual(self.signed[1][1].decode().split("\n")[1], "key")
            self.assertTrue(all(key == root / cloud_metrics.AWS_KEY for key, _ in self.signed))
            self.assertEqual(len(reporter.backlog), 0)

    def test_pauses_when_the_deployment_refuses_this_machine(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            deployment = FakeDeployment([403])
            reporter = self.reporter(root, deployment)
            reporter.tick(0)
            reporter.tick(60)
            self.assertEqual(len(reporter.backlog), 0)
            reporter.tick(120)
            self.assertEqual(len(deployment.calls), 1)
            self.assertEqual(reporter.next_send, 60 + cloud_metrics.REFUSED_PAUSE)

    def test_a_new_order_drops_what_waited_for_the_old_one(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            deployment = FakeDeployment([503])
            reporter = self.reporter(root, deployment)
            reporter.tick(0)
            reporter.tick(60)
            self.assertEqual(len(reporter.backlog), 1)
            other = json.loads(config())
            other["requestId"] = "1f8fad5b-d9cb-469f-a165-70867728950e"
            (root / cloud_metrics.CONFIG).write_text(json.dumps(other))
            deployment.answers.append(204)
            reporter.tick(120)
            self.assertEqual(len(deployment.calls[-1][1]["samples"]), 1)
            self.assertIn(other["requestId"], deployment.calls[-1][0])


@unittest.skipUnless(shutil.which("openssl") and subprocess.run(
    ["openssl", "genpkey", "-algorithm", "ED25519"], capture_output=True).returncode == 0, "needs OpenSSL 3")
class OpensslTest(unittest.TestCase):
    def test_creates_a_private_key_once_and_signs_with_it(self):
        with TemporaryDirectory() as temporary:
            original = cloud_metrics.OPENSSL
            cloud_metrics.OPENSSL = shutil.which("openssl")
            try:
                path = Path(temporary) / "state/key.pem"
                self.assertEqual(cloud_metrics.create_key(path), path)
                first = path.read_bytes()
                cloud_metrics.create_key(path)
                self.assertEqual(path.read_bytes(), first)
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
                self.assertEqual(sorted(p.name for p in path.parent.iterdir()), ["key.pem"])
                signature = cloud_metrics.sign(path, b"message")
                public = Path(temporary) / "public.der"
                public.write_bytes(__import__("base64").b64decode(cloud_metrics.public_key(path)))
                signed = Path(temporary) / "signature"
                signed.write_bytes(__import__("base64").b64decode(signature))
                message = Path(temporary) / "message"
                message.write_bytes(b"message")
                verified = subprocess.run(
                    [cloud_metrics.OPENSSL, "pkeyutl", "-verify", "-rawin", "-pubin", "-keyform", "DER",
                     "-inkey", str(public), "-in", str(message), "-sigfile", str(signed)],
                    capture_output=True,
                )
                self.assertEqual(verified.returncode, 0, verified.stderr)
            finally:
                cloud_metrics.OPENSSL = original


if __name__ == "__main__":
    unittest.main()
