"""Regression coverage for protected Linux locks and early guarded diagnostics."""
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import maintenance
import snapraid_guarded as guarded
import test_bundled_snapraid as fixtures


class LockDirectoryTests(fixtures.WorkflowFixture):
    """Use real lock descriptors and inodes with isolated system-directory aliases."""

    def test_system_sticky_and_protected_directory_preserve_inode_and_mode(self):
        directory = self.root / 'system-lock'
        directory.mkdir()
        path = directory / 'snapraid-guarded.lock'
        for mode in (0o1777, 0o755):
            with self.subTest(mode=oct(mode)):
                directory.chmod(mode)
                with patch.object(guarded, 'SYSTEM_LOCK_DIRECTORY', directory):
                    first = guarded.Workflow(self.config)
                    second = guarded.Workflow(self.config)
                    try:
                        first.lock(path)
                        inode = path.stat().st_ino
                        with self.assertRaisesRegex(guarded.GuardedError, 'holds the array lock'):
                            second.lock(path)
                        self.assertEqual(path.stat().st_ino, inode)
                        self.assertEqual(directory.stat().st_mode & 0o7777, mode)
                    finally:
                        first.stack.close()
                        second.stack.close()

    def test_system_directory_without_sticky_bit_is_refused(self):
        directory = self.root / 'system-lock'
        directory.mkdir()
        directory.chmod(0o777)
        workflow = guarded.Workflow(self.config)
        try:
            with patch.object(guarded, 'SYSTEM_LOCK_DIRECTORY', directory):
                with self.assertRaisesRegex(guarded.GuardedError, 'Unsafe guarded lock directory'):
                    workflow.lock(directory / 'snapraid-guarded.lock')
        finally:
            workflow.stack.close()
        self.assertEqual(directory.stat().st_mode & 0o7777, 0o777)
        self.assertFalse((directory / 'snapraid-guarded.lock').exists())

    def test_unsafe_world_write_and_sticky_private_directory_refused(self):
        directory = self.root / 'private-lock'
        directory.mkdir()
        for mode in (0o777, 0o1777, 0o775):
            directory.chmod(mode)
            workflow = guarded.Workflow(self.config)
            try:
                with self.assertRaisesRegex(guarded.GuardedError, 'Unsafe guarded lock directory'):
                    workflow.lock(directory / 'lock')
            finally:
                workflow.stack.close()

    def test_nonroot_directory_or_lock_and_writable_lock_refused(self):
        directory = self.root / 'locks'
        directory.mkdir()
        path = directory / 'lock'
        path.touch(mode=0o600)
        real_fstat = guarded.os.fstat
        for bad_directory in (True, False):
            def observation(fd):
                info = real_fstat(fd)
                fields = {name: getattr(info, name) for name in dir(info) if name.startswith('st_')}
                if os.path.isdir(f'/proc/self/fd/{fd}') == bad_directory:
                    fields['st_uid'] = 1000
                return SimpleNamespace(**fields)
            workflow = guarded.Workflow(self.config)
            try:
                with patch.object(guarded.os, 'fstat', side_effect=observation):
                    with self.assertRaisesRegex(guarded.GuardedError, 'Unsafe guarded lock'):
                        workflow.lock(path)
            finally:
                workflow.stack.close()
        path.chmod(0o620)
        workflow = guarded.Workflow(self.config)
        try:
            with self.assertRaisesRegex(guarded.GuardedError, 'Unsafe guarded lock'):
                workflow.lock(path)
        finally:
            workflow.stack.close()

    def test_symlink_directory_and_lock_refused_without_modifying_target(self):
        directory = self.root / 'locks'
        directory.mkdir()
        target = directory / 'target'
        target.write_bytes(b'unchanged')
        (directory / 'lock').symlink_to(target)
        alias = self.root / 'alias'
        alias.symlink_to(directory, target_is_directory=True)
        for path in (directory / 'lock', alias / 'new-lock'):
            workflow = guarded.Workflow(self.config)
            try:
                with self.assertRaises(OSError):
                    workflow.lock(path)
            finally:
                workflow.stack.close()
        self.assertEqual(target.read_bytes(), b'unchanged')
        self.assertFalse((directory / 'new-lock').exists())


class EarlyLogTests(fixtures.WorkflowFixture):
    """Audit failures before any SnapRAID command and keep fallback fail closed."""

    def test_lock_failure_has_daily_log_before_preflight(self):
        with patch.object(guarded.Workflow, 'lock', side_effect=guarded.GuardedError('Unsafe guarded lock directory')):
            with self.assertRaises(guarded.GuardedError):
                with guarded.Workflow(self.config):
                    self.fail('Must retain the hold')
        log = next(self.logs.glob('*-coordinator.log'))
        self.assertIn('FAIL GuardedError: Unsafe guarded lock directory', log.read_text())
        self.assertEqual(log.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.calls(), [])

    def test_mount_mismatch_logs_expected_actual_and_file_checks(self):
        self.mounts[str(self.data)] = dict(self.mounts[str(self.data)], uuid='changed-uuid')
        # Registration has an independent snapshot, unlike the basic fixture mapping.
        config = json.loads(json.dumps(self.config))
        config['mounts'][str(self.data)]['uuid'] = 'original-uuid'
        with self.assertRaisesRegex(guarded.GuardedError, 'identity changed'):
            with guarded.Workflow(config):
                pass
        text = next(self.logs.glob('*-coordinator.log')).read_text()
        self.assertIn('PASS registered content', text)
        self.assertIn('original-uuid', text)
        self.assertIn('changed-uuid', text)
        self.assertIn('FAIL mount', text)
        self.assertEqual(self.calls(), [])

    def test_unsafe_normal_log_uses_private_fallback_and_does_not_authorize_work(self):
        self.logs.mkdir(mode=0o777)
        self.logs.chmod(0o777)
        fallback = self.array / 'logs'
        with patch.object(guarded, 'FALLBACK_LOG_DIRECTORY', fallback):
            with self.assertRaisesRegex(guarded.GuardedError, 'Unsafe guarded log directory'):
                with guarded.Workflow(self.config):
                    pass
        text = next(fallback.glob('*-coordinator.log')).read_text()
        self.assertIn('Logging fallback', text)
        self.assertIn('mode=0777', text)
        self.assertEqual(self.calls(), [])
        self.assertEqual(list(self.logs.iterdir()), [])

    def test_retention_only_removes_old_generated_regular_logs(self):
        self.logs.mkdir()
        old = self.logs / '20000101-coordinator.log'
        old.write_text('old')
        console = self.logs / '20000101-020000-1-123-1-sync.console.log'
        console.write_text('old')
        preserved = self.logs / 'operator.log'
        preserved.write_text('keep')
        link = self.logs / '20000102-coordinator.log'
        link.symlink_to(preserved)
        audit = guarded.CoordinatorLog(30)
        audit.close()
        self.assertFalse(old.exists())
        self.assertFalse(console.exists())
        self.assertTrue(link.is_symlink())
        self.assertEqual(preserved.read_text(), 'keep')
        with self.assertRaises(guarded.GuardedError):
            guarded.CoordinatorLog(0)

    def test_untrusted_exception_payload_is_not_public(self):
        secret = 'token=secret-token ssh_private_key=private-data'
        self.assertNotIn(secret, guarded.failure_reason(ValueError(secret)))
        self.assertNotIn(secret, guarded.failure_reason(OSError(5, 'Input/output error', secret)))


class FailurePublicationTests(fixtures.CoordinatorWorkflowTests):
    """Exercise actual journal, restricted publication and notification deduplication."""

    def test_failure_reason_log_and_hold_survive_repeated_ticks(self):
        reason = 'Unsafe guarded lock directory: /run/lock uid=0 mode=0777'
        self.controller.notification_keys = ('fixture-app', 'fixture-user')
        self.controller.notify = maintenance.RemoteCoordinator.notify.__get__(self.controller)
        sender = self.patches.enter_context(patch('maintenance.send_pushover', return_value=True))
        with patch.object(guarded.Workflow, 'lock', side_effect=guarded.GuardedError(reason)):
            for _ in range(2):
                with self.assertRaises(maintenance.MaintenanceError):
                    self.controller.tick(maintenance.datetime(2026, 12, 1, 2, 1, tzinfo=maintenance.ZONE))
        failure = self.controller.state['job_failure']
        self.assertEqual(sender.call_count, 1)
        message = sender.call_args.args[3]
        self.assertIn(reason, message)
        self.assertIn(self.controller.state['job_failure']['log'], message)
        self.assertEqual(failure['reason'], reason)
        self.assertTrue(Path(failure['log']).is_file())
        self.assertIn(reason, Path(failure['log']).read_text())
        self.assertEqual(maintenance.array_snapshot(self.controller.state)['failure_reason'],
                         reason.replace('/run/lock', '[local path]'))
        self.assertEqual(self.controller.state['jobs']['sync'], 'failed')
        self.assertEqual(self.calls(), [])
        self.assertFalse(any(call.args[0] == 'finish' for call in self.controller.remote.call_args_list))


    def test_scrub_preflight_alert_deduplicates_until_explicit_retry(self):
        self.controller.prepare(maintenance.datetime(2026, 12, 1, 2, 1, tzinfo=maintenance.ZONE))
        self.controller.state['jobs'] = {'sync': 'complete', 'scrub': 'pending'}
        self.controller.notification_keys = ('fixture-app', 'fixture-user')
        self.controller.notify = maintenance.RemoteCoordinator.notify.__get__(self.controller)
        with (
            patch('maintenance.send_pushover', return_value=True) as sender,
            patch('maintenance.snapraid_status', return_value='Status unavailable'),
            patch.object(guarded.Workflow, 'lock', side_effect=guarded.GuardedError('Lock permission failure')),
        ):
            for attempt in range(2):
                if attempt:
                    self.controller.authorize_retry()
                with self.assertRaises(maintenance.ArrayHold) as caught:
                    self.controller.run_job('scrub')
                self.controller.notify_failure(caught.exception)
                self.controller.notify_failure(caught.exception)
                self.assertEqual(sender.call_count, attempt + 1)
        self.assertEqual(self.controller.state['jobs']['sync'], 'complete')
        self.assertTrue(self.controller.state['active'])
