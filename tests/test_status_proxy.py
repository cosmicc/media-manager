"""Optional real-Nginx regression for read-only viewer demand behind Host rewriting."""
from http.client import HTTPConnection
import ipaddress
import json
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest

import maintenance
from status_web import StatusCache, StatusServer


@unittest.skipUnless(shutil.which('nginx'), 'Nginx not installed')
class NginxViewerTests(unittest.TestCase):
    """Use Nginx's default upstream Host while retaining strict action checks."""

    def test_status_headers_work_when_legacy_post_origin_is_rejected(self):
        with tempfile.TemporaryDirectory(prefix='media-proxy-') as directory:
            root = Path(directory)
            server = StatusServer(('127.0.0.1', 0), StatusCache(),
                                  (ipaddress.ip_network('127.0.0.1/32'),), root / 'db')
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            with socket.socket() as listener:
                listener.bind(('127.0.0.1', 0))
                port = listener.getsockname()[1]
            config = root / 'nginx.conf'
            config.write_text(
                f'pid {root}/nginx.pid; error_log {root}/error.log; '
                'events { worker_connections 32; } http { '
                + ' '.join(f'{name}_temp_path {root}/{name};' for name in
                           ('client_body', 'proxy', 'fastcgi', 'uwsgi', 'scgi'))
                + f' access_log off; server {{ listen 127.0.0.1:{port}; location / {{ '
                f'proxy_pass http://127.0.0.1:{server.server_port}; }} }} }}')
            proxy = subprocess.Popen([shutil.which('nginx'), '-p', str(root), '-c', str(config),
                                      '-g', 'daemon off;'], stdout=subprocess.DEVNULL,
                                     stderr=subprocess.PIPE)

            def request(method, route, headers=None, body=None):
                connection = HTTPConnection('127.0.0.1', port, timeout=2)
                try:
                    connection.request(method, route, body, dict(
                        {'Host': 'monitor.example.invalid'}, **(headers or {})))
                    response = connection.getresponse()
                    return response.status, response.read()
                finally:
                    connection.close()

            try:
                for _ in range(40):
                    try:
                        code, body = request('GET', '/api/status')
                        break
                    except OSError:
                        time.sleep(.05)
                else:
                    self.fail('Local Nginx failed to start')
                self.assertEqual(code, 200)
                token = json.loads(body)['csrf_token']
                action_headers = {'Origin': 'https://monitor.example.invalid',
                                  'Content-Type': 'application/json', 'X-CSRF-Token': token}
                for route in ('/api/usb-viewing', '/api/forget'):
                    self.assertEqual(request('POST', route, action_headers,
                                             json.dumps({'viewer': 'a' * 32, 'visible': True}))[0], 403)
                self.assertFalse(server.usb_viewers.status()['viewer_active'])
                headers = {'X-Media-Manager-Viewer': 'a' * 32,
                           'X-Media-Manager-Visible': '1', 'Sec-Fetch-Site': 'same-origin'}
                code, body = request('GET', '/api/status', headers)
                self.assertEqual(code, 200)
                self.assertTrue(json.loads(body)['usb_monitor']['viewer_accepted'])
                server.usb_viewers.publish()
                self.assertTrue(maintenance.usb_viewers_active(root))
                headers['X-Media-Manager-Visible'] = '0'
                self.assertEqual(request('HEAD', '/api/status', headers)[0], 200)
                server.usb_viewers.publish()
                self.assertFalse(maintenance.usb_viewers_active(root))
            finally:
                proxy.terminate()
                proxy.communicate(timeout=3)
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)
