"""Writes GitHub Pages static artifacts: hot JSON, monthly archives, analytics, status, and rolling .ics feeds."""

from __future__ import annotations

import json
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .archiver import compute_analytics, filter_rolling_window, update_monthly_archives
from .ics_builder import build_ics, group_events_for_canonical_feeds
from .models import DEFAULT_CITY, DEFAULT_COUNTRY, OutageEvent, now_ist, now_utc_iso, slugify
from .station_directory import canonicalize_station_directory

DEFAULT_HOT_PAST_DAYS = 30
DEFAULT_ICS_PAST_DAYS = 14
NOMINATIM_SEARCH_URL = "https://nominatim.openstreetmap.org/search"


def _clean_place_key(raw: str) -> str:
    s = re.sub(r"\(.*?\)", " ", str(raw or ""))
    s = re.sub(r"\b(?:400|220|110|66|33|11)\s*/\s*(?:220|110|66|33|11)(?:\s*/\s*11)?\s*kv\b", " ", s, flags=re.I)
    s = re.sub(r"\b(?:400|220|110|66|33|11)\s*kv\b", " ", s, flags=re.I)
    s = re.sub(
        r"\b(?:bescom|kptcl|muss|sub[-\s]?division|division|unit|power\s+distribution\s+cent(?:re|er)|"
        r"distribution\s+cent(?:re|er)|substation|station|r/s|s/s|feeder|circle|zone)\b",
        " ",
        s,
        flags=re.I,
    )
    s = re.sub(r"[^a-zA-Z0-9\s-]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def update_geocode_cache(
    data_dir: Path,
    events: list[OutageEvent],
    max_lookups: int = 15,
) -> dict[str, Any]:
    """Persistently cache Bengaluru coordinates for non-OSM locality/subdivision outage names."""
    cache_path = data_dir / "geocode_cache.json"
    cache: dict[str, Any] = load_json(cache_path, {})
    stations_doc = load_json(data_dir / "stations.json", {})
    known_cores: set[str] = set()
    for st in stations_doc.get("stations") or []:
        if st.get("lat") is not None and st.get("lon") is not None:
            core = _clean_place_key(st.get("name", "")).lower()
            if len(core) >= 4:
                known_cores.add(core)

    to_lookup: list[str] = []
    seen_q: set[str] = set()
    for ev in events:
        place = _clean_place_key(ev.station)
        key = place.lower()
        if len(key) < 3 or key in known_cores or key in cache or key in seen_q:
            continue
        seen_q.add(key)
        to_lookup.append(place)

    changed = False
    for place in to_lookup[:max_lookups]:
        key = place.lower()
        params = urllib.parse.urlencode(
            {
                "format": "jsonv2",
                "q": f"{place}, Bengaluru, Karnataka",
                "limit": 1,
                "viewbox": "77.30,13.30,77.90,12.70",
                "bounded": 1,
            }
        )
        req = urllib.request.Request(
            f"{NOMINATIM_SEARCH_URL}?{params}",
            headers={"User-Agent": "BESCOMOutageTracker/1.0", "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                rows = json.loads(resp.read().decode("utf-8"))
            if rows:
                cache[key] = {
                    "lat": round(float(rows[0]["lat"]), 5),
                    "lon": round(float(rows[0]["lon"]), 5),
                }
            else:
                cache[key] = None
            changed = True
        except Exception:
            pass
        time.sleep(1.05)

    if changed or not cache_path.exists():
        write_json(cache_path, dict(sorted(cache.items())))
    return cache


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def write_site_artifacts(
    docs_dir: Path,
    events: list[OutageEvent],
    seen_files: dict[str, Any],
    status_report: dict[str, Any],
    hot_past_days: int = DEFAULT_HOT_PAST_DAYS,
    ics_past_days: int = DEFAULT_ICS_PAST_DAYS,
    geocode_missing: bool = False,
    country: str = DEFAULT_COUNTRY,
    city: str = DEFAULT_CITY,
) -> dict[str, Any]:
    """Write tiered JSON datasets (hot + monthly archive + analytics), status.json, and region-scoped .ics feeds.

    Feed URL layout (multi-country / multi-city ready):
      feeds/<country>/<city>/all.ics
      feeds/<country>/<city>/station/<canonical-slug>.ics
      feeds/<country>/<city>/division/<slug>.ics

    Key guarantee: Every canonical station in stations.json AND every station/division ever seen
    across archives keeps a valid .ics file (even an empty ~300-byte VCALENDAR when 0 cuts fall
    in the rolling window) so calendar subscriptions never 404.
    """
    country_slug = slugify(country)
    city_slug = slugify(city)
    region_rel = f"{country_slug}/{city_slug}"

    data_dir = docs_dir / "data"
    archive_dir = data_dir / "archive"
    feeds_dir = docs_dir / "feeds"
    region_feeds_dir = feeds_dir / country_slug / city_slug
    div_dir = region_feeds_dir / "division"
    station_dir = region_feeds_dir / "station"
    for d in (data_dir, archive_dir, feeds_dir, region_feeds_dir, div_dir, station_dir):
        d.mkdir(parents=True, exist_ok=True)

    generated_at = now_utc_iso()
    today_ymd = now_ist().strftime("%Y-%m-%d")

    # 0. Load & canonicalize station directory (if present) so every station gets a permanent .ics feed
    stations_path = data_dir / "stations.json"
    station_directory: list[dict[str, Any]] = []
    if stations_path.exists():
        st_doc = load_json(stations_path, {})
        raw_stations = st_doc.get("stations") if isinstance(st_doc, dict) else []
        if isinstance(raw_stations, list) and raw_stations:
            station_directory = canonicalize_station_directory(
                raw_stations, country=country_slug, city=city_slug
            )
            st_doc["country"] = country_slug
            st_doc["city"] = city_slug
            st_doc["region_path"] = region_rel
            st_doc["station_count"] = len(station_directory)
            st_doc["geo_located_count"] = sum(1 for s in station_directory if s.get("lat") is not None)
            st_doc["stations"] = station_directory
            write_json(stations_path, st_doc)
    dir_slugs = {s["slug"]: s for s in station_directory}

    # 1. Permanently archive all events by YYYY-MM and compute lightweight analytics.json
    all_historical, archive_index = update_monthly_archives(archive_dir, events)
    analytics = compute_analytics(all_historical)
    write_json(data_dir / "analytics.json", analytics)

    # 2. Hot window for fast website initial load (default: last 30 days + all upcoming)
    hot_events = filter_rolling_window(all_historical, past_days=hot_past_days)
    if geocode_missing:
        update_geocode_cache(data_dir, hot_events)
    upcoming_count = sum(1 for ev in hot_events if (ev.end_date or ev.date) >= today_ymd)

    write_json(
        data_dir / "all.json",
        {
            "generated_at_utc": generated_at,
            "country": country_slug,
            "city": city_slug,
            "region_path": region_rel,
            "window_past_days": hot_past_days,
            "event_count": len(hot_events),
            "upcoming_count": upcoming_count,
            "total_archived_events": len(all_historical),
            "events": [ev.to_dict() for ev in hot_events],
        },
    )

    # 3. Rolling window for lean .ics feeds (default: last 14 days + all upcoming)
    ics_events = filter_rolling_window(all_historical, past_days=ics_past_days)

    # Group all-time + rolling ICS + hot events against canonical stations (with upstream 220 kV & area routing)
    hist_divs, hist_stations = group_events_for_canonical_feeds(all_historical, station_directory)
    ics_divs, ics_stations = group_events_for_canonical_feeds(ics_events, station_directory)
    hot_divs, hot_stations = group_events_for_canonical_feeds(hot_events, station_directory)

    all_ics_content = build_ics(ics_events, f"BESCOM Scheduled Power Outages ({city_slug.title()} - All)")
    (region_feeds_dir / "all.ics").write_text(all_ics_content, encoding="utf-8")
    # Keep root feeds/all.ics synced for top-level compatibility
    (feeds_dir / "all.ics").write_text(all_ics_content, encoding="utf-8")

    div_index: list[dict[str, Any]] = []
    for slug, (label, hist_evs) in sorted(hist_divs.items(), key=lambda x: x[1][0].lower()):
        fname = f"{slug}.ics"
        active_ics_evs = ics_divs[slug][1] if slug in ics_divs else []
        active_hot_evs = hot_divs[slug][1] if slug in hot_divs else []
        (div_dir / fname).write_text(
            build_ics(active_ics_evs, f"BESCOM Power Outages - {label}"),
            encoding="utf-8",
        )
        div_index.append(
            {
                "slug": slug,
                "name": label,
                "event_count": len(active_hot_evs),
                "total_archived_count": len(hist_evs),
                "upcoming_count": sum(1 for e in active_hot_evs if (e.end_date or e.date) >= today_ymd),
                "ics_path": f"feeds/{region_rel}/division/{fname}",
            }
        )

    sub_index: list[dict[str, Any]] = []
    for slug, (label, hist_evs, _hist_up) in sorted(hist_stations.items(), key=lambda x: x[1][0].lower()):
        fname = f"{slug}.ics"
        active_ics_evs, active_ics_up = (
            (ics_stations[slug][1], ics_stations[slug][2]) if slug in ics_stations else ([], set())
        )
        active_hot_evs = hot_stations[slug][1] if slug in hot_stations else []
        (station_dir / fname).write_text(
            build_ics(
                active_ics_evs,
                f"BESCOM Power Outages - {label}",
                upstream_event_ids=active_ics_up,
            ),
            encoding="utf-8",
        )
        sub_areas: list[str] = []
        seen_a: set[str] = set()
        if slug in dir_slugs:
            for a in dir_slugs[slug].get("areas") or []:
                k = str(a).lower()
                if k not in seen_a:
                    seen_a.add(k)
                    sub_areas.append(str(a))
        for e in hist_evs:
            for a in e.areas:
                k = a.lower()
                if k not in seen_a:
                    seen_a.add(k)
                    sub_areas.append(a)
        sub_index.append(
            {
                "slug": slug,
                "name": label,
                "in_directory": slug in dir_slugs,
                "event_count": len(active_hot_evs),
                "total_archived_count": len(hist_evs),
                "upcoming_count": sum(1 for e in active_hot_evs if (e.end_date or e.date) >= today_ymd),
                "ics_path": f"feeds/{region_rel}/station/{fname}",
                "areas": sub_areas[:30],
            }
        )

    index_payload = {
        "generated_at_utc": generated_at,
        "country": country_slug,
        "city": city_slug,
        "region_path": region_rel,
        "all_ics_path": f"feeds/{region_rel}/all.ics",
        "station_feed_prefix": f"feeds/{region_rel}/station/",
        "division_feed_prefix": f"feeds/{region_rel}/division/",
        "hot_window_past_days": hot_past_days,
        "ics_window_past_days": ics_past_days,
        "archive_index_path": "data/archive/index.json",
        "analytics_path": "data/analytics.json",
        "divisions": div_index,
        "substations": sub_index,
    }
    write_json(data_dir / "index.json", index_payload)

    # 4. seen_files.json + status.json
    write_json(data_dir / "seen_files.json", seen_files)
    status_report["total_events"] = len(hot_events)
    status_report["total_archived_events"] = len(all_historical)
    status_report["archived_months"] = archive_index["month_count"]
    status_report["upcoming_events"] = upcoming_count
    write_json(data_dir / "status.json", status_report)

    return index_payload
