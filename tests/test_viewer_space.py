"""Media-array capacity uses the existing visible-tab lease and minute schedule."""
import json
import http.client
import ipaddress
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import status_report
from status_web import MediaArraySpaceCache, StatusCache, StatusServer, UsbViewers


class ViewerSpaceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cache = MediaArraySpaceCache(self.root / 'db')
        self.viewers = UsbViewers(self.root / 'db')

    def result(self, at=1000, free=3_200_000_000_000):
        return subprocess.CompletedProcess([], 0, json.dumps({'ok': True, 'free_bytes': free,
            'total_bytes': 10_000_000_000_000, 'observed_at': at}), '')

    def test_no_viewer_or_expired_lease_never_queries_storage(self):
        with patch('status_web.subprocess.run', side_effect=AssertionError('idle query')):
            self.cache.collect_once()
            with patch('time.time', return_value=1000):
                self.viewers.update('a'*32, True)
            with patch('time.time', return_value=1046):
                self.cache.collect_once()
        self.assertFalse(self.cache.read()['ok'])

    def test_visible_tabs_share_one_attempt_per_minute_and_hide_stops_it(self):
        with patch('time.time', return_value=1000), patch('status_web.subprocess.run', return_value=self.result()) as run:
            self.viewers.update('a'*32, True)
            self.viewers.update('b'*32, True)
            self.cache.collect_once()
            self.cache.collect_once()
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[0][-1], '--space')
            self.assertEqual(run.call_args.kwargs['timeout'], 10)
            self.viewers.update('a'*32, False)
            self.assertFalse(self.cache.read()['stale'])
            with patch('time.time', return_value=1020):
                self.cache.collect_once()
                self.assertEqual(run.call_count, 2)
            self.viewers.update('b'*32, False)
            with patch('time.time', return_value=1080):
                self.cache.collect_once()
                self.assertEqual(run.call_count, 2)

    def test_failed_collection_retains_independently_stale_last_value(self):
        with patch('time.time', return_value=1000), patch('status_web.subprocess.run', return_value=self.result()):
            self.viewers.update('a'*32, True)
            self.cache.collect_once()
        with patch('time.time', return_value=1020), patch('status_web.subprocess.run', side_effect=subprocess.TimeoutExpired('fixture', 10)):
            self.viewers.update('a'*32, True)
            self.cache.collect_once()
            self.assertTrue(self.cache.read()['stale'])
            self.assertEqual(self.cache.read()['free_bytes'], 3_200_000_000_000)

    def test_idle_read_preserves_last_value_and_marks_its_actual_age(self):
        with patch('time.time', return_value=1000), patch('status_web.subprocess.run', return_value=self.result()):
            self.viewers.update('a'*32, True)
            self.cache.collect_once()
        with patch('time.time', return_value=1151), patch('status_web.subprocess.run', side_effect=AssertionError('read queried disk')):
            self.assertTrue(self.cache.read()['stale'])
            self.assertEqual(self.cache.read()['observed_at'], 1000)

    def test_invalid_probe_output_never_replaces_cache_with_invented_value(self):
        with patch('time.time', return_value=1000), patch('status_web.subprocess.run', return_value=subprocess.CompletedProcess([], 0, '{"ok":true,"free_bytes":-1}', '')):
            self.viewers.update('a'*32, True)
            self.cache.collect_once()
            self.assertFalse(self.cache.read()['ok'])

    def test_schedule_waits_for_calendar_minute_even_with_active_viewer(self):
        waits = []
        def wait(seconds):
            waits.append(seconds)
            return len(waits) > 1
        with patch('time.time', return_value=1001), patch.object(self.cache.stop, 'wait', side_effect=wait), patch.object(self.cache, 'collect_once') as collect:
            self.cache.run()
        self.assertEqual(waits, [19, 19])
        collect.assert_called_once()

    def test_http_only_reads_space_cache_and_preserves_diagnostic_snapshot(self):
        diagnostics = StatusCache()
        diagnostics.snapshot = {'collected_at': 1, 'drives': [{'name': 'Downloads mapping / free space', 'ok': True}]}
        server = StatusServer(('127.0.0.1', 0), diagnostics,
                              (ipaddress.ip_network('127.0.0.1/32'),), self.root / 'db')
        server.media_array_space.snapshot = json.loads(self.result(at=1000).stdout)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch('time.time', return_value=1000), patch('status_web.subprocess.run', side_effect=AssertionError('HTTP query')):
                connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
                connection.request('GET', '/api/status')
                response = connection.getresponse()
                data = json.loads(response.read())
                connection.close()
                self.assertEqual(response.status, 200)
                self.assertFalse(data['media_array_space']['stale'])
                self.assertTrue(data['stale'])
                self.assertEqual(data['drives'][0]['free_bytes'], 3_200_000_000_000)
                self.assertNotIn('free_bytes', diagnostics.snapshot['drives'][0])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_regular_diagnostics_use_the_no_download_capacity_mode(self):
        cache = StatusCache()
        with patch('status_web.subprocess.run', return_value=subprocess.CompletedProcess([], 0, '{"collected_at":1000}', '')) as run:
            cache.collect_once()
        self.assertEqual(run.call_args.args[0][-1], '--collect-no-download-space')


class SpaceProbeTests(unittest.TestCase):
    def test_background_capability_probe_skips_space_query_and_keeps_write_checks(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(status_report.os, 'fstatvfs', side_effect=AssertionError('background capacity query')):
            path = Path(temporary)
            observed = status_report.probe_drive(path, write=True, include_space=False)
            self.assertTrue(observed['delete_confirmed'])
            self.assertNotIn('free_bytes', observed)
            self.assertEqual(list(path.iterdir()), [])

    def test_actual_space_subprocess_needs_no_api_credentials_or_writable_downloads(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)
            expected = os.statvfs(path)
            result = subprocess.run([sys.executable, str(Path(status_report.__file__)), '--space'],
                env={**os.environ, 'GUARD_DOWNLOAD_ROOT': str(path)}, capture_output=True, text=True, timeout=10, check=True)
            data = json.loads(result.stdout)
            self.assertTrue(data['ok'])
            self.assertEqual(data['total_bytes'], expected.f_blocks * expected.f_frsize)
            self.assertGreaterEqual(data['free_bytes'], 0)
            self.assertEqual(list(path.iterdir()), [])

    def test_space_probe_rejects_symlinked_download_root(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root/'real').mkdir()
            (root/'link').symlink_to(root/'real', target_is_directory=True)
            with self.assertRaises(OSError):
                status_report.media_array_space(root/'link')


if __name__ == '__main__':
    unittest.main()
