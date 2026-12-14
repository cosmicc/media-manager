"""Installed OMV entry point, explicit preview approval and maintenance contention."""

from contextlib import nullcontext
from datetime import datetime
import fcntl
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import library_service as service
import scripts.library_install as setup
from scripts.host_setup import UpgradeInstaller
from scripts.maintenance_install import HELPER, LIBRARY_MODULES, InstallError
from test_maintenance_install import InstallerFixture


class InstalledTests(InstallerFixture):
    def test_upgrade_staggers_only_the_exact_owned_schedule(self):
        installer = UpgradeInstaller(self.paths, self.ask, self.output)
        path = self.paths.path(service.CRON)
        path.parent.mkdir(parents=True, exist_ok=True)
        old = ("# media-manager library checks Eastern time and maintenance locks\n"
               "*/5 * * * * root /usr/local/sbin/media-maintenance library-tick\n")
        path.write_text(old)
        path.chmod(0o644)
        installer.schedule(service.CRON, service.SCHEDULE, previous=service.LEGACY_SCHEDULE)
        self.assertEqual(path.read_text(), service.SCHEDULE)
        self.assertIn("*/5 * * * * root /usr/bin/sleep 30 && exec /usr/local/sbin/media-maintenance library-tick",
                      path.read_text())
        before = path.stat().st_mtime_ns
        installer.schedule(service.CRON, service.SCHEDULE, previous=service.LEGACY_SCHEDULE)
        self.assertEqual(path.stat().st_mtime_ns, before)
        custom = old.replace("*/5", "*/10")
        path.write_text(custom)
        with self.assertRaises(InstallError):
            installer.schedule(service.CRON, service.SCHEDULE, previous=service.LEGACY_SCHEDULE)
        self.assertEqual(path.read_text(), custom)

    def test_actual_extensionless_entry_outside_checkout_without_driver(self):
        installer = UpgradeInstaller(self.paths, self.ask, self.output)
        installer.helper()
        entry = self.paths.path(HELPER)
        for name in LIBRARY_MODULES:
            self.assertTrue((entry.parent / (name + ".py")).is_file())
        (self.root / "control.json").write_text('{"reviewed":false,"enabled":false}')
        program = """
import json, os, runpy, sys
from pathlib import Path
from unittest.mock import patch
entry, folder=map(Path,sys.argv[1:])
sys.path.insert(0,str(entry.parent))
# Only substitute fixture paths and uid checks. The installed entry point must
# resolve the real sidecars through its own maintenance alias.
import builtins
original=builtins.__import__
def hook(name,*args,**kwargs):
    module=original(name,*args,**kwargs)
    if name=="library_service":
        module.STATE=folder
    if name=="psycopg":
        raise AssertionError("Status must not require a database")
    return module
real_lstat=Path.lstat
def owned(path):
    details=list(real_lstat(path))
    details[4]=0
    return os.stat_result(details)
sys.argv=[str(entry),"library-status"]
with patch.object(os,"geteuid",return_value=0),patch.object(Path,"lstat",owned),patch.object(builtins,"__import__",hook):
    runpy.run_path(str(entry),run_name="__main__")
"""
        output = subprocess.check_output(
            [sys.executable, "-I", "-B", "-c", program, str(entry), str(self.root)],
            cwd=self.root,
        )
        result = json.loads(output)
        self.assertFalse(result["reviewed"])
        self.assertFalse(result["enabled"])
        self.assertEqual(result["status"], "waiting")
        self.assertTrue(result["reason"])


class Enrollment(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.cfg = self.path / "config.json"
        self.control = self.path / "control.json"
        self.installer = Mock()
        self.installer.existing = lambda path: path.exists()
        self.installer.json_file = lambda path, data: path.write_text(json.dumps(data))
        for m in (
            patch.multiple(
                setup, STATE=self.path, CONTROL=self.control, CONFIG=self.cfg
            ),
            patch.object(
                setup, "private_file", side_effect=lambda path, **kw: path.read_bytes()
            ),
            patch.object(setup, "sources", return_value={}),
            patch.object(setup, "verify_sources"),
            patch.object(setup, "Arr"),
            patch.object(setup, "application", return_value={}),
            patch.object(setup, "database_settings", return_value={"user": "fixture"}),
            patch.object(setup, "dependencies"),
            patch.object(setup, "catalog", return_value=nullcontext()),
            patch.object(setup, "secret", return_value="ephemeral"),
        ):
            m.start()
            self.addCleanup(m.stop)

    def test_provision_once_keep_secret_out_of_state_and_require_approval(self):
        with patch.object(setup, "provision") as provision:
            self.installer.question.side_effect = ["y", "nobody", "admin"]
            setup.setup(self.installer)
            provision.assert_called_once_with(
                {"user": "fixture"}, ("admin", "ephemeral")
            )
            self.assertNotIn("ephemeral", self.cfg.read_text())
            setup.setup(self.installer)
            self.assertEqual(provision.call_count, 1)
            self.assertFalse(json.loads(self.control.read_text())["enabled"])
            with self.assertRaises(ValueError):
                setup.setup(self.installer, True)
            self.control.write_text(
                json.dumps(
                    dict(enabled=False, reviewed=True, summary=dict(mode="preview"))
                )
            )
            (self.path / "preview.json").write_text("{}")
            self.installer.question.side_effect = ["no", "ENABLE"]
            with self.assertRaises(ValueError):
                setup.setup(self.installer, True)
            self.assertFalse(json.loads(self.control.read_text())["enabled"])
            setup.setup(self.installer, True)
            self.assertTrue(json.loads(self.control.read_text())["enabled"])
            self.installer.schedule.assert_called_with(
                service.CRON, service.SCHEDULE, previous=service.LEGACY_SCHEDULE
            )

    def test_existing_preview_is_not_repeated_and_never_runs_repairs(self):
        self.control.write_text(json.dumps(dict(enabled=False, reviewed=True)))
        self.cfg.write_text("{}")
        with patch.multiple(
            service, CONTROL=self.control, CONFIG=self.cfg
        ), patch.object(service, "private_directory"), patch.object(
            service, "private_file", side_effect=lambda path, **kw: path.read_bytes()
        ), patch.object(
            service, "admitted"
        ) as admit:
            service.run_tick()
            admit.assert_not_called()


class AdmissionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.lock = self.path / "lock"
        self.lock.touch()
        self.state = {
            "schema": 1,
            "role": "omv",
            "active": False,
            "finished_at": time.time() - 120,
            "jobs": {"sync": "complete"},
            "containers": {},
            "date": "2026-12-13",
            "detail": "done",
        }
        (self.path / "state.json").write_text(json.dumps(self.state))
        control = self.path / "control.json"
        control.write_text('{"enabled":false,"reviewed":false}')
        config = self.path / "config.json"
        config.write_text('{"database":{}}')
        remote = self.path / "remote.json"
        remote.write_text("{}")
        for m in (
            patch.multiple(service, STATE=self.path, CONTROL=control, CONFIG=config, REMOTE_CONFIG=remote),
            patch.object(service, "private_directory"),
            patch.object(service, "root_config", side_effect=lambda p: json.loads(p.read_bytes())),
            patch.object(service, "JOURNAL", self.path),
            patch.object(service, "managed_installation", return_value=True),
            patch.object(service, "clock", return_value=datetime(2026, 12, 13, 8)),
            patch.object(service, "private_file", side_effect=lambda p, **kw: p.read_bytes()),
            patch.object(service, "catalog"),
            patch.object(service, "notify"),
            patch.object(service, "Workflow"),
            patch.object(service, "backup_lock"),
            patch.object(service, "remote", return_value={"active": False}),
        ):
            m.start()
            self.addCleanup(m.stop)

    def test_failed_overrunning_or_unverified_sessions_block_before_access(self):
        for state in (
            dict(active=True, jobs={"sync": "failed"}),
            dict(active=True),
            dict(finished_at=time.time() - 1),
            dict(finished_at=0),
        ):
            (self.path / "state.json").write_text(json.dumps(dict(self.state, **state)))
            with self.assertRaises(service.Pause), service.admitted({}):
                self.fail("unexpected grant")
        service.backup_lock.assert_not_called()
        service.remote.assert_not_called()

    def test_real_coordinator_lock_contended_and_held_until_exit(self):
        with self.lock.open("r+") as other:
            fcntl.flock(other, fcntl.LOCK_EX)
            with patch.object(service, "JOURNAL_WAIT_SECONDS", 0), self.assertRaises(service.Pause), service.admitted({}):
                self.fail("unexpected grant")
            service.Workflow.assert_not_called()
            fcntl.flock(other, fcntl.LOCK_UN)
            with service.admitted({}) as (workflow, guards):
                self.assertGreaterEqual(len(guards), 2)
                workflow.writer_lock.assert_called_once()
                workflow.require_no_integrity_hold.assert_called_once()
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_unconfirmed_remote_or_integrity_hold_blocks(self):
        service.remote.return_value = {"active": True}
        with self.assertRaisesRegex(service.Pause, "Media host"), service.admitted({}):
            self.fail("unexpected grant")
        service.remote.return_value = {}
        with self.assertRaises(ValueError), service.admitted({}):
            self.fail("unexpected grant")
        service.remote.reset_mock()
        service.Workflow.return_value.__enter__.return_value.require_no_integrity_hold.side_effect = (
            RuntimeError
        )
        with self.assertRaises(RuntimeError), service.admitted({}):
            self.fail("unexpected grant")
        service.remote.assert_not_called()

    def test_short_coordinator_poll_releases_then_preview_runs_once(self):
        with self.lock.open("r+") as other:
            fcntl.flock(other, fcntl.LOCK_EX)

            def release(seconds):
                self.assertEqual(seconds, 1)
                self.assertIn("journal", service.status_report()["reason"])
                service.catalog.assert_not_called()
                fcntl.flock(other, fcntl.LOCK_UN)

            with (patch.object(service.time, "sleep", side_effect=release),
                  patch.object(service, "Worker") as worker,
                  patch.object(service, "report"), patch.object(service, "publish", return_value=True)):
                worker.return_value.receipts = []
                worker.return_value.scan.return_value = {"mode": "preview"}
                self.assertEqual(service.tick(), 0)
                self.assertEqual(service.tick(), 0)
                worker.return_value.scan.assert_called_once_with(True)
                worker.return_value.repairs.assert_not_called()
        report = service.status_report()
        self.assertEqual(report["status"], "idle")
        self.assertTrue(report["reviewed"])
        self.assertFalse(report["enabled"])
        self.assertNotIn("last_progress", report)
        self.assertNotIn("last_error", report)

    def test_timeout_saves_wait_without_access_or_failure_alert(self):
        now = [10.0]

        def advance(seconds):
            now[0] += seconds

        with (self.lock.open("r+") as other,
              patch.object(service.time, "monotonic", side_effect=lambda: now[0]),
              patch.object(service.time, "sleep", side_effect=advance)):
            fcntl.flock(other, fcntl.LOCK_EX)
            self.assertEqual(service.tick(), 0)
        self.assertEqual(now[0], 25)
        report = service.status_report()
        self.assertEqual(report["status"], "waiting")
        self.assertIn("15 seconds", report["reason"])
        self.assertNotIn("last_error", report)
        self.assertEqual((self.path / "progress.json").stat().st_mode & 0o777, 0o600)
        service.catalog.assert_not_called()
        service.Workflow.assert_not_called()
        service.notify.assert_not_called()

    def test_new_maintenance_session_wins_during_wait(self):
        with self.lock.open("r+") as other:
            fcntl.flock(other, fcntl.LOCK_EX)

            def activate(seconds):
                (self.path / "state.json").write_text(json.dumps(dict(self.state, active=True)))
                fcntl.flock(other, fcntl.LOCK_UN)

            with patch.object(service.time, "sleep", side_effect=activate):
                self.assertEqual(service.tick(), 0)
        self.assertIn("active", service.status_report()["reason"])
        service.backup_lock.assert_not_called()
        service.catalog.assert_not_called()

    def test_drain_window_stops_retry_and_stale_wait_expires(self):
        with self.lock.open("r+") as other:
            fcntl.flock(other, fcntl.LOCK_EX)
            service.clock.return_value = datetime(2026, 12, 14, 1, 39, 59)

            def drain(seconds):
                service.clock.return_value = datetime(2026, 12, 14, 1, 40)

            with patch.object(service.time, "sleep", side_effect=drain):
                self.assertEqual(service.tick(), 0)
        self.assertEqual(service.status_report()["reason"], service.WINDOW_REASON)
        service.clock.return_value = datetime(2026, 12, 14, 6)
        self.assertIn("next scheduled", service.status_report()["reason"])
        service.catalog.assert_not_called()
        service.notify.assert_not_called()

    def test_overlap_leaves_live_progress_alone_and_stale_progress_is_not_running(self):
        with service.worker_lock() as acquired:
            self.assertTrue(acquired)
            service.progress("Checking playback", checked=100)
            self.assertEqual(service.tick(), 0)
            self.assertEqual(service.status_report()["status"], "running")
            self.assertEqual(service.status_report()["last_progress"]["checked"], 100)
        self.assertEqual(service.status_report()["status"], "waiting")
        service.catalog.assert_not_called()

    def test_busy_usb_is_waiting_but_guard_error_stays_a_failure(self):
        busy = service.BackupError("lock busy")
        busy.__cause__ = BlockingIOError()
        service.backup_lock.side_effect = busy
        self.assertEqual(service.tick(), 0)
        self.assertIn("USB", service.status_report()["reason"])
        service.notify.assert_not_called()
        service.backup_lock.side_effect = None
        service.Workflow.return_value.__enter__.return_value.require_no_integrity_hold.side_effect = (
            service.GuardedError("private fixture details")
        )
        self.assertEqual(service.tick(), 1)
        report = service.status_report()
        self.assertEqual(report["status"], "error")
        self.assertNotIn("private fixture", json.dumps(report))
        service.notify.assert_called_once()
        service.catalog.assert_not_called()
