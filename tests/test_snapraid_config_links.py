"""Trusted OMV native configuration aliases retain strict ownership boundaries."""
from contextlib import ExitStack
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import snapraid_guarded as guarded
from test_bundled_snapraid import root_info


class NativeConfigLinkTests(unittest.TestCase):
    """Open real fixture symlinks/files while adapting only their root ownership."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.etc = self.root / 'etc'
        self.directory = self.etc / 'snapraid'
        self.directory.mkdir(parents=True, mode=0o755)
        self.target = self.directory / 'array.conf'
        self.target.write_bytes(b'# native SnapRAID fixture\n')
        self.target.chmod(0o644)
        self.alias = self.etc / 'snapraid.conf'
        self.alias.symlink_to('/etc/snapraid/array.conf')
        self.patches = ExitStack()
        self.addCleanup(self.patches.close)
        original_stat, original_fstat = os.stat, os.fstat
        self.original_stat = original_stat
        self.patches.enter_context(patch('snapraid_guarded.os.stat', side_effect=lambda *args, **kwargs: root_info(original_stat(*args, **kwargs))))
        self.patches.enter_context(patch('snapraid_guarded.os.fstat', side_effect=lambda fd: root_info(original_fstat(fd))))

    def read(self):
        return guarded.read_snapraid_config(self.alias, root=self.root)

    def test_root_owned_absolute_alias_and_regular_target_are_read_without_changes(self):
        before = (os.readlink(self.alias), self.target.read_bytes(), self.target.stat().st_mode,
                  self.target.stat().st_mtime_ns)
        self.assertEqual(self.read(), (self.target, before[1]))
        self.assertEqual((os.readlink(self.alias), self.target.read_bytes(), self.target.stat().st_mode,
                          self.target.stat().st_mtime_ns), before)

    def test_regular_native_config_and_relative_link_chain_are_supported(self):
        self.assertEqual(guarded.read_snapraid_config(self.target, root=self.root)[0], self.target)
        self.alias.unlink()
        self.alias.symlink_to('snapraid/next.conf')
        (self.directory / 'next.conf').symlink_to('array.conf')
        self.assertEqual(self.read()[0], self.target)

    def test_non_root_symlink_is_rejected(self):
        def foreign_link(*args, **kwargs):
            info = root_info(self.original_stat(*args, **kwargs))
            if str(args[0]) == 'snapraid.conf':
                info.st_uid = 12345
            return info
        with patch('snapraid_guarded.os.stat', side_effect=foreign_link):
            with self.assertRaises(guarded.GuardedError):
                self.read()

    def test_group_or_other_writable_target_and_parent_are_rejected(self):
        for path, mode in ((self.target, 0o664), (self.target, 0o646),
                           (self.directory, 0o775), (self.etc, 0o777)):
            with self.subTest(path=path, mode=mode):
                previous = path.stat().st_mode & 0o777
                path.chmod(mode)
                try:
                    with self.assertRaises(guarded.GuardedError):
                        self.read()
                finally:
                    path.chmod(previous)

    def test_dangling_loop_escape_and_nonregular_targets_are_rejected(self):
        for destination in ('missing.conf', 'snapraid.conf', '../../escape.conf', 'snapraid'):
            with self.subTest(destination=destination):
                self.alias.unlink()
                self.alias.symlink_to(destination)
                with self.assertRaises((guarded.GuardedError, OSError)):
                    self.read()

    def test_private_registration_reader_still_refuses_symlinks(self):
        with self.assertRaises(OSError):
            guarded.private_file(self.alias, private=True)
