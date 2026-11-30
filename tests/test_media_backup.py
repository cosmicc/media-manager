#!/usr/bin/env python3
import os, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
import media_backup as m


class Capacity(unittest.TestCase):
    def test_reserve(self):
        self.assertTrue(m.fits(60, 35, 25, 50, 1))
        self.assertFalse(m.fits(60, 35, 0, 50, 1))
        self.assertTrue(m.fits(50, 40, 40, 50, 1))
        self.assertFalse(m.fits(50, 50, 50, 50, 1))

    def test_no_eviction_even_for_movies(self):
        b = m.Mirror.__new__(m.Mirror)
        b.root = Path(".")
        b.reserve = 50 * m.GIB
        b.scratch = m.GIB
        e = m.Entry(10 * m.GIB, 0, 10 * m.GIB, 1, 1, 1, 0)
        b.dst = {"movies": {}, "tv_shows": {Path("Z"): e, Path("A"): e}}
        with patch.object(m, "free_bytes", return_value=55 * m.GIB):
            self.assertFalse(b.capacity("tv_shows", Path("new"), e))
            self.assertFalse(b.capacity("movies", Path("new"), e))
        self.assertEqual(set(b.dst["tv_shows"]), {Path("Z"), Path("A")})

    def test_below_reserve(self):
        self.assertTrue(m.fits(20, 5, 10, 50, 1))
        self.assertTrue(m.fits(20, 5, 5, 50, 1))
        self.assertFalse(m.fits(20, 5, 0, 50, 1))
        self.assertFalse(m.fits(20, 19.5, 30, 50, 1))

    def test_rsync_timestamp(self):
        a = m.Entry(10, 123000000001, 1, 1, 1, 1, 0)
        b = m.Entry(10, 123000000000, 1, 1, 1, 1, 0)
        self.assertTrue(a.matches(b))


class Copy(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.prev = Path.cwd()
        os.chdir(self.tmp.name)
        self.b = m.Mirror.__new__(m.Mirror)
        b = self.b
        b.c = dict(m.DEFAULT, verify_new_files=True)
        b.root = Path("backup")
        b.stage = b.root / ".staging"
        b.stage.mkdir(parents=True)
        (b.root / "movies").mkdir()
        (b.root / "tv_shows").mkdir()
        b.dev = b.root.stat().st_dev
        b.guard = lambda: None
        b.reserve = 1
        b.scratch = 1
        b.stats = m.collections.Counter()
        b.paths = {"movies": Path(self.tmp.name) / "source"}
        b.paths["movies"].mkdir()
        b.dst = {"movies": {}, "tv_shows": {}}
        self.src = b.paths["movies"] / "m.mkv"
        self.dst = b.root / "movies" / "m.mkv"
        self.src.write_bytes(b"new file")
        self.dst.write_bytes(b"old file")
        b.dst["movies"][Path("m.mkv")] = m.Entry.from_stat(self.dst.stat())
        self.e = m.Entry.from_stat(self.src.stat())

    def tearDown(self):
        os.chdir(self.prev)
        self.tmp.cleanup()

    def test_atomic_replace(self):
        with patch.object(m, "check_sources"):
            self.b.copy("movies", Path("m.mkv"), self.e)
        self.assertEqual(self.dst.read_bytes(), b"new file")
        self.assertEqual(list(self.b.stage.iterdir()), [])

    def test_failed_checksum_keeps_old(self):
        with patch.object(m, "check_sources"), patch.object(
            m, "digest", return_value=b"wrong"
        ):
            with self.assertRaises(m.BackupError):
                self.b.copy("movies", Path("m.mkv"), self.e)
        self.assertEqual(self.dst.read_bytes(), b"old file")
        self.assertEqual(list(self.b.stage.iterdir()), [])

    def test_source_changed_keeps_old(self):
        self.src.write_bytes(b"changed again")
        with self.assertRaises(m.BackupError):
            self.b.copy("movies", Path("m.mkv"), self.e)
        self.assertEqual(self.dst.read_bytes(), b"old file")

    def test_symlink_rejected(self):
        (self.b.paths["movies"] / "link").symlink_to(self.src)
        with self.assertRaises(m.BackupError):
            m.inventory(self.b.paths["movies"])


class Legacy(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.prev = Path.cwd()
        self.root = Path(self.tmp.name)
        os.chdir(self.root)
        self.source = self.root / "source"
        self.mount = self.root / "usb"
        self.mount.mkdir()
        self.source.mkdir()
        for k in m.CATEGORIES:
            (self.source / k).mkdir()
            (self.mount / k).mkdir()
        self.c = dict(
            m.DEFAULT,
            backup_mount=str(self.mount),
            backup_uuid="abc",
            required_mounts={},
        )
        self.paths = {k: self.source / k for k in m.CATEGORIES}
        self.mi = {"uuid": "abc", "source": "/dev/fake", "fstype": "ext4"}

    def tearDown(self):
        os.chdir(self.prev)
        self.tmp.cleanup()

    def test_movie_block_prevents_tv_and_preserves_stale(self):
        os.chdir(self.mount)
        b = m.Mirror.__new__(m.Mirror)
        b.c = dict(self.c, delete_stale=False)
        b.plan = False
        b.paths = self.paths
        b.root = Path(".")
        b.meta = Path(m.META_NAME)
        b.stage = b.meta / "staging"
        b.stage.mkdir(parents=True)
        b.dev = self.mount.stat().st_dev
        b.guard = lambda: None
        b.reserve = 50 * m.GIB
        b.scratch = m.GIB
        b.stats = m.collections.Counter()
        b.skipped = []
        b.blocked_movies = []
        b.src = {}
        b.dst = {}
        b.sdirs = {}
        b.ddirs = {}
        b.upgrades = {}
        b.deleted = []
        b.evicted = []
        b.allow_large_delete = False
        (self.paths["movies"] / "new").write_bytes(b"movie")
        (self.paths["tv_shows"] / "new").write_bytes(b"tv")
        (self.mount / "movies" / "old").write_bytes(b"old")
        (self.mount / "tv_shows" / "old").write_bytes(b"old tv")
        with patch.object(m, "check_sources"), patch.object(
            m, "free_bytes", return_value=10 * m.GIB
        ):
            with self.assertRaisesRegex(m.BackupError, "Movie coverage incomplete"):
                b.sync()
        self.assertEqual(len(b.blocked_movies), 1)
        self.assertFalse((self.mount / "tv_shows" / "new").exists())
        self.assertEqual((self.mount / "movies" / "old").read_bytes(), b"old")
        self.assertEqual((self.mount / "tv_shows" / "old").read_bytes(), b"old tv")


class Cleanup(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.prev = Path.cwd()
        self.root = Path(self.tmp.name)
        self.usb = self.root / "usb"
        self.usb.mkdir()
        os.chdir(self.usb)
        b = m.Mirror.__new__(m.Mirror)
        self.b = b
        b.c = dict(m.DEFAULT, max_stale_percent=100)
        b.plan = False
        b.root = Path(".")
        b.meta = Path(m.META_NAME)
        b.stage = b.meta / "staging"
        b.stage.mkdir(parents=True)
        b.dev = self.usb.stat().st_dev
        b.guard = lambda: None
        b.reserve = 50 * m.GIB
        b.scratch = m.GIB
        b.stats = m.collections.Counter()
        b.skipped = []
        b.blocked_movies = []
        b.src = {}
        b.dst = {}
        b.sdirs = {}
        b.ddirs = {}
        b.upgrades = {}
        b.deleted = []
        b.evicted = []
        b.allow_large_delete = False
        b.paths = {k: self.root / "source" / k for k in m.CATEGORIES}
        for k in m.CATEGORIES:
            b.paths[k].mkdir(parents=True)
            (self.usb / k).mkdir()
            (b.paths[k] / "keep").write_bytes(b"keep")
            (self.usb / k / "keep").write_bytes(b"keep")
            (self.usb / k / "obsolete").mkdir()
            (self.usb / k / "obsolete" / "old").write_bytes(b"old")

    def tearDown(self):
        os.chdir(self.prev)
        self.tmp.cleanup()

    def test_cleanup_both_trees_before_copy(self):
        with patch.object(m, "check_sources"):
            self.b.scan()
            self.b.cleanup()
        for k in m.CATEGORIES:
            self.assertFalse((self.usb / k / "obsolete").exists())
            self.assertTrue((self.usb / k / "keep").exists())
            self.assertTrue((self.b.paths[k] / "keep").exists())
        self.assertEqual(len(self.b.deleted), 2)

    def test_mass_deletion_guard_prevents_all_deletions(self):
        self.b.c["max_stale_percent"] = 15
        with patch.object(m, "check_sources"):
            self.b.scan()
            with self.assertRaisesRegex(m.BackupError, "safety threshold"):
                self.b.cleanup()
        self.assertEqual(len(self.b.deleted), 0)
        self.assertTrue((self.usb / "movies/obsolete/old").exists())
        self.assertTrue((self.usb / "tv_shows/obsolete/old").exists())

    def test_override_threshold(self):
        self.b.c["max_stale_percent"] = 15
        self.b.allow_large_delete = True
        with patch.object(m, "check_sources"):
            self.b.scan()
            self.b.cleanup()
        self.assertEqual(len(self.b.deleted), 2)

    def test_source_changes_before_cleanup(self):
        with patch.object(m, "check_sources"):
            self.b.scan()
            (self.b.paths["movies"] / "new").write_bytes(b"new")
            with self.assertRaisesRegex(m.BackupError, "source changed"):
                self.b.cleanup()
        self.assertEqual(len(self.b.deleted), 0)

    def test_source_reappeared(self):
        with patch.object(m, "check_sources"):
            self.b.scan()
            (self.b.paths["movies"] / "obsolete").mkdir()
            (self.b.paths["movies"] / "obsolete/old").write_bytes(b"new")
            with self.assertRaisesRegex(m.BackupError, "reappeared"):
                self.b.delete_file("movies", Path("obsolete/old"))
        self.assertTrue((self.usb / "movies/obsolete/old").exists())

    def test_preview_never_deletes(self):
        self.b.plan = True
        with patch.object(m, "check_sources"):
            self.b.sync()
        self.assertTrue((self.usb / "movies/obsolete/old").exists())
        self.assertEqual(len(self.b.deleted), 0)

    def test_tv_eviction_opt_in(self):
        self.b.c["allow_tv_eviction_for_movies"] = True
        with patch.object(m, "check_sources"):
            self.b.scan()
            self.b.delete_file("tv_shows", Path("keep"), eviction=True)
        self.assertFalse((self.usb / "tv_shows/keep").exists())
        self.assertTrue((self.b.paths["tv_shows"] / "keep").exists())
        self.assertEqual(len(self.b.evicted), 1)

    def test_tv_eviction_cannot_delete_movies(self):
        self.b.c["allow_tv_eviction_for_movies"] = True
        with patch.object(m, "check_sources"):
            self.b.scan()
            with self.assertRaises(m.BackupError):
                self.b.delete_file("movies", Path("keep"), eviction=True)
        self.assertTrue((self.usb / "movies/keep").exists())

    def test_branch_mismatch_fails(self):
        pool = self.root / "pool"
        pool.mkdir()
        c = dict(
            self.b.c,
            mergerfs_pool=str(pool),
            source_mounts={
                "movies": {
                    "mount": {"fstype": "fuse.mergerfs"},
                    "realpath": str(self.b.paths["movies"]),
                }
            },
            required_mounts={str(self.root / "branchA"): {}},
        )
        (self.root / "branchB").mkdir()
        with patch.object(
            m, "mount_info", return_value={"fstype": "fuse.mergerfs"}
        ), patch.object(
            m.os, "getxattr", return_value=str(self.root / "branchB").encode()
        ):
            with self.assertRaisesRegex(m.BackupError, "branches differ"):
                m.check_branches(c)

    def test_upgrade_candidates(self):
        p = Path("Film (2000)/Film [1080p].mkv")
        q = Path("Film (2000)/Film [720p].mkv")
        self.assertEqual(m.upgrade_pairs("movies", {p: None}, {q: None}), {p: q})
        p = Path("Show/Season 1/Show - S01E02 [1080p].mkv")
        q = Path("Show/Season 1/Show - S01E02 [720p].mkv")
        self.assertEqual(m.upgrade_pairs("tv_shows", {p: None}, {q: None}), {p: q})
        self.assertEqual(
            m.upgrade_pairs(
                "tv_shows",
                {p: None},
                {q: None, Path("Show/Season 1/Show - S01E02 [SD].avi"): None},
            ),
            {},
        )
