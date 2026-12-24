"""Registered SnapRAID workflow shared by the coordinator and installed commands.

The same synchronous, locked transaction owns the gate and parity operation.
Only private metadata/log storage is written by this module; SnapRAID itself owns
parity/content writes. No cached report is accepted as permission for a new job.
"""
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import time
import uuid
from zoneinfo import ZoneInfo

from torrent_guard_array import DIFF_KEYS, DIFF_LIMIT_KEYS, DIFF_LIMIT_KEY_SETS, REMOVED_FILE_LIMIT

SETTINGS = Path('/etc/media-manager-snapraid.json')
SNAPRAID = '/usr/bin/snapraid'
LOG_DIRECTORY = Path('/var/log/snapraid-guarded')
LOCK = Path('/run/lock/snapraid-guarded.lock')
SYSTEM_LOCK_DIRECTORY = Path('/run/lock')
ARRAY_DIRECTORY = Path('/var/lib/torrent-guard-maintenance-array')
FALLBACK_LOG_DIRECTORY = ARRAY_DIRECTORY / 'logs'
WRAPPER_MARKER = '# media-manager bundled SnapRAID wrapper v1'
DEFAULT_LIMITS = dict(removed=REMOVED_FILE_LIMIT, updated=100, copied=250, restored=50, relocated=250)
BAD_COUNT = re.compile(r'DANGER! In the array there are ([1-9][0-9]{0,11}) errors!')
BAD_POSITION_LIST = re.compile(
    r'(?:They are at blocks:|They are from block ([0-9]{1,20}) to ([0-9]{1,20}), specifically at blocks:) (.+)')
# Public OMV Extras AMD64 snapraid_12.3-1 package. This build emits version:none
# and uses 12.3 terminal summaries. Unknown vnone builds cannot use this parser.
OMV_12_3_SHA256 = '6a153747725be55bc0053c3a5d75852349dd65ee351570c604359bdd0a39ffe1'
MAX_AUTOMATIC_REPAIR_POSITIONS = 5
REPAIR_WINDOW = 30 * 86400
STORAGE_FAULT = re.compile(
    r'I/O error|medium error|uncorrectable|hard resetting link|link is down|'
    r'failed command:|timed out|device offline|USB disconnect|XFS.*(?:shutdown|corrupt|error)|'
    r'blk_update_request|Buffer I/O|messages? (?:dropped|lost)|callbacks suppressed', re.I)


def marked_positions(lines: list[str], count: int, limit: int = 32) -> frozenset[int] | None:
    """Validate bounded distinct positions from SnapRAID 12.3 and 15.2 status.

    A valid list describes scope only. It contains no device attribution or
    evidence that any of the positions can be repaired safely.
    """
    if not 1 <= count <= limit <= 32:
        return None
    listings = [match for line in lines if (match := BAD_POSITION_LIST.fullmatch(line))]
    if len(listings) != 1:
        return None
    listing = listings[0]
    positions = set()
    last = -1
    for entry in listing[3].split():
        match = re.fullmatch(r'(0|[1-9][0-9]{0,19})(?:-(0|[1-9][0-9]{0,19}))?', entry)
        if not match:
            return None
        start, end = int(match[1]), int(match[2] or match[1])
        if start <= last or end < start or end >= 2**64 or end - start + 1 > count - len(positions):
            return None
        positions.update(range(start, end + 1))
        last = end
    if len(positions) != count:
        return None
    if listing[1] is not None and (min(positions) != int(listing[1]) or max(positions) != int(listing[2])):
        return None
    return frozenset(positions)


def omv_repair_log_version(binary: Path) -> str:
    """Authenticate the known packaged dialect from the actual executable bytes."""
    descriptor = os.open(binary, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, 'rb') as stream:
        observed = os.fstat(stream.fileno())
        require(stat.S_ISREG(observed.st_mode) and observed.st_uid == 0
                and not observed.st_mode & 0o022 and 0 < observed.st_size <= 16 * 1024**2,
                'Unsafe SnapRAID executable for repair assessment')
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        require(digest == OMV_12_3_SHA256, 'SnapRAID executable does not match a validated repair build')
    return 'none'


def reported_bad_positions(lines: list[str]) -> int | None:
    """Read one unambiguous reported count for diagnostics, including large incidents."""
    counts = [int(match[1]) for line in lines if (match := BAD_COUNT.fullmatch(line))]
    if len(counts) == 1 and 'No error detected.' not in lines:
        return counts[0]
    return None


def scrub_error_counts(summary: dict[str, str]) -> dict[str, int]:
    """Keep only bounded numeric diagnostics from a completed scrub command."""
    return {kind: int(value) for kind in ('data', 'io', 'file')
            if re.fullmatch(r'[0-9]{1,12}', value := summary.get('error_' + kind, ''))}


def repairable_status(text: str, summary: dict[str, str], code: int) -> frozenset[int]:
    """Cross-check marked positions and clean parity state for the 12.3 dialect."""
    require(code == 0, 'Cannot assess repair from a failed status command')
    lines = text.splitlines()
    count = reported_bad_positions(lines)
    require(count is not None and lines.count('No sync is in progress.') == 1 and not any(
                line.startswith('WARNING! The array is NOT fully synced') for line in lines),
            'Repair status did not establish the committed parity state')
    require(count <= MAX_AUTOMATIC_REPAIR_POSITIONS,
            f'{count} bad positions exceed the automatic repair limit of {MAX_AUTOMATIC_REPAIR_POSITIONS}')
    positions = marked_positions(lines, count, limit=MAX_AUTOMATIC_REPAIR_POSITIONS)
    require(positions is not None, 'Repair status did not enumerate bounded distinct positions')
    require(summary.get('has_unsynced') == '0' and summary.get('has_rehash') == '0'
            and summary.get('has_bad') == f'{len(positions)}:{min(positions)}:{max(positions)}'
            and 'exit' not in summary, 'Repair status disagrees with the validated 12.3 summaries')
    return positions


def repair_evidence(lines: list[str], operation: str, code: int, positions: frozenset[int],
                    expected_version: str, *, detection=False, isolated_read=False) -> frozenset[tuple[int, str, str]]:
    """Classify the 12.3 repair dialect without treating escaped names as paths.

    Attributed entries are (logical position, logical drive, opaque file token).
    The empty token denotes parity. Classification is evidence, not permission
    to write; callers must separately prove scope, quiescence and array health.
    """
    require(operation in ('check', 'fix', 'scrub') and expected_version in ('12.3', 'none'),
            'Unsupported repair log dialect')
    require(1 <= len(positions) <= 32 and len(lines) <= 250000, 'Repair evidence exceeds scope bounds')
    summaries = {}
    errors, fixed, files = set(), set(), set()
    versions, commands = [], []
    fatal = []
    for line in lines:
        require(len(line) <= 65536 and all(c.isprintable() or c == '\t' for c in line),
                'Invalid or oversized repair log line')
        fields = line.split(':')
        tag = fields[0]
        if tag == 'version':
            versions.append(fields[1:])
        elif tag == 'command':
            commands.append(fields[1:])
        elif tag == 'summary':
            require(len(fields) == 3 and fields[1] not in summaries, 'Malformed or duplicate repair summary')
            summaries[fields[1]] = fields[2]
        elif tag in ('error', 'parity_error', 'fixed', 'parity_fixed'):
            is_fix = tag in ('fixed', 'parity_fixed')
            parity = tag.startswith('parity_')
            require(len(fields) == (4 if parity else 5), 'Malformed repair event')
            _, position, role, *payload = fields
            require(re.fullmatch(r'[0-9]{1,20}', position) and int(position) in positions
                    and re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', role), 'Repair event outside marked positions')
            token = '' if parity else payload[0]
            expression = ((r' Fixed data error' if parity else r' Fixed data error at position [0-9]+') if is_fix
                          else (r' Data error, diff bits [0-9]+/[0-9]+' if parity
                                else r' Data error at position [0-9]+, diff bits [0-9]+/[0-9]+'))
            if isolated_read and not is_fix:
                expression = (r' Read EIO error\. Input/output error' if parity else
                              r' Read EIO error at position [0-9]+\. Input/output error')
            require((parity or re.fullmatch(r'(?:[^\\]|\\[\\dnr])+', token))
                    and re.fullmatch(expression, payload[-1]),
                    'Repair log contains I/O, file change or unsupported damage')
            target = fixed if is_fix else errors
            entry = (int(position), role, token)
            require(entry not in target, 'Duplicate repair log event')
            target.add(entry)
        elif tag == 'status':
            require(operation == 'scrub' or fields[1:2] != ['unrecoverable'],
                    'SnapRAID reports unrecoverable damage')
            require(len(fields) == 4 and fields[1] == ('recoverable' if operation == 'check' else 'recovered'),
                    'Unexpected repair file result')
            require(tuple(fields[2:]) not in files, 'Duplicate repair file result')
            files.add(tuple(fields[2:]))
        elif tag == 'msg' and fields[1:2] == ['fatal']:
            fatal.append(line)
        elif tag == 'msg' and fields[1:2] == ['error']:
            diagnostic = (r"msg:error: Input/Output error in (?:file|parity) '.+' at position '[0-9]+'"
                          if isolated_read else
                          r"msg:error: Data error in file '.+' at position '[0-9]+', diff bits [0-9]+/[0-9]+")
            require(detection and re.fullmatch(diagnostic, line),
                'Unexpected repair error diagnostic')
        elif (tag.startswith(('error', 'parity_error', 'recover_', 'unrecoverable', 'collision', 'hash_'))
              or tag.endswith(('_fixed', '_error'))):
            raise GuardedError('Unrecognized or unsafe repair event')

    require(versions == [[expected_version]] and commands == [[operation]], 'Wrong repair log version or command')
    if operation == 'scrub':
        if detection:
            expected_errors = {'error_file': '0', 'error_io': '0',
                               'error_data': str(len(errors)), 'exit': 'error'}
            if isolated_read:
                require(len(positions) == 1, 'Diagnostic reread requires one isolated read error')
                expected_errors.update(error_io='1', error_data='0')
            require(code == 1 and not (fixed or files)
                    and {row[0] for row in errors} == positions and len(errors) == len(positions)
                    and len({row[1] for row in errors}) == 1
                    and summaries == expected_errors,
                    'Scrub did not prove eligible damage on the marked positions')
            return frozenset(errors)
        require(code == 0 and not (errors or fixed or files or fatal)
                and summaries == {'error_file': '0', 'error_io': '0', 'error_data': '0', 'exit': 'ok'},
                'Targeted verification scrub did not finish cleanly')
        return frozenset()

    require({row[0] for row in errors} == positions and len(errors) == len(positions)
            and len({row[1] for row in errors}) == 1
            and len({bool(row[2]) for row in errors}) == 1,
            'Repair positions do not map to one logical drive')
    require(files == {(role, token) for _, role, token in errors if token}, 'Repair file outcomes do not match damage')
    expected = {'error': str(len(errors)), 'error_unrecoverable': '0'}
    if operation == 'check':
        expected['exit'] = 'recoverable'
        require(code == 1 and not fixed and fatal == ['msg:fatal: WARNING! There are errors!'],
                'Recoverability check did not establish complete recovery evidence')
    else:
        expected.update(error_recovered=str(len(errors)), exit='recovered')
        require(code == 0 and not fatal and fixed == errors, 'Targeted fix did not prove every expected repair')
    require(summaries == expected, 'Repair summary did not account for all expected outcomes')
    return frozenset(errors)


class GuardedError(RuntimeError):
    """An incomplete observation or failed safety check; never authorizes work."""


class BadPositions(GuardedError):
    """Status reported recorded bad positions."""


def require(condition: bool, message: str) -> None:
    """Fail closed with an operator-readable reason."""
    if not condition:
        raise GuardedError(message)


def failure_reason(error: Exception) -> str:
    """Publish only controlled check messages or OS reasons, never command output."""
    if isinstance(error, GuardedError):
        text = str(error)
    elif isinstance(error, OSError):
        text = f"{type(error).__name__}: {error.strerror or 'filesystem operation failed'}"
    else:
        text = type(error).__name__ + ': guarded observation failed'
    return ''.join(char if char.isprintable() else ' ' for char in text)[:600]


class CoordinatorLog:
    """Private daily audit opened before preflight, with a protected fallback.

    Only fixed diagnostic labels, registered filesystem observations and controlled
    exceptions belong here. Never pass environment/configuration dumps or output.
    Directory descriptors anchor creation and retention; no existing inode is replaced.
    """

    def __init__(self, retention_days: int = 30):
        require(type(retention_days) is int and 1 <= retention_days <= 3650,
                'log_retention_days must be an integer from 1 to 3650')
        self.path = None
        self.stream = None
        self.errors = []
        for directory in (LOG_DIRECTORY, FALLBACK_LOG_DIRECTORY):
            try:
                parent = directory.parent.lstat()
                require(stat.S_ISDIR(parent.st_mode) and parent.st_uid == 0
                        and not parent.st_mode & 0o022, 'Unsafe coordinator log parent directory')
                directory.mkdir(mode=0o700, exist_ok=True)
                fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    info = os.fstat(fd)
                    require(info.st_uid == 0 and not info.st_mode & 0o022,
                            'Unsafe coordinator log directory')
                    name = datetime.now(ZoneInfo('America/New_York')).strftime('%Y%m%d-coordinator.log')
                    output = os.open(name, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                                     0o600, dir_fd=fd)
                    try:
                        info = os.fstat(output)
                        require(stat.S_ISREG(info.st_mode) and info.st_uid == 0
                                and not info.st_mode & 0o077 and info.st_nlink == 1,
                                'Unsafe coordinator log file')
                        self.stream = os.fdopen(output, 'a', buffering=1)
                    except BaseException:
                        os.close(output)
                        raise
                    self.path = directory / name
                    self.write('Coordinator preflight audit opened')
                    self.prune(fd, retention_days)
                finally:
                    os.close(fd)
                break
            except (OSError, GuardedError) as error:
                if self.stream is not None:
                    self.stream.close()
                    self.stream = None
                    self.path = None
                self.errors.append(f'{directory}: {failure_reason(error)}')
        if self.stream is None:
            raise GuardedError('No safe coordinator log destination: ' + '; '.join(self.errors))
        for error in self.errors:
            self.write('Logging fallback: ' + error)

    def prune(self, directory_fd: int, retention_days: int) -> None:
        """Remove only old owned regular generated logs, without following links."""
        cutoff = datetime.now(ZoneInfo('America/New_York')).date() - timedelta(days=retention_days)
        for name in os.listdir(directory_fd):
            if not re.fullmatch(r'[0-9]{8}(?:-coordinator|-[0-9]{6}-[0-9]+-[0-9]+-[0-9]+-(?:status|diff|sync|scrub)\.(?:console|detail))\.log', name):
                continue
            try:
                day = datetime.strptime(name[:8], '%Y%m%d').date()
                info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                if day < cutoff and stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022:
                    os.unlink(name, dir_fd=directory_fd)
            except (OSError, ValueError):
                continue  # Retention must never remove unfamiliar files or weaken a gate.

    def write(self, text: str) -> None:
        """Append a single bounded diagnostic record and flush before a possible crash."""
        safe = ''.join(char if char.isprintable() else ' ' for char in text)[:8192]
        self.stream.write(datetime.now(ZoneInfo('America/New_York')).isoformat() + ' ' + safe + '\n')
        self.stream.flush()

    def close(self) -> None:
        """Close this invocation's daily audit descriptor."""
        self.stream.close()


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


def read_integrity_records() -> list[dict]:
    """Read one complete version of the atomically replaced private incident ledger."""
    path = ARRAY_DIRECTORY / 'integrity.json'
    try:
        raw = private_file(path, private=True)
    except FileNotFoundError:
        return []
    info = ARRAY_DIRECTORY.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o077,
            'Unsafe integrity ledger directory')
    records = json.loads(raw)
    require(isinstance(records, list) and len(records) <= 512, 'Invalid integrity incident ledger')
    for record in records:
        require(isinstance(record, dict) and re.fullmatch(r'[a-f0-9]{32}', record.get('id', ''))
                and record.get('stage') in ('blocked', 'assessing', 'rereading', 'reserved', 'verifying', 'verified', 'resolved')
                and type(record.get('at')) in (int, float) and 0 < record['at'] < 10**11
                and isinstance(record.get('positions'), list)
                and len(record['positions']) <= 32
                and all(type(item) is int and 0 <= item < 2**64 for item in record['positions']),
                'Invalid integrity incident record')
    return records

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
                    and not info.st_mode & 0o022, f'Unsafe SnapRAID configuration directory: {os.readlink(f"/proc/self/fd/{descriptor}")} uid={info.st_uid} mode={stat.S_IMODE(info.st_mode):04o}')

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
                    and not actual.st_mode & 0o022, f'Unsafe SnapRAID configuration target: {root.joinpath(*resolved, component)} uid={actual.st_uid} mode={stat.S_IMODE(actual.st_mode):04o}')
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
    require(isinstance(limits, dict)
            and limits.keys() in DIFF_LIMIT_KEY_SETS and
            all(type(value) is int and 0 <= value < 10**12 for value in limits.values()),
            'Invalid registered file limits')
    for key, low, high in (('max_changed_percent', 1, 100), ('scrub_percent', 1, 100),
                           ('scrub_older_than_days', 0, 36500)):
        require(type(config[key]) is int and low <= config[key] <= high, 'Invalid ' + key)
    require(isinstance(config['required_excludes'], list)
            and all(isinstance(value, str) and value for value in config['required_excludes']),
            'Invalid required exclusions')
    require(type(config.get('log_retention_days', 30)) is int
            and 1 <= config.get('log_retention_days', 30) <= 3650, 'Invalid log_retention_days')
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


@contextmanager
def guarded_lock(path: Path, audit=None):
    """Hold the original protected inode, allowing an enrolled reader to drain."""
    from contextlib import nullcontext
    from media_read_admission import AdmissionError, maintenance_priority

    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory)
        sticky_system = path.parent == SYSTEM_LOCK_DIRECTORY and bool(info.st_mode & stat.S_ISVTX)
        detail = f'{path.parent} uid={info.st_uid} mode={stat.S_IMODE(info.st_mode):04o}'
        if audit:
            audit.write('CHECK lock directory ' + detail)
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0
                and (not info.st_mode & 0o022 or sticky_system),
                'Unsafe guarded lock directory: ' + detail)
        fd = os.open(path.name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                     0o600, dir_fd=directory)
    finally:
        os.close(directory)
    stream = os.fdopen(fd, 'r+b')
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022,
                f'Unsafe guarded lock: {path} uid={info.st_uid} mode={stat.S_IMODE(info.st_mode):04o}')
        try:
            intent = (
                maintenance_priority(ARRAY_DIRECTORY)
                if path in (LOCK, ARRAY_DIRECTORY / 'media-array.lock') else nullcontext()
            )
            with intent:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise GuardedError('Another guarded job or USB backup holds the array lock') from error
        except AdmissionError as error:
            raise GuardedError(str(error)) from error
        if audit:
            audit.write(f'PASS lock {path} uid={info.st_uid} mode={stat.S_IMODE(info.st_mode):04o}')
        from media_backup_retention import retention_hold
        try:
            with retention_hold() if path == LOCK else nullcontext():
                yield stream.fileno()
        except AdmissionError as error:
            raise GuardedError(str(error)) from error
    finally:
        stream.close()



def scrub_accessed_mb(fd: int) -> int | None:
    """Read only a completed scrub's numeric transfer total from its own console."""
    try:
        # Progress updates use carriage returns and can span many megabytes.
        offset = max(0, os.fstat(fd).st_size - 65536)
        tail = os.pread(fd, 65536, offset)
    except OSError:
        return None  # Optional reporting must never change the job outcome.
    matches = re.findall(
        rb'(?:^|[\r\n]) *100% completed, +([0-9]{1,15}) MB accessed in [0-9]+:[0-9]{2} *(?=[\r\n]|$)',
        tail)
    return int(matches[0]) if len(matches) == 1 else None


class Workflow:
    """One locked gate and synchronous operation; no cross-job gate reuse."""

    def __init__(self, config: dict | None = None, *, status_timeout=120, diff_timeout=900):
        self.config = validate_settings(config) if config is not None else load_settings()
        self.stack = ExitStack()
        self.fds = []
        self.status_text = None
        self.status_observation = None
        self.gate = None
        self.log_number = 0
        self.status_timeout = status_timeout
        self.diff_timeout = diff_timeout
        self.post_sync_verified = False
        self.scrub_failure = None
        self.scrub_mb = None
        self.scrub_before = None
        self.audit = None

    def __enter__(self):
        require(os.geteuid() == 0, 'Run guarded maintenance as root')
        try:
            previous_mask = os.umask(0o077)
            self.stack.callback(os.umask, previous_mask)
            self.start_log()
            self.lock(LOCK)
            # A blocked kernel I/O child inherits these locks until it exits.
            from media_backup_common import ACTIVE_LOCK_FDS
            self.stack.callback(lambda: ACTIVE_LOCK_FDS.difference_update(self.fds))
            ACTIVE_LOCK_FDS.update(self.fds)
            self.preflight()
            return self
        except BaseException as error:
            try:
                if self.audit:
                    self.audit.write('FAIL ' + type(error).__name__ + ': ' + str(error))
            finally:
                self.stack.close()
            raise

    def __exit__(self, *_exception):
        self.stack.close()

    def lock(self, path: Path) -> None:
        """Open a stable lock inode without truncation; never unlink locks."""
        self.fds.append(self.stack.enter_context(guarded_lock(path, self.audit)))

    def writer_lock(self) -> None:
        """Exclude the integrated USB worker before any parity-changing command."""
        if len(self.fds) == 1:
            self.lock(ARRAY_DIRECTORY / 'media-array.lock')
            from media_backup_common import ACTIVE_LOCK_FDS
            ACTIVE_LOCK_FDS.update(self.fds)

    def start_log(self) -> None:
        """Open the daily coordinator audit before the first check."""
        if self.audit is None:
            self.audit = CoordinatorLog(self.config.get('log_retention_days', 30))
            self.stack.callback(self.audit.close)

    def check(self, label: str, function):
        """Audit each preflight observation and preserve its exact private exception."""
        self.audit.write('CHECK ' + label)
        try:
            result = function()
        except Exception as error:
            # Inputs here are filesystem observations, never credentials or API output.
            self.audit.write('FAIL ' + label + ': ' + type(error).__name__ + ': ' + str(error))
            raise
        self.audit.write('PASS ' + label)
        return result

    def preflight(self) -> None:
        """Recheck exact topology, mounted UUIDs, metadata and log filesystem space."""
        self.start_log()
        def binary_check():
            binary = Path(SNAPRAID)
            info = binary.lstat()
            require(stat.S_ISREG(info.st_mode) and info.st_uid == 0
                    and not info.st_mode & 0o022 and os.access(binary, os.X_OK),
                    f'SnapRAID binary is missing or unsafe: {binary} uid={info.st_uid} mode={stat.S_IMODE(info.st_mode):04o}')
        self.check('SnapRAID executable', binary_check)
        target, raw = self.check('native configuration ' + self.config['config'],
                                 lambda: read_snapraid_config(Path(self.config['config'])))
        self.check('configuration target identity', lambda: require(
            getattr(self, 'config_target', target) == target,
            'SnapRAID configuration symlink target changed during the workflow'))
        self.config_target = target
        current = self.check('configuration topology', lambda: layout(raw.decode()))
        for kind in ('data', 'parity', 'content'):
            self.check('registered ' + kind, lambda: require(
                current[kind] == self.config['layout'][kind], 'Config mismatch for registered ' + kind))
        self.check('required exclusions', lambda: require(
            all(value in current['excludes'] for value in self.config['required_excludes']),
            'Required SnapRAID exclusion missing'))
        for path, record in self.config['mounts'].items():
            def mount_check():
                observed = mount_record(path)
                self.audit.write(f'MOUNT {path} expected={record!r} observed={observed!r}')
                require(observed == record, 'Array mount/UUID/filesystem identity changed: ' + path)
            self.check('mount ' + path, mount_check)
        for path in [*current['content'], *(row['path'] for row in current['parity'])]:
            def metadata_check():
                info = Path(path).lstat()
                self.audit.write(f'FILE {path} uid={info.st_uid} mode={stat.S_IMODE(info.st_mode):04o} size={info.st_size}')
                require(stat.S_ISREG(info.st_mode) and info.st_size > 0,
                        'Parity or content metadata missing/empty: ' + path)
            self.check('metadata ' + path, metadata_check)
        def log_check():
            LOG_DIRECTORY.mkdir(mode=0o750, exist_ok=True)
            info = LOG_DIRECTORY.lstat()
            require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022,
                    f'Unsafe guarded log directory: {LOG_DIRECTORY} uid={info.st_uid} mode={stat.S_IMODE(info.st_mode):04o}')
            space = os.statvfs(LOG_DIRECTORY)
            self.audit.write(f'LOG free_bytes={space.f_bavail * space.f_frsize}')
            require(space.f_bavail * space.f_frsize >= 1024**3, 'Less than 1 GiB free on log filesystem')
        self.check('operation log directory and free space', log_check)
        def process_check():
            for process in Path('/proc').iterdir():
                if process.name.isdigit():
                    try:
                        require((process / 'comm').read_text().strip() != 'snapraid',
                                'An independent SnapRAID process is running: PID ' + process.name)
                    except (FileNotFoundError, ProcessLookupError):
                        continue
        self.check('independent SnapRAID processes', process_check)

    def call(self, operation: str, *arguments: str) -> tuple[int, str, dict]:
        """Run SnapRAID with separate private logs and inherited exclusion locks."""
        self.log_number += 1
        stamp = datetime.now(ZoneInfo('America/New_York')).strftime('%Y%m%d-%H%M%S')
        prefix = f'{stamp}-{os.getpid()}-{time.time_ns()}-{self.log_number}-{operation}'
        directory = getattr(self, 'repair_log_directory', None) or LOG_DIRECTORY
        console = directory / (prefix + '.console.log')
        detail = directory / (prefix + '.detail.log')
        self.last_detail = detail
        print(f'Starting {operation}. Console: {console}; details: {detail}', flush=True)
        from media_backup_common import ACTIVE_LOCK_FDS
        access = os.O_RDWR if operation == 'scrub' else os.O_WRONLY
        fd = os.open(console, access | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'wb') as output:
            options = ({'timeout': self.status_timeout} if operation == 'status' else
                       {'timeout': self.diff_timeout} if operation == 'diff' else
                       {'timeout': 3600} if operation.startswith('repair-') else {})
            outcome = {'operation': operation, 'at': time.time()}
            try:
                result = subprocess.run([SNAPRAID, '-c', str(self.config_target), '-l', str(detail),
                                         *arguments], stdout=output, stderr=subprocess.STDOUT,
                                        pass_fds=tuple(sorted(set(self.fds) | ACTIVE_LOCK_FDS)),
                                        env={**os.environ, 'LC_ALL': 'C'}, check=False, **options)
                outcome['exit_code'] = result.returncode
                if operation == 'scrub' and result.returncode == 0:
                    self.scrub_mb = scrub_accessed_mb(fd)
            except (OSError, subprocess.SubprocessError) as error:
                outcome['failure'] = type(error).__name__
                raise
            finally:
                if getattr(self, 'repair_log_directory', None):
                    from media_backup_common import atomic_json
                    output.flush()
                    os.fsync(output.fileno())
                    if detail.is_file():
                        detail_fd = os.open(detail, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                        try:
                            os.fsync(detail_fd)
                        finally:
                            os.close(detail_fd)
                    atomic_json(directory / (prefix + '.result.json'), outcome)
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
                    if operation == 'diff':
                        require(fields[0] not in ('error', 'fatal') and fields[:2] != ['msg', 'error'],
                                'SnapRAID diff reported an error')
                        # SnapRAID 12.3 logs its routine parity recommendation
                        # as msg:fatal even on a clean, successful inventory.
                        if fields[:2] == ['msg', 'fatal'] and not re.fullmatch(
                                r"msg:fatal: WARNING! For \d+ disks, it's recommended to use "
                                r"(?:two|three|four|five|six) parity levels\.", line.rstrip('\n')):
                            self.diff_warning = True
                    if len(fields) == 3 and fields[0] == 'summary':
                        if operation == 'diff' or getattr(self, 'repair_log_directory', None):
                            require(fields[1] not in summaries, 'Duplicate SnapRAID summary')
                        if (operation == 'status' and fields[1] in ('has_unscrubbed', 'parity_block_count')
                                and fields[1] in summaries):
                            # Ambiguous optional counters cannot supply exact progress.
                            summaries[fields[1]] = ''
                            continue
                        summaries[fields[1]] = fields[2]
        print(f'{operation} exit code: {result.returncode}', flush=True)
        return result.returncode, text.strip(), summaries

    def status(self) -> str:
        """Require coherent complete console/detail health before trusting parity."""
        self.status_observation = None
        code, text, summary = self.call('status', 'status')
        require(code == 0, 'SnapRAID status failed')
        self.status_observation = (time.time(), text)
        self.status_summary = summary
        lines = text.splitlines()
        if any(re.match(r'DANGER! In the array there are [1-9][0-9]* errors!', line) for line in lines):
            raise BadPositions('Status has BAD blocks')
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
        self.diff_warning = False
        code, _text, summary = self.call('diff', 'diff')
        require(all(value == '0' for key, value in summary.items() if key.startswith('error')),
                'SnapRAID diff reported errors')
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
        limits = {key: self.config['limits'][key] for key in DIFF_LIMIT_KEYS}
        # Upgrades can enforce the new policy without rewriting the private registration.
        limits['removed'] = REMOVED_FILE_LIMIT
        self.gate = dict(state=state, counts=counts, limits=limits,
                         max_percent=self.config['max_changed_percent'], config=self.config['config'])
        return self.gate

    def thresholds(self) -> None:
        """Enforce the effective limits from the current locked diff before writing."""
        require(self.gate is not None, 'No current locked gate')
        counts = self.gate['counts']
        for key, limit in self.gate['limits'].items():
            require(counts[key] <= limit, f'{key}={counts[key]} exceeds limit {limit}')
        total = sum(counts[key] for key in ('equal', 'removed', 'updated', 'moved', 'restored', 'relocated'))
        require(not total or (counts['removed'] + counts['updated']) * 100
                < self.config['max_changed_percent'] * total, 'Removed/updated file percentage reaches limit')

    def integrity_records(self) -> list[dict]:
        """Read the incident ledger for guarded decisions under the writer locks."""
        return read_integrity_records()

    def save_integrity(self, records: list[dict]) -> None:
        """Preserve each attempt before changing the array."""
        from media_backup_common import atomic_json
        info = ARRAY_DIRECTORY.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o077,
                'Unsafe integrity ledger directory')
        require(len(records) <= 512, 'Integrity history is full; preserve it for operator review')
        atomic_json(ARRAY_DIRECTORY / 'integrity.json', records)
        self.repair_result = records[-1]
        publish = getattr(self, 'publish_repair', None)
        if publish is not None:
            publish(self)

    def require_no_integrity_hold(self) -> list[dict]:
        """Stop all guarded writing when any incident remains unresolved."""
        records = self.integrity_records()
        for record in reversed(records):
            if record['stage'] not in ('verified', 'resolved'):
                self.repair_result = record
                raise GuardedError('Unresolved SnapRAID integrity incident ' + record['id']
                                   + '; review saved evidence and resolve the incident')
        require(not self.sync_intent(), 'A SnapRAID sync was interrupted or failed; resolve the integrity hold first')
        return records

    def sync_intent(self, value=None) -> bool:
        """Keep an interrupted enabled workflow from replacing its recovery point."""
        path = ARRAY_DIRECTORY / 'integrity-sync.json'
        if value is not None:
            from media_backup_common import atomic_json
            info = ARRAY_DIRECTORY.lstat()
            require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o077,
                    'Unsafe integrity intent directory')
            atomic_json(path, {'pending': value})
            return value
        try:
            state = json.loads(private_file(path, private=True))
        except FileNotFoundError:
            return False
        require(isinstance(state, dict) and set(state) == {'pending'} and type(state['pending']) is bool,
                'Invalid integrity sync intent')
        return state['pending']

    def status_for_write(self, *, allow_repair=True, must_repair=False) -> str:
        """Reconcile bad positions before allowing sync or after checksum-only scrub."""
        records = self.require_no_integrity_hold()
        try:
            state = self.status()
        except BadPositions:
            observation = getattr(self, 'status_observation', None)
            count = reported_bad_positions(observation[1].splitlines()) if observation else None
            record = {'id': uuid.uuid4().hex, 'at': time.time(), 'stage': 'blocked', 'positions': [],
                      'session': getattr(self, 'repair_session', ''),
                      'reason': 'SnapRAID reports recorded bad positions',
                      'bad_position_count': count}
            if must_repair and self.scrub_failure is not None:
                record['scrub_errors'] = self.scrub_failure['errors']
                self.scrub_failure['incident_id'] = record['id']
            records.append(record)
            self.save_integrity(records)
            require(allow_repair and getattr(self, 'verify_repair_writers', None) is not None,
                    'Status has BAD blocks; automatic repair is not authorized in this workflow')
            return self.repair_incident(records, record)
        require(not must_repair, 'Scrub failed without a verified repairable checksum incident')
        return state

    def repair_hardware(self, session: str) -> dict[str, str]:
        """Require all registered physical disks and known healthy hardware baselines."""
        from torrent_guard_array import check_smart_health, read_command
        from media_backup_common import ACTIVE_LOCK_FDS
        descriptors = tuple(sorted(set(self.fds) | ACTIVE_LOCK_FDS))
        kernel = read_command(['/usr/bin/journalctl', '--dmesg', '--boot', '--no-pager',
                               '--output=short-monotonic', '--quiet'], 30,
                              limit=16 * 1024**2, pass_fds=descriptors)
        require(kernel.complete and kernel.code == 0 and 'Linux version ' in kernel.output
                and not STORAGE_FAULT.search(kernel.output),
                'Kernel storage evidence is unavailable or contains a fault; repair withheld')
        report = check_smart_health(str(self.config_target), ARRAY_DIRECTORY, session, 30,
                                    preflight=self.preflight, pass_fds=descriptors)
        samples = report['samples']
        require(report['complete'] and not report['critical'] and samples,
                'SMART readings are incomplete or critical; repair withheld')
        identities = {}
        for sample in samples:
            metrics, deltas = sample['metrics'], sample['deltas']
            keys = ('reallocated', 'pending', 'uncorrectable', 'crc')
            historical = {f'reallocated sectors={metrics.get("reallocated")}',
                          f'interface CRC errors={metrics.get("crc")} (check cable/controller)'}
            require(sample['protocol'] == 'ATA' and set(sample['warnings']) <= historical
                    and type(metrics.get('temperature')) is int
                    and all(type(metrics.get(key)) is int and deltas.get(key) == 0 for key in keys),
                    'Repair requires a clean, stable SMART and transport baseline on every disk')
            for role in sample['roles']:
                require(role not in identities, 'Repair disk mapping is ambiguous')
                identities[role] = sample['identity']
        layout = self.config['layout']
        roles = [row['name'] for row in layout['data']]
        # The 12.3 device log does not positively attribute split parity.
        parity = [row['name'].split(':')[0] for row in layout['parity']]
        require(len(set(parity)) == len(parity)
                and set(roles + parity) == set(identities)
                and len(set(identities.values())) == len(roles) + len(parity),
                'Repair requires unambiguous registered physical disks and unsplit parity')
        return identities

    def copy_recovery_metadata(self, directory: Path, raw: bytes) -> None:
        """Copy consistent content files off the array before the first repair write."""
        from media_backup_common import sync_dir
        host_device = directory.stat().st_dev
        require(all(Path(path).stat().st_dev != host_device for path in self.config['mounts']),
                'Repair evidence storage must be outside registered data and parity filesystems')
        digests, devices = set(), set()
        with (directory / 'snapraid.conf').open('xb') as output:
            output.write(raw)
            output.flush()
            os.fsync(output.fileno())
        for index, name in enumerate(self.config['layout']['content']):
            descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, 'rb') as source:
                before = os.fstat(source.fileno())
                free = os.statvfs(directory)
                require(stat.S_ISREG(before.st_mode) and before.st_uid == 0
                        and not before.st_mode & 0o022 and 0 < before.st_size <= 2 * 1024**3
                        and free.f_bavail * free.f_frsize >= before.st_size + 1024**3,
                        'Content copy is unsafe or has insufficient protected storage')
                digest = hashlib.sha256()
                with (directory / f'content-{index}.snapraid').open('xb') as output:
                    remaining = before.st_size
                    while remaining:
                        block = source.read(min(remaining, 1024 * 1024))
                        require(block, 'Content changed during recovery copy')
                        digest.update(block)
                        output.write(block)
                        remaining -= len(block)
                    output.flush()
                    os.fsync(output.fileno())
                after = os.fstat(source.fileno())
                require((before.st_size, before.st_mtime_ns, before.st_ctime_ns) ==
                        (after.st_size, after.st_mtime_ns, after.st_ctime_ns),
                        'Content changed during recovery copy')
                digests.add(digest.hexdigest())
                devices.add(before.st_dev)
        require(len(digests) == 1 and len(devices) >= 2,
                'Content copies disagree or are not on independent filesystems')
        sync_dir(directory)
        sync_dir(directory.parent)

    def repair_command(self, stage: str, args: tuple[str, ...], positions: frozenset[int],
                       version: str) -> frozenset:
        """Validate a bounded private structured log from a known repair command."""
        code, _, summary = self.call('repair-' + stage, *args)
        if stage == 'fix':
            recovered = summary.get('error_recovered', '')
            if re.fullmatch(r'[0-9]{1,12}', recovered):
                self.repair_result['fix_recovered'] = int(recovered)
        unrecoverable = summary.get('error_unrecoverable', '')
        if stage in ('check', 'fix') and re.fullmatch(r'[1-9][0-9]{0,11}', unrecoverable):
            self.repair_result['unrecoverable_errors'] = int(unrecoverable)
            errors = 'error' if unrecoverable == '1' else 'errors'
            raise GuardedError(f'SnapRAID reports {unrecoverable} unrecoverable {errors}')
        try:
            return repair_evidence(self.repair_log_lines(self.last_detail), args[-1], code, positions, version)
        except (GuardedError, OSError, UnicodeError):
            if stage == 'verify':
                self.repair_result['verification_errors'] = scrub_error_counts(summary)
            raise

    @staticmethod
    def repair_log_lines(path: Path) -> list[str]:
        """Read a complete, root-owned structured log within the repair bound."""
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o077,
                    'Repair command log is unsafe')
            raw = stream.read(16 * 1024**2 + 1)
        require(len(raw) <= 16 * 1024**2 and raw.endswith(b'\n'), 'Repair command log is incomplete or oversized')
        return raw.decode('utf-8').splitlines()

    def repair_incident(self, records: list[dict], record: dict) -> str:
        """Write at most one repair after independent scope and hardware checks."""
        from media_backup_common import sync_dir
        try:
            positions = repairable_status(self.status_observation[1], self.status_summary, 0)
            version = omv_repair_log_version(Path(SNAPRAID))
            config_target, raw = read_snapraid_config(Path(self.config['config']))
            require(config_target == self.config_target, 'Repair configuration target changed')
            record.update(stage='assessing', positions=sorted(positions), reason='Assessing targeted repair')
            self.save_integrity(records)
            directory = ARRAY_DIRECTORY / ('repair-' + record['id'])
            directory.mkdir(mode=0o700)
            sync_dir(directory.parent)
            self.repair_log_directory = directory
            detection = None
            prior_read = getattr(self, 'repair_read_error', False)
            if getattr(self, 'repair_detection', None) is not None:
                lines = self.repair_log_lines(self.repair_detection)
                detection = repair_evidence(lines, 'scrub', 1, positions, version,
                                            detection=True, isolated_read=prior_read)
                with (directory / 'detection.detail.log').open('xb') as log:
                    log.write(('\n'.join(lines) + '\n').encode())
                    log.flush()
                    os.fsync(log.fileno())
            def gate():
                self.preflight()
                require(read_snapraid_config(Path(self.config['config'])) == (config_target, raw)
                        and omv_repair_log_version(Path(SNAPRAID)) == version, 'Repair configuration or binary changed')
                self.verify_repair_writers()
                os.sync()
                for path in self.config['mounts']:
                    space = os.statvfs(path)
                    require(space.f_bavail * space.f_frsize >= 1024**3, 'Insufficient registered array free space')
                require(self.diff()['state'] == 'equal', 'Repair requires an unchanged array diff')
                return self.repair_hardware(record['session'])

            def marked_again():
                try:
                    self.status()
                except BadPositions:
                    require(repairable_status(self.status_observation[1], self.status_summary, 0) == positions,
                            'Marked positions changed during repair')
                else:
                    raise GuardedError('Marked positions disappeared before independent repair verification')

            def recent_incident(identity):
                for previous in records[:-1]:
                    if (time.time() - previous['at'] < REPAIR_WINDOW
                            and (identity == previous.get('identity') or positions.intersection(previous['positions'])
                                 or not previous['positions'] or not previous.get('identity'))):
                        raise GuardedError('Recent or unattributed integrity incident requires operator review')

            def verify_clean(identities):
                require(gate() == identities, 'Repair hardware changed during verification')
                try:
                    status = self.status()
                except BadPositions:
                    count = reported_bad_positions(self.status_observation[1].splitlines())
                    if count is not None:
                        record['bad_positions_after_scrub'] = count
                    raise GuardedError('SnapRAID still reports bad positions after the targeted scrub') from None
                require(status == 'ok'
                        and self.status_summary.get('has_bad') == '0:0:0'
                        and self.status_summary.get('has_unsynced') == '0'
                        and self.status_summary.get('has_rehash') == '0',
                        'Repair verification did not establish clean, synchronized parity')

            identities = gate()
            if detection:
                role = next(iter(detection))[1]
                if role in identities:
                    record['role'] = role
            self.copy_recovery_metadata(directory, raw)
            marked_again()
            if prior_read:
                role = next(iter(detection))[1]
                require(role in identities, 'The read error cannot be attributed to a registered disk')
                recent_incident(identities[role])
                record.update(stage='rereading', role=role, identity=identities[role], prior_read=True,
                              reason='One diagnostic reread reserved')
                self.save_integrity(records)
                self.verify_repair_writers()
                require(read_snapraid_config(Path(self.config['config'])) == (config_target, raw)
                        and omv_repair_log_version(Path(SNAPRAID)) == version,
                        'Repair configuration or binary changed before the diagnostic reread')
                code, _, _ = self.call('repair-reread', '-p', 'bad', 'scrub')
                lines = self.repair_log_lines(self.last_detail)
                if code == 0:
                    repair_evidence(lines, 'scrub', code, positions, version)
                    verify_clean(identities)
                    record.update(reread_cleared=True, remaining=0)
                    raise GuardedError('Diagnostic reread cleared the transient read error; no automatic fix ran')
                checksum = repair_evidence(lines, 'scrub', code, positions, version, detection=True)
                require(checksum == detection, 'Diagnostic reread changed the damage attribution')
                require(gate() == identities, 'Hardware identity changed during diagnostic reread')
                marked_again()
            assessed = self.repair_command('check', ('-e', 'check'), positions, version)
            require(detection is None or detection == assessed, 'Scrub and targeted check disagree on damage')
            role = next(iter(assessed))[1]
            require(role in identities, 'Repair damage cannot be attributed to a registered disk')
            identity = identities[role]
            recent_incident(identity)
            require(gate() == identities, 'Repair hardware identity or baseline changed')
            marked_again()
            record.update(stage='reserved', identity=identity, role=role,
                          reason='Fix attempt reserved; interrupted writes require operator review')
            self.save_integrity(records)
            # A crash may leave only the reservation. On a handled failure,
            # persist whether execution had reached the fix command.
            record['fix_attempted'] = False
            self.verify_repair_writers()
            require(read_snapraid_config(Path(self.config['config'])) == (config_target, raw)
                    and omv_repair_log_version(Path(SNAPRAID)) == version,
                    'Repair configuration or binary changed before the reserved write')
            record['fix_attempted'] = True
            repaired = self.repair_command('fix', ('-e', 'fix'), positions, version)
            require(repaired == assessed, 'Repair writes disagree with prior assessment')
            record.update(stage='verifying', fix_recovered=len(repaired),
                          reason='Targeted fix requires independent verification')
            self.save_integrity(records)
            require(gate() == identities, 'Repair hardware changed before verification')
            marked_again()
            self.verify_repair_writers()
            require(read_snapraid_config(Path(self.config['config'])) == (config_target, raw)
                    and omv_repair_log_version(Path(SNAPRAID)) == version,
                    'Repair configuration or binary changed before verification')
            self.repair_command('verify', ('-p', 'bad', 'scrub'), positions, version)
            verify_clean(identities)
            record.update(stage='verified', reason='Targeted repair independently verified',
                          repaired=len(repaired), remaining=0,
                          files=len({token for _, _, token in repaired if token}), verified_at=time.time())
            self.save_integrity(records)
            return 'ok'
        except Exception as error:
            record.update(reason=failure_reason(error), repair_failed=True)
            self.save_integrity(records)  # Keep the exact last stage and reserved attempt.
            raise
        finally:
            self.repair_log_directory = None

    def check_sync(self) -> dict:
        """Run one locked pre-sync status/diff gate, retaining evidence for this job."""
        self.writer_lock()
        self.status_for_write()
        report = self.diff()
        self.thresholds()
        return report

    def sync(self) -> None:
        """Sync directly after this transaction's gate, then verify post-sync parity."""
        self.writer_lock()
        self.require_no_integrity_hold()
        if self.gate is None:
            self.check_sync()
        self.thresholds()
        self.preflight()
        if self.status_state == 'ok' and self.gate['state'] == 'equal':
            self.post_sync_verified = True
            return
        guarded_repair = getattr(self, 'verify_repair_writers', None) is not None
        if guarded_repair:
            self.sync_intent(True)
        code, _text, summary = self.call('sync', 'sync')
        require(code == 0 and summary.get('exit') == 'ok', 'Sync did not report success')
        for key in ('error_file', 'error_soft', 'error_io', 'error_data'):
            if key in summary:
                require(summary[key].isdigit() and int(summary[key]) == 0, 'Sync reported ' + key)
        self.preflight()
        # Even when errors are recorded, a failed or interrupted sync does not
        # provide affirmative proof of a committed recovery point.
        require(self.status() == 'ok', 'Post-sync parity is not fully synchronized')
        if guarded_repair:
            self.sync_intent(False)
        self.post_sync_verified = True

    def scrub(self, *, allow_skip: bool = False, new_only: bool = False) -> dict | None:
        """Return a validated change report only when the coordinator permits deferral."""
        self.scrub_failure = None
        self.scrub_mb = None
        self.scrub_before = None
        self.writer_lock()
        self.require_no_integrity_hold()
        # Only the same continuously locked in-process sync may supply status.
        # A standalone scrub/restart always collects its own fresh observation.
        require(self.post_sync_verified or self.status_for_write() == 'ok', 'Cannot scrub unsynchronized parity')
        self.post_sync_verified = False
        report = self.diff()
        if allow_skip and report['state'] == 'diff':
            # Nothing has launched. Recheck the same limits and production
            # identities under both locks before handing off to USB or restore.
            require(not self.diff_warning, 'Pre-scrub diff reported an unexpected warning')
            require(self.status_summary.get('has_bad', '0:0:0') == '0:0:0'
                    and self.status_summary.get('has_unsynced', '0') == '0',
                    'Post-sync status does not confirm healthy parity')
            self.thresholds()
            self.preflight()
            self.require_no_integrity_hold()
            self.audit.write('SKIP scrub: post-sync changes within limits ' + str(report['counts']))
            return report
        require(report['state'] == 'equal', 'Cannot scrub: file changes or unsynchronized parity')
        self.preflight()
        # Capture the actual attempt's baseline, including after a restart or retry.
        self.scrub_before = (self.status_text, self.status_summary)
        # SnapRAID accepts an age cutoff only with a numeric plan.
        plan = ('-p', 'new') if new_only else (
            '-p', str(self.config['scrub_percent']), '-o', str(self.config['scrub_older_than_days']))
        code, _text, summary = self.call('scrub', *plan, 'scrub')
        counts = scrub_error_counts(summary)
        if code != 0 or summary.get('exit') != 'ok' or any(counts.values()):
            self.scrub_failure = {'errors': counts}
            # Only a complete checksum-only scrub can be reconciled automatically.
            checksum_only = (code == 1 and summary.get('exit') == 'error'
                             and summary.get('error_file') == '0' and summary.get('error_io') == '0'
                             and re.fullmatch(r'[1-9][0-9]{0,11}', summary.get('error_data', '')))
            isolated_read = (code == 1 and summary == {'exit': 'error', 'error_file': '0',
                                                        'error_io': '1', 'error_data': '0'})
            self.repair_detection = self.last_detail if checksum_only or isolated_read else None
            self.repair_read_error = isolated_read
            try:
                self.status_for_write(allow_repair=bool(checksum_only or isolated_read), must_repair=True)
            finally:
                self.repair_detection = None
                self.repair_read_error = False
            return  # Repair already required fresh clean status, hardware and diff.
        self.preflight()
        require(self.status_for_write() == 'ok', 'Post-scrub parity is not fully synchronized')


def main(argv=None) -> int:
    """Entry point used by all three packaged executable wrappers."""
    arguments = sys.argv[1:] if argv is None else argv
    if len(arguments) != 1 or arguments[0] not in ('preflight', 'diff', 'check-sync', 'sync', 'scrub'):
        print('Usage: snapraid-guarded preflight|diff|check-sync|sync|scrub', file=sys.stderr)
        return 64
    workflow = None
    try:
        workflow = Workflow()
        with workflow:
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
        print('Guarded maintenance stopped: ' + failure_reason(error), file=sys.stderr)
        if workflow and workflow.audit and workflow.audit.path:
            print('Coordinator log: ' + str(workflow.audit.path), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
