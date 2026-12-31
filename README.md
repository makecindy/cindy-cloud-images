<p align="center">
  <a href="https://cindy.app"><img src=".github/assets/hero-en.webp" width="100%" alt="CINDY Cloud Images — Cindy's OS, ready out of the box. Ubuntu 24.04 image recipes for Cindy cloud computers."></a>
</p>

<p align="center">
  <strong>English</strong> · <a href="README.zh-CN.md">简体中文</a>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-blue.svg" alt="License" /></a>
  <a href="https://github.com/makecindy/cindy-cloud-images/actions/workflows/check.yml"><img src="https://github.com/makecindy/cindy-cloud-images/actions/workflows/check.yml/badge.svg" alt="Image recipe checks" /></a>
  <img src="https://img.shields.io/badge/Ubuntu-24.04-E95420.svg?logo=ubuntu&logoColor=white" alt="Ubuntu 24.04" />
  <img src="https://img.shields.io/badge/arch-x64%20%7C%20arm64-555.svg" alt="x64 and arm64" />
</p>

<p align="center">
  <a href="https://github.com/makecindy/cindy">Cindy</a> &nbsp;·&nbsp; <a href="https://cindy.app">Website</a> &nbsp;·&nbsp; <a href="docs/cindy-readiness.md">Readiness checklist</a> &nbsp;·&nbsp; <a href="docs/builder-maintenance.md">Builder maintenance</a>
</p>

# Cindy Cloud Images

**Cindy's operating system environment, ready out of the box.** These are the
Ubuntu 24.04 image recipes behind Cindy cloud computers. A machine made from
them boots with [Cindy](https://github.com/makecindy/cindy) installed and
running, so its owner can hand it work from their own Cindy account right away.

| Image | What it runs | Where to customize it |
| --- | --- | --- |
| **Desktop** | Cindy with XFCE, an authenticated X11 display, Chrome by default and Firefox | [Desktop installer and first-boot settings](desktop/install-desktop.sh) |
| **Host** | Cindy Host as a systemd user service, with a per-instance credential store | [Host installer](host/prepare-host-image.py) and [keyring setup](host/host-keyring.sh) |

## What's in the box

| | Desktop image | Host image |
| --- | --- | --- |
| **Starts by itself** | XFCE starts Cindy at boot | A systemd user service enrolls the machine, then starts Cindy Host |
| **A computer Cindy can operate** | Its own X11 session with XTest input, clipboard tools, AT-SPI and a user D-Bus | Terminal and background tasks |
| **Browser** | Chrome Stable handles web links, Firefox is available | Installed by the task that needs one |
| **Files and development** | Thunar, Mousepad, a PDF viewer, an archive manager, Git, ripgrep, rsync, curl and jq | A Node runtime ships with the Host release |
| **Language and display** | Ten interface languages, CJK and emoji fonts, 1600 × 1000 or 1920 × 1080 | The Ubuntu base environment |
| **Region** | One image serves CN and international machines; the provisioned region's Cindy starts, and the other region's release is deleted after the first sign-in | The same |
| **Cindy updates** | The newest official Cindy on first boot, then updates install while idle | Bundled Host, with a compatibility check before a data-preserving reinstall |
| **Machine status** | CPU, memory and disk reported to the deployment every minute, also while Cindy is down or the disk is full ([below](#machine-status-reports)) | The same |
| **Look** | The Cindy Whisper wallpaper, dark window chrome and a bottom panel with Cindy, Chrome, Files and Terminal | — |

Every machine starts as its own. Sealing removes builder identities, SSH host
keys and cloud-init state, and refuses an image that still carries enrollment
files, keyring state or browser profiles. SSH accepts only the owner's device
keys, which Cindy on the machine maintains, and no certificate from any user CA
(such as the one behind Lightsail's browser SSH). Both recipes disable `ubuntu`
password login (`usermod -p '*' ubuntu`, preserving SSH key login and
passwordless sudo) and enable `ufw` by default (deny incoming, allow outgoing,
allow TCP 22) so services started on the machine stay closed until the user
opens a port with `ufw`; sealing verifies both settings.

## Machine status reports

Both recipes install `cindy-cloud-metrics.service` ([`common/cloud_metrics.py`](common/cloud_metrics.py)), a system service that runs as root apart from Cindy, so the owner and their organization can see how the machine is doing and why Cindy may have stopped. Every minute it samples CPU (busy, I/O wait and hypervisor steal), memory and swap, the root filesystem's space and inodes, load, uptime and whether Cindy's processes run, and how much memory they hold. It only reads `/proc` and the filesystem's counters; samples wait in memory (up to three hours while the deployment cannot be reached) and leave over HTTPS, so a full disk does not stop it. It runs at low priority, capped at 10% of a CPU and 64 MiB.

The service waits until the deployment writes `/etc/cindy-cloud/metrics.json` (`endpoint`, `requestId`, `identity`) while provisioning the machine or updating its Host, so builders and unprovisioned images never report. Each report is signed with an Ed25519 key the deployment knows: on Tencent Lighthouse (`instance-key`) the key the guest bootstrap created in `/etc/cindy-cloud/instance-key.pem`; on AWS Lightsail (`aws-iid`), which has no such key, one the service creates once in `/var/lib/cindy-cloud-metrics` (root only) and binds with the instance identity document AWS signs when the deployment asks (HTTP 428). The signed statement is `cindy-metrics-v1`, the kind (`metrics` or `key`), the order, the timestamp and the body's SHA-256, one per line. `sudo /usr/local/lib/cindy-cloud-metrics/agent sample` prints one sample.

## From a clean Ubuntu to a ready machine

```mermaid
flowchart LR
  base["Fresh Ubuntu 24.04"] --> recipe["Run the Desktop<br>or Host recipe"]
  recipe --> seal["Power off and<br>seal offline"]
  seal --> verify["Validate<br>disposable clones"]
  verify --> publish["Publish<br>the image"]
  publish --> boot["New machine:<br>first boot"]
  boot --> ready["Owner connects<br>from their Cindy"]
```

Both recipes assume a fresh Ubuntu image with an `ubuntu` user and systemd. Each image carries the trusted Cindy Linux releases of **both** regions, China (`cn`) and international (`global`), which must support cloud enrollment and match the architecture and service environment of the intended guests. Obtain each release's SHA-256 digest from its approved release record. The image repository contains build instructions and tests. The deployment service owns image IDs, billing and single-use guest enrollment, and tells each machine its region.

## Region file

One image serves both CN and international deployments. The deployment chooses the region per machine by writing `/etc/cindy-cloud/region` before activation (Desktop) or before enabling the Host service:

| | |
| --- | --- |
| Path | `/etc/cindy-cloud/region`, a regular file (not a symbolic link) in a directory that is not a link |
| Owner and mode | `root:root`, `0444` |
| Content | exactly `cn` or `global`, optionally followed by one newline. The deployment writes non-CN machines with `(umask 222;printf global>/etc/cindy-cloud/region)` |
| Missing file | `cn`, so CN deployments that do not write the file keep working |
| Anything else | Cindy does not start, and a message names the problem. The other region is never used instead |

Both images read the file with the same reader, [`common/region.sh`](common/region.sh), installed as `/usr/local/lib/cindy-cloud/region`. The file comes only from provisioning: sealing refuses an image that contains it.

### Restoring an existing Host profile

Keep `host/restore_host.py` next to `prepare-host-image.py`. The image builder checks the migration history through 0183 in both editions. The delivery service pins the guard separately so it also works with existing x64 images. It checks applied SQLite history and the runtime manifest as ubuntu before the original system is released and again before starting the replacement. An incompatible image can use a verified, edition-specific Host archive without an active Device Link. If neither version can safely open the database, the restore waits for a retry with the backup intact. New purchases and clean installs keep the bundled version.

On older images where the systemd user unit names the Host release directly, the restore guard reloads the running ubuntu user manager before reporting success. A retry repeats this step even if the new file is already on disk. If the user manager has not started, it will read the new unit on startup. The regional launcher keeps the same unit and needs no reload.

### Removing the unused region's release

A machine only ever runs its provisioned region's Cindy. To give the user back the disk space, it deletes the other region's release once Cindy has signed in on it for the first time: `~ubuntu/.local/opt/cindy-<other>` on a Desktop, `/opt/cindy-cloud-host/<digest>` on a Host.

- **When.** `cindy-cloud-remove-unselected.timer` runs two minutes after boot and every two minutes after that. Its service runs `/usr/local/lib/cindy-cloud/remove-unselected` ([`common/remove-unselected.py`](common/remove-unselected.py)) as root. Cindy names its sign-in marker after the machine's enrollment request, so a path unit cannot watch for it.
- **Only after sign-in.** It acts only when the region file is valid, the provisioned region's release is present, and Cindy has written its sign-in marker. The marker is `~ubuntu/.local/state/cindy-cloud/<requestId>/signed-in`, containing the `membershipId` from `/etc/cindy-cloud/enrollment.json`. Before that, or with an invalid region file, both releases stay, so provisioning can still correct the region.
- **Only the other release.** It removes only the other region's release directory, without following links: as `ubuntu` on a Desktop, as root on a Host. The kept release, `~/.config/Cindy*` and all other user data are never touched.
- **Never in the way.** The units are independent of Cindy's, and the service always exits successfully. A failed removal is logged in the journal (`journalctl -u cindy-cloud-remove-unselected`) and retried on the next run. When it is done, it writes `/var/lib/cindy-cloud/unselected-removed` and stops, so later boots do nothing.

Sealing requires this removal to be installed for both of the image's releases. It deletes `unselected-removed`, so every clone keeps both releases until its own first sign-in.

For the shared monthly builder, renewal checks and regional image publication, see [builder maintenance](docs/builder-maintenance.md).

## Prepare a Desktop image

Run the following **on a fresh Ubuntu 24.04 build system**. Set `CN_DEB` and `GLOBAL_DEB` to the official `.deb` of each region, and `CN_SHA256` and `GLOBAL_SHA256` to their approved digests. Image preparation changes SSH configuration and installs system packages. Use an out-of-band builder management channel.

```sh
sudo bash desktop/install-desktop.sh --prepare-image "$CN_SHA256" "$GLOBAL_SHA256" "$CN_DEB" "$GLOBAL_DEB"
```

Without the two package paths, the installer downloads each region's current release from its CDN (`hotfix.cindy.com.cn` and `hotfix.cindy.app`, `manifest-linux-<arch>.json`) and refuses one whose digest differs from the given digest. Each package is checked against its digest and its packaged build identity, then installed **as the `ubuntu` user** with the release's own `install-user.sh`, into `~ubuntu/.local/opt/cindy-cn` and `~ubuntu/.local/opt/cindy-global`. This is Cindy's per-user layout, which updates itself without `pkexec`; no Cindy system package is installed. The libraries the packages declare come from APT, and an AppArmor profile lets Cindy under those two prefixes create the user namespace its Electron sandbox needs on Ubuntu 24.04.

Development (`cindydev`) builds are not accepted by the user installer. `--prepare-dev-image DEV_SHA256 DEV_DEB` keeps the previous single system-package flow for them, including `pkexec` and the polkit rule its updater needs. Such an image ignores the region file and installs no update at first boot.

The installer prepares XFCE, the credential store, Ubuntu desktop language packs (`en-US`, `zh-CN`, `zh-TW`, `ja-JP`, `ko-KR`, `de-DE`, `fr-FR`, `es-ES`, `pt-BR`, `pt-PT`) and the Cindy autostart entry. It installs Google Chrome Stable from Google's signed APT repository and sets the system default for web links. Firefox remains available, alongside a text editor, PDF viewer, archive manager and basic command-line tools. Shut down the builder after installation and mount its system disk on a separate Linux machine.

On each provisioned guest:

- **Activation.** The deployment bootstrap writes the region file, then calls `/usr/local/lib/cindy-cloud-desktop/activate` with the desired language, display size and timezone, for example `en-US 1920x1080 America/Los_Angeles`, writing session defaults and `/etc/default/locale` offline.
- **Region.** Activation selects the provisioned region's installation. It registers that installation's menu entry and `cindy://` links, and points the XFCE autostart entry and panel launcher at it. The other installation is never launched, and is deleted after Cindy's first sign-in ([see above](#removing-the-unused-regions-release)). For an invalid region file activation starts neither Cindy nor the desktop session, and exits with status 1. A later activation with a corrected region file still runs the first-boot update.
- **Unattended updates.** Activation also turns on Cindy's install-updates-while-idle setting unless the guest user already chose otherwise (`~/.config/Cindy` for `cn`, `~/.config/CindyGlobal` for `global`). User installations update themselves without a password prompt.
- **No first-launch questions.** Nobody can connect to a cloud desktop before Cindy has linked the device, so a dialog at startup would strand it. Activation writes the default Claude Code and Codex folder (`managed-engine-root.json` in the same directory) unless one was already chosen; the owner can change it later in Cindy's settings.
- **Keeping Cindy running.** The session opens Cindy once, and nobody can reach a cloud desktop to open it again. So each session sets up the user service `cindy-keepalive.service` from the installed release (`resources/linux/cloud-keepalive.sh`). It checks once a minute, starts Cindy again after it stops, and returns to the previous release when a new one never starts and has not opened its database. Releases without that script run as before. Cindy also sets the service up itself, which covers machines started from older images. `systemctl --user disable --now cindy-keepalive.service` turns it off for good.
- **First boot.** After selecting the region, activation starts `cindy-cloud-desktop-update.service`. It installs the newest official Cindy of that region, from that region's CDN, through the kept installation's `install-user.sh`, before the desktop session starts Cindy. First it installs, through APT, the libraries the new package declares. When the installed release is current it installs nothing. It keeps the baked release if the download, a library or any check fails.
- **Session.** The desktop session uses the guest user's systemd session bus. Before starting XFCE, the session checks that the default keyring is unlocked. Each failed check logs only a failure category. Every retry first ends the user's running keyring daemons, because `--unlock` starts another daemon instead of unlocking the one that already answers on the bus. After four failed attempts, the service stops with exit code 78. A restored login keyring needs its original unlock file.

Run the installer from a checkout so it can read [the XFCE defaults and wallpaper](desktop/appearance/README.md). New desktop profiles open with Cindy Whisper, dark window chrome and a bottom panel with Cindy, Chrome, Files and Terminal. Users can customize the appearance from XFCE Settings.

## Prepare a Host image

On the clean Ubuntu 24.04 builder, run `sudo sh host/install-host-dependencies.sh` to install the keyring, AppArmor, Python 3 and Chromium runtime libraries. Shut down the builder and mount its system disk on a separate Linux machine. Set `IMAGE_ROOT` to that mount, `CN_RELEASE` and `GLOBAL_RELEASE` to the unpacked release directory of each edition, and `CN_INVENTORY_SHA256` and `GLOBAL_INVENTORY_SHA256` to the digest of each one's `SHA256SUMS.json`. Both releases must match the architecture (`x64` or `arm64`).

```sh
sudo python3 host/prepare-host-image.py --root "$IMAGE_ROOT" --arch x64 \
  --cn-release "$CN_RELEASE" --cn-inventory-sha256 "$CN_INVENTORY_SHA256" \
  --global-release "$GLOBAL_RELEASE" --global-inventory-sha256 "$GLOBAL_INVENTORY_SHA256"
```

The installer verifies both inventories and every listed file, and each release's edition and architecture, before installing both side by side under `/opt/cindy-cloud-host/<digest>`. It installs a root-owned AppArmor profile for the exact Chromium executable in each release; a profile for a service-writable directory would give a replacement executable the same user namespace exception. The service runs `/usr/local/lib/cindy-cloud-host/run`, a root-owned script that maps each region to its release. At each start it reads the region file and runs that release's `cindy-host login --cloud-guest --region=<region>`, then `cindy-host serve`. With an invalid region file it exits non-zero, so the unit fails. Selection installs nothing at boot. After Host's first sign-in, the other region's release is deleted ([see above](#removing-the-unused-regions-release)). Running the installer from a copy outside the repository needs `ssh_access_gate.py`, `cloud_metrics.py`, `region.sh`, `unselected_release.py` and `remove-unselected.py` beside it. The deployment bootstrap writes the region file and enables `cindy-cloud-host.service` for the guest after provisioning its enrollment material.

Before publishing the image, boot disposable clones for both regions and run `sudo -u ubuntu /usr/local/lib/cindy-cloud-host/check-chromium "$CN_INVENTORY_SHA256"` or `"$GLOBAL_INVENTORY_SHA256"` on the corresponding clone. The check requires complete dynamic linkage and the global AppArmor user namespace restriction enabled. It uses each release's Node and Playwright to open a test page with Chromium's user namespace sandbox enabled, read the rendered text, capture a screenshot, and close the browser within a deadline. See the [upgrade procedure](docs/cindy-readiness.md#host-chromium) for ordering and rollback.

The provisioner passes the name chosen when the machine was created to the deployment bootstrap. **Before enabling the Host user service** on the new machine, run:

```sh
sudo /usr/local/lib/cindy-cloud-host/set-device-name --name="$PROVISIONED_DEVICE_NAME"
```

The writer removes control characters, limits the name to the 64 code units accepted by Agent-Net enrollment, and atomically writes `/etc/cindy-cloud-host/device-name.env` using systemd EnvironmentFile syntax. The user unit reads this optional file. An empty name creates no file, leaving Host's existing `CINDY_HOST_DEVICE_NAME` or `hostname · Cindy Host` fallback. A name the owner set manually in device settings takes precedence over the Host-reported default. The per-machine file must never be sealed into a golden image; sealing rejects it. Existing guests are not renamed by a new image and require a separate per-machine change if their name should change.

This recipe does not fetch cloud metadata. On a tested lightweight cloud instance, the instance-name metadata endpoint returned a machine-generated identifier rather than the name chosen at provisioning. Metadata could become an optional source for a provider that demonstrably preserves the chosen name. Cindy Host itself does not call metadata endpoints.

## Update a delivered Host

A delivered Host can move to a new release without reinstalling or losing data. When the owner asks for an update from their own Cindy, the delivery service runs `host/update-host.py` as root on that machine through the cloud provider's automation agent:

1. Download the release, check the archive digest and every file in its inventory, and install the release next to the running one.
2. Install what the release needs from the image: system packages the recipe lists but an older image lacks (planned first and installed with the dependency upgrades APT needs for them, which the result lists; never when the plan removes a package), the Chromium AppArmor profile, helper scripts, owner-only sshd settings and the SSH access gate. Then run the sandboxed Chromium check as the service user. Up to here the running Host is untouched.
3. Record the update, then stop the Host, back up `~/.config/CindyHost` (refused if it is a link), point the service at the new release and start it. From here on an interrupted update can always be undone with `--rollback`; before the backup is complete that only restarts the previous release, leaving the data alone.
4. Keep it only if the service stays up, its runtime is ready and it is back online on Device Link; otherwise restore the previous release and the backed-up data.

A Host running a task is not stopped unless `--force` is given. The updater looks for task processes in the Host service and also asks the Host itself (releases since 0.1.166 can answer), so a task that runs on another device, with no process here, counts too.

An update the delivery service starts by itself, with nobody asking for it, passes `--unattended`: it goes ahead only when the Host answers that it is online and idle, asked once before the download and again before the switch. A Host that is signed out, offline or not answering is left alone with the result `not-ready`: a new release has to come back online on Device Link to be kept, so one that was not online would be put back for nothing. A release before 0.1.166 also ends as `not-ready`: it cannot say whether it runs a task, and one whose engine runs on another device shows no process here. The owner has to ask for its next update. It cannot be combined with `--force`.

A Host already running a newer release than the one offered is left as it is and reports `already-current`: the caller can name the offered version with `--version` so the check happens before the download, and the version recorded in the release is checked again after unpacking. `--allow-downgrade` installs the older release anyway. Putting a release back requires the Host to stop first; if it will not, nothing changes and the update stays recorded for `--rollback`. A failed cleanup of old releases or backups is reported without undoing a healthy update. `--rollback` returns to the release and data from before the last update; data written since then is kept under `/var/backups/cindy-cloud-host/`. The machine keeps the current and the previous release.

`host/build-update-command.py` packs the updater and the files it uses into one self-contained shell command, within the automation agent's 64 KiB limit after Base64, so the machine downloads only the release:

```sh
python3 host/build-update-command.py --output update.sh -- \
  --archive "$HOST_ARCHIVE_URL" --archive-sha256 "$ARCHIVE_SHA256" \
  --inventory-sha256 "$INVENTORY_SHA256" --version "$HOST_VERSION" --archive-size "$ARCHIVE_SIZE"
```

With `--archive-size`, a machine without room for the archive and its unpacked copy is told before anything is downloaded, and the download stops as soon as it passes the announced size, so a wrong or oversized response cannot fill the disk.

Every run except `--rollback` also installs or refreshes the [machine status reports](#machine-status-reports) and writes the deployment's `--metrics-config`, whatever becomes of the Host update: they never stop the Host, so a busy or already current Host gets them too. The outcome is reported under `metrics` and never changes the update's result: `installed` when new code or a new unit was put in place and the service restarted, `current` when nothing changed (the service is only started if it was not running, so the samples it holds while the deployment is unreachable are kept; it rereads `metrics.json` every minute), `masked` when an administrator masked `cindy-cloud-metrics.service`, which is then left alone, or `failed: …`.

The last line of output is `CINDY_HOST_UPDATE_RESULT {json}`; exit codes are listed in `EXIT` in `host/update-host.py`.

## Seal and verify

For either image, seal the **powered-off image** on the separate machine. Use a fresh build disk exclusively for this operation.

```sh
sudo python3 common/seal-offline-image.py --offline-root "$IMAGE_ROOT"
```

Both images restrict sshd to `~ubuntu/.ssh/cindy-owner-authorized-keys`, which Cindy on the machine maintains for the owner's devices, with `TrustedUserCAKeys none` so no cloud's user CA can sign its way in, and install a boot gate (`common/ssh_access_gate.py`) that holds a Cindy-written key list until Cindy has rechecked the device list. Sealing rejects an image whose sshd settings would accept more than the owner's keys, known Cindy enrollment files (including `metrics.json`), keyring state, browser profiles, Snap credentials and a region file, an image without the enabled machine status service, and one with anything in `/var/lib/cindy-cloud-metrics`, where a machine keeps its signing key. A Desktop image must contain both user installations (`cindy-cn` and `cindy-global`) with matching markers and build identities, holding nothing but release files, and no registered Cindy menu entry. A Host image's service must choose between a `cn` and a `global` release. Both images must remove the unused release only after the first sign-in. Sealing clears builder identities, SSH host keys and cloud-init state so each new instance starts with its own identity. Unmount the sealed volume before snapshotting it. Use the [Cindy readiness checklist](docs/cindy-readiness.md) to validate disposable clones and record the release evidence.

### Clouds without a rescue system (AWS Lightsail)

A Lightsail system disk can be neither detached nor reached from a rescue system, so there is no separate machine to seal it on. Seal the builder in its own next boot instead. Keep the checkout and downloads under `/tmp`, `/var/tmp`, `/root` or `/home/ubuntu`, prepare the image on the builder (for a Host image, run `prepare-host-image.py` with `--root` on a bind mount of `/`), then arm the seal and reboot:

```sh
sudo python3 common/seal-on-next-boot.py --remove /tmp/cindy-cloud-images --remove /tmp/cindy-release
sudo reboot
```

Early in that boot, after the random seed is refreshed and before cloud-init, networking or any session starts, a one-shot unit removes itself and the listed leftovers, bind-mounts the root filesystem on a mount point of its own, runs `seal-offline-image.py` there, and powers off without stopping services. Snapshot the stopped instance. If sealing refuses the image, the builder boots normally and `/var/lib/cindy-cloud-seal-refused` gives the reason. The prepared sshd accepts only the owner key list, so the unit copies the builder's own `authorized_keys` into `~ubuntu/.ssh/cindy-owner-authorized-keys` to let you back in; delete that file after fixing the image, before arming again. See [builder maintenance](docs/builder-maintenance.md#aws-lightsail) for the AWS steps.

## Repository layout

```text
desktop/    Desktop image: installer, first-boot activation and update, XFCE appearance
host/       Host image: release installer, in-place updater for delivered machines and per-instance keyring setup
common/     Shared by both images: offline sealing (or sealing in the builder's next boot), the SSH access gate, the region reader, the unused region's removal and the machine status reports
automation/ Automated image builds: official dual-region manifest resolver/verifier, on-builder prepare script, Tencent Lighthouse / AWS Lightsail orchestrators, and the boot test an image must pass before it rolls out
scripts/    Local contributor helpers (DCO hook installer and commit checker)
docs/       Readiness checklist, builder maintenance and automated image build ops guide
```

Each directory keeps its tests beside the code they cover.

## Local checks

Run `make test` with Bash, Make, Python 3.9+ and Node.js 20+ on a development machine. The tests use temporary directories and require no cloud credentials. GitHub Actions runs the same checks on Ubuntu. Full installation and guest startup are separate image acceptance steps.

## Documentation

- [Cindy readiness checklist](docs/cindy-readiness.md) (Chinese): what each image prepares, who grants which permission, and the first-boot acceptance steps.
- [Automated image builds](docs/automated-image-builds.md) (Chinese): scheduled GitHub Actions workflow (`.github/workflows/build-images.yml`), required builder-machine credentials/IAM permissions, and ops setup.
- [Builder maintenance](docs/builder-maintenance.md) (Chinese): the shared image builder, its identity, renewal checks and regional publication.
- [Desktop appearance](desktop/appearance/README.md): the wallpaper, theme and panel defaults.
- [Contributing](CONTRIBUTING.md): what belongs here, how to check a change, and how to sign commits (DCO).

## Publication

Keep credentials, tenant configuration, private image identifiers, guest data, binary packages and disk images in their respective release or deployment systems. Review the distribution terms for any artifacts planned for publication.

## License

Except as otherwise noted, the source code in this repository is licensed under the [Apache License, Version 2.0](LICENSE). Individual source files do not carry per-file license headers; the repository-root `LICENSE` governs. See [`NOTICE`](NOTICE) for this project's copyright information.

The Cindy name, logo and wordmark, the [Cindy Whisper wallpaper](desktop/appearance/cindy-whisper.jpg) and the images under [`.github/assets/`](.github/assets/) are brand assets. They are not covered by the repository-level Apache-2.0 grant. Software that the recipes install, such as Ubuntu packages, Google Chrome and Firefox, keeps its own copyright and license terms.
