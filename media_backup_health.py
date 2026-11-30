"""USB SMART interpretation, latched baselines and cooperative thermal protection."""

import json
import re
import shutil
import stat
import subprocess
import threading
import time
from pathlib import Path

from media_backup_common import (
    BackupError,
    STATE,
    atomic_json,
    cmd,
    log,
    notify,
    require,
)

HEALTH_DEFAULTS = dict(
    smart_required=True,
    smart_poll_seconds=300,
    temperature_warn_c=45,
    temperature_pause_c=55,
    temperature_resume_below_c=45,
    temperature_abort_c=60,
    max_thermal_pause_seconds=3600,
    smart_device="",
    smart_device_type="",
)

COUNTERS = (
    "timeout_1",
    "timeout_2",
    "timeout_3",
    "pending",
    "reallocated",
    "uncorrectable",
    "reported_uncorrectable",
    "hardware_resets",
    "command_resets",
    "asr",
    "crc",
)
ABORT_COUNTERS = set(COUNTERS)


def elapsed_text(seconds):
    """Render a human-readable backup duration without altering timer precision."""
    h, rem = divmod(round(seconds), 3600)
    m, s = divmod(rem, 60)
    return f"{h}h {m:02d}m {s:02d}s"


def parse_smart(j, rc):
    """Interpret ATA counters, Seagate packed timeouts and smartctl exit flags."""
    attrs = {a["id"]: a for a in j.get("ata_smart_attributes", {}).get("table", [])}

    def raw(n):
        v = attrs.get(n, {}).get("raw", {}).get("value")
        return v if type(v) is int else None

    temp = j.get("temperature", {}).get("current")
    if type(temp) is not int:
        temp = (raw(194) & 255) if raw(194) is not None else None
    ds = {}
    for page in j.get("ata_device_statistics", {}).get("pages", []):
        for row in page.get("table", []):
            if type(row.get("value")) is int:
                ds[(page.get("number"), row.get("offset"))] = row["value"]
                ds[row.get("name", "")] = row["value"]

    def statval(page, offset, name):
        return ds.get((page, offset), ds.get(name))

    # Seagate attribute 188 is three 16-bit counters, not a single decimal event count.
    r188 = attrs.get(188, {}).get("raw", {})
    parts = re.fullmatch(r"\s*(\d+)\s+(\d+)\s+(\d+)\s*", str(r188.get("string", "")))
    if parts:
        timeout = list(map(int, parts.groups()))
    elif raw(188) is not None and (
        "seagate"
        in (str(j.get("model_family", "")) + " " + str(j.get("model_name", ""))).lower()
        or re.match(r"^ST[0-9]", str(j.get("model_name", "")))
    ):
        v = raw(188)
        timeout = [(v >> 32) & 65535, (v >> 16) & 65535, v & 65535]
    else:
        timeout = [None, None, raw(188)]
    passed = j.get("smart_status", {}).get("passed")
    failed = passed is False or bool(rc & 0x18)
    usable = (
        passed is True
        and rc >= 0
        and not rc & 3
        and type(temp) is int
        and 0 <= temp <= 100
        and bool(j.get("serial_number"))
    )
    out = dict(
        status="failed" if failed else "passed" if usable else "unavailable",
        temperature_c=temp,
        serial=j.get("serial_number"),
        model=j.get("model_name"),
        power_on_hours=j.get("power_on_time", {}).get("hours"),
        smartctl_exit=rc,
        timeout_1=timeout[0],
        timeout_2=timeout[1],
        timeout_3=timeout[2],
        pending=raw(197),
        reallocated=raw(5),
        uncorrectable=raw(198),
        reported_uncorrectable=raw(187),
        crc=raw(199),
        hardware_resets=statval(6, 8, "Number of Hardware Resets"),
        command_resets=statval(4, 16, "Resets Between Cmd Acceptance and Completion"),
        asr=statval(6, 16, "Number of ASR Events"),
        timestamp=time.time(),
    )
    return out


def resolve_device(c: dict) -> tuple[Path, Path]:
    """Resolve UUID and an optional physical override using cached kernel topology."""
    uuid = c["backup_uuid"]
    require(re.fullmatch(r"[A-Za-z0-9-]+", uuid or ""), "Backup UUID is not registered")
    # Resolve the registered filesystem UUID on each poll; no hard-coded /dev/sdX.
    part = Path("/dev/disk/by-uuid") / uuid
    dev = part.resolve(strict=True)
    require(
        stat.S_ISBLK(dev.stat().st_mode),
        "Backup UUID does not resolve to a block device",
    )
    r = cmd("lsblk", "-ndo", "PKNAME", str(dev))
    require(r.returncode == 0, "Cannot identify backup disk parent")
    parent = r.stdout.strip()
    require(
        not parent or re.fullmatch(r"[A-Za-z0-9_.-]+", parent), "Ambiguous disk parent"
    )
    disk = "/dev/" + parent if parent else str(dev)
    override = c.get("smart_device", "")
    if override:
        candidate = Path(override).resolve(strict=True)
        require(
            stat.S_ISBLK(candidate.stat().st_mode),
            "SMART override is not a block device",
        )
        require(
            candidate == Path(disk).resolve(strict=True),
            "SMART override does not match registered USB filesystem parent",
        )
        disk = str(candidate)
    return dev, Path(disk).resolve(strict=True)


def read_health(c):
    """Read the registered physical USB disk, enforcing identity and required fields."""
    if not c["smart"]:
        return {"status": "disabled"}
    require(shutil.which("smartctl"), "smartctl missing")
    dev, physical = resolve_device(c)
    part = Path("/dev/disk/by-uuid") / c["backup_uuid"]
    disk = str(physical)
    override = c.get("smart_device", "")
    physical = Path(disk).resolve(strict=True)
    physical_identity = physical.stat().st_rdev
    partition_identity = dev.stat().st_rdev
    dtype = c.get("smart_device_type", "")
    require(
        not dtype or re.fullmatch(r"[A-Za-z0-9_,+.-]{1,64}", dtype),
        "Invalid SMART device type",
    )
    if c.get("_smart_no_wake") and not dtype:
        return {"status": "monitoring_unavailable", "power_state": "unknown"}
    choices = [["-d", dtype]] if dtype else [[], ["-d", "sat"]]
    for options in choices:
        try:
            no_wake = ["-n", "standby,3,5"] if c.get("_smart_no_wake") else []
            r = cmd("smartctl", "-x", "-j", *no_wake, *options, disk, timeout=30)
            require(
                part.resolve(strict=True) == dev
                and dev.stat().st_rdev == partition_identity
                and physical.stat().st_rdev == physical_identity,
                "Registered USB device changed during SMART query",
            )
            if c.get("_smart_no_wake"):
                from media_backup_power import parse_probe

                mode = parse_probe(r)
                if mode == "standby":
                    return {"status": "standby", "power_state": "standby"}
                if mode == "unsupported":
                    return {
                        "status": "monitoring_unavailable",
                        "power_state": "unknown",
                    }
            data = parse_smart(json.loads(r.stdout), r.returncode)
            missing = [
                k
                for k in (
                    "temperature_c",
                    "serial",
                    "pending",
                    "reallocated",
                    "uncorrectable",
                    "timeout_3",
                    "hardware_resets",
                    "command_resets",
                )
                if data.get(k) is None
            ]
            if missing and c["smart_required"]:
                data.update(
                    status="unavailable",
                    error="Required SMART fields unavailable: " + ", ".join(missing),
                )
            if data["status"] != "unavailable" or dtype or override:
                return data
        except (ValueError, TypeError, KeyError, subprocess.TimeoutExpired):
            continue
    return locals().get(
        "data",
        {
            "status": "unavailable",
            "error": "No usable SMART health/temperature response",
        },
    )


def smart_text(s):
    """Render missing SMART values as unavailable rather than inventing zeros."""

    def v(k):
        return str(s[k]) if s.get(k) is not None else "n/a"

    return (
        f'SMART {s.get("status","not checked")}; temp {v("temperature_c")}C; '
        f'pending {v("pending")}, realloc {v("reallocated")}, uncorrect {v("uncorrectable")}, '
        f'cmd timeout {v("timeout_1")}/{v("timeout_2")}/{v("timeout_3")}, '
        f'HW resets {v("hardware_resets")}, cmd resets {v("command_resets")}, CRC {v("crc")}'
    )


class HealthMonitor:
    """Poll independently of copying and latch required health or thermal failures."""

    def __init__(self, c, daily=False):
        self.c = c
        self.daily = daily
        self.latest = {}
        self.first = {}
        self.last_good = {}
        self.peak = None
        self.samples = 0
        self.paused = False
        self.fatal = ""
        self.events = []
        self.hot = False
        self.stop_event = threading.Event()
        self.thread = None
        self.cv = threading.Condition()
        self.pause_started = None
        self.pause_seconds = 0
        self.serial = None
        self.incident_path = STATE / "smart-incident.json"
        self.incident = (
            json.loads(self.incident_path.read_text())
            if self.incident_path.exists()
            else {}
        )
        self.baseline_path = STATE / "smart-baseline.json"
        self.last = {}
        self.free_end = None
        self.history = []
        self.pause_count = 0
        self.cancelled = threading.Event()
        try:
            self.last = json.loads(self.baseline_path.read_text())
        except FileNotFoundError:
            pass

    def alert(self, kind, msg):
        """Record a monitor event before best-effort notification delivery."""
        log(f"SMART {kind}: {msg}")
        self.events.append(
            {"type": kind, "message": msg, "time": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
        )
        self.events = self.events[-100:]
        notify(f"OMV disk {kind}", msg, 1)

    def fail(self, msg):
        """Latch a fatal reason and wake paused transfer checkpoints before notifying."""
        with self.cv:
            self.fatal = msg
            self.cv.notify_all()
        self.alert("FAILURE", msg + "\n" + smart_text(self.latest))

    def sample(self):
        """Validate one health sample against the accepted physical-disk baseline."""
        try:
            s = read_health(self.c)
        except (
            OSError,
            BackupError,
            ValueError,
            TypeError,
            KeyError,
            subprocess.SubprocessError,
        ) as e:
            s = {
                "status": "unavailable",
                "error": str(e) if isinstance(e, BackupError) else type(e).__name__,
            }
        if self.c.get("_smart_no_wake") and s.get("status") in (
            "standby",
            "monitoring_unavailable",
        ):
            self.deferred = s
            return
        self.latest = s
        if callable(getattr(self, "on_sample", None)):
            self.on_sample(s)
        self.samples += 1
        self.history.append(
            {"at": time.time(), "temperature_c": s.get("temperature_c")}
        )
        self.history = self.history[-288:]
        if not self.first:
            self.first = dict(s)
        temp = s.get("temperature_c")
        if type(temp) is int:
            self.peak = temp if self.peak is None else max(self.peak, temp)
        if s["status"] == "disabled":
            return
        if s["status"] != "passed":
            msg = "SMART health failed or unavailable: " + s.get("error", s["status"])
            if s["status"] == "failed" or self.c["smart_required"]:
                self.fail(msg)
            else:
                self.alert("WARNING", msg)
            return
        self.last_good = dict(s)
        if self.serial is not None and self.serial != s["serial"]:
            self.fail("Disk serial changed during monitoring")
            return
        self.serial = s["serial"]
        if self.last.get("uuid") == self.c["backup_uuid"] and self.last.get(
            "serial"
        ) not in (None, self.serial):
            self.fail(
                "Registered USB disk serial differs from accepted baseline; inspect physical identity before acknowledgement"
            )
            return
        if (
            self.incident.get("uuid") == self.c["backup_uuid"]
            and self.incident.get("serial") == self.serial
        ):
            self.fail(
                "Unacknowledged USB SMART incident; inspect reports and explicitly acknowledge a healthy baseline"
            )
            return
        prev = (
            self.last
            if self.last.get("serial") == self.serial
            and self.last.get("uuid") == self.c["backup_uuid"]
            else {}
        )
        increases = {
            k: (prev[k], s[k])
            for k in COUNTERS
            if type(prev.get(k)) is int and type(s.get(k)) is int and s[k] > prev[k]
        }
        # Retain known values when optional device-statistics fields disappear; never compare across different disks.
        STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not prev:
            if self.last:
                atomic_json(
                    STATE / ("baseline-identity-" + str(time.time_ns()) + ".json"),
                    self.last,
                )
            self.last = dict(s, uuid=self.c["backup_uuid"])
            atomic_json(self.baseline_path, self.last)
        # Existing accepted baselines stay fixed until explicit acknowledgement.
        # A failed run never erases the counter increase by advancing history.
        log(smart_text(s))
        if temp >= self.c["temperature_abort_c"]:
            self.fail(f"Temperature {temp}C reached abort threshold")
            return
        if (
            s.get("pending", 0)
            or s.get("uncorrectable", 0)
            or s.get("reported_uncorrectable", 0)
        ):
            self.fail("Pending sectors or uncorrectable errors present")
            return
        severe = {k: v for k, v in increases.items() if k in ABORT_COUNTERS}
        if severe:
            incident = {
                "uuid": self.c["backup_uuid"],
                "serial": self.serial,
                "at": time.time(),
                "increases": severe,
            }
            atomic_json(self.incident_path, incident)
            self.fail(
                "SMART counters increased: "
                + ", ".join(f"{k} {a}->{b}" for k, (a, b) in severe.items())
            )
            return
        if increases:
            self.alert(
                "WARNING",
                "SMART transport counters increased: "
                + str(increases)
                + "\n"
                + smart_text(s),
            )
        # State changes take effect before notification network I/O.
        notice = []
        with self.cv:
            if (
                not self.daily
                and temp >= self.c["temperature_pause_c"]
                and not self.paused
            ):
                self.paused = True
                self.pause_count += 1
                self.pause_started = time.monotonic()
                notice.append(
                    (
                        "PAUSED",
                        f'{temp}C; copying paused until below {self.c["temperature_resume_below_c"]}C',
                    )
                )
            if self.paused and temp < self.c["temperature_resume_below_c"]:
                self.paused = False
                self.pause_seconds += time.monotonic() - self.pause_started
                self.pause_started = None
                notice.append(("RESUMED", f"{temp}C; safe to resume copying"))
            if temp >= self.c["temperature_warn_c"] and not self.hot:
                self.hot = True
                notice.append(
                    ("WARNING", f"Temperature {temp}C reached warning threshold")
                )
            if temp < self.c["temperature_warn_c"]:
                self.hot = False
            self.cv.notify_all()
        for kind, msg in notice:
            self.alert(kind, msg + "\n" + smart_text(s))

    def loop(self):
        """Poll SMART in the background during transfers and thermal pauses."""
        while not self.stop_event.wait(self.c["smart_poll_seconds"]):
            try:
                self.sample()
            except (
                OSError,
                BackupError,
                ValueError,
                TypeError,
                KeyError,
                subprocess.SubprocessError,
            ) as e:
                self.fail("SMART monitoring error: " + type(e).__name__)
            if self.fatal:
                break

    def start(self):
        """Perform preflight health validation before starting the background monitor."""
        if not self.first:
            self.sample()
        if not self.fatal and self.c["smart"]:
            self.thread = threading.Thread(target=self.loop, daemon=True)
            self.thread.start()
        self.checkpoint()

    def checkpoint(self):
        """Wait cooperatively for cooling, cancellation or the maximum pause deadline."""
        with self.cv:
            while self.paused and not self.fatal:
                if self.cancelled.is_set():
                    raise BackupError("Backup cancelled")
                if (
                    time.monotonic() - self.pause_started
                    >= self.c["max_thermal_pause_seconds"]
                ):
                    self.fatal = "Maximum thermal pause duration exceeded"
                    break
                self.cv.wait(1)
            if self.cancelled.is_set():
                raise BackupError("Backup cancelled")
            if self.fatal:
                raise BackupError(self.fatal)

    def close(self, final=True):
        """Stop the monitor, collect final health when possible and settle pause timing."""
        self.stop_event.set()
        if self.thread:
            self.thread.join()
        if final and not self.fatal and self.c["smart"]:
            self.sample()
        if self.pause_started is not None:
            self.pause_seconds += time.monotonic() - self.pause_started
            self.pause_started = None

    def report(self):
        """Return bounded thermal history and explicit current/last-known readings."""
        return {
            "initial": self.first,
            "final": self.latest,
            "last_good": self.last_good,
            "max_temperature_c": self.peak,
            "samples": self.samples,
            "pause_count": self.pause_count,
            "temperature_history": list(self.history),
            "pause_seconds": round(
                self.pause_seconds
                + (
                    time.monotonic() - self.pause_started
                    if self.pause_started is not None
                    else 0
                )
            ),
            "events": self.events,
            "fatal": self.fatal,
        }


def acknowledge_baseline(config: dict) -> dict:
    """Accept fresh counters only after explicit operator review, preserving evidence."""
    reading = read_health(config)
    require(
        reading.get("status") == "passed", "Cannot accept unavailable or failing SMART"
    )
    require(
        not any(
            reading.get(k)
            for k in ("pending", "uncorrectable", "reported_uncorrectable")
        ),
        "Cannot acknowledge active sector errors",
    )
    path = STATE / "smart-baseline.json"
    if path.exists():
        old = json.loads(path.read_text())
        archive = STATE / ("baseline-" + str(time.time_ns()) + ".json")
        atomic_json(archive, old)
    atomic_json(path, dict(reading, uuid=config["backup_uuid"]))
    incident = STATE / "smart-incident.json"
    if incident.exists():
        atomic_json(
            STATE / ("acknowledged-incident-" + str(time.time_ns()) + ".json"),
            json.loads(incident.read_text()),
        )
        incident.unlink()
    return reading
