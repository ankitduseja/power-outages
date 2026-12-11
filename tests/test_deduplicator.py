"""Tests for 2A + 2B deduplication, precedence, upstream->downstream matching, and pruning."""

from __future__ import annotations

from datetime import date
import unittest

from bescom_outages.deduplicator import deduplicate_events, prune_old_events
from bescom_outages.models import OutageEvent, SourceAttribution, build_event_id, make_ist_iso


def _make_event(
    *,
    day: str = "2026-12-15",
    start: str = "10:00",
    end: str = "16:00",
    station: str = "66/11kV Indiranagar MUSS",
    division: str = "Indiranagar",
    substations: list[str] | None = None,
    areas: list[str] | None = None,
    reason: str = "Quarterly maintenance",
    source_type: str = "bescom_portal",
    source_label: str = "BESCOM Portal (KPTCL Planned Outages)",
    source_url: str = "https://bescom.karnataka.gov.in/uploads/sample.pdf",
) -> OutageEvent:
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
        substations=substations or [station],
        areas=areas or ["Indiranagar", "HAL 2nd Stage"],
        reason=reason,
        source_type=source_type,
        source_label=source_label,
        source_url=source_url,
        sources=[
            SourceAttribution(
                source_type=source_type,
                source_label=source_label,
                source_url=source_url,
            )
        ],
    )


class TestDeduplicator(unittest.TestCase):
    def test_merges_portal_and_news_with_portal_precedence(self) -> None:
        portal = _make_event(
            station="66/11kV Indiranagar MUSS",
            start="10:00",
            end="16:00",
            areas=["Indiranagar", "HAL 2nd Stage"],
            source_type="bescom_portal",
            source_label="BESCOM Portal (KPTCL Planned Outages)",
            source_url="https://bescom.karnataka.gov.in/uploads/dec2026.pdf",
        )
        news = _make_event(
            station="Indira Nagar Substation",
            start="10:00",
            end="17:00",
            areas=["Indiranagar", "Domlur", "CMH Road"],
            source_type="web_news",
            source_label="News (Deccan Herald)",
            source_url="https://example.com/bengaluru-power-cut-indiranagar",
        )

        result = deduplicate_events([news, portal])
        self.assertEqual(len(result), 1)
        merged = result[0]
        # Portal wins for authoritative station & official times
        self.assertEqual(merged.station, "66/11kV Indiranagar MUSS")
        self.assertEqual(merged.end_time, "16:00")
        self.assertEqual(merged.source_type, "bescom_portal")
        self.assertIn("+ News", merged.source_label)
        # Areas & sources are merged without duplicates
        self.assertEqual(len(merged.sources), 2)
        self.assertIn("Domlur", merged.areas)
        self.assertIn("HAL 2nd Stage", merged.areas)

    def test_upstream_220kv_matches_downstream_66kv_news(self) -> None:
        upstream = _make_event(
            station="220kV Hoodi and downstream stations",
            substations=["220kV Hoodi", "66kV Whitefield", "66kV EPIP"],
            areas=["Whitefield", "Hoodi", "ITPL"],
            source_type="bescom_portal",
        )
        downstream_news = _make_event(
            station="66/11kV Whitefield Station",
            start="10:30",
            end="17:00",
            areas=["Whitefield", "Kadugodi"],
            source_type="web_news",
            source_label="News (Times of India)",
            source_url="https://example.com/whitefield-outage",
        )
        result = deduplicate_events([upstream, downstream_news])
        self.assertEqual(len(result), 1)
        self.assertEqual(len(result[0].sources), 2)
        self.assertIn("Kadugodi", result[0].areas)

    def test_area_overlap_dedups_when_station_name_differs(self) -> None:
        portal = _make_event(
            station="66/11kV Koramangala R/s",
            areas=["Koramangala 4th Block", "Ejipura", "ST Bed Layout"],
            source_type="bescom_portal",
        )
        news = _make_event(
            station="South-East Feeder F7",
            areas=["Koramangala 4th Block", "Ejipura"],
            source_type="web_news",
            source_label="News (OneIndia)",
            source_url="https://example.com/koramangala-cut",
        )
        result = deduplicate_events([portal, news])
        self.assertEqual(len(result), 1)

    def test_distinct_areas_not_merged(self) -> None:
        ev1 = _make_event(station="66/11kV Jayanagar", areas=["Jayanagar 4th Block"])
        ev2 = _make_event(station="66/11kV Malleshwaram", areas=["Malleshwaram 8th Cross"])
        result = deduplicate_events([ev1, ev2])
        self.assertEqual(len(result), 2)

    def test_prune_old_events(self) -> None:
        old_ev = _make_event(day="2026-06-01")
        recent_ev = _make_event(day="2026-12-01")
        kept = prune_old_events([old_ev, recent_ev], keep_past_days=90, reference_date=date(2026, 12, 9))
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0].date, "2026-12-01")


if __name__ == "__main__":
    unittest.main()
