"""Cached array reporting uses real host journals without hardware or job actions."""
import base64
import json
import unittest
from unittest.mock import patch

from maintenance import (MaintenanceError, RemoteCoordinator, SnapraidStatus, agent_request,
                         array_snapshot, integrity_history, read_maintenance, validate_array_status)
from test_maintenance_remote import RemoteMaintenanceTests


class ArrayProjectionTests(unittest.TestCase):
    """Privacy, unknown readings and independently retained historical outcomes."""

    def test_bad_positions_require_complete_noncontradictory_status(self):
        healthy = "No sync is in progress.\nNo error detected."
        bad = "DANGER! In the array there are 3 errors!\nThey are at blocks: 0-1 4"
        for text, complete, expected in (
            (healthy, True, 0), (bad, True, 3), (healthy, False, None),
            (healthy + "\n" + bad, True, None), ("No error detected.", True, None),
            (bad.replace("0-1 4", "0-1 1"), True, None),
            (bad.replace("0-1 4", "0-1 4 and 2 more..."), True, None),
            (bad.replace("0-1 4", "0-4294967296"), True, None),
            ("", True, None),
        ):
            with self.subTest(text=text, complete=complete):
                self.assertEqual(SnapraidStatus(text, complete=complete).bad_position_count(), expected)

    def test_integrity_history_distinguishes_verified_repair_and_operator_clearance(self):
        records = [
            dict(id='1'*32, at=10, stage='verified', positions=[0, 2], role='data1', repaired=2,
                 verified_at=20, remaining=0, scrub_errors={'data': 2, 'file': 0, 'io': 0},
                 identity='/dev/private', reason='/path/to/raw.log'),
            dict(id='2'*32, at=30, stage='resolved', bad_position_count=48, resolved_at=40,
                 unrecoverable_errors=1, role='/dev/sda'),
            dict(id='3'*32, at=50, stage='verifying', repair_failed=True, fix_recovered=1,
                 bad_positions_after_scrub=1, verification_errors={'data': 1}),
        ]
        history = array_snapshot({}, history=integrity_history(records))['integrity_history']
        self.assertEqual(history, [
            dict(id='3'*32, at=50, outcome='unverified', recovered=1, remaining=1, verify_data=1),
            dict(id='2'*32, at=30, outcome='resolved', bad_positions=48, unrecoverable=1, resolved_at=40),
            dict(id='1'*32, at=10, outcome='repaired', bad_positions=2, role='data1', recovered=2,
                 remaining=0, data=2, file=0, io=0, fixed_at=20),
        ])

    def test_integrity_history_rejects_private_duplicate_and_impossible_values(self):
        state = array_snapshot({})
        row = dict(id='a'*32, at=15, outcome='skipped')
        for history in ([row, row], [{**row, 'role': '/dev/sda'}], [{**row, 'fixed_at': 16}],
                        [{**row, 'bad_positions': True}], [{**row, 'reason': 'raw/private'}],
                        [row, {**row, 'id': 'b'*32, 'at': 20}]):
            with self.subTest(history=history), self.assertRaises(ValueError):
                validate_array_status({**state, 'integrity_history': history})

    def test_history_is_bounded_without_trimming_other_dashboard_fields(self):
        records = [dict(id=f'{index:032x}', at=index, stage='blocked', bad_position_count=50)
                   for index in range(1, 32)]
        history = integrity_history(records)
        self.assertEqual(len(history), 20)
        self.assertEqual(history[0]['at'], 31)
        state = {'array_integrity': {'at': 101, 'bad_positions': 50}}
        with patch('maintenance.ARRAY_STATUS_LIMIT', 500):
            snapshot = array_snapshot(state, history=history)
        self.assertEqual(snapshot['integrity'], state['array_integrity'])
        self.assertGreater(len(snapshot['integrity_history']), 0)
        self.assertLess(len(snapshot['integrity_history']), 20)
        self.assertEqual(snapshot['integrity_history'], history[:len(snapshot['integrity_history'])])
        self.assertEqual(len(history), 20)

    def test_oldest_scrub_age_is_unknown_when_missing_or_partial(self):
        text = "The oldest block was scrubbed 7 days ago, the median 3, the newest 0."
        self.assertEqual(SnapraidStatus(text, complete=True).oldest_scrub_days(), 7)
        self.assertIsNone(SnapraidStatus(text).oldest_scrub_days())
        self.assertIsNone(SnapraidStatus(text + "\n" + text, complete=True).oldest_scrub_days())

    def test_later_failure_retains_distinct_success_and_evidence_timestamps(self):
        state = {"jobs": {"sync": "complete"}, "array_result_at": {"sync": 100},
                 "array_integrity": {"at": 101, "bad_positions": 0, "registered_at": 101, "parity_levels": 1}}
        first = array_snapshot(state)
        failed = array_snapshot({"jobs": {"sync": "failed"}, "array_result_at": {"sync": 200},
                                 "snapraid_status": first})
        self.assertEqual(failed["last_success"], {"sync": 100})
        self.assertEqual(failed["jobs"]["sync"]["at"], 200)
        self.assertEqual(failed["integrity"], first["integrity"])
        with self.assertRaises(ValueError):
            validate_array_status({**failed, "integrity": {"at": 101, "bad_positions": True}})

    def test_history_survives_sync_only_plan_and_has_no_private_smart_values(self):
        state = {"jobs": {"sync": "complete", "scrub": "complete"},
                 "job_elapsed_seconds": {"sync": 100, "scrub": 400},
                 "smart_report": {"at": 123, "complete": True, "errors": [],
                                  "samples": [{"roles": ["data1"], "critical": [],
                                               "warnings": [], "serial": "private",
                                               "device": "/dev/sda"}]}}
        first = array_snapshot(state)
        next_day = {"jobs": {"sync": "pending"}, "snapraid_status": first}
        second = array_snapshot(next_day)
        self.assertEqual(second["jobs"], first["jobs"])
        self.assertEqual(second["smart"], first["smart"])
        self.assertNotIn("private", json.dumps(second))
        self.assertNotIn("/dev/", json.dumps(second))
        self.assertNotIn("seconds", second["current_jobs"])

    def test_manual_backup_does_not_invent_a_sync_result(self):
        prior = array_snapshot({"jobs": {"sync": "complete"},
                                "job_elapsed_seconds": {"sync": 50}})
        current = array_snapshot({"jobs": {"sync": "complete", "media_backup": "running"},
                                  "backup_only": True, "snapraid_status": prior})
        self.assertEqual(current["jobs"], prior["jobs"])
        self.assertEqual(current["current_jobs"], {})
        fresh = array_snapshot({"jobs": {"sync": "complete"}, "backup_only": True})
        self.assertEqual(fresh["jobs"], {})

    def test_smart_warning_bad_and_incomplete_missing_drive(self):
        report = {"at": 50, "complete": True, "samples": [
            {"roles": ["data1"], "critical": [], "warnings": ["old CRC"]},
            {"roles": ["parity"], "critical": ["pending"], "warnings": []}]}
        state = {"smart_report": report}
        first = array_snapshot(state)
        self.assertEqual([d["status"] for d in first["smart"]["drives"]], ["warning", "bad"])
        state["snapraid_status"] = first
        report.update(complete=False, samples=[report["samples"][1]], drive_roles=[["data1"], ["parity"]])
        partial = array_snapshot(state)
        self.assertEqual([d["status"] for d in partial["smart"]["drives"]], ["unknown", "bad"])
        report.update(samples=[], drive_roles=[])
        self.assertEqual([d["status"] for d in array_snapshot(state)["smart"]["drives"]], ["unknown", "unknown"])

    def test_bounds_reject_arbitrary_fields_paths_labels_and_nonfinite_metrics(self):
        valid = {"updated_at": 100, "jobs": {}, "current_jobs": {}}
        for extra in ({"private": "secret"}, {"coverage": {"at": 1, "unscrubbed_percent": 101}},
                      {"smart": {"at": 1, "complete": True, "drives": [{"name": "/dev/sda", "status": "good"}]}},
                      {"smart": {"at": 1, "complete": True, "drives": [{"name": "data1", "status": "healthy"}]}},
                      {"updated_at": float("nan")}, {"current_jobs": {"sync": "delete"}},
                      {"smart": {"at": 1, "complete": True, "drives": [{"name": "data1", "status": "good"}] * 65}}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                validate_array_status({**valid, **extra})
        self.assertEqual(validate_array_status(valid), valid)
        # SnapRAID accepts individual role names up to 64 characters; shared
        # physical disks can carry multiple such logical roles.
        shared = {**valid, "smart": {"at": 1, "complete": True, "drives": [
            {"name": "a" * 64 + "," + "b" * 64, "status": "good"}]}}
        self.assertEqual(validate_array_status(shared), shared)


class ArrayProtocolTests(RemoteMaintenanceTests):
    """Run the existing two-host fixtures through the actual restricted protocol."""

    def test_publishes_without_usb_backup_and_retains_scrub_after_next_day(self):
        self.controller.tick(self.at(9, 2, 1))
        first = read_maintenance(self.marker.parent / "guard.sqlite3")["snapraid"]
        self.assertEqual(first["jobs"]["scrub"]["status"], "complete")
        self.assertEqual(first["smart"]["drives"][0]["status"], "good")
        self.controller = RemoteCoordinator(self.omv, self.connection)
        self.controller.tick(self.at(10, 2, 1))
        second = read_maintenance(self.marker.parent / "guard.sqlite3")["snapraid"]
        self.assertEqual(second["jobs"]["scrub"], first["jobs"]["scrub"])
        self.assertEqual(second["current_jobs"], {"sync": "complete"})
        self.assertEqual(second["coverage"]["unscrubbed_percent"], 0)
        self.assertFalse(json.loads(self.marker.read_text())["active"])

    def test_status_verb_cannot_operate_containers_or_collect_disks(self):
        self.controller.tick(self.at(9, 2))
        session = self.controller.state["session"]
        public = {"updated_at": 123, "jobs": {}, "current_jobs": {}, "integrity_history": [
            {'id': 'a'*32, 'at': 10, 'outcome': 'repaired', 'bad_positions': 2, 'recovered': 2, 'fixed_at': 20}
        ]}
        encoded = base64.urlsafe_b64encode(json.dumps(public).encode()).decode()
        with patch("maintenance.Coordinator.docker", side_effect=AssertionError("Docker control")), \
                patch("maintenance.check_smart_health", side_effect=AssertionError("SMART probe")), \
                patch("maintenance.read_snapraid_status", side_effect=AssertionError("SnapRAID probe")):
            result = agent_request("array_status:" + encoded + " " + session, self.agent, self.marker)
        self.assertTrue(result["active"])
        self.assertEqual(json.loads(self.marker.read_text())["snapraid"], public)
        with self.assertRaises(MaintenanceError):
            agent_request("array_status:" + encoded + " " + "a" * 32, self.agent, self.marker)

    def test_published_history_backfills_ledger_and_retains_unmarked_errors_across_sessions(self):
        self.controller.tick(self.at(9, 2))
        ledger = [{'id': 'a'*32, 'at': 10, 'stage': 'resolved', 'bad_position_count': 48, 'resolved_at': 20}]
        unmarked = {'id': 'b'*32, 'at': 30, 'stage': 'blocked', 'scrub_errors': {'io': 2}}
        self.controller.state['unmarked_scrub_history'] = [unmarked]
        self.controller.save()
        with patch('snapraid_guarded.read_integrity_records', return_value=ledger):
            self.controller.tick(self.at(9, 2, 1))
            self.controller = RemoteCoordinator(self.omv, self.connection)
            self.controller.tick(self.at(10, 2, 1))
        public = read_maintenance(self.marker.parent / 'guard.sqlite3')['snapraid']
        self.assertEqual(public['integrity_history'], integrity_history(ledger + [unmarked]))

    def test_publication_failure_does_not_block_restoration(self):
        real_remote = self.controller.remote
        def remote(action):
            if action.startswith("array_status:"):
                raise MaintenanceError("Old peer")
            return real_remote(action)
        with patch.object(self.controller, "remote", side_effect=remote):
            self.controller.tick(self.at(9, 2, 1))
        self.assertFalse(self.controller.state["active"])
        self.assertTrue(all(row["State"]["Running"] for row in self.rows.values()))

    def test_failed_exit_has_measured_duration_without_success_timing(self):
        self.returncode = 23
        with self.assertRaises(MaintenanceError):
            self.controller.tick(self.at(10, 2, 1))
        result = json.loads(self.marker.read_text())["snapraid"]["jobs"]["sync"]
        self.assertEqual(result["status"], "failed")
        self.assertIsInstance(result["seconds"], int)
        self.assertNotIn("sync", self.controller.state.get("job_elapsed_seconds", {}))
