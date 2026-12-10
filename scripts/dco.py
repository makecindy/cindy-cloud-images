#!/usr/bin/env python3
"""Local DCO sign-off hook installer and pre-push commit checker.

The authoritative PR gate is the DCO GitHub App (configured in .github/dco.yml).
This tool provides two local safeguards using only Python 3 standard library:
  - `install-hook`: copies `.githooks/prepare-commit-msg` into the active Git
    hooks directory (shared across worktrees, preserving unrelated hooks).
  - `check`: verifies every non-merge commit in `<base>..<head>` carries a valid
    `Signed-off-by: Name <email>` matching its author or committer.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import subprocess
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK_MARKER = "cindy-dco-signoff-hook"
HOOK_NAME = "prepare-commit-msg"
HOOK_SOURCE_REL = Path(".githooks") / HOOK_NAME

FIELD_SEP = "\x1f"
RECORD_SEP = "\x1e"
LOG_FORMAT = FIELD_SEP.join(("%H", "%P", "%an", "%ae", "%cn", "%ce", "%B")) + RECORD_SEP

# Matches dcoapp/app (`/^Signed-off-by: (.*) <(.*)>\s*$/gim`): anchored at column 0,
# single space after colon, and captured name/email compared without stripping.
SIGN_OFF_RE = re.compile(r"^Signed-off-by: (.*) <(.*)>\s*$", re.IGNORECASE)

# Matches DCO App remediation lines enabled in .github/dco.yml (`individual` & `thirdParty`).
INDIVIDUAL_REMEDIATION_RE = re.compile(
    r"^I, (.*) <(.*)>, hereby add my Signed-off-by to this commit: ([0-9a-f]{40})\s*$",
    re.IGNORECASE,
)
THIRD_PARTY_REMEDIATION_RE = re.compile(
    r"^On behalf of (.*) <(.*)>, I, (.*) <(.*)>, hereby add my Signed-off-by to this commit: ([0-9a-f]{40})\s*$",
    re.IGNORECASE,
)

ATEXT = r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]"
DOMAIN_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
EMAIL_LOCAL_RE = re.compile(rf"^{ATEXT}+(?:\.{ATEXT}+)*$")
EMAIL_DOMAIN_RE = re.compile(rf"^{DOMAIN_LABEL}(?:\.{DOMAIN_LABEL})*\.[A-Za-z]{{2,}}$")

DEFAULT_BASE_CANDIDATES = ("upstream/main", "origin/main", "main")


def _run_git(args: list[str], cwd: Path) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(f"git {' '.join(args[:3])} failed: {err}")
    return proc.stdout


def resolve_hooks_dir(cwd: Path) -> Path:
    try:
        out = _run_git(["rev-parse", "--path-format=absolute", "--git-path", "hooks"], cwd).strip()
        return Path(out)
    except RuntimeError:
        raw = _run_git(["rev-parse", "--git-path", "hooks"], cwd).strip()
        path = Path(raw)
        return path if path.is_absolute() else (cwd / path).resolve()


def classify_hook(existing: str | None, expected: str) -> str:
    if existing is None:
        return "missing"
    if existing == expected:
        return "installed"
    return "modified" if HOOK_MARKER in existing else "foreign"


def is_executable(path: Path) -> bool:
    try:
        return bool(path.stat().st_mode & 0o100)
    except OSError:
        return False


def is_hook_installed(cwd: Path) -> bool:
    try:
        hook_path = resolve_hooks_dir(cwd) / HOOK_NAME
        if not hook_path.is_file():
            return False
        return is_executable(hook_path)
    except Exception:  # noqa: BLE001 - best-effort hint only
        return True


def looks_like_email(email: str) -> bool:
    value = email.strip()
    if not value or len(value) > 254 or "@" not in value:
        return False
    local_part, domain = value.rsplit("@", 1)
    if not local_part or len(local_part) > 64 or not domain or len(domain) > 254:
        return False
    if any(len(label) > 63 for label in domain.split(".")):
        return False
    return bool(EMAIL_LOCAL_RE.match(local_part) and EMAIL_DOMAIN_RE.match(domain))


def validate_commit(
    *,
    sha: str,
    parents: str,
    author_name: str,
    author_email: str,
    committer_name: str,
    committer_email: str,
    body: str,
) -> tuple[bool, str]:
    # Merge commits (>= 2 parents) are exempt from DCO.
    if len(parents.split()) >= 2:
        return True, "merge commit exempt"

    signoffs: list[tuple[str, str]] = []
    for line in body.replace("\r\n", "\n").splitlines():
        m = SIGN_OFF_RE.match(line)
        if m:
            signoffs.append((m.group(1), m.group(2)))

    if not signoffs:
        return False, "missing Signed-off-by trailer"

    expected_idents = [
        (author_name.lower(), author_email.lower()),
        (committer_name.lower(), committer_email.lower()),
    ]
    for name, email in signoffs:
        if (name.lower(), email.lower()) in expected_idents:
            if not looks_like_email(email):
                return False, f"invalid sign-off email format: <{email}>"
            return True, "ok"

    return (
        False,
        f"Signed-off-by does not match author ({author_name} <{author_email}>) "
        f"or committer ({committer_name} <{committer_email}>)",
    )


def resolve_default_base(cwd: Path) -> str:
    for candidate in DEFAULT_BASE_CANDIDATES:
        proc = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}"],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            return candidate
    raise RuntimeError(
        "Could not find a default base ref (tried upstream/main, origin/main, main); pass --base explicitly."
    )


def _extract_remediations(
    *,
    author_name: str,
    author_email: str,
    body: str,
) -> list[tuple[str, str, str]]:
    """Return `(target_sha, expected_author_name_lower, expected_author_email_lower)` claims
    from a valid signed remediation commit whose remediator matches its author."""
    claims: list[tuple[str, str, str]] = []
    rem_ident = (author_name.lower(), author_email.lower())
    for line in body.replace("\r\n", "\n").splitlines():
        m_tp = THIRD_PARTY_REMEDIATION_RE.match(line)
        if m_tp:
            orig_name, orig_email, rem_name, rem_email, target_sha = m_tp.groups()
            if (rem_name.lower(), rem_email.lower()) == rem_ident and looks_like_email(rem_email):
                claims.append((target_sha.lower(), orig_name.lower(), orig_email.lower()))
            continue
        m_ind = INDIVIDUAL_REMEDIATION_RE.match(line)
        if m_ind:
            rem_name, rem_email, target_sha = m_ind.groups()
            if (rem_name.lower(), rem_email.lower()) == rem_ident and looks_like_email(rem_email):
                claims.append((target_sha.lower(), rem_name.lower(), rem_email.lower()))
    return claims


def check_range(cwd: Path, *, base: str | None = None, head: str = "HEAD") -> dict[str, object]:
    base_ref = base or resolve_default_base(cwd)
    raw = _run_git(["log", f"--format={LOG_FORMAT}", f"{base_ref}..{head}"], cwd)
    commits: list[dict[str, str]] = []

    for rec in raw.split(RECORD_SEP):
        rec = rec.lstrip("\n")
        if not rec:
            continue
        parts = rec.split(FIELD_SEP, 6)
        if len(parts) != 7:
            continue
        sha, parents, a_name, a_email, c_name, c_email, body = parts
        commits.append(
            {
                "sha": sha,
                "parents": parents,
                "author_name": a_name,
                "author_email": a_email,
                "committer_name": c_name,
                "committer_email": c_email,
                "body": body,
            }
        )

    # First pass: validate each commit and collect remediation claims from valid signed commits.
    remediated: set[tuple[str, str, str]] = set()
    pending_failures: list[tuple[dict[str, str], str]] = []
    for commit in commits:
        ok, reason = validate_commit(
            sha=commit["sha"],
            parents=commit["parents"],
            author_name=commit["author_name"],
            author_email=commit["author_email"],
            committer_name=commit["committer_name"],
            committer_email=commit["committer_email"],
            body=commit["body"],
        )
        if ok:
            if len(commit["parents"].split()) < 2:
                remediated.update(
                    _extract_remediations(
                        author_name=commit["author_name"],
                        author_email=commit["author_email"],
                        body=commit["body"],
                    )
                )
        else:
            pending_failures.append((commit, reason))

    # Second pass: drop failures covered by a valid remediation commit in the same range.
    failures: list[dict[str, str]] = []
    for commit, reason in pending_failures:
        key = (commit["sha"].lower(), commit["author_name"].lower(), commit["author_email"].lower())
        if key in remediated:
            continue
        body = commit["body"]
        subject = body.strip().splitlines()[0] if body.strip() else "(empty message)"
        failures.append(
            {
                "sha": commit["sha"],
                "subject": subject,
                "reason": reason,
                "author": f"{commit['author_name']} <{commit['author_email']}>",
            }
        )

    return {"ok": len(failures) == 0, "base": base_ref, "head": head, "checked": len(commits), "failures": failures}


def cmd_install_hook(args: argparse.Namespace) -> int:
    cwd = Path(args.cwd).resolve()
    source_path = REPO_ROOT / HOOK_SOURCE_REL
    source = source_path.read_text(encoding="utf-8")
    hooks_dir = resolve_hooks_dir(cwd)
    hook_path = hooks_dir / HOOK_NAME
    existing = hook_path.read_text(encoding="utf-8") if hook_path.is_file() else None
    state = classify_hook(existing, source)

    if args.check:
        suffix = ", but NOT executable — Git will ignore it" if state == "installed" and not is_executable(hook_path) else ""
        labels = {
            "installed": f"installed, matching {HOOK_SOURCE_REL}{suffix}",
            "modified": "present but differs from this repo's version (older, or edited locally)",
            "missing": "not installed",
            "foreign": "a different prepare-commit-msg hook is present; not taken over",
        }
        print(f"DCO sign-off hook: {labels[state]} ({hook_path})")
        return 0

    if state == "installed":
        if not is_executable(hook_path):
            hook_path.chmod(0o755)
            print(f"Restored executable bit on {hook_path}")
            return 0
        print(f"DCO sign-off hook already up to date: {hook_path}")
        return 0

    if state == "foreign":
        print(f"A {HOOK_NAME} hook not managed by this repository already exists: {hook_path}", file=sys.stderr)
        print(
            f"Leaving it untouched. Merge {HOOK_SOURCE_REL} into it, or run `git config core.hooksPath .githooks`.",
            file=sys.stderr,
        )
        return 1

    if state == "modified" and not args.force:
        print(f"{hook_path} came from this repository but no longer matches {HOOK_SOURCE_REL}.", file=sys.stderr)
        print("Inspect the diff first, then re-run with --force to overwrite:", file=sys.stderr)
        print(f"  git diff --no-index {hook_path} {source_path}", file=sys.stderr)
        print("  python3 scripts/dco.py install-hook --force", file=sys.stderr)
        return 1

    hooks_dir.mkdir(parents=True, exist_ok=True)
    hook_path.write_text(source, encoding="utf-8")
    hook_path.chmod(0o755)
    verb = "Overwrote" if state == "modified" else "Installed"
    print(f"{verb} DCO sign-off hook: {hook_path}")
    print(f"Copied from {HOOK_SOURCE_REL}. Local `git commit` will now append Signed-off-by automatically.")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    cwd = Path(args.cwd).resolve()
    result = check_range(cwd, base=args.base, head=args.head)
    failures = result["failures"]
    assert isinstance(failures, list)
    if result["ok"]:
        print(f"DCO check passed ({result['checked']} commit(s) in {result['base']}..{result['head']}).")
        if not is_hook_installed(cwd):
            print("Tip: run `make install-dco-hook` once so every local commit signs off automatically.")
        return 0

    print(
        f"DCO check failed: {len(failures)} of {result['checked']} commit(s) in {result['base']}..{result['head']} failed:",
        file=sys.stderr,
    )
    for item in failures:
        print(f"  - {item['sha'][:10]} {item['subject']}: {item['reason']}", file=sys.stderr)
        if item["author"].endswith("[bot]@users.noreply.github.com>") or item["author"].endswith("<noreply@github.com>"):
            print("    (If this commit was authored by a real GitHub Bot account, the PR DCO App exempts it.)", file=sys.stderr)
    print(
        "\nFix without rewriting history (preferred once pushed): add a remediation commit per CONTRIBUTING.md.\n"
        "Or run `make install-dco-hook` so future commits sign off automatically.",
        file=sys.stderr,
    )
    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Local DCO hook installer and commit checker")
    parser.add_argument("--cwd", default=".", help="Git working tree directory (default: current directory)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_inst = sub.add_parser("install-hook", help="Install .githooks/prepare-commit-msg into the Git hooks directory")
    p_inst.add_argument("--check", action="store_true", help="Report hook status without modifying files")
    p_inst.add_argument("--force", action="store_true", help="Overwrite a modified copy of this repo's hook")
    p_inst.set_defaults(func=cmd_install_hook)

    p_check = sub.add_parser("check", help="Check DCO Signed-off-by trailers on commits in <base>..<head>")
    p_check.add_argument("--base", default=None, help="Base ref (default: upstream/main, origin/main, or main)")
    p_check.add_argument("--head", default="HEAD", help="Head ref (default: HEAD)")
    p_check.set_defaults(func=cmd_check)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
