"""Delayed monthly verification uses the successful backup's private inventory."""
from collections import Counter
from contextlib import nullcontext
from datetime import date
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import maintenance
import media_backup as engine
import media_backup_control as control
import media_backup_verification as verification
from media_backup_common import BackupError
import test_media_backup_integration as fixtures


class InventoryTests(unittest.TestCase):
    """Exercise actual SQLite inventories and media files, without mounted disks."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.state = self.root / 'state'
        self.state.mkdir(mode=0o700)
        self.usb = self.root / 'usb'
        self.library = self.root / 'library'
        self.mirror = SimpleNamespace(root=self.usb, dev=self.root.stat().st_dev,
            c={'backup_uuid':'registered-usb'}, stats=Counter(), health_gate=lambda:None,
            guard=lambda:None, src={}, dst={}, paths={})
        self.mirror.target = lambda category,name: self.usb / category / name
        for category in engine.CATEGORIES:
            target = self.usb / category
            source = self.library / category
            target.mkdir(parents=True)
            source.mkdir(parents=True)
            (target/'video.mkv').write_bytes(b'original video bytes')
            shutil.copy2(target/'video.mkv', source/'video.mkv')
            self.mirror.dst[category], _ = engine.inventory(target)
            self.mirror.src[category], _ = engine.inventory(source)
            self.mirror.paths[category] = source
        self.plan = dict(slot='2026-11', status='pending', manifest_id='a'*32,
                         source_backup_slot='2026-11-05', due_date='2026-11-09', full_checksums=False)

    def test_monday_checks_usb_snapshot_despite_new_changed_and_deleted_library_files(self):
        verification.capture_manifest(self.mirror, self.plan, self.state)
        for category in engine.CATEGORIES:
            (self.library/category/'video.mkv').unlink()
            (self.library/category/'new.mkv').write_bytes(b'new after Thursday')
        verification.verify_manifest(self.mirror, self.plan, self.state)
        self.assertEqual(self.mirror.stats['compared_movies'],1)
        self.assertEqual(self.mirror.stats['compared_tv_shows'],1)

    def test_missing_changed_or_extra_usb_files_fail_without_repairing_media(self):
        verification.capture_manifest(self.mirror, self.plan, self.state)
        target = self.usb/'movies'/'video.mkv'
        original = target.read_bytes()
        target.unlink()
        with self.assertRaises(BackupError):
            verification.verify_manifest(self.mirror, self.plan, self.state)
        self.assertFalse(target.exists())
        target.write_bytes(original+b'changed')
        with self.assertRaises(BackupError):
            verification.verify_manifest(self.mirror, self.plan, self.state)
        self.assertEqual(target.read_bytes(), original+b'changed')

    def test_full_checksums_detect_content_change_with_preserved_size_and_timestamp(self):
        self.plan['full_checksums'] = True
        verification.capture_manifest(self.mirror, self.plan, self.state)
        target = self.usb/'movies'/'video.mkv'
        info=target.stat()
        target.write_bytes(b'x'*info.st_size)
        os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns))
        with self.assertRaises(BackupError):
            verification.verify_manifest(self.mirror, self.plan, self.state)
        self.assertEqual(self.mirror.stats['checksum_mismatch'],1)

    def test_changed_usb_after_sync_cannot_be_accepted_as_a_new_baseline(self):
        (self.usb/'movies'/'video.mkv').unlink()
        with self.assertRaises(BackupError):
            verification.capture_manifest(self.mirror, self.plan, self.state)
        self.assertFalse(verification.manifest_path(self.state,self.plan).exists())

    def test_snapshot_is_private_immutable_and_bound_to_usb_and_backup(self):
        verification.capture_manifest(self.mirror, self.plan, self.state)
        target=verification.manifest_path(self.state,self.plan)
        self.assertEqual(target.stat().st_mode & 0o777,0o600)
        with self.assertRaises(FileExistsError):
            verification.capture_manifest(self.mirror, self.plan, self.state)
        self.mirror.c['backup_uuid']='replacement-usb'
        with self.assertRaises(BackupError):
            verification.verify_manifest(self.mirror,self.plan,self.state)
        self.mirror.c['backup_uuid']='registered-usb'
        target.chmod(0o644)
        with self.assertRaises(BackupError):
            verification.verify_manifest(self.mirror,self.plan,self.state)

    def test_paths_and_monthly_identifiers_cannot_escape_private_state(self):
        with self.assertRaises(BackupError):
            verification.manifest_path(self.state,dict(self.plan, manifest_id='../../elsewhere'))
        with self.assertRaises((BackupError,ValueError)):
            verification.manifest_path(self.state,dict(self.plan,due_date='2026-11-10'))


class MondayScheduleTests(unittest.TestCase):
    """Reuse host/worker fixtures; only the USB operation itself is simulated."""

    at = fixtures.WeeklyBackupTests.at
    process = fixtures.WeeklyBackupTests.process
    docker = fixtures.WeeklyBackupTests.docker
    backup = fixtures.WeeklyBackupTests.backup

    def setUp(self):
        fixtures.WeeklyBackupTests.setUp(self)
        self.connection['media_backup']['monthly_verification'] = {'weekday':'monday'}
        self.controller=maintenance.RemoteCoordinator(self.omv,self.connection)
        self.operations=[]
        context=patch('media_backup_control.supervise',self.worker)
        context.start()
        self.addCleanup(context.stop)

    def worker(self,coordinator,**options):
        report=fixtures.WeeklyBackupTests.backup(self,coordinator,**options)
        operation=options.get('operation','backup')
        self.operations.append(operation)
        candidate=coordinator.state.get('verification_candidate')
        if candidate and report['status']=='complete':
            path=verification.manifest_path(self.backup_temp,candidate)
            path.parent.mkdir(mode=0o700,exist_ok=True)
            path.write_bytes(b'fixture inventory; actual SQLite covered independently')
            path.chmod(0o600)
            report['verification_manifest']={'manifest_id':candidate['manifest_id']}
        return report

    def test_successful_thursday_queues_monday_after_its_sync_and_scrub(self):
        self.controller.tick(self.at(5,2,1))
        self.assertEqual(self.operations,['backup'])
        self.assertNotIn('monthly_verification',self.controller.state)
        plan=self.controller.state['verification_plans']['2026-11']
        self.assertEqual(plan['due_date'],'2026-11-09')
        self.assertEqual(self.controller.state['verification_history']['2026-11'],'pending')
        self.controller=maintenance.RemoteCoordinator(self.omv,self.connection)
        self.controller.tick(self.at(9,2,1))
        self.assertEqual(self.operations,['backup','verify'])
        self.assertEqual(self.controller.state['monthly_verification']['source_backup_slot'],'2026-11-05')
        self.assertEqual(self.controller.state['verification_history']['2026-11'],'complete')
        self.assertNotIn('backup_weekly_slot',self.controller.state)
        self.assertEqual(self.controller.state['backup_history']['2026-11-05'],'complete')
        self.assertFalse(self.controller.state['active'])
        self.controller.tick(self.at(12,2,1))
        self.controller.tick(self.at(16,2,1))
        self.assertEqual(self.operations,['backup','verify','backup'])

    def test_failed_first_backup_waits_for_next_successful_weekly_backup(self):
        self.backup_outcome='failed'
        self.controller.tick(self.at(5,2,1))
        self.assertEqual(self.controller.state['verification_history'],{})
        self.controller.tick(self.at(9,2,1))
        self.assertEqual(self.operations,['backup'])
        self.backup_outcome='complete'
        self.controller.tick(self.at(12,2,1))
        self.assertEqual(self.controller.state['verification_plans']['2026-11']['due_date'],'2026-11-16')
        self.controller.tick(self.at(16,2,1))
        self.assertEqual(self.operations,['backup','backup','verify'])

    def test_missed_first_thursday_starts_with_next_successful_scheduled_backup(self):
        self.controller.tick(self.at(4,2,1))
        self.controller.tick(self.at(12,2,1))
        self.assertEqual(self.controller.state['backup_history']['2026-11-05'],'missed')
        self.assertEqual(self.controller.state['verification_plans']['2026-11']['source_backup_slot'],'2026-11-12')

    def test_failed_monday_sync_never_launches_usb_verification(self):
        self.controller.tick(self.at(5,2,1))
        def failed_sync(command, **options):
            if command == [self.paths['sync']]:
                return subprocess.CompletedProcess(command, 1)
            return self.process(command, **options)
        with patch('maintenance.subprocess.run', side_effect=failed_sync):
            with self.assertRaises(maintenance.MaintenanceError):
                self.controller.tick(self.at(9,2,1))
        self.assertEqual(self.operations,['backup'])
        self.assertEqual(self.controller.state['monthly_verification']['status'],'pending')
        self.assertTrue(self.controller.state['active'])

    def test_missed_monday_is_reported_without_late_automatic_execution(self):
        self.controller.tick(self.at(5,2,1))
        self.controller.tick(self.at(10,2,1))
        self.assertEqual(self.operations,['backup'])
        self.assertEqual(self.controller.state['verification_history']['2026-11'],'missed')
        self.assertEqual(self.controller.state['verification_plans']['2026-11']['status'],'missed')

    def test_verification_failure_is_terminal_and_does_not_repeat_on_next_week(self):
        self.controller.tick(self.at(5,2,1))
        self.backup_outcome='failed'
        self.controller.tick(self.at(9,2,1))
        self.assertEqual(self.controller.state['verification_history']['2026-11'],'failed')
        self.backup_outcome='complete'
        self.controller.tick(self.at(12,2,1))
        self.controller.tick(self.at(16,2,1))
        self.assertEqual(self.operations,['backup','verify','backup'])

    def test_explicit_failed_verification_retry_keeps_verify_operation(self):
        self.controller.tick(self.at(5,2,1))
        self.backup_outcome='failed'
        self.controller.tick(self.at(9,2,1))
        source=dict(self.controller.state['monthly_verification'])
        self.backup_outcome='complete'
        with patch('media_backup_control.datetime') as clock:
            clock.now.return_value=self.at(9,4)
            control.manual(self.controller,retry=True)
        self.assertEqual(self.operations,['backup','verify','verify'])
        self.assertEqual(self.controller.state['monthly_verification']['manifest_id'],source['manifest_id'])
        self.assertEqual(self.controller.state['verification_history']['2026-11'],'complete')

    def test_status_exposes_dates_and_missed_result_without_inventory_identifiers(self):
        self.controller.tick(self.at(5,2,1))
        self.controller.tick(self.at(10,2,1))
        public=control.validate_public_status(control.snapshot(self.controller.backup_settings,self.controller.state))
        self.assertEqual(public['monthly_verification']['status'],'missed')
        self.assertEqual(public['monthly_verification']['source_backup_slot'],'2026-11-05')
        self.assertEqual(public['monthly_verification']['due_date'],'2026-11-09')
        self.assertNotIn('manifest_id',json.dumps(public))

    def test_month_boundary_belongs_to_the_successful_backup_month(self):
        config=control.configuration(self.connection['media_backup'])
        candidate=verification.verification_candidate(config,date(2026,1,29),{}, {},'a'*32)
        self.assertEqual(candidate['slot'],'2026-01')
        self.assertEqual(candidate['due_date'],'2026-02-02')
        verification.validate_plan(candidate)

    def test_default_schedule_monday_and_legacy_inline_mode_remain_explicit(self):
        self.assertEqual(control.configuration(None)['monthly_verification']['weekday'],'monday')
        self.assertEqual(control.configuration({'weekday':'monday'})['monthly_verification']['weekday'],'after_backup')
        with self.assertRaises(BackupError):
            control.configuration({'weekday':'monday','monthly_verification':{'weekday':'monday'}})
