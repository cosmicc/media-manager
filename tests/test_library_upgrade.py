"""OMV installer handoff with disposable worker processes and real kernel locks."""

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import library_upgrade as upgrade
from scripts.maintenance_install import HELPER, InstallError, Paths
from scripts.maintenance_uninstall import Uninstaller


class LibraryUpgradeTests(unittest.TestCase):
    """Keep process targets and all installed state inside the fixture."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        paths = Paths(Path(temp.name))
        self.checks = Uninstaller(paths)
        self.state = paths.path(str(upgrade.STATE))
        self.state.mkdir(mode=0o700, parents=True)
        self.control = self.state / "control.json"
        self.control.write_text('{"enabled":false,"reviewed":false}')
        self.progress = self.state / "progress.json"
        self.progress.write_text('{"stage":"Checking playback","checked":200}')
        self.journal = paths.path("/var/lib/torrent-guard-maintenance/state.json")
        self.journal.parent.mkdir()
        self.journal.write_text('{"schema":1,"active":false,"role":"omv"}')
        self.helper = paths.path(HELPER)
        self.helper.parent.mkdir(parents=True)
        self.helper.write_bytes(b"fixture helper")
        self.scanner = self.helper.with_name("library_service.py")
        self.scanner.write_bytes(b"fixture legacy worker")
        for name, value in (
            ("LEGACY_ENTRY", hashlib.sha256(self.helper.read_bytes()).hexdigest()),
            ("LEGACY_SCANNERS", {hashlib.sha256(self.scanner.read_bytes()).hexdigest()}),
        ):
            item = patch.object(upgrade, name, value)
            item.start()
            self.addCleanup(item.stop)

    @contextmanager
    def worker(self):
        """Only this disposable child can be selected for the real pidfd test."""
        code = """
import fcntl, os, sys
fd = os.open(sys.argv[1], os.O_RDONLY | os.O_DIRECTORY)
fcntl.flock(fd, fcntl.LOCK_EX)
print("ready", flush=True)
sys.stdin.read()
"""
        child = subprocess.Popen([sys.executable, "-c", code, str(self.state)],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(child.stdout.readline().strip(), "ready")
            with (patch.object(upgrade, "library_tick", side_effect=lambda pid: pid == str(child.pid)),
                  patch.object(upgrade, "_installed_python",
                               side_effect=lambda path: path == Path("/proc") / str(child.pid))):
                yield child
        finally:
            child.communicate("", timeout=5)

    @unittest.skipUnless(hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal"), "needs Linux pidfd")
    def test_verified_old_preview_only_stops_bound_worker_and_retains_checkpoint(self):
        original = self.control.read_bytes(), self.journal.read_bytes()
        with self.worker() as child:
            with upgrade.pause_library(self.checks, [str(child.pid)]) as resume:
                self.assertTrue(resume)
                self.assertEqual(child.wait(timeout=5), -signal.SIGTERM)
                self.assertEqual(json.loads(self.progress.read_bytes())["checked"], 200)
                other = os.open(self.state, os.O_DIRECTORY)
                try:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(other)
        with upgrade.pause_library(self.checks, []) as resume:
            self.assertTrue(resume)  # Updated installer re-exec.
        self.assertEqual(original, (self.control.read_bytes(), self.journal.read_bytes()))

    def test_no_signal_on_unverified_or_enabled_work(self):
        with self.worker() as child:
            for path, replacement in (
                (self.control, '{"enabled":true,"reviewed":true}'),
                (self.control, '{"enabled":0,"reviewed":false}'),
                (self.progress, '{"stage":"Publishing catalog"}'),
                (self.journal, '{"schema":1,"role":"omv","active":true}'),
                (self.helper, 'changed'),
            ):
                previous = path.read_bytes()
                path.write_text(replacement)
                with self.subTest(path=path), self.assertRaises(InstallError):
                    with upgrade.pause_library(self.checks, [str(child.pid)]):
                        self.fail("unexpected legacy interruption")
                self.assertIsNone(child.poll())
                path.write_bytes(previous)
            for candidates in ([], [str(child.pid)] * 2):
                with self.assertRaises(InstallError), upgrade.pause_library(self.checks, candidates):
                    self.fail("ambiguous worker")
            with patch.object(upgrade, "_owns_worker_lock", return_value=False):
                with self.assertRaises(InstallError), upgrade.pause_library(self.checks, [str(child.pid)]):
                    self.fail("wrong lock owner")
            self.assertIsNone(child.poll())

    def test_no_signal_on_unknown_or_cooperative_build_and_bounded_wait(self):
        self.scanner.write_text("new version")
        with self.worker() as child, patch.object(upgrade, "DRAIN_SECONDS", 0):
            with self.assertRaisesRegex(InstallError, "did not drain"):
                with upgrade.pause_library(self.checks, [str(child.pid)]):
                    self.fail("busy worker")
            self.assertIsNone(child.poll())
        with upgrade.pause_library(self.checks, []) as resume:
            self.assertFalse(resume)

    def test_exact_installed_command_only(self):
        raw = b"python3\0/usr/local/sbin/media-maintenance\0library-tick\0"
        for args in (raw, raw + b"extra\0", raw.replace(b"library-tick", b"tick"),
                     raw.replace(b"/usr/local/sbin", b"/tmp")):
            with patch.object(Path, "read_bytes", return_value=args):
                self.assertEqual(upgrade.library_tick("2345"), args == raw)

    def test_resume_uses_only_the_installed_tick_and_reports_launch_failure(self):
        with patch.object(subprocess, "run") as run:
            upgrade.resume_library()
            self.assertEqual(run.call_args.args[0][-2:], [HELPER, "library-tick"])
            self.assertTrue(run.call_args.kwargs["check"])
            run.side_effect = subprocess.TimeoutExpired("systemd-run", 20)
            with self.assertRaisesRegex(InstallError, "five-minute"):
                upgrade.resume_library()
