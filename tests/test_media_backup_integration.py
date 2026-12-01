"""Isolated weekly backup coordination, restart, failure and protocol regressions."""

from contextlib import nullcontext
import json
import unittest
from unittest.mock import patch

from maintenance import RemoteCoordinator, MaintenanceError
from media_backup_common import BackupError
from media_backup_control import configuration, validate_public_status, manual
import test_maintenance_remote as fixtures


class WeeklyBackupTests(unittest.TestCase):
    """Reuse the two-host simulator while leaving all destructive work mocked."""

    docker = fixtures.RemoteMaintenanceTests.docker
    process = fixtures.RemoteMaintenanceTests.process
    at = fixtures.RemoteMaintenanceTests.at

    def setUp(self):
        fixtures.RemoteMaintenanceTests.setUp(self)
        self.backups = []
        self.backup_outcome = "complete"
        self.connection["media_backup"] = {
            "enabled": True,
            "power_management": {"enabled": False},
            "monthly_verification": {"weekday": "after_backup"},
            "sources": {"movies": "/fixture/movies", "tv_shows": "/fixture/tv"},
            "source_mounts": {"movies": {}, "tv_shows": {}},
            "backup_mount": "/fixture/usb",
            "backup_uuid": "fixture-usb",
        }
        self.controller = RemoteCoordinator(self.omv, self.connection)
        self.backup_temp = self.root / "backup-state"
        self.backup_temp.mkdir()
        for target, replacement in (
            ("media_backup_control.STATE", self.backup_temp),
            ("media_backup.check_sources", lambda config: {}),
            ("media_backup.check_branches", lambda config: None),
            ("media_backup_control.assert_no_snapraid", lambda: None),
            ("media_backup_control.supervise", self.backup),
            ("media_backup_control.backup_lock", lambda: nullcontext()),
            ("media_backup_control.array_job_lock", lambda: nullcontext()),
        ):
            context = patch(target, replacement)
            context.start()
            self.addCleanup(context.stop)

    def backup(self, coordinator, **options):
        self.assertFalse(any(row["State"]["Running"] for row in self.rows.values()))
        self.assertTrue(json.loads(self.marker.read_text())["active"])
        self.assertEqual(coordinator.state["jobs"]["sync"], "complete")
        self.assertIn(coordinator.state["jobs"].get("scrub"), (None, "complete"))
        self.assertEqual(coordinator.state["jobs"]["media_backup"], "running")
        self.backups.append(coordinator.state["session"])
        coordinator.state["backup_process_terminated"] = True
        return {
            "session": coordinator.state["session"],
            "status": self.backup_outcome,
            "elapsed_seconds": 123,
            "monthly_verification": (
                {"status": self.backup_outcome}
                if coordinator.state.get("monthly_verification")
                else None
            ),
        }

    def test_thursday_sync_then_backup_without_scrub(self):
        self.controller.tick(self.at(12, 2, 1))
        self.assertEqual(self.jobs, [self.paths["sync"]])
        self.assertEqual(len(self.backups), 1)
        self.assertFalse(self.controller.state["active"])
        self.assertEqual(self.controller.state["backup_weekly_slot"], "2026-11-12")
        self.assertEqual(self.controller.state["backup_result"], "complete")
        actions = [command[-1].split()[0] for command in self.ssh]
        self.assertLess(actions.index("media_backup"), actions.index("finish"))

    def test_monday_scrub_has_no_backup(self):
        self.controller.tick(self.at(9, 2, 1))
        self.assertEqual(self.jobs, [self.paths["sync"], self.paths["scrub"]])
        self.assertFalse(self.backups)

    def test_tuesday_sync_only(self):
        self.controller.tick(self.at(10, 2, 1))
        self.assertEqual(self.jobs, [self.paths["sync"]])
        self.assertFalse(self.backups)

    def test_thursday_catchup_scrub_before_backup(self):
        from maintenance import SnapraidStatus

        self.coverage_report = SnapraidStatus(
            text="No sync is in progress.\nThe 25% of the array is not scrubbed.\nNo error detected.",
            complete=True,
        )
        self.controller.tick(self.at(12, 2, 1))
        self.assertEqual(self.jobs, [self.paths["sync"], self.paths["scrub"]])
        self.assertEqual(len(self.backups), 1)

    def test_friday_catchup_without_backup(self):
        from maintenance import SnapraidStatus

        self.coverage_report = SnapraidStatus(
            text="No sync is in progress.\nThe 25% of the array is not scrubbed.\nNo error detected.",
            complete=True,
        )
        self.controller.tick(self.at(13, 2, 1))
        self.assertEqual(self.jobs, [self.paths["sync"], self.paths["scrub"]])
        self.assertFalse(self.backups)

    def test_configurable_weekday(self):
        self.connection["media_backup"]["weekday"] = "wednesday"
        self.controller = RemoteCoordinator(self.omv, self.connection)
        self.controller.tick(self.at(11, 2, 1))
        self.assertEqual(len(self.backups), 1)

    def test_monday_overlap_warning(self):
        self.connection["media_backup"]["weekday"] = "monday"
        self.controller = RemoteCoordinator(self.omv, self.connection)
        with self.assertLogs("maintenance", level="WARNING") as logs:
            self.controller.prepare(self.at(9, 2))
        self.assertIn("overlaps", logs.output[0])

    def test_no_duplicate_after_restart_and_repeated_ticks(self):
        self.controller.tick(self.at(12, 2, 1))
        for hour in (3, 4, 8):
            self.controller = RemoteCoordinator(self.omv, self.connection)
            self.controller.tick(self.at(12, hour))
        self.assertEqual(len(self.backups), 1)
        self.assertEqual(len(self.jobs), 1)

    def test_thursday_session_overruns_midnight(self):
        self.controller.tick(self.at(12, 2))
        self.assertFalse(self.backups)
        self.controller = RemoteCoordinator(self.omv, self.connection)
        self.controller.tick(self.at(13, 8))
        self.assertEqual(len(self.backups), 1)
        self.assertEqual(self.controller.state["backup_weekly_slot"], "2026-11-12")

    def test_active_plan_keeps_original_configuration(self):
        self.controller.tick(self.at(12, 2))
        self.connection["media_backup"]["weekday"] = "friday"
        self.connection["media_backup"]["reserve_gib"] = 100
        self.controller = RemoteCoordinator(self.omv, self.connection)
        self.controller.tick(self.at(12, 3))
        self.assertEqual(len(self.backups), 1)
        self.assertEqual(
            self.controller.state["media_backup_config"]["reserve_gib"], 50
        )

    def test_failed_sync_prevents_backup_and_restore(self):
        self.returncode = 23
        with self.assertRaises(MaintenanceError):
            self.controller.tick(self.at(12, 2, 1))
        self.assertFalse(self.backups)
        self.assertTrue(self.controller.state["active"])

    def test_failed_scrub_prevents_backup(self):
        self.controller.prepare(self.at(12, 2))
        self.controller.state["jobs"]["sync"] = "complete"
        self.controller.state["scrub_policy_pending"] = False
        self.controller.state["jobs"]["scrub"] = "pending"
        self.controller.save()
        self.returncode = 9
        with self.assertRaises(MaintenanceError):
            self.controller.tick(self.at(12, 3))
        self.assertFalse(self.backups)

    def test_usb_only_failure_restores_but_stays_failed(self):
        self.backup_outcome = "failed"
        self.controller.tick(self.at(12, 2, 1))
        self.assertFalse(self.controller.state["active"])
        self.assertEqual(self.controller.state["backup_result"], "failed")
        self.assertEqual(
            self.controller.state["backup_history"]["2026-11-12"], "failed"
        )
        self.assertTrue(all(row["State"]["Running"] for row in self.rows.values()))

    def test_production_failure_after_usb_failure_retains_hold(self):
        self.backup_outcome = "failed"
        backup = self.backup

        def failed_health(coordinator):
            result = backup(coordinator)
            self.health["complete"] = False
            return result

        with patch("media_backup_control.supervise", failed_health):
            with self.assertRaises(MaintenanceError):
                self.controller.tick(self.at(12, 2, 1))
        self.assertTrue(self.controller.state["active"])
        self.assertFalse(any(row["State"]["Running"] for row in self.rows.values()))

    def test_live_worker_prevents_restore(self):
        def not_terminated(coordinator):
            return {"status": "failed"}

        with patch("media_backup_control.supervise", not_terminated):
            with self.assertRaisesRegex(MaintenanceError, "termination"):
                self.controller.tick(self.at(12, 2, 1))
        self.assertTrue(self.controller.state["active"])
        with self.assertRaisesRegex(MaintenanceError, "backup-cancel"):
            self.controller.authorize_retry()

    def test_lost_finish_ack_does_not_restop_or_rerun(self):
        self.lose_finish = True
        with self.assertRaises(MaintenanceError):
            self.controller.tick(self.at(12, 2, 1))
        calls = len(self.calls)
        self.controller = RemoteCoordinator(self.omv, self.connection)
        self.controller.tick(self.at(13, 9))
        self.assertEqual(len(self.backups), 1)
        # Progress publication may inspect identities but must not stop again.
        self.assertFalse(any(call[0] == "stop" for call in self.calls[calls:]))
        self.assertFalse(self.controller.state["active"])

    def test_old_agent_rejects_before_backup(self):
        remote = self.controller.remote

        def old(action):
            if action == "media_backup":
                raise MaintenanceError("old agent")
            return remote(action)

        with patch.object(self.controller, "remote", old):
            with self.assertRaises(MaintenanceError):
                self.controller.tick(self.at(12, 2, 1))
        self.assertFalse(self.backups)
        self.assertEqual(self.controller.state["jobs"]["media_backup"], "pending")

    def test_previously_stopped_app_remains_stopped(self):
        self.rows["sonarr"]["State"]["Running"] = False
        self.controller.tick(self.at(12, 2, 1))
        self.assertFalse(self.rows["sonarr"]["State"]["Running"])
        self.assertTrue(self.rows["radarr"]["State"]["Running"])

    def test_manual_does_not_consume_thursday_slot(self):
        self.controller.tick(self.at(11, 2, 1))
        with patch("maintenance.datetime") as clock:
            clock.now.return_value = self.at(12, 1)
            # manual() imports datetime from its own module.
            with patch("media_backup_control.datetime") as backup_clock:
                backup_clock.now.return_value = self.at(12, 1)
                manual(self.controller)
        self.assertEqual(self.controller.state["backup_trigger"], "manual")
        self.assertNotIn("2026-11-12", self.controller.state["backup_history"])
        self.controller.tick(self.at(12, 2, 1))
        self.assertEqual(len(self.backups), 2)
        self.assertEqual(self.controller.state["backup_trigger"], "weekly")

    def test_missed_weekly_slot_recorded_without_catchup(self):
        self.controller.tick(self.at(11, 2, 1))
        self.controller.tick(self.at(13, 2, 1))
        self.assertEqual(
            self.controller.state["backup_history"]["2026-11-12"], "missed"
        )
        self.assertFalse(self.backups)

    def test_running_phase_survives_reboot_without_automatic_retry(self):
        self.controller.tick(self.at(12, 2))
        self.controller.state["jobs"]["sync"] = "complete"
        self.controller.state["jobs"]["media_backup"] = "running"
        self.controller.state["backup_process"] = {
            "pid": 99999999,
            "boot": "old-boot",
            "start": "1",
        }
        self.controller.save()
        self.controller = RemoteCoordinator(self.omv, self.connection)
        with self.assertRaises(MaintenanceError):
            self.controller.tick(self.at(13, 3))
        self.assertFalse(self.backups)

    def test_status_publication_failure_does_not_block_safe_restoration(self):
        original = self.controller.remote

        def remote(action):
            if action.startswith("backup_status:"):
                raise MaintenanceError("fixture publication failure")
            return original(action)

        with patch.object(self.controller, "remote", remote):
            self.controller.tick(self.at(12, 2, 1))
        self.assertFalse(self.controller.state["active"])
        self.assertEqual(self.controller.state["backup_result"], "complete")

    def test_container_identity_change_after_backup_retains_hold(self):
        original = self.backup

        def replaced(coordinator):
            result = original(coordinator)
            self.rows["sonarr"]["Id"] = "replacement"
            return result

        with patch("media_backup_control.supervise", replaced):
            with self.assertRaises(MaintenanceError):
                self.controller.tick(self.at(12, 2, 1))
        self.assertTrue(self.controller.state["active"])

    def test_manual_preflight_failure_requires_explicit_retry(self):
        self.precheck["passed"] = False
        with self.assertRaises(MaintenanceError):
            manual(self.controller)
        self.assertEqual(self.controller.state["jobs"]["media_backup"], "failed")
        with self.assertRaises(MaintenanceError):
            self.controller.tick(self.at(12, 3))
        self.assertFalse(self.backups)

    def test_busy_lock_before_child_launch_can_restore_with_failure(self):
        with patch(
            "media_backup_control.supervise",
            side_effect=BackupError("backup lock busy"),
        ):
            self.controller.tick(self.at(12, 2, 1))
        self.assertFalse(self.controller.state["active"])
        self.assertEqual(self.controller.state["backup_result"], "failed")
        self.assertFalse(self.backups)

    def test_first_thursday_plans_monthly_sizes_and_timestamps(self):
        self.controller.tick(self.at(5, 2, 1))
        self.assertEqual(
            self.controller.state["monthly_verification"]["status"], "complete"
        )
        self.assertFalse(
            self.controller.state["monthly_verification"]["full_checksums"]
        )
        self.assertEqual(
            self.controller.state["verification_history"], {"2026-11": "complete"}
        )
        self.controller.tick(self.at(12, 2, 1))
        self.assertNotIn("monthly_verification", self.controller.state)
        self.assertEqual(
            self.controller.state["verification_history"]["2026-11"], "complete"
        )

    def test_first_thursday_overrun_and_restart_preserve_monthly_plan(self):
        self.controller.tick(self.at(5, 2))
        self.assertEqual(
            self.controller.state["monthly_verification"]["status"], "pending"
        )
        self.connection["media_backup"]["monthly_verification"] = {"enabled": False}
        self.controller = RemoteCoordinator(self.omv, self.connection)
        self.controller.tick(self.at(6, 8))
        self.assertEqual(
            self.controller.state["monthly_verification"]["slot"], "2026-11"
        )
        self.assertEqual(
            self.controller.state["monthly_verification"]["status"], "complete"
        )
        self.assertEqual(len(self.backups), 1)

    def test_manual_first_thursday_does_not_consume_monthly_slot(self):
        with patch("media_backup_control.datetime") as clock:
            clock.now.return_value = self.at(5, 1)
            manual(self.controller)
        self.assertNotIn("monthly_verification", self.controller.state)
        self.assertNotIn("2026-11", self.controller.state["verification_history"])
        self.controller.tick(self.at(5, 2, 1))
        self.assertEqual(
            self.controller.state["verification_history"]["2026-11"], "complete"
        )

    def test_failed_sync_never_starts_monthly_verification(self):
        self.returncode = 23
        with self.assertRaises(MaintenanceError):
            self.controller.tick(self.at(5, 2, 1))
        self.assertEqual(
            self.controller.state["monthly_verification"]["status"], "pending"
        )
        self.assertFalse(self.backups)

    def test_monthly_failure_is_terminal_and_does_not_repeat(self):
        self.backup_outcome = "failed"
        self.controller.tick(self.at(5, 2, 1))
        self.assertEqual(
            self.controller.state["verification_history"]["2026-11"], "failed"
        )
        self.controller = RemoteCoordinator(self.omv, self.connection)
        self.controller.tick(self.at(5, 3))
        self.assertEqual(len(self.backups), 1)

    def test_recovery_rejects_previous_sessions_monthly_report(self):
        from media_backup_control import recover

        self.controller.tick(self.at(5, 2))
        self.controller.state["jobs"].update(sync="complete", media_backup="running")
        self.controller.state.update(
            backup_worker_result="complete",
            backup_worker_exit_code=0,
            backup_process={"pid": 99999999, "boot": "old", "start": "1"},
        )
        (self.backup_temp / "last-run.json").write_text(
            json.dumps(
                {
                    "session": "previous-session",
                    "status": "complete",
                    "monthly_verification": {"status": "complete"},
                }
            )
        )
        self.controller.save()
        recover(self.controller)
        self.assertEqual(self.controller.state["backup_result"], "failed")
        self.assertEqual(
            self.controller.state["verification_history"]["2026-11"], "failed"
        )
        self.assertFalse(self.backups)

    def test_recovery_preserves_completed_backup_after_power_phase_crash(self):
        from media_backup_control import recover

        self.controller.tick(self.at(12, 2))
        self.controller.state["jobs"].update(sync="complete", media_backup="running")
        self.controller.state.update(
            backup_process_terminated=True,
            backup_worker_result="complete",
            backup_worker_exit_code=0,
            backup_process={"pid": 99999999, "boot": "old", "start": "1"},
        )
        (self.backup_temp / "last-run.json").write_text(
            json.dumps(
                {"session": self.controller.state["session"], "status": "complete"}
            )
        )
        self.controller.save()
        recover(self.controller)
        self.assertFalse(self.controller.state["active"])
        self.assertEqual(self.controller.state["backup_result"], "complete")
        self.assertEqual(
            self.controller.state["backup_history"]["2026-11-12"], "complete"
        )
        self.assertFalse(self.backups)


class BackupConfigurationTests(unittest.TestCase):
    """Invalid configuration and public data must fail closed without hardware."""

    def test_disabled_by_default_and_confirmed_limits(self):
        config = configuration(None)
        self.assertFalse(config["enabled"])
        self.assertEqual(config["max_thermal_pause_seconds"], 3600)
        self.assertEqual(config["transfer_stall_seconds"], 900)
        self.assertEqual(config["weekday"], "thursday")

    def test_enabled_without_registration_fails(self):
        with self.assertRaises(BackupError):
            configuration({"enabled": True})

    def test_required_smart_cannot_be_disabled(self):
        with self.assertRaises(BackupError):
            configuration({"smart": False})

    def test_unknown_options_rejected(self):
        with self.assertRaises(BackupError):
            configuration({"temperature_pauss_c": 55})

    def test_invalid_intervals_and_thermal_order(self):
        for config in (
            {"smart_poll_seconds": 0},
            {"temperature_pause_c": 44},
            {"temperature_resume_below_c": 46},
            {"transfer_stall_seconds": True},
        ):
            with self.subTest(config=config), self.assertRaises(BackupError):
                configuration(config)

    def test_status_schema_rejects_injected_file_path(self):
        with self.assertRaises(BackupError):
            validate_public_status({"progress": {"current_file": "/etc/private"}})

    def test_status_schema_rejects_nonfinite_metrics(self):
        with self.assertRaises(BackupError):
            validate_public_status({"progress": {"free_bytes": float("nan")}})

    def test_status_schema_sanitizes_unknown_keys(self):
        self.assertEqual(
            validate_public_status({"enabled": True, "password": "secret"}),
            {"enabled": True},
        )

    def test_smart_and_missed_slots_survive_public_schema(self):
        data = {
            "missed_slots": ["2026-11-12"],
            "progress": {"health": {"final": {"status": "passed", "pending": 0}}},
        }
        self.assertEqual(validate_public_status(data), data)
