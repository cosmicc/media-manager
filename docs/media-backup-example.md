# Existing-installation example

These illustrative values describe an existing OMV setup, not application defaults.
Replace the example UUID and disk alias with your verified registrations; never
copy example identities into a live configuration.
Migration reads the live standalone configuration and preserves all registered
source identities and all five physical mergerfs data filesystem registrations.
Do not replace those records with an empty example object or invented identities.

After upgrading the media host and then OMV outside active maintenance, migrate
on **OMV** with the verified existing physical device override:

```bash
sudo /usr/local/sbin/torrent-guard-maintenance backup-migrate --confirm --enable-backup \
  --smart-device /dev/disk/by-id/usb-VENDOR_MODEL_SERIAL-0:0 \
  --smart-device-type sat
```

This validates the Seagate whole disk against the filesystem parent. It does not
hardcode its serial, reset its counters or assume that a device name is identity.
It previews and validates SMART before enabling Thursday. It does not start a
backup, reformat XFS or move existing media. If SMART fails due to a preserved
counter incident, review the exact missing/increasing fields and hardware reports
before acknowledging a new baseline; do not clear history to make migration pass.

The resulting `media_backup` section should retain the existing registration maps
and include these policy values. This is a **partial example to compare with the
migrated configuration**, not a replacement for the whole OMV configuration:

```json
{
  "enabled": true,
  "weekday": "thursday",
  "sources": {
    "movies": "/export/video/movies",
    "tv_shows": "/export/video/tv_shows"
  },
  "mergerfs_pool": "/srv/mergerfs/storage",
  "backup_mount": "/srv/dev-disk-by-uuid-11111111-2222-3333-4444-555555555555",
  "backup_uuid": "11111111-2222-3333-4444-555555555555",
  "layout": "root-v1",
  "reserve_gib": 50,
  "scratch_gib": 1,
  "delete_stale": true,
  "max_stale_percent": 15,
  "allow_tv_eviction_for_movies": true,
  "verify_new_files": false,
  "smart": true,
  "smart_required": true,
  "smart_device": "/dev/disk/by-id/usb-VENDOR_MODEL_SERIAL-0:0",
  "smart_device_type": "sat",
  "smart_poll_seconds": 300,
  "temperature_warn_c": 45,
  "temperature_pause_c": 55,
  "temperature_resume_below_c": 45,
  "temperature_abort_c": 60,
  "max_thermal_pause_seconds": 3600,
  "transfer_stall_seconds": 900,
  "bandwidth_mib_per_second": 0,
  "daily_health_enabled": true,
  "daily_health_time": "07:00",
  "progress_interval_seconds": 10,
  "mount_check_seconds": 30,
  "power_management": {
    "enabled": true,
    "method": "smartctl",
    "unmount_after_use": true,
    "mount_before_use": true,
    "standby_after_backup": true,
    "standby_after_verification": true,
    "standby_after_failure": true,
    "standby_timeout_minutes": 30,
    "daily_smart_allow_wake": false,
    "backup_allow_wake": true,
    "verification_allow_wake": true,
    "manual_smart_allow_wake": true,
    "spinup_seconds": 30,
    "command_timeout_seconds": 30
  },
  "monthly_verification": {"enabled": true, "full_checksums": false}
}
```

Preserve `source_mounts`, `required_mounts`, all existing SSH settings, production
array policy and valid Pushover credentials. Keep the combined JSON root-owned
mode 0600. The backup remains `movies/`, `tv_shows/`, `.omv-media-backup/` on the
existing 24 TB XFS USB filesystem; do not add it to mergerfs or SnapRAID.

Check before unattended use:

```bash
sudo /usr/local/sbin/torrent-guard-maintenance backup-preview
sudo /usr/local/sbin/torrent-guard-maintenance backup-health
sudo /usr/local/sbin/torrent-guard-maintenance backup-notify-test
sudo /usr/local/sbin/torrent-guard-maintenance backup-status
```

Use the [main guide](media-backup.md) for coordinated manual runs, cancellation,
explicit retries, legacy service removal, rollback and disaster recovery.

Power settings use the verified by-id alias and `sat` type above. Follow
[explicit power compatibility testing](media-backup-power.md#installation-migration-and-compatibility)
before unattended use. Migration itself does not spin down or unmount the USB.
