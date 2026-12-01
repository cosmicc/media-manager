"""Real temporary host-file migration without touching production configuration."""
import json
import unittest
from unittest.mock import patch

from scripts.host_setup import UpgradeInstaller, configure_omv_schedule
from scripts.maintenance_install import (FORCED, HELPER, LEGACY_HELPER, SOURCE,
                                         SUDO_RULE, InstallError)
from torrent_guard_array import WATCH_CRON, WATCH_SCHEDULE
import test_maintenance_install as fixtures
import test_host_setup as host


class CommandMigrationTests(fixtures.InstallerFixture):
    """Verify legacy removal ordering, exact recognition and rerun safety."""

    def setUp(self):
        super().setUp()
        self.installer = UpgradeInstaller(self.paths, self.ask, self.output)
        self.installer.required = lambda _commands: None
        self.installer.run = self.command
        self.legacy = self.paths.path(LEGACY_HELPER)
        self.legacy.parent.mkdir(parents=True, exist_ok=True)
        self.legacy.write_bytes(b'# older helper\n' + SOURCE.read_bytes())
        self.legacy.chmod(0o755)

    def test_bundle_installs_new_before_removing_old_preserving_state(self):
        state = self.paths.path('/var/lib/torrent-guard-maintenance/state.json')
        state.parent.mkdir(parents=True)
        state.write_text('{"active": false, "evidence": "preserved"}')
        self.installer.helper()
        self.assertTrue(self.legacy.exists())
        self.assertEqual(self.paths.path(HELPER).read_bytes(), SOURCE.read_bytes())
        self.installer.retire_legacy_helper()
        self.assertFalse(self.legacy.exists())
        self.installer.helper()
        self.installer.retire_legacy_helper()
        self.assertEqual(json.loads(state.read_text())['evidence'], 'preserved')

    def test_unrelated_or_changed_legacy_executable_is_preserved(self):
        self.legacy.write_text('# unrelated admin tool\n')
        with self.assertRaises(InstallError):
            self.installer.helper()
        self.assertFalse(self.paths.path(HELPER).exists())
        self.legacy.write_bytes(SOURCE.read_bytes())
        self.installer.helper()
        self.legacy.write_bytes(b'# changed concurrently\n' + SOURCE.read_bytes())
        with self.assertRaises(InstallError):
            self.installer.retire_legacy_helper()
        self.assertTrue(self.legacy.exists())

    def test_exact_monitor_cron_migrates_both_old_headers_and_command(self):
        path = self.paths.path(WATCH_CRON)
        path.parent.mkdir(parents=True)
        for header in ('media-manager', 'Torrent Guard'):
            path.write_text(WATCH_SCHEDULE.replace(HELPER, LEGACY_HELPER).replace('media-manager', header))
            path.chmod(0o644)
            self.installer.schedule(WATCH_CRON, WATCH_SCHEDULE)
            self.assertEqual(path.read_text(), WATCH_SCHEDULE)
        path.write_text(WATCH_SCHEDULE.replace(HELPER, LEGACY_HELPER).replace('* * * * *', '*/5 * * * *'))
        before = path.read_bytes()
        with self.assertRaises(InstallError):
            self.installer.schedule(WATCH_CRON, WATCH_SCHEDULE)
        self.assertEqual(path.read_bytes(), before)

    def test_unmigrated_tick_prevents_legacy_removal(self):
        self.installer.helper()
        path = self.paths.path('/etc/cron.d/custom-maintenance')
        path.parent.mkdir(parents=True)
        path.write_text('* * * * * root ' + LEGACY_HELPER + ' tick\n')
        with self.assertRaises(InstallError):
            self.installer.retire_legacy_helper()
        self.assertTrue(self.legacy.exists())

    def test_media_upgrade_migrates_restricted_key_and_sudo_before_removal(self):
        # Fresh setup supplies the baseline service layout and fake Docker/SSH.
        self.legacy.unlink()
        self.installer.docker(fixtures.sample_key(), None)
        authorized = self.paths.path('/var/lib/guard-maintenance-ssh/.ssh/authorized_keys')
        sudo = self.paths.path('/etc/sudoers.d/torrent-guard-maintenance')
        authorized.write_text('from="192.0.2.10",' + FORCED.replace(HELPER, LEGACY_HELPER) + fixtures.sample_key() + '\n')
        sudo.chmod(0o600)
        sudo.write_text(SUDO_RULE.replace(HELPER, LEGACY_HELPER))
        sudo.chmod(0o440)
        self.legacy.write_bytes(SOURCE.read_bytes())
        self.legacy.chmod(0o755)
        with patch("scripts.host_setup.os.chown"), patch("scripts.app_install.os.fchown"):
            self.installer.docker(None, None)
        self.assertEqual(authorized.read_text(), 'from="192.0.2.10",' + FORCED + fixtures.sample_key() + '\n')
        self.assertEqual(sudo.read_text(), SUDO_RULE)
        self.assertFalse(self.legacy.exists())
        self.assertTrue(any(command[0] == 'visudo' for command in self.commands))

    def test_failed_media_setup_retains_old_entry_point(self):
        with patch.object(self.installer, 'run', side_effect=InstallError('fixture failure')):
            with self.assertRaises(InstallError):
                self.installer.docker(fixtures.sample_key(), None)
        self.assertTrue(self.legacy.exists())


class NativeScheduleMigrationTests(unittest.TestCase):
    """Reuse OMV's strict update fixture to exercise existing coordinator IDs."""

    setUp = host.ScheduleTests.setUp
    command = host.ScheduleTests.command

    def test_legacy_native_job_updates_in_place_without_duplicate_creation(self):
        self.jobs.append({'uuid': 'old-coordinator', 'command': LEGACY_HELPER + ' tick', 'enable': True})
        configure_omv_schedule(self.installer, self.execute)
        jobs = [row for row in self.jobs if row['command'].endswith(' tick')]
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]['uuid'], 'old-coordinator')
        self.assertIn(HELPER + ' tick', jobs[0]['command'])
        self.assertFalse(any('--defaults' in call.args[0] for call in self.execute.call_args_list))

    def test_mixed_duplicate_coordinators_refuse_without_updates(self):
        self.jobs.extend([{'uuid': 'old', 'command': LEGACY_HELPER + ' tick', 'enable': True},
                          {'uuid': 'new', 'command': HELPER + ' tick', 'enable': True}])
        with self.assertRaises(InstallError):
            configure_omv_schedule(self.installer, self.execute)
        self.assertFalse(any('update' in call.args[0] for call in self.execute.call_args_list))
