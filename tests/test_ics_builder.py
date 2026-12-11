"""Tests for RFC 5545 .ics calendar output and source attribution."""

from __future__ import annotations

import unittest

from bescom_outages.ics_builder import build_ics, group_events_for_feeds
from bescom_outages.models import OutageEvent, SourceAttribution, build_event_id, make_ist_iso


class TestIcsBuilder(unittest.TestCase):
    def _sample_event(self) -> OutageEvent:
        return OutageEvent(
            id=build_event_id("2026-12-20", "220kV Hoodi", "10:00"),
            date="2026-12-20",
            end_date="2026-12-20",
            start_time="10:00",
            end_time="16:00",
            start_iso=make_ist_iso("2026-12-20", "10:00"),
            end_iso=make_ist_iso("2026-12-20", "16:00"),
            station="220kV Hoodi",
            zone="BMAZ",
            circle="East",
            division="Whitefield",
            substations=["220kV Hoodi", "66kV Whitefield"],
            areas=["Whitefield", "Hoodi", "ITPL"],
            reason="Quarterly maintenance",
            alternate_supply="No",
            source_type="bescom_portal",
            source_label="BESCOM Portal (KPTCL Planned Outages) + News",
            source_url="https://bescom.karnataka.gov.in/uploads/dec2026.pdf",
            sources=[
                SourceAttribution(
                    source_type="bescom_portal",
                    source_label="BESCOM Portal (KPTCL Planned Outages)",
                    source_url="https://bescom.karnataka.gov.in/uploads/dec2026.pdf",
                    source_document="December 2026 KPTCL",
                ),
                SourceAttribution(
                    source_type="web_news",
                    source_label="News (Deccan Herald)",
                    source_url="https://example.com/dec-20-hoodi",
                ),
            ],
        )

    def test_ics_includes_source_in_summary_description_and_url(self) -> None:
        ev = self._sample_event()
        ics = build_ics([ev], "BESCOM Test Calendar", dtstamp_utc="20261209T120000Z")
        # Unfold RFC 5545 folded lines for assertion readability
        unfolded = ics.replace("\r\n ", "")

        self.assertIn("BEGIN:VCALENDAR", unfolded)
        self.assertIn("TZID:Asia/Kolkata", unfolded)
        self.assertIn("DTSTART;TZID=Asia/Kolkata:20261220T100000", unfolded)
        self.assertIn("DTEND;TZID=Asia/Kolkata:20261220T160000", unfolded)
        self.assertIn("SUMMARY:Power Cut: 220kV Hoodi [BESCOM Portal + News]", unfolded)
        self.assertIn("Source: BESCOM Portal (KPTCL Planned Outages) + News", unfolded)
        self.assertIn("News (Deccan Herald)", unfolded)
        self.assertIn("URL:https://bescom.karnataka.gov.in/uploads/dec2026.pdf", unfolded)

    def test_grouping_expands_upstream_to_downstream_substations(self) -> None:
        ev = self._sample_event()
        by_div, by_sub = group_events_for_feeds([ev])
        self.assertIn("whitefield", by_div)
        self.assertIn("220kv-hoodi", by_sub)
        self.assertIn("66kv-whitefield", by_sub)


if __name__ == "__main__":
    unittest.main()
