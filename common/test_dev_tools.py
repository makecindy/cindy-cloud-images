from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INSTALL_SCRIPT = ROOT / "common/install-dev-tools.sh"
DESKTOP_SCRIPT = ROOT / "desktop/install-desktop.sh"
HOST_SCRIPT = ROOT / "host/install-host-dependencies.sh"


def _make_tar_bytes(compression: str, files: dict[str, tuple[bytes, int]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode=f"w:{compression}") as tar:
        for name, (data, mode) in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mode = mode
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class DevToolsInstallerTest(unittest.TestCase):
    def _build_offline_harness(self, temp: Path, *, corrupt: str | None = None, patch_digests: bool = True):
        root = temp / "rootfs"
        root.mkdir()
        os_release = temp / "os-release"
        os_release.write_text('ID=ubuntu\nVERSION_ID="24.04"\n', encoding="utf-8")

        fixtures = temp / "fixtures"
        fixtures.mkdir()
        corepack_log = temp / "corepack.log"
        tar_log = temp / "tar.log"
        cmd_log = temp / "cmds.log"

        node_bytes = _make_tar_bytes(
            "xz",
            {
                "node-v24.23.0-linux-x64/bin/node": (b"#!/bin/sh\necho node\n", 0o755),
                "node-v24.23.0-linux-x64/bin/npm": (b"#!/bin/sh\necho npm\n", 0o755),
                "node-v24.23.0-linux-x64/bin/npx": (b"#!/bin/sh\necho npx\n", 0o755),
                "node-v24.23.0-linux-x64/bin/corepack": (
                    f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{corepack_log}"\n'.encode("utf-8"),
                    0o755,
                ),
            },
        )
        uv_bytes = _make_tar_bytes(
            "gz",
            {
                "uv-x86_64-unknown-linux-musl/uv": (b"#!/bin/sh\necho uv\n", 0o755),
                "uv-x86_64-unknown-linux-musl/uvx": (b"#!/bin/sh\necho uvx\n", 0o755),
            },
        )
        mise_bytes = b"#!/bin/sh\necho mise\n"

        expected_digests = {
            "node": _sha256(node_bytes),
            "uv": _sha256(uv_bytes),
            "mise": _sha256(mise_bytes),
        }

        served = {
            "node": b"corrupted-node" if corrupt == "node" else node_bytes,
            "uv": b"corrupted-uv" if corrupt == "uv" else uv_bytes,
            "mise": b"corrupted-mise" if corrupt == "mise" else mise_bytes,
        }
        (fixtures / "node.tar.xz").write_bytes(served["node"])
        (fixtures / "uv.tar.gz").write_bytes(served["uv"])
        (fixtures / "mise").write_bytes(served["mise"])
        (fixtures / "key.gpg").write_bytes(b"fake-gpg-key-data")

        bin_dir = temp / "bin"
        bin_dir.mkdir()

        def write_tool(name: str, content: str) -> None:
            tool = bin_dir / name
            tool.write_text(content, encoding="utf-8")
            tool.chmod(0o755)

        write_tool(
            "id",
            '#!/bin/sh\nif [ "${1:-}" = "-u" ]; then echo 0; exit 0; fi\nif [ "${1:-}" = "ubuntu" ]; then exit 0; fi\nexit 1\n',
        )
        write_tool(
            "dpkg",
            '#!/bin/sh\nif [ "${1:-}" = "--print-architecture" ]; then echo amd64; exit 0; fi\nexit 1\n',
        )
        write_tool("apt-get", f'#!/bin/sh\nprintf "apt-get %s\\n" "$*" >> "{cmd_log}"\n')
        write_tool("usermod", f'#!/bin/sh\nprintf "usermod %s\\n" "$*" >> "{cmd_log}"\n')
        write_tool(
            "systemctl",
            f'#!/bin/sh\nprintf "systemctl %s\\n" "$*" >> "{cmd_log}"\nif [ "${{1:-}}" = "is-active" ]; then exit 0; fi\nexit 0\n',
        )
        write_tool(
            "gpg",
            '#!/bin/sh\nfor arg in "$@"; do\n  if [ "$arg" = "--export" ]; then printf "exported-key"; exit 0; fi\ndone\nexit 0\n',
        )
        write_tool(
            "curl",
            "#!/bin/sh\n"
            "out=''\nurl=''\n"
            "while [ $# -gt 0 ]; do\n"
            '  case "$1" in\n'
            "    -o) out=$2; shift 2 ;;\n"
            "    --proto|--proto-redir|--retry|--connect-timeout) shift 2 ;;\n"
            "    -*) shift ;;\n"
            '    *) url=$1; shift ;;\n'
            "  esac\n"
            "done\n"
            'case "$url" in\n'
            f'  *nodejs.org*) cp "{fixtures}/node.tar.xz" "$out" ;;\n'
            f'  *astral-sh/uv*) cp "{fixtures}/uv.tar.gz" "$out" ;;\n'
            f'  *jdx/mise*) cp "{fixtures}/mise" "$out" ;;\n'
            f'  *) cp "{fixtures}/key.gpg" "$out" ;;\n'
            "esac\n",
        )

        real_tar = shutil.which("tar")
        self.assertIsNotNone(real_tar)
        write_tool(
            "tar",
            f'#!/bin/sh\nprintf "tar %s\\n" "$*" >> "{tar_log}"\nexec "{real_tar}" "$@"\n',
        )

        # Linux CI uses GNU sha256sum directly; provide a stdlib hashlib shim only if the host lacks
        # GNU `--check --status` support (for example BSD sha256sum on macOS).
        gnu_sha256 = False
        if shutil.which("sha256sum") is not None:
            probe = subprocess.run(
                ["sha256sum", "--check", "--status"],
                input=f"{_sha256(b'fake-gpg-key-data')}  {fixtures}/key.gpg\n",
                text=True,
                capture_output=True,
            )
            gnu_sha256 = probe.returncode == 0
        if not gnu_sha256:
            write_tool(
                "sha256sum",
                "#!/usr/bin/env python3\n"
                "import hashlib, sys\n"
                "lines = [l.strip() for l in sys.stdin.read().splitlines() if l.strip()]\n"
                "ok = bool(lines)\n"
                "for line in lines:\n"
                "    expected, path = line.split(None, 1)\n"
                "    actual = hashlib.sha256(open(path, 'rb').read()).hexdigest()\n"
                "    if actual != expected:\n"
                "        ok = False\n"
                "sys.exit(0 if ok else 1)\n",
            )

        script_path = INSTALL_SCRIPT
        if patch_digests:
            text = INSTALL_SCRIPT.read_text(encoding="utf-8")
            for key, digest in expected_digests.items():
                text, count = re.subn(
                    rf"^(\s+{key}_sha256=)[a-f0-9]{{64}}$",
                    rf"\g<1>{digest}",
                    text,
                    count=1,
                    flags=re.M,
                )
                self.assertEqual(count, 1, f"Expected to replace amd64 {key}_sha256 once")
            script_path = temp / "install-dev-tools-test.sh"
            script_path.write_text(text, encoding="utf-8")

        env = dict(
            os.environ,
            PATH=f"{bin_dir}:{os.environ['PATH']}",
            CINDY_DEV_TOOLS_ROOT=str(root),
            CINDY_OS_RELEASE_FILE=str(os_release),
        )
        return script_path, root, env, tar_log, corepack_log, cmd_log

    def test_dev_tools_installer_pins_fingerprints_digests_and_omits_ime_and_clipboard(self):
        script = INSTALL_SCRIPT.read_text(encoding="utf-8")

        # Pinned GPG primary key fingerprints for Docker and GitHub CLI APT repos.
        self.assertIn("DOCKER_GPG_FINGERPRINT=9DC858229FC7DD38854AE2D88D81803C0EBFCD88", script)
        self.assertIn("GH_GPG_FINGERPRINT=2C6106201985B60E6C7AC87323F3D4EA75716059", script)
        self.assertIn("Signed-By: /etc/apt/keyrings/cindy-docker.gpg", script)
        self.assertIn("Signed-By: /etc/apt/keyrings/cindy-github-cli.gpg", script)

        # Six verified 64-hex SHA-256 digests: Node.js, uv, mise for both amd64 and arm64.
        digests = re.findall(r"(?:node|uv|mise)_sha256=([a-f0-9]{64})", script)
        self.assertEqual(len(digests), 6)
        self.assertEqual(len(set(digests)), 6)

        # Core developer tools, Docker loopback default, and user-tool environment files.
        for expected in (
            "build-essential",
            "docker-ce",
            "docker-compose-plugin",
            "docker-buildx-plugin",
            '/etc/docker/daemon.json',
            '"ip": "127.0.0.1"',
            "systemctl enable docker.service",
            "usermod -aG docker ubuntu",
            "gh",
            "python3-venv",
            "tmux",
            "sqlite3",
            "ripgrep",
            "/usr/local/bin/uv",
            "/usr/local/bin/uvx",
            "/usr/local/bin/mise",
            "/etc/profile.d/cindy-user-tools.sh",
            "/etc/environment.d/60-cindy-user-tools.conf",
            "NPM_CONFIG_PREFIX",
        ):
            self.assertIn(expected, script)

        # Explicitly no Chinese IME or remote clipboard daemons.
        for forbidden in ("fcitx", "ibus", "rime", "pinyin", "xclip", "xsel", "wl-clipboard"):
            self.assertNotIn(forbidden, script)

    def test_both_desktop_and_host_recipes_invoke_shared_dev_tools_installer(self):
        desktop = DESKTOP_SCRIPT.read_text(encoding="utf-8")
        host = HOST_SCRIPT.read_text(encoding="utf-8")
        self.assertIn('common/install-dev-tools.sh"', desktop)
        self.assertIn('common/install-dev-tools.sh"', host)
        # Desktop session wrapper must load the user-tool env for non-login desktop apps/terminals.
        self.assertIn("/etc/profile.d/cindy-user-tools.sh", desktop)
        self.assertIn("NPM_CONFIG_PREFIX", desktop)

    def test_mismatched_download_digest_aborts_before_extraction_or_install(self):
        # First verify unmodified script directly aborts when Node download is corrupted.
        with tempfile.TemporaryDirectory() as tmp:
            script_path, root, env, tar_log, corepack_log, _ = self._build_offline_harness(
                Path(tmp), corrupt="node", patch_digests=False
            )
            res = subprocess.run(["bash", str(script_path)], env=env, capture_output=True, text=True)
            self.assertNotEqual(res.returncode, 0)
            self.assertFalse(tar_log.exists(), "tar must not run when Node digest fails")
            self.assertFalse(corepack_log.exists(), "corepack must not run when Node digest fails")
            self.assertFalse((root / "usr/local/bin/node").exists())

        # Verify each of the three verified downloads (node, uv, mise) stops on mismatch before extract/install.
        for artifact in ("node", "uv", "mise"):
            with self.subTest(corrupt=artifact), tempfile.TemporaryDirectory() as tmp:
                script_path, root, env, tar_log, corepack_log, _ = self._build_offline_harness(
                    Path(tmp), corrupt=artifact, patch_digests=True
                )
                res = subprocess.run(["bash", str(script_path)], env=env, capture_output=True, text=True)
                self.assertNotEqual(res.returncode, 0, f"Expected failure when {artifact} digest mismatches")
                if artifact == "node":
                    self.assertFalse(tar_log.exists())
                    self.assertFalse(corepack_log.exists())
                    self.assertFalse((root / "usr/local/bin/node").exists())
                elif artifact == "uv":
                    tar_lines = tar_log.read_text(encoding="utf-8").splitlines() if tar_log.exists() else []
                    self.assertEqual(len(tar_lines), 1, "Only Node tar should have run before uv mismatch")
                    self.assertFalse((root / "usr/local/bin/uv").exists())
                    self.assertFalse((root / "usr/local/bin/uvx").exists())
                elif artifact == "mise":
                    self.assertTrue((root / "usr/local/bin/uv").is_file())
                    self.assertFalse((root / "usr/local/bin/mise").exists())

    def test_offline_install_writes_docker_loopback_and_user_tool_environments(self):
        with tempfile.TemporaryDirectory() as tmp:
            temp = Path(tmp)
            script_path, root, env, _, corepack_log, cmd_log = self._build_offline_harness(
                temp, corrupt=None, patch_digests=True
            )
            res = subprocess.run(["bash", str(script_path)], env=env, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, f"stdout={res.stdout}\nstderr={res.stderr}")

            daemon_json = root / "etc/docker/daemon.json"
            self.assertTrue(daemon_json.is_file())
            self.assertEqual(json.loads(daemon_json.read_text(encoding="utf-8")), {"ip": "127.0.0.1"})
            self.assertEqual(stat.S_IMODE(daemon_json.stat().st_mode), 0o644)

            cmds = cmd_log.read_text(encoding="utf-8").splitlines()
            self.assertIn("systemctl enable docker.service", cmds)
            self.assertIn("systemctl restart docker.service", cmds)
            self.assertIn("usermod -aG docker ubuntu", cmds)

            for bin_name in ("node", "npm", "npx", "corepack", "uv", "uvx", "mise"):
                self.assertTrue((root / "usr/local/bin" / bin_name).exists() or (root / "usr/local/bin" / bin_name).is_symlink())
            self.assertIn("enable --install-directory", corepack_log.read_text(encoding="utf-8"))

            profile_sh = root / "etc/profile.d/cindy-user-tools.sh"
            envd_conf = root / "etc/environment.d/60-cindy-user-tools.conf"
            self.assertTrue(profile_sh.is_file())
            self.assertTrue(envd_conf.is_file())

            envd_text = envd_conf.read_text(encoding="utf-8")
            self.assertIn("NPM_CONFIG_PREFIX=${HOME}/.local", envd_text)
            self.assertIn("${HOME}/.local/share/mise/shims", envd_text)
            self.assertIn("${HOME}/.local/bin", envd_text)

            # Sourcing profile script twice in a non-login bash sets env cleanly without duplicate PATH entries.
            fake_home = temp / "home_ubuntu"
            fake_home.mkdir()
            probe = subprocess.run(
                [
                    "bash",
                    "-c",
                    f'. "{profile_sh}" && . "{profile_sh}" && printf "%s\\n%s\\n" "$NPM_CONFIG_PREFIX" "$PATH"',
                ],
                env={"HOME": str(fake_home), "PATH": "/usr/bin:/bin"},
                capture_output=True,
                text=True,
                check=True,
            )
            npm_prefix, out_path = probe.stdout.splitlines()
            self.assertEqual(npm_prefix, f"{fake_home}/.local")
            entries = out_path.split(":")
            self.assertEqual(entries[0], f"{fake_home}/.local/bin")
            self.assertEqual(entries[1], f"{fake_home}/.local/share/mise/shims")
            self.assertEqual(entries.count(f"{fake_home}/.local/bin"), 1)
            self.assertEqual(entries.count(f"{fake_home}/.local/share/mise/shims"), 1)


if __name__ == "__main__":
    unittest.main()
