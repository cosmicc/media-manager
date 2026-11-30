#!/usr/bin/env python3
import tempfile, unittest, threading
from pathlib import Path
from unittest.mock import patch
import media_backup_health as m


# Synthetic smartctl JSON fixture with values from the user's textual report.
def fixture(
    temp=49, pending=0, resets=51, cmd_resets=31, timeout="2 2 31", passed=True
):
    def a(n, v, string=None):
        return {
            "id": n,
            "raw": {"value": v, "string": str(v) if string is None else string},
        }

    return {
        "model_family": "Seagate BarraCuda 3.5 (CMR+HAMR)",
        "model_name": "ST24000DM001-3Y7103",
        "serial_number": "TESTSERIAL",
        "smart_status": {"passed": passed},
        "temperature": {"current": temp},
        "power_on_time": {"hours": 202},
        "ata_smart_attributes": {
            "table": [
                a(5, 0),
                a(187, 0),
                a(188, 0, timeout),
                a(197, pending),
                a(198, 0),
                a(199, 0),
            ]
        },
        "ata_device_statistics": {
            "pages": [
                {"number": 4, "table": [{"offset": 16, "value": cmd_resets}]},
                {
                    "number": 6,
                    "table": [
                        {"offset": 8, "value": resets},
                        {"offset": 16, "value": 40},
                    ],
                },
            ]
        },
    }


class Parsing(unittest.TestCase):
    def test_seagate_report(self):
        s = m.parse_smart(
            fixture(), 4
        )  # optional ATA command failed but required data present
        self.assertEqual(s["status"], "passed")
        self.assertEqual(s["temperature_c"], 49)
        self.assertEqual((s["timeout_1"], s["timeout_2"], s["timeout_3"]), (2, 2, 31))
        self.assertEqual(
            (s["hardware_resets"], s["command_resets"], s["asr"]), (51, 31, 40)
        )

    def test_bad_health(self):
        self.assertEqual(m.parse_smart(fixture(passed=False), 8)["status"], "failed")

    def test_missing_temperature(self):
        j = fixture()
        del j["temperature"]
        self.assertEqual(m.parse_smart(j, 0)["status"], "unavailable")

    def test_no_device(self):
        self.assertEqual(m.parse_smart(fixture(), 2)["status"], "unavailable")


class Thermal(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = patch.object(m, "STATE", Path(self.tmp.name))
        self.p.start()
        self.n = patch.object(m, "notify", return_value=True)
        self.notify = self.n.start()
        self.c = dict(m.HEALTH_DEFAULTS, smart=True, backup_uuid="test-uuid")
        self.h = m.HealthMonitor(self.c)

    def tearDown(self):
        self.n.stop()
        self.p.stop()
        self.tmp.cleanup()

    def sample(self, **kw):
        with patch.object(
            m, "read_health", return_value=m.parse_smart(fixture(**kw), 0)
        ):
            self.h.sample()

    def test_warning_hysteresis_and_peak(self):
        self.sample(temp=44)
        self.sample(temp=45)
        self.sample(temp=49)
        self.assertEqual([e["type"] for e in self.h.events], ["WARNING"])
        self.sample(temp=55)
        self.assertTrue(self.h.paused)
        self.sample(temp=45)
        self.assertTrue(self.h.paused)
        self.sample(temp=44)
        self.assertFalse(self.h.paused)
        self.assertEqual(self.h.report()["max_temperature_c"], 55)
        self.assertEqual(
            [e["type"] for e in self.h.events], ["WARNING", "PAUSED", "RESUMED"]
        )

    def test_gate_blocks_then_resumes(self):
        self.sample(temp=55)
        done = threading.Event()
        t = threading.Thread(
            target=lambda: (self.h.checkpoint(), done.set()), daemon=True
        )
        t.start()
        self.assertFalse(done.wait(0.05))
        self.sample(temp=44)
        self.assertTrue(done.wait(1))
        t.join()

    def test_60_abort(self):
        self.sample(temp=60)
        self.assertEqual(self.h.peak, 60)
        with self.assertRaisesRegex(m.BackupError, "abort threshold"):
            self.h.checkpoint()

    def test_increasing_timeout(self):
        self.sample()
        self.sample(timeout="2 2 32")
        self.assertIn("timeout_3", self.h.fatal)

    def test_increasing_hardware_resets(self):
        self.sample()
        self.sample(resets=52)
        self.assertIn("hardware_resets", self.h.fatal)

    def test_increasing_command_resets(self):
        self.sample()
        self.sample(cmd_resets=32)
        self.assertIn("command_resets", self.h.fatal)

    def test_pending_abort(self):
        self.sample()
        self.sample(pending=1)
        self.assertIn("Pending", self.h.fatal)

    def test_prior_day_baseline(self):
        self.sample()
        self.h = m.HealthMonitor(self.c)
        self.sample(resets=52)
        self.assertIn("hardware_resets", self.h.fatal)

    def test_new_uuid_not_compared(self):
        self.sample()
        self.h = m.HealthMonitor(dict(self.c, backup_uuid="other"))
        self.sample(resets=80)
        self.assertFalse(self.h.fatal)

    def test_smart_unavailable_fails_closed(self):
        self.sample()
        with patch.object(m, "read_health", return_value={"status": "unavailable"}):
            self.h.sample()
        self.assertTrue(self.h.fatal)
        self.assertEqual(self.h.last_good["temperature_c"], 49)

    def test_daily_hot_no_wait(self):
        self.h = m.HealthMonitor(self.c, daily=True)
        self.sample(temp=56)
        self.assertFalse(self.h.paused)
        self.assertTrue(self.notify.called)

    def test_legacy_optional_smart(self):
        self.h = m.HealthMonitor(dict(self.c, smart_required=False))
        with patch.object(m, "read_health", return_value={"status": "unavailable"}):
            self.h.sample()
        self.assertFalse(self.h.fatal)
        self.assertTrue(self.notify.called)

    def test_poll_while_paused(self):
        self.h = m.HealthMonitor(dict(self.c, smart_poll_seconds=0.05))
        with patch.object(
            m,
            "read_health",
            side_effect=[
                m.parse_smart(fixture(temp=55), 0),
                m.parse_smart(fixture(temp=44), 0),
            ],
        ):
            self.h.start()
            self.h.close(final=False)
        self.assertFalse(self.h.paused)
        self.assertEqual(self.h.peak, 55)


if __name__ == "__main__":
    unittest.main(verbosity=2)
