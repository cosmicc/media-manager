# Cancel a maintenance session

Use cancellation when a failed or paused session should finish without executing
its remaining jobs. Cancellation does not stop a live worker, repair an unhealthy
array, change registration or delete journals. Upgrade both host helper bundles
before using it; the dashboard additionally needs the v4.7 container.

## OMV command

After checking that SnapRAID, guarded maintenance and USB backup workers have
stopped, run on **OMV**:

```bash
sudo /usr/local/sbin/media-maintenance cancel --confirm-jobs-stopped
```

A thermally paused USB worker is still active: cancellation refuses it. Use the
existing `backup-cancel` / `backup-recover` procedure first when appropriate;
never delete a lock or invent worker-exit evidence. Unreadable process state,
unknown saved worker identity, held locks, missing disks, changed mount identities,
unhealthy/incomplete SMART or changed containers retain the hold.

The coordinator acquires its journal lock plus the standalone USB, array and
compatible native guarded locks. Relevant subprocesses inherit these descriptors.
It checks live processes and any saved USB boot/PID/start identity, revalidates
registered production topology and metadata, reads parity status and collects fresh
production-disk SMART. Enabled backup sources and mergerfs branches must still
match registration. No diff, sync, scrub, copy or USB power action is executed.
An out-of-sync parity report alone does not prevent cancellation when the array
is mounted and positively healthy; its next daily sync remains due. Actual array
errors or incomplete observations never authorize restoration.
An unresolved SnapRAID repair incident or interrupted guarded sync blocks
cancellation even if current status and SMART look healthy. The coordinator
checks the private integrity records under the same exclusion locks, including
when resuming cancellation. For a newly refused cancellation, keep the apps
held and follow [guarded integrity recovery](array-safety.md#enable-guarded-automatic-repair)
before reissuing cancellation or retrying maintenance. Do not delete the ledger
or sync intent.

Only after successful checks does the existing restricted media-host agent restore
original Sonarr, Radarr and enrolled Lidarr identities, running states and restart
policies. Previously stopped applications stay stopped. Media Manager remains
suspended throughout the existing boot/start-bound **60-second startup grace**.
Both journals close as cancelled after the matching restoration acknowledgement.
Pushover confirms cancellation and restoration once; delivery is best effort.

Completed job results and timings remain unchanged. Every unfinished phase becomes
`cancelled`, never `complete`. The dashboard labels those results Cancelled and
retains the last cancelled maintenance date. Each host archives its terminal
cancelled journal privately under its existing state directory's `history/`;
subsequent sessions retain those archives, original registrations and scrub policy.
No retry command can reopen cancelled work.

## Dashboard

Cancel Maintenance appears for an active session with cancellation-capable helpers.
The dialog defaults to Keep Maintenance and requires explicit confirmation that
workers have stopped. Same-origin, source allowlist, per-process action token,
JSON/body limits and the current session/job revision protect the POST request.

HTTP writes only a bounded request beside the existing state database. The media
agent relays its fixed revision/request ID to OMV through the restricted protocol;
Guard receives no SSH keys, Docker socket, device access or extra writable mount.
OMV performs the **same cancellation transaction and safety checks** on its next
coordinator tick. Queue acceptance does not certify worker absence or restoration.
A disabled coordinator schedule leaves the request queued: use the OMV command,
or re-enable the coordinator only when appropriate. Old or changed-session requests
cannot cancel another job plan. Refused requests can be reviewed and submitted again.
Never treat browser timeouts as proof that a request was or was not accepted.

## Scheduling and obligations

The cancelled maintenance date cannot start another scheduled session. The next
regular daily 02:00 Eastern slot is allowed; cancellation after that day's 02:00
slot does not launch an immediate catch-up session. An overrun cancelled before
the following day's 02:00 can use that next regular slot.

Scrub hysteresis and thresholds remain intact. Weekly scrub/backup obligations
wait for their normal eligible dates; active daily scrub catch-up stays enabled.
An unfinished Monday monthly verification keeps its exact immutable inventory,
source backup slot and original due date, with a separate next-Monday eligibility
record. It never verifies a new inventory in place of the saved baseline. Legacy
combined after-backup verification remains owed to a future eligible weekly backup.
A cancellation never creates a successful backup or consumes a verification slot.
Missed dates otherwise retain the existing no-late-automatic-execution policy.

## Interrupted cancellation and upgrades

Intent is saved before job phases or restoration change. Once accepted, coordinator
ticks resume cancellation rather than maintenance work. Integrity, health and worker checks
are repeated under locks after interruption. A recorded failed safety check latches
a review hold: ticks do not repeatedly probe or restore; reissue the confirmed
cancel command or submit a new confirmed dashboard request after fixing the cause.
A lost remote acknowledgement does not restart already
restored apps or repeat the completed startup grace. Cancellation can also be
reissued with the CLI. An unsafe or uncertain state remains held for review.

For an existing v4.6 failed hold, update each checkout and use the documented
`--repair-held-helpers` operation **media first, then OMV**. Run cancellation on OMV
only after both bundles are current and workers have stopped. After it closes the
hold, run the normal installer to deploy the updated container/dashboard. Older
containers may keep processing suspended when they encounter new cancelled-result
fields; installing v4.7 after restoration resolves that compatibility hold.
Do not run normal application deployment during active cancellation.

Fixture tests cover locks, actual marker/journal publication, protected HTTP,
worker refusal, unhealthy arrays, obligation dates, lost acknowledgements and
Guard polling through virtual startup grace. They do not validate production
hardware, NFS or the actual array's health.
