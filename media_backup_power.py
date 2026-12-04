"""OMV-only registered USB lifecycle; status reads never touch the backup disk.

Mutating callers hold the standalone backup lock. Manual/worker operations
also hold maintenance and array-writer locks. Normal unmount and confirmed worker
exit are prerequisites for standby; no deep sleep, reset or force-unmount exists.
The independent live_observation function is read-only and owns no power journal.
"""

from dataclasses import dataclass
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import time

import media_backup as engine
import media_backup_health as health
from media_backup_common import BackupError, STATE, atomic_json, cmd, notify, require

DEFAULTS = dict(
    enabled=True,
    unmount_after_use=True,
    mount_before_use=True,
    standby_after_backup=True,
    standby_after_verification=True,
    standby_after_failure=True,
    enforce_idle_standby=True,
    standby_timeout_minutes=30,
    daily_smart_allow_wake=False,
    backup_allow_wake=True,
    verification_allow_wake=True,
    manual_smart_allow_wake=True,
    method="smartctl",
    spinup_seconds=30,
    command_timeout_seconds=30,
)
FSTAB = Path("/etc/fstab")
MOUNTINFO = Path("/proc/self/mountinfo")
STANDBY_MAX_ATTEMPTS = 3
STANDBY_VERIFY_SECONDS = 10
IDLE_RETRY_SECONDS = 300
IDLE_HISTORY_LIMIT = 32
IDLE_RESULTS = {"observed", "maintenance_busy", "storage_busy", "mounted", "standby_requested",
                "standby_verified", "standby_unverified", "safety_unverified"}
PROCESS_LABEL = re.compile(r"[A-Za-z0-9_.+ -]{1,32}")
SYSFS = Path("/sys/dev/block")
ERRORS = {
    "device_missing",
    "identity_unverified",
    "probe_unsupported",
    "probe_failed",
    "device_type_required",
    "standby_unsupported",
    "standby_failed",
    "wake_failed",
    "mount_failed",
    "unmount_failed",
    "filesystem_busy",
    "flush_failed",
    "mount_required",
    "wake_forbidden",
    "timer_unsupported",
    "timer_failed",
    "mounted_standby_refused",
    "worker_active",
    "filesystem_unresponsive",
    "power_recovery_required",
}


def configuration(raw: dict | None) -> dict:
    """Validate a strict power policy, with no command strings or guessed devices."""
    raw = {} if raw is None else raw
    require(
        isinstance(raw, dict) and not set(raw) - set(DEFAULTS),
        "Invalid power_management settings",
    )
    settings = dict(DEFAULTS, **raw)
    for key, default in DEFAULTS.items():
        if type(default) is bool:
            require(
                type(settings[key]) is bool,
                "power_management." + key + " must be boolean",
            )
    require(
        settings["method"] in ("smartctl", "hdparm", "sg_start"),
        "Invalid USB standby method",
    )
    for key, low, high in (
        ("spinup_seconds", 0, 300),
        ("command_timeout_seconds", 5, 120),
        ("standby_timeout_minutes", 0, 330),
    ):
        require(
            type(settings[key]) is int and low <= settings[key] <= high,
            "Invalid power_management." + key,
        )
    minutes = settings["standby_timeout_minutes"]
    require(
        minutes <= 20 or minutes % 30 == 0,
        "Standby timeout must be 0..20 minutes or a multiple of 30 up to 330",
    )
    return settings


def policy(config: dict) -> dict:
    """Old frozen sessions without power settings retain their original behavior."""
    if "power_management" not in config:
        return dict(DEFAULTS, enabled=False)
    return configuration(config["power_management"])


def binding(config: dict) -> dict:
    """Bind capability caches to the UUID, persistent identifier and selected method."""
    return {
        "uuid": config.get("backup_uuid"),
        "device": config.get("smart_device"),
        "device_type": config.get("smart_device_type"),
        "method": policy(config)["method"],
    }


def saved(config: dict) -> dict:
    """Load host-local observations; never stat a mount or query SMART here."""
    path = STATE / "power-state.json"
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {
            "binding": binding(config),
            "power_state": "unknown",
            "connected": None,
            "mounted": None,
        }
    with os.fdopen(descriptor, "rb") as stream:
        details = os.fstat(stream.fileno())
        require(
            stat.S_ISREG(details.st_mode) and details.st_size <= 65536,
            "Unsafe power journal",
        )
        raw = stream.read(65537)
        require(len(raw) <= 65536, "Oversized power journal")
        record = json.loads(raw)
    require(isinstance(record, dict), "Invalid power journal")
    if record.get("binding") != binding(config):
        return {
            "binding": binding(config),
            "power_state": "unknown",
            "connected": None,
            "mounted": None,
        }
    return record


def save(config: dict, **observations) -> dict:
    """Persist local status before issuing notifications or another power command."""
    record = saved(config)
    record.update(observations, updated_at=time.time())
    atomic_json(STATE / "power-state.json", record)
    return record


def public_status(config: dict) -> dict:
    """Return only bounded cached metrics and fixed labels for dashboard reads."""
    record = saved(config)
    keys = (
        "connected",
        "mounted",
        "power_state",
        "updated_at",
        "last_wake_at",
        "last_standby_at",
        "last_smart_at",
        "last_temperature_c",
        "last_backup_peak_c",
        "standby_result",
        "last_error",
        "timer_result",
        "probe_result",
    )
    return dict(
        enabled=policy(config)["enabled"],
        **{key: record[key] for key in keys if key in record},
    )


@dataclass(frozen=True)
class Target:
    """Per-command kernel identity, not a persistently trusted /dev/sdX name."""

    partition: Path
    physical: Path
    device: str
    partition_number: int
    physical_number: int


def target(config: dict) -> Target:
    """Require the persistent whole-disk alias to match the registered filesystem."""
    partition, physical = health.resolve_device(config)
    alias = config.get("smart_device", "")
    require(
        alias.startswith("/dev/disk/by-id/"),
        "Power management requires a verified /dev/disk/by-id/ SMART device",
    )
    require(
        Path(alias).resolve(strict=True) == physical,
        "USB power device identity differs",
    )
    return Target(
        partition, physical, alias, partition.stat().st_rdev, physical.stat().st_rdev
    )


def unchanged(config: dict, expected: Target) -> None:
    """Re-resolve the UUID and by-id alias after each bounded command."""
    require(target(config) == expected, "USB identity changed during power operation")


def backing_disks(number: int, seen=None) -> set[int]:
    """Follow kernel partition/mapper topology without reading media or running blkid."""
    seen = set() if seen is None else seen
    require(number not in seen and len(seen) < 64, "Ambiguous block-device topology")
    seen.add(number)
    node = (SYSFS / f"{os.major(number)}:{os.minor(number)}").resolve(strict=True)
    if (node / "partition").exists():
        node = node.parent
    slaves = list((node / "slaves").iterdir())
    if slaves:
        result = set()
        for child in slaves:
            major, minor = (child / "dev").read_text().strip().split(":")
            result |= backing_disks(os.makedev(int(major), int(minor)), seen)
        return result
    major, minor = (node / "dev").read_text().strip().split(":")
    return {os.makedev(int(major), int(minor))}


def assert_safe_target(config: dict, expected: Target) -> None:
    """Exclude OS, all registered sources and every guarded data/parity device."""
    from torrent_guard_array import protected_array_paths

    disks = backing_disks(expected.physical_number)
    require(len(disks) == 1, "USB must identify one physical disk")
    protected = {"/"} | set(config.get("required_mounts", {}))
    array_paths = {row["path"] for row in protected_array_paths()}
    protected |= array_paths
    require(
        config["backup_uuid"]
        not in {
            item.get("identity") for item in config.get("required_mounts", {}).values()
        },
        "USB UUID belongs to a registered source",
    )
    for path in protected:
        if path != "/":
            require(
                engine.mount_info(path).get("target") != "/",
                "Production mount availability is unverified",
            )
        number = Path(path).stat().st_dev
        require(
            not disks & backing_disks(number),
            "Power target overlaps production or OS storage",
        )
    unchanged(config, expected)


def mounted(config: dict) -> bool:
    """Inspect the kernel mount table only; an unmounted sleeping disk is untouched."""
    expected = config["backup_mount"]
    require(
        isinstance(expected, str) and expected.startswith("/") and expected != "/",
        "Invalid USB mountpoint",
    )
    for line in MOUNTINFO.read_text().splitlines():
        columns = line.split()
        mountpoint = re.sub(
            r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), columns[4]
        )
        if mountpoint == expected:
            return True
    return False


def parse_probe(result) -> str:
    """Exit 2 alone is not standby; require explicit JSON power mode evidence."""
    try:
        data = json.loads(result.stdout)
    except (ValueError, TypeError):
        data = {}
    if not isinstance(data, dict):
        return "failed"
    details = data.get("smartctl") or {}
    if not isinstance(details, dict):
        return "failed"
    mode = data.get("power_mode") or {}
    if not isinstance(mode, dict):
        return "failed"
    names = {str(mode["name"]).upper()} if isinstance(mode.get("name"), str) else set()
    # smartctl 7.3 predates power_mode JSON fields. -j=o includes its original
    # power-only output without adding any device command. Accept exact native
    # lines and matching exit status, never infer standby from exit code alone.
    output = details.get("output", [])
    messages = details.get("messages", [])
    if not isinstance(output, list) or not isinstance(messages, list):
        return "failed"
    lines = [line for line in output if isinstance(line, str)]
    lines += [item["string"] for item in messages if isinstance(item, dict) and isinstance(item.get("string"), str)]
    for line in lines:
        match = re.fullmatch(r"Device is in (STANDBY(?:_[YZ])?|IDLE(?:_[ABC])?|ACTIVE or IDLE) mode(?:, exit\((\d+)\))?", line.strip())
        if match:
            if match[2] is not None and int(match[2]) != result.returncode:
                return "failed"
            names.add(match[1].upper())
    if len(names) > 1:
        return "failed"
    name = next(iter(names), "")
    if result.returncode == 3 and name in ("STANDBY", "STANDBY_Y", "STANDBY_Z"):
        return "standby"
    if result.returncode == 0 and name in ("IDLE", "IDLE_A", "IDLE_B", "IDLE_C"):
        return "idle"
    if result.returncode == 0 and name in ("ACTIVE", "ACTIVE OR IDLE", "ACTIVE_NV_UP"):
        return "active"
    if result.returncode == 0:
        return "unsupported"
    messages = " ".join(lines).lower() + " " + str(result.stderr).lower()
    if any(
        term in messages
        for term in (
            "not implemented",
            "not supported",
            "unknown value",
            "unsupported",
            "unrecognized option",
        )
    ):
        return "unsupported"
    return "failed"


def parse_live_probe(result) -> str:
    """Parse the plain non-waking command; status 2 requires explicit standby text.

    Unlike the lifecycle's JSON query with custom exit statuses, the dashboard
    uses smartctl's default standby exit status. Errors can also return 2, so
    neither that code nor successful execution alone establishes a power state.
    """
    modes = set()
    for line in result.stdout.splitlines():
        match = re.fullmatch(
            r"Device is in (STANDBY(?:_[YZ])?|IDLE(?:_[ABC])?|ACTIVE or IDLE) mode"
            r"(?:, exit\((\d+)\))?", line.strip()
        )
        if match:
            if match[2] is not None and int(match[2]) != result.returncode:
                return "failed"
            modes.add(match[1].upper())
    if len(modes) != 1:
        message = (result.stdout + " " + result.stderr).lower()
        if not modes and any(term in message for term in (
                "not implemented", "not supported", "unknown value", "unsupported",
                "unrecognized option")):
            return "unsupported"
        return "failed"
    mode = modes.pop()
    if result.returncode == 2 and mode in ("STANDBY", "STANDBY_Y", "STANDBY_Z"):
        return "standby"
    if result.returncode == 0 and mode in ("IDLE", "IDLE_A", "IDLE_B", "IDLE_C"):
        return "idle"
    if result.returncode == 0 and mode == "ACTIVE OR IDLE":
        return "active"
    return "failed"


def live_observation(config: dict) -> dict:
    """Read kernel mounts and explicit non-waking SAT power state without writes.

    This telemetry path deliberately does not use save(): backup workers own the
    power journal. No filesystem access, SMART autodetection or fallback is allowed.
    """
    observed = {"observed_at": time.time(), "connected": None,
                "mounted": None, "power_state": "unknown"}
    try:
        observed["mounted"] = mounted(config)
        disk = target(config)
        observed["connected"] = True
        if observed['mounted']:
            # A different filesystem at the configured directory is not the USB.
            observed['mounted'] = None
            for line in MOUNTINFO.read_text().splitlines():
                columns = line.split()
                mountpoint = re.sub(r'\\([0-7]{3})', lambda match: chr(int(match[1], 8)), columns[4])
                if mountpoint == config['backup_mount']:
                    major, minor = map(int, columns[2].split(':'))
                    if os.makedev(major, minor) == disk.partition_number:
                        observed['mounted'] = True
                    break
        if not config.get("smart_device_type"):
            observed["last_error"] = "device_type_required"
            return observed
        result = cmd("smartctl", "-n", "standby", "-d",
                     config["smart_device_type"], disk.device,
                     timeout=min(20, policy(config)["command_timeout_seconds"]))
        unchanged(config, disk)
        mode = parse_live_probe(result)
        observed.update(probe_result=mode,
                        power_state=mode if mode in ("active", "idle", "standby") else "unknown",
                        last_error=None if mode in ("active", "idle", "standby") else "probe_" + mode)
    except FileNotFoundError:
        if observed['connected']:
            observed.update(last_error='probe_unsupported', probe_result='unsupported')
        else:
            observed.update(connected=False, last_error="device_missing")
    except (OSError, BackupError, ValueError, subprocess.SubprocessError):
        observed.update(power_state="unknown", last_error="identity_unverified")
    return observed


def probe(config: dict, *, retest=False) -> dict:
    """Query power without autodetection; unsupported bridges are not polled again."""
    record = saved(config)
    try:
        disk = target(config)
    except FileNotFoundError:
        return save(
            config,
            connected=False,
            power_state="unknown",
            probe_result="failed",
            last_error="device_missing",
        )
    except (OSError, BackupError, ValueError, subprocess.SubprocessError):
        return save(
            config,
            connected=None,
            power_state="unknown",
            probe_result="failed",
            last_error="identity_unverified",
        )
    if not config.get("smart_device_type"):
        return save(
            config,
            connected=True,
            power_state="unknown",
            probe_result="unsupported",
            last_error="device_type_required",
        )
    if record.get("probe_result") == "unsupported" and record.get("probe_format") == 2 and not retest:
        return save(config, connected=True, mounted=mounted(config))
    try:
        result = cmd(
            "smartctl",
            "-j=o",
            "-n",
            "standby,3,5",
            "-d",
            config["smart_device_type"],
            disk.device,
            timeout=policy(config)["command_timeout_seconds"],
        )
        unchanged(config, disk)
        state = parse_probe(result)
        return save(
            config,
            connected=True,
            mounted=mounted(config),
            power_state=state if state in ("active", "idle", "standby") else "unknown",
            probe_result=state,
            probe_format=2,
            last_error=(
                None if state in ("active", "idle", "standby") else "probe_" + state
            ),
            **(
                {"monitor_notice": None}
                if state in ("active", "idle", "standby")
                else {}
            ),
        )
    except FileNotFoundError:
        return save(
            config,
            connected=True,
            power_state="unknown",
            probe_result="unsupported",
            last_error="probe_unsupported",
        )
    except (OSError, BackupError, ValueError, subprocess.SubprocessError):
        return save(
            config,
            connected=None,
            power_state="unknown",
            probe_result="failed",
            last_error="probe_failed",
        )


def run(config: dict, expected: Target, arguments: list[str]):
    """Execute fixed argv with bounded command time and identity revalidation."""
    unchanged(config, expected)
    result = cmd(*arguments, timeout=policy(config)["command_timeout_seconds"])
    unchanged(config, expected)
    return result


def unsupported(result) -> bool:
    """Remember capability refusal, distinguishing it from generic I/O failure."""
    text = (result.stdout + " " + result.stderr).lower()
    return any(
        word in text
        for word in (
            "not supported",
            "unsupported",
            "not implemented",
            "invalid field in cdb",
            "unrecognized option",
        )
    )


def timer_value(minutes: int) -> int:
    """Encode only exact ATA timer intervals; zero disables the inactivity timer."""
    return minutes * 12 if minutes <= 20 else 240 + minutes // 30


def set_timer(config: dict, disk: Target, *, retest=False) -> None:
    """Program the timer only while already awake; never retry a known refusal."""
    record = saved(config)
    if record.get("timer_result") == "unsupported" and not retest:
        return
    settings = policy(config)
    value = timer_value(settings["standby_timeout_minutes"])
    dtype = config.get("smart_device_type")
    if not dtype:
        save(config, timer_result="unsupported")
        return
    result = run(
        config,
        disk,
        ["smartctl", "-s", "standby," + str(value), "-d", dtype, disk.device],
    )
    outcome = (
        "configured"
        if result.returncode == 0
        else "unsupported" if unsupported(result) else "failed"
    )
    save(config, timer_result=outcome)
    if outcome == "failed":
        save(config, last_error="timer_failed")


def wake(config: dict, *, retest=False, cancelled=None, parent=None) -> dict:
    """Read one registered USB block to spin up without modifying media or firmware."""
    disk = target(config)
    assert_safe_target(config, disk)
    state = probe(config, retest=retest)
    if state.get("power_state") not in ("active", "idle"):
        result = run(
            config,
            disk,
            [
                "dd",
                "if=/dev/disk/by-uuid/" + config["backup_uuid"],
                "of=/dev/null",
                "bs=4096",
                "count=1",
                "iflag=direct",
                "status=none",
            ],
        )
        require(result.returncode == 0, "USB wake failed")
        deadline = time.monotonic() + policy(config)["spinup_seconds"]
        while time.monotonic() < deadline:
            require(cancelled is None or not cancelled.is_set(), "USB wake cancelled")
            require(
                parent is None or os.getppid() == parent,
                "Coordinator exited during USB spin-up",
            )
            time.sleep(min(0.25, max(0, deadline - time.monotonic())))
    unchanged(config, disk)
    set_timer(config, disk, retest=retest)
    state = probe(config, retest=retest)
    return save(
        config,
        connected=True,
        last_wake_at=time.time(),
        power_state=state.get("power_state", "unknown"),
    )


def registered_mount(config: dict) -> None:
    """Mount only the matching existing OMV fstab entry; never create a fallback tree."""
    disk = target(config)
    assert_safe_target(config, disk)
    if mounted(config):
        engine.backup_mount(config)
        save(config, mounted=True)
        return
    info = FSTAB.lstat()
    require(
        stat.S_ISREG(info.st_mode)
        and info.st_uid == os.geteuid()
        and not info.st_mode & 0o022,
        "Unsafe OMV fstab",
    )
    require(info.st_size <= 1024 * 1024, "Oversized OMV fstab")
    entries = []
    for line in FSTAB.read_text().splitlines():
        fields = line.split()
        if not fields or fields[0].startswith("#") or len(fields) < 4:
            continue
        decode = lambda text: re.sub(
            r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), text
        )
        if decode(fields[1]) == config["backup_mount"]:
            entries.append([decode(value) for value in fields[:4]])
    require(
        len(entries) == 1 and entries[0][2] in ("xfs", "ext4"),
        "Registered OMV USB mount entry is missing or ambiguous",
    )
    source = entries[0][0]
    if source.startswith("UUID="):
        require(
            source[5:] == config["backup_uuid"],
            "OMV mount UUID differs from registered USB",
        )
    else:
        require(
            source.startswith("/dev/")
            and Path(source).resolve(strict=True) == disk.partition,
            "OMV mount source differs from registered USB",
        )
    require(
        not {"bind", "rbind"} & set(entries[0][3].split(",")),
        "USB bind mounts are not supported",
    )
    path = Path(config["backup_mount"])
    require(
        path.resolve(strict=True) == path and path.is_dir(),
        "Unsafe or missing USB mountpoint",
    )
    result = run(config, disk, ["mount", "--", str(path)])
    require(result.returncode == 0 and mounted(config), "USB mount failed")
    engine.backup_mount(config)
    save(config, mounted=True)


def prepare(config: dict, *, operation="backup", cancelled=None, parent=None) -> None:
    """Wake/mount before full SMART and mirror validation, under inherited locks."""
    settings = policy(config)
    if not settings["enabled"]:
        return
    allow = (
        settings["verification_allow_wake"]
        if operation == "verify"
        else settings["backup_allow_wake"]
    )
    state = probe(config)
    if allow:
        wake(config, cancelled=cancelled, parent=parent)
    else:
        require(
            state.get("power_state") in ("active", "idle"),
            "USB wake forbidden by policy",
        )
    if not mounted(config):
        require(settings["mount_before_use"], "USB mount required by policy")
        registered_mount(config)
    engine.backup_mount(config)
    save(config, mounted=True)


def unmount(config: dict) -> dict:
    """Flush and normally unmount only after positive no-user evidence."""
    disk = target(config)
    assert_safe_target(config, disk)
    if not mounted(config):
        return save(config, mounted=False)
    path, _ = engine.backup_mount(config)
    result = run(config, disk, ["sync", "-f", str(path)])
    require(result.returncode == 0, "USB flush failed")
    users = run(config, disk, ["fuser", "-m", "--", str(path)])
    require(
        users.returncode == 1 and not users.stdout.strip() and not users.stderr.strip(),
        "USB filesystem busy or usage unverified",
    )
    engine.backup_mount(config)
    result = run(config, disk, ["umount", "--", str(path)])
    if result.returncode and "busy" in result.stderr.lower():
        raise BackupError("USB filesystem busy")
    require(result.returncode == 0 and not mounted(config), "USB normal unmount failed")
    return save(config, mounted=False)


def standby(config: dict, *, retest=False, before_request=None, observe=None) -> dict:
    """Try ordinary standby at most three times, verifying after ten seconds each."""
    disk = target(config)
    assert_safe_target(config, disk)
    require(not mounted(config), "Mounted USB standby refused")
    settings = policy(config)
    record = saved(config)
    if record.get("standby_result") == "unsupported" and not retest:
        return record
    method = settings["method"]
    if method == "smartctl":
        require(
            config.get("smart_device_type"), "Explicit USB SMART device type required"
        )
        arguments = [
            "smartctl",
            "-s",
            "standby,now",
            "-d",
            config["smart_device_type"],
            disk.device,
        ]
    elif method == "hdparm":
        arguments = ["hdparm", "-y", disk.device]
    else:
        arguments = ["sg_start", "--stop", disk.device]
    for attempt in range(1, STANDBY_MAX_ATTEMPTS + 1):
        # A failed sleep request can leave the device active. Every new request
        # still requires the original device and fresh unmounted/protection checks.
        unchanged(config, disk)
        assert_safe_target(config, disk)
        require(not mounted(config), "Mounted USB standby refused")
        if before_request is not None:
            before_request()
        save(config, standby_attempts=attempt, standby_result="unverified", last_error=None)
        result = run(config, disk, arguments)
        if result.returncode and unsupported(result):
            return save(config, standby_result="unsupported", last_error="standby_unsupported",
                        power_state="unknown")
        save(config, mounted=False, standby_result="unverified",
             last_error="standby_failed" if result.returncode else None)
        # The lock remains held during settling. Identity checks touch device
        # metadata only; the subsequent power query explicitly cannot wake USB.
        time.sleep(STANDBY_VERIFY_SECONDS)
        unchanged(config, disk)
        if observe is None:
            observed = probe(config, retest=retest)
        else:
            observed = observe()
            save(config, **{key: observed[key] for key in
                            ("mounted", "connected", "power_state", "probe_result", "last_error")
                            if key in observed})
        if observed.get("mounted") is True:
            return save(config, standby_result="unverified", last_error="mounted_standby_refused")
        if observed.get("power_state") == "standby" and observed.get("probe_result") == "standby":
            return save(config, standby_result="verified", last_error=None, last_standby_at=time.time())
        if (observed.get("power_state") not in ("active", "idle")
                or observed.get("probe_result") not in ("active", "idle")):
            # Unknown/disconnected/unsupported is not proof of a still-spinning
            # disk. Preserve the observation and never issue blind retries.
            return save(config, standby_result="unverified")
    return save(config, standby_result="failed", last_error="standby_failed")


def idle_watch_enabled(config: dict) -> bool:
    """Keep explicit USB power enrollment as the boundary for background actions."""
    settings = policy(config)
    return bool(config.get("enabled") and settings["enabled"] and settings["enforce_idle_standby"])


def validate_idle_history(events: list) -> list:
    """Validate fixed, bounded wake evidence before storing or publishing it."""
    require(isinstance(events, list) and len(events) <= IDLE_HISTORY_LIMIT, "Invalid USB wake history")
    for event in events:
        require(isinstance(event, dict) and set(event) == {"at", "result", "holders", "io_activity"}
                and type(event["at"]) in (int, float) and 0 < event["at"] < 10**12
                and event["result"] in IDLE_RESULTS and event["io_activity"] in (True, False, None)
                and (event["io_activity"] is None or type(event["io_activity"]) is bool)
                and isinstance(event["holders"], list) and len(event["holders"]) <= 8
                and all(isinstance(label, str) and PROCESS_LABEL.fullmatch(label)
                        for label in event["holders"]), "Invalid USB wake observation")
    return events


def idle_history(path: Path, config: dict) -> dict:
    """Load the private monitor state for the same registered USB device."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {"binding": binding(config), "episode": False, "attempt_at": 0, "events": []}
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o077,
                "Unsafe private USB wake history")
        raw = stream.read(32769)
    require(len(raw) <= 32768, "USB wake history exceeds its bound")
    record = json.loads(raw)
    require(isinstance(record, dict) and set(record) == {"binding", "episode", "attempt_at", "events"}
            and type(record["episode"]) is bool and type(record["attempt_at"]) in (int, float)
            and 0 <= record["attempt_at"] < 10**12, "Invalid USB wake history state")
    validate_idle_history(record["events"])
    require(not record["episode"] or bool(record["events"]), "USB wake episode has no observation")
    if record["binding"] != binding(config):
        return {"binding": binding(config), "episode": False, "attempt_at": 0, "events": []}
    return record


def usb_block_members(disk: Target) -> tuple[set[int], list[str], Path]:
    """Resolve the selected disk and all partitions using kernel metadata only."""
    node = (SYSFS / f"{os.major(disk.physical_number)}:{os.minor(disk.physical_number)}").resolve(strict=True)
    members = [node, *(child for child in sorted(node.iterdir()) if (child / "partition").is_file())]
    numbers, paths = set(), []
    require(len(members) <= 64, "USB partition topology is oversized")
    for member in members:
        require(not any((member / "holders").iterdir()), "USB has an active block-device holder")
        major, minor = map(int, (member / "dev").read_text().strip().split(":"))
        number = os.makedev(major, minor)
        device = Path("/dev") / member.name
        info = device.stat()
        require(stat.S_ISBLK(info.st_mode) and info.st_rdev == number, "USB block node identity changed")
        numbers.add(number)
        paths.append(str(device))
    require({disk.physical_number, disk.partition_number} <= numbers, "USB partition identity is incomplete")
    return numbers, paths, node / "stat"


def usb_mounted_anywhere(numbers: set[int]) -> bool:
    """Detect every USB partition mount in this namespace without filesystem reads."""
    for line in MOUNTINFO.read_text().splitlines():
        major, minor = map(int, line.split()[2].split(":"))
        if os.makedev(major, minor) in numbers:
            return True
    return False


def usb_openers(paths: list[str], *, claim=None) -> set[int]:
    """Read exact block-node users without touching the payload filesystem."""
    from media_backup_common import ACTIVE_LOCK_FDS
    # The diagnostic must not report its own inherited device claim as a user.
    inherited = claim in ACTIVE_LOCK_FDS
    if inherited:
        ACTIVE_LOCK_FDS.discard(claim)
    try:
        result = cmd("fuser", "--", *paths, timeout=5)
    finally:
        if inherited:
            ACTIVE_LOCK_FDS.add(claim)
    if result.returncode == 1 and not result.stdout.strip() and not result.stderr.strip():
        return set()
    tokens = result.stdout.split()
    require(result.returncode == 0 and tokens and len(tokens) <= 256
            and all(token.isascii() and token.isdecimal() and len(token) <= 10 for token in tokens),
            "USB raw device users could not be verified")
    return {int(token) for token in tokens} - {os.getpid()}


def holder_labels(pids: set[int]) -> list[str]:
    """Record short process names as observed holders, never as proven wake causes."""
    labels = set()
    for pid in sorted(pids)[:32]:
        try:
            name = (Path("/proc") / str(pid) / "comm").read_text().strip()
        except (OSError, UnicodeError):
            continue
        if PROCESS_LABEL.fullmatch(name):
            labels.add(name)
    return sorted(labels)[:8]


def usb_io_sample(path: Path) -> tuple[int, ...]:
    """Compare block counters and in-flight work without issuing disk IO."""
    values = tuple(map(int, path.read_text().split()))
    require(len(values) in (11, 15, 17) and all(value >= 0 for value in values),
            "USB kernel IO counters could not be verified")
    return values


def standby_unattended(config: dict, event: dict, reserve) -> str:
    """Return an awake drive to standby only after verifying exclusive idle access."""
    from media_backup_common import ACTIVE_LOCK_FDS
    disk = target(config)
    numbers, paths, counters = usb_block_members(disk)
    if mounted(config) or usb_mounted_anywhere(numbers):
        return "mounted"
    assert_safe_target(config, disk)
    pids = usb_openers(paths)
    event["holders"] = holder_labels(pids)
    if pids:
        return "storage_busy"
    before = usb_io_sample(counters)
    time.sleep(2)
    after = usb_io_sample(counters)
    # Index 8 is IO in progress. Also compare all counters so a completed
    # request during the observation window cannot look like an idle disk.
    event["io_activity"] = bool(before[8] or after[8] or before != after)
    if event["io_activity"]:
        return "storage_busy"
    observed = live_observation(config)
    if observed["connected"] is True and observed["power_state"] == "standby":
        return "standby_verified"
    require(observed["connected"] is True and observed["mounted"] is False
            and observed["power_state"] in ("active", "idle"), "USB power or mount state changed")
    # An exclusive whole-disk claim prevents a competing mount or mapper
    # claim during standby. Open it only after a positive awake observation.
    descriptor = os.open(disk.physical, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_EXCL)
    try:
        info = os.fstat(descriptor)
        require(stat.S_ISBLK(info.st_mode) and info.st_rdev == disk.physical_number,
                "USB exclusive claim changed identity")

        def before_request():
            unchanged(config, disk)
            require(usb_block_members(disk) == (numbers, paths, counters)
                    and not usb_mounted_anywhere(numbers) and not usb_openers(paths, claim=descriptor)
                    and usb_io_sample(counters) == after, "USB is no longer idle")

        event["result"] = "standby_requested"
        reserve()
        # A child that outlives this observer continues to exclude new mounts.
        ACTIVE_LOCK_FDS.add(descriptor)
        result = standby(config, before_request=before_request, observe=lambda: live_observation(config))
        return "standby_verified" if result.get("standby_result") == "verified" else "standby_unverified"
    finally:
        ACTIVE_LOCK_FDS.discard(descriptor)
        os.close(descriptor)


def watch_idle_usb(config: dict, observed: dict, state: dict, state_directory: Path,
                   path: Path) -> tuple[dict, list]:
    """Record awake episodes independently and reserve bounded unattended actions."""
    from media_backup_common import ACTIVE_LOCK_FDS
    from media_backup_control import array_job_lock, backup_lock, process_alive

    record = idle_history(path, config)
    mode = observed["power_state"]
    if mode == "standby" and record["episode"]:
        record.update(episode=False, attempt_at=0)
        atomic_json(path, record)
    if mode not in ("active", "idle") or observed.get("connected") is not True:
        return observed, record["events"]
    phase = state.get("jobs", {}).get("media_backup")
    if state.get("active") and (phase == "running" or state.get("backup_process_terminated") is False):
        return observed, record["events"]

    now = time.time()
    if not record["episode"]:
        record["events"] = [*record["events"], {"at": now, "result": "observed",
                              "holders": [], "io_activity": None}][-IDLE_HISTORY_LIMIT:]
        record.update(episode=True, attempt_at=0)
        atomic_json(path, record)
    event = record["events"][-1]
    if record["attempt_at"] and now < record["attempt_at"] + IDLE_RETRY_SECONDS:
        return observed, record["events"]
    if observed.get("mounted") is True:
        event["result"] = "mounted"
        atomic_json(path, record)
        return observed, record["events"]

    def persist():
        atomic_json(path, record)

    def reserve():
        record["attempt_at"] = now
        persist()

    try:
        descriptor = os.open(state_directory / "lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "r+") as journal:
            info = os.fstat(journal.fileno())
            require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022,
                    "Unsafe maintenance exclusion lock")
            fcntl.flock(journal, fcntl.LOCK_EX | fcntl.LOCK_NB)
            ACTIVE_LOCK_FDS.add(journal.fileno())
            try:
                with backup_lock(), array_job_lock():
                    from maintenance import root_config
                    journal_path = state_directory / "state.json"
                    current = root_config(journal_path) if os.path.lexists(journal_path) else {}
                    require(not current or (type(current.get("active")) is bool
                            and isinstance(current.get("jobs"), dict)), "USB worker journal is unverified")
                    identity = current.get("backup_process")
                    require(identity is None or (isinstance(identity, dict)
                            and set(identity) == {"pid", "boot", "start"}
                            and type(identity["pid"]) is int and identity["pid"] > 0
                            and isinstance(identity["boot"], str)
                            and re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", identity["boot"])
                            and isinstance(identity["start"], str) and identity["start"].isdecimal()),
                            "USB worker identity is unverified")
                    if (current.get("jobs", {}).get("media_backup") == "running"
                            or current.get("backup_process_terminated") is False
                            or identity is not None and process_alive(identity)):
                        event["result"] = "maintenance_busy"
                    else:
                        try:
                            event["result"] = standby_unattended(config, event, reserve)
                        except (OSError, BackupError, ValueError, subprocess.SubprocessError):
                            event["result"] = "safety_unverified"
                        observed = live_observation(config)
            finally:
                ACTIVE_LOCK_FDS.discard(journal.fileno())
    except BlockingIOError:
        event["result"] = "maintenance_busy"
    except (RuntimeError, OSError, ValueError):
        event["result"] = "safety_unverified"
    if observed["power_state"] == "standby" or event["result"] == "standby_verified":
        record.update(episode=False, attempt_at=0)
    persist()
    return observed, record["events"]


def finish(
    config: dict,
    *,
    operation="backup",
    success=True,
    workers_terminated=False,
    storage_responsive=True,
    explicit=False,
) -> dict:
    """Best-effort power cleanup after reaping, without changing backup success."""
    settings = policy(config)
    if not settings["enabled"]:
        return {"enabled": False, "standby_result": "disabled"}
    require(
        workers_terminated, "USB worker termination must be confirmed before cleanup"
    )
    if not storage_responsive:
        save(
            config, last_error="filesystem_unresponsive", standby_result="not_requested"
        )
        notify(
            "USB backup power warning",
            "USB cleanup deferred because storage responsiveness is unverified. No standby requested.",
            1,
        )
        return public_status(config)
    try:
        if settings["unmount_after_use"] or explicit:
            unmount(config)
        should_standby = (
            (
                settings["standby_after_verification"]
                if operation == "verify"
                else settings["standby_after_backup"]
            )
            if success
            else settings["standby_after_failure"]
        )
        if should_standby or explicit:
            require(not mounted(config), "Mounted USB standby refused")
            record = standby(config)
            if record.get("standby_result") in ("failed", "unsupported", "unverified"):
                notify(
                    "USB backup power warning",
                    "Backup has ended; USB standby "
                    + record["standby_result"]
                    + ". Inspect OMV power status.",
                    1,
                )
            return public_status(config)
        return public_status(config)
    except (OSError, BackupError, ValueError, subprocess.SubprocessError) as exc:
        message = str(exc).lower()
        code = (
            "filesystem_busy"
            if "busy" in message
            else (
                "flush_failed"
                if "flush" in message
                else "unmount_failed" if "unmount" in message else "identity_unverified"
            )
        )
        save(config, last_error=code, standby_result="not_requested")
        notify(
            "USB backup power warning",
            "USB power cleanup could not safely finish ("
            + code
            + "). No forced unmount or standby was attempted.",
            1,
        )
        return public_status(config)


def record_health(config: dict, reading: dict, peak=None) -> None:
    """Preserve actual SMART timestamps and temperatures independently of power state."""
    if reading.get("status") == "passed":
        values = {"last_smart_at": reading.get("timestamp", time.time())}
        if type(reading.get("temperature_c")) is int:
            values["last_temperature_c"] = reading["temperature_c"]
        if peak is not None:
            values["last_backup_peak_c"] = peak
        save(config, **values)


def manual_operation(config: dict, operation: str, *, allow_wake=None) -> dict:
    """Run one explicit operator action under caller-held maintenance/USB locks."""
    require(policy(config)["enabled"], "USB power management is disabled")
    if operation == "wake":
        return wake(config)
    if operation == "mount":
        require(policy(config)["backup_allow_wake"], "USB wake forbidden by policy")
        wake(config)
        registered_mount(config)
        return public_status(config)
    if operation == "unmount":
        unmount(config)
        return public_status(config)
    if operation == "standby":
        return finish(config, workers_terminated=True, explicit=True)
    require(operation == "test", "Unknown USB power operation")
    require(
        not mounted(config),
        "Compatibility test requires an already unmounted USB filesystem",
    )
    # Explicit compatibility testing may retry previously unsupported commands.
    probe(config, retest=True)
    result = None
    try:
        wake(config, retest=True)
        registered_mount(config)
        monitor = health.HealthMonitor(config, daily=True)
        monitor.sample()
        require(not monitor.fatal, "USB compatibility SMART check failed")
        record_health(config, monitor.latest)
    finally:
        # Queries above are synchronous; no monitor thread or media writer exists.
        try:
            unmount(config)
            standby(config, retest=True)
        except (OSError, BackupError, ValueError, subprocess.SubprocessError):
            save(config, last_error="unmount_failed", standby_result="not_requested")
        result = public_status(config)
    require(
        result.get("standby_result") == "verified",
        "USB standby compatibility remains unverified; inspect power status",
    )
    return result


def monitoring_notice(config: dict, code: str) -> None:
    """Warn once per changed non-waking monitoring incident, never for standby."""
    record = saved(config)
    if record.get("monitor_notice") != code:
        save(config, monitor_notice=code)
        notify(
            "USB SMART monitoring warning",
            "Non-waking USB monitoring unavailable ("
            + code
            + "); inspect OMV power status. Stored measurements are historical.",
            1,
        )
