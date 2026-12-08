<!--
Title: <type>(<scope>): <summary>, e.g. fix(desktop): keep the baked release when the first-boot download fails
type: feat · fix · docs · test · chore · refactor     scope: desktop · host · common · docs · repo
标题格式同上；正文中英文均可。
-->

## What and why

<!-- What changes for a built image or for maintainers, and why. Link related Cindy / deployment PRs. -->

## Affected images

- [ ] Desktop
- [ ] Host
- [ ] Sealing / SSH gate (both)
- [ ] Docs or repository only — no effect on built images

## Verification

- [ ] `make test` passes
- [ ] Image-affecting change: built on a disposable machine and cold-booted per the [readiness checklist](https://github.com/makecindy/cindy-cloud-images/blob/main/docs/cindy-readiness.md)
  - [ ] `cn`
  - [ ] `global`

<!-- List the commands you ran and their results. For anything not verified, say why. -->

## Risk and rollback

<!-- What could break on a new machine, and how to roll back (e.g. keep the previous image registered). Existing machines are not changed by a new image. -->

## Checklist

- [ ] Every commit is signed off (`git commit -s`); a missed sign-off is fixed with a remediation commit (see [CONTRIBUTING](https://github.com/makecindy/cindy-cloud-images/blob/main/CONTRIBUTING.md#sign-your-commits-dco))
- [ ] No credentials, tenant configuration, private image IDs, guest data, binaries or disk images
- [ ] README / docs updated if behaviour or build steps changed (English and Chinese)
