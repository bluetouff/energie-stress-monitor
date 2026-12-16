import json
from datetime import datetime, timezone, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from deploy import energy_watch as watch


NOW = datetime(2026, 12, 16, 16, tzinfo=timezone.utc)
HEADER = b"observation_date,DCOILBRENTEU,DCOILWTICO,DHHNGSP\r\n"


def valid():
    return {"generated": NOW.isoformat(), "series": {
        name: {"date": "2026-12-15"} for name in (*watch.FRED, "brent_wti_spread", "crude_stocks_us")
    }}


class EnergyWatch(unittest.TestCase):
    def test_calendar_gaps_keep_latest_valid_date_per_series(self):
        data = HEADER + b"2026-12-14,1,1,1\r\n2026-12-15,2,,.\r\n"
        self.assertEqual(watch.parse_fred(data, NOW.date()), {
            "brent": "2026-12-15", "wti": "2026-12-14", "henry_hub": "2026-12-14",
        })

    def test_untrusted_or_invalid_feeds(self):
        for data in (b"", b"<html>not a feed</html>", b"0" * (watch.MAX_BYTES + 1),
                     HEADER + b"2026-12-15,1,2", HEADER + b"2026-12-15,1,2,NaN",
                     HEADER + b"2026-12-18,1,1,1", HEADER + b"2026-12-14,1,1,1\n" * 2):
            with self.assertRaises(ValueError):
                watch.parse_fred(data, NOW.date())

    def test_secondary_feed_cannot_change_score(self):
        snap = valid()
        snap["series"]["brent"]["quality_status"] = "official-delayed"
        snap["series"]["brent"]["date"] = "2026-12-12"
        snap["series"]["wti"]["source_check_status"] = "regressed"
        snap["series"]["henry_hub"]["fallback_used"] = True
        snap["series"]["crude_stocks_us"]["date"] = "2026-12-06"
        original = json.dumps(snap)
        alerts, _ = watch.inspect(snap, dict.fromkeys(watch.FRED, "2026-12-15"), NOW)
        self.assertEqual(alerts, {"fred.brent": "newer-observation", "wti.check": "regressed",
                                  "henry_hub": "fallback", "crude_stocks_us": "near-expiry"})
        self.assertEqual(json.dumps(snap), original)
        self.assertEqual(watch.inspect(valid(), dict.fromkeys(watch.FRED, "2026-12-14"), NOW)[0], {})

    def test_invalid_missing_and_expired_data_are_distinct(self):
        snap = valid()
        snap["generated"] = (NOW - timedelta(hours=2)).isoformat()
        snap["series"]["wti"]["date"] = "2026-12-17"
        snap["series"]["henry_hub"]["date"] = "2026-12-08"
        alerts, _ = watch.inspect(snap, {}, NOW)
        self.assertEqual(alerts["snapshot"], "late-or-future")
        self.assertEqual(alerts["wti"], "missing-date")
        self.assertEqual(alerts["henry_hub"], "excluded")
        self.assertEqual(alerts["fred.brent"], "unavailable")

    @patch("builtins.print")
    def test_persistent_alert_and_recovery_with_no_remote_diagnostic(self, output):
        with tempfile.TemporaryDirectory() as work:
            snapshot = Path(work, "snapshot.json")
            state = Path(work, "incidents.json")
            snapshot.write_text(json.dumps(valid()))
            good = dict.fromkeys(watch.FRED, "2026-12-15")
            with patch.object(watch, "SNAPSHOT", snapshot), patch.object(watch, "STATE", state), \
                 patch.object(watch, "datetime", wraps=datetime) as clock, \
                 patch.object(watch, "fetch_fred", side_effect=[OSError("private"), OSError("private"), good]):
                clock.now.return_value = NOW
                self.assertEqual([watch.main() for _ in range(3)], [1, 1, 0])
            self.assertNotIn("private", state.read_text() + str(output.mock_calls))
            self.assertEqual(state.stat().st_mode & 0o777, 0o600)
            result = json.loads(state.read_text())
            self.assertEqual(len(result["history"]), 2)
            self.assertEqual(result["alerts"], {})
            self.assertIn("fred.wti", result["history"][-1]["resolved"])
