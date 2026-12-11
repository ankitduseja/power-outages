"""RFC 5545 iCalendar (.ics) generator with Asia/Kolkata timezone and explicit source attribution."""

from __future__ import annotations

from datetime import datetime, timezone

from .models import OutageEvent, slugify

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


def _build_description(ev: OutageEvent) -> str:
    lines: list[str] = [f"Source: {ev.source_label}"]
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
) -> str:
    """Render a list of OutageEvents into an RFC 5545 iCalendar string."""
    stamp = dtstamp_utc or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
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
        summary = f"Power Cut: {ev.station} [{tag}]"
        description = _build_description(ev)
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


def group_events_for_feeds(
    events: list[OutageEvent],
) -> tuple[dict[str, tuple[str, list[OutageEvent]]], dict[str, tuple[str, list[OutageEvent]]]]:
    """Group events by division slug and by substation slug (including downstream substations)."""
    by_division: dict[str, tuple[str, list[OutageEvent]]] = {}
    by_substation: dict[str, tuple[str, list[OutageEvent]]] = {}

    for ev in events:
        if ev.division:
            d_slug = slugify(ev.division)
            if d_slug not in by_division:
                by_division[d_slug] = (ev.division, [])
            by_division[d_slug][1].append(ev)

        seen_sub_slugs: set[str] = set()
        for sub in [ev.station, *ev.substations]:
            s_slug = slugify(sub)
            if not s_slug or s_slug == "unknown" or s_slug in seen_sub_slugs:
                continue
            seen_sub_slugs.add(s_slug)
            if s_slug not in by_substation:
                by_substation[s_slug] = (sub, [])
            by_substation[s_slug][1].append(ev)

    return by_division, by_substation
