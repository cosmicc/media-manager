"""Disposable SnapRAID process, registration and in-process coordinator checks."""
from contextlib import ExitStack
from datetime import datetime
import json
import os
import re
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import maintenance
import snapraid_guarded as guarded
from scripts.guarded_install import (LEGACY_TEMPLATE, install_guarded_workflow,
                                     legacy_registration, normalized_legacy)
from scripts.guarded_adapter import adapt_guarded
from scripts.host_setup import UpgradeInstaller
from scripts.maintenance_install import InstallError, Paths
from torrent_guard_array import CommandResult, evaluate_pre_sync
import test_maintenance_install as host


class RepairEvidenceTests(unittest.TestCase):
    """Structured evidence captured from the OMV Extras 12.3-1 binary."""

    def test_status_requires_agreement_on_positions_and_committed_parity(self):
        text = ('No sync is in progress.\nDANGER! In the array there are 1 errors!\n'
                'They are from block 0 to 0, specifically at blocks: 0')
        summary = {'has_unsynced': '0', 'has_rehash': '0', 'has_bad': '1:0:0'}
        self.assertEqual(guarded.repairable_status(text, summary, 0), frozenset({0}))
        for changed in ({'has_unsynced': '1'}, {'has_rehash': '1'}, {'has_bad': '1:1:1'}, {'exit': 'bad'}):
            with self.subTest(changed=changed), self.assertRaises(guarded.GuardedError):
                guarded.repairable_status(text, {**summary, **changed}, 0)
        with self.assertRaises(guarded.GuardedError):
            guarded.repairable_status(text.replace('No sync is in progress.', ''), summary, 0)

    def test_read_only_check_and_fix_agree_with_attributed_scope(self):
        positions = frozenset({0})
        for role, token, error, fixed in (
            ('d1', r'fixture\dgenerated.bin',
             r'error:0:d1:fixture\dgenerated.bin: Data error at position 0, diff bits 68/128',
             r'fixed:0:d1:fixture\dgenerated.bin: Fixed data error at position 0'),
            ('parity', '', 'parity_error:0:parity: Data error, diff bits 1/2097152',
             'parity_fixed:0:parity: Fixed data error'),
        ):
            check = ['version:none', 'command:check', error, 'summary:error:1',
                     'summary:error_unrecoverable:0', 'summary:exit:recoverable',
                     'msg:fatal: WARNING! There are errors!']
            fix = ['version:none', 'command:fix', error, fixed, 'summary:error:1',
                   'summary:error_recovered:1', 'summary:error_unrecoverable:0', 'summary:exit:recovered']
            if token:
                check.append(f'status:recoverable:{role}:{token}')
                fix.append(f'status:recovered:{role}:{token}')
            for lines, operation, code in ((check, 'check', 1), (fix, 'fix', 0)):
                with self.subTest(role=role, operation=operation):
                    self.assertEqual(guarded.repair_evidence(lines, operation, code, positions, 'none'),
                                     frozenset({(0, role, token)}))
                    with self.assertRaises(guarded.GuardedError):
                        guarded.repair_evidence(lines + ['summary:error:0'], operation, code, positions, 'none')
                    with self.assertRaises(guarded.GuardedError):
                        guarded.repair_evidence(lines[:-2], operation, code, positions, 'none')

    def test_verification_refuses_incomplete_or_recurring_errors(self):
        clean = ['version:none', 'command:scrub', 'summary:error_file:0', 'summary:error_io:0',
                 'summary:error_data:0', 'summary:exit:ok']
        positions = frozenset({0})
        self.assertEqual(guarded.repair_evidence(clean, 'scrub', 0, positions, 'none'), frozenset())
        for lines in (clean[:-1], clean + ['parity_error:0:parity: Read EIO error'],
                      clean + ['status:unrecoverable:d1:file']):
            with self.assertRaises(guarded.GuardedError):
                guarded.repair_evidence(lines, 'scrub', 0, positions, 'none')

    def test_only_one_attributed_read_error_can_authorize_a_diagnostic_reread(self):
        event = 'error:7:d1:file: Read EIO error at position 0. Input/output error'
        report = ['version:none', 'command:scrub', event,
                  "msg:error: Input/Output error in file '/fixture/file' at position '0'",
                  'summary:error_file:0', 'summary:error_io:1', 'summary:error_data:0', 'summary:exit:error']
        self.assertEqual(guarded.repair_evidence(report, 'scrub', 1, frozenset({7}), 'none',
                                                detection=True, isolated_read=True), {(7, 'd1', 'file')})
        for changes in ([line.replace('Read EIO', 'Write EIO') for line in report], report + [event]):
            with self.assertRaises(guarded.GuardedError):
                guarded.repair_evidence(changes, 'scrub', 1, frozenset({7}), 'none',
                                        detection=True, isolated_read=True)


FAKE_SNAPRAID = '''#!/usr/bin/env python3
import json,os,sys
from pathlib import Path
args=sys.argv[1:]; operation=args[-1]
root=Path(os.environ['FIXTURE_SNAPRAID_ROOT'])
log=root/'calls.jsonl'
previous=[json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
locks=[]
for fd in range(3,64):
 try:
  target=os.readlink('/proc/self/fd/'+str(fd))
  if target.endswith('.lock'): locks.append(target)
 except OSError: pass
with log.open('a') as stream: stream.write(json.dumps({'operation':operation,'args':args,'locks':locks})+'\\n')
detail=Path(args[args.index('-l')+1]); summary={'exit':'ok'}; code=0
repair_case=os.environ.get('FIXTURE_REPAIR_CASE')
count=int(os.environ.get('FIXTURE_REPAIR_COUNT','5'))
initial_scrub=any(row['operation']=='scrub' for row in previous)
bad_scrub=any(row['operation']=='scrub' and 'bad' in row['args'] for row in previous)
events=[]
if operation=='status':
 if os.environ.get('FIXTURE_BAD_STATUS'):
  print('DANGER! In the array there are 2 errors!')
  print('They are from block 0 to 2, specifically at blocks: 0 2')
 elif (repair_case and repair_case!='unmarked-io' and initial_scrub
       and (not bad_scrub or repair_case in ('verify-fails','positions-remain'))):
  marked=1 if bad_scrub else count
  print('No sync is in progress.')
  print(f'DANGER! In the array there are {marked} errors!')
  print('They are at blocks:', ' '.join(map(str,range(marked))))
  summary={'has_unsynced':'0','has_rehash':'0','has_bad':f'{marked}:0:{marked-1}'}
 else:
  print('No sync is in progress.')
  percent='5' if initial_scrub else '40'
  if os.environ.get('FIXTURE_PROGRESS'):
   percent='14' if os.environ['FIXTURE_PROGRESS']=='weekly' else ('0' if initial_scrub else '40')
   summary['parity_block_count']='1000000'
   summary['has_unscrubbed']=('136800' if initial_scrub else '138000') if percent=='14' else str(int(percent)*10000)
   if os.environ['FIXTURE_PROGRESS']=='duplicate': events.append('summary:has_unscrubbed:999')
  print('The '+percent+'% of the array is not scrubbed.')
  print('No error detected.')
  if repair_case: summary={'has_bad':'0:0:0','has_unsynced':'0','has_rehash':'0'}
elif operation=='diff':
 changed=not any(row['operation']=='sync' for row in previous) or bool(os.environ.get('FIXTURE_CHANGE_AFTER_SYNC'))
 summary.update({key:'0' for key in ('added','removed','updated','moved','copied','restored','relocated')})
 summary['equal']='10000'; summary['added']=os.environ.get('FIXTURE_ADDED','1') if changed else '0'
 if changed:
  summary.update(json.loads(os.environ.get('FIXTURE_DIFF_COUNTS','{}')))
 if os.environ.get('FIXTURE_HIGH_REMOVED'): summary['removed']='1000'
 if os.environ.get('FIXTURE_MISSING_COUNT'): del summary['updated']
 summary['exit']='diff' if changed else 'equal'; code=2 if changed else 0
 if any(row['operation']=='sync' for row in previous):
  summary.update(json.loads(os.environ.get('FIXTURE_POST_SYNC_COUNTS','{}')))
  if os.environ.get('FIXTURE_DUPLICATE_DIFF'): events.append('summary:removed:999')
  if os.environ.get('FIXTURE_DIFF_MESSAGE'): events.append(os.environ['FIXTURE_DIFF_MESSAGE'])
elif operation=='sync' and os.environ.get('FIXTURE_FAIL_SYNC'):
 summary['exit']='failed';code=1
elif repair_case and operation in ('scrub','check','fix'):
 events=['version:none',f'command:{operation}']
 if operation=='scrub':
  errors=(1 if repair_case=='verify-fails' else 0) if 'bad' in args else count
  io_errors=errors if repair_case in ('unmarked-io','transient-io') else 0
  code=int(errors>0)
  summary={'exit':'error' if errors else 'ok','error_file':'0','error_io':io_errors,'error_data':errors-io_errors}
  for index in range(errors-io_errors):
   role='data2' if repair_case=='multiple-disks' and index else 'data1'
   events.append(f'error:{index}:{role}:private-fixture.bin: Data error at position {index}, diff bits 1/8')
  if repair_case=='transient-io' and io_errors:
   events.extend(['error:0:data1:private-fixture.bin: Read EIO error at position 0. Input/output error',
                  "msg:error: Input/Output error in file '/fixture/file' at position '0'"])
 else:
  for index in range(count):
   events.append(f'error:{index}:data1:private-fixture.bin: Data error at position {index}, diff bits 1/8')
   if operation=='fix' and repair_case!='fix-fails':
    events.append(f'fixed:{index}:data1:private-fixture.bin: Fixed data error at position {index}')
  if operation=='check':
   events.extend(['status:recoverable:data1:private-fixture.bin','msg:fatal: WARNING! There are errors!'])
   summary={'error':count,'error_unrecoverable':int(repair_case=='unrecoverable'),'exit':'recoverable'}
   code=1
  else:
   events.append('status:recovered:data1:private-fixture.bin')
   failed=repair_case=='fix-fails'
   summary={'error':count,'error_recovered':0 if failed else count,'error_unrecoverable':0,
            'exit':'error' if failed else 'recovered'}
   code=int(failed)
if operation=='scrub' and os.environ.get('FIXTURE_PROGRESS'):
 print('private-fixture.bin\\r99% done\\r100% completed, 2558960 MB accessed in 3:21    ')
detail.write_text(''.join(line+'\\n' for line in events) +
                  ''.join('summary:'+key+':'+str(value)+'\\n' for key,value in summary.items()))
raise SystemExit(code)
'''


def root_info(info):
    """Adapt only ownership; real fixture inode/mode/size and I/O stay intact."""
    fields = {name: getattr(info, name) for name in dir(info) if name.startswith('st_')}
    fields['st_uid'] = 0
    return SimpleNamespace(**fields)


class MountIdentityTests(unittest.TestCase):
    """Validate findmnt/kernel identity refusal without touching block devices."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name)
        self.row = {'target': str(self.path), 'uuid': 'fixture-uuid', 'fstype': 'xfs',
                    'fsroot': '/', 'options': 'rw,noatime', 'maj:min': '8:17'}
        real_stat = Path.stat
        def observed(path, *args, **kwargs):
            if path in (self.path, Path('/')):
                return SimpleNamespace(st_mode=stat.S_IFDIR | 0o700,
                                       st_dev=os.makedev(8, 1 if path == Path('/') else 17))
            return real_stat(path, *args, **kwargs)
        self.patches = ExitStack()
        self.addCleanup(self.patches.close)
        self.patches.enter_context(patch.object(Path, 'stat', observed))
        self.patches.enter_context(patch('snapraid_guarded.subprocess.run', side_effect=lambda *_args, **_kwargs:
            subprocess.CompletedProcess([], 0, json.dumps({'filesystems':[self.row]}).encode())))
        self.kernel = self.patches.enter_context(patch('torrent_guard_array.check_kernel_device'))

    def test_valid_identity_requires_kernel_device_and_directory_match(self):
        self.assertEqual(guarded.mount_record(str(self.path))['uuid'], 'fixture-uuid')
        self.kernel.assert_called_once_with('8:17')

    def test_root_fallback_read_only_missing_uuid_and_device_race_are_refused(self):
        for update in ({'target':'/'}, {'options':'ro'}, {'uuid':None}, {'maj:min':'8:99'}, {'fstype':'nfs'}):
            with self.subTest(update=update):
                original = dict(self.row)
                self.row.update(update)
                with self.assertRaises(guarded.GuardedError):
                    guarded.mount_record(str(self.path))
                self.row = original

    def test_missing_kernel_device_is_a_clean_guarded_error(self):
        from torrent_guard_array import ArrayCheckError
        self.kernel.side_effect = ArrayCheckError('offline fixture')
        with self.assertRaises(guarded.GuardedError):
            guarded.mount_record(str(self.path))


class WorkflowFixture(unittest.TestCase):
    """Use real temporary logs, files, lock inodes and a non-storage child process."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.patches = ExitStack()
        self.addCleanup(self.patches.close)
        original_lstat, original_fstat = Path.lstat, os.fstat
        self.patches.enter_context(patch.object(Path, 'lstat', lambda path: root_info(original_lstat(path))))
        self.patches.enter_context(patch('snapraid_guarded.os.fstat', lambda fd: root_info(original_fstat(fd))))
        self.patches.enter_context(patch('snapraid_guarded.os.geteuid', return_value=0))
        original_reader = guarded.read_snapraid_config
        original_stat = os.stat
        self.patches.enter_context(patch('snapraid_guarded.os.stat', side_effect=lambda *args, **kwargs: root_info(original_stat(*args, **kwargs))))
        self.patches.enter_context(patch('snapraid_guarded.read_snapraid_config', side_effect=lambda path: original_reader(path, root=self.root)))
        self.patches.enter_context(patch('maintenance.os.sync'))
        self.patches.enter_context(patch.dict(os.environ, FIXTURE_SNAPRAID_ROOT=str(self.root)))
        self.data, self.parity = self.root / 'data', self.root / 'parity'
        for path in (self.data, self.parity):
            path.mkdir()
            (path / 'snapraid.content').write_bytes(b'fixture metadata')
        (self.parity / 'snapraid.parity').write_bytes(b'fixture parity')
        self.conf = self.root / 'snapraid.conf'
        self.conf.write_text(f'data data1 {self.data}\nparity {self.parity}/snapraid.parity\n'
                             f'content {self.data}/snapraid.content\ncontent {self.parity}/snapraid.content\n'
                             'exclude /recordings/\nexclude /downloads/\n')
        self.mounts = {str(path): dict(target=str(path), uuid='fixture-'+path.name,
                                      fstype='xfs', fsroot='/') for path in (self.data, self.parity)}
        self.config = dict(schema=1, config=str(self.conf), layout=guarded.layout(self.conf.read_text()),
                           mounts=self.mounts, limits=dict(guarded.DEFAULT_LIMITS),
                           max_changed_percent=5, scrub_percent=8, scrub_older_than_days=10,
                           required_excludes=['/recordings/', '/downloads/'])
        self.patches.enter_context(patch('snapraid_guarded.mount_record', side_effect=lambda path: self.mounts[path]))
        self.logs = self.root / 'logs'
        self.array = self.root / 'array'
        self.array.mkdir(mode=0o700)
        self.binary = self.root / 'fake-snapraid'
        self.binary.write_text(FAKE_SNAPRAID)
        self.binary.chmod(0o700)
        for name, value in (('SNAPRAID', str(self.binary)), ('LOG_DIRECTORY', self.logs),
                            ('LOCK', self.root / 'guarded.lock'), ('ARRAY_DIRECTORY', self.array)):
            self.patches.enter_context(patch.object(guarded, name, value))
        self.patches.enter_context(patch('snapraid_guarded.os.statvfs', return_value=SimpleNamespace(f_bavail=2**30, f_frsize=4096)))

    def calls(self):
        path = self.root / 'calls.jsonl'
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def operations(self):
        return [row['operation'] for row in self.calls()]


class WorkflowTests(WorkflowFixture):
    """Verify exact operation order, final gates and independent entry-point safety."""

    def test_interrupted_fix_reservation_blocks_new_work_after_restart(self):
        with guarded.Workflow(self.config) as workflow:
            workflow.verify_repair_writers = Mock()
            workflow.repair_session = 'a' * 32
            workflow.writer_lock()
            def status():
                workflow.status_observation = (1, 'No sync is in progress.\n'
                                               'DANGER! In the array there are 1 errors!\n'
                                               'They are from block 0 to 0, specifically at blocks: 0')
                workflow.status_summary = {'has_unsynced': '0', 'has_rehash': '0', 'has_bad': '1:0:0'}
                raise guarded.BadPositions('Status has BAD blocks')

            proof = frozenset({(0, 'data1', 'fixture.bin')})
            with (patch.object(workflow, 'status', side_effect=status),
                  patch.object(workflow, 'diff', return_value={'state': 'equal'}),
                  patch.object(workflow, 'repair_hardware', return_value={'data1': 'stable-fixture'}),
                  patch.object(workflow, 'copy_recovery_metadata'),
                  patch.object(guarded, 'omv_repair_log_version', return_value='none'),
                  patch.object(workflow, 'repair_command', side_effect=[proof, KeyboardInterrupt]) as commands):
                with self.assertRaises(KeyboardInterrupt):
                    workflow.check_sync()
                self.assertEqual([call.args[0] for call in commands.call_args_list], ['check', 'fix'])
            incident, = workflow.integrity_records()
            self.assertEqual(incident['stage'], 'reserved')
            self.assertEqual(incident['positions'], [0])
        with guarded.Workflow(self.config) as restarted:
            with self.assertRaisesRegex(guarded.GuardedError, 'Unresolved SnapRAID integrity incident'):
                restarted.sync()
        self.assertEqual(self.operations(), [])

    def test_failed_verification_keeps_reserved_write_and_blocks_retry(self):
        with guarded.Workflow(self.config) as workflow:
            workflow.verify_repair_writers = Mock()
            workflow.repair_session = 'a' * 32
            workflow.writer_lock()
            def status():
                workflow.status_observation = (1, 'No sync is in progress.\n'
                                               'DANGER! In the array there are 1 errors!\n'
                                               'They are at blocks: 0')
                workflow.status_summary = {'has_unsynced': '0', 'has_rehash': '0', 'has_bad': '1:0:0'}
                raise guarded.BadPositions('Status has BAD blocks')

            proof = frozenset({(0, 'data1', 'fixture.bin')})
            with (patch.object(workflow, 'status', side_effect=status),
                  patch.object(workflow, 'diff', return_value={'state': 'equal'}),
                  patch.object(workflow, 'repair_hardware', return_value={'data1': 'stable-fixture'}),
                  patch.object(workflow, 'copy_recovery_metadata'),
                  patch.object(guarded, 'omv_repair_log_version', return_value='none'),
                  patch.object(workflow, 'repair_command',
                               side_effect=[proof, proof, guarded.GuardedError('Verification incomplete')])):
                with self.assertRaisesRegex(guarded.GuardedError, 'Verification incomplete'):
                    workflow.check_sync()
            self.assertEqual(workflow.integrity_records()[-1]['stage'], 'verifying')
            self.assertNotIn('repaired', workflow.integrity_records()[-1])
            with self.assertRaisesRegex(guarded.GuardedError, 'Unresolved SnapRAID integrity incident'):
                workflow.check_sync()

    def test_combined_workflow_has_seven_calls_and_children_inherit_both_locks(self):
        with guarded.Workflow(self.config) as workflow:
            report = workflow.check_sync()
            self.assertTrue(evaluate_pre_sync(CommandResult(0, 'TG_DIFF_V1 '+json.dumps(report), True))['passed'])
            workflow.sync()
            workflow.scrub()
        self.assertEqual(self.operations(), ['status', 'diff', 'sync', 'status', 'diff', 'scrub', 'status'])
        for row in self.calls():
            self.assertIn(str(self.root / 'guarded.lock'), row['locks'])
            self.assertIn(str(self.array / 'media-array.lock'), row['locks'])
        self.assertEqual(len(list(self.logs.glob('*.console.log'))), 7)
        self.assertEqual(len(list(self.logs.glob('*.detail.log'))), 7)
        self.assertEqual(self.calls()[-2]['args'][-5:], ['-p', '8', '-o', '10', 'scrub'])

    def test_standalone_scrub_collects_its_own_status_and_refuses_changes(self):
        with guarded.Workflow(self.config) as workflow:
            with self.assertRaises(guarded.GuardedError):
                workflow.scrub()
        self.assertEqual(self.operations(), ['status', 'diff'])

    def test_large_additions_and_moves_pass_with_old_registrations_and_100_removals(self):
        for legacy_added in ({}, {'added': 250}):
            with self.subTest(legacy_added=legacy_added):
                (self.root / 'calls.jsonl').unlink(missing_ok=True)
                limits = dict(guarded.DEFAULT_LIMITS, removed=50, moved=100, **legacy_added)
                self.config['limits'] = limits.copy()
                counts = json.dumps({'moved': '5000', 'removed': '100'})
                with (patch.dict(os.environ, FIXTURE_ADDED='5000', FIXTURE_DIFF_COUNTS=counts),
                      guarded.Workflow(self.config) as workflow):
                    report = workflow.check_sync()
                    self.assertEqual(report['counts']['added'], 5000)
                    self.assertEqual(report['counts']['moved'], 5000)
                    self.assertEqual(report['counts']['removed'], 100)
                    self.assertEqual(report['limits'], guarded.DEFAULT_LIMITS)
                    result = evaluate_pre_sync(CommandResult(0, 'TG_DIFF_V1 ' + json.dumps(report), True))
                    self.assertTrue(result['passed'])
                    workflow.sync()
                self.assertEqual(self.config['limits'], limits)
                self.assertEqual(self.operations(), ['status', 'diff', 'sync', 'status'])

    def test_large_additions_and_moves_do_not_bypass_absolute_or_percentage_limits(self):
        self.config['limits'].update(removed=250, updated=80, copied=225, restored=40, relocated=200)
        effective_limits = dict(self.config['limits'], removed=100)
        cases = [({'moved': '5000', key: str(limit + 1)}, f'{key}={limit + 1} exceeds limit {limit}')
                 for key, limit in effective_limits.items()]
        cases.append(({'equal': '950', 'updated': '50'}, 'percentage reaches limit'))
        for counts, message in cases:
            with (self.subTest(counts=counts),
                  patch.dict(os.environ, FIXTURE_ADDED='5000', FIXTURE_DIFF_COUNTS=json.dumps(counts)),
                  guarded.Workflow(self.config) as workflow):
                with self.assertRaisesRegex(guarded.GuardedError, message):
                    workflow.sync()
                result = evaluate_pre_sync(CommandResult(0, 'TG_DIFF_V1 ' + json.dumps(workflow.gate), True))
                self.assertFalse(result['passed'])
                self.assertIn(message.replace('percentage reaches limit', 'reaches 5%'), result['reason'])
                self.assertEqual(result['counts']['added'], 5000)
        self.assertNotIn('sync', self.operations())

    def test_changes_after_sync_block_scrub_despite_reused_healthy_status(self):
        with guarded.Workflow(self.config) as workflow:
            workflow.sync()
            with patch.dict(os.environ, FIXTURE_CHANGE_AFTER_SYNC='1'):
                with self.assertRaises(guarded.GuardedError):
                    workflow.scrub()
        self.assertNotIn('scrub', self.operations())
        self.assertEqual(self.operations(), ['status', 'diff', 'sync', 'status', 'diff'])

    def test_bad_incomplete_and_excessive_gate_never_launch_sync(self):
        for setting in ('FIXTURE_BAD_STATUS', 'FIXTURE_HIGH_REMOVED', 'FIXTURE_MISSING_COUNT'):
            with self.subTest(setting=setting), patch.dict(os.environ, {setting:'1'}):
                with guarded.Workflow(self.config) as workflow:
                    with self.assertRaises(guarded.GuardedError):
                        workflow.sync()
            self.assertNotIn('sync', self.operations())

    def test_changed_registration_or_mount_blocks_before_commands(self):
        self.mounts[str(self.data)] = {**self.mounts[str(self.data)], 'uuid':'replacement'}
        # Copy the original expected registration rather than replacing its evidence.
        config = json.loads(json.dumps(self.config))
        config['mounts'][str(self.data)]['uuid'] = 'fixture-data'
        with self.assertRaises(guarded.GuardedError):
            with guarded.Workflow(config):
                pass
        self.assertEqual(self.calls(), [])

    def test_busy_array_lock_blocks_without_snapraid_calls(self):
        import fcntl
        with (self.array/'media-array.lock').open('a+b') as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            with guarded.Workflow(self.config) as workflow:
                with self.assertRaises(guarded.GuardedError):
                    workflow.sync()
        self.assertEqual(self.calls(), [])

    def test_child_retains_writer_exclusion_after_parent_context_closes(self):
        import fcntl
        with guarded.Workflow(self.config) as workflow:
            workflow.writer_lock()
            child = subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.readline()'],
                                     stdin=subprocess.PIPE, pass_fds=tuple(workflow.fds))
        try:
            with (self.array/'media-array.lock').open('a+b') as lock:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            child.communicate(b'exit\n', timeout=10)
            with (self.array/'media-array.lock').open('a+b') as lock:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()

    def test_native_processes_receive_verified_config_target_instead_of_alias(self):
        target = self.root / 'native.conf'
        self.conf.rename(target)
        self.conf.symlink_to('native.conf')
        with guarded.Workflow(self.config) as workflow:
            workflow.sync()
        self.assertTrue(self.conf.is_symlink())
        for call in self.calls():
            self.assertEqual(call['args'][1], str(target))

    def test_alias_retarget_during_workflow_blocks_parity_writes(self):
        target = self.root / 'other.conf'
        target.write_bytes(self.conf.read_bytes())
        with guarded.Workflow(self.config) as workflow:
            workflow.check_sync()
            self.conf.unlink()
            self.conf.symlink_to('other.conf')
            with self.assertRaises(guarded.GuardedError):
                workflow.sync()
        self.assertEqual(self.operations(), ['status', 'diff'])

    def test_failed_sync_never_proceeds_to_scrub_or_claims_verified_status(self):
        with patch.dict(os.environ, FIXTURE_FAIL_SYNC='1'), guarded.Workflow(self.config) as workflow:
            with self.assertRaises(guarded.GuardedError):
                workflow.sync()
            self.assertFalse(workflow.post_sync_verified)
        self.assertEqual(self.operations(), ['status', 'diff', 'sync'])


class CoordinatorWorkflowTests(WorkflowFixture):
    """Run the real coordinator against the shared engine and disposable SnapRAID."""

    def test_bad_status_keeps_sync_held_and_projects_observed_count(self):
        with patch.dict(os.environ, FIXTURE_BAD_STATUS='1'):
            with self.assertRaises(maintenance.ArrayHold):
                self.controller.tick(datetime(2026, 12, 1, 2, 1, tzinfo=maintenance.ZONE))
        snapshot = maintenance.array_snapshot(self.controller.state)
        self.assertEqual(snapshot['integrity']['bad_positions'], 2)
        self.assertEqual(snapshot['current_jobs']['sync'], 'failed')
        self.assertEqual(self.operations(), ['status'])

    def run_repair_session(self, case, count=5, *, held=True):
        """Run the full scheduled path, using fixture commands and real journals."""
        import fcntl

        self.controller.snapraid_repair_exclusive_writers = True
        self.controller.notification_keys = ('fixture-app-key', 'fixture-user-key')
        now = datetime(2026, 12, 1, 2, 1, tzinfo=maintenance.ZONE)
        with (patch.dict(os.environ, FIXTURE_REPAIR_CASE=case, FIXTURE_REPAIR_COUNT=str(count)),
              patch('media_backup_control.LOCK', self.root / 'backup.lock'),
              patch.object(guarded, 'omv_repair_log_version', return_value='none'),
              patch.object(guarded.Workflow, 'repair_hardware', return_value={'data1': 'fixture'}),
              patch.object(guarded.Workflow, 'copy_recovery_metadata'),
              (self.root / 'journal.lock').open('a') as lock):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.controller.journal_fd = lock.fileno()
            if held:
                with self.assertRaises(maintenance.MaintenanceError):
                    self.controller.tick(now)
                original_calls = self.calls()
                with self.assertRaises(maintenance.MaintenanceError):
                    self.controller.tick(now)
                self.assertEqual(self.calls(), original_calls)
            else:
                self.controller.tick(now)
        self.assertEqual(self.controller.state['active'], held)
        self.assertEqual(self.controller.state['jobs']['scrub'], 'failed' if held else 'complete')
        self.assertEqual(any(call.args[0] == 'finish' for call in self.controller.remote.call_args_list), not held)
        event_title = 'SnapRAID maintenance needs attention' if held else 'SnapRAID maintenance complete'
        _, _, alert = next(call.args for call in self.controller.notify.call_args_list if call.args[1] == event_title)
        self.assertNotIn('private-fixture.bin', alert)
        return alert

    def test_five_bad_positions_run_one_fix_then_targeted_scrub_and_report_success(self):
        alert = self.run_repair_session('success', held=False)
        repair_calls = [row['args'][4:] for row in self.calls() if '-e' in row['args'] or 'bad' in row['args']]
        self.assertEqual(repair_calls, [['-e', 'check'], ['-e', 'fix'], ['-p', 'bad', 'scrub']])
        self.assertIn('Scrub errors: 5 data, 0 I/O, 0 file', alert)
        self.assertIn('5 bad positions found on data1', alert)
        self.assertIn('Automatically repaired and verified 5 positions', alert)
        self.assertIn('No bad positions remain', alert)

    def test_six_bad_positions_skip_assessment_and_fix_and_remain_held(self):
        alert = self.run_repair_session('over-limit', count=6)
        self.assertNotIn('check', self.operations())
        self.assertNotIn('fix', self.operations())
        self.assertIn('6 bad positions exceed the automatic repair limit of 5', alert)
        self.assertIn('Automatic repair skipped. No fix ran.', alert)
        self.assertIn('resolve-integrity --confirm-jobs-stopped', alert)

    def test_dozens_of_bad_positions_are_counted_without_attempting_repair(self):
        alert = self.run_repair_session('over-limit', count=48)
        self.assertNotIn('check', self.operations())
        self.assertNotIn('fix', self.operations())
        self.assertIn('48 bad positions found', alert)

    def test_unrecoverable_damage_reports_the_result_without_running_fix(self):
        alert = self.run_repair_session('unrecoverable')
        self.assertIn('check', self.operations())
        self.assertNotIn('fix', self.operations())
        self.assertIn('SnapRAID reports 1 unrecoverable error', alert)
        self.assertIn('Automatic repair skipped. No fix ran.', alert)

    def test_damage_on_multiple_disks_stays_held_without_a_fix(self):
        alert = self.run_repair_session('multiple-disks', count=2)
        self.assertNotIn('fix', self.operations())
        self.assertIn('2 bad positions found', alert)
        self.assertIn('Automatic repair skipped. No fix ran.', alert)

    def test_scrub_failure_without_marked_positions_reports_errors_and_holds(self):
        alert = self.run_repair_session('unmarked-io', count=2)
        self.assertNotIn('fix', self.operations())
        self.assertIn('Scrub errors: 0 data, 2 I/O, 0 file', alert)
        self.assertIn('Automatic repair skipped for this scrub failure', alert)
        history = self.controller.state['unmarked_scrub_history']
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]['scrub_errors'], {'data': 0, 'io': 2, 'file': 0})

    def test_diagnostic_reread_clears_transient_io_but_skipped_fix_keeps_hold(self):
        alert = self.run_repair_session('transient-io', count=1)
        self.assertNotIn('fix', self.operations())
        self.assertEqual(self.operations().count('scrub'), 2)
        self.assertIn('Diagnostic reread cleared the transient read error. Automatic repair skipped.', alert)

    def test_failed_fix_reports_no_verified_repair_and_keeps_the_hold(self):
        alert = self.run_repair_session('fix-fails')
        self.assertEqual(self.operations().count('fix'), 1)
        self.assertIn('Automatic fix failed or was interrupted. No repair was verified.', alert)
        self.assertIn('Fix reported 0 recovered positions', alert)

    def test_failed_verification_reports_counts_and_keeps_the_hold(self):
        alert = self.run_repair_session('verify-fails')
        self.assertIn('Fix reported 5 recovered positions', alert)
        self.assertIn('Automatic repair could not be verified', alert)
        self.assertIn('Verification scrub errors: 1 data, 0 I/O, 0 file', alert)

    def test_bad_positions_after_clean_verification_scrub_keep_the_hold(self):
        alert = self.run_repair_session('positions-remain')
        self.assertIn('Automatic repair could not be verified', alert)
        self.assertIn('1 bad position remains', alert)

    def setUp(self):
        super().setUp()
        self.patches.enter_context(patch('snapraid_guarded.load_settings', return_value=self.config))
        self.patches.enter_context(patch('snapraid_guarded.managed_installation', return_value=True))
        self.patches.enter_context(patch('maintenance.read_snapraid_status', side_effect=AssertionError('Duplicate status invocation')))
        directory = self.root / 'coordinator'
        directory.mkdir(mode=0o700)
        self.controller = maintenance.RemoteCoordinator(directory, dict(host='fixture', identity_file='/fixture/key', known_hosts_file='/fixture/hosts'))
        for method in ('remote', 'notify', 'publish_array', 'publish_backup', 'ensure_smart_health', 'notify_smart_report'):
            setattr(self.controller, method, Mock())
        wrappers = {}
        for job in ('sync', 'scrub'):
            path = self.root / ('snapraid-guarded-' + job)
            path.write_bytes((Path(__file__).resolve().parents[1] / 'scripts' / path.name).read_bytes())
            path.chmod(0o755)
            wrappers[job] = str(path)
        self.patches.enter_context(patch('maintenance.JOBS', wrappers))

    def test_full_scheduled_session_uses_post_job_observations_without_extra_status(self):
        self.controller.tick(datetime(2026, 12, 1, 2, 1, tzinfo=maintenance.ZONE))
        self.assertEqual(self.operations(), ['status', 'diff', 'sync', 'status', 'diff', 'scrub', 'status'])
        self.assertFalse(self.controller.state['active'])
        self.assertFalse(self.controller.state['scrub_policy']['active'])
        self.assertEqual(self.controller.state['scrub_policy']['last_percent'], 5)
        self.assertIsNone(self.controller._guarded_workflow)
        self.assertEqual(self.controller._guarded_observations, {})
        self.assertEqual(self.calls()[-2]['args'][4:], ['-p', 'new', 'scrub'])
        self.assertIn('40% -> 5%', self.controller.state['scrub_policy_detail'])

    def test_monday_preserves_registered_plan_and_reports_sub_percent_progress(self):
        self.config.update(scrub_percent=7, scrub_older_than_days=12)
        self.controller.tick(datetime(2026, 12, 14, 2, 0, tzinfo=maintenance.ZONE))
        self.controller.state['scrub_policy'].update(active=True, stalled_runs=2)
        self.controller.save()
        with patch.dict(os.environ, FIXTURE_PROGRESS='weekly'):
            self.controller.tick(datetime(2026, 12, 14, 2, 1, tzinfo=maintenance.ZONE))
        self.assertEqual(self.operations().count('scrub'), 1)
        self.assertEqual(self.calls()[-2]['args'][4:], ['-p', '7', '-o', '12', 'scrub'])
        state = self.controller.state
        self.assertTrue(state['scrub_policy']['active'])
        self.assertEqual(state['scrub_policy']['stalled_runs'], 0)
        self.assertNotIn('scrub_stalled_notice', state)
        message = next(c.args[2] for c in self.controller.notify.call_args_list if c.args[0] == 'complete')
        self.assertIn('weekly scrub', message)
        self.assertIn('138,000 (13.80%) -> 136,800 (13.68%)', message)
        self.assertIn('Newly verified: 1,200 positions', message)
        self.assertIn('2,558,960 MB', message)
        self.assertNotIn('private-fixture', message)

    def test_extra_scrub_uses_new_only_and_delivers_measured_progress(self):
        del self.controller.notify  # Exercise budgeting and deduplication with simulated delivery.
        self.controller.notification_keys = ('a' * 30, 'b' * 30)
        with patch.dict(os.environ, FIXTURE_PROGRESS='catchup'), patch('maintenance.send_pushover') as send:
            self.controller.tick(datetime(2026, 12, 15, 2, 1, tzinfo=maintenance.ZONE))
        messages = [call.args[3] for call in send.call_args_list]
        self.assertIn('Only data awaiting verification', messages[1])
        self.assertIn('catch-up scrub', messages[2])
        self.assertIn('Newly verified: 400,000 positions', messages[2])
        self.assertIn('400,000 (40.00%) -> 0 (0.00%)', messages[2])
        self.assertIn('returning to weekly', messages[2])
        self.assertTrue(all(len(message) <= 1024 for message in messages))
        self.assertEqual(self.calls()[-2]['args'][4:], ['-p', 'new', 'scrub'])

    def test_duplicate_optional_counts_fall_back_without_blocking(self):
        with patch.dict(os.environ, FIXTURE_PROGRESS='duplicate'):
            self.controller.tick(datetime(2026, 12, 15, 2, 1, tzinfo=maintenance.ZONE))
        detail = self.controller.state['scrub_policy_detail']
        self.assertIn('40% -> 0%', detail)
        self.assertNotIn('Newly verified', detail)
        self.assertFalse(self.controller.state['active'])

    def test_old_session_retains_numeric_scrub_after_upgrade(self):
        self.controller.tick(datetime(2026, 12, 15, 2, 0, tzinfo=maintenance.ZONE))
        self.controller.state.pop('catchup_plan')
        self.controller.save()
        self.controller.tick(datetime(2026, 12, 15, 2, 1, tzinfo=maintenance.ZONE))
        self.assertEqual(self.calls()[-2]['args'][4:], ['-p', '8', '-o', '10', 'scrub'])

    def test_sunday_extra_scrub_resumes_on_monday_with_fresh_baseline(self):
        original = self.controller.run_job

        def interrupt(job):
            if job == 'scrub':
                raise maintenance.MaintenanceError('interrupted before scrub')
            original(job)

        with patch.object(self.controller, 'run_job', side_effect=interrupt), self.assertRaises(maintenance.MaintenanceError):
            self.controller.tick(datetime(2026, 12, 13, 2, 1, tzinfo=maintenance.ZONE))
        self.assertEqual(self.controller.state['jobs'], {'sync': 'complete', 'scrub': 'pending'})
        self.controller = maintenance.RemoteCoordinator(self.controller.directory, self.controller.connection)
        for method in ('remote', 'notify', 'publish_array', 'publish_backup', 'ensure_smart_health', 'notify_smart_report'):
            setattr(self.controller, method, Mock())
        with patch.dict(os.environ, FIXTURE_PROGRESS='catchup'):
            self.controller.tick(datetime(2026, 12, 14, 2, 1, tzinfo=maintenance.ZONE))
        self.assertEqual(self.operations(), ['status', 'diff', 'sync', 'status', 'status', 'diff', 'scrub', 'status'])
        self.assertEqual(self.calls()[-2]['args'][4:], ['-p', 'new', 'scrub'])
        self.assertEqual(self.controller.state['scrub_progress']['before'], 400000)

    def changed_tick(self, **counts):
        """Make only the second diff dirty, after a successful scheduled sync."""
        with patch.dict(os.environ, FIXTURE_CHANGE_AFTER_SYNC='1',
                        FIXTURE_POST_SYNC_COUNTS=json.dumps(counts)):
            self.controller.tick(datetime(2026, 12, 14, 2, 1, tzinfo=maintenance.ZONE))

    def test_three_additions_cancel_only_scrub_and_restore(self):
        advisory = "msg:fatal: WARNING! For 5 disks, it's recommended to use two parity levels."
        with patch.dict(os.environ, FIXTURE_DIFF_MESSAGE=advisory):
            self.changed_tick(added='3', equal='318655')
        state = self.controller.state
        self.assertFalse(state['active'])
        self.assertEqual(state['jobs'], {'sync': 'complete', 'scrub': 'cancelled'})
        self.assertEqual(self.operations(), ['status', 'diff', 'sync', 'status', 'diff'])
        self.assertEqual(state['scrub_deferred']['counts']['added'], 3)
        self.assertNotIn('scrub', state['job_elapsed_seconds'])
        self.assertNotIn('scrub_result_pending', state)
        self.assertNotIn('job_failure', state)
        self.assertTrue(state['scrub_policy']['active'])
        self.assertEqual(state['scrub_policy']['last_percent'], 40)
        snapshot = maintenance.array_snapshot(state)
        self.assertEqual(snapshot['jobs']['scrub']['status'], 'cancelled')
        self.assertIsNone(snapshot['jobs']['scrub']['seconds'])
        self.assertNotIn('scrub', snapshot['last_success'])
        self.controller.ensure_smart_health.assert_called_once()
        self.controller.remote.assert_called_with('finish')
        alert = next(c.args[2] for c in self.controller.notify.call_args_list if c.args[0] == 'complete')
        self.assertIn('Scrub cancelled', alert)
        self.assertIn('added=3', alert)
        self.assertNotIn('Scrub Time', alert)
        self.controller.tick(datetime(2026, 12, 14, 4, tzinfo=maintenance.ZONE))
        self.assertEqual(self.operations().count('sync'), 1)
        self.controller.tick(datetime(2026, 12, 15, 2, 1, tzinfo=maintenance.ZONE))
        self.assertEqual(self.controller.state['jobs']['scrub'], 'complete')
        self.assertNotIn('scrub_deferred', self.controller.state)

    def test_within_limits_runs_scheduled_backup_once_before_restoration(self):
        now = datetime(2026, 12, 14, 2, 1, tzinfo=maintenance.ZONE)
        self.controller.prepare(now)
        state = self.controller.state
        state['jobs']['media_backup'] = 'pending'
        state['backup_weekly_slot'] = state['date']
        self.controller.save()

        def backup(controller):
            self.assertEqual(controller.state['jobs']['scrub'], 'cancelled')
            self.assertIsNone(controller._guarded_workflow)
            controller.ensure_smart_health.assert_called_once()
            controller.state['backup_process_terminated'] = True
            return {'status': 'complete', 'elapsed_seconds': 10}

        with (patch('media_backup_control.LOCK', self.root / 'backup.lock'),
              patch('media_backup_control.ARRAY_LOCK_DIRECTORY', self.array),
              patch('media_backup_control.assert_no_snapraid'),
              patch('media_backup.check_sources'), patch('media_backup.check_branches'),
              patch('media_backup_control.supervise', side_effect=backup) as supervise):
            self.changed_tick(removed='100', updated='25', moved='2000', copied='12', restored='3', relocated='1')
            self.controller.tick(now)
        supervise.assert_called_once()
        self.assertEqual(state['backup_history'][state['date']], 'complete')
        actions = [c.args[0] for c in self.controller.remote.call_args_list]
        self.assertLess(actions.index('media_backup'), actions.index('finish'))
        self.assertFalse(state['active'])

    def test_lost_finish_ack_retries_only_restoration_and_suppresses_overrun(self):
        def lost(action):
            if action == 'finish':
                raise maintenance.MaintenanceError('lost finish acknowledgement')

        self.controller.remote.side_effect = lost
        with self.assertRaisesRegex(maintenance.MaintenanceError, 'lost finish'):
            self.changed_tick()
        calls = self.calls()
        resumed = maintenance.RemoteCoordinator(self.controller.directory, self.controller.connection)
        for method in ('remote', 'notify', 'publish_array', 'publish_backup', 'ensure_smart_health', 'notify_smart_report'):
            setattr(resumed, method, Mock())
        now = datetime(2026, 12, 15, 3, tzinfo=maintenance.ZONE)
        resumed.tick(now)
        resumed.tick(now)
        self.assertFalse(resumed.state['active'])
        self.assertEqual(resumed.state['cancel_resume_date'], '2026-12-16')
        self.assertEqual(self.calls(), calls)
        self.assertEqual([c.args[0] for c in resumed.remote.call_args_list if c.args[0] != 'cancel_request'], ['finish'])

    def test_restart_before_scheduled_verification_retains_plan(self):
        now = datetime(2026, 12, 14, 2, 1, tzinfo=maintenance.ZONE)
        self.controller.prepare(now)
        state = self.controller.state
        state['jobs']['media_backup'] = 'pending'
        state['operation'] = 'verify'
        state['monthly_verification'] = {'slot': '2026-12', 'full_checksums': True, 'status': 'pending'}
        self.controller.save()
        with patch.object(self.controller, 'finish_backup_phase', side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                self.changed_tick()
        calls = self.calls()
        resumed = maintenance.RemoteCoordinator(self.controller.directory, self.controller.connection)
        for method in ('remote', 'notify', 'publish_array', 'publish_backup', 'ensure_smart_health', 'notify_smart_report'):
            setattr(resumed, method, Mock())

        def verify(controller, **options):
            controller.state['backup_process_terminated'] = True
            return {'status': 'complete', 'monthly_verification': {'status': 'complete'}}

        with (patch('media_backup_control.LOCK', self.root / 'backup.lock'),
              patch('media_backup_control.ARRAY_LOCK_DIRECTORY', self.array),
              patch('media_backup_control.assert_no_snapraid'),
              patch('media_backup.check_sources'), patch('media_backup.check_branches'),
              patch('media_backup_control.supervise', side_effect=verify) as supervise):
            resumed.tick(now)
            resumed.tick(now)
        supervise.assert_called_once_with(resumed, operation='verify', full=True)
        self.assertEqual(resumed.state['verification_history']['2026-12'], 'complete')
        self.assertFalse(resumed.state['active'])
        self.assertEqual(self.calls(), calls)

    def test_smart_hold_survives_deferred_scrub_and_invalid_evidence_is_refused(self):
        self.controller.ensure_smart_health.side_effect = maintenance.ArrayHold('critical SMART')
        with self.assertRaises(maintenance.ArrayHold):
            self.changed_tick()
        self.assertTrue(self.controller.state['active'])
        self.assertNotIn('finish', [c.args[0] for c in self.controller.remote.call_args_list])
        self.controller.state['scrub_deferred']['counts']['removed'] = 101
        self.controller.save()
        with self.assertRaisesRegex(ValueError, 'deferred scrub'):
            maintenance.RemoteCoordinator(self.controller.directory, self.controller.connection)

    def assert_scrub_held(self, **counts):
        """A nonqualifying diff must retain the original diagnostic and hold."""
        with self.assertRaises(maintenance.MaintenanceError):
            self.changed_tick(**counts)
        state = self.controller.state
        self.assertTrue(state['active'])
        self.assertEqual(state['jobs'], {'sync': 'complete', 'scrub': 'failed'})
        self.assertNotIn('scrub_deferred', state)
        self.assertNotIn('scrub', self.operations())
        self.assertNotIn('finish', [c.args[0] for c in self.controller.remote.call_args_list])
        self.assertIn('FAIL job scrub', Path(state['job_failure']['log']).read_text())

    def test_post_sync_removal_cap_holds(self):
        self.assert_scrub_held(removed='101')

    def test_post_sync_registered_limit_holds(self):
        self.config['limits']['updated'] = 2
        self.assert_scrub_held(updated='3')

    def test_post_sync_percentage_boundary_holds(self):
        self.assert_scrub_held(equal='95', removed='2', updated='3')

    def test_unsynced_parity_is_not_an_ordinary_change(self):
        self.assert_scrub_held(exit='unsynced')

    def test_duplicate_post_sync_count_holds(self):
        with patch.dict(os.environ, FIXTURE_DUPLICATE_DIFF='1'):
            self.assert_scrub_held()

    def test_incomplete_post_sync_diff_holds(self):
        self.assert_scrub_held(updated='')

    def test_post_sync_diff_error_holds(self):
        self.assert_scrub_held(error_io='1')

    def test_post_sync_fatal_diagnostic_holds(self):
        with patch.dict(os.environ, FIXTURE_DIFF_MESSAGE='msg:fatal: I/O error'):
            self.assert_scrub_held()

    def test_restart_cannot_reuse_a_prior_invocations_status(self):
        self.controller._guarded_observations = {}
        self.controller.prepare(datetime(2026, 12, 1, 2, 1, tzinfo=maintenance.ZONE))
        evidence = maintenance.SnapraidStatus('No sync is in progress.\nNo error detected.\n5% of the array is not scrubbed.', complete=True)
        with patch('maintenance.read_snapraid_status', return_value=evidence) as status:
            self.assertEqual(self.controller.coverage('sync'), 5)
            status.assert_called_once()
        self.assertFalse(any(key.startswith('_guarded') for key in self.controller.state))

    def test_preflight_failure_latches_failed_job_without_launching_snapraid(self):
        with patch.object(guarded.Workflow, 'preflight', side_effect=guarded.GuardedError('fixture mount failed')):
            with self.assertRaises(maintenance.ArrayHold):
                self.controller.tick(datetime(2026, 12, 1, 2, 1, tzinfo=maintenance.ZONE))
        self.assertEqual(self.controller.state['jobs']['sync'], 'failed')
        self.assertTrue(self.controller.state['active'])
        self.assertEqual(self.calls(), [])
        self.assertFalse(any(call.args[0] == 'finish' for call in self.controller.remote.call_args_list))


class GuardedInstallTests(host.InstallerFixture):
    """Real temporary root files; only physical mounts and preflight are simulated."""

    def setUp(self):
        super().setUp()
        self.installer = UpgradeInstaller(self.paths, self.ask, self.output)
        self.installer.run = lambda command, **kwargs: (self.real_run(command, **kwargs)
            if command[0] == 'sh' else self.command(command, **kwargs))
        self.shared = self.paths.path('/usr/local/sbin/snapraid-guarded')
        self.shared.parent.mkdir(parents=True, exist_ok=True)
        self.text = LEGACY_TEMPLATE.read_text()
        block = re.search(r'declare -A DATA_UUID=\(\n(.*?)\)', self.text, re.DOTALL)[1]
        uuids = re.findall(r'\[(\w+)\]=([\w-]+)', block)
        base = '/srv/dev-disk-by-uuid-'
        self.source = self.paths.path('/etc/snapraid.conf')
        self.source.parent.mkdir(parents=True, exist_ok=True)
        lines=[]
        for name, uuid in uuids:
            lines.extend([f'data {name} {base}{uuid}', f'content {base}{uuid}/snapraid.content'])
        parity = base + '00000000-0000-0000-0000-000000000006'
        lines += ['parity '+parity+'/snapraid.parity', 'content '+parity+'/snapraid.content', 'exclude /recordings/', 'exclude /downloads/']
        self.source.write_text('\n'.join(lines)+'\n')
        self.patchers = ExitStack()
        self.addCleanup(self.patchers.close)
        original_stat, original_fstat = os.stat, os.fstat
        self.patchers.enter_context(patch('snapraid_guarded.os.stat', side_effect=lambda *args, **kwargs: root_info(original_stat(*args, **kwargs))))
        self.patchers.enter_context(patch('snapraid_guarded.os.fstat', side_effect=lambda fd: root_info(original_fstat(fd))))
        self.patchers.enter_context(patch('scripts.guarded_install.mount_record', side_effect=lambda path: dict(target=path, uuid=path.removeprefix(base), fstype='xfs', fsroot='/')))
        self.patchers.enter_context(patch.object(guarded.Workflow, 'preflight'))

    def install_legacy(self):
        self.shared.write_text(adapt_guarded(self.text))
        self.shared.chmod(0o755)
        for mode in ('sync','scrub'):
            path=self.shared.with_name('snapraid-guarded-'+mode)
            path.write_text('#!/bin/bash\nexec /usr/local/sbin/snapraid-guarded '+mode+'\n')
            path.chmod(0o755)

    def test_fresh_install_needs_no_external_scripts_and_rerun_is_read_only(self):
        install_guarded_workflow(self.installer, {})
        for name in ('snapraid-guarded','snapraid-guarded-sync','snapraid-guarded-scrub'):
            path=self.shared.with_name(name)
            self.assertIn(guarded.WRAPPER_MARKER, path.read_text())
            self.assertTrue(path.stat().st_mode & stat.S_IXUSR)
        before=self.snapshot(self.root)
        install_guarded_workflow(self.installer, {})
        self.assertEqual(self.snapshot(self.root), before)

    def test_legacy_upgrade_archives_all_three_and_preserves_registered_policy(self):
        self.text=self.text.replace('MAX_ADDED=250','MAX_ADDED=333').replace('SCRUB_PERCENT=8','SCRUB_PERCENT=7')
        self.install_legacy()
        originals={name:self.shared.with_name(name).read_bytes() for name in ('snapraid-guarded','snapraid-guarded-sync','snapraid-guarded-scrub')}
        install_guarded_workflow(self.installer, {})
        registered=json.loads(self.paths.path(str(guarded.SETTINGS)).read_text())
        self.assertEqual(registered['limits']['added'],333)
        self.assertEqual(registered['scrub_percent'],7)
        self.assertEqual(registered['layout']['data'][0]['name'],'sda')
        archived=[path.read_bytes() for path in self.paths.path(str(guarded.ARRAY_DIRECTORY)).glob('*.original')]
        self.assertCountEqual(archived, originals.values())
        self.assertFalse(any('sync' in command or 'scrub' in command for command in self.commands))

    def test_modified_legacy_policy_code_is_preserved_without_any_replacement(self):
        self.install_legacy()
        self.shared.write_text(self.shared.read_text().replace('(( kb_free >= 1048576 ))', '(( kb_free >= 42 ))'))
        before=self.snapshot(self.root)
        with self.assertRaises(InstallError):
            install_guarded_workflow(self.installer,{})
        self.assertEqual(self.snapshot(self.root), before)

    def test_legacy_mount_uuid_mismatch_preserves_original_scripts(self):
        self.install_legacy()
        before = self.snapshot(self.root)
        with patch('scripts.guarded_install.mount_record', return_value=dict(target='/wrong', uuid='replacement', fstype='xfs', fsroot='/')):
            with self.assertRaises(InstallError):
                install_guarded_workflow(self.installer, {})
        self.assertEqual(self.snapshot(self.root), before)

    def test_interrupted_upgrade_resumes_with_new_wrapper_and_old_shared_script(self):
        self.install_legacy()
        execute = self.installer.run
        count = 0
        def interrupted(command, **kwargs):
            nonlocal count
            if command[0] == 'sh':
                count += 1
                if count == 2:
                    raise InstallError('fixture interruption')
            return execute(command, **kwargs)
        with patch.object(self.installer, 'run', interrupted):
            with self.assertRaises(InstallError):
                install_guarded_workflow(self.installer, {})
        self.assertNotIn(guarded.WRAPPER_MARKER, self.shared.read_text())
        self.assertIn(guarded.WRAPPER_MARKER, self.shared.with_name('snapraid-guarded-sync').read_text())
        install_guarded_workflow(self.installer, {})
        self.assertIn(guarded.WRAPPER_MARKER, self.shared.read_text())

    def test_omv_native_config_symlink_upgrades_without_chmod_or_link_replacement(self):
        self.install_legacy()
        target = self.source.parent / 'snapraid' / 'omv-array.conf'
        target.parent.mkdir(mode=0o755)
        self.source.rename(target)
        self.source.symlink_to('/etc/snapraid/omv-array.conf')
        target.chmod(0o644)
        original = (target.read_bytes(), target.stat().st_mode, target.stat().st_mtime_ns)
        install_guarded_workflow(self.installer, {})
        self.assertEqual(self.source.readlink(), Path('/etc/snapraid/omv-array.conf'))
        self.assertEqual((target.read_bytes(), target.stat().st_mode, target.stat().st_mtime_ns), original)
        self.assertIn(guarded.WRAPPER_MARKER, self.shared.read_text())

    def test_no_production_identifiers_are_embedded_in_template(self):
        self.assertNotIn('a61d60d6', LEGACY_TEMPLATE.read_text())
        self.assertEqual(normalized_legacy(self.text), normalized_legacy(adapt_guarded(self.text)))
