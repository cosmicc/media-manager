"""Optional Lidarr enrollment must hold every registered writer without new privileges."""
from datetime import datetime
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from guard import Config
from maintenance import CONTAINERS, Coordinator, MaintenanceError, ZONE, agent_request, registered_containers
from status_report import collect_status, lidarr_status_instance


class LidarrMaintenanceTests(unittest.TestCase):
    """Real journals and restricted requests; Docker operations remain fixtures."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.marker = self.root / 'maintenance.json'
        self.names = CONTAINERS + ('lidarr',)
        self.rows = {name: {'Id': name + '-id',
                           'State': {'Running': True, 'Paused': False, 'Restarting': False},
                           'HostConfig': {'RestartPolicy': {'Name': 'unless-stopped'}}}
                     for name in self.names}
        self.calls = []
        self.controller = Coordinator(self.root, self.marker, container_names=self.names)
        self.controller.docker = self.docker

    def docker(self, *args):
        self.calls.append(args)
        if args[:2] == ('container', 'inspect'):
            return json.dumps([self.rows[args[2]]])
        if args[0] in ('start', 'stop'):
            self.rows[args[-1].removesuffix('-id')]['State']['Running'] = args[0] == 'start'
        return ''

    def test_three_writers_stop_reload_and_restore_original_states(self):
        self.rows['lidarr']['State']['Running'] = False
        self.controller.prepare(datetime(2026, 12, 1, 2, tzinfo=ZONE), session='a' * 32)
        self.controller.stop_writers()
        self.assertFalse(any(row['State']['Running'] for row in self.rows.values()))
        reloaded = Coordinator(self.root, self.marker)
        reloaded.docker = self.docker
        with patch.object(reloaded, 'wait_for_startup'):
            reloaded.restore()
        self.assertFalse(reloaded.state['active'])
        self.assertFalse(self.rows['lidarr']['State']['Running'])
        self.assertTrue(self.rows['sonarr']['State']['Running'])
        self.assertIn(('update', '--restart=unless-stopped', 'lidarr-id'), self.calls)

    def test_changed_lidarr_identity_refuses_restoration(self):
        self.controller.prepare(datetime(2026, 12, 1, 2, tzinfo=ZONE), session='a' * 32)
        self.controller.stop_writers()
        self.rows['lidarr']['Id'] = 'replacement'
        with self.assertRaises(MaintenanceError):
            self.controller.restore()
        self.assertTrue(self.controller.state['active'])
        self.assertFalse(any(call[0] == 'start' for call in self.calls))

    def test_agent_stops_and_reports_enrolled_lidarr(self):
        with patch('maintenance.private_directory', lambda path: path.mkdir(exist_ok=True)), \
                patch.object(Coordinator, 'docker', lambda controller, *args: self.docker(*args)), \
                patch('maintenance.os.sync'):
            reply = agent_request('begin ' + 'a' * 32, self.root, self.marker, container_names=self.names)
            self.assertTrue(reply['active'])
            self.assertFalse(self.rows['lidarr']['State']['Running'])
            reply = agent_request('status ' + 'a' * 32, self.root, self.marker, container_names=self.names)
            self.assertFalse(reply['containers']['lidarr']['running'])
            self.rows['lidarr']['Id'] = 'replacement'
            with self.assertRaises(MaintenanceError):
                agent_request('hold ' + 'a' * 32, self.root, self.marker, container_names=self.names)

    def test_registration_cannot_grant_arbitrary_container_control(self):
        for names in (['lidarr'], ['sonarr', 'radarr', 'unrelated'], ['sonarr', 'radarr', 'lidarr', 'lidarr'], 'lidarr'):
            with self.assertRaises(ValueError):
                registered_containers(names)


class LidarrStatusTests(unittest.TestCase):
    """Lidarr credentials serve read-only status and never enter torrent ownership."""

    def test_api_v1_status_and_maintenance_suppression(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Config('http://qbit.invalid', 'fixture', 'fixture', {}, {},
                            state_db=str(Path(directory) / 'db'), qbit_complete_dir='/downloads/complete',
                            qbit_incomplete_dir='/downloads/incomplete')
            with patch.dict(os.environ, {'LIDARR_URL': 'http://lidarr.invalid/music', 'LIDARR_API_KEY': 'secret'}), \
                    patch('guard.Config.from_env', return_value=config), \
                    patch('guard.Qbit') as qbit, patch('guard.Http') as http, \
                    patch('status_report.check_drive', return_value={'ok': True}), \
                    patch('maintenance.read_maintenance', return_value={'active': False}):
                qbit.return_value.torrents.return_value = []
                http.return_value.request.return_value = {'version': '3.0'}
                data = collect_status()
                lidarr = next(row for row in data['services'] if row['name'] == 'Lidarr')
                self.assertTrue(lidarr['ok'])
                http.return_value.request.assert_called_once_with(
                    'GET', 'http://lidarr.invalid/music/api/v1/system/status', headers={'X-Api-Key': 'secret'})
                self.assertEqual(config.instances, {})
                self.assertNotIn('secret', json.dumps(data))
                http.reset_mock()
                with patch('maintenance.read_maintenance', return_value={'active': True}):
                    lidarr = next(row for row in collect_status()['services'] if row['name'] == 'Lidarr')
                self.assertIsNone(lidarr['ok'])
                http.return_value.request.assert_not_called()

    def test_optional_pair_and_url_validation(self):
        for values in ({'LIDARR_URL': '', 'LIDARR_API_KEY': 'secret'},
                       {'LIDARR_URL': 'file:///private', 'LIDARR_API_KEY': 'secret'}):
            with patch.dict(os.environ, values), self.assertRaises(ValueError):
                lidarr_status_instance()
