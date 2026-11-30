"""Non-destructive legacy adoption, archived cleanup and explicit rollback on OMV."""

import json
import os
from pathlib import Path
import shutil
import stat
import time

from media_backup_common import STATE, atomic_json, cmd, require
from media_backup_control import backup_lock, configuration

LEGACY_CONFIG = Path("/etc/omv-media-backup/settings.json")
LEGACY_STATE = Path("/var/lib/omv-media-backup")
LEGACY_EXE = Path("/usr/local/sbin/omv-media-backup")
UNITS = (
    "omv-media-backup.timer",
    "omv-media-backup.service",
    "omv-media-backup-health.timer",
    "omv-media-backup-health.service",
    "omv-media-backup-initial.service",
)
ARCHIVE = STATE / "legacy-archive"
UNIT_DIRECTORY = Path("/etc/systemd/system")


def private_file(path: Path) -> None:
    """Reject symlinks, unexpected owners and writable privileged configuration."""
    details = path.lstat()
    require(
        stat.S_ISREG(details.st_mode)
        and details.st_uid == 0
        and not details.st_mode & 0o022,
        "Legacy artifact must be root-owned and non-writable: " + str(path),
    )


def unit_state(unit: str) -> dict:
    """Require explicit systemd evidence; missing optional units are harmless."""
    result = cmd(
        "systemctl",
        "show",
        "-p",
        "LoadState",
        "-p",
        "ActiveState",
        "-p",
        "FragmentPath",
        unit,
    )
    fields = dict(
        line.split("=", 1) for line in result.stdout.splitlines() if "=" in line
    )
    if (
        result.returncode in (0, 1, 4)
        and fields.get("LoadState") == "not-found"
        and fields.get("ActiveState") in (None, "inactive")
    ):
        return fields
    require(
        result.returncode == 0 and fields.get("LoadState") == "loaded",
        "Cannot inspect legacy unit: " + unit,
    )
    return fields


def inactive_units() -> None:
    """Treat active/activating/deactivating/unknown legacy jobs as unsafe."""
    for unit in UNITS:
        if unit.endswith(".timer"):
            continue
        fields = unit_state(unit)
        require(
            fields.get("LoadState") == "not-found"
            or fields.get("ActiveState") in ("inactive", "failed"),
            "Legacy service is active or unverified: " + unit,
        )


def archive_file(path: Path) -> None:
    """Save exact original files once; reruns never replace rollback evidence."""
    if not path.exists() and not path.is_symlink():
        return
    private_file(path)
    destination = ARCHIVE / path.relative_to("/")
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if destination.exists():
        return
    with path.open("rb") as source, destination.open("xb") as target:
        shutil.copyfileobj(source, target)
        target.flush()
        os.fsync(target.fileno())
    os.chmod(destination, 0o600)
    atomic_json(
        destination.with_name(destination.name + ".mode.json"),
        {"mode": stat.S_IMODE(path.stat().st_mode)},
    )


def disable_legacy_timers() -> None:
    """Stop scheduling only; never stop a running transfer or health service."""
    for unit in (UNITS[0], UNITS[2]):
        if unit_state(unit).get("LoadState") == "not-found":
            continue
        require(
            cmd("systemctl", "disable", "--now", unit).returncode == 0,
            "Cannot disable legacy timer: " + unit,
        )


def archive_transient_initial() -> None:
    """Preserve an inactive transient initial-run unit without recreating it."""
    unit = UNITS[-1]
    if (UNIT_DIRECTORY / unit).exists():
        return
    fields = unit_state(unit)
    if fields.get("LoadState") == "not-found":
        return
    fragment = Path(fields.get("FragmentPath", ""))
    require(
        fragment == Path("/run/systemd/transient") / unit,
        "Unrecognized initial backup unit fragment; inspect manually",
    )
    archive_file(fragment)


def migrate(
    config_path: Path,
    *,
    enable: bool,
    migrate_credentials: bool = False,
    smart_device: str = "",
    smart_device_type: str = ""
) -> dict:
    """Archive old host state and preview in place before enabling Thursday jobs."""
    from maintenance import root_config, private_directory, atomic_json as save_config

    private_directory(STATE)
    with backup_lock():
        inactive_units()
        current = root_config(config_path)
        receipt_path = STATE / "migration.json"
        if receipt_path.exists():
            receipt = json.loads(receipt_path.read_text())
            require(
                receipt.get("complete") is True,
                "Incomplete migration; inspect archived state before retrying",
            )
            return receipt
        legacy = root_config(LEGACY_CONFIG)
        # Flat v1.3 settings are retained; identity records are not guessed.
        require(
            not current.get("media_backup", {}).get("enabled"),
            "Disable existing integrated backup before migration",
        )
        candidate = dict(legacy, enabled=False, weekday="thursday")
        for key in ("smart_device", "smart_device_type"):
            if current.get("media_backup", {}).get(key):
                candidate[key] = current["media_backup"][key]
        if smart_device:
            candidate["smart_device"] = smart_device
        if smart_device_type:
            candidate["smart_device_type"] = smart_device_type
        candidate = configuration(candidate)
        archive_file(config_path)
        archive_file(LEGACY_CONFIG)
        archive_file(LEGACY_EXE)
        pushover = LEGACY_CONFIG.with_name("pushover.json")
        archive_file(pushover)
        if LEGACY_STATE.exists():
            private_directory(LEGACY_STATE)
            for root, directories, files in os.walk(LEGACY_STATE, followlinks=False):
                require(
                    not any((Path(root) / name).is_symlink() for name in directories),
                    "Symlink in legacy state",
                )
                for name in files:
                    archive_file(Path(root) / name)
        for unit in UNITS:
            archive_file(UNIT_DIRECTORY / unit)
        archive_transient_initial()
        # Disabling timers under the shared lock closes the transition race:
        # a competing legacy invocation either ran first or fails to acquire it.
        disable_legacy_timers()
        inactive_units()
        # Preview holds the same standalone lock, so call the mirror directly.
        import media_backup as engine

        previous = Path.cwd()
        try:
            mirror = engine.Mirror(candidate, plan=True)
            mirror.sync()
        finally:
            os.chdir(previous)
        baseline = LEGACY_STATE / "smart-baseline.json"
        if baseline.exists() and not (STATE / "smart-baseline.json").exists():
            old = json.loads(baseline.read_text())
            require(
                old.get("uuid") == candidate["backup_uuid"],
                "Legacy SMART baseline UUID differs",
            )
            atomic_json(STATE / "smart-baseline.json", old)
        for name in ("last-run.json", "last-health.json", "last-verify.json"):
            if (LEGACY_STATE / name).exists() and not (STATE / name).exists():
                atomic_json(STATE / name, json.loads((LEGACY_STATE / name).read_text()))
        for name in ("last-run.json", "last-health.json"):
            previous_report = LEGACY_STATE / name
            if (
                previous_report.exists()
                and not (STATE / "smart-incident.json").exists()
            ):
                previous = json.loads(previous_report.read_text())
                old_health = previous.get("smart_health", previous)
                if old_health.get("fatal") and "counter" in old_health["fatal"].lower():
                    sample = old_health.get("final", old_health.get("last_good", {}))
                    atomic_json(
                        STATE / "smart-incident.json",
                        {
                            "uuid": candidate["backup_uuid"],
                            "serial": sample.get("serial"),
                            "at": time.time(),
                            "legacy_incident": True,
                        },
                    )
        # Publish validated registration disabled before SMART acceptance, so a
        # migrated latched incident can be reviewed with backup-acknowledge.
        current["media_backup"] = candidate
        save_config(config_path, current, 0o600)
        import media_backup_health as health

        monitor = health.HealthMonitor(candidate, daily=True)
        monitor.sample()
        require(
            not monitor.fatal,
            "Required USB SMART validation failed; preserved baseline needs review",
        )
        if (
            migrate_credentials
            and not any(current.get("pushover", {}).values())
            and pushover.exists()
        ):
            credentials = root_config(pushover)
            settings = {
                "app_token": credentials.get("token", ""),
                "user_key": credentials.get("user", ""),
            }
            from maintenance import pushover_keys

            pushover_keys(settings)
            current["pushover"] = settings
        candidate["enabled"] = enable
        current["media_backup"] = configuration(candidate)
        save_config(config_path, current, 0o600)
        receipt = {
            "complete": True,
            "at": time.time(),
            "config": str(config_path),
            "backup_uuid": candidate["backup_uuid"],
            "weekly_day": "thursday",
        }
        atomic_json(receipt_path, receipt)
        return receipt


def cleanup_legacy(config: dict) -> None:
    """Remove only archived, byte-identical legacy units after integrated validation."""
    require((STATE / "migration.json").exists(), "Migrate and validate before cleanup")
    with backup_lock():
        inactive_units()
        report = json.loads((STATE / "last-run.json").read_text())
        require(
            report.get("status") == "complete" and report.get("session"),
            "A successful integrated coordinated backup is required before cleanup",
        )
        disable_legacy_timers()
        archive_transient_initial()
        initial = unit_state(UNITS[-1])
        if initial.get("LoadState") != "not-found":
            require(
                cmd("systemctl", "reset-failed", UNITS[-1]).returncode == 0,
                "Cannot retire inactive initial backup unit",
            )
        for unit in UNITS:
            path = UNIT_DIRECTORY / unit
            if path.exists():
                private_file(path)
                archived = ARCHIVE / path.relative_to("/")
                require(
                    archived.exists() and archived.read_bytes() == path.read_bytes(),
                    "Legacy unit differs from archive",
                )
                require(
                    not path.with_name(path.name + ".d").exists(),
                    "Legacy unit has custom drop-ins; inspect manually",
                )
                path.unlink()
        if LEGACY_EXE.exists():
            private_file(LEGACY_EXE)
            require(
                (ARCHIVE / LEGACY_EXE.relative_to("/")).read_bytes()
                == LEGACY_EXE.read_bytes(),
                "Legacy executable changed",
            )
            LEGACY_EXE.unlink()
        require(
            cmd("systemctl", "daemon-reload").returncode == 0, "systemd reload failed"
        )


def rollback(config_path: Path) -> None:
    """Restore archived host files only; leave both schedules disabled for review."""
    from maintenance import root_config, atomic_json as save_config

    with backup_lock():
        inactive_units()
        current = root_config(config_path)
        current["media_backup"] = dict(current.get("media_backup", {}), enabled=False)
        save_config(config_path, current, 0o600)
        disable_legacy_timers()
        require(
            ARCHIVE.is_dir() and not ARCHIVE.is_symlink(), "Missing rollback archive"
        )
        for original in (
            LEGACY_CONFIG,
            LEGACY_EXE,
            *(UNIT_DIRECTORY / unit for unit in UNITS),
        ):
            archived = ARCHIVE / original.relative_to("/")
            if not archived.exists():
                continue
            private_file(archived)
            if original.exists():
                private_file(original)
                require(
                    original.read_bytes() == archived.read_bytes(),
                    "Changed legacy artifact; refusing overwrite",
                )
                continue
            original.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with original.open("xb") as target:
                target.write(archived.read_bytes())
                target.flush()
                os.fsync(target.fileno())
            os.chmod(
                original,
                json.loads(
                    archived.with_name(archived.name + ".mode.json").read_text()
                )["mode"],
            )
        require(
            cmd("systemctl", "daemon-reload").returncode == 0, "systemd reload failed"
        )
