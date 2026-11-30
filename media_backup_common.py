"""Shared OMV backup primitives; no production paths or credentials."""

import json
import logging
from logging.handlers import RotatingFileHandler
import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo
import os
import subprocess
import tempfile
from pathlib import Path

ACTIVE_LOCK_FDS: set[int] = set()

GIB = 1024**3
STATE = Path("/var/lib/torrent-guard-media-backup")
LOCK = Path("/run/lock/omv-media-backup.lock")
CATEGORIES = ("movies", "tv_shows")
ROOT_NAME = "."
META_NAME = ".omv-media-backup"
MARKER = ".omv-media-backup-v1"
PART_PREFIX = ".omb-part-"


class BackupError(RuntimeError):
    """Unsafe or incomplete backup operation."""


class CapacityError(BackupError):
    """Insufficient working space; never permits an in-place copy."""


def configure_logging():
    """Keep bounded private per-file audit logs on OMV, never on the USB drive."""

    class EasternFormatter(logging.Formatter):
        def formatTime(self, record, datefmt=None):
            return datetime.fromtimestamp(
                record.created, ZoneInfo("America/New_York")
            ).strftime("%Y-%m-%d %H:%M:%S %Z%z")

    class PrivateRotatingHandler(RotatingFileHandler):
        """Retain private permissions and no-follow semantics after rollover."""

        def _open(self):
            descriptor = os.open(
                self.baseFilename,
                os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW,
                0o600,
            )
            return os.fdopen(
                descriptor, self.mode, encoding=self.encoding, errors=self.errors
            )

    logger = logging.getLogger("media_manager.media_backup")
    if logger.handlers:
        return
    path = STATE / "backup.log"
    descriptor = os.open(
        path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600
    )
    os.close(descriptor)
    handler = PrivateRotatingHandler(path, maxBytes=10 * 1024 * 1024, backupCount=5)
    handler.setFormatter(EasternFormatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)


def log(message):
    """Use the host's structured logging configuration."""
    logging.getLogger("media_manager.media_backup").info(message)


def require(ok, message):
    """Reject inconclusive safety evidence."""
    if not ok:
        raise BackupError(message)


def cmd(*args, timeout=30):
    """Execute bounded fixed argv, without a shell."""
    return subprocess.run(
        args,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
        **({"pass_fds": tuple(ACTIVE_LOCK_FDS)} if ACTIVE_LOCK_FDS else {}),
    )


def atomic_json(path, obj):
    """Flush host-local JSON and atomically replace its previous generation."""
    fd, name = tempfile.mkstemp(prefix=".settings-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(obj, f, indent=2, ensure_ascii=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
        sync_dir(path.parent)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def sync_dir(path):
    """Flush a no-follow directory descriptor to persist renamed metadata."""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


_NOTICE_LOCK = threading.Lock()
NOTIFICATION_CONFIG = None
NOTIFICATION_SCOPE = ""


def notification_context(*, config_path=None, scope=None):
    """Bind notifications to the selected private config and durable attempt scope."""
    global NOTIFICATION_CONFIG, NOTIFICATION_SCOPE
    if config_path is not None:
        NOTIFICATION_CONFIG = config_path
    if scope is not None:
        NOTIFICATION_SCOPE = scope


def notify(title, message, priority=0):
    """Send bounded parts through the existing OMV credential-protected sender."""
    from maintenance import root_config, REMOTE_CONFIG, pushover_keys, send_pushover

    try:
        settings = root_config(NOTIFICATION_CONFIG or REMOTE_CONFIG).get("pushover", {})
        token, user = pushover_keys(settings)
        if not token:
            return False
        import hashlib

        # Persist attempts before delivery. An uncertain HTTPS acknowledgement
        # must not cause cron or crash recovery to flood the operator.
        with _NOTICE_LOCK:
            journal = STATE / "notification-attempts.json"
            attempts = json.loads(journal.read_text()) if journal.exists() else {}
            key = hashlib.sha256(
                (NOTIFICATION_SCOPE + "\n" + title + "\n" + message).encode()
            ).hexdigest()
            if time.time() - attempts.get(key, 0) < 3600:
                return True
            attempts = {
                k: v for k, v in attempts.items() if time.time() - v < 86400 * 8
            }
            attempts[key] = time.time()
            atomic_json(journal, attempts)
        parts = [message[n : n + 950] for n in range(0, len(message), 950)] or [""]
        deliveries = [
            send_pushover(
                token,
                user,
                title + (f" ({i + 1}/{len(parts)})" if len(parts) > 1 else ""),
                part,
                priority,
            )
            for i, part in enumerate(parts)
        ]
        return all(deliveries)
    except (OSError, ValueError, TypeError, KeyError):
        logging.getLogger(__name__).warning(
            "Media backup alert unavailable; inspect OMV notification configuration"
        )
        return False
