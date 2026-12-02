"""Independent USB telemetry must never acquire control over maintenance holds."""
import base64
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import maintenance
import media_backup_control as control
import media_backup_power as power
from media_backup_common import ACTIVE_LOCK_FDS, BackupError


class ObservationTests(unittest.TestCase):
    """Use real atomic files and restricted payloads, with emulated hardware."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.marker = self.root / 'maintenance.json'
        self.db = self.root / 'guard.db'
        self.payload = {'enabled': True, 'updated_at': 200,
                        'power_management': {'observed_at': 199, 'mounted': False,
                                             'connected': True, 'power_state': 'standby'}}

    def request(self, payload=None):
        encoded = base64.urlsafe_b64encode(json.dumps(payload or self.payload).encode()).decode()
        return 'backup_observation:' + encoded + ' ' + 'a' * 32

    def test_first_publication_needs_no_session_and_never_controls_docker(self):
        with patch.object(maintenance, 'Coordinator', side_effect=AssertionError('control path')):
            result = maintenance.agent_request(self.request(), self.root / 'agent', self.marker)
        self.assertTrue(result['telemetry'])
        self.assertFalse(self.marker.exists())
        public = maintenance.read_maintenance(self.db)
        self.assertFalse(public['active'])
        self.assertEqual(public['media_backup'], self.payload)

    def test_telemetry_cannot_clear_active_or_unreadable_safety_marker(self):
        for marker in ({'schema': 1, 'active': True, 'detail': 'Held after failure'}, 'broken'):
            self.marker.write_text(json.dumps(marker))
            maintenance.agent_request(self.request(), self.root / 'agent', self.marker)
            self.assertTrue(maintenance.read_maintenance(self.db)['active'])
            self.assertEqual(json.loads(self.marker.read_text()), marker)

    def test_invalid_or_oversized_or_app_certifying_payload_rejected(self):
        for payload in (dict(self.payload, power_management={'power_state': 'wake'}),
                        dict(self.payload, sonarr_running=True), dict(self.payload, lidarr_running=True),
                        dict(self.payload, current_file='x' * 70000)):
            with self.assertRaises(maintenance.MaintenanceError):
                maintenance.agent_request(self.request(payload), self.root, self.marker)
        self.assertFalse((self.root / 'media-backup-status.json').exists())

    def test_stale_or_malformed_sidecar_does_not_replace_newer_results(self):
        self.marker.write_text(json.dumps({'schema': 1, 'active': True, 'detail': 'Hold',
                                          'media_backup': {'updated_at': 300, 'enabled': False}}))
        maintenance.agent_request(self.request(), self.root, self.marker)
        self.assertFalse(maintenance.read_maintenance(self.db)['media_backup']['enabled'])
        (self.root / 'media-backup-status.json').write_text('broken')
        self.assertTrue(maintenance.read_maintenance(self.db)['active'])

    def test_observer_uses_current_idle_configuration_and_frozen_active_configuration(self):
        state_dir = self.root / 'coordinator'
        state_dir.mkdir()
        observed_dir = self.root / 'observer'
        current = {'enabled': True}
        frozen = {'enabled': False}
        for index, active in enumerate((False, True)):
            journal = state_dir / 'state.json'
            journal.write_text(json.dumps({'active': active, 'media_backup_config': frozen}))
            journal.chmod(0o600)
            selected = []
            def snapshot(config, state):
                selected.append(config)
                return {'enabled': config['enabled'], 'updated_at': 200, 'power_management': {}}
            def send(command, **kwargs):
                request = command[-1]
                nonce = request.rsplit(' ', 1)[1]
                self.assertNotIn('begin', request)
                return subprocess.CompletedProcess(command, 0, json.dumps(
                    {'ok': True, 'session': nonce, 'watching': True} if request.startswith('backup_interest ')
                    else {'ok': True, 'session': nonce, 'telemetry': True}))
            with patch.object(maintenance, 'private_directory', lambda p: p.mkdir(exist_ok=True)), \
                    patch.object(maintenance, 'root_config', lambda p: json.loads(p.read_text())), \
                    patch.object(control, 'configuration', return_value=current), \
                    patch.object(control, 'snapshot', snapshot), \
                    patch.object(power, 'live_observation', return_value=self.payload['power_management']), \
                    patch.object(maintenance, 'ssh_command', lambda settings, request: ['ssh', request]), \
                    patch.object(maintenance.subprocess, 'run', send), \
                    patch.object(maintenance.time, 'time', return_value=1000 + index * 60):
                # Unit tests run as a normal checkout owner; only this test lock's
                # owner check is emulated, production still requires root.
                with patch.object(maintenance.os, 'fstat', return_value=type('Info', (), {'st_mode': 0o100600, 'st_uid': 0})()):
                    maintenance.observe_backup({}, state_dir, observed_dir)
            self.assertEqual(selected, [frozen if active else current])
            self.assertFalse(ACTIVE_LOCK_FDS)

    def test_idle_publisher_uses_current_enabled_settings(self):
        coordinator = object.__new__(maintenance.RemoteCoordinator)
        coordinator.state = {'active': False, 'media_backup_config': {'enabled': False}}
        coordinator.backup_settings = {'enabled': True}
        coordinator.remote = Mock()
        with patch.object(control, 'snapshot', return_value={'enabled': True}) as snapshot:
            coordinator.publish_backup()
        snapshot.assert_called_once_with(coordinator.backup_settings, coordinator.state)
        coordinator.remote.assert_called_once()

    def test_mount_observation_rejects_another_filesystem_at_usb_directory(self):
        mountinfo = self.root / 'mountinfo'
        mountinfo.write_text('22 1 8:3 / /usb rw - xfs /dev/sdz3 rw\n')
        config = {'backup_mount': '/usb', 'smart_device_type': 'sat', 'power_management': {}}
        disk = type('Disk', (), {'partition_number': os.makedev(8, 2), 'device': '/dev/disk/by-id/usb-test'})()
        with patch.object(power, 'MOUNTINFO', mountinfo), patch.object(power, 'target', return_value=disk), \
                patch.object(power, 'unchanged'), \
                patch.object(power, 'cmd', return_value=subprocess.CompletedProcess([], 2, 'Device is in STANDBY mode, exit(2)\n', '')):
            self.assertIsNone(power.live_observation(config)['mounted'])
            disk.partition_number = os.makedev(8, 3)
            self.assertTrue(power.live_observation(config)['mounted'])

    def test_live_query_never_writes_or_uses_waking_fallback(self):
        config = {'smart_device_type': 'sat', 'power_management': {}}
        disk = Mock(device='/dev/disk/by-id/usb-test')
        result = subprocess.CompletedProcess([], 2, 'Device is in STANDBY mode, exit(2)\n', '')
        with patch.object(power, 'mounted', return_value=False), \
                patch.object(power, 'target', return_value=disk), \
                patch.object(power, 'unchanged'), patch.object(power, 'saved', return_value={}), \
                patch.object(power, 'cmd', return_value=result) as command, \
                patch.object(power, 'save', side_effect=AssertionError('journal write')):
            observation = power.live_observation(config)
        self.assertEqual(observation['power_state'], 'standby')
        self.assertFalse(observation['mounted'])
        self.assertGreater(observation['observed_at'], 0)
        self.assertEqual(command.call_args.args,
                         ('smartctl', '-n', 'standby', '-d', 'sat', disk.device))
        self.assertEqual(command.call_count, 1)

    def test_unknown_or_unsupported_never_retries_or_claims_standby(self):
        config = {'smart_device_type': 'sat', 'power_management': {}}
        with patch.object(power, 'mounted', return_value=False), \
                patch.object(power, 'target', return_value=Mock()), \
                patch.object(power, 'saved', return_value={'probe_result': 'unsupported', 'probe_format': 2}), \
                patch.object(power, 'unchanged'), \
                patch.object(power, 'cmd', return_value=subprocess.CompletedProcess([], 2, 'CHECK POWER MODE not supported', '')) as command:
            self.assertEqual(power.live_observation(config)['power_state'], 'unknown')
            self.assertEqual(command.call_count, 1)
        with patch.object(power, 'mounted', return_value=False), \
                patch.object(power, 'target', side_effect=BackupError('unsafe alias')), \
                patch.object(power, 'cmd', side_effect=AssertionError('unsafe probe')):
            self.assertEqual(power.live_observation(config)['power_state'], 'unknown')


if __name__ == '__main__':
    unittest.main()
