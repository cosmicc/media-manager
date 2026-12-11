"""Install the repository-owned guarded workflow and migrate known legacy policy.

Legacy shell is parsed as data, never sourced. Only the recognized supplied
workflow is migrated automatically; modified code is archived only after review.
Disk identities live in a private host registration, never repository defaults.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from scripts.guarded_adapter import adapt_guarded
from scripts.maintenance_install import InstallError
from snapraid_guarded import (ARRAY_DIRECTORY, DEFAULT_LIMITS, SETTINGS, Workflow,
                              GuardedError, layout, mount_record, read_snapraid_config, validate_settings)

ROOT = Path(__file__).resolve().parents[1]
NAMES = ('snapraid-guarded', 'snapraid-guarded-sync', 'snapraid-guarded-scrub')
LEGACY_TEMPLATE = ROOT / 'scripts/templates/legacy-snapraid-guarded.sh'


def scalar(text: str, name: str, *, numeric=False):
    """Extract one literal shell assignment; never evaluate expansions/commands."""
    pattern = r'^' + re.escape(name) + r'=(?:"([^"\n]*)"|([^\s"\n]+))$'
    values = re.findall(pattern, text, re.MULTILINE)
    if len(values) != 1:
        raise InstallError('Legacy guarded setting is missing/ambiguous: ' + name)
    value = next((part for part in values[0] if part), '')
    if numeric:
        if not re.fullmatch(r'(0|[1-9][0-9]{0,11})', value):
            raise InstallError('Legacy guarded numeric setting is invalid: ' + name)
        return int(value)
    return value


def normalized_legacy(text: str) -> str:
    """Compare all executable code while ignoring comments and registered values."""
    # Verify exact generated adapters/limits before normalization.
    text = adapt_guarded(text)
    for name in ('CONF', 'MAX_ADDED', 'MAX_REMOVED', 'MAX_UPDATED', 'MAX_MOVED',
                 'MAX_COPIED', 'MAX_RESTORED', 'SCRUB_PERCENT', 'SCRUB_OLDER_THAN_DAYS', 'PARITY_UUID'):
        scalar(text, name, numeric=name.startswith(('MAX_', 'SCRUB_')))
        text = re.sub(r'^' + name + r'=.*$', name + '=REGISTERED', text, flags=re.MULTILINE)
    matches = re.findall(r'^declare -A DATA_UUID=\(\n(.*?)^\)', text, re.MULTILINE | re.DOTALL)
    if len(matches) != 1:
        raise InstallError('Legacy guarded data registration is ambiguous')
    text = re.sub(r'^declare -A DATA_UUID=\(\n.*?^\)', 'DATA_UUID=REGISTERED',
                  text, flags=re.MULTILINE | re.DOTALL)
    text = text.replace('preflight|diff|check-sync|sync|scrub', 'preflight|diff|sync|scrub')
    return '\n'.join(line.strip() for line in text.splitlines()
                     if line.strip() and not line.lstrip().startswith('#'))


def legacy_registration(text: str, array: dict) -> dict:
    """Preserve known legacy UUID identities and all operational policy values."""
    if normalized_legacy(text) != normalized_legacy(LEGACY_TEMPLATE.read_text()):
        raise InstallError('Guarded workflow is modified/unrecognized; preserved for review')
    block = re.search(r'^declare -A DATA_UUID=\(\n(.*?)^\)', text, re.MULTILINE | re.DOTALL)[1]
    entries = re.findall(r'\[([A-Za-z0-9_.-]+)\]=([A-Za-z0-9-]+)', block)
    residue = re.sub(r'\[([A-Za-z0-9_.-]+)\]=([A-Za-z0-9-]+)', '', block)
    if residue.strip() or len(entries) != 5 or {name for name, _uuid in entries} != {'sda','sdb','sdc','sdd','sde'}:
        raise InstallError('Legacy guarded disk identities are unsupported')
    base, parity = scalar(text, 'BASE'), scalar(text, 'PARITY_UUID')
    expected = {name: base + uuid for name, uuid in entries}
    if ({row['name']: row['path'] for row in array['data']} != expected
            or array['parity'] != [{'name': 'parity:0', 'path': base + parity + '/snapraid.parity'}]
            or set(array['content']) != {path + '/snapraid.content' for path in [*expected.values(), base + parity]}):
        raise InstallError('Legacy guarded layout differs from current SnapRAID configuration')
    # Preserve the original policy so interrupted migrations can compare registrations.
    limits = {key: scalar(text, 'MAX_' + key.upper(), numeric=True)
              for key in ('added', 'removed', 'updated', 'moved', 'copied', 'restored')}
    limits['relocated'] = limits['copied']
    return {'limits': limits, 'scrub_percent': scalar(text, 'SCRUB_PERCENT', numeric=True),
            'scrub_older_than_days': scalar(text, 'SCRUB_OLDER_THAN_DAYS', numeric=True),
            'uuids': {**{base + uuid: uuid for _name, uuid in entries}, base + parity: parity}}


def _install_guarded_workflow(installer, connection: dict) -> None:
    """Register/validate first, archive originals, then install all three wrappers."""
    from maintenance import atomic_json
    registry = installer.paths.path(str(SETTINGS))
    installed = {}
    for name in NAMES:
        path = installer.paths.path('/usr/local/sbin/' + name)
        if installer.existing(path):
            installer.info(path)
            installed[name] = path.read_bytes()
    legacy = installed.get('snapraid-guarded', b'')
    managed = b'# media-manager bundled SnapRAID wrapper v1' in legacy
    if managed:
        for name, content in installed.items():
            if content != (ROOT / 'scripts' / name).read_bytes():
                raise InstallError('Modified packaged guarded wrapper; preserved for review')
    else:
        for name, mode in (('snapraid-guarded-sync', 'sync'), ('snapraid-guarded-scrub', 'scrub')):
            if name in installed and installed[name] != (ROOT / 'scripts' / name).read_bytes() and installed[name].decode().strip() not in (
                    '#!/bin/bash\nexec /usr/local/sbin/snapraid-guarded ' + mode,
                    '#!/usr/bin/env bash\nexec /usr/local/sbin/snapraid-guarded ' + mode):
                raise InstallError('Custom guarded wrapper; preserved for review: ' + name)
    saved = None
    if installer.existing(registry):
        installer.info(registry, private=True)
        saved = validate_settings(json.loads(registry.read_text()))
    if saved is None and managed:
        raise InstallError('Packaged wrapper is missing its private array registration')
    old = None
    selected = scalar(legacy.decode(), 'CONF') if legacy and not managed else (connection.get('snapraid_config') or '/etc/snapraid.conf')
    if saved:
        selected = saved['config']
    if connection.get('snapraid_config') and os.path.realpath(connection['snapraid_config']) != os.path.realpath(selected):
        raise InstallError('Configured SnapRAID array differs from registered guarded array')
    source = installer.paths.path(selected)
    _target, raw = read_snapraid_config(source, root=installer.paths.root)
    array = layout(raw.decode())
    if legacy and not managed:
        old = legacy_registration(legacy.decode(), array)
    if saved is None:
        mounts = {}
        for path in [*(row['path'] for row in array['data']),
                     *(str(Path(row['path']).parent) for row in array['parity'])]:
            mounts[path] = mount_record(path)
        if old and any(mounts[path]['uuid'] != uuid or mounts[path]['fstype'] != 'xfs'
                       or mounts[path]['target'] != path for path, uuid in old['uuids'].items()):
            raise InstallError('Legacy UUID-mounted XFS identity differs; registration refused')
        saved = dict(schema=1, config=selected, layout=array, mounts=mounts,
                     limits=old['limits'] if old else dict(DEFAULT_LIMITS),
                     max_changed_percent=connection.get('diff_max_changed_percent', 5),
                     scrub_percent=old['scrub_percent'] if old else 8,
                     scrub_older_than_days=old['scrub_older_than_days'] if old else 10,
                     required_excludes=['/recordings/', '/downloads/'])
        validate_settings(saved)
    elif old:
        # An interrupted install cannot reinterpret a different legacy policy.
        if (saved['layout'] != array or saved['limits'] != old['limits']
                or saved['scrub_percent'] != old['scrub_percent']
                or saved['scrub_older_than_days'] != old['scrub_older_than_days']):
            raise InstallError('Saved guarded registration differs from legacy policy')
    workflow = Workflow(saved)
    try:
        workflow.preflight()  # Only metadata/mount checks; never status/diff/sync.
    except (GuardedError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        raise InstallError('Guarded registration preflight failed; no scripts replaced: ' + str(error)) from error
    finally:
        workflow.stack.close()
    archive = installer.paths.path(str(ARRAY_DIRECTORY))
    installer.directory(archive, private=True)
    for name, content in installed.items():
        if content != (ROOT / 'scripts' / name).read_bytes():
            digest = hashlib.sha256(content).hexdigest()
            installer.file(archive / (name + '-' + digest + '.original'), content, 0o600, private=True)
    if not installer.existing(registry):
        atomic_json(registry, saved, 0o600)
    installer.helper()  # Engine and sidecars precede all wrapper entry points.
    # Replace wrappers first; both old and new shared commands implement sync/scrub.
    for name in ('snapraid-guarded-sync', 'snapraid-guarded-scrub', 'snapraid-guarded'):
        path = installer.paths.path('/usr/local/sbin/' + name)
        content = (ROOT / 'scripts' / name).read_bytes()
        if installed.get(name) == content:
            continue
        installer.directory(path.parent)
        fd, temporary = tempfile.mkstemp(prefix='.mm-guarded-', dir=path.parent)
        try:
            os.fchmod(fd, 0o755)
            with os.fdopen(fd, 'wb') as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            installer.run(['sh', '-n', temporary])
            if installer.existing(path):
                installer.info(path)
                if path.read_bytes() != installed.get(name):
                    raise InstallError('Guarded wrapper changed during installation; preserved for review')
                os.replace(temporary, path)
            else:
                os.link(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)
    installer.output('Installed registered bundled SnapRAID workflow; no SnapRAID job was started.')


def install_guarded_workflow(installer, connection: dict) -> None:
    """Expose a clean installer error instead of raw parser/validation tracebacks."""
    try:
        _install_guarded_workflow(installer, connection)
    except (GuardedError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        raise InstallError('Guarded workflow setup refused: ' + str(error)) from error
