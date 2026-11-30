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
