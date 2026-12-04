"""Two-host maintenance protocol tests; Docker/SSH/jobs are isolated fixtures."""
from datetime import datetime
import json
from pathlib import Path
import subprocess
import time
import tempfile
import unittest
from unittest.mock import Mock, patch

from array_fixtures import ata_data
from torrent_guard_array import DIFF_KEYS, smart_sample
from maintenance import SnapraidStatus, Coordinator, MaintenanceError, RemoteCoordinator, ZONE, agent_request, main


class RemoteMaintenanceTests(unittest.TestCase):
    """OMV owns scheduling/jobs; the separate agent owns container recovery."""

    def setUp(self):
        startup = patch.object(Coordinator, "wait_for_startup", autospec=True)
        startup.start()
        self.addCleanup(startup.stop)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.omv, self.agent = self.root / "omv", self.root / "docker-host"
        self.omv.mkdir()
        self.agent.mkdir()
        self.marker = self.agent / "maintenance.json"
        self.rows = {name: {"Id": name + "-id", "State": {"Running": True, "Paused": False, "Restarting": False},
                            "HostConfig": {"RestartPolicy": {"Name": "unless-stopped", "MaximumRetryCount": 0}}}
                     for name in ("sonarr", "radarr")}
        self.connection = {"host": "docker.example.invalid", "user": "guard-maintenance",
                           "identity_file": "/root/.ssh/guard", "known_hosts_file": "/root/.ssh/known_hosts"}
        self.calls, self.ssh, self.jobs = [], [], []
        self.returncode = 0
        self.fail_ssh = False
        self.lose_finish = False
        self.session_reply = None
        self.paths = {job: str(self.omv / job) for job in ("sync", "scrub")}
        for path in self.paths.values():
            Path(path).write_text("#!/bin/sh\nexit 0\n")
            Path(path).chmod(0o700)
        original_lstat = Path.lstat

        def root_fixture(path):
            info = original_lstat(path)
            return Mock(st_mode=info.st_mode, st_uid=0) if str(path) in self.paths.values() else info

        for target, value in (("maintenance.JOBS", self.paths), ("maintenance.Path.lstat", root_fixture),
                              ("maintenance.os.sync", Mock()),
                              ("maintenance.private_directory", lambda path: path.mkdir(exist_ok=True))):
            context = patch(target, value)
            context.start()
            self.addCleanup(context.stop)
        context = patch.object(Coordinator, "docker", lambda _controller, *args: self.docker(*args))
        context.start()
        self.addCleanup(context.stop)
        context = patch("maintenance.subprocess.run", side_effect=self.process)
        context.start()
        self.addCleanup(context.stop)
        self.coverage_report = SnapraidStatus(
            text="SnapRAID status report:\nNo sync is in progress.\nThe full array was scrubbed at least one time.\nNo error detected.",
            complete=True)
        context = patch("maintenance.read_snapraid_status", side_effect=lambda *args: self.coverage_report)
        context.start()
        self.addCleanup(context.stop)
        self.precheck = {'passed': True, 'counts': {key: 10000 if key == 'equal' else 0 for key in DIFF_KEYS},
                         'reason': 'All guarded checks passed.'}
        self.health = {'samples': [smart_sample(ata_data(), ['fixture'], 0)], 'errors': [],
                       'critical': False, 'complete': True, 'at': time.time()}
        for target, replacement in (("maintenance.pre_sync_check", lambda *args: self.precheck),
                                    ("maintenance.check_smart_health", lambda *args: self.health)):
            context = patch(target, replacement)
            context.start()
            self.addCleanup(context.stop)
        self.controller = RemoteCoordinator(self.omv, self.connection)

    def docker(self, *args):
        self.calls.append(args)
        if args[:2] == ("container", "inspect"):
            return json.dumps([self.rows[args[2]]])
        if args[0] in ("start", "stop"):
            self.rows[args[-1].removesuffix("-id")]["State"]["Running"] = args[0] == "start"
        if args[0] == "update" and args[1].startswith("--restart="):
            name, _, retries = args[1].split("=", 1)[1].partition(":")
            self.rows[args[-1].removesuffix("-id")]["HostConfig"]["RestartPolicy"] = {
                "Name": name, "MaximumRetryCount": int(retries or 0),
            }
        return ""

    def process(self, command, **kwargs):
        if command[0] != "ssh":
            self.jobs.append(command[0])
            self.assertFalse(any(row["State"]["Running"] for row in self.rows.values()))
            self.assertTrue(json.loads(self.marker.read_text())["active"])
            return subprocess.CompletedProcess(command, self.returncode)
        self.ssh.append(command)
        if self.fail_ssh:
            raise subprocess.CalledProcessError(255, command, stderr="private transport detail")
        result = agent_request(command[-1], self.agent, self.marker,
                               container_names=getattr(self, "container_names", ("sonarr", "radarr")))
        if command[-1].startswith("finish ") and self.lose_finish:
            self.lose_finish = False
            raise subprocess.TimeoutExpired(command, 360)
        if self.session_reply is not None:
            result.update(self.session_reply)
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(result))

    def at(self, day, hour, minute=0):
        return datetime(2026, 11, day, hour, minute, tzinfo=ZONE)

    def test_enrolled_lidarr_is_stopped_through_both_monday_jobs(self):
        self.rows['lidarr'] = json.loads(json.dumps(self.rows['radarr']))
        self.rows['lidarr']['Id'] = 'lidarr-id'
        self.container_names = ('sonarr', 'radarr', 'lidarr')
        self.controller.tick(self.at(9, 2))
        self.assertFalse(self.rows['lidarr']['State']['Running'])
        self.controller.tick(self.at(9, 2, 1))
        # process() checks all three are stopped before executing either job.
        self.assertEqual(self.jobs, [self.paths['sync'], self.paths['scrub']])
        self.assertTrue(self.rows['lidarr']['State']['Running'])
        saved = json.loads((self.agent / 'state.json').read_text())
        self.assertEqual(set(saved['containers']), set(self.container_names))

    def test_lidarr_stays_stopped_when_sync_fails(self):
        self.rows['lidarr'] = json.loads(json.dumps(self.rows['radarr']))
        self.rows['lidarr']['Id'] = 'lidarr-id'
        self.container_names = ('sonarr', 'radarr', 'lidarr')
        self.returncode = 1
        with self.assertRaises(MaintenanceError):
            self.controller.tick(self.at(9, 2, 1))
        self.assertTrue(self.controller.state['active'])
        self.assertFalse(self.rows['lidarr']['State']['Running'])
        self.assertFalse(any(call[0] == 'start' for call in self.calls))

    def test_repair_hold_attests_all_three_writers_without_starting_or_stopping(self):
        self.rows["lidarr"] = json.loads(json.dumps(self.rows["radarr"]))
        self.rows["lidarr"]["Id"] = "lidarr-id"
        self.container_names = ("sonarr", "radarr", "lidarr")
        self.controller.tick(self.at(9, 2))
        session = self.controller.state["session"]

        def attest():
            return agent_request("verify_repair_hold " + session, self.agent, self.marker,
                                 container_names=self.container_names)

        self.calls.clear()
        self.assertTrue(attest()["repair_hold"])
        self.assertEqual({call[2] for call in self.calls}, set(self.container_names))
        self.assertTrue(all(call[:2] == ("container", "inspect") for call in self.calls))
        self.rows["lidarr"]["HostConfig"]["RestartPolicy"]["Name"] = "always"
        with self.assertRaisesRegex(MaintenanceError, "restarts disabled"):
            attest()
        self.rows["lidarr"]["HostConfig"]["RestartPolicy"]["Name"] = "no"
        self.rows["radarr"]["State"]["Running"] = True
        with self.assertRaisesRegex(MaintenanceError, "verified stopped"):
            attest()

    def test_two_hosts_monday_jobs_run_consecutively_with_independent_journals(self):
        self.controller.tick(self.at(9, 2))
        self.assertFalse(self.jobs)
        self.assertFalse((self.omv / "maintenance.json").exists())
        self.assertEqual(json.loads((self.agent / "state.json").read_text())["role"], "docker")
        self.assertEqual(json.loads((self.omv / "state.json").read_text())["role"], "omv")
        self.controller = RemoteCoordinator(self.omv, self.connection)
        self.controller.tick(self.at(9, 2, 1))
        self.assertEqual(self.jobs, [self.paths["sync"], self.paths["scrub"]])
        self.assertFalse(self.controller.state["active"])
        self.assertFalse(json.loads(self.marker.read_text())["active"])
        self.assertTrue(all(row["State"]["Running"] for row in self.rows.values()))
        actions = [command[-1].split()[0] for command in self.ssh
                   if not command[-1].startswith("array_status:")]
        self.assertEqual(actions[-3:], ["sync", "scrub", "finish"])
        self.controller = RemoteCoordinator(self.omv, self.connection)
        self.controller.tick(self.at(9, 3))
        self.assertEqual(len(self.jobs), 2)

    def test_sunday_restores_after_sync_without_scrub(self):
        self.controller.tick(self.at(8, 2, 1))
        self.assertEqual(self.jobs, [self.paths["sync"]])
        self.assertFalse(self.controller.state["active"])
        self.assertFalse(any(command[-1].startswith("scrub ") for command in self.ssh))
        self.assertTrue(all(row["State"]["Running"] for row in self.rows.values()))

    def test_failed_monday_sync_never_starts_scrub_or_restores_apps(self):
        self.returncode = 23
        with self.assertRaises(MaintenanceError):
            self.controller.tick(self.at(9, 2, 1))
        self.assertEqual(self.jobs, [self.paths["sync"]])
        self.assertEqual(self.controller.state["jobs"], {"sync": "failed", "scrub": "pending"})
        self.assertFalse(any(command[-1].startswith(("scrub ", "finish ")) for command in self.ssh))
        self.assertFalse(any(row["State"]["Running"] for row in self.rows.values()))
        self.assertTrue(json.loads(self.marker.read_text())["active"])

    def test_lost_monday_finish_reply_does_not_repeat_either_job_or_restop_apps(self):
        self.lose_finish = True
        with self.assertRaises(MaintenanceError):
            self.controller.tick(self.at(9, 2, 1))
        self.assertEqual(self.jobs, [self.paths["sync"], self.paths["scrub"]])
        self.assertFalse(json.loads(self.marker.read_text())["active"])
        calls = len(self.calls)
        self.controller = RemoteCoordinator(self.omv, self.connection)
        self.controller.tick(self.at(9, 8))
        self.assertFalse(self.controller.state["active"])
        self.assertEqual(len(self.jobs), 2)
        self.assertEqual(len(self.calls), calls)
        self.assertTrue([command[-1] for command in self.ssh
                         if not command[-1].startswith("array_status:")][-1].startswith("finish "))

    def test_monday_scrub_confirmation_failure_holds_then_resumes_without_sync_repeat(self):
        process = self.process
        def lose_scrub_ack(command, **kwargs):
            if command[0] == "ssh" and command[-1].startswith("scrub "):
                raise subprocess.CalledProcessError(255, command)
            return process(command, **kwargs)
        with patch("maintenance.subprocess.run", side_effect=lose_scrub_ack):
            with self.assertRaises(MaintenanceError):
                self.controller.tick(self.at(9, 2, 1))
        self.assertEqual(self.jobs, [self.paths["sync"]])
        self.assertTrue(json.loads(self.marker.read_text())["active"])
        self.assertFalse(any(row["State"]["Running"] for row in self.rows.values()))
        self.assertFalse(any(command[-1].startswith("finish ") for command in self.ssh))
        self.controller = RemoteCoordinator(self.omv, self.connection)
        self.controller.tick(self.at(9, 2, 2))
        self.assertEqual(self.jobs, [self.paths["sync"], self.paths["scrub"]])
        self.assertFalse(self.controller.state["active"])

    def test_failed_monday_scrub_stays_held_and_retry_preserves_completed_sync(self):
        process = self.process
        def fail_scrub(command, **kwargs):
            if command[0] == self.paths["scrub"]:
                self.returncode = 23
            return process(command, **kwargs)
        with patch("maintenance.subprocess.run", side_effect=fail_scrub):
            with self.assertRaises(MaintenanceError):
                self.controller.tick(self.at(9, 2, 1))
        self.assertEqual(self.controller.state["jobs"], {"sync": "complete", "scrub": "failed"})
        self.controller = RemoteCoordinator(self.omv, self.connection)
        with self.assertRaises(MaintenanceError):
            self.controller.tick(self.at(9, 5))
        self.assertEqual(len(self.jobs), 2)
        self.assertTrue(json.loads(self.marker.read_text())["active"])
        self.assertFalse(any(row["State"]["Running"] for row in self.rows.values()))
        # Model the existing explicit retry after the operator confirms the job stopped.
        self.controller.state["jobs"]["scrub"] = "pending"
        self.controller.save()
        self.returncode = 0
        self.controller = RemoteCoordinator(self.omv, self.connection)
        self.controller.tick(self.at(10, 7))
        self.assertEqual(self.jobs, [self.paths["sync"], self.paths["scrub"], self.paths["scrub"]])
        self.assertFalse(self.controller.state["active"])

    def test_ssh_failure_withholds_jobs_then_recovers_without_new_session(self):
        self.fail_ssh = True
        with self.assertRaises(MaintenanceError):
            self.controller.tick(self.at(10, 2, 1))
        session = self.controller.state["session"]
        self.assertFalse(self.jobs)
        self.fail_ssh = False
        self.controller = RemoteCoordinator(self.omv, self.connection)
        self.controller.tick(self.at(10, 2, 2))
        self.assertEqual(self.controller.state["session"], session)
        self.assertEqual(self.jobs, [self.paths["sync"]])

    def test_lost_finish_reply_retries_finish_without_restopping_or_rerunning_jobs(self):
        self.lose_finish = True
        with self.assertRaises(MaintenanceError):
            self.controller.tick(self.at(10, 2, 1))
        self.assertTrue(self.controller.state["active"])
        self.assertFalse(json.loads(self.marker.read_text())["active"])
        calls = len(self.calls)
        self.controller = RemoteCoordinator(self.omv, self.connection)
        self.controller.tick(self.at(10, 8))
        self.assertFalse(self.controller.state["active"])
        self.assertEqual(len(self.jobs), 1)
        self.assertEqual(len(self.calls), calls)
        self.assertTrue([command[-1] for command in self.ssh
                         if not command[-1].startswith("array_status:")][-1].startswith("finish "))

    def test_failed_omv_job_never_requests_finish(self):
        self.returncode = 1
        with self.assertRaises(MaintenanceError):
            self.controller.tick(self.at(10, 2, 1))
        with self.assertRaises(MaintenanceError):
            self.controller.tick(self.at(10, 9))
        self.assertEqual(len(self.jobs), 1)
        self.assertFalse(any(command[-1].startswith("finish ") for command in self.ssh))
        self.assertTrue(json.loads(self.marker.read_text())["active"])

    def test_invalid_acknowledgements_never_authorize_snapraid(self):
        for reply in ({"session": "0" * 32}, {"ok": False}, {"active": False}, {"active": 1}):
            self.session_reply = reply
            with self.assertRaises(MaintenanceError):
                self.controller.tick(self.at(10, 2, 1))
        self.assertFalse(self.jobs)

    def test_strict_ssh_options_and_no_docker_host_in_source_defaults(self):
        self.controller.tick(self.at(10, 2))
        command = self.ssh[0]
        self.assertIn("-oStrictHostKeyChecking=yes", command)
        self.assertIn("-oIdentitiesOnly=yes", command)
        self.assertIn("-oBatchMode=yes", command)
        self.assertEqual(command[:3], ["ssh", "-F", "/dev/null"])
        self.assertIn("-oControlPath=none", command)
        self.assertIn("-oIdentityAgent=none", command)
        self.assertIn("-oUpdateHostKeys=no", command)
        self.assertIn("-oUserKnownHostsFile=/root/.ssh/known_hosts", command)
        self.assertIn("guard-maintenance@docker.example.invalid", command)

    def test_agent_rejects_injection_extra_arguments_and_arbitrary_sessions(self):
        for value in ("", "begin", "begin abc", "rm -rf /", "finish " + "a" * 32 + "; id",
                      "begin " + "a" * 32 + " --state-dir /tmp", "begin $(id)", "begin " + "A" * 32):
            with self.assertRaises((MaintenanceError, ValueError)):
                agent_request(value, self.agent, self.marker)
        self.assertFalse(self.calls)
        self.controller.tick(self.at(10, 2))
        with self.assertRaises(MaintenanceError):
            agent_request("finish " + "f" * 32, self.agent, self.marker)
        self.assertTrue(json.loads(self.marker.read_text())["active"])

    def test_completed_agent_session_cannot_be_reopened(self):
        self.controller.tick(self.at(10, 2, 1))
        session = self.controller.state["session"]
        with self.assertRaises(MaintenanceError):
            agent_request("begin " + session, self.agent, self.marker)
        self.assertTrue(all(row["State"]["Running"] for row in self.rows.values()))

    def test_connection_configuration_rejects_option_injection_and_relative_keys(self):
        for fields in ({"host": "-oProxyCommand=id"}, {"user": "root;id"}, {"port": True},
                       {"port": 0}, {"identity_file": "relative"}, {"known_hosts_file": ""}):
            with self.assertRaises(MaintenanceError):
                RemoteCoordinator(self.omv, {**self.connection, **fields})

    def test_read_only_check_does_not_stop_containers_or_create_session(self):
        result = agent_request("check " + "0" * 32, self.agent, self.marker)
        self.assertTrue(result["ok"])
        self.assertFalse(result["active"])
        self.assertFalse((self.agent / "state.json").exists())
        self.assertFalse(self.marker.exists())
        self.assertTrue(all(call[:2] == ("container", "inspect") for call in self.calls))

    def test_forced_agent_cannot_accept_extra_root_configuration_arguments(self):
        with patch("maintenance.os.geteuid", return_value=0), \
                patch("maintenance.sys.argv", ["cmd", "agent", "begin " + "a" * 32, "--state-dir", "/tmp"]), \
                patch("maintenance.sys.stderr"):
            self.assertEqual(main(), 1)
        self.assertFalse(self.calls)

    def test_failed_agent_publishes_hold_but_never_restores(self):
        self.controller.tick(self.at(8, 2))
        result = agent_request("failed " + self.controller.state["session"], self.agent, self.marker)
        self.assertTrue(result["active"])
        self.assertIn("review OMV", json.loads(self.marker.read_text())["detail"])
        self.assertFalse(any(call[0] == "start" for call in self.calls))


if __name__ == "__main__":
    unittest.main()
