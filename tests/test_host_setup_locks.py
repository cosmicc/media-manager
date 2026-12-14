"""Exercise setup exclusion with real flock descriptors on disposable hosts."""
from contextlib import contextmanager
import fcntl
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch

import media_backup_control as backup
from media_backup_common import ACTIVE_LOCK_FDS, BackupError
from scripts import host_setup
from scripts.maintenance_install import InstallError
from scripts.maintenance_uninstall import Uninstaller
from test_maintenance_install import InstallerFixture


class SetupLockTests(InstallerFixture):
    """Redirect host paths and commands; never mock flock or descriptor closing."""

    def setUp(self):
        super().setUp()
        self.host_os = SimpleNamespace(**vars(os))
        self.host_os.geteuid = lambda: 0
        def owned_descriptor(fd):
            fields = list(os.fstat(fd))
            fields[4] = 0
            return os.stat_result(fields)
        self.host_os.fstat = owned_descriptor
        self.checks = Uninstaller(self.paths, output=Mock())
        self.checks.processes = Mock(return_value=[])
        self.backup_path = self.paths.path('/run/lock/omv-media-backup.lock')
        self.backup_path.parent.mkdir(parents=True)
        self.private = self.paths.path('/var/lib/torrent-guard-maintenance')
        self.journal = self.private / 'lock'
        self.watch = self.paths.path('/var/lib/torrent-guard-array-watch/lock')
        self.array = self.paths.path('/var/lib/torrent-guard-maintenance-array/media-array.lock')
        for path in (self.watch, self.array):
            path.parent.mkdir(parents=True, mode=0o700)
            path.touch(mode=0o600)
        self.setup = self.paths.path('/run/lock/torrent-guard-setup-omv.lock')
        for name, value in (
            ('scripts.host_setup.Path', self.paths.path),
            ('scripts.host_setup.Uninstaller', Mock(return_value=self.checks)),
            ('scripts.host_setup.Installer', Mock(return_value=self.installer)),
            ('media_backup_control.LOCK', self.backup_path),
        ):
            context = patch(name, value)
            context.start()
            self.addCleanup(context.stop)

    def assert_locked(self, path):
        """An independently opened descriptor must conflict, even in this process."""
        with path.open('rb') as other:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def assert_released(self):
        for path in (self.setup, self.journal, self.watch, self.backup_path, self.array):
            if path.exists():
                with path.open('rb') as other:
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertFalse(ACTIVE_LOCK_FDS)

    def assert_install_locked(self):
        for path in (self.setup, self.journal, self.watch, self.backup_path, self.array):
            self.assert_locked(path)
        self.assertEqual(len(ACTIVE_LOCK_FDS), 1)

    @contextmanager
    def external_lock(self, path):
        """A separate process models standalone backup, SMART or array writers."""
        program = (
            'import fcntl,sys; f=open(sys.argv[1], "a+"); '
            'fcntl.flock(f, fcntl.LOCK_EX|fcntl.LOCK_NB); '
            'print("ready", flush=True); sys.stdin.read()'
        )
        process = subprocess.Popen([sys.executable, '-c', program, str(path)],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(process.stdout.readline().strip(), 'ready')
            yield
        finally:
            process.communicate('', timeout=10)
            self.assertEqual(process.returncode, 0)

    def test_fresh_omv_creates_backup_lock_once_and_holds_all_locks(self):
        self.assertFalse(self.backup_path.exists())
        with host_setup.idle_setup('omv'):
            self.assert_install_locked()
            self.assertEqual(self.backup_path.stat().st_mode & 0o777, 0o600)
        self.assert_released()

    def test_lock_order_acquires_backup_exactly_once_before_array(self):
        acquired = []
        real_flock = fcntl.flock

        def observe(stream, operation):
            acquired.append(Path(os.readlink(f'/proc/self/fd/{stream.fileno()}')))
            return real_flock(stream, operation)

        with patch.object(fcntl, 'flock', side_effect=observe):
            with host_setup.idle_setup('omv'):
                pass
        self.assertEqual(acquired, [self.setup, self.journal, self.watch,
                                    self.backup_path, self.array])
        self.assert_released()

    def test_active_usb_observer_prevents_bundle_upgrade(self):
        observer = self.paths.path('/var/lib/media-manager-usb-status/lock')
        observer.parent.mkdir(parents=True, mode=0o700)
        observer.touch(mode=0o600)
        with self.external_lock(observer):
            with self.assertRaisesRegex(InstallError, 'busy'):
                with host_setup.idle_setup('omv'):
                    self.fail('Observer must exclude helper replacement')
        with host_setup.idle_setup('omv'):
            self.assert_locked(observer)
        self.assert_released()

    def test_actual_independent_health_context_excludes_installer(self):
        config = backup.configuration({})
        config.update(enabled=True, daily_health_enabled=True)
        monitor = Mock()

        def sample():
            self.assert_locked(self.backup_path)
            with self.assertRaisesRegex(BackupError, str(self.backup_path)):
                with host_setup.idle_setup('omv'):
                    self.fail('Active independent SMART must prevent setup')
            raise RuntimeError('finish simulated SMART query')

        monitor.sample.side_effect = sample
        with (
            patch.object(backup, 'STATE', self.root),
            patch('maintenance.private_directory'),
            patch('media_backup_common.notification_context'),
            patch('media_backup_power.policy',
                  return_value={'enabled': False, 'manual_smart_allow_wake': False}),
            patch.object(backup.health, 'HealthMonitor', return_value=monitor),
        ):
            with self.assertRaisesRegex(RuntimeError, 'finish simulated SMART'):
                backup.independent_health(config)
        monitor.sample.assert_called_once()
        self.assert_released()

    def test_existing_unlocked_file_and_repeated_upgrades_preserve_inode_and_state(self):
        self.backup_path.write_bytes(b'legacy lock contents')
        identity = self.backup_path.stat().st_ino
        self.private.mkdir(parents=True, mode=0o700)
        state = self.private / 'state.json'
        contents = json.dumps({'schema': 1, 'active': False, 'retained': 'session'})
        state.write_text(contents)
        for _ in range(3):
            with host_setup.idle_setup('omv'):
                self.assert_install_locked()
            self.assert_released()
            self.assertEqual(self.backup_path.stat().st_ino, identity)
            self.assertEqual(self.backup_path.read_bytes(), b'legacy lock contents')
            self.assertEqual(state.read_text(), contents)

    def test_external_backup_and_smart_lock_refuse_install_and_release_earlier_locks(self):
        # Both legacy backup and independent SMART use this same flock contract.
        for activity in ('standalone backup', 'independent SMART'):
            with self.subTest(activity=activity):
                with self.external_lock(self.backup_path):
                    with self.assertRaisesRegex(BackupError, str(self.backup_path)):
                        with host_setup.idle_setup('omv'):
                            self.fail('An external writer must prevent installation')
                    self.assert_locked(self.backup_path)
                    for path in (self.setup, self.journal, self.watch):
                        with path.open('rb') as stream:
                            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assert_released()

    def test_busy_journal_watchdog_and_snapraid_array_locks(self):
        self.private.mkdir(parents=True, mode=0o700)
        self.journal.touch(mode=0o600)
        for path in (self.journal, self.watch, self.array):
            with self.subTest(path=path), self.external_lock(path):
                with self.assertRaisesRegex(InstallError, str(path)):
                    with host_setup.idle_setup('omv'):
                        self.fail('Busy runtime lock must prevent installation')
            self.assert_released()

    def test_running_snapraid_or_smart_process_prevents_installation(self):
        for activity in ('snapraid', 'smartctl'):
            with self.subTest(activity=activity):
                self.checks.processes.return_value = [activity]
                with self.assertRaisesRegex(InstallError, 'Maintenance/SnapRAID'):
                    with host_setup.idle_setup('omv'):
                        self.fail('Active operations must prevent installation')
        self.assertFalse(self.setup.exists())

    def test_idle_broker_allows_omv_upgrade_but_a_shared_reader_still_blocks_it(self):
        proc_root = self.root / 'proc'
        process = proc_root / '2332156'
        process.mkdir(parents=True)
        cmdline = process / 'cmdline'
        cmdline.write_bytes(b'python3\0/usr/local/sbin/media-maintenance\0music-read-broker\0'
                            b'--music-reader-user\0music-manager\0')
        self.checks.processes.side_effect = lambda **kwargs: Uninstaller.processes(
            self.checks, proc_root=proc_root, **kwargs)
        self.assertEqual(self.checks.processes(), ['2332156'])  # Removal still refuses.
        with host_setup.idle_setup('omv'):
            self.assert_install_locked()
        with self.array.open('rb') as reader:
            fcntl.flock(reader, fcntl.LOCK_SH | fcntl.LOCK_NB)
            with self.assertRaisesRegex(InstallError, str(self.array)), host_setup.idle_setup('omv'):
                self.fail('A live reader must prevent helper replacement')
        cmdline.write_bytes(b'python3\0/usr/local/sbin/media-maintenance\0tick\0music-read-broker\0')
        with self.assertRaisesRegex(InstallError, 'Maintenance/SnapRAID'), host_setup.idle_setup('omv'):
            self.fail('An unrelated broker argument must not exempt the scheduler')
        self.assert_released()

    def test_simultaneous_installer_refuses_without_releasing_first(self):
        with self.external_lock(self.setup):
            with self.assertRaisesRegex(InstallError, str(self.setup)):
                with host_setup.idle_setup('omv'):
                    self.fail('Concurrent installer must be refused')
            self.assert_locked(self.setup)
        self.assert_released()

    def test_installation_exception_releases_every_lock(self):
        with self.assertRaisesRegex(RuntimeError, 'installation failed'):
            with host_setup.idle_setup('omv'):
                self.assert_install_locked()
                raise RuntimeError('installation failed')
        self.assert_released()
        with host_setup.idle_setup('omv'):
            self.assert_install_locked()

    def test_media_host_does_not_create_backup_lock_but_respects_existing_one(self):
        with host_setup.idle_setup('media'):
            self.assertFalse(self.backup_path.exists())
            self.assert_locked(self.paths.path('/var/lib/torrent-guard-maintenance-agent/lock'))
        with self.external_lock(self.backup_path):
            with self.assertRaisesRegex(InstallError, str(self.backup_path)):
                with host_setup.idle_setup('media'):
                    self.fail('Existing media-host backup exclusion must remain')

    def test_uninstaller_keeps_existing_only_policy_and_backup_exclusion(self):
        with self.checks.locks([]):
            self.assertFalse(self.backup_path.exists())
        self.backup_path.touch()
        inode = self.backup_path.stat().st_ino
        with self.checks.locks([]):
            self.assert_locked(self.backup_path)
            self.assertFalse(ACTIVE_LOCK_FDS)
        with self.external_lock(self.backup_path):
            with self.assertRaisesRegex(InstallError, str(self.backup_path)):
                with self.checks.locks([]):
                    self.fail('Uninstall must refuse busy backup lock')
        self.assertEqual(self.backup_path.stat().st_ino, inode)
        self.assert_released()

    def test_entry_point_reports_backup_error_without_traceback(self):
        with (
            self.external_lock(self.backup_path),
            patch.object(sys, 'argv', ['install.py', 'omv', '--no-update']),
            patch.object(host_setup, 'os', self.host_os),
            patch('sys.stderr', new_callable=io.StringIO) as error,
        ):
            self.assertEqual(host_setup.main(), 1)
        self.assertIn('Setup stopped:', error.getvalue())
        self.assertIn('backup lock is busy', error.getvalue())
        self.assertIn(str(self.backup_path), error.getvalue())
        self.assertNotIn('Traceback', error.getvalue())
        self.assert_released()

    def test_checkout_update_releases_locks_before_reexecution_then_reacquires(self):
        def update(root):
            self.assert_install_locked()
            return True

        def reexecute(executable, arguments):
            self.assert_released()
            self.assertEqual(arguments[-2:], ['omv', '--no-update'])
            with patch.object(sys, 'argv', arguments[1:]):
                self.assertEqual(host_setup.main(), 0)

        with (
            patch.object(sys, 'argv', ['install.py', 'omv']),
            patch.object(host_setup, 'os', self.host_os),
            patch.object(host_setup, 'update_checkout', side_effect=update) as checkout,
            patch.object(host_setup.os, 'execv', side_effect=reexecute) as execute,
            patch.object(host_setup, 'install_omv',
                         side_effect=lambda installer: self.assert_install_locked()) as install,
            patch('scripts.library_install.install_library',
                  side_effect=lambda installer, enable: self.assert_install_locked()) as library,
        ):
            self.assertEqual(host_setup.main(), 0)
        checkout.assert_called_once()
        execute.assert_called_once()
        install.assert_called_once()
        library.assert_called_once_with(install.call_args.args[0], False)
        self.assert_released()


    def paused_library(self):
        """Create the same private waiting record on both sides of installer re-exec."""
        from scripts.library_upgrade import STATE, SETUP_REASON
        state = self.paths.path(str(STATE))
        state.mkdir(mode=0o700, parents=True)
        (state / "progress.json").write_text(json.dumps(dict(stage="Waiting", reason=SETUP_REASON)))
        (state / "control.json").write_text('{"enabled":false,"reviewed":false}')
        return state

    def test_paused_scan_restarts_once_after_fast_forward_and_all_lock_releases(self):
        state = self.paused_library()
        events = []

        def restart():
            self.assert_released()
            descriptor = os.open(state, os.O_DIRECTORY)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(descriptor)
            events.append("resume")

        def updated_python(executable, arguments):
            self.assert_released()
            self.assertEqual(events, [])
            with patch.object(sys, "argv", arguments[1:]):
                self.assertEqual(host_setup.main(), 0)

        with (
            patch.object(sys, "argv", ["install.py", "omv"]),
            patch.object(host_setup, "os", self.host_os),
            patch.object(host_setup, "update_checkout", return_value=True),
            patch.object(host_setup.os, "execv", side_effect=updated_python),
            patch.object(host_setup, "install_omv", side_effect=lambda installer: events.append("install")),
            patch("scripts.library_install.install_library", side_effect=lambda *args: events.append("library")),
            patch("scripts.library_upgrade.resume_library", side_effect=restart),
        ):
            self.assertEqual(host_setup.main(), 0)
        self.assertEqual(events, ["install", "library", "resume"])

    def test_no_immediate_resume_after_failure_or_for_an_idle_library(self):
        state = self.paused_library()
        with (
            patch.object(sys, "argv", ["install.py", "omv", "--no-update"]),
            patch.object(host_setup, "os", self.host_os),
            patch.object(host_setup, "install_omv", side_effect=InstallError("failure")) as install,
            patch("scripts.library_install.install_library"),
            patch("scripts.library_upgrade.resume_library") as restart,
            patch("sys.stderr", new_callable=io.StringIO),
        ):
            self.assertEqual(host_setup.main(), 1)
            self.assert_released()
            install.side_effect = None
            (state / "progress.json").unlink()
            self.assertEqual(host_setup.main(), 0)
            restart.assert_not_called()

    def test_playback_child_then_music_reader_drain_before_installation(self):
        self.paused_library()
        self.private.mkdir(mode=0o700, parents=True)
        self.journal.touch(mode=0o600)
        with self.journal.open("rb") as child, self.array.open("rb") as reader:
            fcntl.flock(child, fcntl.LOCK_EX)
            fcntl.flock(reader, fcntl.LOCK_SH)

            def release(_seconds):
                if not child.closed:
                    child.close()
                else:
                    self.assert_locked(self.journal)
                    reader.close()

            with patch("scripts.maintenance_uninstall.time.sleep", side_effect=release):
                with host_setup.idle_setup("omv") as paused:
                    self.assertTrue(paused)
                    self.assert_install_locked()
        self.assert_released()

    def test_failed_maintenance_or_competing_worker_prevents_pause(self):
        self.paused_library()
        self.private.mkdir(mode=0o700, parents=True)
        state = self.private / "state.json"
        state.write_text('{"schema":1,"active":true,"jobs":{"sync":"failed"}}')
        with patch("scripts.library_upgrade.pause_library") as pause:
            with self.assertRaises(InstallError), host_setup.idle_setup("omv"):
                self.fail("held maintenance")
            state.unlink()
            self.checks.processes.return_value = ["123", "456"]
            with patch("scripts.library_upgrade.library_tick", side_effect=lambda pid: pid == "123"):
                with self.assertRaises(InstallError), host_setup.idle_setup("omv"):
                    self.fail("other workers active")
            pause.assert_not_called()

    def held_state(self):
        """Create a failed journal whose saved recovery information must stay byte-identical."""
        from test_bundled_snapraid import root_info
        real_fstat = os.fstat
        context = patch('snapraid_guarded.os.fstat', side_effect=lambda fd:
                        root_info(real_fstat(fd)) if os.path.isdir(f'/proc/self/fd/{fd}')
                        or os.readlink(f'/proc/self/fd/{fd}').endswith('/snapraid-guarded.lock')
                        else real_fstat(fd))
        context.start()
        self.addCleanup(context.stop)
        self.private.mkdir(parents=True, mode=0o700, exist_ok=True)
        state = {'schema': 1, 'active': True, 'jobs': {'sync': 'complete', 'scrub': 'failed'},
                 'session': 'a' * 32, 'containers': {'sonarr': {'running': True}},
                 'job_failure': {'job': 'scrub', 'kind': 'preflight'}}
        path = self.private / 'state.json'
        path.write_text(json.dumps(state))
        path.chmod(0o600)
        return path

    def test_held_helper_repair_preserves_journal_and_all_lock_inodes(self):
        state = self.held_state()
        before = state.read_bytes()
        native = self.backup_path.parent / 'snapraid-guarded.lock'
        native.touch(mode=0o600)
        inode = native.stat().st_ino
        with patch('snapraid_guarded.LOCK', native):
            with host_setup.idle_setup('omv', repair_held_helpers=True):
                self.assert_install_locked()
                self.assert_locked(native)
                self.assertEqual(state.read_bytes(), before)
        self.assertEqual(native.stat().st_ino, inode)
        self.assertEqual(state.read_bytes(), before)
        self.assert_released()
        with self.assertRaises(InstallError):
            with host_setup.idle_setup('omv'):
                self.fail('Normal install must still refuse the hold')

    def test_held_helper_repair_refuses_native_contention_and_running_phase(self):
        state = self.held_state()
        native = self.backup_path.parent / 'snapraid-guarded.lock'
        with patch('snapraid_guarded.LOCK', native):
            with self.external_lock(native):
                with self.assertRaisesRegex(RuntimeError, 'holds the array lock'):
                    with host_setup.idle_setup('omv', repair_held_helpers=True):
                        self.fail('Native writer must exclude helper replacement')
        data = json.loads(state.read_text())
        data['jobs']['sync'] = 'running'
        state.write_text(json.dumps(data))
        with self.assertRaises(InstallError):
            with host_setup.idle_setup('omv', repair_held_helpers=True):
                self.fail('A running job must exclude repair')
        self.assert_released()

    def test_held_helper_repair_entrypoint_only_replaces_code(self):
        state = self.held_state()
        before = state.read_bytes()
        self.installer.helper()
        native = self.backup_path.parent / 'snapraid-guarded.lock'
        with (
            patch('snapraid_guarded.LOCK', native),
            patch.object(sys, 'argv', ['install.py', 'omv', '--no-update', '--repair-held-helpers']),
            patch.object(host_setup, 'os', self.host_os),
            patch.object(host_setup, 'UpgradeInstaller', return_value=self.installer),
            patch.object(self.installer, 'helper') as helper,
            patch.object(host_setup, 'install_omv') as setup,
            patch.object(host_setup, 'AppInstall') as app,
        ):
            self.assertEqual(host_setup.main(), 0)
        helper.assert_called_once_with()
        setup.assert_not_called()
        app.assert_not_called()
        self.assertEqual(state.read_bytes(), before)
        self.assert_released()


    def test_media_repair_requires_matching_failed_hold_and_preserves_marker(self):
        private = self.paths.path('/var/lib/torrent-guard-maintenance-agent')
        marker = self.paths.path('/config/torrent-guard/maintenance.json')
        for parent in (private, marker.parent):
            parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        state = {'schema': 1, 'active': True, 'role': 'docker', 'jobs': {},
                 'session': 'a' * 32, 'containers': {'sonarr': {'running': True}},
                 'detail': 'OMV maintenance held after failure; review OMV job logs'}
        journal = private / 'state.json'
        journal.write_text(json.dumps(state))
        journal.chmod(0o600)
        marker.write_text(json.dumps({'schema': 1, 'active': True, 'session': 'a' * 32, 'detail': state['detail']}))
        marker.chmod(0o600)
        before = (journal.read_bytes(), marker.read_bytes())
        with host_setup.idle_setup('media', repair_held_helpers=True):
            self.assert_locked(private / 'lock')
        self.assertEqual((journal.read_bytes(), marker.read_bytes()), before)
        marker.write_text(json.dumps({'schema': 1, 'active': True, 'session': 'b' * 32, 'detail': state['detail']}))
        with self.assertRaisesRegex(InstallError, 'matching active Guard marker'):
            with host_setup.idle_setup('media', repair_held_helpers=True):
                self.fail('Mismatched session must refuse helper replacement')


    def test_real_legacy_marker_allows_repair_without_rewriting_state(self):
        """Use the actual writer, which never published a session in the marker."""
        from maintenance import Coordinator
        private = self.paths.path('/var/lib/torrent-guard-maintenance-agent')
        marker = self.paths.path('/config/torrent-guard/maintenance.json')
        for parent in (private, marker.parent):
            parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        controller = Coordinator(private, marker)
        controller.state = {
            'schema': 1, 'active': True, 'role': 'docker', 'jobs': {},
            'session': 'a' * 32, 'date': '2026-12-02',
            'containers': {name: {'id': name + '-id', 'running': True, 'policy': 'unless-stopped'}
                           for name in ('sonarr', 'radarr')},
            'detail': 'OMV maintenance held after failure; review OMV job logs',
            'snapraid': {'updated_at': 1, 'current_jobs': {'sync': 'failed'}},
        }
        controller.save()
        self.assertNotIn('session', json.loads(marker.read_text()))
        before = (controller.path.read_bytes(), marker.read_bytes())
        with host_setup.idle_setup('media', repair_held_helpers=True):
            self.assert_locked(private / 'lock')
        self.assertEqual((controller.path.read_bytes(), marker.read_bytes()), before)
        # A stale/mismatched public projection is never upgraded into authorization.
        original = json.loads(marker.read_text())
        real_locks = self.checks.locks

        @contextmanager
        def changed_marker(journals, **kwargs):
            with real_locks(journals, **kwargs):
                marker.write_text(json.dumps({**original, 'detail': 'Changed while acquiring locks'}))
                yield

        with patch.object(self.checks, 'locks', side_effect=changed_marker):
            with self.assertRaisesRegex(InstallError, 'Guard hold changed during repair'):
                with host_setup.idle_setup('media', repair_held_helpers=True):
                    self.fail('Locked recheck must reject a changed marker')
        for change in ({'detail': 'Different hold'}, {'active': False}, {'schema': 2},
                       {'session': 'b' * 32}, {'snapraid': {'updated_at': 2}}):
            marker.write_text(json.dumps({**original, **change}))
            with self.subTest(change=change):
                with self.assertRaises(InstallError):
                    with host_setup.idle_setup('media', repair_held_helpers=True):
                        self.fail('Mismatched marker must refuse repair')
        marker.unlink()
        with self.assertRaises(InstallError):
            with host_setup.idle_setup('media', repair_held_helpers=True):
                self.fail('Missing marker must refuse repair')
