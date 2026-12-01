"""Display caches preserve successful observations without certifying safety."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import maintenance
import media_backup_control as control
from status_web import MediaArraySpaceCache, UsbViewers


class DurableSpaceCacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_success_survives_app_restart_and_failed_query_with_same_timestamp(self):
        from subprocess import CompletedProcess, TimeoutExpired
        data = {'ok': True, 'free_bytes': 0, 'total_bytes': 1000, 'observed_at': 1000}
        cache = MediaArraySpaceCache(self.root/'db')
        viewers = UsbViewers(self.root/'db')
        with patch('time.time', return_value=1000), patch('status_web.subprocess.run', return_value=CompletedProcess([], 0, json.dumps(data), '')):
            viewers.update('a'*32, True)
            cache.collect_once()
        restored = MediaArraySpaceCache(self.root/'db')
        with patch('time.time', return_value=1200), patch('status_web.subprocess.run', side_effect=TimeoutExpired('fixture', 10)):
            viewers.update('a'*32, True)
            restored.collect_once()
            self.assertEqual(restored.read()['free_bytes'], 0)
            self.assertEqual(restored.read()['observed_at'], 1000)
            self.assertTrue(restored.read()['stale'])
        self.assertEqual(json.loads((self.root/'media-array-space.json').read_text())['observation'], data)

    def test_invalid_or_different_source_cache_does_not_invent_values(self):
        path = self.root/'media-array-space.json'
        for value in ('broken', {'source': '/other', 'observation': {'ok': True, 'free_bytes': 0}},
                      {'source': os.getenv('GUARD_DOWNLOAD_ROOT', '/downloads'), 'observation': {'ok': True, 'free_bytes': -1}}):
            path.write_text(json.dumps(value))
            self.assertFalse(MediaArraySpaceCache(self.root/'db').read()['ok'])

    def test_cached_space_never_follows_symlinks(self):
        other = self.root/'unrelated'
        other.write_text('{}')
        (self.root/'media-array-space.json').symlink_to(other)
        self.assertFalse(MediaArraySpaceCache(self.root/'db').read()['ok'])
        self.assertEqual(other.read_text(), '{}')


class UsbDisplayCacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = {'backup_uuid': 'usb-fixture', 'smart_device': '/dev/disk/by-id/fixture', 'smart_device_type': 'sat'}
        context = patch.object(maintenance, 'root_config', lambda p: json.loads(p.read_text()))
        context.start()
        self.addCleanup(context.stop)

    def test_unknown_query_preserves_independent_last_values_and_times(self):
        success = {'observed_at': 1000, 'connected': True, 'power_state': 'standby', 'mounted': False}
        expected = maintenance.cache_usb_display(self.config, {}, success, self.root)
        failed = {'observed_at': 1020, 'connected': None, 'power_state': 'unknown', 'mounted': None}
        self.assertEqual(maintenance.cache_usb_display(self.config, {}, failed, self.root), expected)
        self.assertEqual(failed['power_state'], 'unknown')
        self.assertIsNone(failed['mounted'])
        public = {'power_management': dict(failed, last_known=expected)}
        self.assertEqual(control.validate_public_status(public), public)

    def test_new_mount_reading_updates_only_mount_timestamp(self):
        maintenance.cache_usb_display(self.config, {}, {'observed_at': 1000, 'connected': True, 'power_state': 'standby', 'mounted': True}, self.root)
        latest = maintenance.cache_usb_display(self.config, {}, {'observed_at': 1100, 'connected': False, 'power_state': 'unknown', 'mounted': False}, self.root)
        self.assertEqual(latest, {'power_state': 'standby', 'power_observed_at': 1000, 'mounted': False, 'mount_observed_at': 1100})

    def test_reconnected_drive_replaces_cached_values(self):
        maintenance.cache_usb_display(self.config, {}, {'observed_at': 1000, 'connected': True, 'power_state': 'standby', 'mounted': False}, self.root)
        latest = maintenance.cache_usb_display(self.config, {}, {'observed_at': 1200, 'connected': True, 'power_state': 'active', 'mounted': True}, self.root)
        self.assertEqual(latest['power_state'], 'active')
        self.assertTrue(latest['mounted'])
        self.assertEqual(latest['power_observed_at'], 1200)

    def test_different_registered_usb_does_not_reuse_previous_drive_cache(self):
        maintenance.cache_usb_display(self.config, {}, {'observed_at': 1000, 'connected': True, 'power_state': 'standby', 'mounted': False}, self.root)
        different = dict(self.config, backup_uuid='replacement-usb')
        self.assertEqual(maintenance.cache_usb_display(different, {}, {}, self.root), {})

    def test_legacy_known_value_is_retained_without_claiming_freshness(self):
        cached = maintenance.cache_usb_display(self.config, {'power_state': 'standby', 'mounted': False}, {}, self.root)
        self.assertEqual(cached['power_observed_at'], 0)
        self.assertEqual(cached['mount_observed_at'], 0)
        self.assertEqual(cached['power_state'], 'standby')


if __name__ == '__main__':
    unittest.main()
