"""Tests for monthly archival, analytics rollups, rolling windows, and zero-404 .ics feeds."""

from __future__ import annotations

from datetime import date, timedelta
import json
from pathlib import Path
import tempfile
import unittest

from bescom_outages.archiver import compute_analytics, event_duration_hours, filter_rolling_window
from bescom_outages.models import OutageEvent, SourceAttribution, build_event_id, make_ist_iso, now_ist
from bescom_outages.site_builder import write_site_artifacts


def _ev(day: str, station: str, division: str, start: str = "10:00", end: str = "16:00") -> OutageEvent:
    return OutageEvent(
        id=build_event_id(day, station, start),
        date=day,
        end_date=day,
        start_time=start,
        end_time=end,
        start_iso=make_ist_iso(day, start),
        end_iso=make_ist_iso(day, end),
        station=station,
        division=division,
        substations=[station],
        areas=["Indiranagar"],
        source_type="bescom_portal",
        source_label="BESCOM Portal",
        source_url="https://bescom.karnataka.gov.in/uploads/sample.pdf",
        sources=[SourceAttribution("bescom_portal", "BESCOM Portal", "https://bescom.karnataka.gov.in/uploads/sample.pdf")],
    )


class TestArchiverAndRollingWindows(unittest.TestCase):
    def test_duration_hours(self) -> None:
        self.assertEqual(event_duration_hours(_ev("2026-12-10", "66/11kV Indiranagar", "Indiranagar", "10:00", "16:30")), 6.5)

    def test_rolling_window_and_zero_404_archived_ics(self) -> None:
        today = now_ist().date()
        old_day = (today - timedelta(days=65)).strftime("%Y-%m-%d")
        recent_day = (today - timedelta(days=20)).strftime("%Y-%m-%d")
        upcoming_day = (today + timedelta(days=2)).strftime("%Y-%m-%d")

        old_ev = _ev(old_day, "66/11kV Malleshwaram MUSS", "Malleshwaram")
        recent_ev = _ev(recent_day, "66/11kV Jayanagar MUSS", "Jayanagar")
        upcoming_ev = _ev(upcoming_day, "66/11kV Indiranagar MUSS", "Indiranagar")

        with tempfile.TemporaryDirectory() as td:
            docs = Path(td) / "docs"
            write_site_artifacts(
                docs,
                [old_ev, recent_ev, upcoming_ev],
                {},
                {"status": "ok"},
                hot_past_days=30,
                ics_past_days=14,
            )

            # 1. Hot all.json only keeps last 30 days + upcoming (2 events, NOT 65-day-old event)
            hot = json.loads((docs / "data/all.json").read_text(encoding="utf-8"))
            self.assertEqual(hot["event_count"], 2)
            self.assertEqual(hot["total_archived_events"], 3)

            # 2. Monthly archives preserve ALL 3 events
            arch_idx = json.loads((docs / "data/archive/index.json").read_text(encoding="utf-8"))
            self.assertEqual(arch_idx["total_events"], 3)
            self.assertTrue((docs / f"data/archive/{old_day[:7]}.json").exists())

            # 3. Analytics spans all 3 archived events
            analytics = json.loads((docs / "data/analytics.json").read_text(encoding="utf-8"))
            self.assertEqual(analytics["totals"]["total_events"], 3)
            self.assertEqual(analytics["totals"]["total_hours"], 18.0)

            # 4. Rolling all.ics keeps only last 14 days + upcoming (1 event)
            all_ics = (docs / "feeds/in/bengaluru/all.ics").read_text(encoding="utf-8")
            self.assertEqual(all_ics.count("BEGIN:VEVENT"), 1)

            # 5. Zero-404 guarantee: old Malleshwaram substation STILL has a valid empty .ics file!
            old_sub_ics = docs / "feeds/in/bengaluru/station/malleshwaram.ics"
            self.assertTrue(old_sub_ics.exists())
            old_sub_text = old_sub_ics.read_text(encoding="utf-8")
            self.assertIn("BEGIN:VCALENDAR", old_sub_text)
            self.assertEqual(old_sub_text.count("BEGIN:VEVENT"), 0)

    def test_analytics_hour_and_weekday_rollups(self) -> None:
        # 2026-12-06 is Sunday, 2026-12-10 is Thursday
        evs = [
            _ev("2026-12-06", "66/11kV Indiranagar", "Indiranagar", "10:00", "16:00"),
            _ev("2026-12-10", "66/11kV Indiranagar", "Indiranagar", "11:00", "13:00"),
        ]
        a = compute_analytics(evs)
        by_wd = {x["day"]: x["event_count"] for x in a["by_day_of_week"]}
        self.assertEqual(by_wd["Sun"], 1)
        self.assertEqual(by_wd["Thu"], 1)
        by_hr = {x["hour"]: x["active_count"] for x in a["by_hour_of_day"]}
        self.assertEqual(by_hr[11], 2)  # both active during 11:00-12:00
        self.assertEqual(by_hr[3], 0)


if __name__ == "__main__":
    unittest.main()
