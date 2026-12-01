"""Viewer leases gate non-waking telemetry, never maintenance safety decisions."""
from http.client import HTTPConnection
import ipaddress
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import maintenance
import media_backup_control as control
import media_backup_power as power
from status_web import StatusCache, StatusServer, UsbViewers


class ViewerLeaseTests(unittest.TestCase):
    """Exercise actual aggregate sidecars and independent root-agent reads."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.viewers = UsbViewers(self.root / 'db')

    def test_two_viewers_hide_and_expire_without_cancelling_each_other(self):
        with patch('time.time', return_value=1000), patch('time.monotonic', return_value=100):
            self.viewers.update('a' * 32, True)
            self.viewers.update('b' * 32, True)
            self.viewers.update('a' * 32, False)
            self.assertTrue(maintenance.usb_viewers_active(self.root))
        with patch('time.time', return_value=1046):
            self.assertFalse(maintenance.usb_viewers_active(self.root))
        with patch('time.time', return_value=1001), patch('time.monotonic', return_value=101):
            self.viewers.update('b' * 32, False)
            self.assertFalse(maintenance.usb_viewers_active(self.root))
        self.assertFalse((self.root / 'maintenance.json').exists())
        self.assertNotIn('a' * 32, (self.root / maintenance.USB_VIEW_LEASE_FILE).read_text())

    def test_deferred_presence_has_no_io_and_reports_publication_failure(self):
        with patch.object(maintenance, 'atomic_json', side_effect=OSError('private path')) as write:
            self.viewers.update('a' * 32, True, persist=False)
            write.assert_not_called()
            self.assertTrue(self.viewers.status()['viewer_active'])
            self.assertFalse(self.viewers.status()['lease_ready'])
            with self.assertRaises(OSError):
                self.viewers.publish()
            self.assertTrue(self.viewers.status()['signal_error'])
        self.viewers.publish()
        self.assertTrue(self.viewers.status()['lease_ready'])
        self.assertFalse(self.viewers.status()['signal_error'])
        with patch.object(maintenance, 'atomic_json') as write:
            self.viewers.publish()
            write.assert_not_called()
        self.viewers.update('a' * 32, False, persist=False)
        self.viewers.publish()
        self.assertFalse(maintenance.usb_viewers_active(self.root))

    def test_invalid_future_missing_and_linked_leases_fail_closed(self):
        path = self.root / maintenance.USB_VIEW_LEASE_FILE
        self.assertFalse(maintenance.usb_viewers_active(self.root))
        for data in ('bad', {'updated_at': 1001, 'expires_at': 1045},
                     {'updated_at': 1000, 'expires_at': 1046},
                     {'updated_at': 1000, 'expires_at': float('nan')},
                     {'updated_at': True, 'expires_at': 1045}):
            path.write_text(json.dumps(data))
            with patch('time.time', return_value=1000):
                self.assertFalse(maintenance.usb_viewers_active(self.root))
        path.unlink()
        (self.root / 'other').write_text('{"updated_at":1000,"expires_at":1045}')
        path.symlink_to(self.root / 'other')
        with patch('time.time', return_value=1000):
            self.assertFalse(maintenance.usb_viewers_active(self.root))

    def test_viewer_count_is_bounded_and_expired_slots_are_reused(self):
        with patch('time.time', return_value=1000), patch('time.monotonic', return_value=100):
            for index in range(64):
                self.viewers.update(f'{index:032x}', True)
            with self.assertRaises(ValueError):
                self.viewers.update('f' * 32, True)
        with patch('time.time', return_value=1046), patch('time.monotonic', return_value=146):
            self.viewers.update('f' * 32, True)
            self.assertEqual(len(self.viewers.viewers), 1)

    def test_interest_verb_needs_no_session_and_never_constructs_coordinator(self):
        with patch.object(maintenance, 'Coordinator', side_effect=AssertionError('control')):
            reply = maintenance.agent_request('backup_interest ' + 'a' * 32,
                                               status_file=self.root / 'maintenance.json')
        self.assertEqual(reply, {'ok': True, 'session': 'a' * 32, 'watching': False})
        self.assertEqual(list(self.root.iterdir()), [])

    def test_newer_publication_keeps_actual_live_observation(self):
        marker = {'schema': 1, 'active': True, 'detail': 'Maintenance held',
                  'media_backup': {'updated_at': 300, 'enabled': True,
                                   'power_management': {'updated_at': 100, 'power_state': 'unknown'}}}
        (self.root / 'maintenance.json').write_text(json.dumps(marker))
        telemetry = {'updated_at': 200, 'enabled': True, 'power_management':
                     {'observed_at': 199, 'power_state': 'standby', 'mounted': False}}
        (self.root / 'media-backup-status.json').write_text(json.dumps(telemetry))
        public = maintenance.read_maintenance(self.root / 'db')
        self.assertTrue(public['active'])
        self.assertEqual(public['media_backup']['updated_at'], 300)
        self.assertEqual(public['media_backup']['power_management']['power_state'], 'standby')
        marker['media_backup']['power_management'] = {'updated_at': 250, 'power_state': 'active'}
        (self.root / 'maintenance.json').write_text(json.dumps(marker))
        self.assertEqual(maintenance.read_maintenance(self.root / 'db')['media_backup']['power_management']['power_state'], 'active')

    def test_idle_observer_never_reads_reports_or_touches_hardware(self):
        def send(command, **kwargs):
            request, nonce = command[-1].split()
            self.assertEqual(request, 'backup_interest')
            return subprocess.CompletedProcess(command, 0, json.dumps({'ok': True, 'session': nonce, 'watching': False}))
        with patch.object(maintenance, 'private_directory', lambda p: p.mkdir(exist_ok=True)), \
                patch.object(maintenance.os, 'fstat', return_value=type('Info', (), {'st_mode': 0o100600, 'st_uid': 0})()), \
                patch.object(maintenance, 'ssh_command', lambda settings, request: ['ssh', request]), \
                patch.object(maintenance.subprocess, 'run', send), \
                patch.object(control, 'snapshot', side_effect=AssertionError('report read')), \
                patch.object(power, 'live_observation', side_effect=AssertionError('device query')):
            maintenance.observe_backup({}, self.root / 'coordinator', self.root / 'observer')
        self.assertEqual([p.name for p in (self.root / 'observer').iterdir()], ['lock'])

    def test_observer_shares_one_attempt_per_calendar_minute(self):
        published = []
        def send(command, **kwargs):
            request = command[-1]
            nonce = request.rsplit(' ', 1)[1]
            if request.startswith('backup_interest '):
                reply = {'ok': True, 'session': nonce, 'watching': True}
            else:
                published.append(request)
                reply = {'ok': True, 'session': nonce, 'telemetry': True}
            return subprocess.CompletedProcess(command, 0, json.dumps(reply))
        with patch.object(maintenance, 'private_directory', lambda p: p.mkdir(exist_ok=True)), \
                patch.object(maintenance.os, 'fstat', return_value=type('Info', (), {'st_mode': 0o100600, 'st_uid': 0})()), \
                patch.object(maintenance, 'root_config', lambda p: json.loads(p.read_text())), \
                patch.object(maintenance, 'ssh_command', lambda settings, request: ['ssh', request]), \
                patch.object(maintenance.subprocess, 'run', send), \
                patch.object(control, 'configuration', return_value={'enabled': True}), \
                patch.object(control, 'snapshot', return_value={'enabled': True, 'updated_at': 1000, 'power_management': {}}), \
                patch.object(power, 'live_observation', return_value={'observed_at': 1000}) as probe:
            for now in (1000, 1001, 1019, 1020):
                with patch('time.time', return_value=now):
                    maintenance.observe_backup({}, self.root / 'coordinator', self.root / 'observer')
            self.assertEqual(probe.call_count, 2)
            self.assertEqual(len(published), 2)


class ViewerHTTPTests(unittest.TestCase):
    """Real HTTP validates token/origin/body gates and writes no device data."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.server = StatusServer(('127.0.0.1', 0), StatusCache(),
                                   (ipaddress.ip_network('127.0.0.1/32'),), self.root / 'db')
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def request(self, payload=None, **overrides):
        connection = HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
        headers = {'Origin': f'http://127.0.0.1:{self.server.server_port}',
                   'Content-Type': 'application/json', 'X-CSRF-Token': self.server.csrf_token}
        headers.update(overrides)
        try:
            connection.request('POST', '/api/usb-viewing', json.dumps(payload or {'viewer': 'a' * 32, 'visible': True}), headers)
            response = connection.getresponse()
            response.read()
            return response.status
        finally:
            connection.close()

    def status_request(self, headers=None, method='GET'):
        connection = HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
        try:
            connection.request(method, '/api/status', headers=headers or {})
            response = connection.getresponse()
            body = response.read()
            self.assertEqual(response.status, 200)
            return json.loads(body) if body else None
        finally:
            connection.close()

    def test_status_presence_survives_proxy_host_rewrite_without_token_or_io(self):
        headers = {'Host': '127.0.0.1:8080', 'Origin': 'https://monitor.example.invalid',
                   'Sec-Fetch-Site': 'same-origin', 'X-Media-Manager-Viewer': 'a' * 32,
                   'X-Media-Manager-Visible': '1'}
        with patch.object(maintenance, 'atomic_json', side_effect=AssertionError('HTTP write')), \
                patch.object(power, 'live_observation', side_effect=AssertionError('HTTP probe')):
            payload = self.status_request(headers)
        self.assertTrue(payload['usb_monitor']['viewer_accepted'])
        self.assertEqual(list(self.root.iterdir()), [])
        self.server.usb_viewers.publish()
        self.assertTrue(maintenance.usb_viewers_active(self.root))
        headers['X-Media-Manager-Visible'] = '0'
        self.status_request(headers, method='HEAD')
        self.server.usb_viewers.publish()
        self.assertFalse(maintenance.usb_viewers_active(self.root))

    def test_plain_and_cross_site_status_reads_do_not_register_viewers(self):
        self.assertFalse(self.status_request()['usb_monitor']['viewer_accepted'])
        for headers in (
            {'Sec-Fetch-Site': 'cross-site', 'X-Media-Manager-Viewer': 'a' * 32,
             'X-Media-Manager-Visible': '1'},
            {'X-Media-Manager-Viewer': '../bad', 'X-Media-Manager-Visible': '1'},
            {'X-Media-Manager-Viewer': 'a' * 32, 'X-Media-Manager-Visible': 'true'},
        ):
            result = self.status_request(headers)['usb_monitor']
            self.assertFalse(result['viewer_accepted'])
            self.assertEqual(result['reason'], 'request_rejected')
        self.assertFalse(self.server.usb_viewers.status()['viewer_active'])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_valid_heartbeat_and_hide_only_write_viewer_lease(self):
        with patch('media_backup_power.live_observation', side_effect=AssertionError('HTTP probe')):
            self.assertEqual(self.request(), 200)
            self.assertTrue(maintenance.usb_viewers_active(self.root))
            self.assertEqual(self.request({'viewer': 'a' * 32, 'visible': False}), 200)
            self.assertFalse(maintenance.usb_viewers_active(self.root))
        self.assertEqual([p.name for p in self.root.iterdir()], [maintenance.USB_VIEW_LEASE_FILE])

    def test_rejected_heartbeat_never_creates_interest(self):
        self.assertEqual(self.request(**{'X-CSRF-Token': 'bad'}), 403)
        self.assertEqual(self.request(Origin='https://foreign.example'), 403)
        self.assertEqual(self.request(**{'Content-Type': 'text/plain'}), 415)
        for payload in ({'viewer': '../bad', 'visible': True}, {'viewer': 'a' * 32, 'visible': 1},
                        {'viewer': 'a' * 32, 'visible': True, 'expires_at': 999999999999}):
            self.assertEqual(self.request(payload), 409)
        self.assertFalse(maintenance.usb_viewers_active(self.root))
        self.assertEqual(list(self.root.iterdir()), [])

class SmartctlCompatibilityTests(unittest.TestCase):
    """Power-only 7.3 output and modern JSON agree; malformed evidence stays unknown."""

    def test_73_power_only_output_identifies_standby_active_and_idle(self):
        for name, rc, expected in (('STANDBY', 3, 'standby'), ('STANDBY_Y', 3, 'standby'),
                                   ('ACTIVE or IDLE', 0, 'active'), ('IDLE_A', 0, 'idle')):
            line = 'Device is in ' + name + ' mode' + (', exit(3)' if rc else '')
            data = {'smartctl': {'output': ['smartctl 7.3', line]}}
            self.assertEqual(power.parse_probe(subprocess.CompletedProcess([], rc, json.dumps(data), '')), expected)

    def test_disagreement_or_error_exit_or_malformed_power_data_is_not_standby(self):
        for data, rc in (({'power_mode': {'name': 'ACTIVE'}, 'smartctl': {'output': ['Device is in STANDBY mode, exit(3)']}}, 3),
                         ({'smartctl': {'output': ['Device is in STANDBY mode, exit(3)']}}, 2),
                         ({'power_mode': []}, 3), ([], 3),
                         ({'smartctl': {'output': ['Not Device is in STANDBY mode, exit(3)']}}, 3)):
            self.assertNotEqual(power.parse_probe(subprocess.CompletedProcess([], rc, json.dumps(data), '')), 'standby')

    def test_plain_power_only_modes_require_matching_exit_and_explicit_text(self):
        for name, rc, expected in (('STANDBY', 2, 'standby'), ('STANDBY_Y', 2, 'standby'),
                                   ('ACTIVE or IDLE', 0, 'active'), ('IDLE_A', 0, 'idle')):
            with self.subTest(name=name):
                line = 'Device is in ' + name + ' mode' + (', exit(2)' if rc else '')
                reply = subprocess.CompletedProcess([], rc, 'smartctl 7.3\n' + line + '\n', '')
                self.assertEqual(power.parse_live_probe(reply), expected)
        for text, rc in (('', 0), ('open device failed', 2),
                         ('Device is in STANDBY mode, exit(2)', 0),
                         ('Device is in STANDBY mode, exit(3)', 2),
                         ('Not Device is in STANDBY mode, exit(2)', 2),
                         ('Device is in STANDBY mode, exit(2)\nDevice is in IDLE mode', 2),
                         ('Device is in ACTIVE or IDLE mode', 2)):
            with self.subTest(text=text, rc=rc):
                self.assertEqual(power.parse_live_probe(subprocess.CompletedProcess([], rc, text, '')), 'failed')

    def test_old_false_unsupported_cache_does_not_disable_compatible_observer(self):
        reply = subprocess.CompletedProcess([], 2, 'Device is in STANDBY mode, exit(2)\n', '')
        with patch.object(power, 'mounted', return_value=False), patch.object(power, 'target', return_value=Mock(device='/dev/disk/by-id/test')), \
                patch.object(power, 'unchanged'), patch.object(power, 'saved', return_value={'probe_result': 'unsupported', 'probe_format': 2}), \
                patch.object(power, 'cmd', return_value=reply) as command, \
                patch.object(power, 'save', side_effect=AssertionError('live probe cannot modify power journal')):
            report = power.live_observation({'smart_device_type': 'sat', 'power_management': {}})
        self.assertEqual(report['power_state'], 'standby')
        self.assertEqual(command.call_args.args, ('smartctl', '-n', 'standby', '-d', 'sat', '/dev/disk/by-id/test'))


if __name__ == '__main__':
    unittest.main()
