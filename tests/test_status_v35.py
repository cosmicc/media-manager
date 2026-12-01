"""Filesystem grouping evidence and bounded thirty-day dashboard activity."""
import logging
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from status_report import (ACTIVITY_WINDOW_SECONDS, StatusHistory, check_drive,
                           history_data, probe_drive)


class DriveIdentityTests(unittest.TestCase):
    """Grouping metadata never changes scoped probe authorization or failures."""

    def test_same_filesystem_directories_share_observed_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            child = root / "folder"
            child.mkdir()
            first, second = probe_drive(root), check_drive(child, True, child)
            self.assertEqual(first["filesystem_id"], str(os.stat(root).st_dev))
            self.assertEqual(second["filesystem_id"], first["filesystem_id"])
            self.assertTrue(second["delete_confirmed"])
            self.assertEqual(list(child.iterdir()), [])

    def test_failed_alias_check_preserves_identity_and_does_not_write(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            one, other = root / "one", root / "other"
            one.mkdir()
            other.mkdir()
            data = check_drive(one, True, other)
            self.assertFalse(data["ok"])
            self.assertEqual(data["filesystem_id"], str(os.stat(one).st_dev))
            self.assertIn("does not match", data["detail"])
            self.assertEqual(list(one.iterdir()), [])
            self.assertEqual(list(other.iterdir()), [])

    def test_unreadable_directory_is_not_given_an_invented_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            data = check_drive(Path(directory) / "missing")
            self.assertFalse(data["ok"])
            self.assertNotIn("filesystem_id", data)

    def test_failed_write_retains_identity_without_losing_payload_safety(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            payload = root / "movie.mkv"
            payload.write_bytes(b"preserved")
            with patch("status_report.os.fsync", side_effect=OSError("fixture failure")):
                with self.assertRaises(OSError) as caught:
                    probe_drive(root, True, root)
            self.assertEqual(caught.exception.filesystem_id, str(os.stat(root).st_dev))
            self.assertEqual(list(root.iterdir()), [payload])
            self.assertEqual(payload.read_bytes(), b"preserved")


class RecentActivityTests(unittest.TestCase):
    """Age expiry affects dashboard activity without rewriting audit or metrics."""

    def test_read_window_includes_boundary_excludes_old_and_future_without_writing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            now = time.time()
            handler = StatusHistory(path)
            now = time.time()
            for at, name in ((now - ACTIVITY_WINDOW_SECONDS - .01, "expired"),
                             (now - ACTIVITY_WINDOW_SECONDS, "boundary"),
                             (now, "current"), (now + 1, "future")):
                handler.database.execute("INSERT INTO activity VALUES (?, 'Validated', ?)",
                                         (at, f"ACCEPT completed name='{name}'"))
            handler.database.commit()
            handler.close()
            before = path.read_bytes()
            data = history_data(path, now)
            self.assertEqual([row["name"] for row in data["activity"]], ["current", "boundary"])
            self.assertEqual(history_data(path, now + ACTIVITY_WINDOW_SECONDS + 2)["activity"], [])
            self.assertEqual(path.read_bytes(), before)

    def test_startup_and_periodic_pruning_preserve_unrelated_history(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            now = time.time()
            handler = StatusHistory(path)
            handler.database.execute("INSERT INTO activity VALUES (?, 'Validated', 'expired')",
                                     (now - ACTIVITY_WINDOW_SECONDS - 1,))
            handler.database.execute("INSERT INTO events VALUES (?, 'cleaned')", (now,))
            handler.database.execute("INSERT INTO issues VALUES (?, 'WARNING', 'keep warning')", (now,))
            handler.database.commit()
            handler.close()
            with patch("status_report.time.time", return_value=now):
                reopened = StatusHistory(path)
            self.assertEqual(reopened.database.execute("SELECT count(*) FROM activity").fetchone()[0], 0)
            reopened.database.execute("INSERT INTO activity VALUES (?, 'Validated', 'expired again')",
                                      (now - ACTIVITY_WINDOW_SECONDS - 1,))
            reopened.database.commit()
            reopened.handle(logging.makeLogRecord({"msg": "STATUS pending_deletion=0", "levelno": logging.INFO, "created": now}))
            self.assertEqual(reopened.database.execute("SELECT count(*) FROM activity").fetchone()[0], 0)
            self.assertEqual(reopened.database.execute("SELECT count(*) FROM events").fetchone()[0], 1)
            self.assertEqual(reopened.database.execute("SELECT count(*) FROM issues").fetchone()[0], 1)
            reopened.close()
