import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INSTALL_SCRIPT = ROOT / "common/install-dev-tools.sh"
DESKTOP_SCRIPT = ROOT / "desktop/install-desktop.sh"
HOST_SCRIPT = ROOT / "host/install-host-dependencies.sh"


class DevToolsInstallerTest(unittest.TestCase):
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

        # Core developer tools and Docker engine setup.
        for expected in (
            "build-essential",
            "docker-ce",
            "docker-compose-plugin",
            "docker-buildx-plugin",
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


if __name__ == "__main__":
    unittest.main()
