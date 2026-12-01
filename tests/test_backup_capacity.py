"""Read-only capacity estimates include the final reserve and staging peak."""
from collections import Counter
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import media_backup as engine
import media_backup_control as control

GIB = 2**30
HEADROOM = 8 * 1024**2


def entry(size, *, blocks=None, links=1, mtime=1):
    """Create immutable synthetic stat evidence; no large media file is allocated."""
    return engine.Entry(size, mtime * 10**9, size if blocks is None else blocks, 1, 1, links, 1)


class RemainingCapacityTests(unittest.TestCase):
    def setUp(self):
        self.source = {'movies': {}, 'tv_shows': {}}
        self.dest = {'movies': {}, 'tv_shows': {}}

    def estimate(self, free=0, reserve=50*GIB, scratch=GIB):
        return engine.remaining_capacity(self.source, self.dest, {}, free=free,
                                         block=4096, reserve=reserve, scratch=scratch)

    def test_missing_movies_and_unattempted_tv_include_reserve(self):
        self.source['movies'][Path('movie')] = entry(20*GIB)
        self.source['tv_shows'][Path('episode')] = entry(10*GIB)
        result = self.estimate(free=5*GIB)
        self.assertEqual(result['remaining_files'], 2)
        self.assertEqual(result['remaining_bytes'], 30*GIB)
        self.assertEqual(result['additional_bytes'], 75*GIB + HEADROOM)

    def test_replacement_requires_staging_before_reclaiming_old_file(self):
        self.source['movies'][Path('movie')] = entry(10*GIB)
        self.dest['movies'][Path('movie')] = entry(100*GIB)
        result = self.estimate(free=5*GIB)
        self.assertEqual(result['additional_bytes'], 6*GIB + HEADROOM)

    def test_hardlinked_replacement_does_not_credit_shared_blocks(self):
        self.source['movies'][Path('movie')] = entry(10*GIB)
        self.dest['movies'][Path('movie')] = entry(100*GIB, links=2)
        self.assertEqual(self.estimate(free=5*GIB)['additional_bytes'], 55*GIB + HEADROOM)

    def test_matching_files_and_retained_stale_files_are_not_counted_as_reclaim(self):
        self.source['movies'][Path('same')] = entry(10*GIB)
        self.dest['movies'][Path('same')] = entry(10*GIB)
        self.dest['movies'][Path('stale')] = entry(100*GIB)
        self.source['tv_shows'][Path('missing')] = entry(GIB)
        result = self.estimate()
        self.assertEqual(result['remaining_files'], 1)
        self.assertEqual(result['remaining_bytes'], GIB)
        self.assertEqual(result['additional_bytes'], 51*GIB + HEADROOM)

    def test_completed_backup_has_no_missing_capacity_even_below_reserve(self):
        self.source['movies'][Path('same')] = entry(GIB)
        self.dest['movies'][Path('same')] = entry(GIB)
        result = self.estimate()
        self.assertEqual(result['remaining_files'], 0)
        self.assertEqual(result['additional_bytes'], 0)

    def test_enough_free_space_and_allocation_rounding(self):
        self.source['movies'][Path('tiny')] = entry(1)
        result = self.estimate(free=100*GIB)
        self.assertEqual(result['additional_bytes'], 0)
        self.assertEqual(result['remaining_bytes'], 1)
        self.assertEqual(self.estimate(reserve=0, scratch=0)['additional_bytes'], 4096 + HEADROOM)

    def test_releasing_replacements_are_ordered_before_additions(self):
        self.source['movies'] = {Path('a-new'): entry(80*GIB), Path('z-old'): entry(10*GIB)}
        self.dest['movies'][Path('z-old')] = entry(100*GIB)
        result = self.estimate(free=12*GIB, reserve=0)
        self.assertEqual(result['additional_bytes'], 0)
        self.assertEqual(engine.copy_order(self.source['movies'], self.dest['movies'], {}), [Path('z-old'), Path('a-new')])

    def test_invalid_measurements_do_not_generate_an_estimate(self):
        with self.assertRaises(engine.BackupError):
            self.estimate(free=-1)


class CapacityPublicationTests(unittest.TestCase):
    def test_progress_and_saved_public_report_preserve_only_numeric_shortfall(self):
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary)
            progress = control.Progress.__new__(control.Progress)
            progress.config = {'progress_interval_seconds': 1}
            progress.last_progress = progress.rate_time = progress.started = 0
            progress.bytes = progress.rate_bytes = progress.completed = progress.file_bytes = 0
            progress.current = ''
            progress.file_size = progress.planned_files = progress.planned_bytes = None
            progress.session = 'a'*32
            progress.monitor = SimpleNamespace(paused=False, report=lambda: {})
            mirror = SimpleNamespace(root=state, reserve=50*GIB, scratch=GIB,
                stats=Counter(blocked_movies=1), src={'movies': {Path('private.mkv'): entry(GIB)}, 'tv_shows': {Path('episode'): entry(GIB)}},
                dst={'movies': {}, 'tv_shows': {}}, upgrades={})
            filesystem = SimpleNamespace(f_blocks=1000, f_frsize=4096, f_bavail=0)
            with patch.object(control, 'STATE', state), patch.object(control.os, 'statvfs', return_value=filesystem):
                progress.publish(mirror, force=True)
                report = json.loads((state/'progress.json').read_text())
                self.assertEqual(report['capacity_shortfall']['remaining_files'], 2)
                (state/'last-run-summary.json').write_text(json.dumps(report))
                public = control.validate_public_status(control.snapshot(control.configuration({}), {'session': 'a'*32}))
            self.assertEqual(public['last_run']['capacity_shortfall'], report['capacity_shortfall'])
            self.assertNotIn('private.mkv', json.dumps(public))
            with self.assertRaises(engine.BackupError):
                control.validate_public_status({'last_run': {'capacity_shortfall': {'additional_bytes': -1}}})


if __name__ == '__main__':
    unittest.main()
