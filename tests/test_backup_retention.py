"""Test real cross-process cleanup locks with disposable OMV paths."""

import fcntl
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import maintenance
import media_backup_control
import media_backup_retention as retention
import snapraid_guarded as guarded
from media_read_admission import AdmissionError


class RetentionTests(unittest.TestCase):
    """Run the producer against real local locks without remote services."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.directory = self.root / "public"
        self.guard = self.directory / "guard"
        self.pin = self.root / "pin"
        self.native = self.root / "native"
        self.array = self.root / "media-array.lock"
        self.state = dict(active=False, role="omv", finished_at=time.time() - 120)
        self.native.touch()
        self.array.touch()
        for name, value in {
            "DIRECTORY": self.directory, "JOURNAL": self.root, "ENROLLMENT": self.pin,
            "OWNER_UID": os.geteuid(), "DRAIN_SECONDS": 0,
        }.items():
            self.replace(retention, name, value)
        self.replace(guarded, "LOCK", self.native)
        self.replace(guarded, "ARRAY_DIRECTORY", self.root)
        self.replace(guarded, "private_file", lambda path, **kwargs: path.read_bytes())
        self.replace(guarded, "load_settings", lambda: {})
        self.replace(guarded, "managed_installation", lambda: True)
        self.replace(guarded.Workflow, "require_no_integrity_hold", lambda workflow: [])
        self.replace(media_backup_control, "assert_no_snapraid", lambda: None)
        (self.root / "state.json").write_text("{}")

    def replace(self, obj, key, value):
        """Restore every mocked host observation even after an assertion fails."""
        change = patch.object(obj, key, value)
        change.start()
        self.addCleanup(change.stop)

    def enroll(self):
        """Pin a root-equivalent fixture inode."""
        self.directory.mkdir()
        self.guard.write_bytes(b"held\n")
        self.guard.chmod(0o644)
        info = self.guard.stat()
        self.pin.write_text(f"{info.st_dev}:{info.st_ino}\n")

    def refresh(self):
        retention.refresh_idle(self.root, self.state, 60)

    def test_disabled_and_broken_enrollment(self):
        retention.deny_cleanup()
        self.refresh()
        self.assertFalse(self.directory.exists())
        self.enroll()
        self.pin.unlink()
        with self.assertRaises(AdmissionError):
            retention.deny_cleanup()
        self.pin.write_text("0:1\n")
        with self.assertRaises(AdmissionError):
            self.refresh()

    def test_idle_hold_failed_session_and_grace(self):
        self.enroll()
        self.refresh()
        self.assertRegex(self.guard.read_bytes(), rb"^idle [0-9]{10}\n\Z")
        inode = self.guard.stat().st_ino
        for state in ({"active": True}, {"finished_at": time.time()}, {"finished_at": None}):
            with self.subTest(state=state):
                retention.refresh_idle(self.root, self.state | state, 60)
                self.assertEqual(self.guard.read_bytes(), b"held\n")
        self.refresh()
        self.assertEqual(self.guard.stat().st_ino, inode)

    def test_integrity_or_process_failure_revokes_idle(self):
        self.enroll()
        for name in ("snapraid_guarded.Workflow.require_no_integrity_hold",
                     "media_backup_control.assert_no_snapraid"):
            self.refresh()
            with patch(name, side_effect=RuntimeError("unsafe")), self.assertRaises(RuntimeError):
                self.refresh()
            self.assertEqual(self.guard.read_bytes(), b"held\n")

    def test_unsafe_guard_never_written(self):
        self.enroll()
        self.guard.chmod(0o666)
        with self.assertRaises(AdmissionError):
            self.refresh()
        self.guard.chmod(0o644)
        original = self.directory / "original"
        self.guard.rename(original)
        self.guard.symlink_to(original)
        with self.assertRaises(OSError):
            retention.deny_cleanup()
        self.assertEqual(original.read_bytes(), b"held\n")

    def test_guard_blocks_both_reader_protocols_and_survives_exception(self):
        self.enroll()
        self.refresh()
        with self.assertRaisesRegex(RuntimeError, "interrupted"), retention.retention_hold():
            for operation in ("flock", "lockf"):
                result = subprocess.run([sys.executable, "-c", f"""
import fcntl, sys
with open(sys.argv[1], 'rb') as stream:
    try:
        fcntl.{operation}(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit(0)
    sys.exit(1)
""", str(self.guard)], check=False)
                self.assertEqual(result.returncode, 0)
            raise RuntimeError("interrupted")
        self.assertEqual(self.guard.read_bytes(), b"held\n")

    def test_readers_block_session_before_any_remote_work(self):
        self.enroll()
        self.refresh()
        for operation in ("flock", "lockf"):
            with subprocess.Popen([sys.executable, "-c", f"""
import fcntl, sys
with open(sys.argv[1], 'rb') as stream:
    fcntl.{operation}(stream, fcntl.LOCK_SH)
    print('ready', flush=True)
    sys.stdin.read()
""", str(self.guard)], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as reader:
                try:
                    self.assertEqual(reader.stdout.readline(), b"ready\n")
                    with self.assertRaises(AdmissionError):
                        maintenance.RemoteCoordinator.prepare(None, None)
                finally:
                    reader.communicate()
        retention.deny_cleanup()
        self.assertEqual(self.guard.read_bytes(), b"held\n")

    def test_short_write_blocks_work(self):
        self.enroll()
        self.refresh()
        with patch("os.pwrite", return_value=0), self.assertRaises(AdmissionError):
            with retention.retention_hold():
                self.fail("must not run when invalidation failed")
        self.assertEqual(self.guard.read_bytes(), b"")

    def test_alternate_journal_cannot_publish(self):
        self.enroll()
        retention.refresh_idle(self.root / "alternate", self.state, 60)
        self.assertEqual(self.guard.read_bytes(), b"held\n")

    def test_native_and_array_contention_prevent_refresh(self):
        self.enroll()
        for path in (self.native, self.array):
            with path.open() as stream:
                fcntl.flock(stream, fcntl.LOCK_EX)
                with self.assertRaises(BlockingIOError):
                    self.refresh()
            self.assertEqual(self.guard.read_bytes(), b"held\n")
