#!/usr/bin/env python3
"""Report this Cindy cloud computer's CPU, memory and disk to the deployment, apart from Cindy.

cindy-cloud-metrics.service runs it as root, so reports go on while Cindy has crashed or hangs, or the disk is
full: a sample only reads /proc and the root filesystem's counters, samples wait in memory, and they leave over
HTTPS. Nothing is written to disk except the AWS signing key, once (below).

The deployment writes /etc/cindy-cloud/metrics.json when it provisions the machine or updates its Host:
where to report, the order the machine belongs to and how the machine proves it. Until then, and on the image
builder, the service only waits. Each report is signed with this machine's Ed25519 key, one the deployment
knows:

- `instance-key` (Tencent Lighthouse): /etc/cindy-cloud/instance-key.pem, the key the guest bootstrap created and
  the deployment pinned at enrollment.
- `aws-iid` (AWS Lightsail): there is no such key, so the service creates one in /var/lib/cindy-cloud-metrics,
  readable by root only, and binds it once with the instance identity document AWS signs. The deployment asks
  for that binding (HTTP 428) whenever it does not know the key.

Usage: cloud_metrics.py ROOT     install into an image root (/ on a running builder, or an offline image root)
       cloud_metrics.py run      the service
       cloud_metrics.py sample   print one sample as JSON
"""

import base64
from collections import deque
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

AGENT = "usr/local/lib/cindy-cloud-metrics/agent"
UNIT_NAME = "cindy-cloud-metrics.service"
WANTS = "multi-user.target.wants"
CONFIG = "etc/cindy-cloud/metrics.json"
INSTANCE_KEY = "etc/cindy-cloud/instance-key.pem"
STATE = "var/lib/cindy-cloud-metrics"
AWS_KEY = STATE + "/key.pem"
IDENTITIES = ("instance-key", "aws-iid")
OPENSSL = "/usr/bin/openssl"
IMDS = "http://169.254.169.254"
SIGNED = "cindy-metrics-v1"
# Processes of either Cindy edition: the Host releases, and the desktop's user installs.
CINDY_PREFIXES = ("/opt/cindy-cloud-host/", "/home/ubuntu/.local/opt/cindy-")

INTERVAL = 60
# Samples kept while the deployment cannot be reached: three hours. Older ones are dropped.
BACKLOG = 180
BATCH = 60
RETRY_MAX = 600
# The deployment will not take reports for this machine (retired, or not this deployment's): ask again later.
REFUSED_PAUSE = 1800

UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

UNIT = f"""[Unit]
Description=Report this cloud computer's CPU, memory and disk to Cindy
After=network-online.target
Wants=network-online.target
[Service]
Type=simple
ExecStart=/usr/bin/python3 -I /{AGENT} run
Restart=always
RestartSec=30
Nice=10
CPUQuota=10%
MemoryMax=64M
# Reports matter most when memory runs out, so the kernel takes other processes first.
OOMScoreAdjust=-500
StateDirectory=cindy-cloud-metrics
StateDirectoryMode=0700
ProtectSystem=strict
ProtectHome=read-only
NoNewPrivileges=yes
[Install]
WantedBy=multi-user.target
"""


# ---- installing ---------------------------------------------------------------------------------

def _differs(path, text):
    return path.is_symlink() or not path.is_file() or path.read_text() != text


def install(root):
    """Installs the service into an image root. It waits until the deployment writes metrics.json.

    Returns whether anything changed, so a running agent is restarted only for new code or a new unit."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import ssh_access_gate  # noqa: E402 - only the installer needs it, never the installed agent

    root = Path(root).resolve()
    agent, code = root / AGENT, Path(__file__).read_text()
    system = root / "etc/systemd/system"
    unit = system / UNIT_NAME
    changed = _differs(agent, code) or _differs(unit, UNIT)
    ssh_access_gate.write_file(root, agent, code, 0o755)
    ssh_access_gate.write_file(root, unit, UNIT, 0o644)
    link = system / WANTS / UNIT_NAME
    target = "/etc/systemd/system/" + UNIT_NAME
    ssh_access_gate._inside(root, link)
    if link.is_symlink() and os.readlink(link) == target:
        return changed
    if link.exists() or link.is_symlink():
        raise ValueError("Unexpected file in image root: %s" % link)
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(target)
    return True


def masked(root):
    """Whether an administrator masked the service (its unit linked to /dev/null): then it is left alone."""
    unit = Path(root) / "etc/systemd/system" / UNIT_NAME
    return unit.is_symlink() and os.readlink(unit) == "/dev/null"


def parse_config(text):
    """The deployment's metrics.json, or None when it is not one this agent can use."""
    try:
        config = json.loads(text)
    except ValueError:
        return None
    if not isinstance(config, dict) or set(config) != {"endpoint", "requestId", "identity"}:
        return None
    endpoint, request, identity = config["endpoint"], config["requestId"], config["identity"]
    if not isinstance(endpoint, str) or not isinstance(request, str) or identity not in IDENTITIES:
        return None
    url = urllib.parse.urlsplit(endpoint)
    if (url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment
            or any(c.isspace() for c in endpoint) or len(endpoint) > 512):
        return None
    if not UUID.fullmatch(request):
        return None
    return {"endpoint": endpoint.rstrip("/"), "requestId": request, "identity": identity}


def write_config(root, text):
    """Writes the deployment's metrics.json into a machine root after checking it, as update-host.py does."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import ssh_access_gate  # noqa: E402

    config = parse_config(text)
    if config is None:
        raise ValueError("Invalid metrics configuration")
    root = Path(root).resolve()
    canonical = json.dumps(config, separators=(",", ":"), sort_keys=True) + "\n"
    ssh_access_gate.write_file(root, root / CONFIG, canonical, 0o644)


# ---- sampling -----------------------------------------------------------------------------------

def read_cpu(root):
    """Jiffies since boot: (total, idle, iowait, steal), and the number of CPUs."""
    lines = (root / "proc/stat").read_text().splitlines()
    fields = lines[0].split()
    if fields[0] != "cpu":
        raise ValueError("Unexpected /proc/stat")
    values = [int(v) for v in fields[1:9]] + [0] * (9 - len(fields))
    cores = sum(1 for line in lines[1:] if re.match(r"cpu\d+ ", line))
    return (sum(values), values[3], values[4], values[7]), cores


def cpu_usage(before, after):
    """Percent of CPU time between two readings: busy, waiting for the disk, and taken by the hypervisor."""
    total = after[0] - before[0]
    if total <= 0:
        return None
    idle, iowait, steal = (after[i] - before[i] for i in (1, 2, 3))

    def percent(part):
        return round(min(max(100.0 * part / total, 0.0), 100.0), 1)

    return {"busy": percent(total - idle - iowait - steal), "iowait": percent(iowait), "steal": percent(steal)}


def read_memory(root):
    info = {}
    for line in (root / "proc/meminfo").read_text().splitlines():
        name, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            info[name] = int(parts[0]) * 1024
    total, available = info["MemTotal"], info.get("MemAvailable", info.get("MemFree", 0))
    swap_total = info.get("SwapTotal", 0)
    return {
        "total": total,
        "used": max(total - available, 0),
        "swapTotal": swap_total,
        "swapUsed": max(swap_total - info.get("SwapFree", 0), 0),
    }


def read_disk(root):
    """The root filesystem: what is used, and what is left to ordinary users (root keeps a reserve)."""
    fs = os.statvfs(root)
    return {
        "total": fs.f_blocks * fs.f_frsize,
        "used": (fs.f_blocks - fs.f_bfree) * fs.f_frsize,
        "available": fs.f_bavail * fs.f_frsize,
        "inodesTotal": fs.f_files,
        "inodesAvailable": fs.f_favail,
    }


def read_cindy(root):
    """Whether Cindy runs: its processes, and the memory they hold."""
    processes = rss = 0
    for entry in (root / "proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            exe = os.readlink(entry / "exe")
            if not exe.startswith(CINDY_PREFIXES):
                continue
            status = (entry / "status").read_text()
        except OSError:
            continue  # gone, or a kernel thread
        processes += 1
        found = re.search(r"^VmRSS:\s+(\d+) kB", status, re.M)
        rss += int(found.group(1)) * 1024 if found else 0
    return {"running": processes > 0, "processes": processes, "rss": rss}


def take_sample(root, before, now):
    """One sample, and the CPU reading the next one is measured from."""
    after, cores = read_cpu(root)
    load = (root / "proc/loadavg").read_text().split()
    sample = {
        "t": int(now),
        "cpu": dict(cpu_usage(before, after) or {}, cores=cores),
        "memory": read_memory(root),
        "disk": read_disk(root),
        "load": [float(v) for v in load[:3]],
        "uptime": int(float((root / "proc/uptime").read_text().split()[0])),
        "cindy": read_cindy(root),
    }
    return sample, after


# ---- reporting ----------------------------------------------------------------------------------

def run_openssl(args, data=None, pass_fds=()):
    return subprocess.run([OPENSSL, *args], input=data, capture_output=True, timeout=15, check=True,
                          pass_fds=pass_fds).stdout


def sign(key, message):
    # OpenSSL signs Ed25519 in one pass and needs the message's size, which a pipe does not have. The message goes
    # in a memory file instead, so signing never touches the disk.
    if hasattr(os, "memfd_create"):
        fd = os.memfd_create("cindy-metrics-statement")
        try:
            os.write(fd, message)
            signature = run_openssl(
                ["pkeyutl", "-sign", "-rawin", "-inkey", str(key), "-in", "/dev/fd/%d" % fd], pass_fds=(fd,),
            )
        finally:
            os.close(fd)
    else:  # development machines without memfd (macOS) only; the agent runs on Linux
        import tempfile

        with tempfile.NamedTemporaryFile() as staged:
            staged.write(message)
            staged.flush()
            signature = run_openssl(["pkeyutl", "-sign", "-rawin", "-inkey", str(key), "-in", staged.name])
    if len(signature) != 64:
        raise RuntimeError("Unexpected Ed25519 signature")
    return base64.b64encode(signature).decode()


def public_key(key):
    return base64.b64encode(run_openssl(["pkey", "-in", str(key), "-pubout", "-outform", "DER"])).decode()


def create_key(path):
    """The AWS signing key: created once under a fresh name, then moved into place, readable by root only."""
    if path.is_file() and not path.is_symlink():
        return path
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    staged = path.with_name(".key.%d" % os.getpid())
    old = os.umask(0o077)
    try:
        staged.unlink(missing_ok=True)
        run_openssl(["genpkey", "-algorithm", "ED25519", "-out", str(staged)])
        os.replace(staged, path)
    finally:
        os.umask(old)
        staged.unlink(missing_ok=True)
    return path


def instance_identity(opener=None, timeout=3):
    """The instance identity document AWS signs, and its RSA-SHA256 signature, through IMDSv2."""
    opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}))
    token = opener.open(urllib.request.Request(
        IMDS + "/latest/api/token", method="PUT", headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"},
    ), timeout=timeout).read().decode()

    def read(path):
        request = urllib.request.Request(IMDS + path, headers={"X-aws-ec2-metadata-token": token})
        return opener.open(request, timeout=timeout).read().decode()

    document = read("/latest/dynamic/instance-identity/document")
    return document, "".join(read("/latest/dynamic/instance-identity/signature").split())


def statement(kind, request, timestamp, body):
    return "\n".join((SIGNED, kind, request, str(timestamp), hashlib.sha256(body).hexdigest())).encode()


def http_post(url, body, headers, timeout=15):
    request = urllib.request.Request(url, data=body, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code


class Reporter:
    """Samples every minute and sends what the deployment has not taken yet."""

    def __init__(self, root=Path("/"), post=http_post, signer=sign, publisher=public_key, keys=create_key,
                 identity=instance_identity, log=None):
        self.root = Path(root)
        self.post, self.signer, self.publisher, self.keys, self.identity = post, signer, publisher, keys, identity
        self.log = log or (lambda message: print(message, file=sys.stderr, flush=True))
        self.backlog = deque(maxlen=BACKLOG)
        self.cpu = None
        self.config = None
        self.next_send = 0.0
        self.failures = 0
        self.last_problem = None

    def load_config(self):
        try:
            return parse_config((self.root / CONFIG).read_text())
        except OSError:
            return None

    def key(self, config):
        if config["identity"] == "instance-key":
            return self.root / INSTANCE_KEY
        return self.keys(self.root / AWS_KEY)

    def send(self, config, kind, body):
        timestamp = int(time.time())
        signature = self.signer(self.key(config), statement(kind, config["requestId"], timestamp, body))
        url = "%s/%s/%s" % (config["endpoint"], config["requestId"], "metrics" if kind == "metrics" else "metrics-key")
        return self.post(url, body, {
            "Content-Type": "application/json",
            "X-Cindy-Metrics-Timestamp": str(timestamp),
            "X-Cindy-Metrics-Signature": signature,
        })

    def bind(self, config):
        """Shows the deployment this AWS instance's signing key, vouched for by AWS's identity document."""
        document, signature = self.identity()
        body = json.dumps({
            "publicKey": self.publisher(self.key(config)), "document": document, "signature": signature,
        }, separators=(",", ":")).encode()
        return self.send(config, "key", body)

    def problem(self, text):
        # Logged once until it changes, so a long outage does not fill the journal.
        if text != self.last_problem:
            self.log(text)
        self.last_problem = text

    def retry_later(self, now, text):
        self.failures += 1
        self.next_send = now + min(INTERVAL * 2 ** (self.failures - 1), RETRY_MAX)
        self.problem(text)

    def tick(self, now):
        if self.cpu is None:
            self.cpu = read_cpu(self.root)[0]
            return
        sample, self.cpu = take_sample(self.root, self.cpu, now)
        config = self.load_config()
        if config != self.config:
            # Provisioned, reinstalled or moved to another order: what was waiting belongs to the old one.
            self.backlog.clear()
            self.config, self.next_send, self.failures, self.last_problem = config, 0.0, 0, None
        if config is None:
            return
        self.backlog.append(sample)
        if now < self.next_send:
            return
        batch = list(self.backlog)[:BATCH]
        body = json.dumps({"v": 1, "samples": batch}, separators=(",", ":")).encode()
        try:
            status = self.send(config, "metrics", body)
            if status == 428 and config["identity"] == "aws-iid":
                bound = self.bind(config)
                if not 200 <= bound < 300:
                    return self.retry_later(now, "The deployment did not accept the signing key: HTTP %d" % bound)
                status = self.send(config, "metrics", body)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
            return self.retry_later(now, "Sending failed: %s" % error)
        if 200 <= status < 300 or status in (400, 413, 422):
            # Taken, or a batch the deployment will never take: either way it is done with.
            for _ in batch:
                self.backlog.popleft()
            self.failures, self.next_send = 0, 0.0
            if status >= 300:
                self.problem("The deployment refused a batch: HTTP %d" % status)
            else:
                self.last_problem = None
        elif status in (401, 403, 404, 410, 428):
            self.backlog.clear()
            self.next_send = now + REFUSED_PAUSE
            self.problem("The deployment does not take reports from this machine: HTTP %d" % status)
        else:
            self.retry_later(now, "The deployment could not take the report: HTTP %d" % status)


def run(root=Path("/")):
    reporter = Reporter(root)
    while True:
        try:
            reporter.tick(time.time())
        except Exception as error:  # noqa: BLE001 - a bad reading must not stop the service
            reporter.problem("Sampling failed: %s: %s" % (type(error).__name__, error))
        # Counted from when this machine's service started, so a fleet does not report in the same second.
        time.sleep(INTERVAL)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    if sys.argv[1] == "run":
        run()
    elif sys.argv[1] == "sample":
        first = read_cpu(Path("/"))[0]
        time.sleep(1)
        print(json.dumps(take_sample(Path("/"), first, time.time())[0], indent=2))
    else:
        install(sys.argv[1])
