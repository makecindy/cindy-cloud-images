from __future__ import annotations

import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import dco  # noqa: E402


def _isolated_git_env(home: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = str(home / "empty-gitconfig")
    if extra:
        env.update(extra)
    return env


def _git(cwd: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    merged_env = dict(os.environ)
    merged_env.setdefault("GIT_CONFIG_NOSYSTEM", "1")
    if env:
        merged_env.update(env)
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=merged_env,
        capture_output=True,
        text=True,
        check=True,
    )


def _init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.name", "Alice Example")
    _git(path, "config", "user.email", "alice@example.com")
    _git(path, "config", "commit.gpgsign", "false")
    (path / "README.md").write_text("base\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "commit", "-s", "-m", "chore: initial commit")


class DcoHookAndCheckerTest(unittest.TestCase):
    def setUp(self):
        self._env_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._env_dir.cleanup)
        isolated = _isolated_git_env(Path(self._env_dir.name))
        self._env_patch = mock.patch.dict(os.environ, isolated, clear=True)
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
    def test_install_hook_lifecycle_and_safety_guards(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_repo(repo)
            hook_path = dco.resolve_hooks_dir(repo) / dco.HOOK_NAME
            self.assertFalse(hook_path.exists())

            # Fresh install succeeds and marks hook executable.
            self.assertEqual(dco.main(["--cwd", str(repo), "install-hook"]), 0)
            self.assertTrue(hook_path.is_file())
            self.assertTrue(dco.is_executable(hook_path))

            # Re-running restores lost execute bit cleanly.
            hook_path.chmod(0o644)
            self.assertFalse(dco.is_executable(hook_path))
            self.assertEqual(dco.main(["--cwd", str(repo), "install-hook"]), 0)
            self.assertTrue(dco.is_executable(hook_path))

            # Modified copy of our hook is refused without --force, then overwritten with --force.
            hook_path.write_text(hook_path.read_text(encoding="utf-8") + "\n# local edit\n", encoding="utf-8")
            self.assertEqual(dco.main(["--cwd", str(repo), "install-hook"]), 1)
            self.assertEqual(dco.main(["--cwd", str(repo), "install-hook", "--force"]), 0)
            self.assertEqual(
                hook_path.read_text(encoding="utf-8"),
                (REPO_ROOT / dco.HOOK_SOURCE_REL).read_text(encoding="utf-8"),
            )

            # Foreign hook is never overwritten, even with --force.
            foreign_content = "#!/bin/sh\necho custom\n"
            hook_path.write_text(foreign_content, encoding="utf-8")
            self.assertEqual(dco.main(["--cwd", str(repo), "install-hook", "--force"]), 1)
            self.assertEqual(hook_path.read_text(encoding="utf-8"), foreign_content)

    def test_prepare_commit_msg_hook_signs_commits_across_worktrees_and_skips_merges(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_repo(repo)
            self.assertEqual(dco.main(["--cwd", str(repo), "install-hook"]), 0)

            # Create a linked worktree; installing once in repo covers all worktrees.
            wt = root / "wt"
            _git(repo, "worktree", "add", "-b", "feat/demo", str(wt), "main")

            # Commit without -s gets Signed-off-by automatically.
            (wt / "a.txt").write_text("hello\n", encoding="utf-8")
            _git(wt, "add", "a.txt")
            _git(wt, "commit", "-m", "feat: add a")
            msg1 = _git(wt, "log", "-1", "--format=%B").stdout
            self.assertEqual(msg1.count("Signed-off-by: Alice Example <alice@example.com>"), 1)

            # Commit with -s does not duplicate Signed-off-by.
            (wt / "b.txt").write_text("world\n", encoding="utf-8")
            _git(wt, "add", "b.txt")
            _git(wt, "commit", "-s", "-m", "feat: add b")
            msg2 = _git(wt, "log", "-1", "--format=%B").stdout
            self.assertEqual(msg2.count("Signed-off-by: Alice Example <alice@example.com>"), 1)

            # Commit with --author signs as COMMITTER, never forging the author's sign-off.
            (wt / "c.txt").write_text("contrib\n", encoding="utf-8")
            _git(wt, "add", "c.txt")
            _git(wt, "commit", "--author", "Bob Contrib <bob@example.com>", "-m", "feat: add c")
            msg3 = _git(wt, "log", "-1", "--format=%B").stdout
            self.assertIn("Signed-off-by: Alice Example <alice@example.com>", msg3)
            self.assertNotIn("Signed-off-by: Bob Contrib <bob@example.com>", msg3)

            # Custom trailer.separators='=' must not break Signed-off-by formatting.
            _git(wt, "config", "trailer.separators", "=")
            (wt / "d.txt").write_text("sep\n", encoding="utf-8")
            _git(wt, "add", "d.txt")
            _git(wt, "commit", "-m", "feat: add d with custom separator")
            msg4 = _git(wt, "log", "-1", "--format=%B").stdout
            self.assertIn("Signed-off-by: Alice Example <alice@example.com>", msg4)
            self.assertNotIn("Signed-off-by=", msg4)

            # Local DCO checker passes on all four commits (including committer-signed --author commit).
            res = dco.check_range(wt, base="main", head="HEAD")
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["checked"], 4)

            # Merge commit is not signed by the hook and stays exempt in checker.
            (repo / "main-only.txt").write_text("main\n", encoding="utf-8")
            _git(repo, "add", "main-only.txt")
            _git(repo, "commit", "-m", "chore: advance main")
            _git(wt, "merge", "--no-ff", "main", "-m", "Merge main into feat/demo")
            merge_msg = _git(wt, "log", "-1", "--format=%B").stdout
            self.assertNotIn("Signed-off-by:", merge_msg)
            res_after_merge = dco.check_range(wt, base="main", head="HEAD")
            self.assertTrue(res_after_merge["ok"], res_after_merge)

    def test_checker_rejects_unsigned_mismatched_and_invalid_email_commits(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_repo(repo)
            _git(repo, "checkout", "-b", "feat/bad")

            # Unsigned commit fails.
            (repo / "u.txt").write_text("1\n", encoding="utf-8")
            _git(repo, "add", "u.txt")
            _git(repo, "commit", "-m", "chore: unsigned")
            res1 = dco.check_range(repo, base="main", head="HEAD")
            self.assertFalse(res1["ok"])
            self.assertEqual(len(res1["failures"]), 1)
            self.assertIn("missing Signed-off-by", res1["failures"][0]["reason"])

            # Indented or double-spaced Signed-off-by fails (matches DCO App strictness).
            (repo / "u.txt").write_text("2\n", encoding="utf-8")
            _git(repo, "add", "u.txt")
            _git(repo, "commit", "--amend", "-m", "chore: bad format\n\n  Signed-off-by: Alice Example <alice@example.com>")
            res2 = dco.check_range(repo, base="main", head="HEAD")
            self.assertFalse(res2["ok"])

            # Invalid non-FQDN email (e.g. local hostname) fails even when matching author.
            (repo / "u.txt").write_text("3\n", encoding="utf-8")
            _git(repo, "add", "u.txt")
            _git(
                repo,
                "commit",
                "--amend",
                "-s",
                "-m",
                "chore: local hostname email",
                env={
                    "GIT_AUTHOR_EMAIL": "alice@macbook-local",
                    "GIT_COMMITTER_EMAIL": "alice@macbook-local",
                },
            )
            res3 = dco.check_range(repo, base="main", head="HEAD")
            self.assertFalse(res3["ok"])
            self.assertIn("invalid sign-off email", res3["failures"][0]["reason"])

            # Mismatched sign-off fails.
            (repo / "u.txt").write_text("4\n", encoding="utf-8")
            _git(repo, "add", "u.txt")
            _git(repo, "commit", "--amend", "-m", "chore: wrong signer\n\nSigned-off-by: Mallory <mallory@example.com>")
            res4 = dco.check_range(repo, base="main", head="HEAD")
            self.assertFalse(res4["ok"])
            self.assertIn("does not match", res4["failures"][0]["reason"])

            # Properly signed commit passes.
            (repo / "u.txt").write_text("5\n", encoding="utf-8")
            _git(repo, "add", "u.txt")
            _git(repo, "commit", "--amend", "-s", "-m", "chore: properly signed")
            res5 = dco.check_range(repo, base="main", head="HEAD")
            self.assertTrue(res5["ok"], res5)

    def test_checker_honors_individual_and_third_party_remediation_commits(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_repo(repo)
            _git(repo, "checkout", "-b", "feat/remediate")

            # 1. Unsigned commit by Alice.
            (repo / "a.txt").write_text("a\n", encoding="utf-8")
            _git(repo, "add", "a.txt")
            _git(repo, "commit", "-m", "feat: unsigned by alice")
            alice_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

            # 2. Unsigned commit by Bob.
            (repo / "b.txt").write_text("b\n", encoding="utf-8")
            _git(repo, "add", "b.txt")
            _git(repo, "commit", "--author", "Bob Contrib <bob@example.com>", "-m", "feat: unsigned by bob")
            bob_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

            # Both fail initially.
            res_before = dco.check_range(repo, base="main", head="HEAD")
            self.assertFalse(res_before["ok"])
            self.assertEqual(len(res_before["failures"]), 2)

            # An unsigned remediation commit must NOT clear earlier failures.
            _git(
                repo,
                "commit",
                "--allow-empty",
                "-m",
                f"chore: unsigned remediation\n\nI, Alice Example <alice@example.com>, hereby add my Signed-off-by to this commit: {alice_sha}",
            )
            res_unsigned_rem = dco.check_range(repo, base="main", head="HEAD")
            self.assertFalse(res_unsigned_rem["ok"])
            self.assertEqual(len(res_unsigned_rem["failures"]), 3)

            # Sign the remediation commit properly with both individual and third-party remediation lines.
            _git(
                repo,
                "commit",
                "--amend",
                "--allow-empty",
                "-s",
                "-m",
                "chore: add DCO remediation",
                "-m",
                f"I, Alice Example <alice@example.com>, hereby add my Signed-off-by to this commit: {alice_sha}\n"
                f"On behalf of Bob Contrib <bob@example.com>, I, Alice Example <alice@example.com>, hereby add my Signed-off-by to this commit: {bob_sha}",
            )
            res_after = dco.check_range(repo, base="main", head="HEAD")
            self.assertTrue(res_after["ok"], res_after)
            self.assertEqual(res_after["checked"], 3)

    def test_hook_file_is_executable_in_repo(self):
        hook_src = REPO_ROOT / dco.HOOK_SOURCE_REL
        self.assertTrue(hook_src.is_file())
        self.assertTrue(bool(stat.S_IMODE(hook_src.stat().st_mode) & 0o100))


if __name__ == "__main__":
    unittest.main()
