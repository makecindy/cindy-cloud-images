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
| **Cindy updates** | The newest official Cindy on first boot, then updates install while idle | The release baked into the image |
| **Look** | The Cindy Whisper wallpaper, dark window chrome and a bottom panel with Cindy, Chrome, Files and Terminal | — |

Every machine starts as its own. Sealing removes builder identities, SSH host
keys and cloud-init state, and refuses an image that still carries enrollment
files, keyring state or browser profiles. SSH accepts only the owner's device
keys, which Cindy on the machine maintains. Both recipes disable `ubuntu`
password login (`usermod -p '*' ubuntu`, preserving SSH key login and
passwordless sudo) and enable `ufw` by default (deny incoming, allow outgoing,
allow TCP 22) so services started on the machine stay closed until the user
opens a port with `ufw`; sealing verifies both settings.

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

Both recipes assume a fresh Ubuntu image with an `ubuntu` user and systemd. Use a trusted Cindy Linux release that supports cloud enrollment and matches the architecture and service environment of the intended guests. Obtain its SHA-256 digest from the approved release record. The image repository contains build instructions and tests. The deployment service owns region-specific image IDs, billing and single-use guest enrollment.

For the shared monthly builder, renewal checks and regional image publication, see [builder maintenance](docs/builder-maintenance.md).

## Prepare a Desktop image

Run the following **on a fresh Ubuntu 24.04 build system**. Set `DESKTOP_DEB` to the installer path and `DEB_SHA256` to its approved digest. Image preparation changes SSH configuration and installs system packages. Use an out-of-band builder management channel.

```sh
sudo bash desktop/install-desktop.sh --prepare-image "$DEB_SHA256" "$DESKTOP_DEB"
```

The installer prepares XFCE, the credential store, Ubuntu desktop language packs (`en-US`, `zh-CN`, `zh-TW`, `ja-JP`, `ko-KR`, `de-DE`, `fr-FR`, `es-ES`, `pt-BR`, `pt-PT`) and the Cindy autostart entry. It installs Google Chrome Stable from Google's signed APT repository and sets the system default for web links. Firefox remains available, alongside a text editor, PDF viewer, archive manager and basic command-line tools. Shut down the builder after installation and mount its system disk on a separate Linux machine.

On each provisioned guest:

- **Activation.** The deployment bootstrap calls `/usr/local/lib/cindy-cloud-desktop/activate` with the desired language, display size and timezone, for example `en-US 1920x1080 America/Los_Angeles`, writing session defaults and `/etc/default/locale` offline.
- **Unattended updates.** Activation also turns on Cindy's install-updates-while-idle setting unless the guest user already chose otherwise; the image installs `pkexec` and a polkit rule so the desktop user's updates install without a password prompt.
- **First boot.** Each guest installs the newest official Cindy for the baked release's region before the desktop session starts Cindy, and keeps the baked release if the download or any check fails.
- **Session.** The desktop session uses the guest user's systemd session bus.

Run the installer from a checkout so it can read [the XFCE defaults and wallpaper](desktop/appearance/README.md). New desktop profiles open with Cindy Whisper, dark window chrome and a bottom panel with Cindy, Chrome, Files and Terminal. Users can customize the appearance from XFCE Settings.

## Prepare a Host image

On the clean Ubuntu 24.04 builder, run `sudo sh host/install-host-dependencies.sh` to install the keyring, AppArmor and Chromium runtime libraries. Shut down the builder and mount its system disk on a separate Linux machine. Set `IMAGE_ROOT` to that mount, `HOST_RELEASE` to the unpacked release directory, and `INVENTORY_SHA256` to the digest of its `SHA256SUMS.json`. Match the edition (`cn` or `global`) and architecture (`x64` or `arm64`) to the release.

```sh
sudo python3 host/prepare-host-image.py "$HOST_RELEASE" \
  --root "$IMAGE_ROOT" --inventory-sha256 "$INVENTORY_SHA256" \
  --edition global --arch x64
```

The installer verifies the inventory and every listed file. It installs a root-owned release under `/opt/cindy-cloud-host/<inventory SHA-256>/` and an AppArmor profile for the exact Chromium executable in that release. A profile for a service-writable directory would give a replacement executable the same user namespace exception.

Before publishing the image, boot a disposable clone and run `sudo -u ubuntu /usr/local/lib/cindy-cloud-host/check-chromium "$INVENTORY_SHA256"`. The check requires complete dynamic linkage and the global AppArmor user namespace restriction enabled. It uses the release's Node and Playwright to open a test page with Chromium's user namespace sandbox enabled, read the rendered text, capture a screenshot, and close the browser within a deadline. See the [upgrade procedure](docs/cindy-readiness.md#host-chromium) for ordering and rollback. The deployment bootstrap enables `cindy-cloud-host.service` after provisioning enrollment material.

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

A Host running a task is not stopped unless `--force` is given. A Host already running a newer release than the one offered is left as it is and reports `already-current`: the caller can name the offered version with `--version` so the check happens before the download, and the version recorded in the release is checked again after unpacking. `--allow-downgrade` installs the older release anyway. Putting a release back requires the Host to stop first; if it will not, nothing changes and the update stays recorded for `--rollback`. A failed cleanup of old releases or backups is reported without undoing a healthy update. `--rollback` returns to the release and data from before the last update; data written since then is kept under `/var/backups/cindy-cloud-host/`. The machine keeps the current and the previous release.

`host/build-update-command.py` packs the updater and the files it uses into one self-contained shell command, within the automation agent's 64 KiB limit after Base64, so the machine downloads only the release:

```sh
python3 host/build-update-command.py --output update.sh -- \
  --archive "$HOST_ARCHIVE_URL" --archive-sha256 "$ARCHIVE_SHA256" \
  --inventory-sha256 "$INVENTORY_SHA256" --version "$HOST_VERSION" --archive-size "$ARCHIVE_SIZE"
```

With `--archive-size`, a machine without room for the archive and its unpacked copy is told before anything is downloaded, and the download stops as soon as it passes the announced size, so a wrong or oversized response cannot fill the disk.

The last line of output is `CINDY_HOST_UPDATE_RESULT {json}`; exit codes are listed in `EXIT` in `host/update-host.py`.

## Seal and verify

For either edition, seal the **powered-off image** on the separate machine. Use a fresh build disk exclusively for this operation.

```sh
sudo python3 common/seal-offline-image.py --offline-root "$IMAGE_ROOT"
```

Both images restrict sshd to `~ubuntu/.ssh/cindy-owner-authorized-keys`, which Cindy on the machine maintains for the owner's devices, and install a boot gate (`common/ssh_access_gate.py`) that holds a Cindy-written key list until Cindy has rechecked the device list. Sealing rejects known Cindy enrollment files, keyring state, browser profiles and Snap credentials. It clears builder identities, SSH host keys and cloud-init state so each new instance starts with its own identity. Unmount the sealed volume before snapshotting it. Use the [Cindy readiness checklist](docs/cindy-readiness.md) to validate disposable clones and record the release evidence.

## Repository layout

```text
desktop/   Desktop image: installer, first-boot activation and update, XFCE appearance
host/      Host image: release installer, in-place updater for delivered machines and per-instance keyring setup
common/    Shared by both images: offline sealing and the SSH access gate
docs/      Readiness checklist and builder maintenance
```

Each directory keeps its tests beside the code they cover.

## Local checks

Run `make test` with Bash, Make, Python 3.9+ and Node.js 20+ on a development machine. The tests use temporary directories and require no cloud credentials. GitHub Actions runs the same checks on Ubuntu. Full installation and guest startup are separate image acceptance steps.

## Documentation

- [Cindy readiness checklist](docs/cindy-readiness.md) (Chinese): what each image prepares, who grants which permission, and the first-boot acceptance steps.
- [Builder maintenance](docs/builder-maintenance.md) (Chinese): the shared image builder, its identity, renewal checks and regional publication.
- [Desktop appearance](desktop/appearance/README.md): the wallpaper, theme and panel defaults.

## Publication

Keep credentials, tenant configuration, private image identifiers, guest data, binary packages and disk images in their respective release or deployment systems. Review the distribution terms for any artifacts planned for publication.

## License

Except as otherwise noted, the source code in this repository is licensed under the [Apache License, Version 2.0](LICENSE). Individual source files do not carry per-file license headers; the repository-root `LICENSE` governs. See [`NOTICE`](NOTICE) for this project's copyright information.

The Cindy name, logo and wordmark, the [Cindy Whisper wallpaper](desktop/appearance/cindy-whisper.jpg) and the images under [`.github/assets/`](.github/assets/) are brand assets. They are not covered by the repository-level Apache-2.0 grant. Software that the recipes install, such as Ubuntu packages, Google Chrome and Firefox, keeps its own copyright and license terms.
