"""Exercise maintenance priority with real flock and Unix descriptor passing."""

from array import array
from pathlib import Path
import fcntl
import os
import socket
import subprocess
import sys
from threading import Event, Thread
import time

import pytest

from media_read_admission import (
    AdmissionError, DENIED, GRANTED, REQUEST, ReadAdmission,
    maintenance_priority, prepare_reader_locks,
)


@pytest.fixture
def admission(tmp_path):
    """Use private test locks for both existing guards and the coordinator."""
    array_locks = tmp_path / "array"
    array_locks.mkdir(mode=0o700)
    guarded = tmp_path / "guarded.lock"
    journal = tmp_path / "journal.lock"
    for path in (array_locks / "media-array.lock", guarded, journal):
        path.touch(mode=0o600)
    prepare_reader_locks(array_locks)
    return ReadAdmission(array_locks, guarded, journal, lambda: None)


def test_pending_maintenance_blocks_new_readers_and_drains_current_reader(admission):
    """A queued writer takes precedence, then uses the unchanged exclusive guard inode."""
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
            pytest.fail("New readers continued to enter after maintenance requested priority")
        assert not acquired.is_set()

    try:
        assert acquired.wait(3)
        assert not errors
        with pytest.raises(BlockingIOError), admission.hold():
            pass
    finally:
        done.set()
        thread.join(3)
    assert not thread.is_alive() and not errors
    with admission.hold():
        pass


def test_transferred_guard_survives_end_of_broker_request_and_parent_close(admission):
    """Hold actual guards until the final descriptor in a subprocess closes."""
    if os.geteuid() == 0:
        pytest.skip("The broker only grants leases to non-root clients")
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
        with pytest.raises(AdmissionError, match="did not drain"), maintenance_priority(
                admission.array_directory, timeout=0):
            pass
        for path in (admission.guarded_lock, admission.array_directory / "media-array.lock"):
            with path.open("rb") as lock, pytest.raises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        process.stdin.close()
        process.wait(timeout=3)
    with maintenance_priority(admission.array_directory, timeout=0):
        pass


def test_unauthorized_peer_and_unverified_journal_are_denied(admission):
    """Authenticate the OS peer and unwind all partially acquired guards."""
    client, server = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    with client, server:
        client.sendall(REQUEST)
        admission.respond(server, os.geteuid() + 1)
        assert client.recv(128) == DENIED

    def refuse():
        raise AdmissionError("Unverified coordinator journal")

    check = ReadAdmission(admission.array_directory, admission.guarded_lock, admission.journal_lock, refuse)
    with pytest.raises(AdmissionError, match="Unverified"), check.hold():
        pass
    for path in (admission.guarded_lock, admission.journal_lock, admission.array_directory / "media-array.lock"):
        with path.open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    with maintenance_priority(admission.array_directory, timeout=0):
        pass


def test_unenrolled_maintenance_needs_no_new_files(tmp_path: Path):
    """Existing installations keep their original lock acquisition behavior."""
    nonexistent = tmp_path / "not-enrolled"
    with maintenance_priority(nonexistent):
        pass
    assert not nonexistent.exists()
