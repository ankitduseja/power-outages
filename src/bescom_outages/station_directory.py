"""Build a prepopulated Bengaluru BESCOM/KPTCL substation & area directory (docs/data/stations.json).

Combines two 100% public, free sources (zero AI calls):
1. Official BESCOM/KPTCL Line Clear spreadsheets (divisions, feeders, affected areas, MW/MVA load).
2. OpenStreetMap Overpass API (`power=substation` in Bengaluru with coordinates, voltage, operator).
"""

from __future__ import annotations

import argparse
import io
import json
import math
from pathlib import Path
import re
from typing import Any
import xml.etree.ElementTree as ET
import zipfile

import requests

from .fetcher import build_http_session, fetch_portal_documents
from .models import (
    DEFAULT_CITY,
    DEFAULT_COUNTRY,
    canonical_station_key,
    canonical_station_slug,
    clean_whitespace,
    normalize_place_name,
    now_utc_iso,
    slugify,
)

BENGALURU_BBOX = (12.75, 77.35, 13.25, 77.88)  # (south, west, north, east)

OVERPASS_ENDPOINTS: tuple[str, ...] = (
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
)

# Exclude distant non-Bengaluru districts (Davanagere, Chitradurga, Tumakuru, Kolar, etc.)
NON_BENGALURU_KEYWORDS: tuple[str, ...] = (
    "davanagere",
    "davangere",
    "chitradurga",
    "tumkur",
    "tumakuru",
    "madhugiri",
    "pavagada",
    "tiptur",
    "kunigal",
    "kolar",
    "chintamani",
    "chikkaballapur",
    "gowribidanur",
    "mulbagal",
    "srinivaspur",
    "bangarpet",
    "kgf",
    "malur",
    "hiriyur",
    "challakere",
    "hosadurga",
    "jagalur",
    "harihar",
    "harapanahalli",
    "kanakapura",
    "channapatna",
    "magadi",
    "ramanagara",
    "itagi",
    "munirabad",
    "sira",
    "koratagere",
    "gubbi",
    "turuvekere",
    "shidlaghatta",
    "sidlaghatta",
    "bagepalli",
    "gudibande",
)

LOAD_MW_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(mw|mva|kva)", re.I)
VOLTAGE_RE = re.compile(r"(400/220/66|400/220|220/66/11|220/66|220|110/11|66/11|66|11)\s*kv", re.I)
MVA_CONFIG_RE = re.compile(r"(\d+\s*[x×]\s*\d+(?:\.\d+)?\s*mva|\d+(?:\.\d+)?\s*mva)", re.I)
GENERIC_OSM_NAMES = {"substation", "bescom", "bescom office", "bescom substation", "bescom electrical substation", "kptcl", "transformer"}

# Public OpenStreetMap coordinates for major Bengaluru KPTCL/BESCOM stations (used as fallback if Overpass is rate-limited)
PUBLIC_OSM_SEED_STATIONS: list[dict[str, Any]] = [
    {"name": "400/220/66 kV Hoodi Substation", "key": "hoodi", "lat": 12.9952, "lon": 77.7117, "voltage": "400/220/66 kV", "operator": "KPTCL"},
    {"name": "220/66 kV Peenya Substation", "key": "peenya", "lat": 13.0291, "lon": 77.5255, "voltage": "220/66 kV", "operator": "KPTCL"},
    {"name": "220/66 kV HSR Layout Substation", "key": "hsr layout", "lat": 12.9022, "lon": 77.6496, "voltage": "220/66 kV", "operator": "KPTCL"},
    {"name": "220/66 kV EPIP Whitefield Substation", "key": "epip whitefield", "lat": 12.9768, "lon": 77.7177, "voltage": "220/66 kV", "operator": "KPTCL"},
    {"name": "220/66 kV NIMHANS Substation", "key": "nimhans", "lat": 12.9415, "lon": 77.5915, "voltage": "220/66 kV", "operator": "KPTCL"},
    {"name": "400/220/66 kV Somanahalli Substation", "key": "somanahalli", "lat": 12.7845, "lon": 77.5074, "voltage": "400/220/66 kV", "operator": "KPTCL"},
    {"name": "400/220 kV Yelahanka Powergrid Substation", "key": "yelahanka", "lat": 13.1529, "lon": 77.5572, "voltage": "400/220 kV", "operator": "PGCIL / KPTCL"},
    {"name": "400/220/66 kV Nelamangala Substation", "key": "nelamangala", "lat": 13.0868, "lon": 77.3968, "voltage": "400/220/66 kV", "operator": "KPTCL"},
    {"name": "220/66/11 kV BIAL Substation", "key": "bial", "lat": 13.2002, "lon": 77.6801, "voltage": "220/66/11 kV", "operator": "KPTCL"},
    {"name": "66/11 kV Adugodi Substation", "key": "adugodi", "lat": 12.9326, "lon": 77.6129, "voltage": "66/11 kV", "operator": "KPTCL"},
    {"name": "66/11 kV RMV Layout Substation", "key": "rmv", "lat": 13.0368, "lon": 77.5664, "voltage": "66/11 kV", "operator": "KPTCL"},
    {"name": "66/11 kV Nandini Layout Substation", "key": "nandini layout", "lat": 13.0110, "lon": 77.5382, "voltage": "66/11 kV", "operator": "KPTCL"},
    {"name": "66/11 kV Golf Links Substation", "key": "golf links", "lat": 12.9537, "lon": 77.6414, "voltage": "66/11 kV", "operator": "KPTCL"},
    {"name": "66/11 kV East Division Compound Substation", "key": "east division", "lat": 12.9713, "lon": 77.6049, "voltage": "66/11 kV", "operator": "KPTCL"},
    {"name": "66/11 kV BMTC Substation", "key": "bmtc", "lat": 12.9543, "lon": 77.5941, "voltage": "66/11 kV", "operator": "KPTCL"},
    {"name": "66/11 kV Mathikere Substation", "key": "mathikere", "lat": 13.0382, "lon": 77.5587, "voltage": "66/11 kV", "operator": "KPTCL"},
    {"name": "66/11 kV Gokula Substation", "key": "gokula", "lat": 13.0442, "lon": 77.5539, "voltage": "66/11 kV", "operator": "KPTCL"},
]


_MULTI_LINE_STATION_RE = re.compile(
    r"^\(\d+\)|line\s*1\s*(?:&|and)\s*2|\btransfer\s+bus\b|\b2x\w*formers\b",
    re.I,
)


def is_valid_canonical_station_name(name: str) -> bool:
    """Reject multi-line transmission-corridor descriptions from becoming standalone station slugs."""
    s = clean_whitespace(name)
    if not s or len(s) > 70:
        return False
    if _MULTI_LINE_STATION_RE.search(s):
        return False
    # Reject comma-lists of 3+ unrelated station names glued into one row
    if s.count(",") >= 2:
        return False
    key = canonical_station_key(s)
    return len(key) >= 2


def canonicalize_station_directory(
    stations: list[dict[str, Any]],
    country: str = DEFAULT_COUNTRY,
    city: str = DEFAULT_CITY,
) -> list[dict[str, Any]]:
    """Deduplicate stations by canonical slug, merge metadata/aliases, and attach scoped .ics paths."""
    country_slug = slugify(country)
    city_slug = slugify(city)
    by_slug: dict[str, dict[str, Any]] = {}

    for raw in stations:
        name = clean_station_display_name(str(raw.get("name") or ""))
        if not is_valid_canonical_station_name(name):
            continue
        c_slug = canonical_station_slug(name)
        if not c_slug or c_slug == "unknown":
            continue

        rec_aliases: list[str] = []
        for a in [raw.get("name"), name, *(raw.get("aliases") or [])]:
            a_clean = clean_whitespace(str(a or ""))
            if a_clean and a_clean not in rec_aliases:
                rec_aliases.append(a_clean)

        if c_slug not in by_slug:
            entry = dict(raw)
            entry["name"] = name
            entry["slug"] = c_slug
            entry["country"] = country_slug
            entry["city"] = city_slug
            entry["ics_path"] = f"feeds/{country_slug}/{city_slug}/station/{c_slug}.ics"
            entry["aliases"] = rec_aliases
            entry.pop("key", None)
            by_slug[c_slug] = entry
        else:
            existing = by_slug[c_slug]
            # Prefer shorter/cleaner display name without parenthetical suffixes
            if "(" in existing["name"] and "(" not in name:
                existing["name"] = name
            for fld in ("voltage", "zone", "circle", "division", "kptcl_circle", "kptcl_division", "peak_load_mw", "capacity_mva", "upstream_station", "upstream_source", "operator"):
                if not existing.get(fld) and raw.get(fld):
                    existing[fld] = raw[fld]
            if existing.get("lat") is None and raw.get("lat") is not None:
                existing["lat"] = raw["lat"]
                existing["lon"] = raw["lon"]
            for list_fld in ("areas", "feeders", "downstream_stations", "sources"):
                cur = list(existing.get(list_fld) or [])
                seen_low = {str(x).lower() for x in cur}
                for item in raw.get(list_fld) or []:
                    if str(item).lower() not in seen_low:
                        seen_low.add(str(item).lower())
                        cur.append(item)
                existing[list_fld] = cur[:30]
            seen_al = {a.lower() for a in existing["aliases"]}
            for a in rec_aliases:
                if a.lower() not in seen_al:
                    seen_al.add(a.lower())
                    existing["aliases"].append(a)

    return sorted(by_slug.values(), key=lambda x: x["name"].lower())


def clean_station_display_name(raw_station: str) -> str:
    """Strip per-transformer / bay suffixes so transformer rows merge into one clean station record."""
    s = normalize_place_name(raw_station)
    # Remove leading transformer specs like "31.5MVA power transformer -01 of "
    s = re.sub(r"^\d+(?:\.\d+)?\s*mva\s+(?:power\s+)?transformer\s*[-#]?\s*\d*\s*(?:of|,)?\s*", "", s, flags=re.I)
    # Remove trailing transformer/bank/side annotations
    s = re.sub(r"\s*\(?\s*\d+(?:\.\d+)?\s*mva\s*(?:power\s*)?(?:trf?|transformer)?[-#\s]*\d*\s*\)?", "", s, flags=re.I)
    s = re.sub(r"\s*\b(?:trf?|transformer|bank)[-\s]*\d+[a-z]?\b", "", s, flags=re.I)
    s = re.sub(r"\s*\(\s*66/11\s*kv\s*side\s*\)", "", s, flags=re.I)
    s = re.sub(r"\s*\(\s*220\s*kv\s*bus\s*shutdown.*?\)", "", s, flags=re.I)
    return clean_whitespace(s).strip(" ,;:-")


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def format_osm_voltage(raw_voltage: str) -> str:
    if not raw_voltage:
        return ""
    parts: list[str] = []
    for tok in re.split(r"[;,/\s]+", raw_voltage):
        if tok.isdigit():
            kv = int(tok) // 1000
            if kv > 0:
                parts.append(str(kv))
    if not parts:
        return raw_voltage
    # Sort descending e.g. 220/66/11 kV
    uniq = sorted({int(p) for p in parts}, reverse=True)
    return "/".join(str(v) for v in uniq) + " kV"


def extract_voltage_from_name(name: str) -> str:
    m = VOLTAGE_RE.search(name or "")
    if not m:
        return ""
    return m.group(1) + " kV"


def parse_load_info(raw_load: str, station_name: str = "", reason: str = "") -> tuple[str, str]:
    """Extract (peak_load_mw, transformer_capacity_mva) strings cleanly."""
    peak_mw = ""
    cap_mva = ""

    for src in (station_name, reason, raw_load):
        m_mva = MVA_CONFIG_RE.search(src or "")
        if m_mva and not cap_mva:
            cap_mva = re.sub(r"\s+", " ", m_mva.group(1)).upper().replace("X", "×")

    cleaned_load = clean_whitespace(raw_load)
    if cleaned_load and cleaned_load.lower() not in ("nil", "nill", "0", "no", "none", "all feederss", "all feeders"):
        m = LOAD_MW_RE.search(cleaned_load)
        if m:
            unit = m.group(2).upper()
            if unit == "MW":
                peak_mw = f"{m.group(1)} MW"
            elif unit == "MVA" and not cap_mva:
                cap_mva = f"{m.group(1)} MVA"
        elif re.fullmatch(r"\d+(?:\.\d+)?", cleaned_load):
            val = float(cleaned_load)
            if 0.5 <= val <= 500:
                peak_mw = f"{cleaned_load} MW"

    return peak_mw, cap_mva


def _split_areas(raw_areas: str) -> list[str]:
    if not raw_areas:
        return []
    low = raw_areas.strip().lower()
    if low in ("nil", "nill", "none", "no load affected", "no load will be affected", "all feeders"):
        return []
    # Strip boilerplate prefixes
    cleaned = re.sub(
        r"^(?:areas\s+feeding\s+from[^:]*:?|all\s+areas\s+feeding\s+from[^:]*:?|surrounding\s+areas\s+of\s+)",
        "",
        raw_areas,
        flags=re.I,
    )
    cleaned = re.sub(r"\b(?:and\s+surrounding\s+areas?|etc\.?|nearby\s+areas?)\b", "", cleaned, flags=re.I)
    parts = re.split(r"[,;\n•|]+|\s+&\s+", cleaned)
    out: list[str] = []
    seen: set[str] = set()
    for p in parts:
        p = re.sub(r"^\d+\)\s*", "", p).strip(" .:-")
        if len(p) < 3 or len(p) > 55:
            continue
        if any(skip in p.lower() for skip in ("no load", "load change over", "will be affected", "alternate power")):
            continue
        norm = normalize_place_name(p)
        if not norm:
            continue
        k = norm.lower()
        if k not in seen:
            seen.add(k)
            out.append(norm)
    return out[:25]


def _split_feeders(raw_feeders: str) -> list[str]:
    if not raw_feeders:
        return []
    low = raw_feeders.strip().lower()
    if low in ("all", "all feeders", "all 11kv feeders", "nil", "nill"):
        return ["All 11 kV feeders"]
    parts = re.split(r"[,;\n]+", raw_feeders)
    out: list[str] = []
    seen: set[str] = set()
    for p in parts:
        p = clean_whitespace(p).strip(" ,;-.")
        if 2 <= len(p) <= 45:
            k = p.lower()
            if k not in seen:
                seen.add(k)
                out.append(p)
    return out[:12]


def _is_bengaluru_record(zone: str, circle: str, division: str, station: str) -> bool:
    hay = f"{zone} {circle} {division} {station}".lower()
    if any(k in hay for k in NON_BENGALURU_KEYWORDS):
        return False
    return any(
        k in hay
        for k in (
            "bmaz",
            "brc",
            "bengaluru",
            "bangalore",
            "hebbal",
            "peenya",
            "hoody",
            "hoodi",
            "whitefield",
            "koramangala",
            "indiranagar",
            "jayanagar",
            "hsr",
            "kengeri",
            "shivajinagar",
            "malleshwaram",
            "rajajinagar",
            "yelahanka",
            "rr nagar",
            "bial",
            "devanahalli",
            "devanhalli",
            "chandapura",
            "anekal",
            "nelamangala",
            "somanahalli",
            "yarandanahalli",
            "vidhana",
            "east",
            "west",
            "north",
            "south",
        )
    )


def fetch_osm_bengaluru_substations(
    session: requests.Session | None = None,
    timeout: int = 25,
) -> list[dict[str, Any]]:
    """Fetch named Bengaluru power substations with lat/lon and voltage from OpenStreetMap."""
    sess = session or build_http_session()
    s, w, n, e = BENGALURU_BBOX
    query = (
        f"[out:json][timeout:25];("
        f'node["power"="substation"]["name"]({s},{w},{n},{e});'
        f'way["power"="substation"]["name"]({s},{w},{n},{e});'
        f");out center tags;"
    )
    for ep in OVERPASS_ENDPOINTS:
        try:
            resp = sess.post(
                ep,
                data={"data": query},
                timeout=timeout,
                headers={"Accept": "application/json", "User-Agent": "BESCOMOutageTracker/1.0"},
            )
            if resp.status_code != 200 or len(resp.content) < 1000:
                continue
            data = resp.json()
            out: list[dict[str, Any]] = []
            seen_keys: set[str] = set()
            for el in data.get("elements") or []:
                tags = el.get("tags") or {}
                raw_name = clean_whitespace(tags.get("name"))
                if not raw_name or raw_name.lower() in GENERIC_OSM_NAMES:
                    continue
                if "rmu" in raw_name.lower() or "traction" in raw_name.lower():
                    continue
                lat = el.get("lat") or (el.get("center") or {}).get("lat")
                lon = el.get("lon") or (el.get("center") or {}).get("lon")
                if lat is None or lon is None:
                    continue
                key = canonical_station_key(raw_name) or raw_name.lower()
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                voltage = format_osm_voltage(tags.get("voltage") or "") or extract_voltage_from_name(raw_name)
                out.append(
                    {
                        "name": normalize_place_name(raw_name),
                        "key": key,
                        "lat": round(float(lat), 5),
                        "lon": round(float(lon), 5),
                        "voltage": voltage,
                        "operator": clean_whitespace(tags.get("operator")) or "KPTCL / BESCOM",
                    }
                )
            return out
        except Exception:
            continue
    return []


def extract_bescom_excel_stations(files: list[Any]) -> list[dict[str, Any]]:
    """Deterministically parse Bengaluru substation metadata from official BESCOM .xlsx files."""
    by_key: dict[str, dict[str, Any]] = {}

    for f in files:
        if getattr(f, "extension", "") != ".xlsx" or not getattr(f, "content", b""):
            continue
        try:
            with zipfile.ZipFile(io.BytesIO(f.content)) as zf:
                ss: list[str] = []
                if "xl/sharedStrings.xml" in zf.namelist():
                    root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
                    ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
                    for si in root.findall("s:si", ns):
                        ss.append("".join(t.text or "" for t in si.findall(".//s:t", ns)))

                sheet_names = sorted(
                    n for n in zf.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")
                )
                ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
                for sh in sheet_names:
                    root = ET.fromstring(zf.read(sh))
                    for row in root.findall(".//s:row", ns):
                        vals: list[str] = []
                        for c in row.findall("s:c", ns):
                            t = c.attrib.get("t")
                            v = c.find("s:v", ns)
                            val = v.text if v is not None and v.text is not None else ""
                            if t == "s" and val.isdigit() and int(val) < len(ss):
                                val = ss[int(val)]
                            vals.append(clean_whitespace(val))
                        if len(vals) < 10 or not vals[0].isdigit():
                            continue
                        kptcl_circle, kptcl_div = vals[1], vals[2]
                        zone, circle, division = vals[3], vals[4], vals[5]
                        raw_station = vals[6]
                        raw_feeders = vals[7] if len(vals) > 7 else ""
                        reason = vals[13] if len(vals) > 13 else ""
                        raw_areas = vals[15] if len(vals) > 15 else ""
                        raw_load = vals[16] if len(vals) > 16 else ""

                        if not raw_station or raw_station.lower() in ("all", "nil", "nill"):
                            continue
                        if "bay at" in raw_station.lower() or "idle charged" in raw_station.lower() or "line bay" in raw_station.lower():
                            continue
                        if not _is_bengaluru_record(zone, circle, division, raw_station):
                            continue

                        station_clean = clean_station_display_name(raw_station)
                        st_key = canonical_station_key(station_clean)
                        if len(st_key) < 3:
                            continue

                        peak_mw, cap_mva = parse_load_info(raw_load, raw_station, reason)
                        voltage = extract_voltage_from_name(station_clean)
                        areas = _split_areas(raw_areas)
                        feeders = _split_feeders(raw_feeders)

                        # Capture any downstream 66kV stations listed under a 220kV upstream row
                        downstream: list[str] = []
                        if "220" in voltage:
                            for m in re.finditer(r"(?:66/11\s*kv|66\s*kv)\s+[A-Za-z0-9 .&/-]{3,35}", raw_areas, re.I):
                                ds = normalize_place_name(m.group(0))
                                if ds and ds not in downstream:
                                    downstream.append(ds)

                        if st_key not in by_key:
                            by_key[st_key] = {
                                "name": station_clean,
                                "slug": slugify(station_clean),
                                "key": st_key,
                                "voltage": voltage or "66/11 kV",
                                "zone": zone,
                                "circle": circle,
                                "division": normalize_place_name(division),
                                "kptcl_circle": kptcl_circle,
                                "kptcl_division": kptcl_div,
                                "peak_load_mw": peak_mw,
                                "capacity_mva": cap_mva,
                                "feeders": feeders,
                                "areas": areas,
                                "downstream_stations": downstream,
                                "upstream_station": "",
                                "upstream_source": "",
                                "operator": "KPTCL / BESCOM",
                                "lat": None,
                                "lon": None,
                                "sources": ["BESCOM Official Line Clear"],
                            }
                        else:
                            cur = by_key[st_key]
                            if not cur["peak_load_mw"] and peak_mw:
                                cur["peak_load_mw"] = peak_mw
                            if not cur["capacity_mva"] and cap_mva:
                                cur["capacity_mva"] = cap_mva
                            if not cur["division"] and division:
                                cur["division"] = normalize_place_name(division)
                            for a in areas:
                                if a.lower() not in {x.lower() for x in cur["areas"]}:
                                    cur["areas"].append(a)
                            for fd in feeders:
                                if fd.lower() not in {x.lower() for x in cur["feeders"]}:
                                    cur["feeders"].append(fd)
                            for ds in downstream:
                                if ds.lower() not in {x.lower() for x in cur["downstream_stations"]}:
                                    cur["downstream_stations"].append(ds)
        except Exception:
            continue

    return list(by_key.values())


def merge_station_directory(
    bescom_stations: list[dict[str, Any]],
    osm_stations: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Merge BESCOM Excel station records with OpenStreetMap coordinates & upstream 220 kV links."""
    merged: dict[str, dict[str, Any]] = {s["key"]: dict(s) for s in bescom_stations}

    # 1. Attach OSM coordinates/voltage to matching BESCOM stations, or add OSM-only stations
    for osm in osm_stations:
        ok = osm["key"]
        matched_key: str | None = None
        if ok in merged:
            matched_key = ok
        else:
            for bk in merged:
                if len(ok) >= 4 and len(bk) >= 4 and (ok in bk or bk in ok):
                    matched_key = bk
                    break

        if matched_key:
            st = merged[matched_key]
            if st["lat"] is None:
                st["lat"] = osm["lat"]
                st["lon"] = osm["lon"]
            if osm["voltage"] and (not st["voltage"] or len(osm["voltage"]) > len(st["voltage"])):
                st["voltage"] = osm["voltage"]
            if "OpenStreetMap" not in st["sources"]:
                st["sources"].append("OpenStreetMap")
        else:
            # Keep OSM substations with clear voltage or KPTCL/BESCOM operator
            if osm["voltage"] or any(o in osm["operator"].lower() for o in ("kptcl", "bescom")):
                merged[ok] = {
                    "name": osm["name"],
                    "slug": slugify(osm["name"]),
                    "key": ok,
                    "voltage": osm["voltage"] or "66/11 kV",
                    "zone": "Bengaluru",
                    "circle": "",
                    "division": "",
                    "kptcl_circle": "",
                    "kptcl_division": "",
                    "peak_load_mw": "",
                    "capacity_mva": "",
                    "feeders": [],
                    "areas": [normalize_place_name(ok.title())] if len(ok) >= 4 else [],
                    "downstream_stations": [],
                    "upstream_station": "",
                    "upstream_source": "",
                    "operator": osm["operator"],
                    "lat": osm["lat"],
                    "lon": osm["lon"],
                    "sources": ["OpenStreetMap"],
                }

    stations = list(merged.values())

    # 2. Propagate official upstream 220 kV links from explicit downstream_stations lists
    for st in stations:
        if "220" in (st.get("voltage") or "") and st.get("downstream_stations"):
            for ds in st["downstream_stations"]:
                ds_key = canonical_station_key(ds)
                for other in stations:
                    if other["key"] == st["key"]:
                        continue
                    if ds_key and (ds_key == other["key"] or (len(ds_key) >= 4 and ds_key in other["key"])):
                        other["upstream_station"] = st["name"]
                        other["upstream_source"] = "official"

    # 3. For geo-located 66/11 kV stations without an official upstream link, note nearest 220/400 kV station
    tx_stations = [
        s for s in stations
        if s.get("lat") is not None and any(v in (s.get("voltage") or "") for v in ("220", "400"))
    ]
    for st in stations:
        if st.get("upstream_station") or st.get("lat") is None:
            continue
        if any(v in (st.get("voltage") or "") for v in ("220", "400")):
            continue
        best_tx: dict[str, Any] | None = None
        best_d = 999.0
        for tx in tx_stations:
            d = haversine_km(st["lat"], st["lon"], tx["lat"], tx["lon"])
            if 0.05 < d < best_d:
                best_d = d
                best_tx = tx
        if best_tx and best_d <= 25.0:
            st["upstream_station"] = best_tx["name"]
            st["upstream_source"] = f"nearest_220kv ({best_d:.1f} km)"

    # Clean internal 'key' field, merge duplicates by canonical slug, and attach scoped .ics paths
    raw_list: list[dict[str, Any]] = []
    for st in sorted(stations, key=lambda x: x["name"].lower()):
        rec = {k: v for k, v in st.items() if k != "key"}
        raw_list.append(rec)
    return canonicalize_station_directory(raw_list)


def build_and_write_station_directory(
    out_path: Path,
    country: str = DEFAULT_COUNTRY,
    city: str = DEFAULT_CITY,
) -> dict[str, Any]:
    sess = build_http_session()
    files, _, _ = fetch_portal_documents(session=sess)
    bescom_stations = extract_bescom_excel_stations(files)
    osm_stations = fetch_osm_bengaluru_substations(session=sess)
    # Always merge public OSM seed coordinates for major Bengaluru KPTCL stations if Overpass is rate-limited
    existing_osm_keys = {s["key"] for s in osm_stations}
    for seed in PUBLIC_OSM_SEED_STATIONS:
        if seed["key"] not in existing_osm_keys:
            osm_stations.append(dict(seed))
    merged = canonicalize_station_directory(
        merge_station_directory(bescom_stations, osm_stations),
        country=country,
        city=city,
    )

    payload = {
        "generated_at_utc": now_utc_iso(),
        "country": slugify(country),
        "city": slugify(city),
        "region_path": f"{slugify(country)}/{slugify(city)}",
        "station_count": len(merged),
        "geo_located_count": sum(1 for s in merged if s.get("lat") is not None),
        "sources": [
            "Official BESCOM/KPTCL Line Clear Schedules",
            "OpenStreetMap (power=substation, Bengaluru)",
        ],
        "stations": merged,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description="Build prepopulated Bengaluru station directory JSON.")
    parser.add_argument("--output", type=Path, default=Path("docs/data/stations.json"))
    args = parser.parse_args()
    payload = build_and_write_station_directory(args.output)
    print(
        f"[station_directory] Wrote {payload['station_count']} Bengaluru stations "
        f"({payload['geo_located_count']} geo-located) -> {args.output}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
