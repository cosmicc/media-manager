"""OMV capacity-limited mirror, adapted from OMV Media Backup Manager v1.3.

Only the coordinator may invoke destructive synchronization. Sources are read-only;
all destination operations stay on the registered USB filesystem.
"""

import collections
import errno
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from media_backup_common import (
    BackupError,
    CapacityError,
    GIB,
    CATEGORIES,
    ROOT_NAME,
    META_NAME,
    MARKER,
    PART_PREFIX,
    sync_dir,
    cmd,
    log,
    require,
)

DEFAULT = dict(
    layout="root-v1",
    sources={"movies": "", "tv_shows": ""},
    source_mounts={},
    required_mounts={},
    backup_mount="",
    backup_uuid="",
    reserve_gib=50,
    scratch_gib=1,
    smart=True,
    verify_new_files=False,
    delete_stale=True,
    max_stale_percent=15,
    allow_tv_eviction_for_movies=False,
    mergerfs_pool="",
    bandwidth_mib_per_second=0,
    transfer_stall_seconds=900,
    progress_interval_seconds=10,
    mount_check_seconds=30,
)


def mount_info(path, exact=False):
    """Read one exact or enclosing Linux mount, rejecting ambiguous results."""
    p = cmd(
        "findmnt",
        "--json",
        "--first-only",
        "--output",
        "TARGET,SOURCE,FSTYPE,UUID,OPTIONS,FSROOT",
        "--mountpoint" if exact else "--target",
        str(path),
    )
    require(p.returncode == 0, f"No mount found for {path}: {p.stderr.strip()}")
    rows = json.loads(p.stdout).get("filesystems", [])
    require(len(rows) == 1, f"Ambiguous mount for {path}")
    return rows[0]


def identity(m):
    # UUID is stable across /dev/sdX renumbering; FUSE/bind mounts may lack UUID.
    """Normalize persistent mount identity without relying on device-name ordering."""
    return {
        "target": m["target"],
        "fstype": m["fstype"],
        "identity": m.get("uuid") or m["source"],
        "fsroot": m.get("fsroot"),
    }


def overlaps(a, b):
    """Detect ancestor relationships before permitting any destination writes."""
    a, b = Path(a), Path(b)
    return a == b or a in b.parents or b in a.parents


def source_identity(path):
    """Resolve a production source and reject fallback to the OS root filesystem."""
    p = Path(path).resolve(strict=True)
    require(p.is_dir(), f"Not a source directory: {path}")
    m = mount_info(p)
    require(m["target"] != "/", f"{path} resolves to the OS root filesystem; refusing")
    return {"realpath": str(p), "mount": identity(m)}


def check_sources(c):
    """Revalidate every registered source and physical data filesystem identity."""
    require(set(c["source_mounts"]) == set(CATEGORIES), "Run register-sources first")
    paths = {}
    for k in CATEGORIES:
        actual = source_identity(c["sources"][k])
        require(
            actual == c["source_mounts"][k],
            f"Source mount changed: {k}; inspect and re-register only if intentional",
        )
        paths[k] = Path(actual["realpath"])
    require(not overlaps(*paths.values()), "Media source directories overlap")
    for p, expected in c["required_mounts"].items():
        require(
            identity(mount_info(p, True)) == expected,
            f"Required source mount changed: {p}",
        )
    return paths


def check_branches(c):
    """Require the live mergerfs branches to match the registered physical set."""
    if not any("mergerfs" in x["mount"]["fstype"] for x in c["source_mounts"].values()):
        return
    pool = Path(c["mergerfs_pool"])
    m = mount_info(pool, True)
    require("mergerfs" in m["fstype"], "Configured mergerfs pool is not mounted")
    for x in c["source_mounts"].values():
        require(
            Path(x["realpath"]).stat().st_dev == pool.stat().st_dev,
            "Source is not on registered mergerfs pool",
        )
    raw = (
        os.getxattr(pool / ".mergerfs", "user.mergerfs.srcmounts")
        .decode()
        .rstrip("\x00")
    )
    branches = {str(Path(x).resolve(strict=True)) for x in raw.split(":") if x}
    require(
        branches and branches == set(c["required_mounts"]),
        "Active mergerfs branches differ from registered physical mounts; inspect before continuing",
    )


VIDEO_EXT = {
    ".mkv",
    ".mp4",
    ".avi",
    ".mov",
    ".m4v",
    ".mpg",
    ".mpeg",
    ".ts",
    ".wmv",
    ".webm",
    ".iso",
    ".vob",
}


def media_key(k, p):
    """Extract only unambiguous movie-directory or series/episode upgrade keys."""
    if p.suffix.lower() not in VIDEO_EXT or len(p.parts) < 2:
        return None
    if k == "movies":
        return p.parent
    match = re.search(r"(?i)(?<![a-z0-9])s(\d{1,3})((?:e\d{1,4})+)(?![a-z0-9])", p.stem)
    if match and not re.match(r"(?i)[-–]e?\d", p.stem[match.end() :]):
        return (
            p.parts[0],
            int(match[1]),
            tuple(int(x) for x in re.findall(r"(?i)e(\d+)", match[2])),
        )
    return None


def upgrade_pairs(k, source, dest):
    # Informational only; no fuzzy matching or deletion based on title guesses.
    """Identify probable renamed upgrades for ordering and reporting, never deletion."""
    a = collections.defaultdict(list)
    b = collections.defaultdict(list)
    for p in source:
        key = media_key(k, p)
        if key is not None:
            a[key].append(p)
    for p in dest:
        key = media_key(k, p)
        if key is not None:
            b[key].append(p)
    return {
        a[key][0]: b[key][0]
        for key in a.keys() & b.keys()
        if len(a[key]) == len(b[key]) == 1
        and a[key][0] not in dest
        and b[key][0] not in source
    }


def no_nested_mounts(root):
    # A bind mount can share st_dev with its parent, so stat alone is insufficient.
    """Reject nested binds as well as mounts that share the parent device number."""
    root = Path(root).resolve(strict=True)
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        target = Path(
            re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), line.split()[4])
        )
        require(
            root not in target.parents, f"Nested mount under protected tree: {target}"
        )


def absent(path):
    """Distinguish actual name absence from inaccessible filesystem evidence."""
    try:
        path.lstat()
        return False
    except FileNotFoundError:
        return True


def backup_mount(c):
    """Require the registered whole writable EXT4/XFS USB filesystem."""
    require(c["backup_mount"] and c["backup_uuid"], "Run adopt-drive MOUNTPOINT first")
    p = Path(c["backup_mount"])
    require(
        p.is_absolute() and p.resolve(strict=True) == p,
        "Invalid or symlinked backup mount",
    )
    m = mount_info(p, True)
    require(
        m.get("uuid") == c["backup_uuid"]
        and m["fstype"] in ("ext4", "xfs")
        and "rw" in m["options"].split(","),
        "Wrong, missing, read-only or unsupported backup filesystem (EXT4/XFS required)",
    )
    require(
        m.get("fsroot") == "/",
        "Backup must be the entire filesystem mount, not a bind subdirectory",
    )
    require(
        p != Path("/") and p.stat().st_dev != Path("/").stat().st_dev,
        "Backup must not be the root filesystem",
    )
    return p, m


@dataclass(frozen=True)
class Entry:
    """Immutable stat evidence used to reject changed files before replacement or deletion."""

    size: int
    mtime: int
    blocks: int
    ino: int
    dev: int
    nlink: int
    ctime: int

    @classmethod
    def from_stat(cls, s):
        """Capture inode, timestamps and allocation before authorizing file operations."""
        return cls(
            s.st_size,
            s.st_mtime_ns,
            s.st_blocks * 512,
            s.st_ino,
            s.st_dev,
            s.st_nlink,
            s.st_ctime_ns,
        )

    def matches(self, other):
        """Compare size and whole-second mtime, without claiming checksum equivalence."""
        return self.size == other.size and self.mtime // 10**9 == other.mtime // 10**9

    def reclaim(self):
        """Count reclaimable blocks conservatively when hardlinks share an inode."""
        return self.blocks if self.nlink == 1 else 0


def inventory(root, expected_dev=None, checkpoint=None):
    """Inventory regular files without following symlinks or crossing filesystems."""
    result = {}
    dirs = set()
    require(root.is_dir() and not root.is_symlink(), f"Invalid directory {root}")
    dev = root.stat().st_dev if expected_dev is None else expected_dev
    require(root.stat().st_dev == dev, f"Filesystem mismatch {root}")
    todo = [(root, Path("."))]
    while todo:
        current, relative = todo.pop()
        with os.scandir(current) as entries:
            for e in entries:
                if checkpoint:
                    checkpoint()
                rel = relative / e.name
                s = e.stat(follow_symlinks=False)
                require(
                    s.st_dev == dev,
                    f"Nested filesystem not supported: {current/e.name}",
                )
                if stat.S_ISDIR(s.st_mode):
                    dirs.add(rel)
                    todo.append((current / e.name, rel))
                elif stat.S_ISREG(s.st_mode):
                    require(
                        not e.name.startswith(PART_PREFIX),
                        f"Reserved temporary filename in media tree: {current/e.name}",
                    )
                    result[rel] = Entry.from_stat(s)
                else:
                    raise BackupError(
                        f"Symlink or special file is not supported: {current/e.name}"
                    )
    return result, dirs


def free_bytes(path):
    """Read currently available unprivileged allocation bytes on the destination."""
    v = os.statvfs(path)
    return v.f_bavail * v.f_frsize


def size_need(size, block=4096):
    """Round logical file size up to the destination allocation unit."""
    return ((size + block - 1) // block) * block


def fits(free, need, reclaim, reserve, scratch):
    # Below the reserve, allow only replacements that do not reduce available space.
    """Preserve reserve and staging space, allowing space-neutral below-reserve replacements."""
    return free - need >= scratch and free - need + reclaim >= min(free, reserve)


def copy_order(source, destination, upgrades):
    """Share the existing movie-first copy ordering with capacity estimates."""
    return sorted(source, key=lambda path: (
        0 if path in destination and destination[path].reclaim() > size_need(source[path].size)
        else 1 if path in destination else 2 if path in upgrades else 3, str(path)))


def remaining_capacity(source, destination, upgrades, *, free, block, reserve, scratch):
    """Estimate added USB capacity for all unmatched files, without filesystem IO.

    Replay the real copy order and budget allocation rounding, per-copy safety
    headroom, staging scratch and the desired final reserve. Credit only blocks
    of same-path replacements already present; no speculative cleanup/eviction
    is assumed. Shared/reflink allocation can make this an estimate, not a promise.
    """
    require(all(type(value) is int and value >= 0 for value in (free, reserve, scratch))
            and type(block) is int and block > 0, 'Invalid capacity estimate inputs')
    remaining_files = remaining_bytes = consumed = required = 0
    for category in CATEGORIES:
        src, dst = source[category], destination[category]
        for path in copy_order(src, dst, upgrades.get(category, {})):
            entry = src[path]
            old = dst.get(path)
            if old is not None and entry.matches(old):
                continue
            remaining_files += 1
            remaining_bytes += entry.size
            allocation = size_need(entry.size, block)
            required = max(required, consumed + allocation + 8 * 1024**2 + scratch - free)
            consumed += allocation - (old.reclaim() if old is not None else 0)
            required = max(required, consumed + 8 * 1024**2 + reserve - free)
    return {'remaining_files': remaining_files, 'remaining_bytes': remaining_bytes,
            'additional_bytes': max(0, required) if remaining_files else 0,
            'reserve_bytes': reserve, 'scratch_bytes': scratch}


def same_entry(path, e):
    """Require unchanged regular-file stat evidence immediately before an action."""
    s = path.lstat()
    return stat.S_ISREG(s.st_mode) and Entry.from_stat(s) == e


def digest(path, checkpoint=None):
    """Hash a file in bounded chunks with optional cancellation/thermal checkpoints."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for data in iter(lambda: f.read(8 * 1024 * 1024), b""):
            if checkpoint:
                checkpoint()
            h.update(data)
    return h.digest()


class Mirror:
    """Capacity-aware root-v1 mirror; never writes to the production source trees."""

    def __init__(self, c, plan=False):
        self.c = c
        self.plan = plan
        self.paths = check_sources(c)
        self.mount, self.mountdata = backup_mount(c)
        self.dev = self.mount.stat().st_dev
        for p in self.paths.values():
            require(
                not overlaps(p, self.mount) and p.stat().st_dev != self.dev,
                "Source and backup overlap",
            )
        for p in c["required_mounts"]:
            require(
                Path(p).stat().st_dev != self.dev,
                "Backup is registered as a source branch",
            )
        # Hold cwd on the mounted filesystem. All destination IO is relative to it.
        os.chdir(self.mount)
        self.root = Path(ROOT_NAME)
        self.meta = self.root / META_NAME
        self.stage = self.meta / "staging"
        self.stats = collections.Counter()
        self.skipped = []
        self.blocked_movies = []
        self.reserve = c["reserve_gib"] * GIB
        self.scratch = c["scratch_gib"] * GIB
        self.guard()
        self.validate_root()
        no_nested_mounts(self.mount)
        for path in self.paths.values():
            no_nested_mounts(path)
        self.src = {}
        self.dst = {}
        self.sdirs = {}
        self.ddirs = {}
        self.upgrades = {}
        self.deleted = []
        self.evicted = []
        self.allow_large_delete = False

    def health_gate(self):
        """Honor runtime cancellation, mount validation and thermal protection."""
        if getattr(self, "runtime", None):
            self.runtime.checkpoint(self)
        if getattr(self, "monitor", None):
            self.monitor.checkpoint()

    def guard(self):
        """Reconfirm the USB mount and pinned working-directory filesystem."""
        p, _ = backup_mount(self.c)
        require(
            p.stat().st_dev == self.dev and Path(".").stat().st_dev == self.dev,
            "Backup mount changed during operation",
        )

    def validate_root(self):
        """Require registered metadata, staging and UUID ownership marker."""
        require(
            self.root.is_dir()
            and not self.root.is_symlink()
            and self.root.stat().st_dev == self.dev,
            "Backup root absent or unsafe; run adopt-drive",
        )
        require(
            self.meta.is_dir()
            and not self.meta.is_symlink()
            and self.meta.stat().st_dev == self.dev,
            "Unsafe manager metadata directory",
        )
        marker = self.meta / MARKER
        require(
            marker.is_file()
            and not marker.is_symlink()
            and marker.read_text().strip() == self.c["backup_uuid"],
            "Backup ownership marker missing or incorrect",
        )
        require(
            self.stage.is_dir()
            and not self.stage.is_symlink()
            and self.stage.stat().st_dev == self.dev,
            "Unsafe staging directory",
        )

    def scan(self):
        """Inventory both categories before any cleanup and reject type conflicts."""
        for k in CATEGORIES:
            log(f"Inventory: {k}")
            self.src[k], self.sdirs[k] = inventory(
                self.paths[k], checkpoint=self.health_gate
            )
            require(self.src[k], f"Source {k} is empty; refusing to sync")
            self.dst[k], self.ddirs[k] = inventory(
                self.root / k, self.dev, checkpoint=self.health_gate
            )
        self.guard()
        check_sources(self.c)
        check_branches(self.c)
        if getattr(self, "runtime", None):
            self.runtime.planned(self)
        for k in CATEGORIES:
            # Type transitions are refused instead of recursively deleting directories.
            require(
                not (
                    set(self.src[k]) & self.ddirs[k] or self.sdirs[k] & set(self.dst[k])
                ),
                f"File/directory type conflict in {k}; resolve manually",
            )

    def report_plan(self):
        """Report stale paths, probable upgrades and conservative space estimates."""
        free = free_bytes(self.root)
        net = {}
        reclaimed = 0
        for k in CATEGORIES:
            s, d = self.src[k], self.dst[k]
            stale = set(d) - set(s)
            changed = [p for p, e in s.items() if p not in d or not e.matches(d[p])]
            pairs = upgrade_pairs(k, s, d)
            self.upgrades[k] = pairs
            new = [p for p in changed if p not in d]
            replacements = [p for p in changed if p in d]
            stale_bytes = sum(d[p].reclaim() for p in stale)
            old_bytes = sum(d[p].reclaim() for p in replacements)
            net[k] = sum(size_need(s[p].size) for p in changed) - old_bytes
            if self.c["delete_stale"]:
                reclaimed += stale_bytes
            count_pct = 100 * len(stale) / max(1, len(d))
            byte_pct = (
                100
                * sum(d[p].size for p in stale)
                / max(1, sum(e.size for e in d.values()))
            )
            self.stats["backup_only_" + k] = len(stale)
            self.stats["backup_only_bytes_" + k] = sum(d[p].size for p in stale)
            self.stats["upgrade_candidates_" + k] = len(pairs)
            if (
                self.c["delete_stale"]
                and max(count_pct, byte_pct) > self.c["max_stale_percent"]
            ):
                log(
                    f'WARNING: {k} cleanup exceeds {self.c["max_stale_percent"]}% deletion guard; review before overriding'
                )
            log(
                f"{k}: source {len(s)} files; new {len(new)}, same-path changes {len(replacements)}, probable renamed upgrades {len(pairs)}; transfer {sum(s[p].size for p in changed)/GIB:.2f} GiB; stale {len(stale)} ({count_pct:.2f}% files, {byte_pct:.2f}% logical bytes); estimated stale reclaim {stale_bytes/GIB:.2f} GiB; net copy growth {net[k]/GIB:.2f} GiB"
            )
            for newpath, oldpath in sorted(pairs.items()):
                log(f"UPGRADE CANDIDATE {k}/{str(oldpath)!r} -> {str(newpath)!r}")
            for p in sorted(stale):
                log(
                    f'{"STALE DELETE CANDIDATE" if self.c["delete_stale"] else "RETAINED BACKUP-ONLY"} {k}/{str(p)!r} ({d[p].size/GIB:.3f} GiB)'
                )
        log(
            f'Free now {free/GIB:.2f} GiB; estimated after cleanup {(free+reclaimed)/GIB:.2f} GiB; estimated after movies {(free+reclaimed-net["movies"])/GIB:.2f} GiB; target reserve {self.reserve/GIB:.2f} GiB. TV eviction for movies: {self.c["allow_tv_eviction_for_movies"]}. Estimates exclude staging and shared/reflink extent effects.'
        )

    def deletion_preflight(self):
        """Validate both deletion thresholds and unchanged source inventories first."""
        require(
            self.c["required_mounts"]
            or not any(
                "mergerfs" in x["mount"]["fstype"]
                for x in self.c["source_mounts"].values()
            ),
            "Register all data mounts before deletion",
        )
        self.guard()
        check_sources(self.c)
        check_branches(self.c)
        for k in CATEGORIES:
            s, d = self.src[k], self.dst[k]
            stale = set(d) - set(s)
            count_pct = 100 * len(stale) / max(1, len(d))
            byte_pct = (
                100
                * sum(d[p].size for p in stale)
                / max(1, sum(e.size for e in d.values()))
            )
            if (
                self.c["delete_stale"]
                and max(count_pct, byte_pct) > self.c["max_stale_percent"]
                and not self.allow_large_delete
            ):
                raise BackupError(
                    f'{k} stale deletion exceeds {self.c["max_stale_percent"]}% safety threshold ({count_pct:.2f}% files, {byte_pct:.2f}% bytes). Review plan; use run --allow-large-delete only if expected.'
                )
        # Rescan both source trees before the first deletion. A changing inventory aborts the run.
        for k in CATEGORIES:
            now, dirs = inventory(self.paths[k], checkpoint=self.health_gate)
            require(
                now == self.src[k] and dirs == self.sdirs[k],
                f"{k} source changed since inventory; no cleanup started",
            )
        self.guard()
        check_sources(self.c)
        check_branches(self.c)

    def safe_parent_fd(self, target):
        """Open destination ancestry with no-follow directory descriptors."""
        fd = os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for name in target.parent.parts:
                nxt = os.open(
                    name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd
                )
                os.close(fd)
                fd = nxt
                require(
                    os.fstat(fd).st_dev == self.dev,
                    "Destination directory crossed filesystem",
                )
            return fd
        except BaseException:
            os.close(fd)
            raise

    def delete_file(self, k, p, eviction=False):
        """Recheck source absence or authorized TV eviction before USB-only unlink."""
        self.health_gate()
        self.guard()
        check_sources(self.c)
        check_branches(self.c)
        no_nested_mounts(self.root)
        t = self.target(k, p)
        e = self.dst[k][p]
        src = self.paths[k] / p
        if eviction:
            require(
                k == "tv_shows"
                and self.c["allow_tv_eviction_for_movies"]
                and same_entry(src, self.src[k][p]),
                "TV eviction no longer safe",
            )
        else:
            require(absent(src), f"Source path reappeared: {src}")
        fd = self.safe_parent_fd(t)
        try:
            st = os.stat(t.name, dir_fd=fd, follow_symlinks=False)
            require(
                stat.S_ISREG(st.st_mode) and Entry.from_stat(st) == e,
                "Destination changed before deletion: " + str(t),
            )
            self.health_gate()
            free_before = free_bytes(self.root)
            log(f"DELETE INTENT {k}/{str(p)!r}; USB only")
            os.unlink(t.name, dir_fd=fd)
            os.fsync(fd)
            self.stats["reclaimed_bytes"] += max(0, free_bytes(self.root) - free_before)
        finally:
            os.close(fd)
        del self.dst[k][p]
        if e.nlink > 1:
            for cat in CATEGORIES:
                for q, other in list(self.dst[cat].items()):
                    if (other.dev, other.ino) == (e.dev, e.ino):
                        st = self.target(cat, q).lstat()
                        require(
                            stat.S_ISREG(st.st_mode)
                            and (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
                            == (other.dev, other.ino, other.size, other.mtime),
                            "Hardlink changed during cleanup",
                        )
                        self.dst[cat][q] = Entry.from_stat(st)
        key = "evicted" if eviction else "deleted"
        self.stats[key + "_" + k] += 1
        self.stats[key + "_bytes_" + k] += e.size
        (self.evicted if eviction else self.deleted).append(
            {"category": k, "path": str(p), "bytes": e.size}
        )
        log(f'{"TV EVICTED" if eviction else "STALE DELETED"} {k}/{str(p)!r}')

    def cleanup(self):
        """Remove obsolete regular files and empty directories without recursive removal."""
        if not self.c["delete_stale"]:
            return
        self.deletion_preflight()
        log("PASS 1: deleting obsolete paths from USB only")
        for k in CATEGORIES:
            for p in sorted(set(self.dst[k]) - set(self.src[k])):
                self.delete_file(k, p)
            for p in sorted(
                self.ddirs[k] - self.sdirs[k], key=lambda p: (-len(p.parts), str(p))
            ):
                self.health_gate()
                self.guard()
                check_sources(self.c)
                check_branches(self.c)
                no_nested_mounts(self.root)
                require(absent(self.paths[k] / p), f"Source directory reappeared: {p}")
                t = self.target(k, p)
                fd = self.safe_parent_fd(t)
                try:
                    st = os.stat(t.name, dir_fd=fd, follow_symlinks=False)
                    require(
                        stat.S_ISDIR(st.st_mode) and st.st_dev == self.dev,
                        "Unsafe obsolete directory: " + str(t),
                    )
                    self.health_gate()
                    try:
                        os.rmdir(t.name, dir_fd=fd)
                    except OSError as ex:
                        if ex.errno == errno.ENOTEMPTY:
                            log(f"RETAINED NONEMPTY DIRECTORY {k}/{str(p)!r}")
                            continue
                        raise
                    os.fsync(fd)
                    self.stats["deleted_dirs_" + k] += 1
                    log(f"STALE DIRECTORY REMOVED {k}/{str(p)!r}")
                finally:
                    os.close(fd)
        log(f"Cleanup complete; actual USB free {free_bytes(self.root)/GIB:.2f} GiB")

    def make_movie_space(self, p, e):
        """Evict TV only with explicit policy and sufficient estimated reclaim."""
        if self.capacity("movies", p, e):
            return True
        if not self.c["allow_tv_eviction_for_movies"]:
            return False
        # Evict only current TV copies and only when a conservative estimate indicates enough space.
        candidates = [
            (q, d)
            for q, d in sorted(
                self.dst["tv_shows"].items(), key=lambda x: str(x[0]), reverse=True
            )
            if q in self.src["tv_shows"] and d.reclaim() > 0
        ]
        free = free_bytes(self.root)
        old = self.dst["movies"].get(p)
        reclaim = old.reclaim() if old else 0
        need = size_need(e.size, os.statvfs(self.root).f_frsize) + 8 * 1024**2
        if not fits(
            free + sum(d.reclaim() for _, d in candidates),
            need,
            reclaim,
            self.reserve,
            self.scratch,
        ):
            return False
        for q, _ in candidates:
            self.delete_file("tv_shows", q, eviction=True)
            if self.capacity("movies", p, e):
                return True
        return False

    def clean_stage(self):
        """Remove recognized interrupted staging files only after health validation."""
        self.health_gate()
        self.guard()
        for p in self.stage.iterdir():
            require(
                p.name.startswith(PART_PREFIX)
                and p.is_file()
                and not p.is_symlink()
                and p.stat().st_dev == self.dev,
                f"Unexpected staging entry: {p}",
            )
            self.health_gate()
            p.unlink()
            self.stats["abandoned_partials_removed"] += 1
        sync_dir(self.stage)

    def target(self, k, p):
        """Build a category-relative destination, rejecting traversal and absolute paths."""
        require(
            k in CATEGORIES and not p.is_absolute() and ".." not in p.parts,
            "Unsafe destination relative path",
        )
        return self.root / k / p

    def check_parent(self, target, create=False):
        """Validate every destination ancestor and optionally create missing directories."""
        current = Path(".")
        for part in target.parent.parts:
            current = current / part
            if not current.exists() and create:
                current.mkdir(mode=0o750)
            s = current.lstat()
            require(
                stat.S_ISDIR(s.st_mode) and s.st_dev == self.dev,
                f"Unsafe destination directory: {current}",
            )

    def capacity(self, k, p, e):
        """Check staging headroom and final reserve for an individual copy."""
        d = self.dst[k].get(p)
        reclaim = d.reclaim() if d else 0
        need = size_need(e.size, os.statvfs(self.root).f_frsize) + 8 * 1024**2
        return fits(free_bytes(self.root), need, reclaim, self.reserve, self.scratch)

    def copy(self, k, p, e):
        """Stage, flush, optionally hash and atomically replace one unchanged USB file."""
        self.health_gate()
        self.guard()
        s = self.paths[k] / p
        t = self.target(k, p)
        self.check_parent(t, True)
        old = self.dst[k].get(p)
        require(same_entry(s, e), f"Source changed during run: {s}")
        require(
            (same_entry(t, old) if old else not os.path.lexists(t)),
            f"Destination changed during run: {t}",
        )
        initial_free = free_bytes(self.root)
        copy_started = time.monotonic()
        next_progress = copy_started + 60
        written = 0
        log(f"COPY START {k}/{str(p)!r} ({e.size/GIB:.2f} GiB)")
        fd, tmp = tempfile.mkstemp(prefix=PART_PREFIX, dir=self.stage)
        tmp = Path(tmp)
        try:
            h = hashlib.sha256() if self.c["verify_new_files"] else None
            with os.fdopen(fd, "wb") as out, os.fdopen(
                os.open(s, os.O_RDONLY | os.O_NOFOLLOW), "rb"
            ) as src:
                require(
                    Entry.from_stat(os.fstat(src.fileno())) == e, f"Source changed: {s}"
                )
                while True:
                    self.health_gate()
                    chunk = src.read(8 * 1024 * 1024)
                    if not chunk:
                        break
                    if free_bytes(self.root) - len(chunk) < self.scratch:
                        raise CapacityError("Emergency working-space floor reached")
                    self.health_gate()
                    out.write(chunk)
                    written += len(chunk)
                    if getattr(self, "runtime", None):
                        self.runtime.transferred(
                            k, p, written, e.size, len(chunk), self
                        )
                    if time.monotonic() >= next_progress:
                        log(
                            f"COPY PROGRESS {k}/{str(p)!r} {written/GIB:.2f}/{e.size/GIB:.2f} GiB; average {written/1024**2/max(1,time.monotonic()-copy_started):.1f} MiB/s (includes pauses)"
                        )
                        next_progress = time.monotonic() + 60
                    if h:
                        h.update(chunk)
                self.health_gate()
                out.flush()
                os.fsync(out.fileno())
                require(
                    Entry.from_stat(os.fstat(src.fileno())) == e
                    and out.tell() == e.size,
                    f"Source changed or short copy: {s}",
                )
                st = os.fstat(src.fileno())
                os.fchmod(out.fileno(), 0o640)
                os.utime(out.fileno(), ns=(st.st_atime_ns, e.mtime))
                os.fsync(out.fileno())
            if h:
                require(
                    digest(tmp, self.health_gate) == h.digest(),
                    f"Copy checksum mismatch: {s}",
                )
            self.guard()
            check_sources(self.c)
            check_branches(self.c)
            require(same_entry(s, e), f"Source changed before commit: {s}")
            require(
                (same_entry(t, old) if old else not os.path.lexists(t)),
                f"Destination changed before commit: {t}",
            )
            if free_bytes(self.root) + (old.reclaim() if old else 0) < min(
                initial_free, self.reserve
            ):
                raise CapacityError("Replacement would reduce protected free space")
            self.health_gate()
            os.replace(tmp, t)
            sync_dir(t.parent)
            sync_dir(self.stage)
            new = Entry.from_stat(t.stat())
            require(e.matches(new), f"Committed file metadata mismatch: {t}")
            self.dst[k][p] = new
            self.stats["copied_" + k] += 1
            self.stats["bytes_" + k] += e.size
            if getattr(self, "runtime", None):
                self.runtime.file_complete()
            kind = (
                "replaced"
                if old
                else (
                    "upgraded"
                    if p in getattr(self, "upgrades", {}).get(k, {})
                    else "added"
                )
            )
            self.stats[kind + "_" + k] += 1
            log(f"{kind.upper()} {k}/{str(p)!r} ({e.size/GIB:.2f} GiB)")
        finally:
            # Leave partials after storage/thermal failure; clean_stage handles them on a healthy run.
            exc = sys.exc_info()[1]
            if (
                not (
                    isinstance(exc, OSError)
                    and exc.errno
                    in (errno.EIO, errno.ENODEV, errno.EROFS, errno.ETIMEDOUT)
                )
                and not getattr(getattr(self, "monitor", None), "fatal", None)
                and tmp.exists()
            ):
                tmp.unlink()
                sync_dir(self.stage)

    def sync(self):
        """Clean stale paths, prioritize movies, verify movie coverage, then fill TV capacity."""
        self.scan()
        self.report_plan()
        if self.plan:
            return
        self.health_gate()
        self.cleanup()
        self.clean_stage()
        for k in CATEGORIES:
            self.guard()
            check_sources(self.c)
            check_branches(self.c)
            s, d = self.src[k], self.dst[k]
            # Space-releasing replacements first; then remaining existing paths; then new paths.
            order = copy_order(s, d, self.upgrades.get(k, {}))
            for p in order:
                self.health_gate()
                e = s[p]
                if p in d and e.matches(d[p]):
                    self.stats["unchanged_" + k] += 1
                    log(f"UNCHANGED {k}/{str(p)!r}")
                    continue
                require(
                    same_entry(self.paths[k] / p, e),
                    f"Source changed before copy: {k}/{p}",
                )
                if not (
                    self.make_movie_space(p, e)
                    if k == "movies"
                    else self.capacity(k, p, e)
                ):
                    reason = "outdated" if p in d else "missing"
                    item = {"path": str(p), "bytes": e.size, "reason": reason}
                    if k == "movies":
                        self.blocked_movies.append(item)
                        self.stats["blocked_movies"] += 1
                        log(f"MOVIE CAPACITY BLOCK {str(p)!r} ({reason})")
                        continue
                    self.skipped.append(item)
                    self.stats["skipped_tv_shows"] += 1
                    log(f"TV CAPACITY SKIP {str(p)!r} ({reason})")
                    continue
                try:
                    self.copy(k, p, e)
                except CapacityError:
                    reason = "working space exhausted"
                    item = {"path": str(p), "bytes": e.size, "reason": reason}
                    if k == "movies":
                        self.blocked_movies.append(item)
                        self.stats["blocked_movies"] += 1
                    else:
                        self.skipped.append(item)
                        self.stats["skipped_tv_shows"] += 1
                    log(f"CAPACITY BLOCK {k}/{str(p)!r}: {reason}")
            if k == "movies":
                now, _ = inventory(self.paths[k], checkpoint=self.health_gate)
                require(
                    now == s, "Movie source changed during backup; rerun before TV sync"
                )
                actual, _ = inventory(
                    self.root / k, self.dev, checkpoint=self.health_gate
                )
                require(
                    not self.blocked_movies
                    and all(
                        p in actual and e.matches(actual[p]) for p, e in now.items()
                    ),
                    "Movie coverage incomplete; no TV copying performed. Review free space, TV eviction policy and blocked movie report.",
                )
                self.stats["movies_coverage_verified"] = 1
                log("MOVIES COMPLETE; starting TV phase")
        # Final scans detect changes while copying; TV capacity omissions are expected.
        self.guard()
        check_sources(self.c)
        check_branches(self.c)
        for k in CATEGORIES:
            now, _ = inventory(self.paths[k], checkpoint=self.health_gate)
            require(now == self.src[k], f"{k} source changed during sync; rerun")
        if free_bytes(self.root) < self.reserve:
            self.stats["reserve_shortfall_bytes"] = self.reserve - free_bytes(self.root)
            log("WARNING: Filesystem remains below desired reserve")
        self.health_gate()
        r = cmd("sync", "-f", str(self.root), timeout=300)
        require(r.returncode == 0, "USB filesystem flush failed")
        log(f"Final free space: {free_bytes(self.root)/GIB:.2f} GiB")

    def verify(self, full=False):
        # A comparison to current sources, not a historical checksum manifest.
        """Compare the current source inventory and optionally hash matching copies."""
        self.scan()
        self.report_plan()
        bad = 0
        for k in CATEGORIES:
            if self.c["delete_stale"]:
                stale = set(self.dst[k]) - set(self.src[k])
                bad += len(stale)
                self.stats["stale_" + k] = len(stale)
            for p, e in self.src[k].items():
                old = self.dst[k].get(p)
                if not old or not e.matches(old):
                    self.stats["different_" + k] += 1
                    if k == "movies" or old:
                        bad += 1
                    continue
                if full:
                    self.guard()
                    require(
                        same_entry(self.paths[k] / p, e),
                        "Source changed during verification",
                    )
                    a = digest(self.paths[k] / p, self.health_gate)
                    b = digest(self.target(k, p), self.health_gate)
                    require(
                        same_entry(self.paths[k] / p, e)
                        and same_entry(self.target(k, p), old),
                        "File changed during verification",
                    )
                    if a != b:
                        log(f"CHECKSUM MISMATCH {k}/{str(p)!r}")
                        bad += 1
                        self.stats["checksum_mismatch"] += 1
                self.stats["compared_" + k] += 1
        require(
            bad == 0,
            f"{bad} missing/changed movie, stale paths, outdated TV or checksum differences",
        )
