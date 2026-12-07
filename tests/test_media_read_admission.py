"""Exercise maintenance priority with real flock and Unix descriptor passing."""

from array import array
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import fcntl
import os
import socket
import subprocess
import sys
from threading import Event, Thread
import time

import unittest
from unittest.mock import patch

from media_read_admission import (
    AdmissionError, DENIED, GRANTED, REQUEST, RESUME, ReadAdmission,
    maintenance_priority, prepare_reader_locks,
)


class AdmissionTests(unittest.TestCase):
    """Use private, real locks for both original guards and the coordinator."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        array_locks = self.root / "array"
        array_locks.mkdir(mode=0o700)
        guarded = self.root / "guarded.lock"
        journal = self.root / "journal.lock"
        for path in (array_locks / "media-array.lock", guarded, journal):
            path.touch(mode=0o600)
        prepare_reader_locks(array_locks)
        self.admission = ReadAdmission(array_locks, guarded, journal, lambda: None, resume_grace_seconds=0)

    def test_resume_grace_starts_after_last_guard_and_survives_restart(self):
        """Persist the hold through a lingering guard, restart, and later maintenance."""
        admission = self.admission
        now = 100 * 10**9
        clock = patch("media_read_admission.time.monotonic_ns", side_effect=lambda: now)
        clock.start()
        self.addCleanup(clock.stop)
        with admission.hold():
            pass
        reader = replace(admission, resume_grace_seconds=60)
        with admission.guarded_lock.open("rb") as guard:
            with maintenance_priority(admission.array_directory):
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            now += 90 * 10**9
            with self.assertRaises(BlockingIOError), reader.hold():
                pass
        with self.assertRaisesRegex(AdmissionError, "resume grace"), reader.hold():
            pass
        now += 59 * 10**9
        prepare_reader_locks(admission.array_directory)
        restarted = replace(reader)
        with self.assertRaisesRegex(AdmissionError, "resume grace"), restarted.hold():
            pass
        now += 10**9
        with restarted.hold():
            pass

        with (admission.array_directory / "media-array.lock").open("rb") as guard:
            with maintenance_priority(admission.array_directory):
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with self.assertRaisesRegex(AdmissionError, "resume grace"), restarted.hold():
            pass

    def test_missing_resume_state_fails_closed(self):
        """Missing state cannot turn an existing enrollment into immediate access."""
        admission = self.admission
        (admission.array_directory / RESUME).unlink()
        with self.assertRaises(FileNotFoundError), admission.hold():
            pass

    def test_old_boot_resume_deadline_cannot_allow_immediate_reads(self):
        """A saved observation from another boot starts a new full grace period."""
        admission = self.admission
        path = admission.array_directory / RESUME
        path.write_text(json.dumps({
            "schema": 1, "boot": "11111111-1111-4111-8111-111111111111", "observed_ns": 1,
        }))
        now = 100 * 10**9
        clock = patch("media_read_admission.time.monotonic_ns", side_effect=lambda: now)
        clock.start()
        self.addCleanup(clock.stop)
        reader = replace(admission, resume_grace_seconds=60)
        with self.assertRaisesRegex(AdmissionError, "resume grace"), reader.hold():
            pass
        now += 60 * 10**9
        with reader.hold():
            pass

    def test_pending_maintenance_blocks_new_readers_and_drains_current_reader(self):
        """A queued writer takes precedence, then uses the unchanged exclusive guard inode."""
        admission = self.admission
        started, acquired, done = Event(), Event(), Event()
        errors = []

        def writer():
            try:
                started.set()
                with maintenance_priority(admission.array_directory, timeout=3):
                    with admission.guarded_lock.open("rb") as guard:
                        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        acquired.set()
                        assert done.wait(3)
            except (OSError, AssertionError, AdmissionError) as error:
                errors.append(error)
                acquired.set()

        with admission.hold():
            thread = Thread(target=writer)
            thread.start()
            assert started.wait(2)
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                try:
                    with admission.hold():
                        pass
                except BlockingIOError:
                    break
                time.sleep(0.01)
            else:
                self.fail("New readers continued to enter after maintenance requested priority")
            assert not acquired.is_set()

        try:
            assert acquired.wait(3)
            assert not errors
            with self.assertRaises(BlockingIOError), admission.hold():
                pass
        finally:
            done.set()
            thread.join(3)
        assert not thread.is_alive() and not errors
        with admission.hold():
            pass

    def test_transferred_guard_survives_end_of_broker_request_and_parent_close(self):
        """Hold actual guards until the final descriptor in a subprocess closes."""
        admission = self.admission
        if os.geteuid() == 0:
            self.skipTest("The broker only grants leases to non-root clients")
        client, server = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        with client, server:
            client.sendall(REQUEST)
            admission.respond(server, os.geteuid())
            fd_array = array("i")
            message, ancillary, _, _ = client.recvmsg(128, socket.CMSG_SPACE(3 * fd_array.itemsize))
            assert message == GRANTED and len(ancillary) == 1
            fd_array.frombytes(ancillary[0][2])

        process = None
        try:
            assert len(fd_array) == 3
            process = subprocess.Popen(
                [sys.executable, "-c", "import sys; sys.stdin.read()"],
                stdin=subprocess.PIPE, pass_fds=tuple(fd_array),
            )
        finally:
            for descriptor in fd_array:
                os.close(descriptor)
        assert process is not None and process.stdin is not None
        try:
            with self.assertRaisesRegex(AdmissionError, "did not drain"), maintenance_priority(
                    admission.array_directory, timeout=0):
                pass
            for path in (admission.guarded_lock, admission.array_directory / "media-array.lock"):
                with path.open("rb") as lock, self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            process.stdin.close()
            process.wait(timeout=3)
        with maintenance_priority(admission.array_directory, timeout=0):
            pass

    def test_unauthorized_peer_and_unverified_journal_are_denied(self):
        """Authenticate the OS peer and unwind all partially acquired guards."""
        admission = self.admission
        client, server = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        with client, server:
            client.sendall(REQUEST)
            admission.respond(server, os.geteuid() + 1)
            assert client.recv(128) == DENIED

        def refuse():
            raise AdmissionError("Unverified coordinator journal")

        check = replace(admission, verify_idle=refuse)
        with self.assertRaisesRegex(AdmissionError, "Unverified"), check.hold():
            pass
        for path in (admission.guarded_lock, admission.journal_lock, admission.array_directory / "media-array.lock"):
            with path.open("rb") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with maintenance_priority(admission.array_directory, timeout=0):
            pass

    def test_unenrolled_maintenance_needs_no_new_files(self):
        """Existing installations keep their original lock acquisition behavior."""
        nonexistent = self.root / "not-enrolled"
        with maintenance_priority(nonexistent):
            pass
        assert not nonexistent.exists()
