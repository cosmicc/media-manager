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
from scripts.maintenance_install import HELPER, LIBRARY_MODULES
from test_maintenance_install import InstallerFixture


class InstalledTests(InstallerFixture):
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
        self.assertEqual(json.loads(output), dict(reviewed=False, enabled=False))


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
            self.installer.schedule.assert_called_with(service.CRON, service.SCHEDULE)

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
        for m in (
            patch.object(service, "JOURNAL", self.path),
            patch.object(service, "managed_installation", return_value=True),
            patch.object(service, "clock", return_value=datetime(2026, 12, 13, 8)),
            patch.object(service, "private_file"),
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
            with self.assertRaises(BlockingIOError), service.admitted({}):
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
        with self.assertRaises(ValueError), service.admitted({}):
            self.fail("unexpected grant")
        service.remote.reset_mock()
        service.Workflow.return_value.__enter__.return_value.require_no_integrity_hold.side_effect = (
            RuntimeError
        )
        with self.assertRaises(RuntimeError), service.admitted({}):
            self.fail("unexpected grant")
        service.remote.assert_not_called()
