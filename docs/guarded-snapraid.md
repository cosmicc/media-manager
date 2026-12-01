# Registered guarded SnapRAID workflow

Media Manager includes and installs all three commands:

- `/usr/local/sbin/snapraid-guarded` — preflight, diff, check-sync, sync or scrub.
- `/usr/local/sbin/snapraid-guarded-sync` — guarded sync.
- `/usr/local/sbin/snapraid-guarded-scrub` — guarded scrub.

The wrappers and coordinator use the repository's `snapraid_guarded.py` engine.
No externally maintained shell script is required. OMV still needs its system
SnapRAID binary, mount utilities, working shares and an **initialized** SnapRAID
configuration with existing parity/content files. Installation does not bootstrap
or reinitialize parity, format disks, alter media or start SnapRAID work.

## Installation and existing scripts

Outside active maintenance/backup/SMART work, run `sudo ./install.sh` on the media
host first, then OMV. OMV setup installs the engine, records/validates the registered
layout and installs the three wrappers before enabling the existing coordinator.

Fresh installs register the data/parity paths, logical labels, filesystem UUIDs,
mount targets, filesystem types, filesystem roots and content metadata selected by
`/etc/snapraid.conf` or the existing `snapraid_config` setting. OMV's root-owned
configuration symlink is supported: every parent directory and the regular target
must be root-owned and not group/other writable. Symlink mode 0777 is normal and
is not a target permission. The installer reads it without chmod/chown or link
replacement. Native commands receive the validated canonical target; retargeting
the alias during the workflow blocks work. Dangling/looping or non-root-owned
links and writable paths fail closed. Private registrations/helper files still
reject links. Filesystems must be
mounted read/write on separate block storage; root-filesystem fallback is refused.
XFS, ext4 and Btrfs registrations are supported. Unsupported/ambiguous or missing
mount identities fail closed. The registration is root-owned mode 0600 at
`/etc/media-manager-snapraid.json`. Repeated setup validates it rather than adopting
a replacement disk or changed topology.

For the recognized legacy five-data/one-parity XFS workflow, setup parses literal
settings without executing/sourcing shell code. It verifies the original UUIDs
against the live mounts and preserves the change limits, scrub percentage/age,
required exclusions and configuration path. It compares executable code against
the known template after normalizing comments and explicitly registered settings;
unknown/custom code and wrapper arguments require review. Existing originals are
archived by content hash under `/var/lib/torrent-guard-maintenance-array/` before
replacement. Interrupted installs can resume; archives and registration are retained.

Fresh defaults retain the previous conservative limits: added/copied/relocated
250, removed/restored 50, updated/moved 100; removed+updated must stay below 5% of
existing protected files. The denominator and exclusions match the existing array
safety policy. Scrub uses 8% and blocks older than ten days. `/recordings/` and
`/downloads/` remain required excludes. Configuration must match the exact saved
topology and nonempty metadata, with at least 1 GiB free for private operation logs.
The installer never rewrites the native SnapRAID configuration to satisfy checks.

## Why the repeated calls were removed

The old coordinator called `check-sync` (status+diff), then the shell sync repeated
status+diff. Its post-sync status was followed by another status for catch-up;
scrub then read the same parity status again. Post-scrub observations could also
be repeated for coverage/notifications.

The bundled normal combined session is now:

```text
status → diff → sync → status → diff → scrub → status
```

The gate and actual sync form one synchronous in-process transaction with stable
guarded and array/USB exclusion locks. Existing thresholds and mount identities
are revalidated at the parity-write boundary. The post-sync status both verifies
sync success and supplies the catch-up decision. While that same workflow retains
its locks, scrub can reuse verified parity status, but it still takes a **fresh
diff** to detect file changes since sync. Post-scrub status both validates completion
and measures coverage. Coverage and Pushover reuse these verified readings within
the invocation. No historical file or previous-process cache authorizes a new job.

An already synchronized array can skip the sync operation. A standalone scrub,
retry or restarted coordinator collects fresh pre-status; recovery may therefore
need extra observations. Blocked/failed/incomplete checks preserve maintenance
holds. Failed-job alerts may collect fresh status for diagnosis. These are needed
observations, not unconditional duplicate daily checks.

Every actual SnapRAID invocation retains separate `.console.log` and `.detail.log`
files in `/var/log/snapraid-guarded`. Locks are inherited by SnapRAID child processes;
a kernel-blocked child cannot outlive writer exclusion. Other clients and manual
SnapRAID commands still require operator coordination.

## Changes and recovery

Keep the registration, archived scripts, journals and lock files. Do not delete
or regenerate registration to approve a replacement disk or changed topology.
Review and update explicit identities/policy outside maintenance after verifying
the intended physical array. A failed upgrade leaves original media and archived
scripts intact; fix the reported problem and rerun the installer.

Legacy verify-only maintenance installers do not migrate the guarded workflow.
Use master setup. Explicit uninstall removes exact packaged wrappers/engine while
preserving the native array, registration and archived originals for review.
