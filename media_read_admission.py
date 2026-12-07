"""Cooperate with bounded read-only clients without replacing array guard locks."""

from array import array
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import fcntl
import json
import os
from pathlib import Path
import re
import socket
import stat
import struct
import time
from uuid import UUID

from media_backup_common import atomic_json


INTENT = "music-admission-intent.lock"
READERS = "music-admission-readers.lock"
RESUME = "music-admission-resume.json"
REQUEST = b"read-v1"
GRANTED = b"read-v1:granted"
DENIED = b"read-v1:denied"
DRAIN_SECONDS = 60
RESUME_GRACE_SECONDS = 60


class AdmissionError(RuntimeError):
    """A safe read or maintenance handoff could not be established."""


def is_broker_command(arguments: list[str]) -> bool:
    """Recognize the installed service argv, including its Python shebang."""
    if arguments and re.fullmatch(r'python3(?:\.[0-9]+)?', Path(arguments[0]).name):
        arguments = arguments[1:]
    return (len(arguments) == 4
            and arguments[:3] == ['/usr/local/sbin/media-maintenance', 'music-read-broker', '--music-reader-user']
            and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_.-]{0,63}', arguments[3]) is not None)


def _private_directory(path: Path, *, allow_sticky: bool = False) -> int:
    """Open a trusted directory descriptor, allowing the system's sticky lock directory."""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or (
        info.st_mode & 0o022 and not (allow_sticky and info.st_mode & stat.S_ISVTX)
    ):
        os.close(fd)
        raise AdmissionError("Untrusted maintenance lock directory")
    return fd


@contextmanager
def _lock(path: Path, operation: int, *, allow_sticky: bool = False) -> Iterator[int]:
    """Hold an existing protected inode and release it only by closing the descriptor."""
    parent = _private_directory(path.parent, allow_sticky=allow_sticky)
    try:
        fd = os.open(
            path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent,
        )
        try:
            info = os.fstat(fd)
            latest = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            if (
                not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_mode & 0o022 or info.st_nlink != 1
                or (info.st_dev, info.st_ino) != (latest.st_dev, latest.st_ino)
            ):
                raise AdmissionError("Untrusted maintenance lock inode")
            fcntl.flock(fd, operation | fcntl.LOCK_NB)
            yield fd
        finally:
            os.close(fd)
    finally:
        os.close(parent)


def prepare_reader_locks(array_directory: Path) -> None:
    """Create only the broker's private coordination files on explicit enrollment."""
    parent = _private_directory(array_directory)
    try:
        for name in (INTENT, READERS):
            try:
                fd = os.open(
                    name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                    0o600, dir_fd=parent,
                )
            except FileExistsError:
                continue
            os.close(fd)
        os.fsync(parent)
    finally:
        os.close(parent)
    with _lock(array_directory / INTENT, fcntl.LOCK_EX):
        if not os.path.lexists(array_directory / RESUME):
            _record_pending_resume(array_directory)


def _record_pending_resume(array_directory: Path) -> None:
    """Persist the intent to observe release before starting the resume grace."""
    atomic_json(array_directory / RESUME, {"schema": 1, "boot": None, "observed_ns": None})


def _check_resume_grace(array_directory: Path, grace_seconds: int) -> None:
    """Start the grace only while both original guards can be held by a reader."""
    path = array_directory / RESUME
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_mode & 0o077 or info.st_nlink != 1
        ):
            raise AdmissionError("Untrusted maintenance resume record")
        data = stream.read(513)
    if len(data) > 512:
        raise AdmissionError("Oversized maintenance resume record")
    record = json.loads(data)
    if not isinstance(record, dict) or set(record) != {"schema", "boot", "observed_ns"} or (
        type(record["schema"]) is not int or record["schema"] != 1
    ):
        raise AdmissionError("Invalid maintenance resume record")
    boot = str(UUID(Path("/proc/sys/kernel/random/boot_id").read_text().strip()))
    observed = record["observed_ns"]
    previous_boot = record["boot"]
    if not ((observed is None and previous_boot is None) or (
        type(observed) is int and observed >= 0 and isinstance(previous_boot, str)
        and str(UUID(previous_boot)) == previous_boot
    )):
        raise AdmissionError("Invalid maintenance resume record")
    now = time.monotonic_ns()
    if previous_boot != boot:
        atomic_json(path, {"schema": 1, "boot": boot, "observed_ns": now})
        observed = now
    elif observed > now:
        raise AdmissionError("Maintenance resume record is ahead of the monotonic clock")
    if now - observed < grace_seconds * 1_000_000_000:
        raise AdmissionError("Standalone maintenance resume grace is active")


@contextmanager
def maintenance_priority(array_directory: Path, *, timeout: float = DRAIN_SECONDS) -> Iterator[None]:
    """Close admission while readers drain, then let the caller acquire its original guard."""
    intent, readers = array_directory / INTENT, array_directory / READERS
    if not os.path.lexists(intent) and not os.path.lexists(readers):
        yield
        return
    deadline = time.monotonic() + timeout
    with ExitStack() as handoff:
        while True:
            try:
                handoff.enter_context(_lock(intent, fcntl.LOCK_EX))
                break
            except BlockingIOError as exc:
                # An admission in progress holds shared intent only while
                # collecting its guards. Allow that handshake to finish.
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AdmissionError("Could not establish maintenance priority within the limit") from exc
                time.sleep(min(remaining, 0.01))
        while True:
            try:
                with _lock(readers, fcntl.LOCK_EX):
                    break
            except BlockingIOError as exc:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AdmissionError("Music reader did not drain within the maintenance limit") from exc
                time.sleep(min(remaining, 0.05))
        yield
        # The caller acquired its original guard before leaving this context.
        # Record the hold before it can work, including across a process crash.
        _record_pending_resume(array_directory)


@dataclass(frozen=True)
class ReadAdmission:
    """Fixed trusted guard locations and a validated upstream maintenance status callback."""

    array_directory: Path
    guarded_lock: Path
    journal_lock: Path
    verify_idle: Callable[[], None]
    resume_grace_seconds: int = RESUME_GRACE_SECONDS

    @contextmanager
    def hold(self) -> Iterator[tuple[int, int, int]]:
        """Acquire guards atomically against pending maintenance, with no media probes."""
        with ExitStack() as lease:
            with _lock(self.journal_lock, fcntl.LOCK_SH), _lock(
                self.array_directory / INTENT, fcntl.LOCK_EX,
            ):
                readers = lease.enter_context(_lock(self.array_directory / READERS, fcntl.LOCK_SH))
                guarded = lease.enter_context(_lock(self.guarded_lock, fcntl.LOCK_SH, allow_sticky=True))
                array_guard = lease.enter_context(_lock(self.array_directory / "media-array.lock", fcntl.LOCK_SH))
                _check_resume_grace(self.array_directory, self.resume_grace_seconds)
                self.verify_idle()
            yield readers, guarded, array_guard

    def respond(self, peer: socket.socket, uid: int) -> None:
        """Send only a read receipt to the enrolled local UID and no other peer."""
        peer.settimeout(1.0)
        credentials = peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        _, caller_uid, _ = struct.unpack("3i", credentials)
        if caller_uid != uid or uid <= 0 or peer.recv(len(REQUEST) + 1) != REQUEST:
            peer.sendall(DENIED)
            return
        try:
            with self.hold() as guards:
                peer.sendmsg([GRANTED], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array("i", guards))])
        except (AdmissionError, OSError, RuntimeError, ValueError):
            peer.sendall(DENIED)


def serve_reads(admission: ReadAdmission, socket_path: Path, uid: int, gid: int) -> None:
    """Serve read leases through a root-owned socket in a root-managed runtime directory."""
    if os.geteuid() != 0 or uid <= 0:
        raise AdmissionError("Music read broker requires root and a dedicated non-root client")
    parent = _private_directory(socket_path.parent)
    os.close(parent)
    prepare_reader_locks(admission.array_directory)
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as server:
        server.bind(str(socket_path))
        try:
            os.chown(socket_path, 0, gid)
            socket_path.chmod(0o660)
            server.listen(8)
            while True:
                peer, _ = server.accept()
                with peer:
                    try:
                        admission.respond(peer, uid)
                    except OSError:
                        continue
        finally:
            socket_path.unlink(missing_ok=True)
