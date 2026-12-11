"""Monthly outage archival, pre-aggregated analytics rollups, and rolling hot/ICS windows."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
import json
from pathlib import Path
from typing import Any

from .deduplicator import deduplicate_events
from .models import OutageEvent, now_ist, now_utc_iso

WEEKDAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def event_duration_hours(ev: OutageEvent) -> float:
    """Calculate single-day or multi-day scheduled outage duration in hours."""
    try:
        sh, sm = (int(x) for x in ev.start_time.split(":"))
        eh, em = (int(x) for x in ev.end_time.split(":"))
        d0 = date.fromisoformat(ev.date)
        d1 = date.fromisoformat(ev.end_date or ev.date)
    except ValueError:
        return 0.0

    daily_mins = (eh * 60 + em) - (sh * 60 + sm)
    if daily_mins <= 0:
        daily_mins += 24 * 60
    days = max(1, (d1 - d0).days + 1)
    # Multi-day BESCOM notices usually apply the same daily window across each day
    return round((daily_mins / 60.0) * min(days, 31), 2)


def filter_rolling_window(
    events: list[OutageEvent],
    past_days: int,
    reference_date: date | None = None,
) -> list[OutageEvent]:
    """Keep events ending within the last `past_days` plus all upcoming events."""
    ref = reference_date or now_ist().date()
    cutoff = (ref - timedelta(days=past_days)).strftime("%Y-%m-%d")
    return [ev for ev in events if (ev.end_date or ev.date) >= cutoff]


def update_monthly_archives(
    archive_dir: Path,
    incoming_events: list[OutageEvent],
) -> tuple[list[OutageEvent], dict[str, Any]]:
    """Merge incoming events into monthly docs/data/archive/YYYY-MM.json files.

    Returns (all_historical_events, archive_index_payload).
    """
    archive_dir.mkdir(parents=True, exist_ok=True)
    by_month: dict[str, list[OutageEvent]] = defaultdict(list)

    # 1. Load all existing monthly archive files so history is never lost
    for p in sorted(archive_dir.glob("????-??.json")):
        month_key = p.stem
        raw = _load_json(p, {"events": []})
        for item in raw.get("events") or []:
            try:
                by_month[month_key].append(OutageEvent.from_dict(item))
            except Exception:
                continue

    # 2. Partition incoming events by YYYY-MM
    touched_months: set[str] = set()
    for ev in incoming_events:
        mk = (ev.date or "")[:7]
        if len(mk) == 7 and mk[4] == "-":
            by_month[mk].append(ev)
            touched_months.add(mk)

    # 3. Deduplicate each month and write back monthly JSONs
    generated_at = now_utc_iso()
    all_historical: list[OutageEvent] = []
    months_meta: list[dict[str, Any]] = []

    for mk in sorted(by_month.keys()):
        deduped = deduplicate_events(by_month[mk])
        all_historical.extend(deduped)
        total_hrs = round(sum(event_duration_hours(e) for e in deduped), 1)
        out_file = archive_dir / f"{mk}.json"
        if mk in touched_months or not out_file.exists():
            _write_json(
                out_file,
                {
                    "month": mk,
                    "generated_at_utc": generated_at,
                    "event_count": len(deduped),
                    "total_duration_hours": total_hrs,
                    "events": [e.to_dict() for e in deduped],
                },
            )
        months_meta.append(
            {
                "month": mk,
                "event_count": len(deduped),
                "total_duration_hours": total_hrs,
                "path": f"data/archive/{mk}.json",
            }
        )

    archive_index = {
        "generated_at_utc": generated_at,
        "month_count": len(months_meta),
        "total_events": len(all_historical),
        "months": list(reversed(months_meta)),  # newest month first
    }
    _write_json(archive_dir / "index.json", archive_index)
    return deduplicate_events(all_historical), archive_index


def compute_analytics(all_events: list[OutageEvent]) -> dict[str, Any]:
    """Compute lightweight pre-aggregated analytics rollups across all archived history."""
    monthly: dict[str, dict[str, Any]] = {}
    by_division: dict[str, dict[str, Any]] = {}
    by_substation: dict[str, dict[str, Any]] = {}
    by_hour = [0] * 24
    by_weekday = {name: 0 for name in WEEKDAY_NAMES}

    total_hours = 0.0
    dates: list[str] = []

    for ev in all_events:
        hrs = event_duration_hours(ev)
        total_hours += hrs
        dates.append(ev.date)

        # Monthly rollup
        mk = ev.date[:7]
        m = monthly.setdefault(
            mk,
            {
                "month": mk,
                "event_count": 0,
                "total_hours": 0.0,
                "portal_count": 0,
                "news_count": 0,
            },
        )
        m["event_count"] += 1
        m["total_hours"] = round(m["total_hours"] + hrs, 1)
        if ev.source_type == "bescom_portal":
            m["portal_count"] += 1
        else:
            m["news_count"] += 1

        # Division rollup
        if ev.division:
            d = by_division.setdefault(
                ev.division,
                {"division": ev.division, "event_count": 0, "total_hours": 0.0},
            )
            d["event_count"] += 1
            d["total_hours"] = round(d["total_hours"] + hrs, 1)

        # Substation rollup (primary + downstream)
        seen_s: set[str] = set()
        for sub in [ev.station, *ev.substations]:
            k = sub.lower()
            if not sub or k in seen_s:
                continue
            seen_s.add(k)
            s = by_substation.setdefault(
                sub,
                {"substation": sub, "event_count": 0, "total_hours": 0.0, "last_date": ev.date},
            )
            s["event_count"] += 1
            s["total_hours"] = round(s["total_hours"] + hrs, 1)
            if ev.date > s["last_date"]:
                s["last_date"] = ev.date

        # Hour-of-day active distribution
        try:
            sh = int(ev.start_time.split(":")[0])
            eh = int(ev.end_time.split(":")[0])
            em = int(ev.end_time.split(":")[1])
            end_h = eh + (1 if em > 0 else 0)
            if end_h <= sh:
                end_h = 24
            for h in range(max(0, sh), min(24, end_h)):
                by_hour[h] += 1
        except ValueError:
            pass

        # Day-of-week distribution
        try:
            wd = datetime.strptime(ev.date, "%Y-%m-%d").weekday()
            by_weekday[WEEKDAY_NAMES[wd]] += 1
        except ValueError:
            pass

    monthly_list = []
    for mk in sorted(monthly.keys()):
        row = monthly[mk]
        row["avg_hours"] = round(row["total_hours"] / max(1, row["event_count"]), 2)
        monthly_list.append(row)

    top_divisions = sorted(by_division.values(), key=lambda x: (-x["event_count"], -x["total_hours"]))[:40]
    top_substations = sorted(by_substation.values(), key=lambda x: (-x["event_count"], -x["total_hours"]))[:60]

    return {
        "generated_at_utc": now_utc_iso(),
        "totals": {
            "total_events": len(all_events),
            "total_hours": round(total_hours, 1),
            "avg_duration_hours": round(total_hours / max(1, len(all_events)), 2),
            "months_tracked": len(monthly_list),
            "earliest_date": min(dates) if dates else None,
            "latest_date": max(dates) if dates else None,
        },
        "monthly_totals": monthly_list,
        "by_day_of_week": [{"day": d, "event_count": by_weekday[d]} for d in WEEKDAY_NAMES],
        "by_hour_of_day": [{"hour": h, "active_count": by_hour[h]} for h in range(24)],
        "top_divisions": top_divisions,
        "top_substations": top_substations,
    }
