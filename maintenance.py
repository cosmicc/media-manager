#!/usr/bin/env python3
"""OMV SnapRAID coordinator, restricted Docker-host agent and Guard status.

Install this root-owned command on both hosts; never mount Docker's socket in
Guard. OMV runs jobs only after SSH confirms the Docker-host hold. The daemon
only calls read_maintenance(). Each host preserves its own durable journal.
"""
import argparse
from dataclasses import dataclass
from datetime import datetime
import errno
import fcntl
import hashlib
import http.client
import json
import logging
import math
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import time
import urllib.parse
import uuid
from zoneinfo import ZoneInfo

# Host installation uses the extensionless media-maintenance command.
# Backup sidecars import this module by its source name; reuse the running
# coordinator so lazy imports resolve without loading a second set of globals.
if __name__ == "__main__":
    sys.modules["maintenance"] = sys.modules[__name__]

from torrent_guard_array import (WATCH_DIRECTORY, bounded_array_probe, check_smart_health,
                                diff_summary, pre_sync_check, smart_lines)


ZONE = ZoneInfo("America/New_York")
CONTAINERS = ("sonarr", "radarr")
OPTIONAL_CONTAINER = "lidarr"
MAINTENANCE_START_MINUTE = 2 * 60
SYNC_START_MINUTE = MAINTENANCE_START_MINUTE + 1
SESSION_START_CUTOFF_MINUTE = 6 * 60
APP_STARTUP_GRACE_SECONDS = 60
SCRUB_WEEKDAY = 0  # Monday in datetime.weekday(); applies to newly prepared sessions.
JOBS = {"sync": "/usr/local/sbin/snapraid-guarded-sync",
        "scrub": "/usr/local/sbin/snapraid-guarded-scrub"}
DEFAULT_STATUS = Path("/config/torrent-guard/maintenance.json")
REMOTE_CONFIG = Path("/etc/torrent-guard-maintenance.json")
AGENT_DIRECTORY = Path("/var/lib/torrent-guard-maintenance-agent")
AGENT_CONFIG = Path("/etc/torrent-guard-maintenance-agent.json")
USB_STATUS_DIRECTORY = Path('/var/lib/media-manager-usb-status')
USB_STATUS_CRON = '/etc/cron.d/media-manager-usb-status'
USB_STATUS_SCHEDULE = ('# media-manager independent non-waking USB status\n'
                       'PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\n'
                       '* * * * * root /usr/local/sbin/media-maintenance backup-observe\n')
USB_VIEW_LEASE_SECONDS = 45
USB_VIEW_LEASE_FILE = 'usb-status-viewers.json'


LOG = logging.getLogger(__name__)


def pushover_keys(settings: dict) -> tuple[str, str]:
    """Validate an optional credential pair without including secrets in errors."""
    token, user = settings.get("app_token", ""), settings.get("user_key", "")
    if not token and not user:
        return "", ""
    if any(not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9]{30}", value)
           for value in (token, user)):
        raise ValueError("Pushover requires both a 30-character application token and user key")
    return token, user


def send_pushover(token: str, user: str, title: str, message: str, priority: int = 0) -> bool:
    """Send one bounded HTTPS request; never redirect credentials or log replies."""
    connection = http.client.HTTPSConnection("api.pushover.net", timeout=10)
    try:
        body = urllib.parse.urlencode({"token": token, "user": user,
                                       "title": title[:250], "message": message[:1024], "priority": priority})
        connection.request("POST", "/1/messages.json", body,
                           {"Content-Type": "application/x-www-form-urlencoded"})
        response = connection.getresponse()
        raw = response.read(4097)
        if response.status != 200 or len(raw) > 4096 or json.loads(raw).get("status") != 1:
            raise ValueError("Pushover did not acknowledge the message")
        return True
    except (OSError, http.client.HTTPException, ValueError, AttributeError):
        # API responses and exception text may contain credentials. Keep the
        # warning actionable without echoing either or changing maintenance.
        LOG.warning("Pushover notification failed; check credentials, quota and OMV HTTPS connectivity")
        return False
    finally:
        connection.close()


@dataclass(frozen=True)
class SnapraidStatus:
    """Bounded status evidence; displayable partial output never authorizes work."""

    text: str = ""
    label: str = "SnapRAID status"
    complete: bool = False

    def bad_position_count(self) -> int | None:
        """Read the reported bad-position count without guessing from partial status."""
        from snapraid_guarded import BAD_COUNT, marked_positions

        if not self.complete:
            return None
        lines = self.text.splitlines()
        counts = [int(match[1]) for line in lines if (match := BAD_COUNT.fullmatch(line))]
        clean = lines.count("No error detected.")
        if len(counts) == 1 and not clean:
            count = counts[0]
            if count <= 32 and marked_positions(lines, count) is None:
                return None
            return count
        if not counts and clean == 1 and "No sync is in progress." in lines and not any(
                line.startswith(("DANGER!", "WARNING! The array is NOT fully synced")) for line in lines):
            return 0
        return None

    def oldest_scrub_days(self) -> int | None:
        """Return the oldest scrub age only when reported by a complete status."""
        if not self.complete:
            return None
        ages = [int(match[1]) for line in self.text.splitlines()
                if (match := re.fullmatch(r"The oldest block was scrubbed (\d{1,7}) days? ago, .+\.", line))]
        return ages[0] if len(ages) == 1 else None

    def summary(self) -> str:
        """Omit the scrub-age chart from display without changing policy evidence."""
        lines = self.text.splitlines()
        start = next((index for index, line in enumerate(lines)
                      if line.startswith("The oldest block was scrubbed")), None)
        if start is not None:
            lines = lines[start:]
        else:
            # Partial reports can end inside the chart, before its prose summary.
            # Retain diagnostic prose but omit plot rows and numeric axes.
            lines = [line for line in lines if "|" not in line
                     and not re.fullmatch(r"[\s\d.+*oO_\\/\-]+", line)]
        text = "\n".join(lines).strip()
        if len(text) > 700:
            first, separator, tail = text.partition("\n")
            if start is not None and separator and len(first) < 695:
                text = first + "\n...\n" + tail[-(700 - len(first) - 5):]
            else:
                text = text[-700:]
        return self.label + ":\n" + (text or "No output returned.")

    def unscrubbed_percent(self) -> int | None:
        """Accept one unambiguous coverage result from a complete healthy report."""
        if not self.complete:
            return None
        lines = self.text.splitlines()
        if ("No sync is in progress." not in lines or "No error detected." not in lines
                or any(re.search(r"DANGER!|NOT fully synced|sync in progress at", line) for line in lines)):
            return None
        values = []
        for line in lines:
            match = re.fullmatch(r"(?:The )?(\d{1,3})% of the array is not scrubbed\.", line)
            if match:
                values.append(int(match[1]))
            elif line in ("The full array was scrubbed at least one time.",
                          "The entire array has been scrubbed at least once."):
                values.append(0)
        return values[0] if len(values) == 1 and 0 <= values[0] <= 100 else None

    def scrub_counts(self, summary: dict[str, str]) -> tuple[int, int] | None:
        """Accept exact position counts only when they agree with healthy status."""
        raw = summary.get("has_unscrubbed", "")
        size = summary.get("parity_block_count", "")
        if (not isinstance(raw, str) or not isinstance(size, str)
                or not re.fullmatch(r"[0-9]{1,15}", raw) or not re.fullmatch(r"[1-9][0-9]{0,14}", size)):
            return None
        count, total = int(raw), int(size)
        # The integer status display rounds up to the next whole percent.
        if count > total or (100 * count + total - 1) // total != self.unscrubbed_percent():
            return None
        return count, total


def scrub_progress(workflow, after: SnapraidStatus) -> dict[str, int]:
    """Measure the completed attempt from its locked status pair and console."""
    progress = {}
    if workflow.scrub_mb is not None:
        progress["accessed_mb"] = workflow.scrub_mb
    if workflow.scrub_before:
        text, summary = workflow.scrub_before
        start = SnapraidStatus(text or "", complete=True).scrub_counts(summary)
        end = after.scrub_counts(workflow.status_summary)
        if start and end and start[1] == end[1]:
            progress.update(before=start[0], after=end[0], total=end[1])
    return progress


def scrub_progress_message(progress: dict[str, int]) -> str:
    """Show the amount read separately from the change in outstanding positions."""
    lines = []
    if "accessed_mb" in progress:
        lines.append(f"Scrub accessed {progress['accessed_mb']:,} MB.")
    if "after" in progress:
        before, after, total = progress["before"], progress["after"], progress["total"]
        lines.append(f"Unscrubbed: {before:,} ({100 * before / total:.2f}%) -> {after:,} ({100 * after / total:.2f}%).")
        if before >= after:
            lines.append(f"Newly verified: {before - after:,} positions.")
        else:
            lines.append(f"Backlog increased by {after - before:,} positions.")
    return "\n".join(lines)


def read_snapraid_status(config_path: str = "", timeout_seconds: int = 120) -> SnapraidStatus:
    """Collect bounded evidence, distinguishing process success from partial output."""
    try:
        with tempfile.TemporaryFile() as output:
            command = ["/usr/bin/snapraid"] + (["-c", config_path] if config_path else []) + ["status"]
            complete = False
            try:
                result = subprocess.run(command, stdout=output, stderr=subprocess.STDOUT,
                                        timeout=timeout_seconds, check=False)
                complete = result.returncode == 0
                label = "SnapRAID status" + (f" (exit {result.returncode})" if result.returncode else "")
            except subprocess.TimeoutExpired:
                label = f"SnapRAID status timed out after {timeout_seconds} seconds (partial report)"
            except OSError as error:
                reason = {errno.ENOENT: "executable or required loader missing",
                          errno.EACCES: "execution permission denied"}.get(error.errno, f"OS error {error.errno}")
                return SnapraidStatus(label="SnapRAID status could not start: " + reason + "; check /usr/bin/snapraid on OMV.")
            output.seek(0, os.SEEK_END)
            length = output.tell()
            output.seek(max(0, length - 65536))
            raw = output.read(65536)
        # Never parse a truncated/invalid/control-bearing report as policy input.
        decoded = raw.decode("utf-8", errors="replace")
        text = "".join(char for char in decoded if char in "\n\t" or char.isprintable()).strip()
        complete = complete and length <= 65536 and text == decoded.strip() and "\ufffd" not in text
        return SnapraidStatus(text=text, label=label, complete=complete)
    except OSError as error:
        return SnapraidStatus(label=f"SnapRAID status output unavailable (OS error {error.errno}); check OMV temporary storage.")


def snapraid_status(config_path: str = "", timeout_seconds: int = 120) -> str:
    """Return a display summary; automated policy uses the structured evidence."""
    return read_snapraid_status(config_path, timeout_seconds).summary()


def elapsed_time(seconds: int) -> str:
    """Display whole seconds using the largest unit and its next smaller unit."""
    for unit_seconds, label, smaller_seconds, smaller_label in (
            (86400, "days", 3600, "hrs"),
            (3600, "hrs", 60, "min"),
            (60, "min", 1, "sec")):
        if seconds >= unit_seconds:
            major, remainder = divmod(seconds, unit_seconds)
            if major == 1 and label in ("days", "hrs"):
                label = label[:-1]
            return f"{major}{label} {remainder // smaller_seconds}{smaller_label}"
    return f"{seconds}sec"


LIBRARY_COUNTS = frozenset((
    "videos", "bytes", "movies", "tv_series", "tv_seasons", "tv_episodes", "media_files",
    "subtitles", "checked", "damaged", "missing_movies", "missing_episodes", "missing_seasons",
    "duplicate", "duplicate_seasons", "empty", "pruned", "sidecar", "extra", "review", "moved", "deferred", "interrupted", "released",
    "registrations", "registered", "repairs", "failed", "quarantined", "elapsed", "updated",
))


def library_status(value: dict) -> dict:
    """Accept a count-only library summary without identifiers, paths or control fields."""
    if (not isinstance(value, dict) or set(value) - LIBRARY_COUNTS - {"mode"}
            or value.get("mode") not in ("automatic", "preview")
            or not {"updated", "media_files", "movies", "tv_episodes"}.issubset(value)
            or any(type(n) is not int or not 0 <= n <= 2**60 for k, n in value.items() if k != "mode")
            or not 0 < value["updated"] < 2**34):
        raise ValueError("Invalid library statistics")
    return value


def read_library_status(state_db: str | Path) -> dict | None:
    """Read a bounded, optional cache that cannot influence holds or deletion decisions."""
    try:
        fd = os.open(Path(state_db).parent / "media-library-status.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            raw = stream.read(4097)
        return library_status(json.loads(raw)) if len(raw) <= 4096 else None
    except (OSError, ValueError, RecursionError, TypeError):
        return None


def read_maintenance(state_db: str | Path) -> dict:
    """Merge read-only USB telemetry without changing any maintenance hold."""
    result = _read_maintenance_marker(state_db)
    try:
        from media_backup_control import validate_public_status
        path = Path(state_db).parent / 'media-backup-status.json'
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError('Invalid telemetry file')
            raw = stream.read(65537)
        if len(raw) > 65536:
            raise ValueError('Oversized telemetry file')
        backup = validate_public_status(json.loads(raw))
        previous = result.get('media_backup', {})
        combined = dict(backup if backup.get('updated_at', 0) >= previous.get('updated_at', 0) else previous)
        observed_power = backup.get('power_management') or {}
        previous_power = previous.get('power_management') or {}
        # Report publication time is not a drive observation time. Independently
        # retain live telemetry unless a later lifecycle observation supersedes it.
        def observation_time(record, key):
            value = record.get(key)
            return value if type(value) in (int, float) and math.isfinite(value) else 0
        if observed_power or previous_power:
            combined['power_management'] = dict(max(
                (observed_power, previous_power),
                key=lambda record: max(observation_time(record, 'observed_at'), observation_time(record, 'updated_at'))))
            if isinstance(observed_power.get('last_known'), dict):
                combined['power_management'].setdefault('last_known', observed_power['last_known'])
        # Wake history belongs to the independent observer, regardless of which
        # scheduled lifecycle report supplied the newer power reading.
        for field in ('idle_watch_enabled', 'idle_watch_events'):
            if field in backup:
                combined[field] = backup[field]
        result['media_backup'] = combined
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError):
        pass  # Optional telemetry cannot weaken the independent safety marker.
    return result


def _read_maintenance_marker(state_db: str | Path) -> dict:
    """Read bounded host-published status; an unreadable marker suspends Guard."""
    path = Path(state_db).parent / "maintenance.json"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("not a regular file")
            raw = stream.read(65537)
            if len(raw) > 65536:
                raise ValueError("oversized maintenance status")
            data = json.loads(raw)
        if (not isinstance(data, dict) or data.get("schema") != 1
                or type(data.get("active")) is not bool
                or not isinstance(data.get("detail"), str)
                or len(data["detail"]) > 1000):
            raise ValueError("invalid maintenance status")
        return {"active": data["active"], "detail": data["detail"],
                "updated_at": data.get("updated_at"), "timezone": "America/New_York",
                **({'media_backup': data['media_backup']} if isinstance(data.get('media_backup'), dict) else {}),
                **({'snapraid': validate_array_status(data['snapraid'])} if 'snapraid' in data else {})}
    except FileNotFoundError:
        return {"active": False, "detail": "Maintenance coordinator not installed"}
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return {"active": True, "detail": "Maintenance status unreadable; processing suspended for safety"}


def schedule_snapshot(backup: dict, policy: dict, thresholds: dict) -> dict:
    """Project configured app-owned schedules without probing cron or storage."""
    from media_backup_control import WEEKDAYS
    from media_backup_power import (STANDBY_MAX_ATTEMPTS, STANDBY_VERIFY_SECONDS,
                                    policy as power_policy)

    power = power_policy(backup)
    hours, minutes = map(int, backup["daily_health_time"].split(":"))
    return validate_schedule_status({
        "hold_minute": MAINTENANCE_START_MINUTE,
        "sync_minute": SYNC_START_MINUTE,
        "start_cutoff_minute": SESSION_START_CUTOFF_MINUTE,
        "scrub_weekday": SCRUB_WEEKDAY,
        "catchup_active": policy.get("active"),
        "coverage_problem": bool(policy.get("status_problem", False)),
        "catchup_start": thresholds["start"], "catchup_stop": thresholds["stop"],
        "backup_enabled": backup["enabled"],
        "backup_weekday": WEEKDAYS.index(backup["weekday"]),
        "monthly_enabled": backup.get("monthly_verification", {}).get("enabled", False),
        "monthly_after_backup": backup.get("monthly_verification", {}).get("weekday", "after_backup") == "after_backup",
        "monthly_weekday": 0,
        "daily_health_enabled": backup["daily_health_enabled"],
        "daily_health_minute": hours * 60 + minutes,
        "power_enabled": power["enabled"],
        "standby_max_attempts": STANDBY_MAX_ATTEMPTS,
        "standby_verify_seconds": STANDBY_VERIFY_SECONDS,
        "daily_health_allow_wake": not power["enabled"] or power["daily_smart_allow_wake"],
        "coordinator_seconds": 60, "array_watch_seconds": 60,
    })


def validate_schedule_status(data: dict) -> dict:
    """Accept only fixed, bounded schedule fields across the restricted channel."""
    fields = {
        "hold_minute", "sync_minute", "start_cutoff_minute", "scrub_weekday",
        "catchup_active", "coverage_problem", "catchup_start", "catchup_stop",
        "backup_enabled", "backup_weekday", "monthly_enabled", "monthly_after_backup", "monthly_weekday", "daily_health_enabled",
        "daily_health_minute", "coordinator_seconds", "array_watch_seconds",
        "power_enabled", "daily_health_allow_wake", "standby_max_attempts", "standby_verify_seconds",
    }
    if not isinstance(data, dict) or set(data) != fields:
        raise ValueError("Invalid schedule fields")
    for key in ("hold_minute", "sync_minute", "start_cutoff_minute", "daily_health_minute"):
        if type(data[key]) is not int or not 0 <= data[key] < 1440:
            raise ValueError("Invalid schedule time")
    for key in ("scrub_weekday", "backup_weekday", "monthly_weekday"):
        if type(data[key]) is not int or not 0 <= data[key] <= 6:
            raise ValueError("Invalid schedule weekday")
    for key in ("coverage_problem", "backup_enabled", "monthly_enabled", "monthly_after_backup", "daily_health_enabled",
                "power_enabled", "daily_health_allow_wake"):
        if type(data[key]) is not bool:
            raise ValueError("Invalid schedule flag")
    if data["catchup_active"] is not None and type(data["catchup_active"]) is not bool:
        raise ValueError("Invalid scrub mode")
    if (type(data["catchup_start"]) is not int or type(data["catchup_stop"]) is not int
            or not 0 <= data["catchup_stop"] < data["catchup_start"] <= 100):
        raise ValueError("Invalid displayed scrub thresholds")
    if (type(data["standby_max_attempts"]) is not int or not 1 <= data["standby_max_attempts"] <= 3
            or type(data["standby_verify_seconds"]) is not int or not 1 <= data["standby_verify_seconds"] <= 60):
        raise ValueError("Invalid standby verification schedule")
    for key in ("coordinator_seconds", "array_watch_seconds"):
        if type(data[key]) is not int or not 1 <= data[key] <= 3600:
            raise ValueError("Invalid schedule interval")
    return data


ARRAY_STATUS_LIMIT = 8192
INTEGRITY_HISTORY_LIMIT = 20
HISTORY_COUNTS = ('bad_positions', 'data', 'io', 'file', 'unrecoverable',
                  'recovered', 'remaining', 'verify_data', 'verify_io', 'verify_file')
HISTORY_OUTCOMES = ('repaired', 'resolved', 'reread', 'assessing', 'fix_reserved',
                    'verifying', 'unverified', 'fix_failed', 'skipped')


def validate_array_status(data: dict) -> dict:
    """Validate the small, fixed public SnapRAID schema at the SSH boundary."""
    def number(value, maximum=10**12):
        return type(value) in (int, float) and 0 <= value <= maximum and math.isfinite(value)

    def fields(value, allowed):
        if not isinstance(value, dict) or set(value) - set(allowed):
            raise ValueError("Invalid array status fields")

    fields(data, ("updated_at", "jobs", "current_jobs", "coverage", "scan", "smart", "schedule",
                  "failure_reason", "control", "last_cancellation", "integrity", "last_success", "repair",
                  "integrity_history"))
    if 'integrity_history' in data:
        history = data['integrity_history']
        if not isinstance(history, list) or len(history) > INTEGRITY_HISTORY_LIMIT:
            raise ValueError('Invalid SnapRAID error history')
        seen = set()
        last_at = 10**11
        for incident in history:
            fields(incident, ('id', 'at', 'outcome', 'role', 'fixed_at', 'resolved_at', *HISTORY_COUNTS))
            incident_id, at = incident.get('id'), incident.get('at')
            outcome = incident.get('outcome')
            if (not isinstance(incident_id, str) or not re.fullmatch(r'[a-f0-9]{32}', incident_id)
                    or incident_id in seen or not number(at, last_at) or not at
                    or outcome not in HISTORY_OUTCOMES
                    or not isinstance(incident.get('role', ''), str)
                    or not re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', incident.get('role', 'unknown'))
                    or any(type(incident[key]) is not int or not number(incident[key])
                           for key in HISTORY_COUNTS if key in incident)
                    or ('fixed_at' in incident and (outcome != 'repaired' or not incident.get('recovered')))
                    or ('resolved_at' in incident and outcome != 'resolved')
                    or any(not number(incident[key], 10**11) or incident[key] < at
                           for key in ('fixed_at', 'resolved_at') if key in incident)):
                raise ValueError('Invalid SnapRAID error history entry')
            seen.add(incident_id)
            last_at = at
    fields(data.get("last_success", {}), ("sync", "scrub"))
    if any(not number(at) for at in data.get("last_success", {}).values()):
        raise ValueError("Invalid last successful job timestamp")
    if "integrity" in data:
        value = data["integrity"]
        fields(value, ("at", "bad_positions", "registered_at", "parity_levels"))
        count = value.get("bad_positions")
        if not number(value.get("at")) or (count is not None and (type(count) is not int or not number(count))):
            raise ValueError("Invalid bad position observation")
        if "registered_at" in value and not number(value["registered_at"]):
            raise ValueError("Invalid registration observation")
        if "parity_levels" in value and (type(value["parity_levels"]) is not int or not 1 <= value["parity_levels"] <= 6):
            raise ValueError("Invalid parity level count")
    if "repair" in data:
        value = data["repair"]
        fields(value, ("id", "at", "stage", "role", "marked", "repaired", "remaining", "files", "prior_read"))
        if (not isinstance(value.get("id"), str) or not re.fullmatch(r"[a-f0-9]{32}", value["id"])
                or not number(value.get("at"))
                or value.get("stage") not in ("blocked", "assessing", "rereading", "reserved", "verifying", "verified", "resolved")
                or not re.fullmatch(r"[A-Za-z0-9_.-]{0,64}", value.get("role", ""))
                or ("prior_read" in value and type(value["prior_read"]) is not bool)
                or any(type(value[key]) is not int or not number(value[key], 32)
                       for key in ("marked", "repaired", "remaining", "files") if key in value)):
            raise ValueError("Invalid integrity repair observation")
    if not number(data.get("updated_at")):
        raise ValueError("Invalid array status timestamp")
    fields(data.get("jobs", {}), ("sync", "scrub"))
    for result in data.get("jobs", {}).values():
        fields(result, ("status", "at", "seconds"))
        if (result.get("status") not in ("complete", "failed", "cancelled") or not number(result.get("at"))
                or result.get("seconds") is not None and not number(result["seconds"])):
            raise ValueError("Invalid array job result")
    fields(data.get("current_jobs", {}), ("sync", "scrub"))
    if any(phase not in ("pending", "running", "complete", "failed", "cancelled")
           for phase in data.get("current_jobs", {}).values()):
        raise ValueError("Invalid array job phase")
    if "coverage" in data:
        value = data["coverage"]
        fields(value, ("at", "unscrubbed_percent", "oldest_days"))
        if not number(value.get("at")) or (value.get("unscrubbed_percent") is not None
                and not number(value["unscrubbed_percent"], 100)):
            raise ValueError("Invalid array coverage")
        if "oldest_days" in value and (type(value["oldest_days"]) is not int
                                       or not number(value["oldest_days"], 10**7 - 1)):
            raise ValueError("Invalid oldest scrub age")
    if "scan" in data:
        from torrent_guard_array import DIFF_KEYS
        value = data["scan"]
        fields(value, ("at", "counts"))
        fields(value.get("counts"), DIFF_KEYS)
        if not number(value.get("at")) or any(type(n) is not int or not number(n) for n in value["counts"].values()):
            raise ValueError("Invalid pre-sync scan")
    if "smart" in data:
        value = data["smart"]
        fields(value, ("at", "complete", "drives"))
        if (not number(value.get("at")) or type(value.get("complete")) is not bool
                or not isinstance(value.get("drives"), list) or len(value["drives"]) > 64):
            raise ValueError("Invalid array SMART report")
        for drive in value["drives"]:
            fields(drive, ("name", "status", "temperature_c"))
            if (not isinstance(drive.get("name"), str)
                    or not re.fullmatch(r"[A-Za-z0-9_.+, -]{1,256}", drive["name"])
                    or drive.get("status") not in ("good", "warning", "bad", "unknown")):
                raise ValueError("Invalid array drive status")
            if "temperature_c" in drive and (type(drive["temperature_c"]) is not int
                                              or not number(drive["temperature_c"], 300)):
                raise ValueError("Invalid array drive temperature")
    if "schedule" in data:
        validate_schedule_status(data["schedule"])
    if 'control' in data:
        from maintenance_cancel import validate_control
        validate_control(data['control'])
    if 'last_cancellation' in data:
        value = data['last_cancellation']
        fields(value, ('date', 'at'))
        if (not isinstance(value.get('date'), str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value['date'])
                or not number(value.get('at'))):
            raise ValueError('Invalid cancellation summary')
    if "failure_reason" in data:
        reason = data["failure_reason"]
        if not isinstance(reason, str) or len(reason) > 600 or not reason.isprintable() or "/" in reason or "\\" in reason:
            raise ValueError("Invalid maintenance failure reason")
    if len(json.dumps(data).encode()) > ARRAY_STATUS_LIMIT:
        raise ValueError("Oversized array status")
    return data


def integrity_history(records: list[dict]) -> list[dict]:
    """Project recent recorded errors without file tokens, paths or raw diagnostics."""
    history = []
    for record in sorted(records, key=lambda item: item['at'], reverse=True)[:INTEGRITY_HISTORY_LIMIT]:
        stage = record['stage']
        if stage == 'verified':
            repaired = record.get('repaired')
            outcome = ('repaired' if type(repaired) is int and repaired > 0
                       else 'reread' if repaired == 0 and record.get('prior_read') else 'unverified')
        elif stage == 'resolved':
            outcome = 'resolved'
        elif record.get('reread_cleared'):
            outcome = 'reread'
        elif stage == 'verifying':
            outcome = 'unverified' if record.get('repair_failed') else 'verifying'
        elif record.get('fix_attempted') and record.get('repair_failed'):
            outcome = 'fix_failed'
        elif stage == 'reserved' and record.get('fix_attempted') is not False:
            outcome = 'fix_reserved'
        elif stage in ('assessing', 'rereading') and not record.get('repair_failed'):
            outcome = 'assessing'
        else:
            outcome = 'skipped'
        row = {'id': record['id'], 'at': record['at'], 'outcome': outcome}
        role = record.get('role')
        if isinstance(role, str) and re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', role):
            row['role'] = role
        counts = {'bad_positions': record.get('bad_position_count') or len(record.get('positions', [])) or None,
                  'unrecoverable': record.get('unrecoverable_errors'),
                  'recovered': record.get('repaired', record.get('fix_recovered')),
                  'remaining': record.get('remaining', record.get('bad_positions_after_scrub'))}
        for kind in ('data', 'io', 'file'):
            counts[kind] = record.get('scrub_errors', {}).get(kind)
            counts['verify_' + kind] = record.get('verification_errors', {}).get(kind)
        row.update({key: count for key, count in counts.items() if type(count) is int and 0 <= count <= 10**12})
        timestamp = {'repaired': ('fixed_at', 'verified_at'), 'resolved': ('resolved_at', 'resolved_at')}.get(outcome)
        if timestamp:
            label, key = timestamp
            at = record.get(key)
            if type(at) in (int, float) and record['at'] <= at <= 10**11:
                row[label] = at
        history.append(row)
    return history


def array_snapshot(state: dict, *, history: list[dict] | None = None) -> dict:
    """Project cached private observations without paths, serials or diagnostics.

    Retain each job's last outcome independently, so a sync-only session cannot
    erase the previous scrub. Publication timestamps never refresh sample dates.
    """
    result = json.loads(json.dumps(state.get("snapraid_status", {})))
    result.pop("failure_reason", None)
    failure = state.get("job_failure", {})
    if state.get("active") and isinstance(failure, dict) and failure.get("reason"):
        result["failure_reason"] = re.sub(r"/[^\s]*", "[local path]", failure["reason"])[:600]
    from maintenance_cancel import control_status
    if state.get('role') == 'omv':
        result['control'] = control_status(state)
    if state.get('last_cancellation'):
        result['last_cancellation'] = state['last_cancellation']
    result["updated_at"] = time.time()
    if "schedule_status" in state:
        result["schedule"] = state["schedule_status"]
    jobs = result.setdefault("jobs", {})
    for job, latest in jobs.items():
        if latest["status"] == "complete":
            result.setdefault("last_success", {})[job] = latest["at"]
    result["current_jobs"] = {job: phase for job, phase in state.get("jobs", {}).items()
                              if job in ("sync", "scrub") and not state.get("backup_only")}
    for job, phase in result["current_jobs"].items():
        if phase in ("complete", "failed", "cancelled"):
            # A result belongs to this session, even when its phase matches yesterday.
            at = state.setdefault("array_result_at", {}).setdefault(job, time.time())
            seconds = None if phase == "cancelled" else state.get("job_observed_seconds", {}).get(job)
            if seconds is None and phase == "complete":
                seconds = state.get("job_elapsed_seconds", {}).get(job)
            jobs[job] = {"status": phase, "at": at, "seconds": seconds}
            if phase == "complete":
                result.setdefault("last_success", {})[job] = at
    if isinstance(state.get("array_integrity"), dict):
        result["integrity"] = state["array_integrity"]
    if isinstance(state.get("integrity_repair"), dict):
        record = state["integrity_repair"]
        result["repair"] = {key: record[key] for key in
                            ("id", "at", "stage", "role", "repaired", "remaining", "files", "prior_read") if key in record}
        if record.get("positions"):
            result["repair"]["marked"] = len(record["positions"])
    if isinstance(state.get("array_coverage"), dict):
        result["coverage"] = state["array_coverage"]
    gate = state.get("pre_sync")
    if isinstance(gate, dict) and isinstance(gate.get("counts"), dict):
        result["scan"] = {"at": state.setdefault("array_scan_at", time.time()), "counts": gate["counts"]}
    report = state.get("smart_report")
    if isinstance(report, dict):
        samples = report.get("samples", [])
        drives = {}
        temperatures = {}
        if not report.get("complete"):
            drives.update({row["name"]: "unknown" for row in result.get("smart", {}).get("drives", [])})
        for roles in report.get("drive_roles", []):
            drives[",".join(roles)] = "unknown"
        for sample in samples:
            name = ",".join(sample["roles"])
            drives[name] = ("bad" if sample.get("critical") else "unknown" if not report.get("complete")
                            else "warning" if sample.get("warnings") else "good")
            temperature = sample.get("metrics", {}).get("temperature")
            if type(temperature) is int and 0 <= temperature <= 300:
                temperatures[name] = temperature
        result["smart"] = {"at": report["at"], "complete": report["complete"],
                           "drives": [{"name": name, "status": status,
                                       **({"temperature_c": temperatures[name]} if name in temperatures else {})}
                                      for name, status in sorted(drives.items())]}
    if history is not None:
        result['integrity_history'] = history.copy()
        # Preserve existing health/status fields and drop only the oldest rows
        # if their combined snapshot would exceed the existing wire limit.
        while result['integrity_history'] and len(json.dumps(result).encode()) > ARRAY_STATUS_LIMIT:
            result['integrity_history'].pop()
        if len(json.dumps(result).encode()) > ARRAY_STATUS_LIMIT:
            result.pop('integrity_history')
    return validate_array_status(result)


def atomic_json(path: Path, data: dict, mode: int) -> None:
    """Publish durable JSON using an exclusive temporary file and atomic replace."""
    # Anchor writes to the opened directory; never follow a destination symlink.
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    name = ".maintenance-" + os.urandom(16).hex()
    try:
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     mode, dir_fd=directory)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path.name, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        try:
            os.unlink(name, dir_fd=directory)
        except FileNotFoundError:
            pass
        os.close(directory)


class MaintenanceError(RuntimeError):
    """An unsafe or failed operation that must keep maintenance active."""


class ArrayHold(MaintenanceError):
    """An array precheck/health incident requiring explicit operator recovery."""


@dataclass(frozen=True)
class DeferredScrub:
    """A bundled pre-scrub diff prevented launch after a successful sync."""

    report: dict


def valid_scrub_deferral(state: dict, report: dict | None) -> bool:
    """Validate live or saved skip evidence independently of the guarded engine."""
    from torrent_guard_array import CommandResult, DIFF_LIMIT_KEYS, evaluate_pre_sync

    percent = state.get("diff_max_changed_percent")
    config = state.get("array_config_path")
    if (state.get("role") != "omv" or state.get("array_checks_v1") is not True
            or state["jobs"].get("sync") != "complete" or state.get("backup_only")
            or not isinstance(state.get("pre_sync"), dict) or state["pre_sync"].get("passed") is not True
            or state.get("scrub_result_pending") or state.get("scrub_policy_pending")
            or type(percent) is not int or not 1 <= percent <= 100
            or not isinstance(config, str) or not config
            or not isinstance(report, dict) or report.get("state") != "diff"
            or report.get("config") != config or not isinstance(report.get("limits"), dict)
            or set(report["limits"]) != set(DIFF_LIMIT_KEYS)):
        return False
    # Reuse the coordinator's count, configuration and percentage validation.
    result = CommandResult(0, "TG_DIFF_V1 " + json.dumps(report), True)
    return evaluate_pre_sync(result, percent, config)["passed"]


def startup_boot_id() -> str:
    """Bind persisted monotonic startup deadlines to this Linux boot."""
    boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    if not re.fullmatch(r'[0-9a-f-]{36}', boot):
        raise MaintenanceError('Cannot verify host boot identity for startup grace')
    return boot


def registered_containers(value=CONTAINERS) -> tuple[str, ...]:
    """Accept only the two established writers and optional enrolled Lidarr.

    The private registration cannot grant arbitrary Docker control. Saved active
    sessions retain their original writer set across helper upgrades.
    """
    if not isinstance(value, (list, tuple)) or tuple(value) not in (
            CONTAINERS, CONTAINERS + (OPTIONAL_CONTAINER,)):
        raise ValueError("Invalid maintenance container registration")
    return tuple(value)


class Coordinator:
    """Run saved maintenance jobs while preventing overlapping imports."""

    def __init__(self, directory: Path, status_file: Path, *, container_names=CONTAINERS):
        self.container_names = registered_containers(container_names)
        self.directory = directory
        self.path = directory / "state.json"
        self.status_file = status_file
        self.state = json.loads(self.path.read_text()) if self.path.exists() else None
        if self.state is not None and (
                not isinstance(self.state, dict) or self.state.get("schema") != 1
                or type(self.state.get("active")) is not bool
                or not isinstance(self.state.get("jobs"), dict)
                or not isinstance(self.state.get("containers"), dict)
                or (set(self.state["containers"]) != set() if self.state.get("role") == "omv"
                    else set(self.state["containers"]) not in (set(CONTAINERS), set(CONTAINERS + (OPTIONAL_CONTAINER,))))
                or not isinstance(self.state.get("date"), str)
                or not isinstance(self.state.get("detail"), str)
                or (self.state.get("role") != "docker" and "sync" not in self.state["jobs"])
                or not set(self.state["jobs"]).issubset(set(JOBS) | {"media_backup"})
                or any(phase not in ("pending", "running", "complete", "failed", "cancelled")
                       for phase in self.state["jobs"].values())):
            raise ValueError("Invalid maintenance journal; preserve it for operator recovery")
        if self.state and "scrub_deferred" in self.state and (
                self.state["jobs"].get("scrub") != "cancelled"
                or not valid_scrub_deferral(self.state, self.state["scrub_deferred"])):
            raise ValueError("Invalid deferred scrub evidence; preserve the maintenance journal")
        if self.state and (
                self.state.get('disposition') == 'cancelled' and (
                    self.state['active'] or not isinstance(self.state.get('cancellation'), dict)
                    or self.state['cancellation'].get('phase') != 'complete')
                or not self.state.get('cancellation') and any(
                    phase == 'cancelled' and (job != 'scrub' or 'scrub_deferred' not in self.state)
                    for job, phase in self.state['jobs'].items())):
            raise ValueError('Invalid cancellation journal; preserve it for operator recovery')
        if self.state and 'cancellation' in self.state:
            intent = self.state['cancellation']
            if (not isinstance(intent, dict) or intent.get('phase') not in ('checking', 'restoring', 'complete')
                    or (intent['phase'] == 'complete') == self.state['active']):
                raise ValueError('Cancellation phase conflicts with active maintenance state')

    def save(self) -> None:
        """Save private recovery intent before publishing browser-readable status."""
        atomic_json(self.path, self.state, 0o600)
        atomic_json(self.status_file, {
            "schema": 1, "active": self.state["active"],
            "detail": self.state["detail"],
            "updated_at": time.time(),
            **({'media_backup': self.state['media_backup']} if 'media_backup' in self.state else {}),
            **({'snapraid': self.state['snapraid']} if 'snapraid' in self.state else {}),
        }, 0o644)

    def docker(self, *arguments: str) -> str:
        """Use fixed Docker argv without shell expansion or exposing API secrets."""
        try:
            result = subprocess.run(["docker", *arguments], check=True, text=True,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=150)
            return result.stdout
        except (OSError, subprocess.SubprocessError) as exc:
            raise MaintenanceError("Docker operation failed: " + arguments[0]) from exc

    def inspect(self, name: str) -> dict:
        """Require one known container and explicit running/paused status."""
        try:
            rows = json.loads(self.docker("container", "inspect", name))
            row, = rows
            if (not isinstance(row["Id"], str) or not row["Id"]
                    or any(type(row["State"][key]) is not bool
                           for key in ("Running", "Paused", "Restarting"))):
                raise ValueError("invalid container state")
            if row["State"]["Paused"] or row["State"]["Restarting"]:
                raise MaintenanceError(name + " is paused or restarting; operator review required")
            return row
        except (ValueError, KeyError, TypeError) as exc:
            raise MaintenanceError("Cannot establish container state: " + name) from exc

    def prepare(self, now: datetime, session: str | None = None) -> None:
        """Record original identities, running state and restart policies first."""
        from maintenance_cancel import archive_session
        archive_session(self)
        containers = {}
        for name in self.container_names:
            row = self.inspect(name)
            policy = row["HostConfig"]["RestartPolicy"]
            policy_name = policy["Name"] or "no"
            if policy_name not in ("no", "always", "unless-stopped", "on-failure"):
                raise MaintenanceError("Unsupported restart policy: " + name)
            count = policy.get("MaximumRetryCount", 0)
            if type(count) is not int or count < 0:
                raise MaintenanceError("Invalid restart policy: " + name)
            containers[name] = {"id": row["Id"], "running": row["State"]["Running"],
                                "policy": policy_name + (":" + str(count) if policy_name == "on-failure" and count else "")}
        self.state = {"schema": 1, "date": now.date().isoformat(), "active": True,
                      "containers": containers, "jobs": {"sync": "pending"},
                      "detail": "Preparing maintenance; stopping " + ", ".join(name.title() for name in self.container_names)}
        if now.weekday() == SCRUB_WEEKDAY:
            self.state["jobs"]["scrub"] = "pending"
        if session is not None:
            # Only OMV tracks job execution; the agent owns container recovery.
            self.state.update(role="docker", session=session, jobs={})
        self.save()

    def stop_writers(self) -> None:
        """Disable automatic restarts and verify each saved container is stopped."""
        for name, saved in self.state["containers"].items():
            row = self.inspect(name)
            if row["Id"] != saved["id"]:
                raise MaintenanceError(name + " was replaced during maintenance")
            # Persisted original policies make this restart-safe. Disable restart
            # before stopping so a Docker daemon restart cannot resume imports.
            self.docker("update", "--restart=no", saved["id"])
            if row["State"]["Running"]:
                self.docker("stop", "--timeout=120", saved["id"])
            if self.inspect(name)["State"]["Running"]:
                raise MaintenanceError(name + " did not stop")

    def verify_repair_hold(self) -> None:
        """Attest the active three-writer hold without altering Docker state."""
        expected = set(CONTAINERS + (OPTIONAL_CONTAINER,))
        if (not self.state["active"] or self.state.get("cancellation") or self.state.get("restoring")
                or set(self.container_names) != expected or set(self.state["containers"]) != expected):
            raise MaintenanceError("Repair requires an active hold covering Sonarr, Radarr and Lidarr")
        for name in sorted(expected):
            row = self.inspect(name)
            if (row["Id"] != self.state["containers"][name]["id"] or row["State"]["Running"]
                    or row.get("HostConfig", {}).get("RestartPolicy", {}).get("Name") != "no"):
                raise MaintenanceError(name + " is not verified stopped with restarts disabled")
        os.sync()

    def run_job(self, job: str) -> None:
        """Run the existing script synchronously; failed/interrupted jobs hold apps."""
        path = Path(JOBS[job])
        details = path.lstat()
        if (not stat.S_ISREG(details.st_mode) or details.st_uid != 0
                or details.st_mode & 0o022 or not os.access(path, os.X_OK)):
            raise MaintenanceError("Job must be an executable root-owned, non-writable regular file: " + str(path))
        self.job_start(job)
        # A new execution supersedes its old failure without erasing completed
        # job phases. Only fixed labels/codes are stored, never script output.
        self.state.pop("job_failure", None)
        attempts = self.state.setdefault("job_attempts", {})
        attempts[job] = attempts.get(job, 0) + 1
        # A retry replaces only its own timing; interrupted/legacy executions
        # must never inherit an earlier attempt's completed duration.
        timings = self.state.setdefault("job_elapsed_seconds", {})
        timings.pop(job, None)
        self.state.setdefault("job_observed_seconds", {}).pop(job, None)
        self.state.setdefault("array_result_at", {}).pop(job, None)
        self.state["jobs"][job] = "running"
        self.state["detail"] = "Running SnapRAID " + job
        self.save()
        # Flush prior writes before SnapRAID begins. Its existing guarded script
        # retains responsibility for its own deletion thresholds and sync rules.
        os.sync()
        try:
            environment = self.job_environment(job)
            options = {"env": environment} if environment is not None else {}
            started = time.monotonic()
            result = self.execute_job(path, job, options)
            duration = max(0, int(time.monotonic() - started))
        except OSError as exc:
            self.state["jobs"][job] = "failed"
            self.state["job_failure"] = {"job": job, "kind": "launch", "at": time.time()}
            self.save()
            raise MaintenanceError("Could not execute SnapRAID " + job) from exc
        if isinstance(result, DeferredScrub):
            # Commit the reason and terminal phase together. Never credit a
            # scrub duration, successful observation or catch-up progress.
            self.state["jobs"]["scrub"] = "cancelled"
            self.state["scrub_deferred"] = result.report
            self.state["detail"] = "Sync complete. Scrub cancelled because files changed after sync."
            self.save()
            return
        self.state.setdefault("job_observed_seconds", {})[job] = duration
        self.state["jobs"][job] = "complete" if result.returncode == 0 else "failed"
        if result.returncode:
            self.state["job_failure"] = {"job": job, "kind": "exit", "exit_code": result.returncode,
                                         "at": time.time()}
        if result.returncode == 0:
            timings[job] = duration
            self.job_completed(job)
        self.save()
        if result.returncode:
            raise MaintenanceError(f"SnapRAID {job} exited with status {result.returncode}; review job logs before retrying")

    def execute_job(self, path: Path, job: str, options: dict):
        """Run the configured synchronous job; subclasses may own a bundled workflow."""
        return subprocess.run([str(path)], check=False, **options)

    def job_environment(self, job: str) -> dict | None:
        """Supply explicit job settings; the Docker agent and legacy flow inherit defaults."""
        return None

    def job_start(self, job: str) -> None:
        """Hook for OMV notifications after job validation and hold confirmation."""

    def job_completed(self, job: str) -> None:
        """Hook to journal post-job observation intent before committing success."""

    def plan_scrub(self) -> None:
        """Hook to extend a new OMV session only after its sync succeeds."""

    def observe_scrub(self) -> None:
        """Hook to process saved successful-scrub observation intent."""

    def finish_backup_phase(self) -> None:
        """Extension point; local/legacy sessions have no USB backup phase."""

    def restore(self) -> None:
        """Restore policies and start only previously running, unchanged containers."""
        for name, saved in self.state["containers"].items():
            if self.inspect(name)["Id"] != saved["id"]:
                raise MaintenanceError(name + " was replaced; cannot restore automatically")
        self.state['restoring'] = True
        self.state["detail"] = "SnapRAID jobs finished; restoring " + ", ".join(name.title() for name in self.state["containers"])
        self.save()
        restarted = False
        for name, saved in self.state["containers"].items():
            self.docker("update", "--restart=" + saved["policy"], saved["id"])
            if saved["running"] and not self.inspect(name)["State"]["Running"]:
                self.docker("start", saved["id"])
                restarted = True
            if self.inspect(name)["State"]["Running"] != saved["running"]:
                raise MaintenanceError("Could not restore original running state: " + name)
        self.wait_for_startup(restarted=restarted)
        self.state.pop('restoring', None)
        if self.state.get('cancellation'):
            self.state['cancellation']['phase'] = 'complete'
            self.state['disposition'] = 'cancelled'
            self.state.update(active=False, detail='Maintenance cancelled; original container states restored')
        else:
            self.state.update(active=False, detail="Maintenance complete; original container states restored")
        self.save()
        if self.state.get('disposition') == 'cancelled':
            from maintenance_cancel import archive_session
            archive_session(self)

    def wait_for_startup(self, *, restarted: bool = False) -> None:
        """Keep Guard suspended for a full minute after the last app starts.

        Persist the deadline before waiting. Same-boot retries retain elapsed time;
        new boots, new starts or changed Docker start timestamps require a fresh
        minute. No Arr API is polled to determine readiness during this grace.
        """
        def identities() -> dict:
            """Verify original states and capture Docker's actual start identity."""
            running = {}
            for name, saved in self.state['containers'].items():
                row = self.inspect(name)
                if row['Id'] != saved['id'] or row['State']['Running'] != saved['running']:
                    raise MaintenanceError('Container state changed during startup grace: ' + name)
                if saved['running']:
                    started_at = row['State'].get('StartedAt')
                    if not isinstance(started_at, str) or not 1 <= len(started_at) <= 128:
                        raise MaintenanceError('Cannot verify app start identity: ' + name)
                    running[name] = {'id': row['Id'], 'started_at': started_at}
            return running

        try:
            expected = identities()
            if not expected:
                return  # Both apps were originally stopped; do not start them.
            boot = startup_boot_id()
            now = time.monotonic()
            grace = self.state.get('startup_grace')
            if (restarted or not isinstance(grace, dict) or grace.get('boot') != boot
                    or grace.get('containers') != expected
                    or type(grace.get('deadline')) not in (int, float)
                    or not math.isfinite(grace['deadline'])
                    or not 0 <= grace['deadline'] <= now + APP_STARTUP_GRACE_SECONDS):
                grace = {'boot': boot, 'containers': expected,
                         'deadline': now + APP_STARTUP_GRACE_SECONDS}
                self.state['startup_grace'] = grace
            self.state['detail'] = (f'Media apps restored; waiting {APP_STARTUP_GRACE_SECONDS} seconds '
                                    'before resuming download checks and file processing')
            self.save()  # The public active marker remains true throughout startup.
            while True:
                remaining = grace['deadline'] - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(5, remaining))
                if identities() != expected:
                    raise MaintenanceError('App restarted during startup grace; processing remains suspended')
            if identities() != expected:
                raise MaintenanceError('App restarted before startup grace completed')
        except (MaintenanceError, OSError, ValueError, KeyError, TypeError):
            self.state.pop('startup_grace', None)
            self.state['detail'] = 'App startup verification interrupted; download checks and file processing remain suspended'
            self.save()
            raise

    def jobs_finished(self, *, before_backup: bool = False) -> bool:
        """Only a validated pre-launch deferral can substitute for scrub completion."""
        return all(phase == "complete" or (
            job == "scrub" and phase == "cancelled" and not self.state.get("cancellation")
            and valid_scrub_deferral(self.state, self.state.get("scrub_deferred"))
        ) for job, phase in self.state["jobs"].items() if not (before_backup and job == "media_backup"))

    def tick(self, now: datetime | None = None) -> None:
        """Run the saved job plan sequentially, retaining the hold through overruns."""
        now = (now or datetime.now(ZONE)).astimezone(ZONE)
        if self.state:
            # Repair a publication interrupted after its private journal commit.
            # In particular, a completed session must not leave Guard held by
            # an old active marker forever after a transient status write error.
            self.save()
            if self.state['active'] and self.state.get('restoring'):
                if not self.jobs_finished():
                    raise MaintenanceError('Restoration intent conflicts with unfinished maintenance jobs')
                self.restore()
                return
        if not self.state or not self.state["active"]:
            if (now.hour * 60 + now.minute < MAINTENANCE_START_MINUTE
                    or now.hour * 60 + now.minute >= SESSION_START_CUTOFF_MINUTE
                    or self.state and self.state.get("cancel_resume_date", "") > now.date().isoformat()
                    or self.state and (self.state.get("last_daily_date") if self.state.get("backup_only") else self.state["date"]) == now.date().isoformat()):
                return
            self.prepare(now)
        self.stop_writers()
        jobs = self.state["jobs"]
        if any(value in ("running", "failed") for value in jobs.values()):
            raise MaintenanceError("SnapRAID job failed or was interrupted; confirm jobs have stopped before retrying")
        old_date = self.state["date"] != now.date().isoformat()
        if jobs["sync"] == "pending" and (old_date or now.hour * 60 + now.minute >= SYNC_START_MINUTE):
            self.run_job("sync")
        if jobs["sync"] == "complete":
            self.plan_scrub()
        # The persisted plan belongs to the session's start date. A Monday
        # scrub follows successful sync in this same tick, even after an overrun
        # into another day. Existing journal plans remain intact across upgrades.
        if jobs.get("scrub") == "pending" and jobs["sync"] == "complete":
            self.run_job("scrub")
        self.observe_scrub()
        self.finish_backup_phase()
        if self.jobs_finished():
            self.restore()
        else:
            self.state["detail"] = "Maintenance active; waiting for 02:01 sync"
            self.save()


def root_config(path: Path) -> dict:
    """Read an operator-owned configuration without accepting writable links."""
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise MaintenanceError("Configuration must be a root-owned, non-writable regular file: " + str(path))
    data = json.loads(path.read_text())
    if not isinstance(data, dict):
        raise MaintenanceError("Configuration must be a JSON object")
    if data.get("pushover") and info.st_mode & 0o077:
        raise MaintenanceError("Pushover configuration must be private (mode 0600)")
    return data


def private_directory(path: Path) -> None:
    """Require private root-owned journals on either host."""
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
        raise MaintenanceError("State directory must be root-owned, mode 0700, without symlinks")


def usb_viewers_active(directory: Path) -> bool:
    """Read an expiring UI-demand hint; it never authorizes array/backup work."""
    try:
        fd = os.open(directory / USB_VIEW_LEASE_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return False
            raw = stream.read(513)
        if len(raw) > 512:
            return False
        lease = json.loads(raw)
        if not isinstance(lease, dict) or set(lease) != {'updated_at', 'expires_at'}:
            return False
        if any(type(lease[key]) not in (int, float) or not math.isfinite(lease[key]) for key in lease):
            return False
        now = time.time()
        return (0 <= now - lease['updated_at'] <= USB_VIEW_LEASE_SECONDS
                and now < lease['expires_at'] <= lease['updated_at'] + USB_VIEW_LEASE_SECONDS)
    except (OSError, ValueError, TypeError, RecursionError):
        return False


def cache_usb_display(config: dict, cached: dict, observed: dict, directory: Path) -> dict:
    """Retain known UI values per field without changing raw power/safety evidence.

    The observer owns this private cache under its independent lock. Bind it to
    the registered USB identity; failed/unknown readings never advance known times.
    """
    from media_backup_power import binding
    path = directory / 'last-known.json'
    expected = binding(config)
    known = {}
    if path.exists():
        try:
            previous = root_config(path)
            if previous.get('binding') == expected and isinstance(previous.get('last_known'), dict):
                known = previous['last_known']
        except (MaintenanceError, OSError, ValueError, TypeError):
            LOG.warning('USB display cache unreadable; only verified observations will replace it')
    clean = {}
    for key, timestamp in (('power_state', 'power_observed_at'), ('mounted', 'mount_observed_at')):
        def valid(value):
            return value in ('active', 'idle', 'standby') if key == 'power_state' else type(value) is bool
        at = known.get(timestamp)
        if valid(known.get(key)) and type(at) in (int, float) and math.isfinite(at) and 0 <= at <= 10**12:
            clean.update({key: known[key], timestamp: at})
        elif valid(cached.get(key)):
            # Legacy lifecycle records supply a last value but not a live query
            # timestamp. Show them as cached, never as a fresh observation.
            clean.update({key: cached[key], timestamp: 0})
        at = observed.get('observed_at')
        verified = observed.get('connected') is True or (key == 'mounted' and observed.get(key) is False)
        if (verified and valid(observed.get(key)) and type(at) in (int, float)
                and math.isfinite(at) and 0 < at <= 10**12):
            clean.update({key: observed[key], timestamp: at})
    try:
        atomic_json(path, {'binding': expected, 'last_known': clean}, 0o600)
    except OSError:
        LOG.warning('USB display cache could not be persisted; current telemetry remains available')
    return clean


def observe_backup(settings: dict, state_directory: Path,
                   directory: Path = USB_STATUS_DIRECTORY) -> None:
    """Publish independent, bounded USB telemetry even during a long array job.

    The nonce acknowledges delivery only. This channel cannot control containers,
    modify recovery state or certify restoration, and needs no existing session.
    """
    from media_backup_control import configuration, snapshot, validate_public_status
    from media_backup_power import idle_watch_enabled, live_observation, watch_idle_usb
    from media_backup_common import ACTIVE_LOCK_FDS, STATE
    import base64
    private_directory(directory)
    fd = os.open(directory / 'lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'r+') as lock:
        info = os.fstat(lock.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
            raise MaintenanceError('USB observation lock must be private and root-owned')
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        configured = configuration(settings.get('media_backup')) if settings.get('media_backup') else None
        continual = configured is not None and idle_watch_enabled(configured)
        if not continual:
            nonce = uuid.uuid4().hex
            reply = subprocess.run(ssh_command(settings, 'backup_interest ' + nonce), check=True, text=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
            interest = json.loads(reply.stdout)
            if (not isinstance(interest, dict) or set(interest) != {'ok', 'session', 'watching'}
                    or interest['ok'] is not True or interest['session'] != nonce
                    or type(interest['watching']) is not bool):
                raise MaintenanceError('USB viewer status was not acknowledged')
            if not interest['watching']:
                return
        attempt_path = directory / 'last-attempt.json'
        now = time.time()
        if attempt_path.exists():
            attempted = root_config(attempt_path).get('attempted_at')
            if type(attempted) not in (int, float) or not math.isfinite(attempted):
                raise MaintenanceError('Invalid USB observation attempt time')
            if int(now // 60) == int(attempted // 60):
                return
        atomic_json(attempt_path, {'attempted_at': now}, 0o600)
        path = state_directory / 'state.json'
        state = root_config(path) if os.path.lexists(path) else {}
        config = (state['media_backup_config'] if state.get('active') and 'media_backup_config' in state
                  else configured or configuration(settings.get('media_backup')))
        observed = {}
        events = None
        if config.get('enabled'):
            ACTIVE_LOCK_FDS.add(lock.fileno())
            try:
                observed = live_observation(config)
                if continual and idle_watch_enabled(config):
                    private_directory(state_directory)
                    private_directory(STATE)
                    observed, events = watch_idle_usb(config, observed, state, state_directory,
                                                      STATE / 'idle-watch.json')
            finally:
                ACTIVE_LOCK_FDS.discard(lock.fileno())
        public = snapshot(config, state)
        public['idle_watch_enabled'] = continual
        if events is not None:
            public['idle_watch_events'] = events
        known = cache_usb_display(config, public['power_management'], observed, directory)
        public['power_management'].update(observed, last_known=known)
        public = validate_public_status(public)
        payload = json.dumps(public, separators=(',', ':'), allow_nan=False).encode()
        if len(payload) > 65536:
            raise MaintenanceError('USB status exceeds publication bound')
        nonce = uuid.uuid4().hex
        request = 'backup_observation:' + base64.urlsafe_b64encode(payload).decode() + ' ' + nonce
        reply = subprocess.run(ssh_command(settings, request), check=True, text=True,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=25)
        acknowledgement = json.loads(reply.stdout)
        if acknowledgement != {'ok': True, 'session': nonce, 'telemetry': True}:
            raise MaintenanceError('USB status publication was not acknowledged')


def watch_array(settings: dict, directory: Path = WATCH_DIRECTORY) -> None:
    """Independently check array accessibility and journal each alert before sending.

    This lock and journal are separate from maintenance, so long jobs, paused
    schedules and failure holds never suppress drive observations. No result
    can start/stop jobs or containers, clear holds, or authorize restoration.
    """
    private_directory(directory)
    descriptor = os.open(directory / 'lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, 'r+') as lock:
        info = os.fstat(lock.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise MaintenanceError('Array monitor lock must be private and root-owned')
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            LOG.warning('Array monitor probe is still running; another worker was not launched')
            return
        path = directory / 'state.json'
        state = root_config(path) if os.path.lexists(path) else {'schema': 1, 'inventory': [], 'incidents': {}}
        if path.exists() and path.stat().st_mode & 0o077:
            raise MaintenanceError('Array monitor journal must be private')
        if (state.get('schema') != 1 or not isinstance(state.get('inventory'), list)
                or len(state['inventory']) > 32 or not isinstance(state.get('incidents'), dict)
                or len(state['incidents']) > 33
                or any(not isinstance(row, dict) or set(row) != {'key', 'label', 'path', 'uuid', 'target'}
                       or any(not isinstance(value, str) or not 1 <= len(value) <= 4096
                              for value in row.values()) for row in state['inventory'])
                or any(not isinstance(key, str) or not isinstance(row, dict)
                       or set(row) != {'label', 'reason', 'attempted'}
                       or not isinstance(row['label'], str) or not isinstance(row['reason'], str)
                       or type(row['attempted']) is not bool for key, row in state['incidents'].items())):
            raise MaintenanceError('Array monitor journal is invalid; preserve it for review')
        try:
            keys = pushover_keys(settings.get('pushover', {}))
        except (ValueError, AttributeError):
            LOG.warning('Invalid Pushover credentials; array monitoring continues without alerts')
            keys = ('', '')
        expected = settings.get('snapraid_config', '')
        if not isinstance(expected, str) or expected and not Path(expected).is_absolute():
            raise MaintenanceError('Array monitor requires an absolute SnapRAID configuration path')
        result = bounded_array_probe(state['inventory'], expected)
        incidents = state['incidents']
        deliveries = []
        for issue in result['issues']:
            key = issue['key']
            if key not in incidents:
                incidents[key] = {name: issue[name] for name in ('label', 'reason')}
                incidents[key]['attempted'] = False
                LOG.error('Array accessibility: %s: %s', issue['label'], issue['reason'])
            if keys[0] and not incidents[key]['attempted']:
                incidents[key]['attempted'] = True
                title = ('CRITICAL: SnapRAID accessibility check unavailable' if key == 'monitor'
                         else 'CRITICAL: SnapRAID array inaccessible')
                deliveries.append((title,
                                   issue['label'], 1))
        recovered = set(result['healthy'])
        if result['complete']:
            recovered.add('monitor')
        for key in sorted(recovered & incidents.keys()):
            old = incidents.pop(key)
            LOG.info('Array accessibility recovered: %s', old['label'])
            if keys[0] and old['attempted']:
                deliveries.append(('SnapRAID array accessibility recovered',
                                   old['label'], 0))
        if result['complete']:
            for key in set(incidents) - recovered:
                # A root-authorized config edit removed this role. Removal is
                # not evidence of recovery; do not announce it as recovered.
                LOG.info('Array monitor role removed from configuration: %s', incidents[key]['label'])
                incidents.pop(key)
        state.update(inventory=result['inventory'], checked_at=time.time())
        # Never send an event that has not been durably claimed. As with routine
        # maintenance alerts, uncertain/failed delivery is not automatically retried.
        atomic_json(path, state, 0o600)
        for title, priority in sorted({(title, priority) for title, _label, priority in deliveries},
                                      key=lambda row: -row[1]):
            group = [label for event, label, level in deliveries if (event, level) == (title, priority)]
            # Batch large outages so up to 32 drives do not create 32 bounded
            # HTTPS waits and delay the next minute's observation.
            suffix = ('\nInspect OMV drive/mount status and /var/lib/torrent-guard-array-watch/state.json '
                      'for recorded reasons. Monitoring only alerts; maintenance checks remain active.'
                      if priority else '\nAccessibility checks now pass. This does not certify media integrity '
                      'or clear maintenance review holds.')
            message = 'Affected: '
            for label in group:
                if len(message) + len(label) + len(suffix) + 2 > 1024:
                    send_pushover(*keys, title, message.rstrip(', ') + suffix, priority=priority)
                    message = 'Affected: '
                message += label + ', '
            send_pushover(*keys, title, message.rstrip(', ') + suffix, priority=priority)


class RemoteCoordinator(Coordinator):
    """Schedule OMV sync and automatic scrub catch-up through a restricted agent."""

    def __init__(self, directory: Path, connection: dict):
        super().__init__(directory, DEFAULT_STATUS)
        if self.state and self.state.get("role") != "omv":
            raise MaintenanceError("This is not an OMV journal; do not move Docker-host recovery state here")
        self.connection = connection
        self._tick_time: datetime | None = None
        from media_backup_control import configuration
        self.backup_settings = configuration(connection.get('media_backup'))
        self.status_snapshot: SnapraidStatus | None = None
        settings = connection.get("pushover", {})
        try:
            if not isinstance(settings, dict):
                raise ValueError("Pushover configuration must be an object")
            self.notification_keys = pushover_keys(settings)
        except ValueError:
            LOG.warning("Invalid Pushover credentials; notifications disabled; maintenance continues")
            self.notification_keys = ("", "")
        host, user = connection.get("host", ""), connection.get("user", "guard-maintenance")
        port = connection.get("port", 22)
        if (not isinstance(host, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]*", host)
                or not isinstance(user, str) or not re.fullmatch(r"[a-z_][a-z0-9_-]*", user)
                or type(port) is not int or not 1 <= port <= 65535):
            raise MaintenanceError("Configure a valid Docker host, SSH user and port")
        self.snapraid_config = connection.get("snapraid_config", "")
        if not isinstance(self.snapraid_config, str) or (self.snapraid_config and not Path(self.snapraid_config).is_absolute()):
            LOG.warning("Invalid SnapRAID status configuration; using default configuration")
            self.snapraid_config = ""
        self.snapraid_status_timeout = connection.get("snapraid_status_timeout_seconds", 120)
        self.automatic_snapraid_repair = connection.get("automatic_snapraid_repair", True)
        self.snapraid_repair_exclusive_writers = connection.get("snapraid_repair_exclusive_writers", False)
        if any(type(value) is not bool for value in
               (self.automatic_snapraid_repair, self.snapraid_repair_exclusive_writers)):
            raise MaintenanceError("SnapRAID repair settings must be booleans")
        if type(self.snapraid_status_timeout) is not int or not 10 <= self.snapraid_status_timeout <= 600:
            LOG.warning("Invalid SnapRAID status timeout; using 120 seconds (allowed: 10-600)")
            self.snapraid_status_timeout = 120
        start = connection.get("scrub_catchup_start_percent", 20)
        stop = connection.get("scrub_catchup_stop_percent", 5)
        if type(start) is not int or type(stop) is not int or not 0 <= stop < start <= 100:
            raise MaintenanceError("Scrub thresholds must be integers with 0 <= stop < start <= 100")
        self.scrub_thresholds = {"start": start, "stop": stop}
        self.array_directory = directory.parent / (directory.name + "-array")
        self.diff_percent = connection.get("diff_max_changed_percent", 5)
        self.diff_timeout = connection.get("pre_sync_timeout_seconds", 900)
        self.smart_timeout = connection.get("smart_timeout_seconds", 30)
        for value, lower, upper, label in ((self.diff_percent, 1, 100, "diff percentage"),
                                           (self.diff_timeout, 30, 7200, "pre-sync timeout"),
                                           (self.smart_timeout, 5, 120, "SMART timeout")):
            if type(value) is not int or not lower <= value <= upper:
                raise MaintenanceError(f"Configure an integer {label} between {lower} and {upper}")
        for name in ("identity_file", "known_hosts_file"):
            value = connection.get(name)
            if not isinstance(value, str) or not Path(value).is_absolute():
                raise MaintenanceError("Configure an absolute SSH " + name)

    def notify(self, event: str, title: str, message: str, *, status: bool = False, priority: int = 0) -> None:
        """Attempt each event once per durable session without blocking recovery.

        Record intent first: a crash or uncertain HTTP response must not produce
        repeated alerts on every cron tick. Delivery is best effort, not a job
        prerequisite. Notification bookkeeping failures are isolated too.
        """
        token, user = self.notification_keys
        if not token or not self.state:
            return
        events = self.state.setdefault("notification_events", [])
        if event in events:
            return
        events.append(event)
        try:
            self.save()
        except (OSError, ValueError):
            LOG.warning("Could not record Pushover event; notification skipped; maintenance continues")
            return
        if status:
            summary = (self.status_snapshot.summary() if self.status_snapshot is not None else
                       snapraid_status(self.status_config(), self.snapraid_status_timeout))
            budget = max(0, 1024 - len(message) - 2)
            if len(summary) > budget:
                # Retain the status header/exit code and final summary rather
                # than truncating the useful ending behind recovery guidance.
                header, separator, tail = summary.partition("\n")
                if tail.startswith("The oldest block was scrubbed"):
                    oldest, newline, rest = tail.partition("\n")
                    if newline and budget > len(header) + len(oldest) + 6:
                        header += "\n" + oldest
                        tail = rest
                if separator and budget > len(header) + 5:
                    summary = header + "\n...\n" + tail[-(budget - len(header) - 5):]
                else:
                    summary = summary[:budget]
            message += "\n\n" + summary
        if priority:
            send_pushover(token, user, title, message, priority=priority)
        else:
            send_pushover(token, user, title, message)

    def completion_times(self, *jobs: str) -> str:
        """Append saved successful-job timings; never guess legacy durations."""
        timings = self.state.get("job_elapsed_seconds", {})
        return "".join(f"\n{job.title()} Time: {elapsed_time(timings[job])}"
                       for job in jobs if self.state["jobs"].get(job) == "complete"
                       and type(timings.get(job)) is int and timings[job] >= 0)

    def job_start(self, job: str) -> None:
        """Announce sync, or its successful transition into the planned scrub."""
        if job == "sync":
            self.notify("sync_start", "SnapRAID sync starting",
                        "Sonarr and Radarr are stopped. SnapRAID sync is starting.\n"
                        + diff_summary((self.state.get("pre_sync") or {}).get("counts")))
        else:
            kind = "Daily catch-up" if self.state.get("scrub_reason") == "catchup" else "Weekly"
            bundled = getattr(self, "_guarded_workflow", None) is not None
            plan = ""
            if bundled:
                plan = ("Only data awaiting verification since sync. " if self.new_only_scrub()
                        else "Using the registered percentage and age limit. ")
            title = "SnapRAID sync complete; checking for changes" if bundled else "SnapRAID sync complete; scrub starting"
            action = "scrub checks are starting" if bundled else "scrub is starting"
            self.notify("scrub_start", title,
                        f"Sync completed successfully. {kind} {action}. {plan}"
                        "Sonarr and Radarr remain stopped.\n" + self.state.get("scrub_policy_detail", "")
                        + self.completion_times("sync"), status=True)

    def notify_complete(self) -> None:
        """Report completion only after the remote restoration acknowledgement."""
        if "scrub_deferred" in self.state:
            work = ("Sync completed successfully. Scrub cancelled because files changed after sync. "
                    "Changes will wait for the next scheduled sync.\n"
                    + diff_summary(self.state["scrub_deferred"]["counts"]))
        else:
            work = "Media backup session" if self.state.get("backup_only") else "Sync"
            if "scrub" in self.state["jobs"]:
                work += " and " + ("catch-up" if self.state.get("scrub_reason") == "catchup" else "weekly") + " scrub"
            work += " completed successfully."
        self.notify("complete", "Maintenance complete" if self.state.get("backup_only") else "SnapRAID maintenance complete",
                    work + " Sonarr and Radarr were restored "
                    "to their original running states (previously running apps restarted).\n"
                    + self.state.get("scrub_policy_detail", "")
                    + self.completion_times("sync", "scrub", "media_backup")
                    + (("\nIntegrity repair: " + self.integrity_summary()) if not self.state.get("backup_only") else "")
                    + (("\nUSB verification: " if self.state.get('operation') == 'verify' else "\nUSB backup: ") + self.state['backup_result'] if 'backup_result' in self.state else "")
                    + ("\nProduction array: healthy after required checks" if 'media_backup' in self.state['jobs'] and self.state.get('array_checks_v1') else "")
                    + ("\nTotal maintenance: " + elapsed_time(max(0, int(time.time()-self.state['started_at']))) if 'media_backup' in self.state['jobs'] and 'started_at' in self.state else ""), status=True)
        self.notify_policy_notices()

    def notify_policy_notices(self) -> None:
        """Publish policy issues after restoration without changing job outcomes."""
        if self.state.get("scrub_status_notice"):
            self.notify("scrub_status", "SnapRAID scrub coverage unavailable",
                        "Automatic catch-up could not verify coverage. Saved mode is unchanged; "
                        "no extra scrub was authorized by the failed reading. Weekly scheduling remains. "
                        "Check OMV SnapRAID status and its configured deadline.")
        if self.state.get("scrub_stalled_notice"):
            self.notify("scrub_stalled", "SnapRAID catch-up needs attention",
                        "Three successful scrubs showed no measurable backlog decrease. "
                        "Daily catch-up remains active. Check the scrub plan and OMV logs.")

    def coverage(self, job: str | None = None) -> int | None:
        """Reuse this invocation's verified post-job status; restarts read fresh."""
        observed = getattr(self, "_guarded_observations", {}).pop(job, None)
        self.status_snapshot = observed or read_snapraid_status(self.status_config(), self.snapraid_status_timeout)
        percent = self.status_snapshot.unscrubbed_percent()
        observed_at = time.time()
        self.state["array_coverage"] = {"at": observed_at, "unscrubbed_percent": percent}
        oldest_days = self.status_snapshot.oldest_scrub_days()
        if oldest_days is not None:
            self.state["array_coverage"]["oldest_days"] = oldest_days
        self.state["array_integrity"] = {
            **self.state.get("snapraid_status", {}).get("integrity", {}),
            **self.state.get("array_integrity", {}), "at": observed_at,
            "bad_positions": self.status_snapshot.bad_position_count(),
        }
        policy = self.state["scrub_policy"]
        problem = percent is None
        new_problem = problem and not policy.get("status_problem", False)
        self.state["scrub_status_notice"] = problem and (new_problem or self.state.get("scrub_status_notice", False))
        if new_problem:
            LOG.warning("Scrub coverage unavailable; automatic catch-up state preserved; weekly plan retained")
        policy["status_problem"] = problem
        return percent

    def update_scrub_mode(self, percent: int) -> str:
        """Apply hysteresis to reliable coverage without changing any live job phases."""
        policy = self.state["scrub_policy"]
        limits = self.state["scrub_thresholds"]
        old = policy["active"]
        if percent > limits["start"]:
            policy["active"] = True
        elif percent <= limits["stop"]:
            policy["active"] = False
        policy["last_percent"] = percent
        if not old and policy["active"]:
            return f"Daily catch-up started: {percent}% unscrubbed (trigger >{limits['start']}%)."
        if old and not policy["active"]:
            policy.update(stalled_runs=0, stalled_alerted=False)
            return f"Catch-up complete: {percent}% unscrubbed; returning to weekly Monday scrubs."
        return f"{percent}% unscrubbed; " + ("daily catch-up continues." if policy["active"] else "weekly Monday scrubs.")

    def new_only_scrub(self) -> bool:
        """Only extra scrubs in newly prepared sessions can change the registered plan."""
        return self.state.get("scrub_reason") == "catchup" and self.state.get("catchup_plan") == "new"

    def plan_scrub(self) -> None:
        """Freeze a new session's extra scrub once, following a successful sync."""
        if not self.state.get("scrub_policy_pending"):
            return  # Preserve plans from older releases and completed decisions.
        percent = self.coverage("sync")
        if percent is not None:
            self.state["scrub_before_percent"] = percent
            self.state["scrub_policy_detail"] = self.update_scrub_mode(percent)
            # Monday already owns its weekly scrub, even after an overrun.
            if self.state["scrub_policy"]["active"] and "scrub" not in self.state["jobs"]:
                self.state["jobs"]["scrub"] = "pending"
                self.state["scrub_reason"] = "catchup"
        else:
            self.state["scrub_policy_detail"] = "Coverage unavailable; saved catch-up mode unchanged."
        self.state["scrub_policy_pending"] = False
        self.save()  # Policy decision and extended plan commit together before launch.

    def job_completed(self, job: str) -> None:
        """Commit observation intent with success so a restart never reruns the scrub."""
        if job == "scrub" and "scrub_policy" in self.state:
            self.state["scrub_result_pending"] = True

    def observe_scrub(self) -> None:
        """Record one post-scrub result, progress and persistent stalled incidents."""
        if not self.state.get("scrub_result_pending"):
            return
        percent = self.coverage("scrub")
        policy = self.state["scrub_policy"]
        if percent is not None:
            before = self.state.get("scrub_before_percent")
            detail = self.update_scrub_mode(percent)
            progress = self.state.get("scrub_progress", {})
            improved = (progress["after"] < progress["before"] if "after" in progress
                        else before is not None and percent < before)
            if improved:
                policy.update(stalled_runs=0, stalled_alerted=False)
            elif before is not None and policy["active"]:
                policy["stalled_runs"] = policy.get("stalled_runs", 0) + 1
                if policy["stalled_runs"] >= 3 and not policy.get("stalled_alerted", False):
                    self.state["scrub_stalled_notice"] = True
                    policy["stalled_alerted"] = True
                    LOG.warning("Daily scrub catch-up made no measurable progress for three successful runs")
            if "after" not in progress and before is not None:
                detail = f"Scrub coverage: {before}% -> {percent}% unscrubbed. " + detail
            self.state["scrub_policy_detail"] = detail
        else:
            policy["stalled_runs"] = 0
            self.state["scrub_policy_detail"] = "Post-scrub coverage unavailable; saved catch-up mode unchanged."
        measured = scrub_progress_message(self.state.get("scrub_progress", {}))
        if measured:
            self.state["scrub_policy_detail"] = measured + "\n" + self.state["scrub_policy_detail"]
        self.state["scrub_result_pending"] = False
        self.save()

    def notify_failure(self, error: Exception) -> None:
        """Report bounded, verified facts and preserve the original job failure.

        The read-only status request supplies current app state when supported.
        Old agents, SSH errors and changed identities yield unknown state, never
        a claim that apps are stopped or permission to restart them.
        """
        precheck = self.state.get("pre_sync")
        if isinstance(precheck, dict) and precheck.get("passed") is False and self.state["jobs"].get("sync") == "failed":
            self.notify_pre_sync_blocked()
            return
        failure = self.state.get("job_failure", {})
        repair = self.state.get("integrity_repair", {})
        integrity_held = repair.get("stage") in ("blocked", "assessing", "rereading", "reserved", "verifying")
        has_repair_details = (integrity_held or repair.get("session") == self.state["session"]
                              or "scrub_failure" in failure)
        if self.state.get("smart_review_required"):
            self.notify_smart_report()
            if not has_repair_details:
                return
        if not self.notification_keys[0]:
            return
        jobs = self.state["jobs"]
        phases = ", ".join(job + "=" + phase for job, phase in jobs.items())
        reason = failure.get("reason") or "Coordinator could not finish; check OMV maintenance/job logs."
        if isinstance(failure, dict) and failure.get("job") in JOBS and jobs.get(failure["job"]) == "failed":
            job = failure["job"]
            code = failure.get("exit_code")
            if failure.get("reason"):
                reason = failure["reason"]
            elif failure.get("kind") == "exit" and type(code) is int:
                reason = f"SnapRAID {job} script exited with status {code}."
            elif failure.get("kind") == "launch":
                reason = f"SnapRAID {job} script could not be launched."
        elif any(phase in ("failed", "running") for phase in jobs.values()):
            reason = "SnapRAID job failed/interrupted; original exit code unavailable."
        # Stable across restart and subsequent generic interrupted-job errors.
        # Other incidents use a private hash, never their raw exception text.
        identity = phases + reason + str(self.state.get("job_attempts", {}))
        if failure.get("kind") == "preflight":
            identity += str(failure.get("at"))
        if reason.startswith("Coordinator"):
            identity += hashlib.sha256(str(error).encode()).hexdigest()
        event = "failure:" + hashlib.sha256(identity.encode()).hexdigest()
        if event in self.state.get("notification_events", []):
            return
        apps = "Sonarr/Radarr: current state unknown (status unavailable)."
        try:
            data = self.remote("status")
            states = data.get("containers", {})
            labels = []
            for name in CONTAINERS:
                row = states.get(name, {})
                if (isinstance(row, dict) and type(row.get("running")) is bool
                        and row.get("paused") is False and row.get("restarting") is False):
                    label = "running" if row["running"] else "stopped"
                else:
                    label = "unknown"
                labels.append(name.title() + ": " + label)
            apps = "; ".join(labels) + "."
        except (MaintenanceError, OSError, ValueError, KeyError, TypeError, AttributeError):
            pass  # Notification-only check; the original maintenance error wins.
        recovery = ("On OMV: inspect job logs and fix the cause. Once no SnapRAID/guarded jobs are running, "
                    "authorize retry:\n"
                    "sudo /usr/local/sbin/media-maintenance retry --confirm-jobs-stopped")
        if integrity_held:
            recovery = ("On OMV: review the incident and verify manual recovery and worker exit. Clear the hold first:\n"
                        "sudo /usr/local/sbin/media-maintenance resolve-integrity --confirm-jobs-stopped")
        message = (f"Session {self.state['date']} / {self.state['session']}\n" + phases + "\n"
                   + ("Integrity repair: " + self.integrity_summary() + "\n" if has_repair_details else "")
                   + reason + "\n" + apps + "\n"
                   "Maintenance hold active; automatic restart withheld.\n"
                   + ("Coordinator log: " + failure["log"] + "\n" if failure.get("log") else "") +
                   recovery)
        self.notify(event, "SnapRAID maintenance needs attention", message, status=True)

    def notify_pre_sync_blocked(self) -> None:
        """Replace sync-start alerts with actionable, bounded precheck counts/reason."""
        result = self.state["pre_sync"]
        self.notify("pre_sync_blocked:" + str(self.state.get("pre_sync_attempts", 0)),
                    "CRITICAL: SnapRAID sync/scrub BLOCKED",
                    result["reason"] + "\n" + diff_summary(result.get("counts"))
                    + ("\nIntegrity repair: " + self.integrity_summary()
                       if self.state.get("integrity_repair") else "")
                    + ("\nCoordinator log: " + self.state["job_failure"]["log"]
                       if self.state.get("job_failure", {}).get("log") else "")
                    + "\nSonarr/Radarr remain stopped. Review OMV guarded logs and fix the cause. "
                    "No sync was started. Once no jobs remain running, use the explicit maintenance retry command.",
                    priority=1)

    def notify_smart_report(self) -> None:
        """Send issue-only disk details or an all-passed summary within size limits."""
        report = self.state.get("smart_report")
        if not isinstance(report, dict):
            return
        if report["critical"]:
            title = "CRITICAL DISK HEALTH: maintenance HELD"
        elif not report["complete"]:
            title = "SMART CHECK INCOMPLETE: maintenance HELD"
        else:
            title = "SnapRAID disk SMART report"
        priority = 1 if self.state.get("smart_review_required") else 0
        stamp = datetime.fromtimestamp(report["at"], ZONE).strftime("%m.%d.%Y %H:%M %Z%z")
        phases = ", ".join(job + "=" + phase for job, phase in self.state["jobs"].items())
        lines = ["SMART sampled " + stamp, "Jobs: " + phases]
        failure = self.state.get("job_failure", {})
        if failure.get("kind") == "exit" and self.state["jobs"].get(failure.get("job")) == "failed":
            lines.append(f"SnapRAID {failure['job']} script exited with status {failure['exit_code']}.")
        lines += smart_lines(report)
        if priority:
            lines += ["Sonarr/Radarr remain stopped. Inspect the disk/SMART issue, then authorize maintenance retry after confirming no jobs are running."]
        chunks, current = [], ""
        for line in lines:
            line = line[:850]
            if current and len(current) + len(line) + 1 > 900:
                chunks.append(current)
                current = ""
            current += ("\n" if current else "") + line
        if current:
            chunks.append(current)
        attempt = self.state.get("smart_attempts", 0)
        for number, message in enumerate(chunks, 1):
            suffix = f" ({number}/{len(chunks)})" if len(chunks) > 1 else ""
            self.notify(f"smart:{attempt}:{number}", title + suffix, message, priority=priority)

    def ensure_smart_health(self) -> None:
        """Latch unhealthy/incomplete observations until explicit review; never rerun jobs."""
        if not self.state.get("array_checks_v1"):
            return
        if self.state.get("smart_review_required"):
            raise ArrayHold("Disk SMART health requires operator review; apps remain stopped")
        if self.state.get("smart_check_pending"):
            self.state["smart_attempts"] = self.state.get("smart_attempts", 0) + 1
            try:
                private_directory(self.array_directory)
                report = check_smart_health(self.status_config(), self.array_directory, self.state["session"], self.smart_timeout)
            except (MaintenanceError, OSError, ValueError, TypeError):
                report = {"samples": [], "errors": ["SMART diagnostics/private history unavailable; inspect OMV state."],
                          "critical": False, "complete": False, "at": time.time()}
            self.state["smart_report"] = report
            self.state["smart_check_pending"] = False
            self.state["smart_review_required"] = report["critical"] or not report["complete"]
            self.save()
            if self.state["smart_review_required"]:
                LOG.error("Array SMART check requires review; Sonarr/Radarr restoration withheld")
                self.notify_smart_report()
                raise ArrayHold("Critical or incomplete SMART health check; apps remain stopped")

    def job_environment(self, job: str) -> dict | None:
        """Keep the same percentage guard in the final guarded sync recheck."""
        self.publish_array()
        if job == "sync" and self.state.get("array_checks_v1"):
            return {**os.environ, "MEDIA_MANAGER_DIFF_MAX_PERCENT": str(self.state["diff_max_changed_percent"])}
        return None

    def status_config(self) -> str:
        """Use the guarded gate's actual array for coverage, status and SMART mapping."""
        return (self.state or {}).get("array_config_path", self.snapraid_config)

    def authorize_retry(self) -> None:
        """Reset only failed phases or health review after the CLI's explicit confirmation."""
        if not self.state or not self.state["active"]:
            raise MaintenanceError("No active maintenance to retry")
        if self.state.get('cancellation') or self.state.get('disposition') == 'cancelled':
            raise MaintenanceError('Cancellation cannot be retried as maintenance work')
        if self.state['jobs'].get('media_backup') == 'running':
            raise MaintenanceError('Use backup-cancel and backup-recover; generic retry cannot reopen a USB worker')
        for job, phase in self.state["jobs"].items():
            if phase in ("running", "failed"):
                self.state["jobs"][job] = "pending"
        if self.state.get("smart_review_required"):
            self.state["smart_review_required"] = False
            self.state["smart_check_pending"] = True
        self.state["detail"] = "Operator authorized retry; awaiting next schedule tick"
        self.save()

    def save(self) -> None:
        """Save recovery intent; cached dashboard projection cannot affect job safety."""
        try:
            self.state["schedule_status"] = schedule_snapshot(
                self.state.get("media_backup_config", self.backup_settings) if self.state.get("active") else self.backup_settings,
                self.state.get("scrub_policy", {}),
                self.state.get("scrub_thresholds", self.scrub_thresholds) if self.state.get("active") else self.scrub_thresholds)
            self.state["snapraid_status"] = array_snapshot(self.state)
        except (ValueError, TypeError, KeyError):
            LOG.warning("SnapRAID dashboard projection unavailable; private observations retained")
        atomic_json(self.path, self.state, 0o600)

    def remote(self, action: str) -> dict:
        """Require strict host-key verification and an acknowledged matching session."""
        config = self.connection
        session = self.state["session"]
        command = ssh_command(config, action + " " + session)
        from media_backup_common import ACTIVE_LOCK_FDS
        try:
            result = subprocess.run(command, check=True, text=True, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, timeout=30 if action.startswith("array_status:") else 360,
                                    **({'pass_fds': tuple(ACTIVE_LOCK_FDS)} if ACTIVE_LOCK_FDS else {}))
            data = json.loads(result.stdout)
            if (not isinstance(data, dict) or data.get("session") != session
                    or type(data.get("active")) is not bool or data.get("ok") is not True
                    or (action == "cancel_finish" and data.get("cancelled") is not True)
                    or (action == "verify_repair_hold" and data.get("repair_hold") is not True)
                    or (action not in ("status", "cancel_request") and not action.startswith(("backup_status:", "array_status:")) and data["active"] != (action not in ("finish", "cancel_finish")))):
                raise ValueError("invalid agent acknowledgement")
            return data
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            raise MaintenanceError("Docker-host SSH confirmation failed for " + action + "; SnapRAID/startup withheld") from exc

    def prepare(self, now: datetime) -> None:
        """Persist OMV session before asking the Docker host to stop containers."""
        from maintenance_cancel import archive_session
        from media_backup_retention import deny_cleanup

        # The journal lock prevents idle publication after this durable denial.
        deny_cleanup()
        archive_session(self)
        previous_cancellation = (self.state or {}).get('last_cancellation')
        cancel_resume_date = (self.state or {}).get('cancel_resume_date')
        deferred_verification = dict((self.state or {}).get('verification_deferred', {}))
        combined_verification = dict((self.state or {}).get('deferred_combined_verification', {}))
        policy = (self.state or {}).get("scrub_policy", {"active": False})
        if (not isinstance(policy, dict) or type(policy.get("active")) is not bool
                or type(policy.get("stalled_runs", 0)) is not int or policy.get("stalled_runs", 0) < 0):
            raise MaintenanceError("Invalid scrub policy journal; preserve it for operator recovery")
        if policy.get("requested_config", policy.get("config_path", self.snapraid_config)) != self.snapraid_config:
            policy = {"active": False}
        policy["requested_config"] = self.snapraid_config
        snapraid_status = (self.state or {}).get("snapraid_status", {})
        if self.state:
            try:
                snapraid_status = array_snapshot(self.state)
            except (ValueError, TypeError, KeyError):
                LOG.warning("Prior dashboard results unavailable; maintenance history retained privately")
        verification_history = dict((self.state or {}).get('verification_history', {}))
        verification_plans = {slot: dict(plan) for slot, plan in (self.state or {}).get('verification_plans', {}).items()}
        from media_backup_verification import validate_plan
        from maintenance_cancel import verification_due
        for slot, plan in verification_plans.items():
            validate_plan(plan)
            if plan['status'] == 'pending' and verification_due(plan, deferred_verification) < now.date().isoformat():
                plan['status'] = 'missed'
                verification_history[slot] = 'missed'
                LOG.warning('Monthly USB verification missed for %s after backup %s; no late automatic execution', slot, plan['source_backup_slot'])
        backup_history = dict((self.state or {}).get('backup_history', {}))
        if self.backup_settings['enabled'] and self.state and not self.state.get('backup_only'):
            from datetime import date, timedelta
            from media_backup_control import WEEKDAYS
            previous = date.fromisoformat(self.state['date']) + timedelta(days=1)
            previous = max(previous, now.date()-timedelta(days=366))
            while previous < now.date():
                slot = previous.isoformat()
                if previous.weekday() == WEEKDAYS.index(self.backup_settings['weekday']) and slot not in backup_history:
                    backup_history[slot] = 'missed'
                    LOG.warning('Weekly media backup missed for %s; use an explicit coordinated manual run', slot)
                previous += timedelta(days=1)
        backup_history = dict(sorted(backup_history.items())[-104:])
        self.state = {"schema": 1, "role": "omv", "date": now.date().isoformat(), "active": True,
                      "session": uuid.uuid4().hex, "containers": {}, "jobs": {"sync": "pending"},
                      "detail": "Waiting for Docker-host stop confirmation",
                      "scrub_policy": policy, "scrub_policy_pending": True,
                      "catchup_plan": "new",
                      "scrub_thresholds": dict(self.scrub_thresholds),
                      "array_checks_v1": True, "smart_check_pending": True,
                      "diff_max_changed_percent": self.diff_percent,
                      "started_at": time.time(), "backup_history": backup_history,
                      "verification_history": dict(sorted(verification_history.items())[-36:]),
                      "verification_plans": {**dict(sorted(verification_plans.items())[-36:]),
                          **{slot: plan for slot, plan in verification_plans.items()
                             if plan["status"] not in ("complete", "missed")}},
                      "operation": "backup",
                      "media_backup_config": self.backup_settings.copy(),
                      "snapraid_status": snapraid_status,
                      "unmarked_scrub_history": (self.state or {}).get("unmarked_scrub_history", []),
                      "verification_deferred": deferred_verification,
                      "deferred_combined_verification": combined_verification,
                      **({'last_cancellation': previous_cancellation} if previous_cancellation else {}),
                      **({'cancel_resume_date': cancel_resume_date} if cancel_resume_date else {})}
        if now.weekday() == SCRUB_WEEKDAY:
            self.state["jobs"]["scrub"] = "pending"
        if self.backup_settings['enabled']:
            if self.backup_settings['weekday'] == 'monday':
                LOG.warning('Weekly media backup overlaps the regular Monday scrub')
            from media_backup_control import WEEKDAYS
            if now.weekday() == WEEKDAYS.index(self.backup_settings['weekday']):
                slot = now.date().isoformat()
                if slot not in backup_history:
                    self.state['jobs']['media_backup'] = 'pending'
                    self.state['backup_weekly_slot'] = slot
                    self.state['backup_trigger'] = 'weekly'
                    backup_history[slot] = 'pending'
                    from media_backup_control import monthly_plan
                    verification = monthly_plan(self.backup_settings, now, self.state['verification_history'])
                    if (verification is None and combined_verification
                            and self.backup_settings['monthly_verification']['enabled']
                            and self.backup_settings['monthly_verification']['weekday'] == 'after_backup'):
                        verification = dict(combined_verification[min(combined_verification)])
                    if verification:
                        self.state['monthly_verification'] = verification
                        self.state['verification_history'][verification['slot']] = 'pending'
                    else:
                        from media_backup_verification import verification_candidate
                        candidate = verification_candidate(self.backup_settings, now.date(),
                            self.state['verification_history'], self.state['verification_plans'], self.state['session'])
                        if candidate:
                            self.state['verification_candidate'] = candidate
            due = [dict(plan) for plan in self.state['verification_plans'].values()
                   if plan['status'] == 'pending' and verification_due(plan, deferred_verification) == now.date().isoformat()]
            if (self.backup_settings['monthly_verification']['enabled']
                    and self.backup_settings['monthly_verification']['weekday'] == 'monday' and due):
                if len(due) != 1 or 'media_backup' in self.state['jobs']:
                    raise MaintenanceError('Monthly verification overlaps another USB task; review configured backup weekday')
                self.state['monthly_verification'] = due[0]
                self.state['jobs']['media_backup'] = 'pending'
                self.state['operation'] = 'verify'
                self.state['backup_trigger'] = 'monthly'
        self.save()

    def stop_writers(self) -> None:
        """Never let a failed SSH request become authorization to run SnapRAID."""
        self.remote("begin")

    def close_guarded_workflow(self) -> None:
        """Release only this process's handles; blocked children retain their locks."""
        workflow = getattr(self, "_guarded_workflow", None)
        if workflow is not None:
            workflow.__exit__(None, None, None)
            self._guarded_workflow = None

    def guarded_failure(self, job: str, error: Exception, workflow=None) -> dict:
        """Save a bounded controlled reason; private audit carries detailed observations."""
        from snapraid_guarded import failure_reason
        failure = {"job": job, "kind": "preflight", "at": time.time(),
                   "reason": failure_reason(error)}
        audit = getattr(workflow, 'audit', None)
        if audit and audit.path:
            failure['log'] = str(audit.path)
        self.observe_integrity_repair(workflow)
        if job == 'scrub' and getattr(workflow, 'scrub_failure', None) is not None:
            failure['scrub_failure'] = dict(workflow.scrub_failure)
            if not workflow.scrub_failure.get('incident_id') and any(workflow.scrub_failure['errors'].values()):
                # These scrub errors have no marked positions, so the guarded
                # repair ledger has no entry. Keep their observations in OMV state.
                history = self.state.get('unmarked_scrub_history', [])
                row = {'id': uuid.uuid4().hex, 'at': failure['at'], 'stage': 'blocked',
                       'scrub_errors': workflow.scrub_failure['errors']}
                self.state['unmarked_scrub_history'] = (history + [row])[-INTEGRITY_HISTORY_LIMIT:]
        observation = getattr(workflow, 'status_observation', None)
        if observation is not None:
            at, text = observation
            bad = SnapraidStatus(text, complete=True).bad_position_count()
            if bad:
                self.state["array_integrity"] = {
                    **self.state.get("snapraid_status", {}).get("integrity", {}),
                    **self.state.get("array_integrity", {}), "at": at, "bad_positions": bad,
                }
        self.state['job_failure'] = failure
        return failure

    def observe_integrity_repair(self, workflow) -> None:
        """Keep the authoritative private ledger and bounded publication separate."""
        record = getattr(workflow, 'repair_result', None)
        if record is not None:
            self.state['integrity_repair'] = dict(record)

    def publish_integrity_transition(self, workflow) -> None:
        """Publish stage transitions without granting or aborting an array write."""
        self.observe_integrity_repair(workflow)
        try:
            self.save()
            self.publish_array()
        except (OSError, ValueError, TypeError):
            LOG.warning('Integrity stage publication unavailable; private incident ledger retained')

    def integrity_summary(self) -> str:
        """Report detected scope, the fix attempt and independently verified results."""
        def scrub_counts(counts: dict) -> str:
            return ', '.join(f'{counts[key]} {label}' for key, label in
                             (('data', 'data'), ('io', 'I/O'), ('file', 'file')) if key in counts) or 'unknown'

        def counted(count: int, unit: str) -> str:
            return f'{count} {unit}' + ('s' if count != 1 else '')

        repair = self.state.get('integrity_repair', {})
        if repair.get('session') != self.state.get('session') and repair.get('stage') in ('verified', 'resolved'):
            repair = {}
        scrub_failure = self.state.get('job_failure', {}).get('scrub_failure')
        if scrub_failure and (not repair or scrub_failure.get('incident_id') != repair['id']):
            return f"Scrub errors: {scrub_counts(scrub_failure['errors'])}. Automatic repair skipped for this scrub failure."
        if not repair:
            return 'Not needed'
        if repair.get('stage') == 'resolved':
            return 'Previous hold cleared by the operator'
        errors = repair.get('scrub_errors')
        detected = f'Scrub errors: {scrub_counts(errors)}. ' if errors is not None else ''
        count = repair.get('bad_position_count') or len(repair.get('positions', []))
        scope = f'{counted(count, "bad position")} found' if count else 'Bad-position count unknown'
        if repair.get('role'):
            scope += f" on {repair['role']}"
        prefix = detected + scope + '. '
        incident = f" Incident {repair['id']}."
        if repair.get('stage') == 'verified':
            if repair.get('prior_read') and repair['repaired'] == 0:
                return (prefix + 'Reread cleared a transient read error. No automatic fix was needed.'
                        + incident + ' Review drive and cable health.')
            return (prefix + f"Automatically repaired and verified {counted(repair['repaired'], 'position')} "
                    f"across {counted(repair['files'], 'data file')}. No bad positions remain." + incident
                    + (" Earlier read error; review drive and cable health." if repair.get('prior_read') else ""))
        fixed = repair.get('fix_recovered')
        if repair.get('reread_cleared'):
            outcome = 'Diagnostic reread cleared the transient read error. Automatic repair skipped. Review drive and cable health.'
        elif repair.get('stage') == 'verifying':
            outcome = f'Fix reported {counted(fixed, "recovered position")}. ' if fixed is not None else 'Fix ran. '
            outcome += 'Automatic repair could not be verified.'
            if 'verification_errors' in repair:
                outcome += f" Verification scrub errors: {scrub_counts(repair['verification_errors'])}."
        elif repair.get('fix_attempted'):
            outcome = 'Automatic fix failed or was interrupted. No repair was verified.'
            if fixed is not None:
                outcome += f' Fix reported {counted(fixed, "recovered position")}.'
        elif repair.get('stage') == 'reserved' and 'fix_attempted' not in repair:
            outcome = 'An automatic fix was reserved. Execution and recovery could not be confirmed.'
        else:
            outcome = 'Automatic repair skipped. No fix ran.'
        if 'bad_positions_after_scrub' in repair:
            remaining = repair['bad_positions_after_scrub']
            outcome += f' {counted(remaining, "bad position")} ' + ('remains.' if remaining == 1 else 'remain.')
        return prefix + outcome + incident

    def resolve_integrity(self) -> None:
        """Acknowledge a held incident only after positively clean array evidence."""
        from contextlib import ExitStack
        from maintenance_cancel import assert_workers_stopped, production_health
        from media_backup_common import ACTIVE_LOCK_FDS
        from media_backup_control import backup_lock
        from snapraid_guarded import Workflow, managed_installation

        if (not managed_installation() or not self.state or not self.state.get('active')
                or self.state.get('restoring') or self.state.get('cancellation')):
            raise MaintenanceError('Integrity resolution requires an active registered maintenance hold')
        with ExitStack() as locks:
            locks.enter_context(backup_lock())
            journal_fd = self.journal_fd
            ACTIVE_LOCK_FDS.add(journal_fd)
            locks.callback(ACTIVE_LOCK_FDS.discard, journal_fd)
            workflow = locks.enter_context(Workflow(status_timeout=self.snapraid_status_timeout,
                                                    diff_timeout=self.diff_timeout))
            workflow.writer_lock()
            assert_workers_stopped(self.state)
            if self.snapraid_repair_exclusive_writers:
                self.remote('verify_repair_hold')
            else:
                self.remote('hold')
            records = workflow.integrity_records()
            pending = [record for record in records if record['stage'] not in ('verified', 'resolved')]
            sync_pending = workflow.sync_intent()
            if not pending and not sync_pending:
                raise MaintenanceError('There is no unresolved integrity hold')
            production_health(self, workflow)
            if workflow.status() != 'ok' or workflow.diff()['state'] != 'equal':
                raise MaintenanceError('Integrity resolution requires synchronized status and a clean diff')
            for record in pending:
                record.update(stage='resolved', resolved_at=time.time(), reason='Operator verified clean array')
            if pending:
                workflow.save_integrity(records)
                self.observe_integrity_repair(workflow)
            if sync_pending:
                workflow.sync_intent(False)
            self.save()
        self.publish_array()

    def execute_job(self, path: Path, job: str, options: dict):
        """Use the exact packaged wrappers' shared in-process engine after its gate."""
        workflow = getattr(self, "_guarded_workflow", None)
        if workflow is None:
            return super().execute_job(path, job, options)
        try:
            if job == "scrub":
                report = workflow.scrub(allow_skip=self.state["jobs"].get("sync") == "complete"
                                        and self.state.get("array_checks_v1") is True,
                                        new_only=self.new_only_scrub())
                if report is not None:
                    if not valid_scrub_deferral(self.state, report):
                        raise MaintenanceError("Post-sync change report failed validation")
                    return DeferredScrub(report)
            else:
                workflow.sync()
        except (RuntimeError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
            LOG.error("Bundled SnapRAID %s failed: %s", job, error)
            self._guarded_failure = self.guarded_failure(job, error, workflow)
            workflow.audit.write('FAIL job ' + job + ': ' + type(error).__name__ + ': ' + str(error))
            self.close_guarded_workflow()
            return subprocess.CompletedProcess([str(path)], 1)
        if not hasattr(self, "_guarded_observations"):
            self._guarded_observations = {}
        self.status_snapshot = SnapraidStatus(workflow.status_text or "", complete=True)
        if job == "scrub":
            self.state["scrub_progress"] = scrub_progress(workflow, self.status_snapshot)
        self._guarded_observations[job] = self.status_snapshot
        self.observe_integrity_repair(workflow)
        observed_at = time.time()
        self.state["array_integrity"] = {
            "at": observed_at, "registered_at": observed_at,
            "bad_positions": self.status_snapshot.bad_position_count(),
            "parity_levels": len({row["name"].split(":")[0] for row in workflow.config["layout"]["parity"]}),
        }
        return subprocess.CompletedProcess([str(path)], 0)

    def run_job(self, job: str) -> None:
        """Reconfirm the remote hold immediately before executing an OMV job."""
        self.remote(job)
        from snapraid_guarded import Workflow, managed_installation
        workflow = None
        try:
            managed = managed_installation()
            if managed and getattr(self, "_guarded_workflow", None) is None:
                workflow = Workflow(status_timeout=self.snapraid_status_timeout, diff_timeout=self.diff_timeout)
                workflow.config['max_changed_percent'] = self.state.get('diff_max_changed_percent', self.diff_percent)
                if self.automatic_snapraid_repair and self.snapraid_repair_exclusive_writers:
                    from media_backup_common import ACTIVE_LOCK_FDS
                    from media_backup_control import backup_lock
                    journal_fd = getattr(self, 'journal_fd', None)
                    if journal_fd is None:
                        raise MaintenanceError('Automatic repair requires the held OMV journal lock')
                    workflow.stack.enter_context(backup_lock())
                    ACTIVE_LOCK_FDS.add(journal_fd)
                    workflow.stack.callback(ACTIVE_LOCK_FDS.discard, journal_fd)
                    workflow.repair_session = self.state['session']
                    workflow.verify_repair_writers = lambda: self.remote('verify_repair_hold')
                    workflow.publish_repair = self.publish_integrity_transition
                workflow.__enter__()
                self._guarded_workflow = workflow
        except (RuntimeError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
            LOG.error("Registered guarded preflight failed: %s", error)
            self.state["jobs"][job] = "failed"
            failure = self.guarded_failure(job, error, workflow)
            if job == "sync" and self.state.get("array_checks_v1"):
                self.state["pre_sync_attempts"] = self.state.get("pre_sync_attempts", 0) + 1
                self.state["pre_sync"] = {"passed": False, "counts": None,
                                          "reason": failure["reason"]}
            self.save()
            if job == "sync" and self.state.get("array_checks_v1"):
                self.notify_pre_sync_blocked()
            raise ArrayHold(failure["reason"]) from error
        if job == "sync" and self.state.get("array_checks_v1"):
            self.state["pre_sync"] = None
            self.state.pop("array_scan_at", None)
            self.state["pre_sync_attempts"] = self.state.get("pre_sync_attempts", 0) + 1
            self.save()
            gate_failure = None
            if managed:
                from torrent_guard_array import CommandResult, evaluate_pre_sync
                workflow = self._guarded_workflow
                code = 0
                try:
                    workflow.check_sync()
                    self.observe_integrity_repair(workflow)
                except (RuntimeError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
                    LOG.error("Bundled pre-sync gate failed: %s", error)
                    code = 1
                    gate_failure = self.guarded_failure(job, error, workflow)
                    workflow.audit.write("FAIL gate: " + type(error).__name__ + ": " + str(error))
                report = 'TG_DIFF_V1 ' + json.dumps(workflow.gate) if workflow.gate else ''
                result = evaluate_pre_sync(CommandResult(code, report, True),
                                           self.state["diff_max_changed_percent"], self.snapraid_config)
            else:
                result = pre_sync_check(self.state["diff_max_changed_percent"], self.diff_timeout, self.snapraid_config)
            if gate_failure is not None:
                result['reason'] = gate_failure['reason']
            self.state["pre_sync"] = result
            if not result["passed"]:
                self.state["jobs"]["sync"] = "failed"
                if gate_failure is None:
                    from snapraid_guarded import GuardedError
                    self.guarded_failure('sync', GuardedError(result['reason']),
                                         getattr(self, '_guarded_workflow', None))
                self.save()
                LOG.error("Pre-sync array safety check blocked maintenance: %s", result["reason"])
                self.notify_pre_sync_blocked()
                raise ArrayHold("Pre-sync safety checks blocked sync/scrub; inspect OMV guarded logs")
            confirmed_config = result.get("config_path", self.snapraid_config)
            self.state["array_config_path"] = confirmed_config
            policy = self.state.get("scrub_policy")
            if isinstance(policy, dict):
                if policy.get("config_path", confirmed_config) != confirmed_config:
                    policy = {"active": False, "requested_config": self.snapraid_config}
                    self.state["scrub_policy"] = policy
                policy["config_path"] = confirmed_config
            self.save()
        if self.state.get("array_checks_v1"):
            self.state["smart_check_pending"] = True
        try:
            super().run_job(job)
        except MaintenanceError:
            if getattr(self, '_guarded_failure', None):
                self.state['job_failure'].update(self._guarded_failure)
                self.state['job_failure']['kind'] = 'exit'
                self.save()
                self._guarded_failure = None
            # A script that exited unsuccessfully has ended. Collect read-only
            # health evidence too, while preserving its original error and hold.
            # Never do this for an unlaunched/interrupted or precheck-blocked job.
            failure = self.state.get("job_failure", {})
            if (self.state.get("array_checks_v1") and failure.get("kind") == "exit"
                    and failure.get("job") == job and self.state["jobs"].get(job) == "failed"):
                try:
                    self.ensure_smart_health()
                    self.notify_smart_report()
                except ArrayHold:
                    pass  # Critical/incomplete health was already recorded and reported.
                except OSError:
                    LOG.warning("SMART report could not be recorded; original failed job remains held")
            raise

    def publish_array(self) -> None:
        """Best-effort read-only publication, independent of USB enablement."""
        if not self.state:
            return
        try:
            import base64
            from snapraid_guarded import read_integrity_records
            try:
                history = integrity_history(read_integrity_records() + self.state.get('unmarked_scrub_history', []))
                public = array_snapshot(self.state, history=history)
            except (RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError):
                LOG.warning('SnapRAID error history unavailable; publishing other cached status')
                public = array_snapshot(self.state)
            encoded = base64.urlsafe_b64encode(json.dumps(public, separators=(",", ":")).encode()).decode()
            self.remote("array_status:" + encoded)
        except (RuntimeError, OSError, ValueError, TypeError, KeyError):
            LOG.warning("SnapRAID status publication unavailable; upgrade both host helpers")

    def publish_backup(self) -> None:
        """Push sanitized bounded status through the existing restricted channel."""
        try:
            from media_backup_control import snapshot
            config = (self.state.get('media_backup_config', self.backup_settings)
                      if self.state.get('active') else self.backup_settings)
            if not config.get('enabled'):
                return
            public = snapshot(config, self.state)
            payload = json.dumps(public, separators=(',', ':'), allow_nan=False).encode()
            # Restricted verbs accept only a bounded URL-safe encoded JSON payload.
            import base64
            encoded = base64.urlsafe_b64encode(payload).decode()
            self.remote('backup_status:' + encoded)
        except (RuntimeError, OSError, ValueError, TypeError, KeyError):
            LOG.warning('Media backup status publication unavailable; local audit and safety gates remain authoritative')

    def finish_backup_phase(self) -> None:
        """Run USB work only after every planned SnapRAID job and health observation."""
        self.close_guarded_workflow()
        jobs = self.state['jobs']
        if jobs.get('media_backup') != 'pending':
            return
        if not self.jobs_finished(before_backup=True):
            return
        from media_backup_control import supervise
        if self.state.get('manual_precheck_required'):
            gate = pre_sync_check(self.diff_percent, self.diff_timeout, self.snapraid_config)
            if not gate.get('passed'):
                jobs['media_backup'] = 'failed'
                self.save()
                raise MaintenanceError('Production preflight blocked manual backup; inspect and explicitly retry')
            self.state['array_config_path'] = gate.get('config_path', self.snapraid_config)
            self.state['manual_precheck_required'] = False
            self.save()
        self.ensure_smart_health()
        from media_backup_control import assert_no_snapraid
        assert_no_snapraid()
        self.remote('media_backup')  # Old agents reject this before any USB writes.
        jobs['media_backup'] = 'running'
        if self.state.get('monthly_verification'):
            self.state['monthly_verification']['status'] = 'running'
            if self.state['monthly_verification'].get('manifest_id'):
                plan = self.state['monthly_verification']
                self.state['verification_plans'][plan['slot']] = dict(plan)
        self.state['backup_process_terminated'] = False
        self.state.pop('backup_process', None)
        self.state.pop('backup_worker_result', None)
        self.state.pop('backup_worker_exit_code', None)
        self.state.setdefault('job_attempts', {})['media_backup'] = 1
        self.save()
        try:
            if self.state.get('operation') == 'verify':
                report = supervise(self, operation='verify',
                                   full=self.state['monthly_verification']['full_checksums'])
            else:
                report = supervise(self)
        except (OSError, RuntimeError):
            if self.state.get('backup_process') is not None:
                raise  # A possibly live child always retains its hold.
            # Lock/fork refusal before child registration cannot have authorized
            # a write: the child handshake releases only after durable identity.
            from media_backup_control import backup_lock, array_job_lock
            with backup_lock(), array_job_lock():
                self.state['backup_process_terminated'] = True
                from media_backup_control import record_failed_attempt
                report = record_failed_attempt(self.state['session'], 'launch_failed', self.state.get('operation', 'backup'))
            self.notify('backup_launch_failed', 'Media backup could not start',
                        'USB backup did not launch; inspect OMV locks and local state. Production safety checks still govern restoration.', priority=1)
        if not self.state.get('backup_process_terminated'):
            raise MaintenanceError('Backup worker termination is unverified; retaining hold')
        # A failed USB phase is terminal, not successful. The generic scheduler
        # tracks termination as complete; backup_result preserves its distinct outcome.
        self.state['backup_result'] = report['status']
        self.state['backup_failure_code'] = report.get('failure_code')
        if self.state.get('monthly_verification'):
            verification = self.state['monthly_verification']
            status = (report.get('monthly_verification') or {}).get('status', 'failed')
            verification.update(status=status, finished_at=time.time())
            self.state['verification_history'][verification['slot']] = status
            if status == 'complete':
                self.state.get('verification_deferred', {}).pop(verification['slot'], None)
                self.state.get('deferred_combined_verification', {}).pop(verification['slot'], None)
            if verification.get('manifest_id'):
                self.state['verification_plans'][verification['slot']] = dict(verification)
        elif report['status'] == 'complete' and self.state.get('verification_candidate'):
            from media_backup_control import reserve_monthly_verification
            reserve_monthly_verification(self, report)
        jobs['media_backup'] = 'complete'
        self.state.setdefault('job_elapsed_seconds', {})['media_backup'] = report.get('elapsed_seconds', 0)
        slot = self.state.get('backup_weekly_slot')
        if slot:
            self.state['backup_history'][slot] = report['status']
        self.state['smart_check_pending'] = True
        self.save()
        self.publish_backup()

    def restore(self) -> None:
        """Finish idempotently after the saved plan and required checks."""
        if self.state.get('cancellation'):
            raise MaintenanceError('Cancellation must finish through its dedicated restoration transaction')
        from contextlib import ExitStack
        from media_backup_control import backup_lock, array_job_lock
        with ExitStack() as locks:
            if 'media_backup' in self.state['jobs']:
                locks.enter_context(backup_lock())
                locks.enter_context(array_job_lock())
            if 'media_backup' in self.state['jobs']:
                from media_backup_control import process_alive
                if not self.state.get('backup_process_terminated') or (
                        self.state.get('backup_process') and process_alive(self.state['backup_process'])):
                    raise MaintenanceError('Backup process may still be writing; restoration withheld')
                # Source availability is production safety even after a USB-only failure.
                from media_backup import check_sources, check_branches
                check_sources(self.state['media_backup_config'])
                check_branches(self.state['media_backup_config'])
            self.ensure_smart_health()
            self.publish_backup()
            from snapraid_guarded import ARRAY_DIRECTORY, LOCK, Workflow, guarded_lock, managed_installation
            if managed_installation():
                if 'media_backup' not in self.state['jobs']:
                    locks.enter_context(array_job_lock(ARRAY_DIRECTORY))
                locks.enter_context(guarded_lock(LOCK))
                Workflow().require_no_integrity_hold()
            self.remote("finish")
            if "scrub_deferred" in self.state:
                from maintenance_cancel import next_daily_date
                completed = self._tick_time or datetime.now(ZONE)
                self.state["cancel_resume_date"] = next_daily_date(self.state, completed).isoformat()
            self.state.update(active=False, finished_at=time.time(), detail=("Maintenance complete; Docker host confirmed restoration"
                              + ("; scrub cancelled after post-sync file changes" if "scrub_deferred" in self.state else "")
                              + ("; USB backup failed" if self.state.get('backup_result') == 'failed' else "")))
            self.save()
            if 'media_backup' in self.state['jobs']:
                from media_backup_control import complete_notification
                from media_backup_common import STATE
                report_path = STATE/('last-verify.json' if self.state.get('operation') == 'verify' else 'last-run.json')
                if report_path.exists():
                    report = json.loads(report_path.read_text())
                    if report.get('session') == self.state['session']:
                        complete_notification(report)
            self.notify_complete()
            self.notify_smart_report()

    def tick(self, now: datetime | None = None) -> None:
        """Retry a lost finish acknowledgement without re-stopping restored apps."""
        self._tick_time = now.astimezone(ZONE) if now else None
        self.status_snapshot = None  # Cached evidence belongs only to this invocation.
        self._guarded_observations = {}
        try:
            from maintenance_cancel import cancel_session, poll_request, archive_session
            if self.state and self.state.get('cancellation') and self.state.get('active'):
                if self.state['cancellation'].get('blocked'):
                    poll_request(self)  # Only a new confirmed request may reopen failed checks.
                    return
                cancel_session(self, now=now, resume=True)
                return
            if self.state and self.state.get('disposition') == 'cancelled':
                archive_session(self)
                from maintenance_cancel import notify_cancelled
                notify_cancelled(self)
            if self.state and self.state.get('active') and poll_request(self):
                return
            if self.state and self.jobs_finished():
                if self.state["active"]:
                    self.plan_scrub()
                    self.observe_scrub()
                    self.finish_backup_phase()
                    if not self.jobs_finished():
                        super().tick(now)
                        return
                    self.restore()
                    return
            super().tick(now)
            if self.state:
                self.publish_backup()
            if self.state and self.state["active"]:
                self.remote("hold")
        except (RuntimeError, OSError, ValueError, KeyError, TypeError) as exc:
            if self.state and self.state.get("active"):
                # A failure may invalidate the earlier healthy report. Never
                # reuse pre-job or pre-restoration status in a failure alert.
                self.status_snapshot = None
                if self.state.get('cancellation'):
                    self.notify('cancellation_hold:' + self.state['cancellation']['phase'],
                                'Maintenance cancellation held',
                                'Cancellation checks or restoration are incomplete. Original recovery state is retained; inspect OMV. No remaining maintenance jobs will run.')
                else:
                    self.notify_failure(exc)
            raise
        finally:
            self.close_guarded_workflow()
            self._guarded_observations.clear()
            self.publish_array()


def ssh_command(config: dict, request: str) -> list[str]:
    """Isolate maintenance from normal SSH keys, config, agents and multiplexing."""
    return ["ssh", "-F", "/dev/null", "-T", "-oBatchMode=yes", "-oIdentitiesOnly=yes",
            "-oIdentityAgent=none", "-oControlMaster=no", "-oControlPath=none",
            "-oGlobalKnownHostsFile=/dev/null", "-oUpdateHostKeys=no", "-oForwardAgent=no",
            "-oClearAllForwardings=yes", "-oPermitLocalCommand=no", "-oStrictHostKeyChecking=yes",
            "-oUserKnownHostsFile=" + config["known_hosts_file"], "-oConnectTimeout=10",
            "-oServerAliveInterval=5", "-oServerAliveCountMax=3", "-i", config["identity_file"],
            "-p", str(config.get("port", 22)), "--",
            config.get("user", "guard-maintenance") + "@" + config["host"], request]


def agent_request(request: str, directory: Path = AGENT_DIRECTORY, status_file: Path = DEFAULT_STATUS,
                  *, container_names=CONTAINERS) -> dict:
    """Handle only fixed verbs/session IDs, under the Docker host's own lock."""
    if not isinstance(request, str) or len(request) > 90000:
        raise MaintenanceError('Oversized restricted maintenance request')
    words = shlex.split(request)
    if len(words) == 2 and words[0] == 'backup_interest' and re.fullmatch(r'[0-9a-f]{32}', words[1]):
        return {'ok': True, 'session': words[1], 'watching': usb_viewers_active(status_file.parent)}
    if len(words) == 2 and words[0].startswith("library_status:"):
        import base64
        try:
            if not re.fullmatch(r"[0-9a-f]{32}", words[1]) or len(words[0]) > 5500:
                raise ValueError("Invalid library envelope")
            raw = base64.b64decode(words[0].split(":", 1)[1], altchars=b"-_", validate=True)
            public = library_status(json.loads(raw))
        except (ValueError, TypeError, RecursionError) as exc:
            raise MaintenanceError("Invalid library telemetry") from exc
        atomic_json(status_file.parent / "media-library-status.json", public, 0o644)
        return {"ok": True, "session": words[1], "library": True}
    if len(words) == 2 and words[0].startswith('backup_observation:'):
        from media_backup_control import validate_public_status
        import base64
        if not re.fullmatch(r'[0-9a-f]{32}', words[1]):
            raise MaintenanceError('Invalid telemetry nonce')
        try:
            payload = base64.b64decode(words[0].split(':', 1)[1], altchars=b'-_', validate=True)
            if len(payload) > 65536:
                raise ValueError('Oversized telemetry')
            decoded = json.loads(payload)
            if isinstance(decoded, dict) and any(key in decoded for key in ('sonarr_running', 'radarr_running', 'lidarr_running', 'restoration_confirmed')):
                raise ValueError('Telemetry cannot certify app state')
            public = validate_public_status(decoded)
        except (RuntimeError, ValueError, TypeError, KeyError, RecursionError) as exc:
            raise MaintenanceError('Invalid USB telemetry') from exc
        atomic_json(status_file.parent / 'media-backup-status.json', public, 0o644)
        return {'ok': True, 'session': words[1], 'telemetry': True}
    progress = None
    array = None
    if len(words) == 2 and words[0].startswith("array_status:"):
        import base64
        try:
            array = validate_array_status(json.loads(base64.b64decode(words[0].split(":", 1)[1], altchars=b"-_", validate=True)))
        except (ValueError, TypeError, KeyError, RecursionError) as exc:
            raise MaintenanceError("Invalid array status payload") from exc
        words[0] = "array_status"
    if len(words) == 2 and words[0].startswith('backup_status:'):
        from media_backup_control import validate_public_status
        import base64
        try:
            progress = validate_public_status(json.loads(base64.b64decode(words[0].split(':', 1)[1], altchars=b'-_', validate=True)))
        except (ValueError, TypeError, KeyError) as exc:
            raise MaintenanceError('Invalid backup status payload') from exc
        words[0] = 'backup_status'
    if (len(words) != 2 or words[0] not in ("check", "begin", "sync", "scrub", "media_backup", "backup_status", "array_status", "hold", "failed", "finish", "status", "cancel_finish", "cancel_request", "verify_repair_hold")
            or not re.fullmatch(r"[0-9a-f]{32}", words[1])):
        raise MaintenanceError("Invalid restricted maintenance request")
    action, session = words
    private_directory(directory)
    with (directory / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise MaintenanceError("Docker-host maintenance operation still running") from exc
        agent = Coordinator(directory, status_file, container_names=container_names)
        if action == "check":
            for name in agent.container_names:
                agent.inspect(name)
            return {"ok": True, "session": session, "active": bool(agent.state and agent.state["active"])}
        if action == "begin" and (not agent.state or not agent.state["active"] and agent.state.get("session") != session):
            agent.prepare(datetime.now(ZONE), session=session)
        if action == 'cancel_request' and (not agent.state or agent.state.get('session') != session):
            # Read-only discovery must also work before begin was acknowledged.
            # Never read or relay a request for another private agent session.
            return {'ok': True, 'session': session, 'active': bool(agent.state and agent.state['active'])}
        if not agent.state or agent.state.get("session") != session or agent.state.get("role") != "docker":
            raise MaintenanceError("Maintenance session mismatch; preserve both hosts' recovery state")
        if action == "verify_repair_hold":
            agent.verify_repair_hold()
            return {"ok": True, "session": session, "active": True, "repair_hold": True}
        if action == 'array_status':
            agent.state['snapraid'] = array
            agent.save()
        elif action == 'backup_status':
            for name in agent.state["containers"]:
                row = agent.inspect(name)
                if row['Id'] != agent.state['containers'][name]['id']:
                    raise MaintenanceError('Container identity changed; backup status is unverified')
                progress[name + '_running'] = row['State']['Running']
            progress['restoration_confirmed'] = not agent.state['active']
            agent.state['media_backup'] = progress
            agent.save()
        elif action == 'cancel_request':
            from maintenance_cancel import read_request, REQUEST_NAME
            try:
                request = read_request(status_file.parent / REQUEST_NAME)
            except (OSError, ValueError, TypeError):
                request = None  # Untrusted queue damage cannot control normal job authorization.
            control = agent.state.get('snapraid', {}).get('control', {})
            if request and request['revision'] == control.get('revision') and control.get('eligible'):
                return {'ok': True, 'session': session, 'active': agent.state['active'], 'cancel_request': request}
        elif action == 'cancel_finish':
            if agent.state.get('disposition') != 'cancelled':
                agent.state['cancellation'] = {'phase': 'restoring'}
                agent.state['active'] = True
                agent.save()
                agent.restore()
            else:
                agent.save()
                from maintenance_cancel import archive_session
                archive_session(agent)
        elif action == "finish":
            if agent.state["active"]:
                agent.restore()
            else:
                agent.save()  # Repair a lost/incomplete public status write.
        elif action != "status":
            if not agent.state["active"]:
                raise MaintenanceError("Session already completed; refusing to stop apps again")
            agent.stop_writers()
            # Drain the Docker host's NFS client writes before OMV is allowed
            # to scan parity-protected shares. OMV flushes its side as well.
            os.sync()
            detail = {"begin": "Maintenance active; awaiting OMV SnapRAID jobs",
                      "sync": "Running SnapRAID sync on OMV", "scrub": "Running SnapRAID scrub on OMV",
                      "media_backup": "Running weekly media backup on OMV; registered media apps remain stopped",
                      "hold": "Waiting for the next OMV maintenance job; registered media apps remain stopped",
                      "failed": "OMV maintenance held after failure; review OMV job logs"}[action]
            agent.state["detail"] = detail
            agent.save()
        result = {"ok": True, "session": session, "active": agent.state["active"]}
        if action == "cancel_finish":
            result["cancelled"] = agent.state.get("disposition") == "cancelled"
        if action == "status":
            states = {}
            for name in agent.state["containers"]:
                row = agent.inspect(name)
                if row["Id"] != agent.state["containers"][name]["id"]:
                    raise MaintenanceError(name + " identity changed; current maintenance state unverified")
                states[name] = {key.lower(): row["State"][key] for key in ("Running", "Paused", "Restarting")}
            result["containers"] = states
        return result


def music_read_broker(state_directory: Path, user: str) -> None:
    """Expose read receipts for one explicitly enrolled local service account."""
    import pwd

    from media_backup_control import assert_no_snapraid
    from media_read_admission import AdmissionError, ReadAdmission, serve_reads
    from snapraid_guarded import ARRAY_DIRECTORY, LOCK, Workflow, managed_installation, private_file

    if not user:
        raise AdmissionError("The broker requires an explicitly enrolled Music Manager account")
    account = pwd.getpwnam(user)
    if not state_directory.is_absolute():
        raise AdmissionError("The coordinator state directory must be absolute")
    if not managed_installation():
        raise AdmissionError("The packaged guarded SnapRAID entry points must be enrolled")

    def verify_idle() -> None:
        """Reuse the coordinator's journal validator while its guard is held."""
        private_file(state_directory / "state.json", private=True)
        state = Coordinator(state_directory, DEFAULT_STATUS).state
        if not state or state.get("role") != "omv" or state["active"]:
            raise AdmissionError("The coordinator is active or its state is unverified")
        completed_at = state.get("finished_at")
        if (
            type(completed_at) not in (int, float) or not math.isfinite(completed_at)
            or completed_at <= 0 or time.time() - completed_at < APP_STARTUP_GRACE_SECONDS
        ):
            raise AdmissionError("The maintenance completion grace period is unverified")
        Workflow().require_no_integrity_hold()
        assert_no_snapraid()

    admission = ReadAdmission(
        ARRAY_DIRECTORY, LOCK, state_directory / "lock", verify_idle, APP_STARTUP_GRACE_SECONDS,
    )
    serve_reads(
        admission, Path("/run/media-manager-music-admission/admission.sock"),
        account.pw_uid, account.pw_gid,
    )


def main() -> int:
    """Run the OMV scheduler, or the tightly restricted Docker-host SSH agent."""
    if len(sys.argv) >= 2 and sys.argv[1] == "agent":
        if os.geteuid() != 0 or len(sys.argv) != 3:
            print("Restricted agent requires root and one request argument", file=sys.stderr)
            return 1
        try:
            status_file = DEFAULT_STATUS
            container_names = CONTAINERS
            if AGENT_CONFIG.exists():
                config = root_config(AGENT_CONFIG)
                if set(config) - {"status_file", "containers"} or not isinstance(config.get("status_file"), str) or not Path(config["status_file"]).is_absolute():
                    raise MaintenanceError("Agent configuration requires an absolute status_file and registered containers")
                status_file = Path(config["status_file"])
                container_names = registered_containers(config.get("containers", CONTAINERS))
            print(json.dumps(agent_request(sys.argv[2], status_file=status_file, container_names=container_names)))
            return 0
        except (RuntimeError, OSError, ValueError, KeyError, TypeError) as exc:
            print("Maintenance agent error: " + str(exc), file=sys.stderr)
            return 1
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("library-review", "library-tick", "library-status", "tick", "status", "retry", "cancel", "resolve-integrity", "watch-array", "backup-observe", "backup-status", "backup-preview", "backup-run", "backup-verify",
        "backup-health", "backup-health-no-wake", "backup-power-status", "backup-wake", "backup-standby", "backup-mount", "backup-unmount", "backup-power-test", "backup-daily-health", "backup-notify-test", "backup-retry", "backup-cancel",
        "backup-recover", "backup-acknowledge", "backup-migrate", "backup-cleanup-legacy", "backup-rollback", "backup-register", "music-read-broker"))
    parser.add_argument("--state-dir", type=Path, default=Path("/var/lib/torrent-guard-maintenance"))
    parser.add_argument("--config", type=Path, default=REMOTE_CONFIG)
    parser.add_argument("--music-reader-user", help="explicit non-root account allowed to obtain read receipts")
    parser.add_argument("--confirm-jobs-stopped", action="store_true",
                        help="operator has verified no SnapRAID/guarded script remains running")
    parser.add_argument('--confirm', action='store_true', help='explicitly authorize registration, migration, baseline acknowledgement, cleanup or rollback')
    parser.add_argument('--enable-backup', action='store_true', help='enable Thursday backups after migration validation')
    parser.add_argument('--migrate-pushover', action='store_true', help='copy legacy Pushover keys only when existing credentials are blank')
    parser.add_argument('--allow-large-delete', action='store_true', help='one manual run only: override stale deletion percentage after reviewing preview')
    parser.add_argument('--allow-tv-eviction', action='store_true', help='one manual run only: allow TV backup eviction for movie space')
    parser.add_argument('--require-mount', action='append', default=[], help='physical production mount to register')
    parser.add_argument('--smart-device', default='', help='explicit physical SMART by-id device for migration')
    parser.add_argument('--smart-device-type', default='', help='SMART bridge type, for example sat')
    parser.add_argument('--backup-mount', help='USB mountpoint for explicit registration')
    parser.add_argument('--allow-wake', action='store_true', help='explicitly allow waking the registered USB for manual SMART diagnostics')
    parser.add_argument('--full', action='store_true', help='checksum source and backup during verification')
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("This OMV coordinator must run as root")
    if args.command.startswith("library-"):
        from library_service import STATE as library_dir, status_report, tick as library_tick
        if args.command == "library-tick":
            return library_tick()
        try:
            report = status_report()
            if args.command == "library-review":
                report["initial_preview"] = root_config(library_dir / "preview.json")
            print(json.dumps(report, indent=2, ensure_ascii=True))
            return 0
        except (OSError, ValueError, RuntimeError, KeyError, TypeError):
            print("Library report unavailable. Verify enrollment and wait for a complete scan.", file=sys.stderr)
            return 1
    if args.command == "music-read-broker":
        try:
            music_read_broker(args.state_dir, args.music_reader_user)
            return 0
        except (OSError, ValueError, KeyError, RuntimeError):
            LOG.error("The Music Manager read broker could not start; inspect its private configuration")
            return 1
    if args.command == 'backup-observe':
        try:
            observe_backup(root_config(args.config), args.state_dir)
            return 0
        except (RuntimeError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            LOG.warning('USB observer could not finish or publish its latest status')
            return 1
    if args.command == 'watch-array':
        try:
            watch_array(root_config(args.config))
            return 0
        except (MaintenanceError, OSError, ValueError, KeyError, TypeError):
            LOG.error('Array monitor could not read its private configuration/state or save observations; inspect OMV')
            return 1
    from media_backup_common import notification_context
    notification_context(config_path=args.config)
    if args.command.startswith('backup-'):
        try:
            from media_backup_control import independent_health, configuration, snapshot, cancel
            if args.command == 'backup-cancel':
                cancel(args.state_dir)
                print('Cancellation requested; restoration waits for confirmed worker exit')
                return 0
            if args.command == 'backup-power-status':
                from media_backup_power import public_status
                print(json.dumps(public_status(configuration(root_config(args.config).get('media_backup'))), indent=2))
                return 0
            if args.command == 'backup-daily-health':
                report = independent_health(configuration(root_config(args.config).get('media_backup')),
                                            scheduled=args.command == 'backup-daily-health')
                print(json.dumps(report, indent=2))
                return 1 if report.get('fatal') else 0
            if args.command == 'backup-status':
                state = Coordinator(args.state_dir, DEFAULT_STATUS).state
                print(json.dumps(snapshot(configuration(root_config(args.config).get('media_backup')), state), indent=2))
                return 0
        except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
            print('Media backup error: ' + str(exc), file=sys.stderr)
            return 1
    try:
        private_directory(args.state_dir)
    except (MaintenanceError, OSError) as exc:
        parser.error(str(exc))
    with (args.state_dir / "lock").open("a") as lock:
        if args.command == "status":
            try:
                print(json.dumps(Coordinator(args.state_dir, DEFAULT_STATUS).state, indent=2))
            except (OSError, ValueError) as exc:
                print("Cannot read maintenance journal: " + str(exc), file=sys.stderr)
                return 1
            return 0
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if args.command != "tick":
                print("Maintenance is still running; retry was not applied", file=sys.stderr)
                return 1
            return 0
        try:
            coordinator = RemoteCoordinator(args.state_dir, root_config(args.config))
            coordinator.journal_fd = lock.fileno()
        except (MaintenanceError, OSError, ValueError) as exc:
            print("Cannot read maintenance journal; no jobs or restores attempted: " + str(exc), file=sys.stderr)
            return 1
        try:
            if args.command.startswith('backup-'):
                from media_backup_control import manual, preview, recover, register, backup_lock
                from media_backup_common import notify, STATE
                from media_backup_health import acknowledge_baseline
                from media_backup_migration import migrate, cleanup_legacy, rollback
                if args.command in ('backup-run', 'backup-retry'):
                    manual(coordinator, retry=args.command == 'backup-retry', allow_large_delete=args.allow_large_delete,
                           allow_tv_eviction=args.allow_tv_eviction)
                elif args.command == 'backup-recover':
                    if not args.confirm:
                        parser.error('backup-recover requires --confirm after reviewing worker and storage state')
                    recover(coordinator)
                else:
                    if coordinator.state and coordinator.state['active']:
                        raise MaintenanceError('Maintenance active; this operation requires an inactive session')
                    if args.command in ('backup-wake', 'backup-standby', 'backup-mount', 'backup-unmount', 'backup-power-test'):
                        from media_backup_control import array_job_lock
                        from media_backup_power import manual_operation
                        if args.command == 'backup-power-test' and not args.confirm:
                            parser.error('backup-power-test requires --confirm and an unmounted disk')
                        private_directory(STATE)
                        with backup_lock(), array_job_lock():
                            operation = args.command.removeprefix('backup-').replace('power-test', 'test')
                            print(json.dumps(manual_operation(coordinator.backup_settings, operation), indent=2))
                    elif args.command in ('backup-health', 'backup-health-no-wake'):
                        from media_backup_control import independent_health
                        report = independent_health(coordinator.backup_settings,
                            allow_wake=False if args.command == 'backup-health-no-wake' else True if args.allow_wake else None)
                        print(json.dumps(report, indent=2))
                        return 1 if report.get('fatal') else 0
                    elif args.command == 'backup-verify':
                        from media_backup_control import managed_verification
                        private_directory(STATE)
                        print(json.dumps(managed_verification(coordinator.backup_settings, full=args.full), indent=2))
                    elif args.command == 'backup-preview':
                        print(json.dumps(preview(coordinator.backup_settings)))
                    elif args.command == 'backup-notify-test':
                        if not notify('media-manager media backup test', 'OMV media backup notifications are configured'):
                            return 1
                    else:
                        if not args.confirm:
                            parser.error(args.command + ' requires --confirm; see docs/media-backup.md for effects and prerequisites')
                        private_directory(STATE)
                        if args.command == 'backup-migrate':
                            print(json.dumps(migrate(args.config, enable=args.enable_backup, migrate_credentials=args.migrate_pushover, smart_device=args.smart_device, smart_device_type=args.smart_device_type)))
                        elif args.command == 'backup-cleanup-legacy':
                            cleanup_legacy(coordinator.backup_settings)
                        elif args.command == 'backup-rollback':
                            rollback(args.config)
                        elif args.command == 'backup-register':
                            if not args.backup_mount:
                                parser.error('backup-register requires --backup-mount and registered physical --require-mount values')
                            register(args.config, args.require_mount, args.backup_mount)
                        elif args.command == 'backup-acknowledge':
                            with backup_lock():
                                acknowledge_baseline(coordinator.backup_settings)
            elif args.command == 'cancel':
                if not args.confirm_jobs_stopped:
                    parser.error('cancel requires --confirm-jobs-stopped after verifying actual host workers')
                from maintenance_cancel import cancel_session
                cancel_session(coordinator)
                print('Maintenance cancelled; original application states restored')
            elif args.command == 'resolve-integrity':
                if not args.confirm_jobs_stopped:
                    parser.error('resolve-integrity requires --confirm-jobs-stopped after manual recovery')
                coordinator.resolve_integrity()
                print('Integrity hold resolved; use explicit maintenance retry to resume jobs')
            elif args.command == "retry":
                if not args.confirm_jobs_stopped:
                    parser.error("retry requires --confirm-jobs-stopped after checking actual host processes")
                coordinator.authorize_retry()
            else:
                from media_backup_retention import deny_cleanup, refresh_idle

                if coordinator.state and coordinator.state.get("active"):
                    deny_cleanup()
                coordinator.tick()
                refresh_idle(args.state_dir, coordinator.state, APP_STARTUP_GRACE_SECONDS)
        except (RuntimeError, OSError, ValueError, KeyError, TypeError) as exc:
            failure = (coordinator.state or {}).get('job_failure', {}) if (coordinator.state or {}).get('active') else {}
            cancelling = bool(coordinator.state and coordinator.state.get('cancellation'))
            reason = str(exc)[:800] if cancelling or args.command == 'cancel' else failure.get('reason') or str(exc)[:800]
            detail = "Maintenance held: " + reason
            repeated = bool(coordinator.state and coordinator.state.get('detail') == detail)
            if coordinator.state and coordinator.state.get("active"):
                coordinator.state["detail"] = detail
                try:
                    coordinator.save()
                    if not cancelling:
                        coordinator.remote("failed")
                    else:
                        coordinator.publish_array()
                except (MaintenanceError, OSError, ValueError) as save_error:
                    print("Cannot publish maintenance hold: " + str(save_error), file=sys.stderr)
            if not repeated:
                print("Maintenance error: " + reason, file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
