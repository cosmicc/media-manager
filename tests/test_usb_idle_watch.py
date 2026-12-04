"""USB standby policy uses real private journals and simulated device operations."""

from contextlib import nullcontext
import fcntl
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import maintenance
import media_backup_common as common
import media_backup_control as control
import media_backup_power as power


AWAKE = {"power_state": "active", "connected": True, "mounted": False}
ASLEEP = {**AWAKE, "power_state": "standby"}


class IdleJournalTests(unittest.TestCase):
    """Record and bound background attempts without a live drive or SSH host."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.path = self.directory / "idle-watch.json"
        self.config = {"enabled": True, "backup_uuid": "fixture", "power_management": {}}
        original = os.fstat

        def root_stat(fd):
            info = original(fd)
            return SimpleNamespace(st_uid=0, st_mode=info.st_mode)

        for context in (patch.object(power.os, "fstat", side_effect=root_stat),
                        patch.object(control, "backup_lock", nullcontext),
                        patch.object(control, "array_job_lock", nullcontext)):
            context.start()
            self.addCleanup(context.stop)

    def tick(self, observed, at, state=None):
        with patch.object(power.time, "time", return_value=at):
            return power.watch_idle_usb(self.config, observed, state or {}, self.directory, self.path)

    def test_attempt_persisted_before_action_and_no_duplicate_recent_attempt(self):
        def action(config, event, persist):
            persist()  # Reserve a command after successful preconditions.
            saved = json.loads(self.path.read_text())
            self.assertEqual(saved["attempt_at"], 1200)
            self.assertEqual(len(saved["events"]), 1)
            event.update(holders=["fixture-process"], io_activity=True)
            return "storage_busy"

        with (patch.object(power, "standby_unattended", side_effect=action) as standby,
              patch.object(power, "live_observation", return_value=AWAKE)):
            _, events = self.tick(AWAKE, 1200)
            _, next_events = self.tick(AWAKE, 1260)
        standby.assert_called_once()
        self.assertEqual(events, next_events)
        self.assertEqual(events[0]["holders"], ["fixture-process"])
        self.assertEqual(events[0]["result"], "storage_busy")

    def test_confirmed_standby_ends_episode_and_next_wake_gets_its_own_record(self):
        with (patch.object(power, "standby_unattended", return_value="standby_verified") as standby,
              patch.object(power, "live_observation", return_value=ASLEEP)):
            observed, _ = self.tick(AWAKE, 1200)
            self.assertEqual(observed, ASLEEP)
            _, records = self.tick(AWAKE, 1260)
        self.assertEqual(standby.call_count, 2)
        self.assertEqual([record["at"] for record in records], [1200, 1260])

    def test_mounted_unknown_and_worker_active_never_request_standby(self):
        with patch.object(power, "standby_unattended") as standby:
            self.tick(ASLEEP, 1200)
            self.tick({**AWAKE, "power_state": "unknown"}, 1260)
            self.tick(AWAKE, 1320, {"active": True, "jobs": {"media_backup": "running"}})
            self.assertFalse(self.path.exists())
            _, records = self.tick({**AWAKE, "mounted": True}, 1380)
        standby.assert_not_called()
        self.assertEqual(records[-1]["result"], "mounted")

    def test_coordinator_flock_prevents_action(self):
        with ((self.directory / "lock").open("a") as other,
              patch.object(power, "standby_unattended") as standby):
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            _, records = self.tick(AWAKE, 1200)
        standby.assert_not_called()
        self.assertEqual(records[-1]["result"], "maintenance_busy")

    def test_unverifiable_saved_worker_withholds_power_change(self):
        journal = {"active": False, "jobs": {}, "backup_process": {"pid": 12}}
        (self.directory / "state.json").write_text(json.dumps(journal))
        with (patch.object(maintenance, "root_config", return_value=journal),
              patch.object(power, "standby_unattended") as standby):
            _, records = self.tick(AWAKE, 1200)
        standby.assert_not_called()
        self.assertEqual(records[-1]["result"], "safety_unverified")

    def test_wake_telemetry_refuses_absolute_paths_and_free_form_details(self):
        event = {"at": 1200, "holders": ["/usr/bin/fixture"], "io_activity": True, "result": "observed"}
        with self.assertRaises(power.BackupError):
            control.validate_public_status({"idle_watch_enabled": True, "idle_watch_events": [event]})
        event["holders"] = ["fixture"]
        self.assertEqual(control.validate_public_status({"idle_watch_enabled": True, "idle_watch_events": [event]}),
                         {"idle_watch_enabled": True, "idle_watch_events": [event]})


class DeviceIdleTests(unittest.TestCase):
    """Prove that mount, activity and exclusive-open evidence control writes."""

    def setUp(self):
        self.disk = power.Target(Path("/dev/test1"), Path("/dev/test"), "/dev/disk/by-id/fixture", 9, 8)
        for context in (patch.object(power, "target", return_value=self.disk),
                        patch.object(power, "mounted", return_value=False),
                        patch.object(power, "unchanged"),
                        patch.object(power, "assert_safe_target"),
                        patch.object(power, "usb_block_members", return_value=({8, 9}, ["/dev/test"], Path("stat"))),
                        patch.object(power, "usb_mounted_anywhere", return_value=False),
                        patch.object(power, "usb_openers", return_value=set()),
                        patch.object(power, "usb_io_sample", return_value=(0,) * 11),
                        patch.object(power.time, "sleep"),
                        patch.object(power, "live_observation", return_value=AWAKE)):
            context.start()
            self.addCleanup(context.stop)

    def test_standby_holds_exclusive_claim_and_rechecks_io(self):
        def standby(config, *, before_request, observe):
            self.assertIn(47, common.ACTIVE_LOCK_FDS)
            before_request()
            return {"standby_result": "verified"}

        with (patch.object(power.os, "open", return_value=47) as claim,
              patch.object(power.os, "close") as close,
              patch.object(power.os, "fstat", return_value=SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=8)),
              patch.object(power, "standby", side_effect=standby)):
            event = {}
            self.assertEqual(power.standby_unattended({}, event, lambda: None), "standby_verified")
        self.assertEqual(event["io_activity"], False)
        self.assertTrue(claim.call_args.args[1] & os.O_EXCL)
        close.assert_called_once_with(47)
        self.assertNotIn(47, common.ACTIVE_LOCK_FDS)

    def test_disk_used_by_raw_process_or_other_mount_never_claims_device(self):
        with (patch.object(power, "usb_mounted_anywhere", return_value=True),
              patch.object(power.os, "open") as claim):
            self.assertEqual(power.standby_unattended({}, {}, lambda: None), "mounted")
            claim.assert_not_called()
        with (patch.object(power, "usb_openers", return_value={55}),
              patch.object(power, "holder_labels", return_value=["fixture-reader"]),
              patch.object(power.os, "open") as claim):
            event = {}
            self.assertEqual(power.standby_unattended({}, event, lambda: None), "storage_busy")
            self.assertEqual(event["holders"], ["fixture-reader"])
            claim.assert_not_called()

    def test_completed_reads_in_idle_window_prevent_standby(self):
        with (patch.object(power, "usb_io_sample", side_effect=[(0,) * 11, (1,) + (0,) * 10]),
              patch.object(power.os, "open") as claim):
            self.assertEqual(power.standby_unattended({}, {}, lambda: None), "storage_busy")
            claim.assert_not_called()


class ScheduledObserverTests(unittest.TestCase):
    """A failed media-host connection cannot stop observation on OMV."""

    def test_enabled_observation_runs_before_ssh_with_no_viewer_check(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = {"enabled": True, "power_management": {}}
            calls = []

            def send(command, **kwargs):
                calls.append(command[-1])
                raise subprocess.CalledProcessError(255, command)

            with (patch.object(maintenance, "private_directory", lambda p: p.mkdir(exist_ok=True)),
                  patch.object(maintenance.os, "fstat", return_value=SimpleNamespace(st_mode=0o100600, st_uid=0)),
                  patch.object(maintenance, "ssh_command", lambda config, request: ["ssh", request]),
                  patch.object(maintenance.subprocess, "run", side_effect=send),
                  patch.object(control, "configuration", return_value=config),
                  patch.object(control, "snapshot", return_value={"enabled": True, "power_management": {}}),
                  patch.object(power, "live_observation", return_value=ASLEEP) as observe,
                  patch.object(power, "watch_idle_usb", return_value=(ASLEEP, [])) as watch,
                  patch("media_backup_common.STATE", root / "backup")):
                with self.assertRaises(subprocess.CalledProcessError):
                    maintenance.observe_backup({"media_backup": config}, root / "journal", root / "observer")
            observe.assert_called_once_with(config)
            watch.assert_called_once()
            self.assertEqual(len(calls), 1)
            self.assertTrue(calls[0].startswith("backup_observation:"))
