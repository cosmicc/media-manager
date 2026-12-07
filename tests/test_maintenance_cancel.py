"""Real journals, exclusion locks, remote restoration and cancellation recovery."""
from contextlib import ExitStack
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import maintenance
import maintenance_cancel as cancel
import media_backup_control as backup
import snapraid_guarded as guarded
import test_bundled_snapraid as guarded_fixtures
import test_maintenance_remote as remote_fixtures


_REAL_WORKFLOW = guarded.Workflow


def workflow_with_real_integrity_reader(**kwargs):
    """Use the production ledger readers without probing registered devices."""
    workflow = object.__new__(_REAL_WORKFLOW)
    workflow.stack = ExitStack()
    return workflow


class CancellationTests(unittest.TestCase):
    """Reuse two-host Docker/SSH fixtures, with real OS locks and private journals."""

    docker = remote_fixtures.RemoteMaintenanceTests.docker
    process = remote_fixtures.RemoteMaintenanceTests.process
    at = remote_fixtures.RemoteMaintenanceTests.at

    def setUp(self):
        remote_fixtures.RemoteMaintenanceTests.setUp(self)
        self.native = self.root / 'native.lock'
        self.backup_lock = self.root / 'backup.lock'
        self.health_calls = 0
        real_fstat = os.fstat
        real_lstat = Path.lstat

        def root_array_stat(path):
            info = real_lstat(path)
            return guarded_fixtures.root_info(info) if path == self.controller.array_directory else info
        for target, value in (
            ('media_backup_control.LOCK', self.backup_lock),
            ('snapraid_guarded.LOCK', self.native),
            ('snapraid_guarded.os.geteuid', lambda: 0),
            ('snapraid_guarded.os.fstat', lambda fd: guarded_fixtures.root_info(real_fstat(fd))),
            ('snapraid_guarded.ARRAY_DIRECTORY', self.controller.array_directory),
            ('snapraid_guarded.Workflow', workflow_with_real_integrity_reader),
            ('maintenance.Path.lstat', root_array_stat),
            ('maintenance_cancel.assert_workers_stopped', Mock()),
            ('maintenance_cancel.production_health', lambda coordinator, workflow: self.check_locked_health(coordinator, workflow)),
        ):
            context = patch(target, value)
            context.start()
            self.addCleanup(context.stop)
        self.controller.prepare(self.at(9, 2))
        self.controller.stop_writers()
        self.controller.state['jobs'] = {'sync': 'complete', 'scrub': 'failed'}
        self.controller.state['job_elapsed_seconds'] = {'sync': 17}
        self.controller.save()

    def check_locked_health(self, coordinator, workflow):
        """Check that real locks and durable intent precede any health decision."""
        self.health_calls += 1
        saved = json.loads(coordinator.path.read_text())
        self.assertIn(saved['cancellation']['phase'], ('checking', 'restoring'))
        for path in (self.native, self.backup_lock, coordinator.array_directory / 'media-array.lock'):
            with path.open('rb') as stream:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertGreaterEqual(len(workflow.fds), 3)

    def test_cancel_preserves_completed_results_and_closes_both_hosts(self):
        original_policy = json.loads(json.dumps(self.controller.state['scrub_policy']))
        self.controller.state['array_result_at']['scrub'] = 1
        cancel.cancel_session(self.controller, now=self.at(9, 3))
        self.assertFalse(self.controller.state['active'])
        self.assertEqual(self.controller.state['jobs'], {'sync': 'complete', 'scrub': 'cancelled'})
        self.assertEqual(self.controller.state['job_elapsed_seconds'], {'sync': 17})
        self.assertEqual(self.controller.state['scrub_policy'], original_policy)
        self.assertEqual(self.controller.state['cancellation']['original_results']['array_result_at']['scrub'], 1)
        self.assertGreater(self.controller.state['array_result_at']['scrub'], 1)
        self.assertEqual(self.jobs, [])
        self.assertTrue(all(row['State']['Running'] for row in self.rows.values()))
        agent = json.loads((self.agent / 'state.json').read_text())
        self.assertFalse(agent['active'])
        self.assertEqual(agent['disposition'], 'cancelled')
        self.assertEqual(maintenance.array_snapshot(self.controller.state)['jobs']['scrub']['status'], 'cancelled')
        self.assertIsNone(maintenance.array_snapshot(self.controller.state)['jobs']['scrub']['seconds'])
        for directory in (self.omv, self.agent):
            archive = directory / 'history' / (agent['session'] + '.json')
            self.assertEqual(json.loads(archive.read_text())['disposition'], 'cancelled')
        self.assertEqual([call for call in self.calls if call[0] == 'start'], [('start', 'sonarr-id'), ('start', 'radarr-id')])

    def test_original_stopped_lidarr_and_policies_are_retained(self):
        # Re-enroll before starting the fixture's held session.
        self.rows['lidarr'] = json.loads(json.dumps(self.rows['radarr']))
        self.rows['lidarr']['Id'] = 'lidarr-id'
        self.rows['lidarr']['State']['Running'] = False
        self.container_names = ('sonarr', 'radarr', 'lidarr')
        agent = json.loads((self.agent / 'state.json').read_text())
        agent['containers']['lidarr'] = {'id': 'lidarr-id', 'running': False, 'policy': 'no'}
        maintenance.atomic_json(self.agent / 'state.json', agent, 0o600)
        cancel.cancel_session(self.controller, now=self.at(9, 3))
        self.assertFalse(self.rows['lidarr']['State']['Running'])
        self.assertIn(('update', '--restart=no', 'lidarr-id'), self.calls)
        self.assertNotIn(('start', 'lidarr-id'), self.calls)

    def test_busy_native_lock_refuses_without_intent_or_restoration(self):
        with self.native.open('a+b') as other:
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(guarded.GuardedError):
                cancel.cancel_session(self.controller, now=self.at(9, 3))
        self.assertNotIn('cancellation', self.controller.state)
        self.assertFalse(any(row['State']['Running'] for row in self.rows.values()))
        self.assertEqual(self.jobs, [])

    def test_worker_or_unhealthy_array_never_restores(self):
        with patch('maintenance_cancel.assert_workers_stopped', side_effect=maintenance.MaintenanceError('worker unknown')):
            with self.assertRaises(maintenance.MaintenanceError):
                cancel.cancel_session(self.controller)
        self.assertNotIn('cancellation', self.controller.state)
        with patch('maintenance_cancel.production_health', side_effect=maintenance.MaintenanceError('array unhealthy')):
            with self.assertRaises(maintenance.MaintenanceError):
                cancel.cancel_session(self.controller)
        self.assertEqual(self.controller.state['jobs']['scrub'], 'failed')
        self.assertEqual(self.controller.state['cancellation']['phase'], 'checking')
        self.assertFalse(any(row['State']['Running'] for row in self.rows.values()))
        self.assertTrue(self.controller.state['active'])

    def test_unverified_repair_refuses_cancel_without_recording_intent(self):
        self.controller.array_directory.mkdir(mode=0o700, exist_ok=True)
        ledger = self.controller.array_directory / 'integrity.json'
        records = [{'id': 'b' * 32, 'stage': 'verifying', 'at': 1, 'positions': [42]}]
        maintenance.atomic_json(ledger, records, 0o600)
        before = ledger.read_bytes()
        with self.assertRaisesRegex(guarded.GuardedError, 'Unresolved SnapRAID integrity incident'):
            cancel.cancel_session(self.controller)
        self.assertNotIn('cancellation', self.controller.state)
        self.assertEqual(ledger.read_bytes(), before)
        self.assert_cancellation_kept_writers_stopped()

        # Explicit cancellation can succeed after the operator resolves the hold.
        records[0]['stage'] = 'resolved'
        maintenance.atomic_json(ledger, records, 0o600)
        cancel.cancel_session(self.controller)
        self.assertFalse(self.controller.state['active'])
        self.assertEqual(self.controller.state['jobs']['scrub'], 'cancelled')

    def test_dashboard_cancellation_refuses_pending_sync_intent(self):
        self.controller.array_directory.mkdir(mode=0o700, exist_ok=True)
        sync_intent = self.controller.array_directory / 'integrity-sync.json'
        maintenance.atomic_json(sync_intent, {'pending': True}, 0o600)
        before = sync_intent.read_bytes()
        self.controller.publish_array()
        control = maintenance.read_maintenance(self.agent / 'db')['snapraid']['control']
        request_id = cancel.enqueue(self.agent / 'db', control['revision'])
        with self.assertRaisesRegex(guarded.GuardedError, 'sync was interrupted or failed'):
            self.controller.tick(self.at(9, 3))
        self.assertEqual(self.controller.state['cancel_refused_request'], request_id)
        self.assertEqual(self.controller.state['cancel_request_result'], 'refused')
        self.assertEqual(sync_intent.read_bytes(), before)
        self.assert_cancellation_kept_writers_stopped()

    def test_resume_cancellation_rechecks_integrity_and_latches_refusal(self):
        with patch('maintenance_cancel.production_health', side_effect=SystemExit('crash')):
            with self.assertRaises(SystemExit):
                cancel.cancel_session(self.controller)
        self.controller = maintenance.RemoteCoordinator(self.omv, self.connection)
        maintenance.atomic_json(self.controller.array_directory / 'integrity-sync.json',
                                {'pending': True}, 0o600)
        with self.assertRaisesRegex(guarded.GuardedError, 'sync was interrupted or failed'):
            self.controller.tick(self.at(9, 3))
        self.assertTrue(self.controller.state['cancellation']['blocked'])
        self.assert_cancellation_kept_writers_stopped()

    def assert_cancellation_kept_writers_stopped(self):
        self.assertTrue(self.controller.state['active'])
        self.assertEqual(self.controller.state['jobs'], {'sync': 'complete', 'scrub': 'failed'})
        self.assertEqual(self.jobs, [])
        self.assertFalse(any(row['State']['Running'] for row in self.rows.values()))
        self.assertFalse(any(call[0] == 'start' for call in self.calls))
        self.assertFalse(any('cancel_finish' in str(call) for call in self.ssh))

    def test_lost_finish_ack_resumes_cancellation_without_restarting_or_running_jobs(self):
        original = self.controller.remote
        lose = [True]
        def remote(action):
            result = original(action)
            if action == 'cancel_finish' and lose[0]:
                lose[0] = False
                raise maintenance.MaintenanceError('lost acknowledgement')
            return result
        self.controller.remote = remote
        with self.assertRaises(maintenance.MaintenanceError):
            cancel.cancel_session(self.controller, now=self.at(9, 3))
        self.assertTrue(self.controller.state['active'])
        self.assertFalse(json.loads((self.agent / 'state.json').read_text())['active'])
        starts = [call for call in self.calls if call[0] == 'start']
        self.controller = maintenance.RemoteCoordinator(self.omv, self.connection)
        self.controller.tick(self.at(9, 3, 1))
        self.assertFalse(self.controller.state['active'])
        self.assertEqual(starts, [call for call in self.calls if call[0] == 'start'])
        self.assertEqual(self.jobs, [])
        self.assertEqual(self.health_calls, 2)
        with self.assertRaises(maintenance.MaintenanceError):
            self.controller.authorize_retry()

    def test_interruption_after_intent_never_runs_remaining_jobs(self):
        with patch('maintenance_cancel.production_health', side_effect=SystemExit('crash')):
            with self.assertRaises(SystemExit):
                cancel.cancel_session(self.controller)
        self.controller = maintenance.RemoteCoordinator(self.omv, self.connection)
        self.controller.tick(self.at(9, 3))
        self.assertEqual(self.controller.state['jobs']['scrub'], 'cancelled')
        self.assertEqual(self.jobs, [])

    def test_same_date_suppressed_next_day_at_two_starts_normally(self):
        cancel.cancel_session(self.controller, now=self.at(9, 3))
        old = self.controller.state['session']
        self.controller.tick(self.at(9, 4))
        self.assertEqual(self.controller.state['session'], old)
        self.controller.tick(self.at(10, 1, 59))
        self.assertEqual(self.controller.state['session'], old)
        self.controller.tick(self.at(10, 2))
        self.assertNotEqual(self.controller.state['session'], old)
        self.assertTrue(self.controller.state['active'])
        self.assertEqual(self.jobs, [])  # Sync remains scheduled for 02:01.

    def test_overrun_cancel_before_two_allows_that_next_regular_start(self):
        cancel.cancel_session(self.controller, now=self.at(10, 1, 50))
        old = self.controller.state['session']
        self.controller.tick(self.at(10, 2))
        self.assertNotEqual(self.controller.state['session'], old)

    def test_completed_cancel_is_idempotent_and_notification_deduplicated(self):
        self.controller.notification_keys = ('fixture', 'fixture')
        with patch('maintenance.send_pushover', return_value=True) as sender:
            cancel.cancel_session(self.controller)
            snapshot = self.controller.path.read_bytes()
            cancel.cancel_session(self.controller)
            self.assertEqual(sender.call_count, 1)
            self.assertEqual(self.controller.path.read_bytes(), snapshot)
        self.assertEqual(self.health_calls, 1)

    def test_obligations_keep_weekly_policy_and_defer_saved_verification_baseline(self):
        self.controller.state.update(operation='verify', backup_weekly_slot='2026-11-09',
            monthly_verification={'slot': '2026-11', 'status': 'pending', 'manifest_id': 'f' * 32,
                'source_backup_slot': '2026-11-05', 'due_date': '2026-11-09', 'full_checksums': False})
        self.controller.state['jobs']['media_backup'] = 'pending'
        cancel.cancel_session(self.controller, now=self.at(9, 3))
        state = self.controller.state
        self.assertEqual(state['backup_history']['2026-11-09'], 'cancelled')
        self.assertEqual(state['verification_deferred']['2026-11'], '2026-11-16')
        self.assertEqual(state['verification_plans']['2026-11']['due_date'], '2026-11-09')
        self.assertEqual(state['verification_plans']['2026-11']['manifest_id'], 'f' * 32)
        self.assertEqual(state['verification_history']['2026-11'], 'pending')


    def test_real_dashboard_request_is_relayed_to_same_cancellation_transaction(self):
        self.controller.state.pop('remote_hold_confirmed', None)
        self.controller.state['jobs']['scrub'] = 'pending'
        self.controller.publish_array()
        public = maintenance.read_maintenance(self.agent / 'db')
        expected = public['snapraid']['control']['revision']
        request_id = cancel.enqueue(self.agent / 'db', expected)
        self.assertEqual(cancel.enqueue(self.agent / 'db', expected), request_id)
        self.controller.tick(self.at(9, 3))
        self.assertFalse(self.controller.state['active'])
        self.assertEqual(self.controller.state['cancellation']['request_id'], request_id)
        self.assertEqual(self.controller.state['jobs']['scrub'], 'cancelled')
        self.assertEqual(self.jobs, [])

    def test_old_request_cannot_cancel_changed_job_plan(self):
        self.controller.publish_array()
        expected = maintenance.read_maintenance(self.agent / 'db')['snapraid']['control']['revision']
        cancel.enqueue(self.agent / 'db', expected)
        self.controller.authorize_retry()
        self.controller.tick(self.at(9, 3))
        self.assertNotEqual(self.controller.state.get('disposition'), 'cancelled')
        self.assertNotIn('cancellation', self.controller.state)
        self.assertEqual(self.controller.state['jobs']['scrub'], 'complete')


    def test_backup_and_array_contention_never_restore_or_commit_intent(self):
        self.controller.array_directory.mkdir(mode=0o700, exist_ok=True)
        for path in (self.backup_lock, self.controller.array_directory / 'media-array.lock'):
            with path.open('a+b') as stream:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(backup.BackupError):
                    cancel.cancel_session(self.controller)
            self.assertNotIn('cancellation', self.controller.state)
            self.assertFalse(any(row['State']['Running'] for row in self.rows.values()))

    def test_deferred_verification_reaches_next_monday_with_original_inventory(self):
        self.controller.state.update(operation='verify', monthly_verification={
            'slot': '2026-11', 'status': 'pending', 'manifest_id': 'f' * 32,
            'source_backup_slot': '2026-11-05', 'due_date': '2026-11-09', 'full_checksums': False})
        self.controller.state['jobs']['media_backup'] = 'pending'
        cancel.cancel_session(self.controller, now=self.at(9, 3))
        config = self.controller.backup_settings
        config.update(enabled=True, backup_mount='/fixture/usb', backup_uuid='fixture-usb',
                      source_mounts={'movies': {}, 'tv_shows': {}})
        self.controller.prepare(self.at(16, 2))
        self.assertEqual(self.controller.state['operation'], 'verify')
        self.assertEqual(self.controller.state['monthly_verification']['manifest_id'], 'f' * 32)
        self.assertEqual(self.controller.state['monthly_verification']['due_date'], '2026-11-09')
        self.assertEqual(self.controller.state['verification_history']['2026-11'], 'pending')
        self.assertEqual(self.controller.state['jobs']['media_backup'], 'pending')

    def test_untrusted_spool_damage_does_not_cancel_or_block_normal_work(self):
        self.controller.state['jobs']['scrub'] = 'pending'
        self.controller.publish_array()
        (self.agent / cancel.REQUEST_NAME).write_text('not JSON')
        self.controller.tick(self.at(9, 3))
        self.assertNotEqual(self.controller.state.get('disposition'), 'cancelled')
        self.assertEqual(self.controller.state['jobs']['scrub'], 'complete')


    def test_failed_check_latches_until_explicit_retry_without_tick_probes(self):
        with patch('maintenance_cancel.production_health', side_effect=maintenance.MaintenanceError('unhealthy')):
            with self.assertRaises(maintenance.MaintenanceError):
                cancel.cancel_session(self.controller, now=self.at(9, 3))
        self.assertTrue(self.controller.state['cancellation']['blocked'])
        with patch('maintenance_cancel.production_health', side_effect=AssertionError('No automatic probes')):
            self.controller.tick(self.at(9, 3, 1))
            self.controller.tick(self.at(9, 3, 2))
        self.assertEqual(self.jobs, [])
        self.assertFalse(any(row['State']['Running'] for row in self.rows.values()))
        cancel.cancel_session(self.controller, now=self.at(9, 3, 3))
        self.assertFalse(self.controller.state['active'])
        self.assertEqual(self.controller.state['jobs']['scrub'], 'cancelled')

    def test_new_confirmed_dashboard_request_reopens_failed_checks(self):
        with patch('maintenance_cancel.production_health', side_effect=maintenance.MaintenanceError('unhealthy')):
            with self.assertRaises(maintenance.MaintenanceError):
                cancel.cancel_session(self.controller, request_id='c' * 32, now=self.at(9, 3))
        control = maintenance.read_maintenance(self.agent / 'db')['snapraid']['control']
        self.assertTrue(control['eligible'])
        self.assertEqual(control['result'], 'refused')
        request_id = cancel.enqueue(self.agent / 'db', control['revision'])
        self.assertNotEqual(request_id, 'c' * 32)
        self.controller.tick(self.at(9, 3, 1))
        self.assertFalse(self.controller.state['active'])
        self.assertEqual(self.controller.state['cancellation']['request_id'], request_id)
        self.assertEqual(self.jobs, [])


    def test_cancel_intent_cannot_be_bypassed_by_regular_or_backup_restoration(self):
        self.controller.state['jobs']['media_backup'] = 'running'
        self.controller.state['backup_process_terminated'] = True
        with patch('maintenance_cancel.production_health', side_effect=maintenance.MaintenanceError('unhealthy')):
            with self.assertRaises(maintenance.MaintenanceError):
                cancel.cancel_session(self.controller)
        before = self.controller.path.read_bytes()
        with self.assertRaises(backup.BackupError):
            backup.recover(self.controller)
        with self.assertRaises(maintenance.MaintenanceError):
            self.controller.restore()
        self.assertEqual(self.controller.path.read_bytes(), before)
        self.assertEqual(self.controller.state['jobs']['media_backup'], 'running')
        self.assertFalse(any(row['State']['Running'] for row in self.rows.values()))

    def test_verification_deferral_uses_next_eligible_daily_start(self):
        state = {'date': '2026-11-09'}
        self.assertEqual(cancel.next_daily_date(state, self.at(16, 1, 50)).isoformat(), '2026-11-16')
        self.assertEqual(cancel.next_daily_date(state, self.at(16, 2, 1)).isoformat(), '2026-11-17')
        plan = {'slot': '2026-11', 'due_date': '2026-11-09'}
        self.assertEqual(cancel.verification_due(plan, {'2026-11': '2026-11-16'}), '2026-11-16')
        with self.assertRaises(ValueError):
            cancel.verification_due(plan, {'2026-11': '2026-11-17'})


    def test_cancelled_backup_is_published_with_confirmed_restoration(self):
        state_path = self.root / 'backup-state'
        state_path.mkdir(mode=0o700)
        import media_backup_power
        with patch.object(backup, 'STATE', state_path), patch.object(media_backup_power, 'STATE', state_path):
            for config in (self.controller.backup_settings, self.controller.state['media_backup_config']):
                config.update(enabled=True, backup_mount='/fixture/usb', backup_uuid='fixture-usb',
                              source_mounts={'movies': {}, 'tv_shows': {}})
            self.controller.state['jobs']['media_backup'] = 'pending'
            cancel.cancel_session(self.controller, now=self.at(9, 3))
        public = maintenance.read_maintenance(self.agent / 'db')['media_backup']
        self.assertEqual(public['status'], 'cancelled')
        self.assertEqual(public['result'], 'cancelled')
        self.assertTrue(public['restoration_confirmed'])
        self.assertEqual(self.jobs, [])


class ProductionHealthTests(guarded_fixtures.WorkflowFixture):
    """Exercise real registered mount/metadata/status checks with a disposable binary."""

    def test_unsynced_but_healthy_array_is_allowed_without_parity_operations(self):
        self.binary.write_text(guarded_fixtures.FAKE_SNAPRAID.replace("print('No sync is in progress.')",
            "print('WARNING! The array is NOT fully synced.')").replace("summary={'exit':'ok'}", "summary={'exit':'unsynced'}"))
        workflow = guarded.Workflow(self.config)
        self.addCleanup(workflow.stack.close)
        coordinator = SimpleNamespace(state={'session': 'a' * 32, 'media_backup_config': {'enabled': False}},
            backup_settings={'enabled': False}, array_directory=self.array, smart_timeout=30, save=Mock())
        healthy = {'complete': True, 'critical': False, 'at': 1, 'samples': []}
        # Status coherence, preflight and real generated logs remain active.
        with patch('torrent_guard_array.check_smart_health', return_value=healthy) as smart:
            cancel.production_health(coordinator, workflow)
        self.assertEqual([row['operation'] for row in self.calls()], ['status'])
        self.assertIs(smart.call_args.kwargs['preflight'].__self__, workflow)
        self.assertEqual(workflow.status_state, 'unsynced')
        self.assertFalse(coordinator.state['smart_review_required'])
        self.conf.write_text(self.conf.read_text().replace('data1', 'different'))
        with self.assertRaises(guarded.GuardedError):
            cancel.production_health(coordinator, workflow)

    def test_bad_or_incomplete_smart_refuses_after_recording_original_observation(self):
        workflow = guarded.Workflow(self.config)
        self.addCleanup(workflow.stack.close)
        coordinator = SimpleNamespace(state={'session': 'a' * 32, 'media_backup_config': {'enabled': False}},
            backup_settings={'enabled': False}, array_directory=self.array, smart_timeout=30, save=Mock())
        for report in ({'complete': False, 'critical': False}, {'complete': True, 'critical': True}):
            with patch('torrent_guard_array.check_smart_health', return_value=report):
                with self.assertRaises(maintenance.MaintenanceError):
                    cancel.production_health(coordinator, workflow)
            self.assertEqual(coordinator.state['smart_report'], report)


class WorkerChecks(unittest.TestCase):
    """Verify process-list uncertainty, recorded PID identities and no signalling."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        context = patch('maintenance_cancel.os.getppid', return_value=1)
        context.start()
        self.addCleanup(context.stop)

    def test_active_snapraid_and_unreadable_process_refuse(self):
        process = self.root / '999999'
        process.mkdir()
        (process / 'cmdline').write_bytes(b'/usr/bin/snapraid\0sync\0')
        (process / 'comm').write_text('snapraid\n')
        with self.assertRaises(maintenance.MaintenanceError):
            cancel.assert_workers_stopped({}, proc_root=self.root)
        (process / 'cmdline').write_bytes(b'other\0')
        (process / 'comm').write_text('other\n')
        with patch.object(Path, 'open', side_effect=PermissionError('unreadable')):
            with self.assertRaises(PermissionError):
                cancel.assert_workers_stopped({}, proc_root=self.root)

    def test_idle_broker_is_not_a_recovery_worker(self):
        process = self.root / '999999'
        process.mkdir()
        (process / 'comm').write_text('python3\n')
        cmdline = process / 'cmdline'
        cmdline.write_bytes(b'python3\0/usr/local/sbin/media-maintenance\0music-read-broker\0'
                            b'--music-reader-user\0music-manager\0')
        cancel.assert_workers_stopped({}, proc_root=self.root)
        cmdline.write_bytes(b'python3\0/usr/local/sbin/media-maintenance\0retry\0music-read-broker\0')
        with self.assertRaisesRegex(maintenance.MaintenanceError, 'worker remains active'):
            cancel.assert_workers_stopped({}, proc_root=self.root)

    def test_live_recorded_worker_and_unknown_identity_refuse(self):
        identity = backup.process_identity(os.getpid())
        with self.assertRaises(maintenance.MaintenanceError):
            cancel.assert_workers_stopped({'backup_process': identity}, proc_root=self.root)
        for state in ({'backup_process': {}}, {'jobs': {'media_backup': 'running'}}):
            with self.assertRaises(maintenance.MaintenanceError):
                cancel.assert_workers_stopped(state, proc_root=self.root)
        cancel.assert_workers_stopped({'jobs': {'media_backup': 'pending'}}, proc_root=self.root)


    def test_unavailable_boot_observation_is_not_process_absence(self):
        original = Path.read_text
        def unavailable(path, *args, **kwargs):
            if str(path) == '/proc/sys/kernel/random/boot_id':
                raise FileNotFoundError('missing boot observation')
            return original(path, *args, **kwargs)
        with patch.object(Path, 'read_text', unavailable):
            with self.assertRaises(backup.BackupError):
                backup.process_identity(os.getpid())
        with patch.object(Path, 'read_text', lambda path, *args, **kwargs:
                          '' if str(path) == '/proc/sys/kernel/random/boot_id' else original(path, *args, **kwargs)):
            with self.assertRaises(backup.BackupError):
                backup.process_identity(os.getpid())


class CancellationGraceTests(unittest.TestCase):
    """Exercise actual 60-second restoration grace with real Guard polling and journals."""

    def setUp(self):
        import test_startup_grace as grace
        self.docker = grace.StartupGraceTests.docker.__get__(self)
        self.sleep = grace.StartupGraceTests.sleep.__get__(self)
        self.prepare = grace.StartupGraceTests.prepare.__get__(self)
        grace.StartupGraceTests.setUp(self)
        self.controller.state.update(role='docker', session='a' * 32, jobs={})
        self.controller.save()

    def test_cancel_finish_keeps_processing_suspended_through_full_grace(self):
        result = maintenance.agent_request('cancel_finish ' + 'a' * 32, self.root, self.marker)
        self.assertFalse(result['active'])
        self.assertTrue(result['cancelled'])
        self.assertEqual(sum(self.sleeps), 60)
        self.assertEqual(json.loads(self.marker.read_text())['active'], False)
        self.assertEqual(json.loads((self.root / 'state.json').read_text())['disposition'], 'cancelled')
        self.guard.poll()
        self.client.torrents.assert_called_once()

    def test_interrupted_grace_resumes_remaining_time_without_restarting_apps(self):
        self.on_sleep = lambda: (_ for _ in ()).throw(SystemExit('interrupt grace'))
        with self.assertRaises(SystemExit):
            maintenance.agent_request('cancel_finish ' + 'a' * 32, self.root, self.marker)
        self.assertTrue(maintenance.read_maintenance(self.root / 'guard.sqlite3')['active'])
        self.on_sleep = lambda: None
        result = maintenance.agent_request('cancel_finish ' + 'a' * 32, self.root, self.marker)
        self.assertTrue(result['cancelled'])
        self.assertEqual(sum(self.sleeps), 60)
        self.assertEqual(len([call for call in self.calls if call[0] == 'start']), 2)
