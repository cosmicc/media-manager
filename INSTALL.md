# Install or upgrade media-manager

Run the installer on **both servers, media host first**. It installs or upgrades
media-manager and its SnapRAID maintenance integration. Future upgrades use the
same installer commands; existing settings, keys and journals are preserved.

For Trip Tracker, pause automatic cleanup before upgrading. Then follow
[backup retention enrollment](docs/backup-retention.md). No automatic export,
enrollment, database migration or schedule change is required.

Before starting: both hosts need Git, Python 3.10+ and root/sudo access.
The media host needs Docker Compose, an existing SSH server, and the existing
`sonarr` and `radarr` containers. OMV also needs Bash, util-linux (`findmnt`) and smartmontools (`smartctl`), working NFS mounts, `/usr/bin/snapraid` and an initialized SnapRAID array with
its existing configuration, parity and content metadata. The installer provides
all three guarded scripts; no external script download or manual creation is needed.
[Extra prerequisites and nonstandard setups](INSTALL_SUPPLEMENT.md#unified-installer-reference).

## Host selection

`sudo ./install.sh` selects OMV for `filer`, `omv` or `openmediavault`, and media
for `mediamanager`, `media-manager` or `media`. Matching ignores case and uses
only those exact names; other names (including FQDNs) show `1. media` / `2. omv`.
Enter the number for the server you are logged into. There is no default;
invalid input repeats the question and end-of-input cancels without installation.
Without sudo/root, the launcher prints sudo guidance and exits.

Supported installer flags pass through, for example `sudo ./install.sh --no-update`
uses the current revision. Explicit role commands remain available:
`sudo python3 install.py media` and `sudo python3 install.py omv`.

## 1. Media Docker server

```bash
git clone https://github.com/cosmicc/media-manager.git
cd media-manager
sudo ./install.sh
```

If already cloned, use that directory instead. The installer updates the checkout,
reuses your `.env` (or recovers an existing Guard container's settings), builds and
recreates Guard with the existing cleanup overrides, and prepares restricted SSH.
On first installation it asks only for missing settings and cleanup choices.
**Keep the displayed host fingerprint for the OMV step.**

## 2. OMV server

```bash
git clone https://github.com/cosmicc/media-manager.git
cd media-manager
sudo ./install.sh
```

First setup asks for the media host address, SSH port, its trusted fingerprint,
and a one-time administrator SSH login if key enrollment is needed. SSH/sudo may
ask for your password; it is never saved. No manual key copying is required.
Normal administrator SSH settings and connections remain unchanged. Each prompt
explains where to find its answer. For the fingerprint, run
`sudo ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub -E sha256` in a trusted
media-host session and paste only its `SHA256:...` value into the OMV prompt.

The installer verifies restricted access, disables the two direct guarded-script
jobs, and enables one coordinated OMV job. Sonarr/Radarr stop at 2am Eastern
(with daylight saving time). Daily sync starts at 2:01am, followed by weekly
Monday scrub. Automatic catch-up adds daily scrubs above 20% unscrubbed and
returns to weekly at 5% or less. After the normal two-host upgrade, extra scrubs
use `-p new` and may take longer on the first large backlog. Monday keeps the
registered rotation. Existing sessions keep their saved plan. Ordinary
[changes after sync](docs/maintenance.md#files-changed-after-sync) within limits
cancel only that scrub. Scheduled USB work and restoration keep their safety checks.
This is automatic after the normal two-host upgrade. No configuration or cron
changes are needed. An existing failed or interrupted hold still requires review.
qBittorrent keeps running. The bundled pre-sync checks allow any number of added
or moved files, cap removals at 100, and use saved limits for updated, copied,
restored and relocated files. The removal/update percentage guard defaults to 5%. End-of-job SMART checks hold restoration on critical or
incomplete health. The installer migrates the recognized legacy scripts into
private array registration and archives their exact originals; unknown customized
scripts require review. It never reformats, initializes parity or starts a sync.
See [guarded workflow registration and upgrade](docs/guarded-snapraid.md).
For eligible sites, follow the [automatic repair enrollment and recovery guide](docs/array-safety.md#enable-guarded-automatic-repair).
The installer also enables independent drive accessibility monitoring every
60 seconds using the existing Pushover keys; pausing the coordinated job leaves
this monitoring active. See [drive monitoring](docs/array-monitoring.md) and
[array protection and SMART](docs/array-safety.md).
**No further scheduling or installer pass is needed.**

## Optional library management

On OMV, choose **y** to enroll. The installer handles dependencies, central
PostgreSQL database creation, schema and roles, profile selection and scheduling.
Have your server hostname and trusted CA, one-time PostgreSQL provisioning login,
OMV directories, and both Arr URLs and API keys ready. Enter secrets only at
the hidden prompts. [Full setup and recovery guide](docs/library.md).

The first scan is inventory only. Starting in v5.2, the OMV installer moves
the standard library check 30 seconds past each five-minute mark. It preserves
your settings and approval state. A custom cron entry requires review.
Check status on OMV, then review and enable changes after the preview finishes.

```bash
sudo media-maintenance library-status
sudo media-maintenance library-review | less
sudo ./install.sh --enable-library
```

Type `ENABLE` only after review. Automatic changes start the following Sunday
at 06:00 Eastern or after maintenance clears. This requires a completed OMV
maintenance session. Guard's download dry run is independent of library approval.

Starting with v5.3, the OMV library worker shares inventory and playback
checks with the enrolled Music Manager reader. Upgrade both hosts as below.
No database migration, new approval or Music Manager update is required. Follow the
[broker restart steps](docs/maintenance.md#upgrade-omv-with-an-enrolled-broker).

## Upgrade during a library scan

Upgrade the media host first with `sudo ./install.sh`. On OMV, versions
before 5.4 can refuse a running scanner before fetching the new installer.
For this first upgrade, fast-forward the clean `main` checkout as its owner
before launching setup. For a root-owned OMV checkout, run these commands
in order. Each sudo command can prompt for your administrator password.

```bash
cd /opt/media-manager
sudo git pull --ff-only
sudo ./install.sh
sudo media-maintenance library-status
```

For subsequent upgrades use the normal launcher. The installer pauses
inventory at a safe boundary and requests an immediate restart with the
installed helper after success. Saved playback results are reused. A 5.2 or
5.3 worker can be interrupted only during verified inventory-only playback.
An older enabled worker must finish or yield. See [pause and restart
details](docs/library.md#installer-pause-and-restart). Do not use
`--enable-library` to resume an inventory.

## Future upgrades

For v3.0's repository and Docker rename, follow the [rename upgrade notes](docs/rename-upgrade.md).
Existing checkout directories and all saved state/configuration filenames can stay as they are.

In the existing checkout, run `sudo ./install.sh` on the media host,
then on OMV. Each command fetches current `main` and upgrades that host.
For a checkout from before v3.4, run `git pull --ff-only` as its checkout owner
once first to obtain the executable launcher. Do upgrades outside active maintenance.
OMV setup also refuses an active USB backup or independent SMART check. A busy
lock error identifies its path; wait for that operation to finish and rerun.
Never delete lock files to force an installation.

The v4.13 helpers apply the new file-count limits when they read your existing
registration. If an old limit already put sync on hold, follow the
[held-helper upgrade and retry procedure](docs/guarded-snapraid.md#repair-an-existing-failed-hold-without-restarting-apps)
with the current checkouts. To close the session and wait for the next daily
slot, see [maintenance cancellation](docs/maintenance-cancellation.md).
Normal installation can follow once the hold clears.

Version 3.7 replaces the host CLI with `media-maintenance` and migrates its
managed SSH/sudo and scheduled commands. The old executable is removed only
after successful local setup. Update any personal scripts to the new command.
Existing configuration, journal, key and lock filenames remain unchanged.

Afterward, check your existing status page. A fresh installation needs its
[authenticated Nginx proxy](INSTALL_SUPPLEMENT.md#web-status-page) configured once
if you want browser access. If you chose dry run, enable real cleanup when ready
by setting `DRY_RUN=false` in `.env` and rerunning the media installer.

For custom layouts, recovery, manual commands or uninstalling, use the
[installation supplement](INSTALL_SUPPLEMENT.md) and [maintenance reference](docs/maintenance.md).

If OMV already runs the Music Manager read broker, it can stay running while
you install v4.11. Follow the [broker upgrade and restart steps](docs/maintenance.md#upgrade-omv-with-an-enrolled-broker).

## Optional weekly media backup

Upgrade both hosts as above. On OMV, follow the [backup migration and setup
instructions](docs/media-backup.md#upgrade-both-hosts). Backups remain disabled
until explicit registration/validated migration; installation never copies or
deletes backup media. The existing Thursday phase runs after SnapRAID, with no
separate weekly timer. See the [existing-installation example](docs/media-backup-example.md).

USB power management uses the existing UUID/by-id registration and OMV fstab.
The master OMV installer installs missing disk utilities (plus the configured
alternative standby tool); it does not run disk power commands. Perform the
[explicit compatibility test](docs/media-backup-power.md#installation-migration-and-compatibility)
outside maintenance before unattended use. Monthly size/timestamp verification
runs on the Monday after the first successful Thursday backup, after SnapRAID,
with its own USB cycle and a saved backup inventory. Existing active plans retain
their original behavior; see [monthly scheduling](docs/media-backup.md#monthly-verification-on-the-following-monday).

Version 4.0 adds an independent OMV USB-status cron job. Upgrade the media host
first, then OMV with `sudo ./install.sh`, outside active maintenance. Existing
registration and backup history are preserved; do not delete state to refresh
the dashboard. Allow a minute for the first non-waking observation.

Visible-tab USB polling requires the updated app and both helpers. Upgrade media
first and then OMV outside active maintenance. The existing USB cron checks for a
viewer lease; no extra configuration, SSH keys or privileges are needed. Old
helpers fail closed until both sides are updated.
