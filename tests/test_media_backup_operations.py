"""USB health, migration and real fork supervision using disposable host fixtures."""

from contextlib import nullcontext
import fcntl
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import media_backup_control as control
import media_backup_health as health
import media_backup_migration as migration
from media_backup_common import BackupError, atomic_json
from test_media_backup_health import fixture


class USBHealthSafetyTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.state = Path(self.temporary.name)
        self.config = control.configuration(
            {
                "backup_uuid": "fixture-usb",
                "backup_mount": "/fixture/usb",
                "sources": {"movies": "/fixture/movies", "tv_shows": "/fixture/tv"},
                "source_mounts": {"movies": {}, "tv_shows": {}},
            }
        )
        for name, value in (
            ("media_backup_health.STATE", self.state),
            ("media_backup_health.notify", Mock(return_value=True)),
        ):
            context = patch(name, value)
            context.start()
            self.addCleanup(context.stop)

    def sample(self, monitor, **kwargs):
        with patch.object(
            health, "read_health", return_value=health.parse_smart(fixture(**kwargs), 0)
        ):
            monitor.sample()

    def test_failed_counter_increase_remains_latched_after_restart(self):
        monitor = health.HealthMonitor(self.config)
        self.sample(monitor)
        baseline = (self.state / "smart-baseline.json").read_bytes()
        self.sample(monitor, resets=52)
        self.assertTrue(monitor.fatal)
        self.assertEqual((self.state / "smart-baseline.json").read_bytes(), baseline)
        restarted = health.HealthMonitor(self.config)
        self.sample(restarted, resets=52)
        self.assertTrue(restarted.fatal)

    def test_operator_acknowledgement_archives_old_baseline(self):
        monitor = health.HealthMonitor(self.config)
        self.sample(monitor)
        with patch.object(
            health,
            "read_health",
            return_value=health.parse_smart(fixture(resets=52), 0),
        ):
            health.acknowledge_baseline(self.config)
        self.assertEqual(len(list(self.state.glob("baseline-*.json"))), 1)
        restarted = health.HealthMonitor(self.config)
        self.sample(restarted, resets=52)
        self.assertFalse(restarted.fatal)

    def test_acknowledgement_cannot_accept_pending_sectors(self):
        with patch.object(
            health,
            "read_health",
            return_value=health.parse_smart(fixture(pending=1), 0),
        ):
            with self.assertRaises(BackupError):
                health.acknowledge_baseline(self.config)

    def test_maximum_thermal_pause_is_bounded(self):
        monitor = health.HealthMonitor(self.config)
        self.sample(monitor, temp=55)
        monitor.pause_started = time.monotonic() - 3601
        with self.assertRaisesRegex(BackupError, "Maximum thermal pause"):
            monitor.checkpoint()

    def test_cancel_wakes_thermal_pause(self):
        monitor = health.HealthMonitor(self.config)
        self.sample(monitor, temp=55)
        monitor.cancelled.set()
        with self.assertRaisesRegex(BackupError, "cancelled"):
            monitor.checkpoint()

    def test_smart_override_matches_registered_parent(self):
        config = dict(
            self.config,
            smart_device="/dev/disk/by-id/fixture-usb",
            smart_device_type="sat",
        )

        def resolved(path, **kwargs):
            return Path("/dev/fake1" if "by-uuid" in str(path) else "/dev/fake")

        details = Mock(st_mode=stat.S_IFBLK, st_rdev=123)
        calls = []

        def command(*arguments, **kwargs):
            calls.append(arguments)
            return subprocess.CompletedProcess(
                arguments,
                0,
                "fake\n" if arguments[0] == "lsblk" else json.dumps(fixture()),
                "",
            )

        with patch.object(
            health.shutil, "which", return_value="/usr/sbin/smartctl"
        ), patch.object(Path, "resolve", resolved), patch.object(
            Path, "stat", return_value=details
        ), patch.object(
            health, "cmd", command
        ):
            reading = health.read_health(config)
        self.assertEqual(reading["status"], "passed")
        self.assertIn(("smartctl", "-x", "-j", "-d", "sat", "/dev/fake"), calls)

    def test_smart_override_identity_mismatch_prevents_query(self):
        config = dict(self.config, smart_device="/dev/other", smart_device_type="sat")

        def resolved(path, **kwargs):
            return Path(
                "/dev/other"
                if str(path) == "/dev/other"
                else "/dev/fake1" if "by-uuid" in str(path) else "/dev/fake"
            )

        details = Mock(st_mode=stat.S_IFBLK, st_rdev=123)
        with patch.object(
            health.shutil, "which", return_value="smartctl"
        ), patch.object(Path, "resolve", resolved), patch.object(
            Path, "stat", return_value=details
        ), patch.object(
            health, "cmd", return_value=subprocess.CompletedProcess([], 0, "fake\n")
        ) as command:
            with self.assertRaisesRegex(BackupError, "does not match"):
                health.read_health(config)
        self.assertEqual(command.call_count, 1)

    def test_missing_required_fields_are_named(self):
        data = fixture()
        data["ata_device_statistics"]["pages"] = []
        config = dict(self.config, smart_device_type="sat")

        def resolved(path, **kwargs):
            return Path("/dev/fake1" if "by-uuid" in str(path) else "/dev/fake")

        with patch.object(
            health.shutil, "which", return_value="smartctl"
        ), patch.object(Path, "resolve", resolved), patch.object(
            Path, "stat", return_value=Mock(st_mode=stat.S_IFBLK, st_rdev=123)
        ), patch.object(
            health,
            "cmd",
            side_effect=[
                subprocess.CompletedProcess([], 0, "fake\n"),
                subprocess.CompletedProcess([], 4, json.dumps(data)),
            ],
        ):
            reading = health.read_health(config)
        self.assertEqual(reading["status"], "unavailable")
        self.assertIn("hardware_resets", reading["error"])
        self.assertIn("command_resets", reading["error"])

    def test_packed_seagate_timeout_and_historical_exit_flags(self):
        data = fixture()
        data["ata_smart_attributes"]["table"][2]["raw"] = {
            "value": (2 << 32) | (3 << 16) | 4
        }
        reading = health.parse_smart(data, 0x64)
        self.assertEqual(
            (reading["timeout_1"], reading["timeout_2"], reading["timeout_3"]),
            (2, 3, 4),
        )
        self.assertEqual(reading["status"], "passed")

    def test_changed_serial_for_registered_uuid_preserves_baseline(self):
        monitor = health.HealthMonitor(self.config)
        self.sample(monitor)
        original = (self.state / "smart-baseline.json").read_bytes()
        changed = health.parse_smart(fixture(), 0)
        changed["serial"] = "replacement-drive"
        with patch.object(health, "read_health", return_value=changed):
            monitor.sample()
        self.assertIn("serial", monitor.fatal)
        self.assertEqual((self.state / "smart-baseline.json").read_bytes(), original)

    def test_new_filesystem_identity_archives_previous_baseline(self):
        monitor = health.HealthMonitor(self.config)
        self.sample(monitor)
        replacement = health.HealthMonitor(
            dict(self.config, backup_uuid="different-uuid")
        )
        self.sample(replacement)
        self.assertFalse(replacement.fatal)
        self.assertEqual(len(list(self.state.glob("baseline-identity-*.json"))), 1)


class WorkerSupervisionTests(unittest.TestCase):
    def test_forked_worker_retains_shared_lock_and_is_reaped(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state = {
                "session": "1" * 32,
                "media_backup_config": {},
                "backup_allow_large_delete": True,
            }
            controller = Mock(state=state, directory=root)
            controller.save.side_effect = lambda: atomic_json(
                root / "coordinator.json", state
            )

            def worker(config, session, trigger, large_delete, parent):
                self.assertTrue(large_delete)
                self.assertEqual(os.getppid(), parent)
                with (root / "backup.lock").open("a") as other:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                atomic_json(
                    root / "last-run.json", {"session": session, "status": "complete"}
                )
                return 0

            with patch("media_backup_control.STATE", root), patch(
                "media_backup_control.ARRAY_LOCK_DIRECTORY", root
            ), patch("media_backup_control.LOCK", root / "backup.lock"), patch(
                "media_backup_control.run_worker", worker
            ):
                report = control.supervise(controller)
            self.assertTrue(state["backup_process_terminated"])
            self.assertFalse(control.process_alive(state["backup_process"]))
            self.assertEqual(report["status"], "complete")

    def test_worker_crash_cannot_reuse_previous_success(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            atomic_json(
                root / "last-run.json", {"session": "old", "status": "complete"}
            )
            controller = Mock(
                state={"session": "2" * 32, "media_backup_config": {}}, directory=root
            )
            with patch("media_backup_control.STATE", root), patch(
                "media_backup_control.ARRAY_LOCK_DIRECTORY", root
            ), patch("media_backup_control.LOCK", root / "backup.lock"), patch(
                "media_backup_control.run_worker",
                side_effect=RuntimeError("fixture crash"),
            ):
                report = control.supervise(controller)
            self.assertEqual(report["status"], "failed")
            self.assertTrue(controller.state["backup_process_terminated"])

    def test_daily_check_does_not_overlap_active_monitor(self):
        config = control.configuration({"enabled": False})
        config["enabled"] = True
        with tempfile.TemporaryDirectory() as temporary, patch(
            "media_backup_control.STATE", Path(temporary)
        ), patch("maintenance.private_directory"), patch(
            "media_backup_control.backup_lock",
            side_effect=BackupError(
                "A media backup or independent SMART check is active"
            ),
        ), patch(
            "media_backup_health.read_health"
        ) as read:
            self.assertEqual(
                control.independent_health(config)["status"], "active_monitor"
            )
            read.assert_not_called()

    def test_power_failure_after_reaping_does_not_invalidate_success(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            controller = Mock(
                state={"session": "power-session", "media_backup_config": {}},
                directory=root,
            )

            def worker(config, session, *args):
                atomic_json(
                    root / "last-run.json", {"session": session, "status": "complete"}
                )
                return 0

            def cleanup(*args, **kwargs):
                self.assertTrue(controller.state["backup_process_terminated"])
                self.assertFalse(
                    control.process_alive(controller.state["backup_process"])
                )
                self.assertTrue(kwargs["workers_terminated"])
                return {"enabled": True, "standby_result": "failed"}

            with patch.object(control, "STATE", root), patch.object(
                control, "ARRAY_LOCK_DIRECTORY", root
            ), patch.object(control, "LOCK", root / "backup.lock"), patch.object(
                control, "run_worker", worker
            ), patch(
                "media_backup_power.finish", cleanup
            ):
                report = control.supervise(controller)
            self.assertEqual(report["status"], "complete")
            self.assertEqual(report["power_management"]["standby_result"], "failed")


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / "integrated"
        self.state.mkdir()
        self.old = self.root / "legacy"
        self.old.mkdir()
        self.units = self.root / "units"
        self.units.mkdir()
        self.config_path = self.root / "maintenance.json"
        self.config_path.write_text(
            json.dumps(
                {
                    "host": "fixture",
                    "pushover": {"app_token": "existing", "user_key": "existing"},
                }
            )
        )
        config = control.configuration(
            {
                "backup_uuid": "fixture-usb",
                "backup_mount": "/fixture/usb",
                "sources": {"movies": "/fixture/movies", "tv_shows": "/fixture/tv"},
                "source_mounts": {"movies": {}, "tv_shows": {}},
            }
        )
        for key in (
            "enabled",
            "weekday",
            "daily_health_enabled",
            "daily_health_time",
            "bandwidth_mib_per_second",
            "transfer_stall_seconds",
            "progress_interval_seconds",
            "mount_check_seconds",
        ):
            config.pop(key, None)
        self.legacy_path = self.old / "settings.json"
        self.legacy_path.write_text(json.dumps(config))
        atomic_json(
            self.old / "smart-baseline.json",
            dict(health.parse_smart(fixture(), 0), uuid="fixture-usb"),
        )
        self.executable = self.old / "omv-media-backup"
        self.executable.write_text("legacy executable")
        self.executable.chmod(0o755)
        for unit in migration.UNITS:
            (self.units / unit).write_text("fixture unit")

        def command(*args, **kwargs):
            return subprocess.CompletedProcess(
                args, 0, "LoadState=loaded\nActiveState=inactive\n", ""
            )

        replacements = (
            ("media_backup_migration.STATE", self.state),
            ("media_backup_health.STATE", self.state),
            ("media_backup_migration.ARCHIVE", self.state / "legacy-archive"),
            ("media_backup_migration.UNIT_DIRECTORY", self.units),
            ("media_backup_migration.LEGACY_CONFIG", self.legacy_path),
            ("media_backup_migration.LEGACY_STATE", self.old),
            ("media_backup_migration.LEGACY_EXE", self.executable),
            ("media_backup_migration.private_file", Mock()),
            ("media_backup_migration.cmd", command),
            ("media_backup_migration.backup_lock", lambda: nullcontext()),
            ("maintenance.root_config", lambda path: json.loads(path.read_text())),
            ("maintenance.private_directory", lambda path: path.mkdir(exist_ok=True)),
            (
                "media_backup_health.read_health",
                lambda config: health.parse_smart(fixture(), 0),
            ),
            ("media_backup_health.notify", Mock(return_value=True)),
            ("media_backup.Mirror", Mock()),
        )
        for target, value in replacements:
            context = patch(target, value)
            context.start()
            self.addCleanup(context.stop)

    def test_migration_archives_and_previews_without_running_backup(self):
        import media_backup

        before = self.executable.read_bytes()
        receipt = migration.migrate(self.config_path, enable=True)
        self.assertTrue(receipt["complete"])
        config = json.loads(self.config_path.read_text())
        self.assertTrue(config["media_backup"]["enabled"])
        self.assertEqual(config["media_backup"]["weekday"], "thursday")
        self.assertEqual(config["pushover"]["app_token"], "existing")
        self.assertEqual(self.executable.read_bytes(), before)
        media_backup.Mirror.assert_called_once()
        self.assertTrue(media_backup.Mirror.call_args.kwargs["plan"])
        self.assertTrue((self.state / "smart-baseline.json").exists())
        self.assertEqual(migration.migrate(self.config_path, enable=True), receipt)

    def test_active_legacy_service_blocks_before_schedule_changes(self):
        with patch.object(
            migration,
            "cmd",
            return_value=subprocess.CompletedProcess(
                [], 0, "LoadState=loaded\nActiveState=active\n"
            ),
        ):
            with self.assertRaises(BackupError):
                migration.migrate(self.config_path, enable=True)
        self.assertNotIn("media_backup", json.loads(self.config_path.read_text()))

    def test_failed_smart_does_not_enable_integration(self):
        with patch(
            "media_backup_health.read_health",
            return_value={"status": "unavailable", "error": "fixture"},
        ):
            with self.assertRaises(BackupError):
                migration.migrate(self.config_path, enable=True)
        self.assertFalse(
            json.loads(self.config_path.read_text())["media_backup"]["enabled"]
        )
        self.assertTrue((self.state / "legacy-archive").is_dir())

    def test_cleanup_requires_successful_integrated_backup(self):
        migration.migrate(self.config_path, enable=True)
        with self.assertRaises(FileNotFoundError):
            migration.cleanup_legacy({})
        self.assertTrue(self.executable.exists())

    def test_cleanup_and_rollback_preserve_backup_media_and_state(self):
        migration.migrate(self.config_path, enable=True)
        atomic_json(
            self.state / "last-run.json", {"status": "complete", "session": "fixture"}
        )
        migration.cleanup_legacy({})
        self.assertFalse(self.executable.exists())
        self.assertFalse(any(self.units.iterdir()))
        migration.rollback(self.config_path)
        self.assertEqual(self.executable.read_text(), "legacy executable")
        self.assertTrue(all((self.units / unit).exists() for unit in migration.UNITS))
        self.assertFalse(
            json.loads(self.config_path.read_text())["media_backup"]["enabled"]
        )
        self.assertTrue((self.old / "smart-baseline.json").exists())

    def test_missing_optional_initial_unit_does_not_block_migration(self):
        (self.units / migration.UNITS[-1]).unlink()
        normal = migration.cmd

        def command(*arguments, **kwargs):
            if "show" in arguments and arguments[-1] == migration.UNITS[-1]:
                return subprocess.CompletedProcess(
                    arguments, 1, "LoadState=not-found\nActiveState=inactive\n", ""
                )
            return normal(*arguments, **kwargs)

        with patch.object(migration, "cmd", command):
            receipt = migration.migrate(self.config_path, enable=True)
        self.assertTrue(receipt["complete"])

    def test_missing_systemd_evidence_is_never_assumed_inactive(self):
        with patch.object(
            migration,
            "cmd",
            return_value=subprocess.CompletedProcess([], 1, "", "unavailable"),
        ):
            with self.assertRaises(BackupError):
                migration.inactive_units()


class PublicReportBoundsTests(unittest.TestCase):
    def test_long_history_is_not_duplicated_across_cached_reports(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            readings = {
                "temperature_history": [
                    {"at": 1700000000 + n, "temperature_c": 45} for n in range(288)
                ],
                "final": {"status": "passed", "temperature_c": 45},
            }
            for name in ("last-run", "last-success", "last-health", "progress"):
                atomic_json(
                    root / (name + ".json"),
                    {"session": "fixture", "status": "running", "health": readings},
                )
            with patch.object(control, "STATE", root):
                report = control.snapshot(
                    control.configuration(None),
                    {"session": "fixture", "jobs": {"media_backup": "running"}},
                )
            public = control.validate_public_status(report)
            self.assertLess(len(json.dumps(public)), 48000)
            self.assertIn("temperature_history", public["progress"]["health"])
            self.assertNotIn("temperature_history", public["last_run"]["health"])
            self.assertNotIn("temperature_history", public["last_success"]["health"])


class CancellationIdentityTests(unittest.TestCase):
    """Cancellation must target only the registered child, never a reused PID."""

    def test_cancel_uses_identity_checked_pidfd(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            identity = {"pid": 123, "boot": "fixture", "start": "1"}
            atomic_json(
                root / "state.json",
                {
                    "active": True,
                    "jobs": {"media_backup": "running"},
                    "backup_process": identity,
                },
            )
            read, write = os.pipe()
            os.close(write)
            with patch.object(
                control, "process_alive", return_value=True
            ), patch.object(os, "pidfd_open", return_value=read), patch.object(
                control.signal, "pidfd_send_signal"
            ) as send:
                control.cancel(root)
            send.assert_called_once_with(read, control.signal.SIGTERM)
            with self.assertRaises(OSError):
                os.fstat(read)

    def test_reused_pid_refuses_signal(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            atomic_json(
                root / "state.json",
                {
                    "active": True,
                    "jobs": {"media_backup": "running"},
                    "backup_process": {"pid": 123},
                },
            )
            with patch.object(
                control, "process_alive", return_value=False
            ), patch.object(control.signal, "pidfd_send_signal") as send:
                with self.assertRaises(BackupError):
                    control.cancel(root)
            send.assert_not_called()
