"""Session-bound maintenance cancellation, request spooling and recovery.

HTTP only writes one bounded request beside its existing state database. The
privileged media agent relays fixed request identifiers to OMV; only OMV can
verify worker exclusion, array health and authorize original-state restoration.
"""
from contextlib import ExitStack
from datetime import date, datetime, timedelta
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import time
import uuid

REQUEST_NAME = 'maintenance-cancel-request.json'
CONTROL_FIELDS = {'revision', 'eligible', 'phase', 'request_id', 'result'}
PHASES = {'available', 'checking', 'restoring', 'complete'}


def revision(state: dict) -> str:
    """Bind browser intent to the private session and its exact saved job phases."""
    data = {key: state.get(key) for key in ('session', 'date', 'jobs', 'job_attempts', 'active')}
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def control_status(state: dict) -> dict:
    """Publish fixed cancellation state without the private session or paths."""
    cancel = state.get('cancellation', {})
    return validate_control({
        'revision': revision(state),
        'eligible': bool(state.get('active') and not state.get('restoring') and (not cancel or cancel.get('blocked'))),
        'phase': cancel.get('phase', 'available'),
        'request_id': cancel.get('request_id', state.get('cancel_refused_request', '')),
        'result': state.get('cancel_request_result', '') if state.get('active') or cancel else '',
    })


def validate_control(data: dict) -> dict:
    """Validate the public, bounded protocol independently on both hosts."""
    if (not isinstance(data, dict) or set(data) != CONTROL_FIELDS
            or not isinstance(data.get('revision'), str) or not re.fullmatch(r'[0-9a-f]{64}', data['revision'])
            or type(data.get('eligible')) is not bool or data.get('phase') not in PHASES
            or not isinstance(data.get('request_id'), str)
            or not re.fullmatch(r'(?:[0-9a-f]{32})?', data['request_id'])
            or data.get('result') not in ('', 'accepted', 'refused', 'cancelled')):
        raise ValueError('Invalid maintenance cancellation status')
    return data


def read_request(path: Path) -> dict | None:
    """Read a bounded nofollow spool entry; malformed/unsafe files never authorize work."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022 or info.st_nlink != 1:
            raise ValueError('Unsafe cancellation request file')
        raw = stream.read(1025)
    if len(raw) > 1024:
        raise ValueError('Oversized cancellation request')
    data = json.loads(raw)
    if (not isinstance(data, dict) or set(data) != {'revision', 'request_id'}
            or not isinstance(data['revision'], str) or not re.fullmatch(r'[0-9a-f]{64}', data['revision'])
            or not isinstance(data['request_id'], str) or not re.fullmatch(r'[0-9a-f]{32}', data['request_id'])):
        raise ValueError('Invalid cancellation request')
    return data


def enqueue(state_db: Path, expected: str) -> str:
    """Queue confirmed browser intent only for the currently published eligible revision."""
    from maintenance import atomic_json, read_maintenance
    marker = read_maintenance(state_db)
    control = marker.get('snapraid', {}).get('control')
    if not control:
        raise ValueError('Upgrade both helpers; maintenance cancellation is unavailable')
    validate_control(control)
    if not marker['active'] or not control['eligible'] or control['revision'] != expected:
        raise ValueError('Maintenance state changed; refresh and review it again')
    path = state_db.parent / REQUEST_NAME
    previous = read_request(path)
    if previous and previous['revision'] == expected and (
            control['result'] != 'refused' or
            control['request_id'] and previous['request_id'] != control['request_id']):
        return previous['request_id']  # Browser retries never create a second command.
    request = {'revision': expected, 'request_id': uuid.uuid4().hex}
    atomic_json(path, request, 0o600)
    return request['request_id']


def archive_session(coordinator) -> None:
    """Preserve the terminal cancelled journal before any future session replaces it."""
    from maintenance import MaintenanceError, atomic_json, private_directory
    state = coordinator.state
    if not state or state.get('disposition') != 'cancelled':
        return
    session = state.get('session')
    if not isinstance(session, str) or not re.fullmatch(r'[0-9a-f]{32}', session):
        raise MaintenanceError('Cannot archive an unidentified cancellation')
    directory = coordinator.directory / 'history'
    private_directory(directory)
    path = directory / (session + '.json')
    if path.exists() or path.is_symlink():
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077
                    or info.st_nlink != 1 or info.st_size > 1024 * 1024):
                raise MaintenanceError('Unsafe cancellation history; preserve for review')
            raw = stream.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise MaintenanceError('Oversized cancellation history; preserve for review')
            saved = json.loads(raw)
        if (not isinstance(saved, dict) or saved.get('session') != session or saved.get('disposition') != 'cancelled'
                or any(saved.get(key) != state.get(key) for key in ('jobs', 'containers', 'date'))):
            raise MaintenanceError('Conflicting cancellation history; preserve for review')
        return  # Immutable original terminal snapshot, not a rolling status file.
    atomic_json(path, state, 0o600)


def assert_workers_stopped(state: dict, *, proc_root: Path = Path('/proc')) -> None:
    """Check kernel process observations and any recorded worker identity, failing closed."""
    from maintenance import MaintenanceError
    from media_backup_control import process_alive
    from media_read_admission import is_broker_command
    ancestors = set()
    parent = os.getppid()
    for _ in range(64):
        if parent <= 1 or parent in ancestors:
            break
        ancestors.add(parent)
        try:
            parent = int((proc_root / str(parent) / 'stat').read_text().rsplit(')', 1)[1].split()[1])
        except FileNotFoundError:
            break
    names = {'rsync', 'snapraid', 'snapraid-guarded', 'snapraid-guarded-sync', 'snapraid-guarded-scrub',
             'snapraid_guarded.py', 'media-maintenance', 'torrent-guard-maintenance',
             'media_backup.py', 'media_backup_control.py', 'omv-media-backup'}
    for process in proc_root.iterdir():
        if not process.name.isdigit() or int(process.name) == os.getpid():
            continue
        try:
            with (process / 'cmdline').open('rb') as stream:
                raw = stream.read(65537)
            comm = (process / 'comm').read_text().strip()
            if int(process.name) in ancestors and comm in {'sudo', 'su', 'sh', 'bash', 'dash', 'zsh', 'sshd', 'cron', 'crond', 'systemd'}:
                continue  # The invoking shell/sudo contains our own command argv.
            if len(raw) > 65536:
                raise MaintenanceError('Cannot verify an oversized process command line')
            arguments = [os.fsdecode(value) for value in raw.split(b'\0') if value]
            if is_broker_command(arguments):
                continue  # Read receipts remain subject to the locks held by recovery.
            if any(Path(value).name in {'media-maintenance', 'torrent-guard-maintenance'} for value in arguments) and any(
                    value in {'status', 'watch-array', 'backup-observe', 'backup-status', 'backup-power-status'} for value in arguments):
                continue  # Read-only observers do not own writer exclusion.
            if comm in names or any(Path(value).name in names for value in arguments):
                raise MaintenanceError('A SnapRAID or maintenance worker remains active')
            if any(Path(value).name == 'maintenance.py' for value in arguments) and any(
                    value in ('tick', 'cancel', 'backup-run', 'backup-retry', 'backup-verify') for value in arguments):
                raise MaintenanceError('Another maintenance process remains active')
        except (FileNotFoundError, ProcessLookupError):
            continue  # Independently observed exit, never an unreadable live process.
    identity = state.get('backup_process')
    if identity is not None:
        if (not isinstance(identity, dict) or set(identity) != {'pid', 'boot', 'start'}
                or type(identity['pid']) is not int or identity['pid'] <= 0
                or not isinstance(identity['boot'], str)
                or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', identity['boot'])
                or not isinstance(identity['start'], str) or not identity['start'].isdigit()):
            raise MaintenanceError('Cannot verify the recorded USB worker identity')
        if process_alive(identity):
            raise MaintenanceError('USB worker remains active; cancellation refused')
    elif (state.get('backup_process_terminated') is False or
          state.get('jobs', {}).get('media_backup') == 'running' and not state.get('backup_process_terminated')):
        raise MaintenanceError('USB worker state is unknown; recover its identity before cancellation')


def production_health(coordinator, workflow) -> None:
    """Revalidate production topology and SMART, without requiring synchronized parity."""
    from maintenance import MaintenanceError
    from torrent_guard_array import check_smart_health
    workflow.preflight()
    workflow.status()
    if 'No error detected.' not in (workflow.status_text or ''):
        raise MaintenanceError('Production array status is incomplete or reports errors')
    config = coordinator.state.get('media_backup_config', coordinator.backup_settings)
    def verify_sources():
        if config.get('enabled'):
            from media_backup import check_sources, check_branches
            check_sources(config)
            check_branches(config)
    verify_sources()
    report = check_smart_health(str(workflow.config_target), coordinator.array_directory,
                                coordinator.state['session'], coordinator.smart_timeout,
                                preflight=workflow.preflight, pass_fds=tuple(workflow.fds))
    coordinator.state['smart_report'] = report
    coordinator.state['smart_check_pending'] = False
    coordinator.state['smart_review_required'] = bool(report['critical'] or not report['complete'])
    coordinator.save()
    if coordinator.state['smart_review_required']:
        raise MaintenanceError('Production SMART health is critical or incomplete; cancellation remains held')
    workflow.preflight()  # Health was observed on the same still-mounted array.
    verify_sources()


def verification_due(plan: dict, deferred: dict) -> str:
    """Validate a deferred Monday without changing the immutable baseline's due date."""
    original = date.fromisoformat(plan['due_date'])
    effective = date.fromisoformat(deferred.get(plan['slot'], plan['due_date']))
    if effective.weekday() != 0 or (effective - original).days < 0 or (effective - original).days % 7:
        raise ValueError('Invalid deferred verification schedule')
    return effective.isoformat()


def next_daily_date(state: dict, now: datetime) -> date:
    """Skip the cancelled date and any daily start already passed at completion."""
    from maintenance import MAINTENANCE_START_MINUTE
    passed = now.hour * 60 + now.minute >= MAINTENANCE_START_MINUTE
    next_regular = now.date() + timedelta(days=int(passed))
    return max(next_regular, date.fromisoformat(state['date']) + timedelta(days=1))


def preserve_obligations(state: dict, now: datetime) -> None:
    """Retain normal eligibility and immutable baselines, never claim skipped work succeeded."""
    if state.get('backup_weekly_slot') and state['jobs'].get('media_backup') == 'cancelled':
        state.setdefault('backup_history', {})[state['backup_weekly_slot']] = 'cancelled'
    if state['jobs'].get('media_backup') == 'cancelled':
        state['backup_result'] = 'cancelled'
    plan = state.get('monthly_verification')
    if state.get('operation') == 'verify' and plan and state['jobs'].get('media_backup') == 'cancelled':
        state['monthly_verification'] = {**plan, 'status': 'cancelled'}
        saved = dict(plan)
        saved['status'] = 'pending'
        eligible = next_daily_date(state, now)
        next_monday = eligible + timedelta(days=(0 - eligible.weekday()) % 7)
        state.setdefault('verification_deferred', {})[saved['slot']] = next_monday.isoformat()
        state.setdefault('verification_plans', {})[saved['slot']] = saved
        state.setdefault('verification_history', {})[saved['slot']] = 'pending'
    elif plan and state['jobs'].get('media_backup') == 'cancelled' and plan.get('status') != 'complete':
        # Legacy combined verification has no saved immutable manifest. Retain
        # the obligation for an actual future weekly backup/verification cycle.
        pending = {**plan, 'status': 'pending'}
        state.setdefault('deferred_combined_verification', {})[pending['slot']] = pending
        state.setdefault('verification_history', {})[pending['slot']] = 'pending'
        state['monthly_verification'] = {**plan, 'status': 'cancelled'}
    # Scrub hysteresis, thresholds and backup/verification registration are untouched.


def cancel_session(coordinator, *, request_id: str = '', now: datetime | None = None, resume: bool = False) -> None:
    """Cancel under inherited exclusion locks; a persisted intent resumes only cancellation."""
    from maintenance import MaintenanceError, ZONE, private_directory
    from media_backup_control import backup_lock, array_job_lock
    from media_backup_common import ACTIVE_LOCK_FDS
    from snapraid_guarded import Workflow, guarded_lock, LOCK
    if os.geteuid() != 0:
        raise MaintenanceError('Session cancellation must run as root on OMV')
    state = coordinator.state
    if not state:
        raise MaintenanceError('No maintenance session to cancel')
    if state.get('role') != 'omv':
        raise MaintenanceError('Only the OMV coordinator can cancel a maintenance session')
    if not isinstance(state.get('session'), str) or not re.fullmatch(r'[0-9a-f]{32}', state['session']):
        raise MaintenanceError('Cannot verify the private maintenance session identity')
    try:
        canonical_date = date.fromisoformat(state['date']).isoformat()
    except (ValueError, TypeError) as error:
        raise MaintenanceError('Cannot verify the maintenance date') from error
    if canonical_date != state['date']:
        raise MaintenanceError('Cannot verify the maintenance date')
    terminal = state.get('disposition') == 'cancelled' and not state.get('active')
    if not state.get('active') and not terminal:
        raise MaintenanceError('No active maintenance session to cancel')
    intent = state.get('cancellation')
    if intent and (not isinstance(intent, dict) or intent.get('phase') not in {'checking', 'restoring', 'complete'}
                   or not isinstance(intent.get('original_jobs'), dict)
                   or set(intent['original_jobs']) != set(state['jobs'])
                   or type(intent.get('requested_at')) not in (int, float)
                   or not math.isfinite(intent['requested_at'])
                   or not isinstance(intent.get('request_id'), str)
                   or not re.fullmatch(r'(?:[0-9a-f]{32})?', intent['request_id'])):
        raise MaintenanceError('Cancellation journal is incomplete; preserve it for review')
    if intent and intent.get('blocked'):
        if resume:
            raise MaintenanceError('Cancellation is held after failed safety checks; explicitly cancel again after review')
        intent.pop('blocked', None)
        state['cancel_request_result'] = 'accepted'
        if request_id:
            intent['request_id'] = request_id
    frozen_now = now is not None  # Isolated fixture clock; the CLI has no clock override.
    now = (now or datetime.now(ZONE)).astimezone(ZONE)
    safety_checks = True
    # The caller owns the maintenance journal lock. All other writers must remain
    # excluded through health observations, remote startup grace and final commit.
    try:
        with ExitStack() as locks:
            locks.enter_context(backup_lock())
            private_directory(coordinator.array_directory)
            locks.enter_context(array_job_lock(coordinator.array_directory))
            journal = getattr(coordinator, 'journal_fd', None)
            if journal is not None:
                ACTIVE_LOCK_FDS.add(journal)
                locks.callback(ACTIVE_LOCK_FDS.discard, journal)
            native = locks.enter_context(guarded_lock(LOCK))
            ACTIVE_LOCK_FDS.add(native)
            locks.callback(ACTIVE_LOCK_FDS.discard, native)
            assert_workers_stopped(state)
            if terminal:
                archive_session(coordinator)
                notify_cancelled(coordinator)
                return
            workflow = Workflow(status_timeout=coordinator.snapraid_status_timeout)
            locks.callback(workflow.stack.close)
            workflow.fds = sorted(ACTIVE_LOCK_FDS)
            # Keep an unresolved incident recoverable via resolve-integrity:
            # refuse a new cancellation before saving any cancellation intent.
            # Resumed cancellations must pass the same gate under these locks.
            workflow.require_no_integrity_hold()
            if not state.get('cancellation'):
                result_fields = ('job_elapsed_seconds', 'job_observed_seconds',
                                 'array_result_at', 'job_failure', 'pre_sync')
                saved_results = {key: state[key] for key in result_fields if key in state}
                state['cancellation'] = {
                    'phase': 'checking', 'requested_at': time.time(), 'request_id': request_id,
                    'original_jobs': dict(state['jobs']),
                    'original_results': json.loads(json.dumps(saved_results)),
                }
                state['cancel_request_result'] = 'accepted'
            coordinator.save()  # Intent precedes phase changes and any restoration.
            coordinator.publish_array()
            production_health(coordinator, workflow)
            assert_workers_stopped(state)
            for job, phase in state['jobs'].items():
                if phase != 'complete':
                    if phase != 'cancelled' and job in ('sync', 'scrub'):
                        state.setdefault('array_result_at', {})[job] = time.time()
                    state['jobs'][job] = 'cancelled'
            preserve_obligations(state, now)
            state['cancellation']['phase'] = 'restoring'
            state['detail'] = 'Cancelling maintenance; restoring original application states'
            coordinator.save()
            coordinator.publish_backup()
            coordinator.publish_array()
            # This fixed verb reuses the media agent's original-state restoration and
            # persisted boot/start-bound 60-second grace, with no arbitrary job control.
            safety_checks = False
            coordinator.remote('cancel_finish')
            state['cancellation']['phase'] = 'complete'
            state['disposition'] = 'cancelled'
            state['cancel_request_result'] = 'cancelled'
            state['active'] = False
            state['finished_at'] = time.time()
            completed = now if frozen_now else datetime.now(ZONE)
            preserve_obligations(state, completed)
            state['last_daily_date'] = state['date']
            state['cancelled_on'] = completed.date().isoformat()
            state['cancel_resume_date'] = next_daily_date(state, completed).isoformat()
            state['last_cancellation'] = {'date': state['date'], 'at': state['finished_at']}
            state['detail'] = 'Maintenance cancelled; original application states restored'
            coordinator.save()
            archive_session(coordinator)
            coordinator.publish_backup()
            coordinator.publish_array()
            notify_cancelled(coordinator)

    except (RuntimeError, OSError, ValueError, KeyError, TypeError):
        if safety_checks and state.get('active') and state.get('cancellation'):
            state['cancellation']['blocked'] = True
            state['cancellation']['blocked_at'] = time.time()
            state['cancel_request_result'] = 'refused'
            coordinator.save()
            coordinator.publish_array()
        raise


def notify_cancelled(coordinator) -> None:
    """Confirm restoration once, only after the matching remote finish acknowledgement."""
    coordinator.notify('maintenance_cancelled', 'Maintenance cancelled',
                       'Maintenance cancelled; original registered media application states and restart policies restored. '
                       'The startup grace is complete. Unfinished jobs were cancelled, not successful. '
                       'Normal scheduling resumes on the next eligible maintenance date.')


def poll_request(coordinator) -> bool:
    """Read one session-bound queued request before a tick can run remaining jobs."""
    state = coordinator.state
    if not state or not state.get('active'):
        return False
    response = coordinator.remote('cancel_request')
    request = response.get('cancel_request')
    if request is None:
        return False
    if (not isinstance(request, dict) or set(request) != {'revision', 'request_id'}
            or request['revision'] != revision(state)
            or not isinstance(request['request_id'], str) or not re.fullmatch(r'[0-9a-f]{32}', request['request_id'])):
        return False
    if state.get('cancel_refused_request') == request['request_id']:
        return False
    try:
        cancel_session(coordinator, request_id=request['request_id'])
    except (RuntimeError, OSError, ValueError, KeyError, TypeError):
        if not state.get('cancellation') or state['cancellation'].get('blocked'):
            state['cancel_refused_request'] = request['request_id']
            state['cancel_request_result'] = 'refused'
            coordinator.save()
        raise
    return True
