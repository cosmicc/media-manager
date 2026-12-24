"""Run installed backup commands without the checkout on Python's import path."""
import json
import os
from pathlib import Path
import subprocess
import sys
import textwrap

from scripts.maintenance_install import HELPER
from test_maintenance_install import InstallerFixture


# Run the actual extensionless entry point in an isolated interpreter. Only
# root identity checks are adapted to unprivileged fixture ownership; config
# parsing, backup snapshot generation and module resolution remain real.
INSTALLED_COMMAND = textwrap.dedent('''\
    import json
    import os
    from pathlib import Path
    import runpy
    import subprocess
    import sys
    from types import SimpleNamespace
    from unittest.mock import patch

    entry, config, state, backup_state, command = map(Path, sys.argv[1:])
    command = str(command)
    sys.path.insert(0, str(entry.parent))
    assert not (entry.parent / 'maintenance.py').exists()
    import media_backup_common as common
    import media_backup_retention as retention
    assert Path(retention.__file__).parent == entry.parent
    import media_backup_control as control
    import media_backup_power as power
    for module in (common, control, power):
        module.STATE = backup_state
    common.notification_context(config_path=config)
    original_lstat = Path.lstat

    def owned_config(path):
        info = original_lstat(path)
        if path == config:
            return SimpleNamespace(st_mode=info.st_mode, st_uid=0)
        return info

    sys.argv = [str(entry), command, '--config', str(config), '--state-dir', str(state)]
    with patch.object(os, 'geteuid', return_value=0), patch.object(Path, 'lstat', owned_config), patch.object(subprocess, 'run', side_effect=AssertionError('Status must not launch host commands')):
        try:
            runpy.run_path(str(entry), run_name='__main__')
        except SystemExit as result:
            assert result.code == 0, result.code
        else:
            raise AssertionError('Installed command did not exit')
        coordinator = sys.modules['maintenance']
        assert Path(coordinator.__file__) == entry
        assert coordinator.__name__ == '__main__'
        # Exercise the notification sidecar's lazy imports without sending a
        # message: the fixture deliberately contains no Pushover credentials.
        assert common.notify('Fixture', 'No delivery') is False
''')


class InstalledMaintenanceTests(InstallerFixture):
    """Install the real bundle and execute commands from an unrelated directory."""

    def setUp(self):
        super().setUp()
        self.installer.helper()
        self.entry = self.paths.path(HELPER)
        self.state = self.root / 'coordinator-state'
        self.state.mkdir(mode=0o700)
        self.backup_state = self.root / 'backup-state'
        self.backup_state.mkdir(mode=0o700)
        self.config = self.root / 'config.json'
        self.config.write_text('{}')
        self.config.chmod(0o600)

    def installed_status(self, settings):
        """Return real CLI JSON and assert status did not mutate saved files."""
        self.config.write_text(json.dumps(settings))
        before = self.snapshot(self.root)
        result = subprocess.run(
            [sys.executable, '-I', '-B', '-c', INSTALLED_COMMAND,
             str(self.entry), str(self.config), str(self.state),
             str(self.backup_state), 'backup-status'],
            cwd=self.root, env={**os.environ, 'PYTHONPATH': ''},
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, '')
        self.assertEqual(self.snapshot(self.root), before)
        return json.loads(result.stdout)

    def test_installed_backup_status_with_missing_configuration(self):
        report = self.installed_status({})
        self.assertFalse(report['enabled'])
        self.assertEqual(report['status'], 'idle')
        self.assertIsNone(report['next_session'])

    def test_installed_broker_command_imports_its_sidecar_and_requires_enrollment(self):
        command = textwrap.dedent('''\
            import os
            import runpy
            from pathlib import Path
            import sys
            from unittest.mock import patch

            entry = Path(sys.argv[1])
            sys.path.insert(0, str(entry.parent))
            sys.argv = [str(entry), 'music-read-broker']
            with patch.object(os, 'geteuid', return_value=0):
                runpy.run_path(str(entry), run_name='__main__')
        ''')
        result = subprocess.run([sys.executable, '-I', '-B', '-c', command, str(self.entry)],
                                cwd=self.root, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('The Music Manager read broker could not start', result.stderr)
        self.assertNotIn('Traceback', result.stderr)

    def test_installed_backup_status_with_registered_enabled_configuration(self):
        report = self.installed_status({'media_backup': {
            'enabled': True,
            'sources': {'movies': '/fixture/movies', 'tv_shows': '/fixture/tv'},
            'source_mounts': {'movies': {}, 'tv_shows': {}},
            'backup_mount': '/fixture/usb',
            'backup_uuid': 'fixture-usb',
            'power_management': {'enabled': False},
        }})
        self.assertTrue(report['enabled'])
        self.assertEqual(report['status'], 'idle')
        self.assertIsNotNone(report['next_session'])

    def test_installed_backup_status_preserves_existing_session(self):
        journal = self.state / 'state.json'
        journal.write_text(json.dumps({
            'schema': 1, 'active': False, 'role': 'omv', 'containers': {},
            'date': '2026-11-26', 'detail': 'Completed',
            'jobs': {'sync': 'complete', 'media_backup': 'complete'},
            'backup_result': 'complete',
        }))
        report = self.installed_status({})
        self.assertEqual(report['status'], 'complete')
        self.assertEqual(report['result'], 'complete')


INSTALLED_CANCEL_COMMAND = textwrap.dedent('''\
    import json, os, runpy, subprocess, sys
    from contextlib import ExitStack
    from pathlib import Path
    from types import SimpleNamespace
    from unittest.mock import patch
    entry, config, state = map(Path, sys.argv[1:4])
    mode = sys.argv[4]
    confirmed = mode != 'unconfirmed'
    sys.path.insert(0, str(entry.parent))
    assert not (entry.parent / 'maintenance.py').exists()
    import maintenance_cancel as cancel
    import media_backup_control as control
    import snapraid_guarded as guarded
    control.LOCK = state.parent / 'backup.lock'
    guarded.LOCK = state.parent / 'native.lock'
    guarded.ARRAY_DIRECTORY = state.with_name(state.name + '-array')
    if mode == 'integrity-hold':
        guarded.ARRAY_DIRECTORY.mkdir(mode=0o700)
        intent = guarded.ARRAY_DIRECTORY / 'integrity-sync.json'
        intent.write_text(json.dumps({'pending': True}))
        intent.chmod(0o600)
    workflow_class = guarded.Workflow
    def workflow(**kwargs):
        instance = object.__new__(workflow_class)
        instance.stack = ExitStack()
        return instance
    original_lstat, original_fstat = Path.lstat, os.fstat
    def root_info(info):
        fields = {name: getattr(info, name) for name in dir(info) if name.startswith('st_')}
        fields['st_uid'] = 0
        return SimpleNamespace(**fields)
    def health(coordinator, workflow):
        assert sys.modules['maintenance'].__file__ == str(entry)
        assert len(workflow.fds) == 4  # Journal, backup, array and native exclusion.
    def remote(command, **kwargs):
        action = command[-1].split()[0]
        assert action.startswith('array_status:') or action == 'cancel_finish'
        assert mode != 'integrity-hold' or action != 'cancel_finish'
        current = json.loads((state/'state.json').read_text())
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps({
            'ok': True, 'session': current['session'],
            'active': False if action == 'cancel_finish' else current['active'],
            'cancelled': action == 'cancel_finish'}))
    sys.argv = [str(entry), 'cancel', '--config', str(config), '--state-dir', str(state)]
    if confirmed: sys.argv.append('--confirm-jobs-stopped')
    with (patch.object(os, 'geteuid', return_value=0),
          patch.object(Path, 'lstat', lambda path: root_info(original_lstat(path))),
          patch.object(os, 'fstat', lambda fd: root_info(original_fstat(fd))),
          patch.object(cancel, 'assert_workers_stopped'),
          patch.object(cancel, 'production_health', side_effect=health),
          patch.object(guarded, 'Workflow', side_effect=workflow),
          patch.object(subprocess, 'run', side_effect=remote)):
        runpy.run_path(str(entry), run_name='__main__')
''')


class InstalledCancellationTests(InstallerFixture):
    """The real extensionless CLI loads the installed cancellation sidecar and canonical alias."""

    def test_installed_cancel_requires_confirmation_then_records_cancelled(self):
        self.installer.helper()
        entry = self.paths.path(HELPER)
        state = self.root / 'coordinator'
        state.mkdir(mode=0o700)
        config = self.root / 'omv.json'
        config.write_text(json.dumps({'host': 'fixture.invalid', 'identity_file': '/fixture/key',
                                     'known_hosts_file': '/fixture/known-hosts'}))
        config.chmod(0o600)
        journal = state / 'state.json'
        journal.write_text(json.dumps({'schema': 1, 'role': 'omv', 'containers': {}, 'active': True,
            'date': '2026-12-02', 'session': 'a' * 32, 'detail': 'Failed', 'jobs': {'sync': 'failed'}}))
        journal.chmod(0o600)
        original = journal.read_bytes()
        for confirmation, code, diagnostic in (
                ('unconfirmed', 2, 'requires --confirm-jobs-stopped'),
                ('integrity-hold', 1, 'sync was interrupted or failed'),
                ('confirmed', 0, '')):
            result = subprocess.run([sys.executable, '-I', '-B', '-c', INSTALLED_CANCEL_COMMAND,
                                    str(entry), str(config), str(state), confirmation],
                                    cwd=self.root, env={**os.environ, 'PYTHONPATH': ''},
                                    capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, code, result.stderr)
            if code:
                self.assertIn(diagnostic, result.stderr)
            if confirmation == 'unconfirmed':
                self.assertEqual(journal.read_bytes(), original)
            if confirmation == 'integrity-hold':
                held = json.loads(journal.read_text())
                self.assertTrue(held['active'])
                self.assertEqual(held['jobs'], {'sync': 'failed'})
                self.assertNotIn('cancellation', held)
                # Verify refusal left the intent intact before clearing the test fixture.
                intent = state.with_name(state.name + '-array') / 'integrity-sync.json'
                self.assertEqual(json.loads(intent.read_text()), {'pending': True})
                intent.unlink()
        saved = json.loads(journal.read_text())
        self.assertFalse(saved['active'])
        self.assertEqual(saved['jobs']['sync'], 'cancelled')
        self.assertEqual(saved['disposition'], 'cancelled')
