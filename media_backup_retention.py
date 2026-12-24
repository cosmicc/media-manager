"""Publish Trip Tracker cleanup permission from the OMV coordinator only."""

from collections.abc import Iterator
from contextlib import contextmanager
import fcntl
import math
import os
from pathlib import Path
import stat
import time

from media_read_admission import AdmissionError, _lock, _private_directory

DIRECTORY = Path("/var/lib/media-manager-retention")
ENROLLMENT = Path("/etc/media-manager-retention.conf")
JOURNAL = Path("/var/lib/torrent-guard-maintenance")
DRAIN_SECONDS = 5.0
OWNER_UID = 0


def enrolled() -> bool:
    """An incomplete installation must not silently disable exclusion."""
    try:
        ENROLLMENT.lstat()
    except FileNotFoundError:
        try:
            DIRECTORY.lstat()
        except FileNotFoundError:
            return False
        raise AdmissionError("Retention directory exists without enrollment") from None
    return True


def _exclusive(fd: int) -> None:
    """Drain local flock readers and NFS clients whose flock maps to a POSIX lock."""
    deadline = time.monotonic() + DRAIN_SECONDS
    for lock in (fcntl.flock, fcntl.lockf):
        while True:
            try:
                lock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as exc:
                if time.monotonic() >= deadline:
                    raise AdmissionError("Trip Tracker cleanup is still using the guard") from exc
                time.sleep(0.05)


def _publish(fd: int, data: bytes) -> None:
    """Invalidate first so an interrupted update cannot splice two timestamps."""
    os.ftruncate(fd, 0)
    if os.pwrite(fd, data, 0) != len(data):
        raise AdmissionError("Short retention guard write")
    os.fsync(fd)


@contextmanager
def retention_hold() -> Iterator[int | None]:
    """Persist denial before any work and leave it in place until an idle tick."""
    if not enrolled():
        yield None
        return

    from snapraid_guarded import private_file

    identity = private_file(ENROLLMENT, private=True)
    directory = _private_directory(DIRECTORY)
    try:
        fd = os.open("guard", os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != OWNER_UID or info.st_nlink != 1
                    or stat.S_IMODE(info.st_mode) != 0o644
                    or identity != f"{info.st_dev}:{info.st_ino}\n".encode()):
                raise AdmissionError("Invalid retention guard ownership, mode or identity")
            _exclusive(fd)
            current = os.stat("guard", dir_fd=directory, follow_symlinks=False)
            if not os.path.samestat(current, info):
                raise AdmissionError("Retention guard changed during admission")
            _publish(fd, b"held\n")
            yield fd
        finally:
            os.close(fd)
    finally:
        os.close(directory)


def deny_cleanup() -> None:
    """Leave a durable hold under the coordinator journal lock."""
    with retention_hold():
        return


def refresh_idle(directory: Path, state: dict | None, grace: int) -> None:
    """Called only by the normal tick with the canonical journal exclusively locked."""
    if not enrolled() or directory != JOURNAL:
        return
    from media_backup_control import assert_no_snapraid
    from snapraid_guarded import ARRAY_DIRECTORY, LOCK, Workflow, managed_installation, private_file

    if not state or state.get("role") != "omv" or state.get("active") is not False:
        deny_cleanup()
        return
    finished = state.get("finished_at")
    with _lock(LOCK, fcntl.LOCK_SH, allow_sticky=True), \
            _lock(ARRAY_DIRECTORY / "media-array.lock", fcntl.LOCK_SH), retention_hold() as fd:
        if (fd is None or type(finished) not in (int, float) or not math.isfinite(finished)
                or finished <= 0 or time.time() - finished < grace):
            return
        private_file(directory / "state.json", private=True)
        if not managed_installation():
            raise AdmissionError("Cannot confirm guarded SnapRAID installation")
        Workflow().require_no_integrity_hold()
        assert_no_snapraid()
        _publish(fd, f"idle {int(time.time())}\n".encode())
