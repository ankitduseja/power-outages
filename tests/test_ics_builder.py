"""Tests for RFC 5545 .ics calendar output and source attribution."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from bescom_outages.ics_builder import build_ics, group_events_for_canonical_feeds, group_events_for_feeds
from bescom_outages.models import OutageEvent, SourceAttribution, build_event_id, make_ist_iso
from bescom_outages.site_builder import write_json, write_site_artifacts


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
        self.assertIn("hoodi", by_sub)
        self.assertIn("whitefield", by_sub)

    def test_canonical_feeds_consolidate_aliases_upstream_and_locality_news(self) -> None:
        directory = [
            {
                "name": "400/220/66 kV Hoodi Substation",
                "slug": "hoodi",
                "voltage": "400/220/66 kV",
                "downstream_stations": ["66/11 kV Whitefield MUSS"],
                "areas": ["Hoodi"],
            },
            {
                "name": "66/11 kV Whitefield MUSS",
                "slug": "whitefield",
                "voltage": "66/11 kV",
                "upstream_station": "400/220/66 kV Hoodi Substation",
                "upstream_source": "official",
                "areas": ["Whitefield", "ITPL", "Brookefield"],
            },
            {
                "name": "66/11 kV Koramangala MUSS",
                "slug": "koramangala",
                "voltage": "66/11 kV",
                "areas": ["Koramangala 4th Block"],
            },
        ]
        # 1. Upstream 220 kV Hoodi outage (doesn't even list Whitefield in substations[], but Hoodi feeds Whitefield!)
        ev_up = OutageEvent(
            id=build_event_id("2026-12-22", "220 kV Hoody R/S", "10:00"),
            date="2026-12-22", end_date="2026-12-22", start_time="10:00", end_time="15:00",
            start_iso=make_ist_iso("2026-12-22", "10:00"), end_iso=make_ist_iso("2026-12-22", "15:00"),
            station="220 kV Hoody R/S", substations=["220 kV Hoody R/S"], areas=["Hoodi"],
            source_type="bescom_portal", source_label="BESCOM Portal", source_url="https://example.com/1",
        )
        # 2. Locality-only news article mentioning Brookefield (no substation named)
        ev_news = OutageEvent(
            id=build_event_id("2026-12-23", "East Division", "09:00"),
            date="2026-12-23", end_date="2026-12-23", start_time="09:00", end_time="13:00",
            start_iso=make_ist_iso("2026-12-23", "09:00"), end_iso=make_ist_iso("2026-12-23", "13:00"),
            station="East Division", substations=["East Division"], areas=["Brookefield"],
            source_type="web_news", source_label="News (Example)", source_url="https://example.com/2",
        )

        _, by_st = group_events_for_canonical_feeds([ev_up, ev_news], station_directory=directory)

        # Whitefield gets BOTH the upstream Hoodi cut (tagged upstream!) and the Brookefield locality news cut!
        wf_evs, wf_up = by_st["whitefield"][1], by_st["whitefield"][2]
        self.assertEqual({e.id for e in wf_evs}, {ev_up.id, ev_news.id})
        self.assertIn(ev_up.id, wf_up)
        self.assertNotIn(ev_news.id, wf_up)

        # Koramangala has 0 events, yet is pre-seeded so its .ics file is always generated (zero 404)
        self.assertIn("koramangala", by_st)
        self.assertEqual(len(by_st["koramangala"][1]), 0)

        # Verify [Upstream] summary prefix in built ICS
        ics_wf = build_ics(wf_evs, "Whitefield", upstream_event_ids=wf_up, dtstamp_utc="20261211T120000Z")
        self.assertIn("SUMMARY:Power Cut [Upstream]: 220 kV Hoody R/S", ics_wf.replace("\r\n ", ""))
        self.assertIn("SUMMARY:Power Cut: East Division [News / Press]", ics_wf.replace("\r\n ", ""))

        # Verify write_site_artifacts creates region-scoped feeds/in/bengaluru/station/*.ics for all stations
        with tempfile.TemporaryDirectory() as td:
            docs = Path(td) / "docs"
            write_json(docs / "data/stations.json", {"stations": directory})
            idx = write_site_artifacts(docs, [ev_up, ev_news], {}, {"status": "ok"})
            self.assertEqual(idx["region_path"], "in/bengaluru")
            self.assertTrue((docs / "feeds/in/bengaluru/all.ics").exists())
            self.assertTrue((docs / "feeds/in/bengaluru/station/whitefield.ics").exists())
            self.assertTrue((docs / "feeds/in/bengaluru/station/koramangala.ics").exists())
            self.assertEqual(
                (docs / "feeds/in/bengaluru/station/koramangala.ics").read_text(encoding="utf-8").count("BEGIN:VEVENT"),
                0,
            )


if __name__ == "__main__":
    unittest.main()
