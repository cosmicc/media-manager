"""Authenticated/origin-bound queue requests never run privileged maintenance in HTTP."""
import http.client
import ipaddress
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from maintenance import atomic_json
import maintenance_cancel as cancel
from status_web import StatusCache, StatusServer


class CancellationHTTPTests(unittest.TestCase):
    """Real HTTP and atomic spool files, without Docker, SSH, devices or databases."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.state_db = self.root / 'db'
        self.state = {'session': 'a' * 32, 'date': '2026-12-02', 'active': True,
                      'jobs': {'sync': 'failed'}, 'role': 'omv'}
        self.control = cancel.control_status(self.state)
        atomic_json(self.root / 'maintenance.json', {'schema': 1, 'active': True,
            'detail': 'Held after failure', 'updated_at': time.time(),
            'snapraid': {'updated_at': time.time(), 'control': self.control}}, 0o644)
        self.server = StatusServer(('127.0.0.1', 0), StatusCache(),
            (ipaddress.ip_network('127.0.0.1/32'),), self.state_db)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.close)

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def request(self, payload=None, *, changes=None, method='POST'):
        headers = {'Host': 'fixture.invalid', 'Origin': 'http://fixture.invalid',
                   'Content-Type': 'application/json', 'X-CSRF-Token': self.server.csrf_token}
        headers.update(changes or {})
        connection = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
        try:
            body = json.dumps(payload if payload is not None else {
                'revision': self.control['revision'], 'confirm_jobs_stopped': True})
            connection.request(method, '/api/maintenance/cancel', body=body, headers=headers)
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def test_confirmed_request_only_queues_and_retries_are_idempotent(self):
        with patch('subprocess.run', side_effect=AssertionError('No privileged commands in HTTP')):
            status, raw = self.request()
            self.assertEqual(status, 202)
            first = json.loads(raw)['request_id']
            self.assertEqual(cancel.read_request(self.root / cancel.REQUEST_NAME)['request_id'], first)
            self.assertEqual(json.loads(self.request()[1])['request_id'], first)
        self.assertFalse(self.state_db.exists())
        self.assertTrue(json.loads((self.root / 'maintenance.json').read_text())['active'])

    def test_missing_confirmation_csrf_origin_and_stale_revision_are_rejected(self):
        for payload, changes, expected in (
            ({'revision': self.control['revision'], 'confirm_jobs_stopped': False}, {}, 409),
            ({'revision': 'b' * 64, 'confirm_jobs_stopped': True}, {}, 409),
            (None, {'X-CSRF-Token': 'wrong'}, 403),
            (None, {'Origin': 'https://other.invalid'}, 403),
            (None, {'Content-Type': 'text/plain'}, 415),
            ({'revision': self.control['revision'], 'confirm_jobs_stopped': True, 'command': 'sync'}, {}, 409),
        ):
            with self.subTest(payload=payload, changes=changes):
                self.assertEqual(self.request(payload, changes=changes)[0], expected)
                self.assertFalse((self.root / cancel.REQUEST_NAME).exists())
        self.assertEqual(self.request(method='GET')[0], 404)

    def test_spool_symlinks_and_unbounded_or_foreign_requests_never_authorize(self):
        target = self.root / 'keep'
        target.write_text('unchanged')
        path = self.root / cancel.REQUEST_NAME
        path.symlink_to(target)
        self.assertEqual(self.request()[0], 503)
        self.assertEqual(target.read_text(), 'unchanged')
        path.unlink()
        path.write_text('x' * 1025)
        with self.assertRaises(ValueError):
            cancel.read_request(path)
