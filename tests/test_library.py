"""Disposable OMV roots, simulated Arr v3 and real safety/registration boundaries."""

import base64
from collections import Counter
from datetime import datetime
import fcntl
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from library_arr import Arr, Index, MOVIE, TV, episode_numbers
from library_files import (
    File,
    WEEK,
    capture,
    discover,
    playback,
    purge,
    signature,
)
from library_repair import repair
import library_service as service
import maintenance
from scripts.library_install import application

MOV = "Example Film (2024)"
SHOW = "Example Show (2024)"
MAIN = MOV + "/Example Film (2024) - 1080p.mkv"
EP1 = SHOW + "/Season 01/Example Show - S01E01.mkv"
EP2 = SHOW + "/Season 01/Example Show - S01E02.mkv"
SETTINGS = dict(url="https://example.invalid", root="/video", key="fixture", profile=1)


class API(Arr):
    """Stateful fake with realistic missing episodes and explicit command tracking."""

    def __init__(self, kind):
        super().__init__(kind, SETTINGS)
        self.sent = []
        self.busy = []
        self.title = {
            "id": 1,
            self.external: 23,
            "title": "Example Film" if kind == MOVIE else "Example Show",
            "path": "/video/" + (MOV if kind == MOVIE else SHOW),
            "year": 2024,
            "monitored": True,
        }
        if kind == MOVIE:
            self.title.update(
                movieFile={"id": 2, "path": "/video/" + MAIN}, hasFile=True
            )
        self.episodes = [
            dict(
                id=n,
                seriesId=1,
                episodeFileId=n if n < 3 else 0,
                episodeNumber=n,
                seasonNumber=1,
                monitored=True,
            )
            for n in (1, 2, 3)
        ]
        self.videos = [
            {"id": 1, "path": "/video/" + EP1},
            {"id": 2, "path": "/video/" + EP2},
        ]

    def request(self, route, body=None, **params):
        if body is not None:
            self.sent.append((route, body))
            return {"id": 9, **body}
        return {
            "rootfolder": [{"path": "/video"}],
            "qualityprofile": [{"id": 1, "name": "HD"}],
            self.route: [self.title],
            self.route + "/1": self.title,
            "episode": self.episodes,
            "episodefile": self.videos,
            "queue": {"records": self.busy, "totalRecords": len(self.busy)},
            self.route
            + "/lookup": [{"title": "New Film", "year": 2020, self.external: 42}],
            "command/9": {"id": 9, "status": "completed"},
        }[route]


class LibraryTests(unittest.TestCase):
    """Test real directory walks, quarantine and planner decisions."""

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.base = Path(t.name)
        self.roots = {k: self.base / k for k in (MOVIE, TV)}
        for r in self.roots.values():
            r.mkdir()
        self.state = self.base / "state"
        self.state.mkdir()
        (self.state / "receipts").mkdir()
        self.apps = {k: API(k) for k in self.roots}
        self.db = Mock()
        self.db.cache.return_value = {}
        flow = Mock()
        flow.diff.return_value = {
            "limits": {"removed": 100},
            "max_percent": 5,
            "counts": Counter(equal=10000),
        }
        for m in (
            patch.object(service, "STATE", self.state),
            patch.object(service, "SETUP_LOCK", self.base / "setup.lock"),
            patch.object(service, "verify_sources", return_value=self.roots),
            patch.object(service, "Arr", side_effect=lambda kind, _: self.apps[kind]),
            patch.object(service, "clock", return_value=datetime(2026, 12, 13, 7)),
            patch("library_files.AGE", -10),
            patch.object(service, "playback", return_value="passed"),
        ):
            m.start()
            self.addCleanup(m.stop)
        self.worker = service.Worker(
            {"decoder_user": "nobody", "apps": self.apps}, self.db, flow, ()
        )
        self.main = self.put(MAIN)
        self.put(EP1, TV)
        self.put(EP2, TV)

    def put(self, name, kind=MOVIE):
        file = self.roots[kind] / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(b"fixture")
        return File(kind, name, signature(file.stat()))

    def test_inventory_only_is_read_only_and_publishes_all_tables(self):
        self.put(MOV + "/poster.jpg")
        self.put(MOV + "/movie.srt")
        self.put(MOV + "/Example Film (2024) - 720p.mp4")
        self.put(MOV + "/Example Film (2024) - Final Cut.mkv")
        self.put(SHOW + "/Season 1/Example Show - S01E01E02.mkv", TV)
        self.put("New Film (2020)/New Film.mkv")
        report = self.worker.scan(True)
        self.assertEqual(
            (report["duplicate"], report["sidecar"], report["registrations"]), (2, 1, 1)
        )
        self.assertEqual(report["missing_episodes"], 1)
        self.assertEqual(report["subtitles"], 1)
        self.assertFalse(any(a.sent for a in self.apps.values()))
        self.assertFalse((self.base / ".media-manager-quarantine").exists())
        self.assertEqual(len(self.db.publish.call_args.args[0]["file_episodes"]), 4)
        self.assertEqual(maintenance.library_status(report), report)

    def test_installer_pause_flushes_partial_playback_batch_and_reuses_checks(self):
        """Pause before the next file, keep the slot due and reuse checked identities."""
        checked = {}
        def save(rows):
            for kind, path, token, result, now in rows:
                checked[kind, path] = (token, result, now)

        self.db.checkpoint.side_effect = save
        with service.SETUP_LOCK.open("wb") as setup:
            def request_setup(*args):
                fcntl.flock(setup, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return "passed"

            service.playback.side_effect = request_setup
            with self.assertRaisesRegex(service.Pause, service.SETUP_REASON):
                self.worker.scan(False)
            self.assertEqual(len(checked), 1)
            self.db.publish.assert_not_called()
            self.worker.workflow.writer_lock.assert_not_called()
        service.playback.side_effect = None
        self.db.cache.return_value = dict(checked)
        self.worker.scan(False)
        self.assertEqual(service.playback.call_count, 3)
        self.db.publish.assert_called_once()

    def test_read_only_passes_never_request_writer_access(self):
        """An enabled pass containing only review items remains read-only too."""
        self.put("Unknown/unidentified.mkv")
        for preview in (True, False):
            self.worker.scan(preview)
        self.worker.workflow.writer_lock.assert_not_called()
        self.worker.workflow.status.assert_not_called()
        self.worker.workflow.diff.assert_not_called()

    def test_handoff_failure_after_playback_prevents_cleanup_and_publication(self):
        """Both inventories finish before the change phase can take exclusive access."""
        self.put(MOV + "/poster.jpg")

        def blocked():
            self.assertEqual(service.playback.call_count, 3)
            self.worker.workflow.diff.assert_not_called()
            raise service.Pause("Busy")

        self.worker.workflow.writer_lock.side_effect = blocked
        with self.assertRaises(service.Pause):
            self.worker.scan(False)
        self.db.checkpoint.assert_called()
        self.db.publish.assert_not_called()
        self.db.record.assert_not_called()
        self.assertTrue((self.roots[MOVIE] / MOV / "poster.jpg").exists())
        self.assertFalse(any(api.sent for api in self.apps.values()))

    def test_cleanup_preserves_edition_subtitles_and_ambiguous_files(self):
        for name in ["poster.jpg", "sample.mkv", "Example Film (2024) - 720p.mp4"]:
            self.put(MOV + "/" + name)
        protected = [
            "movie.srt",
            "movie.idx",
            "movie.sub",
            "Example Film (2024) - Extended Cut.mkv",
            "Example Film (2024) - Disc 2.mkv",
            "other.mkv",
            "system.db",
        ]
        for name in protected:
            self.put(MOV + "/" + name)
        report = self.worker.scan(False)
        self.assertEqual(report["moved"], 3)
        self.assertTrue(all((self.roots[MOVIE] / MOV / n).exists() for n in protected))
        self.assertTrue((self.roots[MOVIE] / MAIN).exists())
        self.assertFalse(self.apps[MOVIE].sent)
        self.assertEqual(len(list((self.state / "receipts").iterdir())), 3)

    def test_empty_season_requires_managed_parent_and_unchanged_directory(self):
        folder = self.roots[TV] / SHOW / "Season 09"
        folder.mkdir()
        protected = self.roots[TV] / "Unregistered" / "Season 01"
        protected.mkdir(parents=True)
        self.assertEqual(self.worker.scan(True)["empty"], 1)
        self.assertTrue(folder.exists())
        self.assertEqual(self.worker.scan(False)["pruned"], 1)
        self.assertFalse(folder.exists())
        self.assertTrue(protected.exists())

    def test_partial_episode_coverage_and_range_are_never_removed(self):
        duplicate = self.put(SHOW + "/Season 1/Example Show - S01E01E02.mkv", TV)
        partial = self.put(SHOW + "/Season 1/Example Show - S01E02E03.mkv", TV)
        ambiguous = self.put(SHOW + "/Season 1/Example Show - S01E01-E03.mkv", TV)
        self.worker.scan(False)
        self.assertFalse((self.roots[TV] / duplicate.path).exists())
        for f in (partial, ambiguous):
            self.assertTrue((self.roots[TV] / f.path).exists())
        self.assertFalse(episode_numbers("Show - S01E01.E02"))
        self.assertEqual(episode_numbers("Show - 1x02"), {(1, 2)})
        self.assertEqual(episode_numbers("Show - S01E02E03"), {(1, 2), (1, 3)})

    def test_queued_titles_and_unknown_playback_protect_keepers_and_extras(self):
        self.apps[MOVIE].busy = [{"movieId": 1}]
        self.put(MOV + "/poster.jpg")
        self.put(SHOW + "/trailer.mp4", TV)
        service.playback.return_value = "unknown"
        self.assertEqual(self.worker.scan(False).get("moved", 0), 0)
        self.db.record.assert_not_called()

    def test_second_inventory_failure_prevents_all_cleanup(self):
        self.put(MOV + "/poster.jpg")
        self.apps[TV].available = Mock(side_effect=TimeoutError)
        with self.assertRaises(TimeoutError):
            self.worker.scan(False)
        self.db.record.assert_not_called()
        self.db.publish.assert_not_called()

    def test_changed_arr_file_rejected(self):
        index = Index(self.apps[MOVIE], lambda: None)
        self.apps[MOVIE].title["movieFile"]["id"] = 73
        with self.assertRaises(ValueError):
            index.fresh(1)

    def test_only_damaged_file_gets_rescan_then_targeted_search(self):
        service.playback.side_effect = lambda _, item, *args: (
            "damaged" if item.path == MAIN else "passed"
        )
        self.worker.scan(False)
        api = self.apps[MOVIE]
        self.assertEqual(api.sent, [("command", {"name": "RescanMovie", "movieId": 1})])
        api.title.update(hasFile=False, movieFile=None)
        self.worker.repairs()
        self.worker.repairs()
        self.assertEqual(
            api.sent[-1], ("command", {"name": "MoviesSearch", "movieIds": [1]})
        )
        self.assertEqual(len(api.sent), 2)
        self.assertFalse(self.apps[TV].sent)
        self.put(MAIN)
        api.title.update(hasFile=True, movieFile={"id": 8, "path": "/video/" + MAIN})
        with patch("library_repair.playback", return_value="passed"):
            self.worker.repairs()
        self.assertEqual(self.worker.receipts[0]["repair"], "verified")

    def test_partial_tv_search_respects_existing_files_and_monitoring(self):
        api = self.apps[TV]
        row = dict(
            repair="inspected",
            title_id=1,
            external=23,
            folder=SHOW,
            episodes=[1, 2, 3],
            file_id=99,
        )
        api.episodes[1].update(monitored=False, episodeFileId=0)
        repair(api, row, self.roots[TV], "nobody", (), Mock())
        self.assertEqual(
            api.sent, [("command", {"name": "EpisodeSearch", "episodeIds": [3]})]
        )

    def test_unmonitored_damage_is_never_searched(self):
        api = self.apps[MOVIE]
        api.title.update(hasFile=False, movieFile=None, monitored=False)
        row = dict(repair="inspected", title_id=1, external=23, folder=MOV, episodes=[])
        repair(api, row, self.roots[MOVIE], "nobody", (), Mock())
        self.assertFalse(api.sent)
        self.assertEqual(row["repair"], "unmonitored")

    def test_registration_reuses_directory_without_missing_search(self):
        self.put("New Film (2020)/New Film.mkv")
        self.worker.scan(False)
        add, rescan = self.apps[MOVIE].sent
        self.assertEqual(add[1]["path"], "/video/New Film (2020)")
        self.assertEqual(add[1]["qualityProfileId"], 1)
        self.assertEqual(add[1]["addOptions"], {"searchForMovie": False})
        self.assertEqual(rescan[1], {"name": "RescanMovie", "movieId": 9})

    def test_capture_preserves_replacements_no_follow_and_no_overwrite(self):
        root = self.roots[MOVIE]
        token = "a" * 32
        (root / MAIN).unlink()
        (root / MAIN).symlink_to(self.roots[TV] / EP1)
        with self.assertRaises(OSError):
            capture(root, self.main, token)
        self.assertEqual(list(discover(MOVIE, root, lambda: None)), [])
        (root / MAIN).unlink()
        new = self.put(MAIN)
        with self.assertRaises(ValueError):
            capture(root, self.main, token)
        capture(root, new, token)
        newer = self.put(MAIN)
        with self.assertRaises(FileExistsError):
            capture(root, newer, token)
        self.assertTrue((root / MAIN).exists())

    def test_purge_needs_age_identity_and_verified_replacement(self):
        root = self.roots[MOVIE]
        token = "f" * 32
        version = capture(root, self.main, token)
        row = dict(id=token, time=time.time(), captured=version)
        with self.assertRaises(ValueError):
            purge(root, row)
        row.update(time=time.time() - WEEK - 1, repair="waiting")
        with self.assertRaises(ValueError):
            purge(root, row)
        row.update(repair="verified", captured=[0] * 5)
        with self.assertRaises(ValueError):
            purge(root, row)
        row["captured"] = version
        self.assertGreaterEqual(purge(root, row), 0)
        self.assertFalse((self.base / ".media-manager-quarantine" / token).exists())

    def test_decoder_never_treats_timeout_or_mixed_errors_as_corruption(self):
        for codes, expected in [
            (["invalid", "invalid"], "damaged"),
            (["invalid", "passed"], "unknown"),
            (["unknown"], "unknown"),
        ]:
            with patch("library_files.sample", side_effect=codes):
                self.assertEqual(
                    playback(self.roots[MOVIE], self.main, "nobody", ()), expected
                )

    def test_distinct_series_episodes_and_alternate_titles_are_held(self):
        self.put(SHOW + "/Season 1/Other Title - S01E01.mkv", TV)
        self.put(MOV + "/Example Film (2024) - Director's Cut.mkv")
        self.put(MOV + "/Example Film (2024) {edition-IMAX}.mkv")
        report = self.worker.scan(False)
        self.assertEqual(report["moved"], 0)
        self.assertEqual(report["review"], 1)

    def test_whole_duplicate_season_and_movie_directory(self):
        self.apps[TV].episodes.pop()
        for n in [1, 2]:
            self.put(SHOW + f"/Season 1/Example Show - S01E0{n}.mkv", TV)
        self.put("Example.Film.2024/Example.Film.2024.720p.mkv")
        report = self.worker.scan(False)
        self.assertEqual(report["duplicate_seasons"], 1)
        self.assertEqual(report["moved"], 3)
        self.assertFalse((self.roots[MOVIE] / "Example.Film.2024").exists())
        self.assertFalse((self.roots[TV] / SHOW / "Season 1").exists())

    def test_lost_command_ack_does_not_repeat_search(self):
        api = self.apps[MOVIE]
        api.title.update(hasFile=False, movieFile=None)
        row = dict(repair="inspected", title_id=1, external=23, folder=MOV, episodes=[])
        with patch.object(api, "command", side_effect=TimeoutError) as submit:
            with self.assertRaises(TimeoutError):
                repair(api, row, self.roots[MOVIE], "nobody", (), Mock())
            self.assertEqual(row["repair"], "uncertain")
            repair(api, row, self.roots[MOVIE], "nobody", (), Mock())
            submit.assert_called_once()

    def test_checkpoint_reuse_on_unchanged_files(self):
        self.worker.scan(True)
        cache = {
            (k, p): (token, result, stamp)
            for call in self.db.checkpoint.call_args_list
            for k, p, token, result, stamp in call.args[0]
        }
        # The checkpoint batch can be cleared only after the driver has returned.
        self.assertEqual(len(cache), 3)
        self.db.cache.return_value = cache
        service.playback.reset_mock()
        self.worker.scan(True)
        service.playback.assert_not_called()
        self.assertTrue(
            service.due(self.main, cache[self.main.key], time.time() + 90 * 86400)
        )

    def test_postgres_session_loss_blocks_capture(self):
        self.put(MOV + "/poster.jpg")
        self.db.ping.side_effect = ConnectionError
        with self.assertRaises(ConnectionError):
            self.worker.scan(False)
        self.assertTrue((self.roots[MOVIE] / MOV / "poster.jpg").exists())


class Contracts(unittest.TestCase):
    def test_sunday_eastern_week_and_drain(self):
        self.assertEqual(service.slot(datetime(2026, 12, 13, 5, 59)), "2026-12-06")
        self.assertEqual(service.slot(datetime(2026, 12, 13, 6)), "2026-12-13")
        self.assertEqual(service.slot(datetime(2026, 12, 14, 10)), "2026-12-13")
        with patch.object(service, "clock", return_value=datetime(2026, 12, 14, 1, 41)):
            with self.assertRaises(service.Pause):
                service.check_window()

    def test_count_and_percentage_guards(self):
        gate = dict(
            counts=Counter(equal=990, removed=9, updated=1),
            max_percent=5,
            limits={"removed": 100},
        )
        self.assertEqual(service.budget(gate), 39)
        gate["counts"].update(equal=100000, removed=90)
        self.assertEqual(service.budget(gate), 1)
        gate["counts"]["removed"] = 100
        self.assertEqual(service.budget(gate), 0)

    def test_bounded_nonce_status_does_not_touch_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "maintenance.json"
            marker.write_text("unchanged")
            data = dict(
                mode="preview", movies=2, tv_episodes=3, updated=4, media_files=5
            )

            def send(value):
                text = base64.urlsafe_b64encode(json.dumps(value).encode()).decode()
                return maintenance.agent_request(
                    "library_status:" + text + " " + "b" * 32, status_file=marker
                )

            self.assertTrue(send(data)["library"])
            for bad in (
                dict(data, path="/private"),
                dict(data, movies=-1),
                dict(data, updated=True),
            ):
                with self.assertRaises(maintenance.MaintenanceError):
                    send(bad)
            self.assertEqual(maintenance.read_library_status(marker), data)
            self.assertEqual(marker.read_text(), "unchanged")

    def test_profile_number_and_private_key(self):
        installer = Mock()
        installer.question.side_effect = ["https://example.invalid", "1", "2"]
        with patch(
            "scripts.library_install.secret", return_value="fixture"
        ), patch.object(
            Arr,
            "request",
            side_effect=[
                [{"path": "/movies"}],
                [dict(id=7, name="HD"), dict(id=12, name="UHD")],
            ],
        ):
            self.assertEqual(application(installer, MOVIE)["profile"], 12)
        self.assertNotIn("fixture", str(installer.output.call_args_list))
