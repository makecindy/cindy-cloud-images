"""Exercise the actual session script with a private home and a fake Secret Service."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


INSTALLER = Path(__file__).with_name("install-desktop.sh").read_text()
SESSION = INSTALLER.split("<<'SESSION'\n", 1)[1].split("\nSESSION\n", 1)[0]


class DesktopSessionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.state = self.home / ".local/state/cindy-cloud-desktop"
        self.state.mkdir(parents=True)
        self.unlock = self.state / "keyring-secret"
        self.calls = self.home / "calls"
        self.calls.touch()
        self.bin = self.home / "bin"
        self.bin.mkdir()
        self.stub("dbus-update-activation-environment", "exit 0")
        self.stub("sleep", 'echo "delay $1" >> "$HOME/calls"')
        self.stub("timeout", """
test "$1" = -k && test "$2" = 2s
shift 3
exec "$@"
""")
        self.stub("gnome-keyring-daemon", """
echo unlock >> "$HOME/calls"
echo untrusted-daemon-detail >&2
if test -f "$HOME/fail-first"; then
    rm "$HOME/fail-first"
    exit 17
fi
if test -f "$HOME/unlock-error"; then exit 17; fi
if test -f "$HOME/unavailable"; then exit 124; fi
echo 'GNOME_KEYRING_CONTROL=/run/test/keyring'
echo 'IGNORED=$(touch "$HOME/unexpected")'
""")
        self.stub("gdbus", """
echo check >> "$HOME/calls"
case "$*" in
  'call --session --dest org.freedesktop.secrets --object-path /org/freedesktop/secrets/aliases/default --method org.freedesktop.DBus.Properties.Get org.freedesktop.Secret.Collection Locked') ;;
  *) exit 5 ;;
esac
if test -f "$HOME/no-bus"; then echo untrusted-bus-detail >&2; exit 1; fi
if test -f "$HOME/status-timeout"; then exit 124; fi
if test -f "$HOME/no-default"; then
    echo 'GDBus.Error:org.freedesktop.DBus.Error.UnknownObject: untrusted-object-detail' >&2
    exit 1
fi
if test -f "$HOME/no-service"; then
    echo 'GDBus.Error:org.freedesktop.DBus.Error.ServiceUnknown: untrusted-service-detail' >&2
    exit 1
fi
if test -f "$HOME/locked"; then echo '(<true>,)'; exit 0; fi
if test -f "$HOME/bad"; then echo 'unknown'; exit 0; fi
echo '(<false>,)'
""")
        self.stub("startxfce4", """
test "$GNOME_KEYRING_CONTROL" = /run/test/keyring
echo start >> "$HOME/calls"
""")
        self.stub("openssl", 'echo generate >> "$HOME/calls"\ndd if=/dev/zero bs=64 count=1 2>/dev/null')
        # macOS ln has no -T flag. Link creation itself still has to succeed.
        self.stub("ln", 'test "$1" = -T\n/bin/ln "$2" "$3"')
        self.unlock.write_bytes(bytes(64))

    def stub(self, name, body):
        script = self.bin / name
        script.write_text("#!/bin/sh\nset -eu\n" + body + "\n")
        script.chmod(0o755)

    def session(self, expected=0, errors=None):
        result = subprocess.run(
            ["bash", "-c", SESSION],
            env={"HOME": str(self.home), "PATH": f"{self.bin}:/usr/bin:/bin"},
            capture_output=True, timeout=5,
        )
        self.assertEqual(result.returncode, expected)
        self.assertFalse((self.home / "unexpected").exists())
        self.assertEqual(result.stdout, b"")
        self.assertNotIn(b"untrusted-", result.stderr)
        if errors is not None:
            self.assertEqual(result.stderr.decode().splitlines(), errors)
        return self.calls.read_text().splitlines()

    def test_first_boot_creates_private_file_and_starts_only_after_unlock(self):
        self.unlock.unlink()
        self.assertEqual(self.session(), ["generate", "unlock", "check", "start"])
        self.assertEqual(self.unlock.stat().st_mode & 0o777, 0o600)

    def test_empty_output_from_failed_unlock_does_not_start_desktop(self):
        previous = self.unlock.stat()
        (self.home / "fail-first").touch()
        calls = self.session(errors=["cindy-cloud-desktop: keyring check failed (unlock-failed)"])
        self.assertEqual(calls, ["unlock", "delay 2", "unlock", "check", "start"])
        self.assertEqual(self.unlock.stat().st_ino, previous.st_ino)
        self.assertEqual(self.unlock.stat().st_mtime_ns, previous.st_mtime_ns)

    def test_failure_or_locked_collection_stops_instead_of_prompting(self):
        for problem, reason in {
            "unavailable": "unlock-timeout",
            "unlock-error": "unlock-failed",
            "no-bus": "session-bus-query-failed",
            "no-default": "default-collection-unavailable",
            "no-service": "secret-service-unavailable",
            "status-timeout": "status-timeout",
            "locked": "collection-locked",
            "bad": "unexpected-lock-state",
        }.items():
            with self.subTest(problem=problem):
                self.calls.write_text("")
                marker = self.home / problem
                marker.touch()
                errors = [f"cindy-cloud-desktop: keyring check failed ({reason})"] * 4
                errors.append("cindy-cloud-desktop: keyring not ready after four attempts")
                calls = self.session(78, errors=errors)
                marker.unlink()
                self.assertEqual(calls.count("unlock"), 4)
                self.assertEqual(calls.count("check"), 0 if reason.startswith("unlock-") else 4)
                self.assertNotIn("start", calls)
                self.assertNotIn("generate", calls)
        unit = INSTALLER.split("cindy-cloud-desktop.service <<'UNIT'\n", 1)[1].split("\nUNIT\n", 1)[0]
        self.assertIn("RestartPreventExitStatus=78", unit)

    def test_missing_or_empty_unlock_file_does_not_replace_restored_state(self):
        self.unlock.write_bytes(b"")
        self.assertEqual(self.session(78), [])
        self.unlock.unlink()
        keyring = self.home / ".local/share/keyrings/login.keyring"
        keyring.parent.mkdir(parents=True)
        keyring.touch()
        self.assertEqual(self.session(78), [])
        self.assertFalse(self.unlock.exists())


if __name__ == "__main__":
    unittest.main()
