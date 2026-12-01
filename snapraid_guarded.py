"""Registered SnapRAID workflow shared by the coordinator and installed commands.

The same synchronous, locked transaction owns the gate and parity operation.
Only private metadata/log storage is written by this module; SnapRAID itself owns
parity/content writes. No cached report is accepted as permission for a new job.
"""
from contextlib import ExitStack
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import time
from zoneinfo import ZoneInfo

SETTINGS = Path('/etc/media-manager-snapraid.json')
SNAPRAID = '/usr/bin/snapraid'
LOG_DIRECTORY = Path('/var/log/snapraid-guarded')
LOCK = Path('/run/lock/snapraid-guarded.lock')
ARRAY_DIRECTORY = Path('/var/lib/torrent-guard-maintenance-array')
WRAPPER_MARKER = '# media-manager bundled SnapRAID wrapper v1'
DIFF_KEYS = ('equal', 'added', 'removed', 'updated', 'moved', 'copied', 'restored', 'relocated')
DEFAULT_LIMITS = dict(added=250, removed=50, updated=100, moved=100,
                      copied=250, restored=50, relocated=250)


class GuardedError(RuntimeError):
    """An incomplete observation or failed safety check; never authorizes work."""


def require(condition: bool, message: str) -> None:
    """Fail closed with an operator-readable reason."""
    if not condition:
        raise GuardedError(message)


def private_file(path: Path, *, private=False) -> bytes:
    """Read bounded root-owned regular configuration without following leaf links."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid == 0
                and not info.st_mode & (0o077 if private else 0o022),
                'Unsafe configuration ownership/type/permissions: ' + str(path))
        raw = stream.read(1024 * 1024 + 1)
        require(len(raw) <= 1024 * 1024, 'Oversized configuration')
        return raw


def read_snapraid_config(path: Path, *, root: Path = Path('/')) -> tuple[Path, bytes]:
    """Read native config through root-owned links and protected parent directories.

    Each component is anchored to an open directory descriptor. Only this native
    OMV configuration reader follows links; private registration and executable
    readers retain their no-symlink contract. ``root`` is an isolated host root
    for installer fixtures, never a CLI/environment override.
    """
    pending = list(path.relative_to(root).parts)
    resolved = []
    links = 0
    steps = 0
    with ExitStack() as descriptors:
        def open_at(name, flags, parent=None):
            descriptor = os.open(name, flags, dir_fd=parent)
            descriptors.callback(os.close, descriptor)
            return descriptor

        def protected_directory(descriptor):
            info = os.fstat(descriptor)
            require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0
                    and not info.st_mode & 0o022, 'Unsafe SnapRAID configuration directory')

        directory = open_at(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        protected_directory(directory)
        parents = [directory]
        while pending:
            steps += 1
            require(steps <= 256, 'SnapRAID configuration path exceeds traversal bound')
            component = pending.pop(0)
            if component in ('', '.'):
                continue
            if component == '..':
                require(bool(resolved), 'SnapRAID configuration link escapes trusted root')
                resolved.pop()
                parents.pop()
                continue
            info = os.stat(component, dir_fd=parents[-1], follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode):
                require(info.st_uid == 0, 'SnapRAID configuration symlink is not root-owned')
                links += 1
                require(links <= 16, 'SnapRAID configuration symlink loop or excessive links')
                target = os.readlink(component, dir_fd=parents[-1])
                require(len(target) <= 4096, 'Oversized SnapRAID configuration symlink')
                if target.startswith('/'):
                    parents = [directory]
                    resolved = []
                pending = list(Path(target).parts[1:] if target.startswith('/') else Path(target).parts) + pending
                continue
            if pending:
                child = open_at(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, parents[-1])
                protected_directory(child)
                parents.append(child)
                resolved.append(component)
                continue
            descriptor = open_at(component, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, parents[-1])
            actual = os.fstat(descriptor)
            require(stat.S_ISREG(actual.st_mode) and actual.st_uid == 0
                    and not actual.st_mode & 0o022, 'Unsafe SnapRAID configuration target')
            require((actual.st_dev, actual.st_ino) == (info.st_dev, info.st_ino),
                    'SnapRAID configuration changed while opening')
            raw = bytearray()
            while len(raw) <= 1024 * 1024:
                block = os.read(descriptor, min(65536, 1024 * 1024 + 1 - len(raw)))
                if not block:
                    break
                raw.extend(block)
            require(len(raw) <= 1024 * 1024, 'Oversized SnapRAID configuration')
            return root.joinpath(*resolved, component), bytes(raw)
    raise GuardedError('SnapRAID configuration path does not identify a file')


def safe_path(value: str) -> str:
    """Accept explicit absolute paths only; wildcard registrations are ambiguous."""
    require(isinstance(value, str) and value.startswith('/') and len(value) <= 4096
            and value.isprintable() and '..' not in Path(value).parts
            and not any(char in value for char in '*?[]'), 'Unsupported array path')
    return value


def layout(text: str) -> dict:
    """Parse topology without sourcing a privileged shell or rewriting SnapRAID."""
    data, parity, content, excludes = [], [], [], []
    for line in text.splitlines():
        fields = shlex.split(line, comments=True)
        if not fields:
            continue
        kind = fields[0]
        if kind in ('data', 'disk'):
            require(len(fields) == 3 and re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', fields[1]),
                    'Unsupported data entry')
            data.append({'name': fields[1], 'path': safe_path(fields[2])})
        elif re.fullmatch(r'(?:[2-6]-)?parity', kind):
            require(len(fields) == 2, 'Unsupported parity entry')
            for index, entry in enumerate(fields[1].split(',')):
                parity.append({'name': kind + ':' + str(index), 'path': safe_path(entry)})
        elif kind == 'content':
            require(len(fields) == 2, 'Unsupported content entry')
            content.append(safe_path(fields[1]))
        elif kind == 'exclude' and len(fields) == 2:
            excludes.append(fields[1])
    require(data and parity and content and len(data) + len(parity) <= 32,
            'Incomplete or oversized SnapRAID topology')
    require(len({row['name'] for row in data}) == len(data)
            and len({row['name'] for row in parity}) == len(parity)
            and len(set(content)) == len(content), 'Duplicate array entries')
    require(len({row['path'] for row in data}) == len(data)
            and len({row['path'] for row in parity}) == len(parity), 'Duplicate array paths')
    return dict(data=data, parity=parity, content=content, excludes=excludes)


def mount_record(path: str) -> dict:
    """Observe mounted block filesystem identity, refusing fallback to the OS disk."""
    safe_path(path)
    result = subprocess.run(['/usr/bin/findmnt', '--json', '--target', path,
                             '--output', 'TARGET,UUID,FSTYPE,FSROOT,OPTIONS,MAJ:MIN'],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            timeout=10, check=False)
    require(result.returncode == 0 and len(result.stdout) <= 65536, 'Array mount unavailable')
    entries = json.loads(result.stdout)['filesystems']
    require(len(entries) == 1, 'Ambiguous array mount')
    row = entries[0]
    uuid = row.get('uuid')
    require(isinstance(uuid, str) and re.fullmatch(r'[A-Za-z0-9-]{4,128}', uuid),
            'Array filesystem UUID unavailable')
    target = safe_path(row.get('target'))
    require(target != '/' and Path(path).stat().st_dev != Path('/').stat().st_dev
            and 'rw' in row.get('options', '').split(','),
            'Array mount is read-only or falls back to the root filesystem')
    require(row.get('fstype') in ('xfs', 'ext4', 'btrfs'), 'Unsupported array filesystem type')
    require(Path(path).is_dir() and not Path(path).is_symlink(), 'Array directory unavailable or linked')
    # Match the actual directory device to findmnt, closing a mount-change race.
    number = row.get('maj:min', '')
    require(isinstance(number, str) and re.fullmatch(r'[0-9]+:[0-9]+', number),
            'Array backing device unavailable')
    major, minor = map(int, number.split(':'))
    require(Path(path).stat().st_dev == os.makedev(major, minor), 'Array mount changed during identity check')
    from torrent_guard_array import ArrayCheckError, check_kernel_device
    try:
        check_kernel_device(number)
    except ArrayCheckError as error:
        raise GuardedError('Array backing device is missing/offline') from error
    return {key: row[key] for key in ('target', 'uuid', 'fstype', 'fsroot')}


def validate_settings(config: dict) -> dict:
    """Validate the saved registration before any process or disk operation."""
    require(isinstance(config, dict) and config.get('schema') == 1, 'Unknown guarded registration schema')
    safe_path(config['config'])
    require(re.fullmatch(r'/[A-Za-z0-9_./:+-]+', config['config']), 'Unsupported protected config path')
    registered = config['layout']
    require(isinstance(registered, dict), 'Missing registered topology')
    require(set(registered) == {'data', 'parity', 'content', 'excludes'}, 'Invalid topology fields')
    require(isinstance(registered['data'], list) and isinstance(registered['parity'], list)
            and isinstance(registered['content'], list) and isinstance(registered['excludes'], list),
            'Invalid registered topology')
    require(registered['data'] and registered['parity'] and registered['content']
            and len(registered['data']) + len(registered['parity']) <= 32,
            'Incomplete guarded registration')
    for kind in ('data', 'parity'):
        for row in registered[kind]:
            require(isinstance(row, dict) and set(row) == {'name', 'path'}, 'Invalid registered drive')
            safe_path(row['path'])
            expression = r'[A-Za-z0-9_.-]{1,64}' if kind == 'data' else r'(?:[2-6]-)?parity:[0-9]{1,2}'
            require(isinstance(row['name'], str) and re.fullmatch(expression, row['name']),
                    'Invalid registered drive role')
        require(len({row['name'] for row in registered[kind]}) == len(registered[kind])
                and len({row['path'] for row in registered[kind]}) == len(registered[kind]),
                'Duplicate registered drive')
    for path in registered['content']:
        safe_path(path)
    require(len(set(registered['content'])) == len(registered['content']), 'Duplicate content path')
    paths = {row['path'] for row in registered['data']}
    paths.update(str(Path(row['path']).parent) for row in registered['parity'])
    require(set(config['mounts']) == paths, 'Registered mount set differs from topology')
    for record in config['mounts'].values():
        require(set(record) == {'target', 'uuid', 'fstype', 'fsroot'}
                and isinstance(record['uuid'], str) and record['uuid']
                and record['target'] != '/', 'Invalid registered mount identity')
        safe_path(record['target'])
    limits = config['limits']
    require(set(limits) == set(DIFF_KEYS) - {'equal'} and
            all(type(value) is int and 0 <= value < 10**12 for value in limits.values()),
            'Invalid registered file limits')
    for key, low, high in (('max_changed_percent', 1, 100), ('scrub_percent', 1, 100),
                           ('scrub_older_than_days', 0, 36500)):
        require(type(config[key]) is int and low <= config[key] <= high, 'Invalid ' + key)
    require(isinstance(config['required_excludes'], list)
            and all(isinstance(value, str) and value for value in config['required_excludes']),
            'Invalid required exclusions')
    return config


def load_settings() -> dict:
    """Load private registration; machine-specific identities are never defaults."""
    return validate_settings(json.loads(private_file(SETTINGS, private=True)))


def managed_installation() -> bool:
    """Recognize the installed wrapper without probing storage or running commands."""
    from torrent_guard_array import GUARDED, trusted_guarded
    try:
        trusted_guarded(GUARDED)
        raw = private_file(GUARDED).decode()
        if WRAPPER_MARKER not in raw:
            return False
        expected = {
            'snapraid-guarded': '#!/bin/sh\n' + WRAPPER_MARKER + '\nexec /usr/bin/python3 /usr/local/sbin/snapraid_guarded.py "$@"\n',
            'snapraid-guarded-sync': '#!/bin/sh\n' + WRAPPER_MARKER + '\nexec /usr/local/sbin/snapraid-guarded sync "$@"\n',
            'snapraid-guarded-scrub': '#!/bin/sh\n' + WRAPPER_MARKER + '\nexec /usr/local/sbin/snapraid-guarded scrub "$@"\n',
        }
        for name, content in expected.items():
            wrapper = GUARDED.with_name(name)
            trusted_guarded(wrapper)
            require(private_file(wrapper).decode() == content, 'Packaged guarded wrapper was modified')
        return True
    except (OSError, UnicodeError):
        return False


class Workflow:
    """One locked gate and synchronous operation; no cross-job gate reuse."""

    def __init__(self, config: dict | None = None, *, status_timeout=120, diff_timeout=900):
        self.config = validate_settings(config) if config is not None else load_settings()
        self.stack = ExitStack()
        self.fds = []
        self.status_text = None
        self.gate = None
        self.log_number = 0
        self.status_timeout = status_timeout
        self.diff_timeout = diff_timeout
        self.post_sync_verified = False

    def __enter__(self):
        require(os.geteuid() == 0, 'Run guarded maintenance as root')
        try:
            previous_mask = os.umask(0o077)
            self.stack.callback(os.umask, previous_mask)
            self.lock(LOCK)
            # A blocked kernel I/O child inherits these locks until it exits.
            from media_backup_common import ACTIVE_LOCK_FDS
            self.stack.callback(lambda: ACTIVE_LOCK_FDS.difference_update(self.fds))
            ACTIVE_LOCK_FDS.update(self.fds)
            self.preflight()
            return self
        except BaseException:
            self.stack.close()
            raise

    def __exit__(self, *_exception):
        self.stack.close()

    def lock(self, path: Path) -> None:
        """Open a stable lock inode without truncation; never unlink locks."""
        info = path.parent.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022,
                'Unsafe guarded lock directory')
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        stream = self.stack.enter_context(os.fdopen(fd, 'r+b'))
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022,
                'Unsafe guarded lock')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise GuardedError('Another guarded job or USB backup holds the array lock') from error
        self.fds.append(stream.fileno())

    def writer_lock(self) -> None:
        """Exclude the integrated USB worker before any parity-changing command."""
        if len(self.fds) == 1:
            self.lock(ARRAY_DIRECTORY / 'media-array.lock')
            from media_backup_common import ACTIVE_LOCK_FDS
            ACTIVE_LOCK_FDS.update(self.fds)

    def preflight(self) -> None:
        """Recheck exact topology, mounted UUIDs, metadata and log filesystem space."""
        binary = Path(SNAPRAID)
        info = binary.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_uid == 0
                and not info.st_mode & 0o022 and os.access(binary, os.X_OK),
                'SnapRAID binary is missing or unsafe')
        target, raw = read_snapraid_config(Path(self.config['config']))
        require(getattr(self, 'config_target', target) == target,
                'SnapRAID configuration symlink target changed during the workflow')
        self.config_target = target
        current = layout(raw.decode())
        expected = self.config['layout']
        for kind in ('data', 'parity', 'content'):
            require(current[kind] == expected[kind], 'Config mismatch for registered ' + kind)
        require(all(value in current['excludes'] for value in self.config['required_excludes']),
                'Required SnapRAID exclusion missing')
        for path, record in self.config['mounts'].items():
            require(mount_record(path) == record, 'Array mount/UUID/filesystem identity changed')
        for path in [*current['content'], *(row['path'] for row in current['parity'])]:
            info = Path(path).lstat()
            require(stat.S_ISREG(info.st_mode) and info.st_size > 0, 'Parity or content metadata missing/empty')
        LOG_DIRECTORY.mkdir(mode=0o750, exist_ok=True)
        info = LOG_DIRECTORY.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022,
                'Unsafe guarded log directory')
        space = os.statvfs(LOG_DIRECTORY)
        require(space.f_bavail * space.f_frsize >= 1024**3, 'Less than 1 GiB free on log filesystem')
        for process in Path('/proc').iterdir():
            if process.name.isdigit():
                try:
                    require((process / 'comm').read_text().strip() != 'snapraid',
                            'An independent SnapRAID process is running')
                except (FileNotFoundError, ProcessLookupError):
                    continue

    def call(self, operation: str, *arguments: str) -> tuple[int, str, dict]:
        """Run SnapRAID with separate private logs and inherited exclusion locks."""
        self.log_number += 1
        stamp = datetime.now(ZoneInfo('America/New_York')).strftime('%Y%m%d-%H%M%S')
        prefix = f'{stamp}-{os.getpid()}-{time.time_ns()}-{self.log_number}-{operation}'
        console = LOG_DIRECTORY / (prefix + '.console.log')
        detail = LOG_DIRECTORY / (prefix + '.detail.log')
        print(f'Starting {operation}. Console: {console}; details: {detail}', flush=True)
        from media_backup_common import ACTIVE_LOCK_FDS
        fd = os.open(console, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'wb') as output:
            options = ({'timeout': self.status_timeout} if operation == 'status' else
                       {'timeout': self.diff_timeout} if operation == 'diff' else {})
            result = subprocess.run([SNAPRAID, '-c', str(self.config_target), '-l', str(detail),
                                     *arguments], stdout=output, stderr=subprocess.STDOUT,
                                    pass_fds=tuple(sorted(set(self.fds) | ACTIVE_LOCK_FDS)),
                                    env={**os.environ, 'LC_ALL': 'C'}, check=False, **options)
        raw = console.read_bytes() if operation == 'status' else b''
        require(len(raw) <= 65536, 'SnapRAID status exceeds report bound')
        text = raw.decode('utf-8')
        require(all(char.isprintable() or char in '\n\t\r' for char in text),
                'Invalid controls in SnapRAID status')
        summaries = {}
        if detail.exists():
            # Do not load an unbounded detail log into RAM. Only summary tags are used.
            with detail.open() as stream:
                while line := stream.readline(65537):
                    require(len(line) <= 65536, 'Oversized SnapRAID log line')
                    fields = line.rstrip('\n').split(':', 2)
                    if len(fields) == 3 and fields[0] == 'summary':
                        summaries[fields[1]] = fields[2]
        print(f'{operation} exit code: {result.returncode}', flush=True)
        return result.returncode, text.strip(), summaries

    def status(self) -> str:
        """Require coherent complete console/detail health before trusting parity."""
        code, text, summary = self.call('status', 'status')
        require(code == 0, 'SnapRAID status failed')
        lines = text.splitlines()
        require(not any(re.match(r'DANGER! In the array there are [1-9][0-9]* errors!', line)
                        for line in lines), 'Status has BAD blocks')
        if 'WARNING! The array is NOT fully synced.' in lines:
            state = 'unsynced'
        elif 'No sync is in progress.' in lines and 'No error detected.' in lines:
            state = 'ok'
        else:
            raise GuardedError('Unrecognized or incomplete SnapRAID status')
        require(not summary.get('exit') or summary['exit'] == state,
                'Status disagrees between console and structured log')
        self.status_text = text
        self.status_state = state
        return state

    def diff(self) -> dict:
        """Read and validate the single structured pre-write file inventory."""
        code, _text, summary = self.call('diff', 'diff')
        state = summary.get('exit')
        require(code in (0, 2) and state in ('equal', 'diff', 'unsynced'), 'SnapRAID diff failed')
        require(not (state == 'equal' and code != 0 or state == 'diff' and code != 2),
                'Diff exit code disagrees with summary')
        counts = {}
        for key in DIFF_KEYS:
            value = summary.get(key, '0' if key == 'relocated' else '')
            require(re.fullmatch(r'(0|[1-9][0-9]{0,11})', value), 'Missing/invalid diff count: ' + key)
            counts[key] = int(value)
        changes = sum(value for key, value in counts.items() if key != 'equal')
        require(not (state == 'equal' and changes or state == 'diff' and not changes),
                'Diff state disagrees with change counts')
        self.gate = dict(state=state, counts=counts, limits=self.config['limits'],
                         max_percent=self.config['max_changed_percent'], config=self.config['config'])
        return self.gate

    def thresholds(self) -> None:
        """Retain every original absolute limit and the final percentage guard."""
        require(self.gate is not None, 'No current locked gate')
        counts = self.gate['counts']
        for key, limit in self.config['limits'].items():
            require(counts[key] <= limit, f'{key} exceeds registered limit {limit}')
        total = sum(counts[key] for key in ('equal', 'removed', 'updated', 'moved', 'restored', 'relocated'))
        require(not total or (counts['removed'] + counts['updated']) * 100
                < self.config['max_changed_percent'] * total, 'Removed/updated file percentage reaches limit')

    def check_sync(self) -> dict:
        """Run one locked pre-sync status/diff gate, retaining evidence for this job."""
        self.writer_lock()
        self.status()
        report = self.diff()
        self.thresholds()
        return report

    def sync(self) -> None:
        """Sync directly after this transaction's gate, then verify post-sync parity."""
        self.writer_lock()
        if self.gate is None:
            self.check_sync()
        self.thresholds()
        self.preflight()
        if self.status_state == 'ok' and self.gate['state'] == 'equal':
            self.post_sync_verified = True
            return
        code, _text, summary = self.call('sync', 'sync')
        require(code == 0 and summary.get('exit') == 'ok', 'Sync did not report success')
        for key in ('error_file', 'error_soft', 'error_io', 'error_data'):
            if key in summary:
                require(summary[key].isdigit() and int(summary[key]) == 0, 'Sync reported ' + key)
        self.preflight()
        require(self.status() == 'ok', 'Post-sync parity is not fully synchronized')
        self.post_sync_verified = True

    def scrub(self) -> None:
        """Require a fresh clean diff before scrub, then verify its final status."""
        self.writer_lock()
        # Only the same continuously locked in-process sync may supply status.
        # A standalone scrub/restart always collects its own fresh observation.
        require(self.post_sync_verified or self.status() == 'ok', 'Cannot scrub unsynchronized parity')
        self.post_sync_verified = False
        require(self.diff()['state'] == 'equal', 'Cannot scrub: file changes present')
        self.preflight()
        code, _text, summary = self.call('scrub', '-p', str(self.config['scrub_percent']),
                                         '-o', str(self.config['scrub_older_than_days']), 'scrub')
        require(code == 0 and summary.get('exit') == 'ok', 'Scrub did not report success')
        self.preflight()
        require(self.status() == 'ok', 'Post-scrub parity is not fully synchronized')


def main(argv=None) -> int:
    """Entry point used by all three packaged executable wrappers."""
    arguments = sys.argv[1:] if argv is None else argv
    if len(arguments) != 1 or arguments[0] not in ('preflight', 'diff', 'check-sync', 'sync', 'scrub'):
        print('Usage: snapraid-guarded preflight|diff|check-sync|sync|scrub', file=sys.stderr)
        return 64
    try:
        with Workflow() as workflow:
            mode = arguments[0]
            if mode == 'check-sync':
                try:
                    workflow.check_sync()
                finally:
                    if workflow.gate:
                        print('TG_DIFF_V1 ' + json.dumps(workflow.gate), flush=True)
            elif mode == 'sync':
                workflow.sync()
            elif mode == 'scrub':
                workflow.scrub()
            elif mode == 'diff':
                require(workflow.status() == 'ok' and workflow.diff()['state'] == 'equal',
                        'Differences or unfinished sync found')
        return 0
    except (GuardedError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print('Guarded maintenance stopped: ' + str(error), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
