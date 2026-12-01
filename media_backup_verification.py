"""Private, immutable backup inventories for delayed monthly USB verification.

Only registered backup files are read. SQLite inventories stay on the OMV host,
never supply deletion targets, and are bound to a successful scheduled backup's
session, date and USB UUID. Verification does not compare to the later library.
"""
from contextlib import closing
from datetime import date, timedelta
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
import time

import media_backup as engine
from media_backup_common import require

APPLICATION_ID = 0x4D4D5652
MAX_FILES = 2_000_000


def verification_candidate(config: dict, backup_date: date, history: dict, plans: dict, session: str) -> dict | None:
    """Freeze a first-success candidate without consuming a monthly slot on failure."""
    policy = config.get('monthly_verification', {})
    slot = backup_date.strftime('%Y-%m')
    if (not config.get('enabled') or not policy.get('enabled') or policy.get('weekday', 'after_backup') != 'monday'
            or slot in history or slot in plans):
        return None
    following_monday = backup_date + timedelta(days=(0 - backup_date.weekday()) % 7 or 7)
    return dict(slot=slot, status='pending', full_checksums=policy['full_checksums'],
                source_backup_slot=backup_date.isoformat(), due_date=following_monday.isoformat(),
                manifest_id=session)


def validate_plan(plan: dict) -> None:
    """Accept only fixed-format private identifiers and original scheduled dates."""
    require(isinstance(plan, dict) and re.fullmatch(r'\d{4}-(?:0[1-9]|1[0-2])', plan.get('slot', '')),
            'Invalid monthly verification slot')
    require(re.fullmatch(r'[0-9a-f]{32}', plan.get('manifest_id', '')), 'Invalid backup inventory identity')
    require(plan.get('status') in ('pending', 'running', 'complete', 'failed', 'missed'), 'Invalid verification phase')
    source = date.fromisoformat(plan['source_backup_slot'])
    due = date.fromisoformat(plan['due_date'])
    require(source.strftime('%Y-%m') == plan['slot'] and due.weekday() == 0
            and 1 <= (due-source).days <= 7 and type(plan['full_checksums']) is bool,
            'Invalid monthly verification dates/policy')


def manifest_path(state: Path, plan: dict) -> Path:
    """Derive one fixed private path; no persisted arbitrary filename is accepted."""
    validate_plan(plan)
    return state / 'verification-manifests' / (plan['manifest_id'] + '.sqlite3')


def capture_manifest(mirror, plan: dict, state: Path) -> dict:
    """Save the actual completed USB inventory, optionally hashing its current data."""
    target = manifest_path(state, plan)
    target.parent.mkdir(mode=0o700, exist_ok=True)
    info = target.parent.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077,
            'Unsafe backup inventory directory')
    descriptor, temporary = tempfile.mkstemp(prefix='.inventory-', dir=target.parent)
    os.close(descriptor)
    count = 0
    total = 0
    captured = time.time()
    try:
        with closing(sqlite3.connect(temporary)) as database:
            database.execute(f'PRAGMA application_id={APPLICATION_ID}')
            database.execute('PRAGMA user_version=1')
            database.execute('CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
            database.execute('CREATE TABLE files (category TEXT NOT NULL, name TEXT NOT NULL, size INTEGER NOT NULL, mtime INTEGER NOT NULL, digest BLOB, PRIMARY KEY(category,name))')
            metadata = dict(manifest_id=plan['manifest_id'], source_backup_slot=plan['source_backup_slot'],
                            slot=plan['slot'], backup_uuid=mirror.c['backup_uuid'], full_checksums=plan['full_checksums'])
            database.executemany('INSERT INTO metadata VALUES (?,?)',
                                 [(key, json.dumps(value)) for key, value in metadata.items()])
            for category in engine.CATEGORIES:
                inventory, _directories = engine.inventory(mirror.root / category, mirror.dev, mirror.health_gate)
                require(inventory == mirror.dst[category], 'Backup changed after sync; inventory capture refused')
                for name, entry in inventory.items():
                    mirror.health_gate()
                    path = mirror.target(category, name)
                    require(engine.same_entry(path, entry), 'Backup changed during inventory capture')
                    digest = None
                    if plan['full_checksums']:
                        source = mirror.src[category].get(name)
                        reference = mirror.paths[category] / name if source and source.matches(entry) else path
                        expected = source if reference != path else entry
                        require(engine.same_entry(reference, expected), 'Checksum reference changed after backup')
                        digest = engine.digest(reference, mirror.health_gate)
                        require(engine.same_entry(reference, expected), 'Checksum reference changed while hashing')
                    require(engine.same_entry(path, entry), 'Backup changed while capturing checksums')
                    require(not name.is_absolute() and '..' not in name.parts and len(str(name)) <= 4096,
                            'Invalid backup inventory filename')
                    database.execute('INSERT INTO files VALUES (?,?,?,?,?)',
                                     (category, str(name), entry.size, entry.mtime, digest))
                    count += 1
                    total += entry.size
                    require(count <= MAX_FILES, 'Backup inventory exceeds supported file bound')
                mirror.guard()
            require(count > 0, 'Empty backup cannot supply a verification inventory')
            database.commit()
        mirror.guard()
        require(Path(temporary).stat().st_size <= 1024**3, 'Backup inventory exceeds size bound')
        with open(temporary, 'rb') as stream:
            os.fsync(stream.fileno())
        # Never overwrite a previous accepted snapshot, even on interrupted runs.
        os.link(temporary, target, follow_symlinks=False)
        directory = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        return dict(manifest_id=plan['manifest_id'], files=count, bytes=total, captured_at=captured)
    finally:
        Path(temporary).unlink(missing_ok=True)


def verify_manifest(mirror, plan: dict, state: Path) -> None:
    """Verify only USB contents against the original successful backup inventory."""
    path = manifest_path(state, plan)
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077,
            'Unsafe saved backup inventory')
    require(info.st_size <= 1024**3, 'Saved backup inventory exceeds size bound')
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as database:
        database.execute('PRAGMA query_only=ON')
        require(database.execute('PRAGMA application_id').fetchone()[0] == APPLICATION_ID
                and database.execute('PRAGMA user_version').fetchone()[0] == 1,
                'Unknown backup inventory schema')
        metadata = {key: json.loads(value) for key, value in database.execute('SELECT key,value FROM metadata')}
        expected = dict(manifest_id=plan['manifest_id'], source_backup_slot=plan['source_backup_slot'],
                        slot=plan['slot'], backup_uuid=mirror.c['backup_uuid'], full_checksums=plan['full_checksums'])
        require(metadata == expected, 'Saved inventory does not match the scheduled backup or USB')
        require(0 < database.execute('SELECT count(*) FROM files').fetchone()[0] <= MAX_FILES
                and database.execute("SELECT count(*) FROM files WHERE category NOT IN ('movies','tv_shows')").fetchone()[0] == 0,
                'Saved inventory file count exceeds bound')
        bad = 0
        for category in engine.CATEGORIES:
            actual, _directories = engine.inventory(mirror.root / category, mirror.dev, mirror.health_gate)
            expected_names = set()
            for name, size, mtime, digest in database.execute('SELECT name,size,mtime,digest FROM files WHERE category=?', (category,)):
                relative = Path(name)
                require(not relative.is_absolute() and '..' not in relative.parts and str(relative) == name,
                        'Invalid saved inventory path')
                require(type(size) is int and size >= 0 and type(mtime) is int,
                        'Invalid saved inventory metadata')
                mirror.health_gate()
                expected_names.add(relative)
                entry = actual.get(relative)
                if entry is None or entry.size != size or entry.mtime != mtime:
                    mirror.stats['different_' + category] += 1
                    bad += 1
                    continue
                target = mirror.target(category, relative)
                require(engine.same_entry(target, entry), 'USB file changed during verification')
                if plan['full_checksums']:
                    require(isinstance(digest, bytes) and len(digest) == 32, 'Missing saved checksum')
                    if engine.digest(target, mirror.health_gate) != digest:
                        mirror.stats['checksum_mismatch'] += 1
                        bad += 1
                    require(engine.same_entry(target, entry), 'USB file changed while hashing')
                mirror.stats['compared_' + category] += 1
            extras = set(actual) - expected_names
            mirror.stats['stale_' + category] += len(extras)
            bad += len(extras)
            mirror.guard()
        require(bad == 0, f'{bad} differences from the successful backup inventory')
