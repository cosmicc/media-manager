"""Keep the actual Guard hold through a restart-safe Arr startup grace period."""
from datetime import datetime
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from guard import Config, Guard
import maintenance
from maintenance import Coordinator, MaintenanceError, ZONE, read_maintenance


class StartupGraceTests(unittest.TestCase):
    """Real temporary journals and Guard polling; Docker and elapsed time are virtual."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.marker = self.root / 'maintenance.json'
        self.clock = 100.0
        self.boot = 'first-boot'
        self.sleeps = []
        self.calls = []
        self.on_sleep = lambda: None
        self.rows = {name: {'Id': name + '-id',
                            'State': {'Running': True, 'Paused': False, 'Restarting': False, 'StartedAt': 'old-start'},
                            'HostConfig': {'RestartPolicy': {'Name': 'unless-stopped', 'MaximumRetryCount': 0}}}
                     for name in ('sonarr', 'radarr')}
        self.client = Mock()
        self.client.torrents.return_value = []
        self.guard = Guard(Config('http://fixture.invalid', 'fixture', 'fixture', {}, {},
                                  state_db=str(self.root / 'guard.sqlite3')), qbit=self.client)
        self.addCleanup(self.guard.store.db.close)
        for target, value in (('maintenance.time.monotonic', lambda: self.clock),
                              ('maintenance.time.sleep', self.sleep),
                              ('maintenance.startup_boot_id', lambda: self.boot),
                              ('maintenance.Coordinator.docker', lambda controller, *args: self.docker(*args)),
                              ('maintenance.private_directory', lambda path: path.mkdir(exist_ok=True))):
            context = patch(target, value)
            context.start()
            self.addCleanup(context.stop)
        self.controller = Coordinator(self.root, self.marker)
        self.prepare()

    def prepare(self):
        self.controller.prepare(datetime(2026, 12, 1, 2, tzinfo=ZONE))
        self.controller.stop_writers()
        self.controller.state['jobs'] = {'sync': 'complete'}
        self.controller.save()

    def docker(self, *args):
        self.calls.append(args)
        if args[:2] == ('container', 'inspect'):
            return json.dumps([self.rows[args[2]]])
        if args[0] in ('start', 'stop'):
            name = args[-1].removesuffix('-id')
            self.rows[name]['State']['Running'] = args[0] == 'start'
            if args[0] == 'start':
                self.rows[name]['State']['StartedAt'] = 'started-at-' + str(self.clock)
        return ''

    def sleep(self, seconds):
        self.assertGreater(seconds, 0)
        self.assertLessEqual(seconds, 5)
        self.assertTrue(read_maintenance(self.root / 'guard.sqlite3')['active'])
        self.assertTrue(all(row['State']['Running'] == self.controller.state['containers'][name]['running']
                            for name, row in self.rows.items()))
        self.guard.poll()
        self.client.torrents.assert_not_called()
        self.clock += seconds
        self.sleeps.append(seconds)
        self.on_sleep()

    def reload(self):
        self.controller = Coordinator(self.root, self.marker)

    def interrupt(self):
        self.on_sleep = lambda: (_ for _ in ()).throw(SystemExit('coordinator interrupted'))
        with self.assertRaises(SystemExit):
            self.controller.restore()
        self.assertTrue(read_maintenance(self.root / 'db')['active'])
        self.on_sleep = lambda: None

    def test_enrolled_lidarr_waits_a_full_minute_before_processing_resumes(self):
        self.rows['lidarr'] = json.loads(json.dumps(self.rows['radarr']))
        self.rows['lidarr']['Id'] = 'lidarr-id'
        self.controller.state['containers']['lidarr'] = {
            'id': 'lidarr-id', 'running': True, 'policy': 'unless-stopped'}
        self.controller.save()
        self.reload()
        self.controller.restore()
        self.assertEqual(sum(self.sleeps), 60)
        self.assertTrue(self.rows['lidarr']['State']['Running'])
        self.assertFalse(read_maintenance(self.root / 'db')['active'])

    def test_full_minute_holds_checker_and_file_processing_after_both_start(self):
        self.controller.restore()
        self.assertEqual(sum(self.sleeps), 60)
        self.assertEqual(self.clock, 160)
        self.assertFalse(read_maintenance(self.root / 'db')['active'])
        self.guard.poll()
        self.client.torrents.assert_called_once()
        self.assertNotIn('restoring', self.controller.state)

    def test_interrupted_restore_resumes_remaining_time_without_stopping_apps_or_jobs(self):
        self.interrupt()
        self.clock = 125
        self.reload()
        self.calls.clear()
        with patch.object(self.controller, 'run_job', side_effect=AssertionError('completed job repeated')):
            self.controller.tick(datetime(2026, 12, 1, 7, tzinfo=ZONE))
        self.assertEqual(self.clock, 160)
        self.assertEqual(sum(self.sleeps[1:]), 35)
        self.assertFalse(any(call[0] in ('start', 'stop') for call in self.calls))
        self.assertFalse(self.controller.state['active'])

    def test_host_reboot_requires_fresh_full_minute(self):
        self.interrupt()
        self.boot = 'second-boot'
        self.clock = 20
        self.reload()
        self.controller.restore()
        self.assertEqual(self.clock, 80)
        self.assertEqual(sum(self.sleeps[1:]), 60)

    def test_app_restart_during_grace_retains_hold_and_resets_minute_on_retry(self):
        self.on_sleep = lambda: self.rows['radarr']['State'].update(StartedAt='unexpected-restart')
        with self.assertRaises(MaintenanceError):
            self.controller.restore()
        self.assertTrue(self.controller.state['active'])
        self.assertNotIn('startup_grace', self.controller.state)
        self.on_sleep = lambda: None
        self.reload()
        self.controller.restore()
        self.assertEqual(sum(self.sleeps[1:]), 60)

    def test_start_failure_keeps_hold_and_waits_after_last_app_actually_starts(self):
        original = self.docker
        def fail_radarr(*args):
            if args == ('start', 'radarr-id'):
                raise MaintenanceError('start failed')
            return original(*args)
        with patch.object(self.controller, 'docker', side_effect=fail_radarr):
            with self.assertRaises(MaintenanceError):
                self.controller.restore()
        self.assertFalse(self.sleeps)
        self.assertTrue(self.controller.state['active'])
        self.clock = 200
        self.reload()
        self.controller.restore()
        self.assertEqual(self.clock, 260)
        self.assertEqual(self.calls.count(('start', 'sonarr-id')), 1)
        self.assertEqual(self.calls.count(('start', 'radarr-id')), 1)

    def test_originally_stopped_apps_stay_stopped_without_unnecessary_grace(self):
        for saved in self.controller.state['containers'].values():
            saved['running'] = False
        self.controller.save()
        self.controller.restore()
        self.assertFalse(self.sleeps)
        self.assertFalse(any(call[0] == 'start' for call in self.calls))
        self.assertFalse(self.controller.state['active'])

    def test_only_previously_running_app_starts_and_receives_grace(self):
        self.controller.state['containers']['radarr']['running'] = False
        self.controller.restore()
        self.assertEqual(sum(self.sleeps), 60)
        self.assertFalse(self.rows['radarr']['State']['Running'])
        self.assertNotIn('radarr', self.controller.state['startup_grace']['containers'])

    def test_lost_finish_acknowledgement_does_not_repeat_grace(self):
        self.controller.state.update(role='docker', session='a' * 32, jobs={})
        self.controller.save()
        reply = maintenance.agent_request('finish ' + 'a' * 32, self.root, self.marker)
        self.assertFalse(reply['active'])
        self.assertEqual(sum(self.sleeps), 60)
        self.calls.clear()
        reply = maintenance.agent_request('finish ' + 'a' * 32, self.root, self.marker)
        self.assertFalse(reply['active'])
        self.assertEqual(sum(self.sleeps), 60)
        self.assertFalse(self.calls)

    def test_missing_start_identity_retains_processing_hold(self):
        self.rows['sonarr']['State'].update(Running=True, StartedAt=None)
        with self.assertRaises(MaintenanceError):
            self.controller.restore()
        self.assertFalse(self.sleeps)
        self.assertTrue(read_maintenance(self.root / 'db')['active'])

    def test_restore_intent_cannot_bypass_unfinished_jobs(self):
        self.controller.state.update(restoring=True, jobs={'sync': 'failed'})
        self.controller.save()
        with self.assertRaises(MaintenanceError):
            self.controller.tick(datetime(2026, 12, 1, 7, tzinfo=ZONE))
        self.assertFalse(any(call[0] == 'start' for call in self.calls))
        self.assertTrue(self.controller.state['active'])

    def test_elapsed_interrupted_grace_does_not_repeat_the_wait(self):
        self.interrupt()
        self.clock = 170
        self.reload()
        self.controller.restore()
        self.assertEqual(sum(self.sleeps), 5)
        self.assertFalse(self.controller.state['active'])

    def test_restart_between_finish_attempts_requires_another_full_minute(self):
        self.interrupt()
        self.clock = 125
        self.rows['sonarr']['State']['StartedAt'] = 'new-start-between-attempts'
        self.reload()
        self.controller.restore()
        self.assertEqual(self.clock, 185)
        self.assertEqual(sum(self.sleeps[1:]), 60)

    def test_invalid_saved_deadline_cannot_shorten_grace(self):
        self.interrupt()
        self.controller.state['startup_grace']['deadline'] = -1
        self.controller.save()
        self.reload()
        self.controller.restore()
        self.assertEqual(sum(self.sleeps[1:]), 60)


if __name__ == '__main__':
    unittest.main()
