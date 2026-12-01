"""Cached schedule publication and USB scheduling/notification regression checks."""
import json
import unittest
from unittest.mock import patch

from maintenance import (array_snapshot, schedule_snapshot,
                         validate_array_status, validate_schedule_status)
from media_backup_control import configuration, complete_notification
import test_maintenance_remote as host_fixtures
import test_media_backup_integration as backup_fixtures


class ScheduleSchemaTests(unittest.TestCase):
    """Only fixed timing fields cross the read-only status boundary."""

    def test_default_runtime_times_and_disabled_backup(self):
        data = schedule_snapshot(configuration(None), {"active": False}, {"start": 20, "stop": 5})
        self.assertEqual((data["hold_minute"], data["sync_minute"], data["start_cutoff_minute"]), (120, 121, 360))
        self.assertEqual(data["scrub_weekday"], 0)
        self.assertEqual(data["backup_weekday"], 3)
        self.assertFalse(data["backup_enabled"])
        self.assertFalse(data["catchup_active"])
        self.assertEqual(data["daily_health_minute"], 420)
        self.assertEqual((data["standby_max_attempts"], data["standby_verify_seconds"]), (3, 10))

    def test_configured_weekday_health_time_and_preserved_catchup(self):
        config = configuration({"weekday": "tuesday", "daily_health_time": "09:15"})
        with patch("media_backup_power.target", side_effect=AssertionError("Schedule queried USB")):
            data = schedule_snapshot(config, {"active": True, "status_problem": True}, {"start": 30, "stop": 7})
            public = array_snapshot({"schedule_status": data})
            self.assertEqual(validate_array_status(public)["schedule"], data)
        self.assertEqual(data["backup_weekday"], 1)
        self.assertEqual(data["daily_health_minute"], 555)
        self.assertEqual((data["catchup_start"], data["catchup_stop"]), (30, 7))
        self.assertTrue(data["catchup_active"])
        self.assertTrue(data["coverage_problem"])
        self.assertIsNone(schedule_snapshot(config, {}, {"start": 20, "stop": 5})["catchup_active"])

    def test_schema_rejects_unknown_fields_bad_types_and_out_of_range_times(self):
        valid = schedule_snapshot(configuration(None), {}, {"start": 20, "stop": 5})
        for invalid in ({"password": "secret"}, {"sync_minute": 1440}, {"backup_weekday": 7},
                        {"daily_health_minute": True}, {"catchup_active": "daily"},
                        {"catchup_start": 5}, {"array_watch_seconds": 0},
                        {"standby_max_attempts": 4}, {"standby_verify_seconds": True}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                validate_schedule_status({**valid, **invalid})

    def test_routine_completion_keeps_original_message_without_power_commentary(self):
        report = {"session": "a" * 32, "status": "complete", "notification_message": "Copied files; SMART passed.",
                  "power_management": {"enabled": True, "mounted": False, "standby_result": "verified"}}
        with patch("media_backup_common.notification_context"), patch("media_backup_control.notify") as notify:
            complete_notification(report)
        notify.assert_called_once_with("Media backup complete", "Copied files; SMART passed.", 0)


class ScheduleProtocolTests(unittest.TestCase):
    """Use real two-host journals with mocked Docker/SSH/storage boundaries."""
    setUp = host_fixtures.RemoteMaintenanceTests.setUp
    docker = host_fixtures.RemoteMaintenanceTests.docker
    process = host_fixtures.RemoteMaintenanceTests.process
    at = host_fixtures.RemoteMaintenanceTests.at

    def test_schedule_is_published_without_usb_backup_and_persists_mode(self):
        self.controller.tick(self.at(10, 2, 1))
        data = json.loads(self.marker.read_text())["snapraid"]["schedule"]
        self.assertFalse(data["backup_enabled"])
        self.assertFalse(data["catchup_active"])
        self.assertEqual(data["sync_minute"], 121)
        self.assertFalse(self.controller.state["active"])

    def test_active_sessions_keep_frozen_backup_schedule(self):
        self.controller.tick(self.at(10, 2))
        self.controller.backup_settings["weekday"] = "saturday"
        self.controller.save()
        self.assertEqual(self.controller.state["schedule_status"]["backup_weekday"], 3)
        self.controller.tick(self.at(10, 2, 1))
        self.controller.save()
        self.assertEqual(self.controller.state["schedule_status"]["backup_weekday"], 5)


class USBOrderingTests(unittest.TestCase):
    """USB readiness belongs to backup days after the saved array job plan."""
    setUp = backup_fixtures.WeeklyBackupTests.setUp
    docker = backup_fixtures.WeeklyBackupTests.docker
    process = backup_fixtures.WeeklyBackupTests.process
    at = backup_fixtures.WeeklyBackupTests.at
    backup = backup_fixtures.WeeklyBackupTests.backup

    def test_usb_failure_after_catchup_does_not_repeat_array_jobs_or_prevent_safe_restore(self):
        from maintenance import SnapraidStatus
        self.coverage_report = SnapraidStatus(text="No sync is in progress.\nThe 25% of the array is not scrubbed.\nNo error detected.", complete=True)
        def failed_usb(coordinator):
            self.assertEqual(self.jobs, [self.paths["sync"], self.paths["scrub"]])
            self.assertEqual(coordinator.state["jobs"]["scrub"], "complete")
            coordinator.state["backup_process_terminated"] = True
            return {"status": "failed", "failure_code": "usb_unavailable", "elapsed_seconds": 0}
        with patch("media_backup_control.supervise", side_effect=failed_usb) as worker:
            self.controller.tick(self.at(12, 2, 1))
        worker.assert_called_once()
        self.assertFalse(self.controller.state["active"])
        self.assertEqual(self.controller.state["backup_result"], "failed")
        self.assertTrue(all(row["State"]["Running"] for row in self.rows.values()))

    def test_normal_non_backup_day_never_prepares_usb(self):
        with patch("media_backup_power.prepare", side_effect=AssertionError("Non-backup USB wake")):
            self.controller.tick(self.at(10, 2, 1))
        self.assertEqual(self.jobs, [self.paths["sync"]])
        self.assertFalse(self.backups)
