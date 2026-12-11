"""Tests for prepopulated Bengaluru station directory helpers."""

from __future__ import annotations

import unittest

from bescom_outages.station_directory import (
    clean_station_display_name,
    format_osm_voltage,
    merge_station_directory,
    parse_load_info,
)


class TestStationDirectory(unittest.TestCase):
    def test_clean_station_display_name_strips_transformer_suffixes(self) -> None:
        self.assertEqual(
            clean_station_display_name("220/66/11kV HSR Layout R/s 150MVA TRF-1"),
            "220/66/11kV HSR Layout R/s",
        )
        self.assertEqual(
            clean_station_display_name("31.5MVA power transformer -01 of 220/66kV Whitefield"),
            "220/66kV Whitefield",
        )

    def test_parse_load_info_extracts_mw_and_mva(self) -> None:
        mw, mva = parse_load_info("25", "66/11kV BTM 2x31.5MVA", "")
        self.assertEqual(mw, "25 MW")
        self.assertEqual(mva, "2×31.5MVA")

    def test_format_osm_voltage(self) -> None:
        self.assertEqual(format_osm_voltage("220000;66000;11000"), "220/66/11 kV")
        self.assertEqual(format_osm_voltage("66000;11000"), "66/11 kV")

    def test_merge_attaches_osm_coords_and_upstream_220kv(self) -> None:
        bescom = [
            {
                "name": "66/11 kV Indiranagar MUSS",
                "slug": "66-11-kv-indiranagar-muss",
                "key": "indiranagar",
                "voltage": "66/11 kV",
                "zone": "BMAZ North",
                "circle": "East",
                "division": "Indiranagar",
                "kptcl_circle": "North",
                "kptcl_division": "Hebbal",
                "peak_load_mw": "28 MW",
                "capacity_mva": "2×31.5 MVA",
                "feeders": ["F1-CMH Road"],
                "areas": ["Indiranagar", "HAL 2nd Stage"],
                "downstream_stations": [],
                "upstream_station": "",
                "upstream_source": "",
                "operator": "KPTCL / BESCOM",
                "lat": None,
                "lon": None,
                "sources": ["BESCOM Official Line Clear"],
            }
        ]
        osm = [
            {
                "name": "Indiranagar Substation",
                "key": "indiranagar",
                "lat": 12.9784,
                "lon": 77.6408,
                "voltage": "66/11 kV",
                "operator": "KPTCL",
            },
            {
                "name": "Hoodi Substation",
                "key": "hoodi",
                "lat": 12.9952,
                "lon": 77.7117,
                "voltage": "400/220/66 kV",
                "operator": "KPTCL",
            },
        ]
        merged = merge_station_directory(bescom, osm)
        indira = [s for s in merged if "Indiranagar" in s["name"]][0]
        self.assertAlmostEqual(indira["lat"], 12.9784, places=3)
        self.assertEqual(indira["upstream_station"], "Hoodi Substation")
        self.assertIn("nearest_220kv", indira["upstream_source"])


if __name__ == "__main__":
    unittest.main()
