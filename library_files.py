"""Read-only library discovery, isolated playback sampling and reversible capture."""

from contextlib import contextmanager
from dataclasses import dataclass
import errno
import math
import os
from pathlib import Path
import pwd
import re
import stat
import subprocess
import time

from media_backup import VIDEO_EXT, no_nested_mounts

KINDS = ("movies", "tv_shows")
VIDEO = VIDEO_EXT | {".m2ts", ".mts", ".flv", ".m2v", ".divx", ".ogv", ".3gp"}
SUBTITLE = {
    ".srt",
    ".ass",
    ".ssa",
    ".vtt",
    ".sub",
    ".idx",
    ".sup",
    ".smi",
    ".sami",
    ".ttml",
    ".dfxp",
    ".usf",
    ".scc",
}
SIDE = {
    ".nfo",
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".webp",
    ".bmp",
    ".tbn",
    ".txt",
    ".sfv",
    ".md5",
    ".url",
    ".xml",
    ".bif",
}
EXTRAS = {
    "extras",
    "trailers",
    "samples",
    "featurettes",
    "deleted scenes",
    "behind the scenes",
    "interviews",
    "shorts",
}
EDITION = re.compile(
    r"(?i)\{edition-([^}]+)\}|\b(director['’]?s cut|theatrical(?: cut)?|final cut|extended(?: cut| edition)?|unrated|uncut|special edition|ultimate edition|remastered|alternate cut)\b"
)
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
AGE = 3600
WEEK = 7 * 86400


def require(ok, message="Library identity or authorization changed"):
    """Fail closed on any stale or inconclusive authorization."""
    if not ok:
        raise ValueError(message)


def clean(path: str) -> Path:
    """Accept only normalized, relative POSIX library components."""
    p = Path(path)
    require(
        bool(p.parts)
        and not p.is_absolute()
        and ".." not in p.parts
        and str(p) == path
        and "\\" not in path
        and not any(ord(c) < 32 for c in path)
    )
    path.encode("utf-8")
    return p


def signature(info):
    """Stable version token for one file, including metadata-change time."""
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


@dataclass(frozen=True)
class File:
    """One observed pathname. This record alone never authorizes deletion."""

    kind: str
    path: str
    version: tuple

    @property
    def key(self):
        return self.kind, self.path

    @property
    def token(self):
        return ":".join(map(str, self.version))

    @property
    def size(self):
        return self.version[2]

    @property
    def stable(self):
        return max(self.version[3:]) <= (time.time() - AGE) * 1e9

    @property
    def category(self):
        p = Path(self.path)
        ext = p.suffix.lower()
        if ext in SUBTITLE:
            return "subtitle"
        if ext in SIDE:
            return "sidecar"
        if ext not in VIDEO:
            return "unknown"
        if any(part.casefold() in EXTRAS for part in p.parts[1:-1]) or re.search(
            r"(?i)(?:^|[-_. ])(?:trailer|sample|featurette|deleted[ ._-]scenes|behind[ ._-]the[ ._-]scenes)(?:[ ._-]?\d+)?$",
            p.stem,
        ):
            return "extra"
        return "video"

    @property
    def edition(self):
        name = re.sub(
            r"[._-]+", " ", Path(self.path).stem.replace("{edition-", "{edition:")
        ).replace("{edition:", "{edition-")
        match = EDITION.search(name)
        return (match[1] or match[2]).strip().casefold() if match else ""


@contextmanager
def directory(path: Path):
    """Walk from / without following symlinks in any component."""
    require(path.is_absolute() and ".." not in path.parts)
    fd = os.open("/", DIR_FLAGS)
    try:
        for part in path.parts[1:]:
            nxt = os.open(part, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = nxt
        yield fd
    finally:
        os.close(fd)


@contextmanager
def opened(root: Path, item: File):
    """Pin a regular object through verification and detect replacement or movement."""
    path = clean(item.path)
    with directory(root / path.parent) as parent:
        fd = os.open(
            path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent
        )
        try:
            info = os.fstat(fd)
            require(stat.S_ISREG(info.st_mode) and signature(info) == item.version)
            yield fd, parent, path.name
        finally:
            os.close(fd)


def discover(kind: str, root: Path, check, empty=None):
    """Collect all regular media files, refusing incomplete walks and mount crossings."""
    no_nested_mounts(root)

    def failed(error):
        raise error

    with directory(root) as base:
        device = os.fstat(base).st_dev
        for name, dirs, files, fd in os.fwalk(
            ".", dir_fd=base, onerror=failed, follow_symlinks=False
        ):
            check()
            info = os.fstat(fd)
            require(info.st_dev == device)
            if (
                empty is not None
                and name != "."
                and not dirs
                and not files
                and max(info.st_mtime, info.st_ctime) <= time.time() - AGE
            ):
                empty[str(clean(str(Path(name))))] = signature(info)
            dirs[:] = [
                d
                for d in dirs
                if not d.startswith(".")
                and d not in ("@eaDir", "#recycle", "lost+found")
            ]
            for leaf in files:
                if leaf.startswith("."):
                    continue
                info = os.stat(leaf, dir_fd=fd, follow_symlinks=False)
                if stat.S_ISREG(info.st_mode) and info.st_dev == device:
                    path = str(Path(name) / leaf)
                    clean(path)
                    yield File(kind, path, signature(info))


def sample(fd: int, user: str, guards: tuple) -> str:
    """Decode up to five seconds at three positions with an unprivileged decoder."""
    account = pwd.getpwnam(user)
    require(account.pw_uid > 0 and account.pw_gid > 0)
    source = [
        "-protocol_whitelist",
        "file",
        "-format_whitelist",
        "matroska,webm,mov,mp4,m4a,3gp,3g2,mj2,avi,mpeg,mpegts,asf,flv,ogg",
        "-i",
        f"/proc/self/fd/{fd}",
    ]

    def run(argv):
        # No shell, interactive input, inherited credentials, network protocols or playlists.
        return subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            user=account.pw_uid,
            group=account.pw_gid,
            extra_groups=[],
            pass_fds=(fd, *guards),
            cwd="/",
            timeout=35,
            env={"LC_ALL": "C"},
        )

    try:
        probe = run(
            [
                "/usr/bin/ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=nw=1:nk=1",
                *source,
            ]
        )
        if probe.returncode:
            return (
                "invalid"
                if b"Invalid data found when processing input" in probe.stderr
                and not any(
                    s in probe.stderr.lower()
                    for s in (
                        b"permission",
                        b"whitelist",
                        b"unsupported",
                        b"i/o error",
                        b"not implemented",
                    )
                )
                else "unknown"
            )
        duration = float(probe.stdout)
        if not math.isfinite(duration) or duration < 1:
            return "unknown"
        for offset in (0, duration / 2, max(0, duration - 8)):
            decode = run(
                [
                    "/usr/bin/ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    "-threads",
                    "2",
                    "-ss",
                    str(offset),
                    *source,
                    "-map",
                    "0:V:0",
                    "-t",
                    "5",
                    "-an",
                    "-sn",
                    "-progress",
                    "pipe:1",
                    "-f",
                    "null",
                    "-",
                ]
            )
            frames = re.findall(rb"(?m)^frame=\s*(\d+)", decode.stdout)
            if decode.returncode or not frames or int(frames[-1]) == 0:
                if (
                    b"Invalid data found when processing input" in decode.stderr
                    and not any(
                        word in decode.stderr.lower()
                        for word in (
                            b"unsupported",
                            b"i/o error",
                            b"permission",
                            b"decoder",
                            b"not implemented",
                        )
                    )
                ):
                    return "invalid"
                return "unknown"
        return "passed"
    except (ValueError, subprocess.TimeoutExpired):
        return "unknown"


def playback(root: Path, item: File, user: str, guards: tuple):
    """Playback failure alone is inconclusive. Require repeatable corruption evidence."""
    if not item.stable:
        return "changing"
    with opened(root, item) as (fd, parent, name):
        result = "invalid" if not item.size else sample(fd, user, guards)
        if result == "invalid":
            result = (
                "damaged"
                if not item.size or sample(fd, user, guards) == "invalid"
                else "unknown"
            )
        require(
            signature(os.fstat(fd))
            == item.version
            == signature(os.stat(name, dir_fd=parent, follow_symlinks=False))
        )
        return result


def quarantine_path(root: Path):
    """Use a separate, private, same-filesystem sibling outside both scan roots."""
    return root.parent / ".media-manager-quarantine"


@contextmanager
def vault(root: Path, create=False):
    """Never adopt a shared, symlinked or cross-device quarantine."""
    with directory(root.parent) as parent:
        name = quarantine_path(root).name
        if create:
            try:
                os.mkdir(name, 0o700, dir_fd=parent)
            except FileExistsError:
                pass
        with directory(quarantine_path(root)) as fd:
            info = os.fstat(fd)
            require(
                info.st_uid == os.geteuid()
                and not info.st_mode & 0o077
                and info.st_dev == root.stat().st_dev
            )
            yield fd


def capture(root: Path, item: File, receipt: str):
    """Move only to a fresh private slot. Verify the captured inode before accepting it."""
    require(item.stable and re.fullmatch("[0-9a-f]{32}", receipt))
    with opened(root, item) as (src, parent, name), vault(root, True) as dest:
        # mkdir is exclusive. A retry never overwrites an earlier capture.
        os.mkdir(receipt, 0o700, dir_fd=dest)
        os.fsync(dest)
        with directory(quarantine_path(root) / receipt) as slot:
            require(
                signature(os.stat(name, dir_fd=parent, follow_symlinks=False))
                == item.version
            )
            os.rename(name, "payload", src_dir_fd=parent, dst_dir_fd=slot)
            os.fsync(slot)
            os.fsync(parent)
            actual = os.stat("payload", dir_fd=slot, follow_symlinks=False)
            require(
                stat.S_ISREG(actual.st_mode)
                and signature(actual) == signature(os.fstat(src))
                and signature(actual)[:4] == item.version[:4],
                "Capture changed; preserve for recovery",
            )
            return signature(actual)


def purge(root: Path, row: dict):
    """Unlink only a verified, mature capture with a private, matching receipt."""
    require(
        re.fullmatch("[0-9a-f]{32}", row["id"])
        and time.time() >= row["time"] + WEEK
        and row.get("repair", "verified") == "verified"
        and not row.get("purged")
    )
    with vault(root) as parent, directory(quarantine_path(root) / row["id"]) as slot:
        info = os.stat("payload", dir_fd=slot, follow_symlinks=False)
        require(
            stat.S_ISREG(info.st_mode) and signature(info) == tuple(row["captured"])
        )
        os.unlink("payload", dir_fd=slot)
        os.fsync(slot)
        os.rmdir(row["id"], dir_fd=parent)
        os.fsync(parent)
        return info.st_blocks * 512 if info.st_nlink == 1 else 0


def prune_empty(root: Path, path: str, protected: set):
    """Only remove newly empty ancestors of a captured file, never a managed title root."""
    for part in clean(path).parents:
        if part == Path(".") or str(part) in protected:
            return
        with directory(root / part.parent) as parent:
            try:
                os.rmdir(part.name, dir_fd=parent)
            except OSError as error:
                if error.errno in (errno.ENOTEMPTY, errno.EEXIST, errno.ENOENT):
                    return
                raise


def remove_empty(root: Path, relative: str, original: tuple):
    """Use rmdir only. Changed, replaced or populated directories survive."""
    path = clean(relative)
    require(len(path.parts) > 1)
    with directory(root / path.parent) as parent:
        try:
            info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            if not stat.S_ISDIR(info.st_mode) or signature(info) != original:
                return False
            os.rmdir(path.name, dir_fd=parent)
            return True
        except OSError as error:
            if error.errno in (errno.ENOTEMPTY, errno.EEXIST, errno.ENOENT):
                return False
            raise
