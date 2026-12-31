<p align="right">
  <strong>English</strong> · <a href="CONTRIBUTING.zh-CN.md">简体中文</a>
</p>

# Contributing to Cindy Cloud Images

Thanks for helping improve the images behind Cindy cloud computers. This guide covers what belongs in this repository, how to check a change, and how to sign your commits.

## What belongs here

This repository holds **image recipes**: the scripts that turn a fresh Ubuntu 24.04 system into a Cindy Desktop or Host image, seal it, and prepare its first boot.

| Topic | Where it lives |
| --- | --- |
| Image recipes, first-boot scripts, sealing, the SSH access gate | This repository |
| The Cindy desktop app and Cindy Host releases | [makecindy/cindy](https://github.com/makecindy/cindy) |
| Regional image IDs, catalog, billing, guest enrollment and delivery | The deployment service, not this repository |

Never commit credentials, tenant configuration, private image identifiers, guest data, binary packages or disk images. Keep them in their release or deployment systems.

## Make a change

1. Branch from the latest `main` and keep each pull request to one clear purpose.
2. Run the local checks:

   ```sh
   make test
   ```

   They need Bash, Make, Python 3.9+ and Node.js 20+, use temporary directories, and require no cloud credentials. GitHub Actions runs the same checks.
3. If the change affects what a built image does — installers, first-boot or activation scripts, sealing, the SSH gate — also build an image on a disposable machine and cold-boot it for every edition the image supports (`cn` and `global`), following the [Cindy readiness checklist](docs/cindy-readiness.md). State in the pull request what you ran and what you did not.
4. Open the pull request with the [template](.github/PULL_REQUEST_TEMPLATE.md) and review the full diff before asking for review.

Changes to `main` go through pull requests: `main` is protected against deletion and force pushes, requires an approving review from [CODEOWNERS](.github/CODEOWNERS) (dismissed on new pushes), requires all review threads to be resolved, and requires the `DCO` and `check` (`make test`) checks to pass before merging. Repository administrators have pull-request-only bypass on `main-pr-first` (so they can merge their own pull requests, while direct pushes, force pushes, and branch deletion remain blocked).

## Sign your commits (DCO)

Every commit must carry a [Developer Certificate of Origin](https://developercertificate.org/) sign-off (full text in [`DCO`](DCO)). Commit with `git commit -s`, which appends:

```text
Signed-off-by: Your Name <your@email>
```

To avoid forgetting `-s` (for both local commits and coding agents), install the repository's local sign-off hook once:

```sh
make install-dco-hook
```

This copies [`.githooks/prepare-commit-msg`](.githooks/prepare-commit-msg) into your Git hooks directory (shared across worktrees without overwriting unrelated hooks) so every non-merge commit appends `Signed-off-by` automatically. GitHub web edits on this repository also sign off automatically (`web_commit_signoff_required`). Before pushing, you can self-check your branch locally with:

```sh
make check-dco
```

The name **and** email must match the commit's author (or committer). The line is your own statement that you have the right to submit the change; do not sign for someone else. The **DCO check** on each pull request verifies every commit; merge commits and bot commits are exempt.

### Fixing a missing sign-off

**Preferred: push a remediation commit.** You do not have to rewrite history. Push a follow-up commit whose message contains the line below verbatim, where the sha is the full 40-character sha of the commit you are signing off. The remediation commit itself must also be signed off.

```sh
git commit --allow-empty -s -m "chore: add DCO sign-off for <short sha>" \
  -m "I, Your Name <your@email>, hereby add my Signed-off-by to this commit: <full 40-char sha>"
```

The author of both commits and the name and email on that line must match exactly. To sign off someone else's commit, use:

```text
On behalf of Author Name <author@email>, I, Your Name <your@email>, hereby add my Signed-off-by to this commit: <full 40-char sha>
```

One remediation commit can carry several such lines, one per commit.

**Rewriting history** (`git commit --amend -s --no-edit` for the last commit, or `git rebase --signoff <base>` for several, then `git push --force-with-lease`) is acceptable only on a branch nobody else builds on, and it marks existing review comments outdated. Prefer the remediation commit once a pull request is under review.

## Security

Do not disclose vulnerabilities, credentials or exploitable details in public issues or pull requests. Report them privately as described in the [Cindy security policy](https://github.com/makecindy/cindy/blob/main/SECURITY.en.md).

## License

This repository is licensed under [Apache-2.0](LICENSE). Under its section 5, any contribution you intentionally submit is licensed under the same terms; no separate CLA is needed. Brand assets listed in the [README](README.md#license) are not covered by that grant.
