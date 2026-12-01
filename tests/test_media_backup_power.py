"""Synthetic USB power lifecycle tests; never issue real disk or mount commands."""

from contextlib import nullcontext, ExitStack
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import media_backup_power as power
import media_backup_control as control
import media_backup_common as common
from media_backup_common import BackupError, atomic_json
from test_media_backup_health import fixture
import media_backup_health as health


class PowerTests(unittest.TestCase):
    """Exercise fixed argv and ordering against an emulated enclosure/filesystem."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.mount = self.root / "usb"
        self.mount.mkdir()
        self.config = control.configuration(
            {
                "backup_uuid": "test-usb",
                "backup_mount": str(self.mount),
                "smart_device": "/dev/disk/by-id/test-usb",
                "smart_device_type": "sat",
                "power_management": {"spinup_seconds": 0},
            }
        )
        self.disk = power.Target(
            Path("/dev/fixture1"),
            Path("/dev/fixture"),
            "/dev/disk/by-id/test-usb",
            123,
            120,
        )
        self.is_mounted = False
        self.state = "standby"
        self.commands = []
        self.sleep = Mock()
        sleep_patch = patch("media_backup_power.time.sleep", self.sleep)
        sleep_patch.start()
        self.addCleanup(sleep_patch.stop)
        self.replies = {}
        self.fstab = self.root / "fstab"
        self.fstab.write_text(
            "UUID=test-usb " + str(self.mount) + " xfs defaults 0 2\n"
        )
        self.fstab.chmod(0o600)
        for name, value in (
            ("media_backup_power.STATE", self.root),
            ("media_backup_control.STATE", self.root),
            ("media_backup_health.STATE", self.root),
            ("media_backup_common.STATE", self.root),
            ("media_backup_power.FSTAB", self.fstab),
            ("media_backup_power.target", lambda config: self.disk),
            ("media_backup_power.assert_safe_target", Mock()),
            ("media_backup_power.mounted", lambda config: self.is_mounted),
            ("media_backup_power.cmd", self.command),
            ("media_backup_power.notify", Mock(return_value=True)),
            ("media_backup_health.notify", Mock(return_value=True)),
            (
                "media_backup.backup_mount",
                lambda config: (self.mount, {"uuid": "test-usb", "fstype": "xfs"}),
            ),
            ("maintenance.private_directory", lambda path: path.mkdir(exist_ok=True)),
        ):
            context = patch(name, value)
            context.start()
            self.addCleanup(context.stop)

    def command(self, *args, **kwargs):
        self.commands.append((args, kwargs))
        operation = (
            "probe"
            if args[:3] == ("smartctl", "-j=o", "-n")
            else args[0] if args[0] != "smartctl" else args[2]
        )
        if operation in self.replies:
            return self.replies[operation]
        if operation == "probe":
            name = {"standby": "STANDBY", "active": "ACTIVE or IDLE", "idle": "IDLE"}[
                self.state
            ]
            return subprocess.CompletedProcess(
                args,
                3 if self.state == "standby" else 0,
                json.dumps({"power_mode": {"name": name}}),
                "",
            )
        if operation == "dd":
            self.state = "active"
        elif operation == "mount":
            self.is_mounted = True
        elif operation == "umount":
            self.is_mounted = False
        elif operation in ("standby,now", "hdparm", "sg_start"):
            self.state = "standby"
        return subprocess.CompletedProcess(
            args, 1 if operation == "fuser" else 0, "", ""
        )

    def names(self):
        return [
            args[0] if args[0] != "smartctl" else args[2]
            for args, options in self.commands
        ]

    def test_prepare_wakes_then_mounts_registered_volume(self):
        power.prepare(self.config)
        self.assertTrue(self.is_mounted)
        self.assertLess(self.names().index("dd"), self.names().index("mount"))
        self.assertIn("standby,241", self.names())
        self.assertIsNotNone(power.public_status(self.config)["last_wake_at"])

    def test_success_flushes_unmounts_then_standby_without_payload_reads(self):
        self.is_mounted = True
        report = power.finish(self.config, workers_terminated=True)
        self.assertEqual(self.names(), ["sync", "fuser", "umount", "standby,now", "-n"])
        self.assertFalse(report["mounted"])
        self.assertEqual(report["standby_result"], "verified")
        self.assertEqual(report["power_state"], "standby")
        self.assertIsNotNone(report["last_standby_at"])

    def test_standby_request_waits_ten_seconds_before_nonwaking_verification(self):
        events = []
        original = self.command
        def command(*args, **kwargs):
            events.append("query" if args[:3] == ("smartctl", "-j=o", "-n") else "request")
            return original(*args, **kwargs)
        self.sleep.side_effect = lambda seconds: events.append(("wait", seconds))
        with patch.object(power, "cmd", side_effect=command):
            result = power.standby(self.config)
        self.assertEqual(events, ["request", ("wait", 10), "query"])
        self.assertEqual(result["standby_result"], "verified")
        self.assertEqual(result["standby_attempts"], 1)

    def test_second_and_third_attempt_success_stop_immediately(self):
        for succeeds_on in (2, 3):
            with self.subTest(succeeds_on=succeeds_on):
                self.commands.clear()
                self.sleep.reset_mock()
                original = self.command
                attempts = 0
                def command(*args, **kwargs):
                    nonlocal attempts
                    result = original(*args, **kwargs)
                    if args[:3] == ("smartctl", "-s", "standby,now"):
                        attempts += 1
                        self.state = "standby" if attempts >= succeeds_on else "active"
                    return result
                with patch.object(power, "cmd", side_effect=command):
                    result = power.standby(self.config)
                self.assertEqual(result["standby_result"], "verified")
                self.assertEqual(result["standby_attempts"], succeeds_on)
                self.assertEqual(self.names().count("standby,now"), succeeds_on)
                self.assertEqual(self.names().count("-n"), succeeds_on)
                self.assertEqual(self.sleep.call_args_list, [unittest.mock.call(10)] * succeeds_on)

    def test_still_active_after_three_attempts_stops_with_failure(self):
        original = self.command
        def command(*args, **kwargs):
            result = original(*args, **kwargs)
            if args[:3] == ("smartctl", "-s", "standby,now"):
                self.state = "active"
            return result
        with patch.object(power, "cmd", side_effect=command):
            result = power.standby(self.config)
        self.assertEqual(result["standby_result"], "failed")
        self.assertEqual(result["power_state"], "active")
        self.assertEqual(result["last_error"], "standby_failed")
        self.assertEqual(self.names().count("standby,now"), 3)
        self.assertEqual(self.sleep.call_args_list, [unittest.mock.call(10)] * 3)
        self.assertNotIn("last_standby_at", result)

    def test_unknown_verification_does_not_trigger_blind_retry(self):
        self.replies["probe"] = subprocess.CompletedProcess([], 2, "{}", "query failed")
        result = power.standby(self.config)
        self.assertEqual(result["standby_result"], "unverified")
        self.assertEqual(result["power_state"], "unknown")
        self.assertEqual(self.names().count("standby,now"), 1)
        self.sleep.assert_called_once_with(10)

    def test_changed_identity_after_wait_blocks_query_and_another_request(self):
        def disappear(_seconds):
            self.disk = power.Target(self.disk.partition, self.disk.physical, self.disk.device, 999, 998)
        self.sleep.side_effect = disappear
        with self.assertRaisesRegex(BackupError, "identity changed"):
            power.standby(self.config)
        self.assertEqual(self.names(), ["standby,now"])

    def test_remounted_device_after_wait_never_receives_a_second_request(self):
        self.sleep.side_effect = lambda _seconds: setattr(self, "is_mounted", True)
        result = power.standby(self.config)
        self.assertEqual(result["standby_result"], "unverified")
        self.assertEqual(result["last_error"], "mounted_standby_refused")
        self.assertEqual(self.names().count("standby,now"), 1)

    def test_command_failure_retries_only_after_confirmed_active_reading(self):
        original = self.command
        attempts = 0
        def command(*args, **kwargs):
            nonlocal attempts
            result = original(*args, **kwargs)
            if args[:3] == ("smartctl", "-s", "standby,now"):
                attempts += 1
                if attempts == 1:
                    self.state = "active"
                    return subprocess.CompletedProcess(args, 1, "", "transient request failure")
            return result
        with patch.object(power, "cmd", side_effect=command):
            result = power.standby(self.config)
        self.assertEqual(result["standby_result"], "verified")
        self.assertEqual(result["standby_attempts"], 2)
        self.assertIsNone(result["last_error"])

    def test_production_protection_is_rechecked_before_retry(self):
        original = self.command
        def command(*args, **kwargs):
            result = original(*args, **kwargs)
            if args[:3] == ("smartctl", "-s", "standby,now"):
                self.state = "active"
            return result
        with patch.object(power, "cmd", side_effect=command), patch.object(
            power, "assert_safe_target", side_effect=[None, None, BackupError("protected target changed")]
        ):
            with self.assertRaisesRegex(BackupError, "protected target changed"):
                power.standby(self.config)
        self.assertEqual(self.names().count("standby,now"), 1)

    def test_live_worker_blocks_all_cleanup(self):
        with self.assertRaises(BackupError):
            power.finish(self.config, workers_terminated=False)
        self.assertFalse(self.commands)

    def test_busy_filesystem_is_never_forced_or_spun_down(self):
        self.is_mounted = True
        self.replies["fuser"] = subprocess.CompletedProcess([], 0, "42", "")
        report = power.finish(self.config, workers_terminated=True)
        self.assertEqual(report["last_error"], "filesystem_busy")
        self.assertNotIn("umount", self.names())
        self.assertNotIn("standby,now", self.names())
        self.assertTrue(self.is_mounted)

    def test_normal_unmount_failure_never_uses_force_or_lazy(self):
        self.is_mounted = True
        self.replies["umount"] = subprocess.CompletedProcess([], 32, "", "busy")
        report = power.finish(self.config, workers_terminated=True)
        self.assertEqual(report["last_error"], "filesystem_busy")
        self.assertNotIn("standby,now", self.names())
        for args, options in self.commands:
            self.assertNotIn("-l", args)
            self.assertNotIn("--force", args)

    def test_failed_flush_does_not_unmount_or_standby(self):
        self.is_mounted = True
        self.replies["sync"] = subprocess.CompletedProcess([], 1, "", "I/O error")
        report = power.finish(self.config, workers_terminated=True)
        self.assertEqual(report["last_error"], "flush_failed")
        self.assertEqual(self.names(), ["sync"])

    def test_failed_backup_can_clean_up_after_confirmed_exit(self):
        self.is_mounted = True
        self.assertEqual(
            power.finish(self.config, success=False, workers_terminated=True)[
                "standby_result"
            ],
            "verified",
        )

    def test_unresponsive_storage_defers_cleanup_without_extra_io(self):
        report = power.finish(
            self.config,
            success=False,
            workers_terminated=True,
            storage_responsive=False,
        )
        self.assertEqual(report["last_error"], "filesystem_unresponsive")
        self.assertFalse(self.commands)

    def test_mount_failure_leaves_root_directory_empty(self):
        self.replies["mount"] = subprocess.CompletedProcess([], 1, "", "mount failed")
        with self.assertRaises(BackupError):
            power.prepare(self.config)
        self.assertFalse(self.is_mounted)
        self.assertFalse(list(self.mount.iterdir()))

    def test_mismatched_fstab_refuses_mount(self):
        self.fstab.write_text("UUID=other " + str(self.mount) + " xfs defaults 0 2\n")
        with self.assertRaisesRegex(BackupError, "UUID differs"):
            power.registered_mount(self.config)
        self.assertNotIn("mount", self.names())

    def test_standby_while_mounted_is_refused(self):
        self.is_mounted = True
        with self.assertRaises(BackupError):
            power.standby(self.config)
        self.assertFalse(self.commands)

    def test_unsupported_standby_is_not_reissued(self):
        self.replies["standby,now"] = subprocess.CompletedProcess(
            [], 4, "", "Operation not supported"
        )
        self.assertEqual(
            power.finish(self.config, workers_terminated=True)["standby_result"],
            "unsupported",
        )
        self.commands.clear()
        self.assertEqual(
            power.finish(self.config, workers_terminated=True)["standby_result"],
            "unsupported",
        )
        self.assertFalse(self.commands)

    def test_unsupported_probe_is_cached_but_disconnect_is_still_detected(self):
        self.replies["probe"] = subprocess.CompletedProcess(
            [],
            5,
            json.dumps(
                {
                    "smartctl": {
                        "messages": [{"string": "CHECK POWER MODE not supported"}]
                    }
                }
            ),
            "",
        )
        self.assertEqual(power.probe(self.config)["probe_result"], "unsupported")
        self.commands.clear()
        power.probe(self.config)
        self.assertFalse(self.commands)
        with patch.object(power, "target", side_effect=FileNotFoundError):
            report = power.probe(self.config)
        self.assertFalse(report["connected"])
        self.assertEqual(report["last_error"], "device_missing")

    def test_exit_two_alone_is_not_standby(self):
        self.assertEqual(
            power.parse_probe(subprocess.CompletedProcess([], 2, "{}", "")), "failed"
        )
        self.assertEqual(
            power.parse_probe(subprocess.CompletedProcess([], 3, "{}", "")), "failed"
        )

    def test_success_without_power_evidence_is_a_cached_limitation(self):
        self.replies["probe"] = subprocess.CompletedProcess([], 0, "{}", "")
        self.assertEqual(power.probe(self.config)["probe_result"], "unsupported")
        self.commands.clear()
        power.probe(self.config)
        self.assertFalse(self.commands)

    def test_disk_falling_asleep_between_probe_and_smart_preserves_history(self):
        self.state = "active"
        self.config["enabled"] = True
        atomic_json(self.root / "last-health.json", {"preserve": True})
        with patch.object(
            control, "backup_lock", return_value=nullcontext()
        ), patch.object(
            health,
            "read_health",
            return_value={"status": "standby", "power_state": "standby"},
        ) as read:
            result = control.independent_health(self.config, allow_wake=False)
        self.assertEqual(result["status"], "standby")
        self.assertTrue(read.call_args.args[0]["_smart_no_wake"])
        self.assertEqual(
            json.loads((self.root / "last-health.json").read_text()), {"preserve": True}
        )

    def test_explicit_standby_is_available_when_automatic_standby_is_disabled(self):
        self.config["power_management"]["standby_after_backup"] = False
        self.config["power_management"]["unmount_after_use"] = False
        self.is_mounted = True
        result = power.manual_operation(self.config, "standby")
        self.assertEqual(result["standby_result"], "verified")
        self.assertFalse(self.is_mounted)

    def test_full_smart_query_itself_uses_non_waking_guard(self):
        config = dict(self.config, _smart_no_wake=True)

        def resolved(path, **kwargs):
            return self.disk.partition if "by-uuid" in str(path) else path

        reply = subprocess.CompletedProcess(
            [], 3, json.dumps({"power_mode": {"name": "STANDBY"}}), ""
        )
        with patch.object(
            health,
            "resolve_device",
            return_value=(self.disk.partition, self.disk.physical),
        ), patch.object(health.shutil, "which", return_value="smartctl"), patch.object(
            Path, "resolve", resolved
        ), patch.object(
            Path, "stat", return_value=Mock(st_rdev=120)
        ), patch.object(
            health, "cmd", return_value=reply
        ) as command:
            report = health.read_health(config)
        self.assertEqual(report, {"status": "standby", "power_state": "standby"})
        command.assert_called_once_with(
            "smartctl",
            "-x",
            "-j",
            "-n",
            "standby,3,5",
            "-d",
            "sat",
            str(self.disk.physical),
            timeout=30,
        )

    def test_idle_and_active_are_distinct(self):
        for name, expected in [("IDLE", "idle"), ("ACTIVE or IDLE", "active")]:
            result = subprocess.CompletedProcess(
                [], 0, json.dumps({"power_mode": {"name": name}}), ""
            )
            self.assertEqual(power.parse_probe(result), expected)

    def test_standby_probe_always_has_no_wake_and_explicit_type(self):
        power.probe(self.config)
        args, options = self.commands[-1]
        self.assertEqual(
            args,
            (
                "smartctl",
                "-j=o",
                "-n",
                "standby,3,5",
                "-d",
                "sat",
                "/dev/disk/by-id/test-usb",
            ),
        )
        self.assertEqual(options["timeout"], 30)

    def test_no_device_autodetection_when_type_missing(self):
        self.config["smart_device_type"] = ""
        report = power.probe(self.config)
        self.assertEqual(report["last_error"], "device_type_required")
        self.assertFalse(self.commands)

    def test_alternative_methods_are_explicit_and_never_deep_sleep(self):
        for method, expected in [
            ("hdparm", ("hdparm", "-y", self.disk.device)),
            ("sg_start", ("sg_start", "--stop", self.disk.device)),
        ]:
            self.config["power_management"]["method"] = method
            self.commands.clear()
            power.standby(self.config)
            self.assertEqual(self.commands[0][0], expected)
            self.assertNotIn("-Y", self.commands[0][0])

    def test_daily_sleep_does_not_advance_or_erase_smart_history(self):
        self.config["enabled"] = True
        atomic_json(self.root / "last-health.json", {"sentinel": "preserve"})
        atomic_json(self.root / "smart-baseline.json", {"sentinel": "preserve"})
        power.save(self.config, last_smart_at=1234, last_temperature_c=41)
        with patch.object(
            control, "backup_lock", return_value=nullcontext()
        ), patch.object(health, "read_health") as read:
            report = control.independent_health(self.config, allow_wake=False)
        self.assertEqual(report["status"], "standby")
        read.assert_not_called()
        self.assertNotIn("dd", self.names())
        self.assertEqual(
            json.loads((self.root / "last-health.json").read_text()),
            {"sentinel": "preserve"},
        )
        self.assertEqual(power.public_status(self.config)["last_temperature_c"], 41)
        self.assertEqual(power.public_status(self.config)["last_smart_at"], 1234)

    def test_active_disk_can_receive_full_smart_measurement(self):
        self.state = "active"
        self.config["enabled"] = True
        with patch.object(
            control, "backup_lock", return_value=nullcontext()
        ), patch.object(
            health, "read_health", return_value=health.parse_smart(fixture(), 0)
        ) as read:
            report = control.independent_health(self.config, allow_wake=False)
        self.assertFalse(report["fatal"])
        read.assert_called_once()
        self.assertIsNotNone(power.public_status(self.config)["last_smart_at"])

    def test_explicit_diagnostics_can_wake(self):
        self.config["enabled"] = True
        with patch.object(
            control, "backup_lock", return_value=nullcontext()
        ), patch.object(
            health, "read_health", return_value=health.parse_smart(fixture(), 0)
        ):
            control.independent_health(self.config, allow_wake=True)
        self.assertIn("dd", self.names())

    def test_status_snapshot_never_queries_or_wakes(self):
        power.save(
            self.config,
            power_state="standby",
            last_temperature_c=41,
            last_smart_at=1234,
        )
        self.commands.clear()
        with patch.object(
            power, "target", side_effect=AssertionError("Status touched hardware")
        ):
            snapshot = control.validate_public_status(control.snapshot(self.config, {}))
        self.assertEqual(snapshot["power_management"]["last_temperature_c"], 41)
        self.assertEqual(snapshot["power_management"]["power_state"], "standby")
        self.assertFalse(self.commands)

    def test_compatibility_test_requires_unmounted_disk(self):
        self.is_mounted = True
        with self.assertRaises(BackupError):
            power.manual_operation(self.config, "test")
        self.assertFalse(self.commands)

    def test_explicit_compatibility_test_exercises_complete_lifecycle(self):
        with patch.object(
            health, "read_health", return_value=health.parse_smart(fixture(), 0)
        ):
            report = power.manual_operation(self.config, "test")
        self.assertEqual(report["standby_result"], "verified")
        self.assertFalse(self.is_mounted)
        self.assertFalse(list(self.mount.iterdir()))

    def worker_fixture(self, *, operation="backup", monthly=None):
        events = []
        reading = health.parse_smart(fixture(temp=41), 0)
        monitor = Mock(
            fatal="",
            paused=False,
            first=reading,
            latest=reading,
            peak=41,
            samples=1,
            pause_count=0,
            pause_seconds=0,
        )
        monitor.report.return_value = {
            "final": reading,
            "initial": reading,
            "max_temperature_c": 41,
            "samples": 1,
        }
        monitor.start.side_effect = lambda: events.append("initial SMART")
        monitor.close.side_effect = lambda **kwargs: events.append("final SMART")
        metadata = self.root / "usb-metadata"
        metadata.mkdir()
        mirror = Mock(
            stats={},
            deleted=[],
            evicted=[],
            skipped=[],
            blocked_movies=[],
            meta=metadata,
            root=self.mount,
        )
        mirror.sync.side_effect = lambda: events.append("copy")
        mirror.verify.side_effect = lambda full: events.append(
            "checksum verification" if full else "metadata verification"
        )
        runtime = Mock(bytes=0)
        original = control.atomic_json

        def write(path, report):
            if Path(path).parent == metadata:
                events.append("USB report")
            return original(path, report)

        with ExitStack() as stack:
            for name, value in (
                ("media_backup_common.configure_logging", Mock()),
                (
                    "media_backup_control.health.HealthMonitor",
                    Mock(return_value=monitor),
                ),
                ("media_backup_control.engine.Mirror", Mock(return_value=mirror)),
                ("media_backup_control.Progress", Mock(return_value=runtime)),
                ("media_backup_control.signal.signal", Mock()),
                ("media_backup_control.notify", Mock(return_value=True)),
                ("media_backup_control.atomic_json", write),
            ):
                stack.enter_context(patch(name, value))
            result = control.run_worker(
                self.config,
                "worker-session",
                "weekly",
                parent=os.getppid(),
                operation=operation,
                monthly_verification=monthly,
            )
        return result, events, mirror

    def test_monthly_verification_and_reports_finish_before_power_down(self):
        result, events, mirror = self.worker_fixture(
            monthly={"slot": "2026-11", "status": "pending", "full_checksums": False}
        )
        self.assertEqual(result, 0)
        self.assertEqual(
            events,
            [
                "initial SMART",
                "copy",
                "metadata verification",
                "final SMART",
                "USB report",
            ],
        )
        mirror.verify.assert_called_once_with(False)
        report = json.loads((self.root / "last-run.json").read_text())
        self.assertEqual(report["monthly_verification"]["status"], "complete")
        self.assertTrue(report["usb_report_saved"])
        self.assertNotIn("standby,now", self.names())  # Parent reaps the worker first.

    def test_scheduled_snapshot_verification_uses_saved_inventory_without_copy_or_live_comparison(self):
        atomic_json(self.root / "last-run.json", {"sentinel": "Thursday backup"})
        plan = {"slot": "2026-11", "status": "pending", "full_checksums": False,
                "source_backup_slot": "2026-11-05", "due_date": "2026-11-09", "manifest_id": "a" * 32}
        with patch("media_backup_verification.verify_manifest") as verify:
            result, events, mirror = self.worker_fixture(operation="verify", monthly=plan)
        self.assertEqual(result, 0)
        mirror.sync.assert_not_called()
        mirror.verify.assert_not_called()
        verify.assert_called_once()
        self.assertEqual(events, ["initial SMART", "final SMART", "USB report"])
        report = json.loads((self.root / "last-verify.json").read_text())
        self.assertEqual(report["monthly_verification"]["status"], "complete")
        self.assertEqual(json.loads((self.root / "last-run.json").read_text()), {"sentinel": "Thursday backup"})
        self.assertNotIn("standby,now", self.names())

    def test_manual_verification_preserves_backup_report(self):
        atomic_json(self.root / "last-run.json", {"sentinel": "previous backup"})
        result, events, mirror = self.worker_fixture(operation="verify")
        self.assertEqual(result, 0)
        mirror.sync.assert_not_called()
        mirror.verify.assert_called_once_with(False)
        self.assertEqual(
            json.loads((self.root / "last-run.json").read_text()),
            {"sentinel": "previous backup"},
        )
        self.assertTrue((self.root / "last-verify.json").exists())


class PowerScopeTests(unittest.TestCase):
    def test_production_and_parity_devices_are_excluded(self):
        config = {"backup_uuid": "backup", "required_mounts": {}}
        disk = power.Target(
            Path("/dev/fixture1"),
            Path("/dev/fixture"),
            "/dev/disk/by-id/fixture",
            123,
            120,
        )
        with patch(
            "torrent_guard_array.protected_array_paths",
            return_value=[{"path": "/parity"}],
        ), patch.object(power, "backing_disks", return_value={120}), patch.object(
            power, "unchanged"
        ), patch.object(
            power.engine, "mount_info", return_value={"target": "/parity"}
        ), patch.object(
            Path, "stat", return_value=Mock(st_dev=120)
        ):
            with self.assertRaisesRegex(BackupError, "overlaps production"):
                power.assert_safe_target(config, disk)

    def test_child_commands_retain_the_backup_lock(self):
        with tempfile.TemporaryDirectory() as temporary:
            lock_path = Path(temporary) / "lock"
            program = 'import fcntl,sys; f=open(sys.argv[1],"a");\ntry: fcntl.flock(f, fcntl.LOCK_EX|fcntl.LOCK_NB)\nexcept BlockingIOError: sys.exit(0)\nelse: sys.exit(9)'
            with patch.object(control, "LOCK", lock_path), control.backup_lock():
                result = common.cmd(sys.executable, "-c", program, str(lock_path))
            self.assertEqual(result.returncode, 0)
            self.assertFalse(common.ACTIVE_LOCK_FDS)

    def test_configuration_rejects_command_injection_and_invalid_timer(self):
        for settings in (
            {"method": "hdparm -Y"},
            {"standby_timeout_minutes": 29},
            {"spinup_seconds": True},
        ):
            with self.subTest(settings=settings), self.assertRaises(BackupError):
                power.configuration(settings)
        self.assertEqual(power.timer_value(30), 241)


class PowerInstallerTests(unittest.TestCase):
    def test_missing_tools_install_only_required_packages(self):
        from scripts.host_setup import install_power_dependencies

        installer = Mock()
        with patch(
            "scripts.host_setup.shutil.which",
            side_effect=lambda name: (
                None if name in ("smartctl", "fuser") else "/fixture/" + name
            ),
        ):
            install_power_dependencies(installer, {})
        installer.run.assert_called_once_with(
            [
                "apt-get",
                "install",
                "--yes",
                "--no-install-recommends",
                "psmisc",
                "smartmontools",
            ],
            timeout=600,
        )

    def test_only_selected_alternative_is_installed(self):
        from scripts.host_setup import install_power_dependencies

        installer = Mock()
        with patch(
            "scripts.host_setup.shutil.which",
            side_effect=lambda name: None if name == "sg_start" else "/fixture/" + name,
        ):
            install_power_dependencies(
                installer,
                {"media_backup": {"power_management": {"method": "sg_start"}}},
            )
        installer.run.assert_called_once_with(
            ["apt-get", "install", "--yes", "--no-install-recommends", "sg3-utils"],
            timeout=600,
        )

    def test_existing_tools_are_not_reinstalled_or_probed(self):
        from scripts.host_setup import install_power_dependencies

        installer = Mock()
        with patch("scripts.host_setup.shutil.which", return_value="/fixture/tool"):
            install_power_dependencies(installer, {})
        installer.run.assert_not_called()

    def test_invalid_policy_never_changes_packages(self):
        from scripts.host_setup import install_power_dependencies
        from scripts.maintenance_install import InstallError

        installer = Mock()
        with self.assertRaises(InstallError):
            install_power_dependencies(
                installer,
                {"media_backup": {"power_management": {"method": "hdparm -Y"}}},
            )
        installer.run.assert_not_called()
