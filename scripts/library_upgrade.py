"""Quiesce only the enrolled OMV library scanner for a normal installer run."""

from collections.abc import Iterator
from contextlib import contextmanager
import fcntl
import hashlib
import os
from pathlib import Path
import signal
import stat
import subprocess
import time

from library_service import SETUP_REASON, STATE
from maintenance import atomic_json
from scripts.maintenance_install import HELPER, InstallError
from scripts.maintenance_uninstall import Uninstaller

# These releases predate cooperative checkpoints. Never signal an unknown build.
LEGACY_SCANNERS = {
    "ba8cbae1827ec5e9fb6e5994218dc48f37e328d20292a7373685eb5b37647fe9",  # 5.2
    "f8ccc1d3192ac8b30d0596e9412691795749b7dee80a2147b35bb492e1644207",  # 5.3
}
LEGACY_ENTRY = "a621255a0bfde64c5b1b5e0e3a102ccd5164c8ad722098b98acb04a730acfe5b"
DRAIN_SECONDS = 300  # A damaged item can require two rounds of four 35-second probes.


def library_tick(pid: str) -> bool:
    """Only the exact installed cron command can defer its initial process check."""
    if not pid.isdecimal() or int(pid) <= 1:
        return False
    try:
        raw = (Path("/proc") / pid / "cmdline").read_bytes()
    except (FileNotFoundError, ProcessLookupError):
        return False
    return raw == b"python3\0/usr/local/sbin/media-maintenance\0library-tick\0"


def _digest(checks: Uninstaller, name: str) -> str:
    """Pin the installed root-owned code, independently of the updating checkout."""
    path = checks.paths.path(name)
    info = checks.details(path)
    if (not info or not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_mode & 0o022 or info.st_nlink != 1):
        raise InstallError("Cannot verify the installed library helper")
    return hashlib.sha256(checks.contents(path)).hexdigest()


def _owns_worker_lock(pid: str, directory: int) -> bool:
    """Bind the process to the kernel's exclusive lock on this exact directory."""
    info = os.fstat(directory)
    key = f"{os.major(info.st_dev):02x}:{os.minor(info.st_dev):02x}:{info.st_ino}"
    with Path("/proc/locks").open(encoding="ascii") as locks:
        return any(line.split()[1:] == ["FLOCK", "ADVISORY", "WRITE", pid, key, "0", "EOF"]
                   for line in locks)


def _installed_python(process: Path) -> bool:
    """Require the root-owned process to use Debian's system interpreter."""
    return process.stat().st_uid == 0 and (process / "exe").samefile("/usr/bin/python3")


def _stop_legacy_preview(checks: Uninstaller, state: Path, directory: int, pid: str) -> None:
    """Stop one authenticated inventory-only process without targeting its children."""
    if not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
        raise InstallError("This host cannot safely interrupt the old preview. Wait for it to finish.")
    handle = os.pidfd_open(int(pid))
    try:
        process = Path("/proc") / pid
        control = checks.json_data(state / "control.json") or {}
        progress = checks.json_data(state / "progress.json") or {}
        journal = checks.json_data(checks.paths.path("/var/lib/torrent-guard-maintenance/state.json")) or {}
        if not (
            control.get("enabled") is False and control.get("reviewed") is False
            and progress.get("stage") == "Checking playback"
            and journal.get("schema") == 1 and journal.get("role") == "omv"
            and journal.get("active") is False
            and _digest(checks, HELPER) == LEGACY_ENTRY
            and _installed_python(process)
            and library_tick(pid) and _owns_worker_lock(pid, directory)
        ):
            raise InstallError("Cannot verify a read-only legacy playback preview. Wait for the worker to finish.")
        print("Stopping verified legacy inventory. Saved playback checks will be reused.", flush=True)
        signal.pidfd_send_signal(handle, signal.SIGTERM)
    finally:
        os.close(handle)


@contextmanager
def pause_library(checks: Uninstaller, candidates: list[str]) -> Iterator[bool]:
    """Hold the worker slot through setup and carry the pause across checkout re-exec."""
    state = checks.paths.path(str(STATE))
    info = checks.details(state)
    if info is None:
        yield False
        return
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise InstallError("Untrusted library state directory")
    with checks.parent(state) as parent:
        directory = os.open(state.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=parent)
    try:
        if not os.path.samestat(info, os.fstat(directory)):
            raise InstallError("Library directory changed during setup")
        legacy = False
        deadline = time.monotonic() + DRAIN_SECONDS
        waiting = False
        while True:
            try:
                fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not waiting:
                    waiting = True
                    print("Waiting for the library worker to save progress and exit...", flush=True)
                    if _digest(checks, "/usr/local/sbin/library_service.py") in LEGACY_SCANNERS:
                        if len(candidates) != 1:
                            raise InstallError("Ambiguous legacy library worker. Rerun setup after it finishes.")
                        _stop_legacy_preview(checks, state, directory, candidates[0])
                        legacy = True
                if time.monotonic() >= deadline:
                    raise InstallError("Library worker did not drain in time. Setup has not replaced the helpers.")
                time.sleep(0.25)

        path = state / "progress.json"
        progress = checks.json_data(path) or {}
        if legacy:
            progress.update(stage="Waiting", reason=SETUP_REASON, observed=int(time.time()))
            atomic_json(path, progress, 0o600)
        paused = progress.get("stage") == "Waiting" and progress.get("reason") == SETUP_REASON
        if paused:
            print("Library scan paused. Checking maintenance and backup locks.", flush=True)
        yield paused
    finally:
        os.close(directory)


def resume_library() -> None:
    """Request a fresh, normally admitted tick after installer descriptors close."""
    try:
        subprocess.run(
            ["/usr/bin/systemd-run", "--quiet", "--collect", "--service-type=exec",
             "--property=UMask=0077", HELPER, "library-tick"],
            check=True, timeout=20, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise InstallError(
            "Upgrade completed but immediate library restart could not be confirmed. "
            "Check sudo media-maintenance library-status. The normal five-minute schedule remains."
        ) from error
    print("Library resume requested. Check sudo media-maintenance library-status for progress or holds.")
