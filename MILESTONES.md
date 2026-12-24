# Media Manager milestones

## Trip Tracker coordination

- [ ] Upgrade the media host then OMV in an authorized idle window. Verify
  installed commands and existing schedules. Preserve holds and journals.
- [ ] With Trip Tracker 1.6.0 cleanup paused, verify free space, clocks,
  read-only mounts and [two-way contention](docs/backup-retention.md) from
  every eligible app host. Test stale approval and restart recovery on staging.
- [ ] After those checks enable coordination. Observe a complete scheduled
  cycle, continued backups, no pruning during maintenance, a clean scrub,
  application restoration and normal retention at the next approved backup.
