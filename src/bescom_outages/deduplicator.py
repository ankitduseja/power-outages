"""Canonical deduplication and multi-source merging for 2A (portal) + 2B (news) events."""

from __future__ import annotations

from datetime import date, timedelta

from .models import (
    OutageEvent,
    SOURCE_PRIORITY,
    SourceAttribution,
    build_event_id,
    canonical_station_key,
    normalize_place_name,
    now_ist,
)


def _time_to_minutes(hm: str) -> int:
    h, m = hm.split(":")
    return int(h) * 60 + int(m)


def _times_match(a: OutageEvent, b: OutageEvent, tolerance_minutes: int = 90) -> bool:
    """Return True if two same-date events overlap or start within ±tolerance_minutes."""
    a_start, a_end = _time_to_minutes(a.start_time), _time_to_minutes(a.end_time)
    b_start, b_end = _time_to_minutes(b.start_time), _time_to_minutes(b.end_time)
    if a_end <= a_start:
        a_end = 24 * 60
    if b_end <= b_start:
        b_end = 24 * 60

    # Overlap check
    if max(a_start, b_start) < min(a_end, b_end):
        return True
    # Close start-time check (e.g. press says 10:00, KPTCL says 11:00)
    return abs(a_start - b_start) <= tolerance_minutes


def _station_keys(ev: OutageEvent) -> set[str]:
    keys: set[str] = set()
    for s in [ev.station, *ev.substations]:
        k = canonical_station_key(s)
        if len(k) >= 3:
            keys.add(k)
    return keys


def _area_keys(ev: OutageEvent) -> set[str]:
    keys: set[str] = set()
    for a in ev.areas:
        k = normalize_place_name(a).lower()
        if len(k) >= 3:
            keys.add(k)
    return keys


def events_are_duplicates(a: OutageEvent, b: OutageEvent) -> bool:
    """Determine whether two OutageEvents represent the same real-world scheduled outage."""
    if a.date != b.date:
        return False
    if not _times_match(a, b):
        return False

    a_stations = _station_keys(a)
    b_stations = _station_keys(b)

    # 1. Direct or substring substation key match (catches upstream 220kV listing downstream 66kV)
    if a_stations & b_stations:
        return True
    for sa in a_stations:
        for sb in b_stations:
            if len(sa) >= 5 and len(sb) >= 5 and (sa in sb or sb in sa):
                return True

    # 2. Area-list overlap (catches news articles that omit official MUSS name)
    a_areas = _area_keys(a)
    b_areas = _area_keys(b)
    if a_areas and b_areas:
        shared = a_areas & b_areas
        smaller = min(len(a_areas), len(b_areas))
        if len(shared) >= 2 or (len(shared) == 1 and smaller <= 2):
            return True

    return False


def _merge_string_lists(first: list[str], second: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for val in [*first, *second]:
        norm = normalize_place_name(val)
        if not norm:
            continue
        key = norm.lower()
        if key not in seen:
            seen.add(key)
            out.append(norm)
    return out


def _merge_sources(
    primary_sources: list[SourceAttribution],
    secondary_sources: list[SourceAttribution],
) -> list[SourceAttribution]:
    merged: list[SourceAttribution] = []
    seen: set[tuple[str, str, str]] = set()
    # Sort portal sources ahead of news sources
    combined = sorted(
        [*primary_sources, *secondary_sources],
        key=lambda s: -SOURCE_PRIORITY.get(s.source_type, 0),
    )
    for src in combined:
        key = (src.source_type, src.source_url.strip(), src.source_label.strip().lower())
        if key not in seen:
            seen.add(key)
            merged.append(src)
    return merged


def _richness_score(ev: OutageEvent) -> tuple[int, int, int]:
    return (
        SOURCE_PRIORITY.get(ev.source_type, 0),
        len(ev.substations) + len(ev.areas),
        len(ev.reason),
    )


def merge_two_events(a: OutageEvent, b: OutageEvent) -> OutageEvent:
    """Merge duplicate events, letting BESCOM Portal take precedence over Web News."""
    primary, secondary = (a, b) if _richness_score(a) >= _richness_score(b) else (b, a)

    sources = _merge_sources(primary.sources, secondary.sources)
    source_types = {s.source_type for s in sources}

    primary_src = sources[0] if sources else SourceAttribution(
        source_type=primary.source_type,
        source_label=primary.source_label,
        source_url=primary.source_url,
    )
    display_label = primary_src.source_label
    if "bescom_portal" in source_types and "web_news" in source_types and "+ News" not in display_label:
        display_label = f"{display_label} + News"

    return OutageEvent(
        id=build_event_id(primary.date, primary.station, primary.start_time),
        date=primary.date,
        end_date=max(primary.end_date, secondary.end_date),
        start_time=primary.start_time,
        end_time=primary.end_time,
        start_iso=primary.start_iso,
        end_iso=primary.end_iso,
        station=primary.station,
        zone=primary.zone or secondary.zone,
        circle=primary.circle or secondary.circle,
        division=primary.division or secondary.division,
        substations=_merge_string_lists(primary.substations, secondary.substations),
        feeders=_merge_string_lists(primary.feeders, secondary.feeders),
        areas=_merge_string_lists(primary.areas, secondary.areas),
        reason=primary.reason or secondary.reason,
        alternate_supply=primary.alternate_supply or secondary.alternate_supply,
        source_type=primary_src.source_type,
        source_label=display_label,
        source_url=primary_src.source_url,
        sources=sources,
    )


def deduplicate_events(events: list[OutageEvent]) -> list[OutageEvent]:
    """Deduplicate and merge a list of OutageEvents deterministically, sorted by date & time."""
    # Process higher-priority sources first so canonical fields stay stable
    ordered = sorted(
        events,
        key=lambda e: (-SOURCE_PRIORITY.get(e.source_type, 0), e.date, e.start_time, e.station.lower()),
    )
    merged: list[OutageEvent] = []
    for ev in ordered:
        matched_idx: int | None = None
        for idx, existing in enumerate(merged):
            if events_are_duplicates(existing, ev):
                matched_idx = idx
                break
        if matched_idx is not None:
            merged[matched_idx] = merge_two_events(merged[matched_idx], ev)
        else:
            merged.append(ev)

    merged.sort(key=lambda e: (e.date, e.start_time, e.division.lower(), e.station.lower()))
    return merged


def prune_old_events(
    events: list[OutageEvent],
    keep_past_days: int = 90,
    reference_date: date | None = None,
) -> list[OutageEvent]:
    """Drop events older than keep_past_days to keep published feeds lightweight."""
    ref = reference_date or now_ist().date()
    cutoff = (ref - timedelta(days=keep_past_days)).strftime("%Y-%m-%d")
    return [ev for ev in events if ev.end_date >= cutoff]
