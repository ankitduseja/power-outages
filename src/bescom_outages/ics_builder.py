"""RFC 5545 iCalendar (.ics) generator with Asia/Kolkata timezone and explicit source attribution."""

from __future__ import annotations

from datetime import datetime, timezone
import re
from typing import Any

from .models import OutageEvent, canonical_station_key, canonical_station_slug, slugify

VTIMEZONE_IST = """\
BEGIN:VTIMEZONE\r
TZID:Asia/Kolkata\r
BEGIN:STANDARD\r
DTSTART:19700101T000000\r
TZOFFSETFROM:+0530\r
TZOFFSETTO:+0530\r
TZNAME:IST\r
END:STANDARD\r
END:VTIMEZONE"""


def _ics_escape(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\n", "\\n")
        .replace(",", "\\,")
        .replace(";", "\\;")
    )


def _fold_line(line: str, limit: int = 75) -> str:
    """Fold a single ICS content line to <= 75 UTF-8 octets per RFC 5545."""
    raw = line.encode("utf-8")
    if len(raw) <= limit:
        return line
    parts: list[str] = []
    cur = ""
    cur_bytes = 0
    max_len = limit
    for ch in line:
        ch_len = len(ch.encode("utf-8"))
        if cur_bytes + ch_len > max_len:
            parts.append(cur)
            cur = " " + ch
            cur_bytes = 1 + ch_len
            max_len = limit
        else:
            cur += ch
            cur_bytes += ch_len
    if cur:
        parts.append(cur)
    return "\r\n".join(parts)


def _format_local_dt(date_ymd: str, time_hm: str) -> str:
    return f"{date_ymd.replace('-', '')}T{time_hm.replace(':', '')}00"


def _short_source_tag(ev: OutageEvent) -> str:
    types = {s.source_type for s in ev.sources} or {ev.source_type}
    if "bescom_portal" in types and "web_news" in types:
        return "BESCOM Portal + News"
    if "bescom_portal" in types:
        return "BESCOM Portal"
    return "News / Press"


def _build_description(ev: OutageEvent, is_upstream: bool = False) -> str:
    lines: list[str] = []
    if is_upstream:
        lines.append("Note: Upstream high-voltage (220/400 kV) outage affecting this station.")
    lines.append(f"Source: {ev.source_label}")
    if ev.sources:
        for idx, src in enumerate(ev.sources, start=1):
            prefix = f"Source {idx}" if len(ev.sources) > 1 else "Source Link"
            doc_note = f" ({src.source_document})" if src.source_document else ""
            if src.source_url:
                lines.append(f"{prefix}: {src.source_label}{doc_note} - {src.source_url}")
            else:
                lines.append(f"{prefix}: {src.source_label}{doc_note}")
    elif ev.source_url:
        lines.append(f"Source Link: {ev.source_url}")

    lines.append(f"Station: {ev.station}")
    if ev.division:
        div_parts = [p for p in (ev.zone, ev.circle, ev.division) if p]
        lines.append(f"Division: {' / '.join(div_parts)}")
    if ev.substations:
        lines.append(f"Substations: {', '.join(ev.substations)}")
    if ev.feeders:
        lines.append(f"Feeders: {', '.join(ev.feeders)}")
    if ev.areas:
        lines.append(f"Affected Areas: {', '.join(ev.areas)}")
    if ev.reason:
        lines.append(f"Reason: {ev.reason}")
    if ev.alternate_supply:
        lines.append(f"Alternate Supply: {ev.alternate_supply}")
    return "\n".join(lines)


def build_ics(
    events: list[OutageEvent],
    calendar_name: str,
    dtstamp_utc: str | None = None,
    upstream_event_ids: set[str] | None = None,
) -> str:
    """Render a list of OutageEvents into an RFC 5545 iCalendar string."""
    stamp = dtstamp_utc or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    upstream_ids = upstream_event_ids or set()
    lines: list[str] = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//BESCOM Outages Tracker//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        _fold_line(f"X-WR-CALNAME:{_ics_escape(calendar_name)}"),
        "X-WR-TIMEZONE:Asia/Kolkata",
        "REFRESH-INTERVAL;VALUE=DURATION:PT6H",
        "X-PUBLISHED-TTL:PT6H",
        VTIMEZONE_IST,
    ]

    for ev in events:
        tag = _short_source_tag(ev)
        is_up = ev.id in upstream_ids
        prefix = "Power Cut [Upstream]" if is_up else "Power Cut"
        summary = f"{prefix}: {ev.station} [{tag}]"
        description = _build_description(ev, is_upstream=is_up)
        location = ", ".join(ev.areas[:6]) if ev.areas else (ev.division or ev.station)

        lines.append("BEGIN:VEVENT")
        lines.append(_fold_line(f"UID:{ev.id}@bescom-outages"))
        lines.append(f"DTSTAMP:{stamp}")
        lines.append(f"DTSTART;TZID=Asia/Kolkata:{_format_local_dt(ev.date, ev.start_time)}")
        lines.append(f"DTEND;TZID=Asia/Kolkata:{_format_local_dt(ev.end_date, ev.end_time)}")
        lines.append(_fold_line(f"SUMMARY:{_ics_escape(summary)}"))
        lines.append(_fold_line(f"DESCRIPTION:{_ics_escape(description)}"))
        if location:
            lines.append(_fold_line(f"LOCATION:{_ics_escape(location)}"))
        if ev.source_url:
            lines.append(_fold_line(f"URL:{ev.source_url}"))
        lines.append(f"CATEGORIES:BESCOM,Power Outage,{_ics_escape(tag)}")
        lines.append("END:VEVENT")

    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


def _whole_word_match(haystack: str, needle: str) -> bool:
    if not haystack or not needle or len(needle) < 4:
        return False
    return bool(re.search(rf"(?:^|\b){re.escape(needle)}(?:\b|$)", haystack, re.I))


def _is_high_voltage_label(label: str) -> bool:
    return bool(re.search(r"\b(?:220|400)\s*(?:/|\s)?\s*(?:220|66|33|kv)?\b", label or "", re.I))


def group_events_for_canonical_feeds(
    events: list[OutageEvent],
    station_directory: list[dict[str, Any]] | None = None,
) -> tuple[
    dict[str, tuple[str, list[OutageEvent]]],
    dict[str, tuple[str, list[OutageEvent], set[str]]],
]:
    """Group events by division slug and by canonical station slug.

    Returns:
      - by_division: {div_slug: (display_name, [events])}
      - by_station:  {station_slug: (display_name, [events], upstream_event_ids)}

    Features:
      1. Seeds every canonical station from station_directory (even with 0 events -> zero-404 .ics).
      2. Collapses raw BESCOM spelling variants (MUSS / S/S / R/S) onto one permanent station slug.
      3. Propagates 220/400 kV outages into officially linked downstream 66/11 kV station feeds
         (tagged in upstream_event_ids so summaries show [Upstream]).
      4. Routes locality-only news outages into the canonical station(s) serving those areas.
    """
    directory = station_directory or []
    by_division: dict[str, tuple[str, list[OutageEvent]]] = {}
    by_station: dict[str, tuple[str, list[OutageEvent], set[str]]] = {}
    station_event_ids: dict[str, set[str]] = {}

    # Build lookup indexes from canonical station directory
    key_to_slug: dict[str, str] = {}
    area_to_slugs: dict[str, list[str]] = {}
    upstream_to_downstreams: dict[str, set[str]] = {}
    hv_slugs: set[str] = set()

    for st in directory:
        c_slug = str(st.get("slug") or canonical_station_slug(st.get("name", ""))).strip()
        name = str(st.get("name") or c_slug).strip()
        if not c_slug or c_slug == "unknown":
            continue
        by_station[c_slug] = (name, [], set())
        station_event_ids[c_slug] = set()

        if _is_high_voltage_label(st.get("voltage", "")) or _is_high_voltage_label(name):
            hv_slugs.add(c_slug)

        for alias in [name, c_slug.replace("-", " "), *(st.get("aliases") or [])]:
            k = canonical_station_key(str(alias or ""))
            if len(k) >= 2 and k not in key_to_slug:
                key_to_slug[k] = c_slug

        for area in st.get("areas") or []:
            al = str(area or "").strip().lower()
            if len(al) >= 3:
                area_to_slugs.setdefault(al, [])
                if c_slug not in area_to_slugs[al]:
                    area_to_slugs[al].append(c_slug)

    def _resolve_station_slug(raw_name: str) -> str | None:
        if not raw_name:
            return None
        direct_slug = canonical_station_slug(raw_name)
        if direct_slug in by_station:
            return direct_slug
        ck = canonical_station_key(raw_name)
        if ck in key_to_slug:
            return key_to_slug[ck]
        if len(ck) >= 4:
            best_slug: str | None = None
            best_len = 0
            for k, sl in key_to_slug.items():
                if len(k) >= 4 and (_whole_word_match(ck, k) or _whole_word_match(k, ck)):
                    if len(k) > best_len:
                        best_len = len(k)
                        best_slug = sl
            if best_slug:
                return best_slug
        return None

    # Build official upstream -> downstream map
    for st in directory:
        c_slug = str(st.get("slug") or canonical_station_slug(st.get("name", ""))).strip()
        if c_slug not in by_station:
            continue
        if st.get("upstream_station") and str(st.get("upstream_source") or "").lower() == "official":
            up_slug = _resolve_station_slug(str(st["upstream_station"]))
            if up_slug and up_slug != c_slug:
                upstream_to_downstreams.setdefault(up_slug, set()).add(c_slug)
        for ds in st.get("downstream_stations") or []:
            ds_slug = _resolve_station_slug(str(ds))
            if ds_slug and ds_slug != c_slug:
                upstream_to_downstreams.setdefault(c_slug, set()).add(ds_slug)

    def _add_to_station(slug: str, display: str, ev: OutageEvent, is_upstream: bool = False) -> None:
        if slug not in by_station:
            by_station[slug] = (display, [], set())
            station_event_ids[slug] = set()
        if ev.id not in station_event_ids[slug]:
            station_event_ids[slug].add(ev.id)
            by_station[slug][1].append(ev)
        if is_upstream:
            by_station[slug][2].add(ev.id)

    for ev in events:
        if ev.division:
            d_slug = slugify(ev.division)
            if d_slug not in by_division:
                by_division[d_slug] = (ev.division, [])
            by_division[d_slug][1].append(ev)

        primary_slug = _resolve_station_slug(ev.station)
        primary_is_hv = _is_high_voltage_label(ev.station) or (primary_slug in hv_slugs if primary_slug else False)

        matched_canonical: set[str] = set()
        for idx, raw_sub in enumerate([ev.station, *ev.substations]):
            if not raw_sub:
                continue
            resolved = _resolve_station_slug(raw_sub)
            if resolved:
                is_up = bool(primary_is_hv and idx > 0 and resolved != primary_slug)
                _add_to_station(resolved, by_station[resolved][0], ev, is_upstream=is_up)
                matched_canonical.add(resolved)
                # If this matched a 220/400 kV station, inherit into officially linked downstream stations
                if primary_is_hv or resolved in hv_slugs:
                    for ds_slug in upstream_to_downstreams.get(resolved, set()):
                        _add_to_station(ds_slug, by_station[ds_slug][0], ev, is_upstream=True)
            else:
                # Fallback clean slug for stations not yet in stations.json
                fallback_slug = canonical_station_slug(raw_sub)
                if fallback_slug and fallback_slug != "unknown" and len(raw_sub) <= 75:
                    is_up = bool(primary_is_hv and idx > 0 and fallback_slug != canonical_station_slug(ev.station))
                    _add_to_station(fallback_slug, raw_sub, ev, is_upstream=is_up)

        # Route locality-only news (or unmatched locality mentions) to serving canonical stations
        if ev.source_type == "web_news" or not matched_canonical:
            area_candidates = list(ev.areas or [])
            if not matched_canonical:
                ck = canonical_station_key(ev.station)
                if len(ck) >= 3:
                    area_candidates.append(ck)
            for area in area_candidates:
                al = str(area or "").strip().lower()
                for c_slug in area_to_slugs.get(al, []):
                    _add_to_station(c_slug, by_station[c_slug][0], ev, is_upstream=False)

    return by_division, by_station


def group_events_for_feeds(
    events: list[OutageEvent],
) -> tuple[dict[str, tuple[str, list[OutageEvent]]], dict[str, tuple[str, list[OutageEvent]]]]:
    """Backwards-compatible helper grouping events by division and raw substation slug."""
    by_div, by_st = group_events_for_canonical_feeds(events, station_directory=[])
    return by_div, {k: (lbl, evs) for k, (lbl, evs, _up) in by_st.items()}
