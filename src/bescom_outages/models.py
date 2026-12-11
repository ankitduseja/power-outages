"""Canonical data models, spelling normalization, and slug helpers."""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone, timedelta
import re
from typing import Any

IST = timezone(timedelta(hours=5, minutes=30))
DEFAULT_COUNTRY = "in"
DEFAULT_CITY = "bengaluru"

# Common Bengaluru/BESCOM spelling variations normalized for cleaner feeds & dedup.
SPELLING_ALIASES: dict[str, str] = {
    "hoody": "Hoodi",
    "malleswaram": "Malleshwaram",
    "indira nagar": "Indiranagar",
    "jaya nagar": "Jayanagar",
    "jp nagar": "JP Nagar",
    "j p nagar": "JP Nagar",
    "j.p. nagar": "JP Nagar",
    "hsr": "HSR Layout",
    "hsr layout": "HSR Layout",
    "btm": "BTM Layout",
    "btm layout": "BTM Layout",
    "kr puram": "KR Puram",
    "k r puram": "KR Puram",
    "k.r. puram": "KR Puram",
    "k.r.puram": "KR Puram",
    "rr nagar": "RR Nagar",
    "r r nagar": "RR Nagar",
    "r.r. nagar": "RR Nagar",
    "bsk": "Banashankari",
    "banasawadi": "Banaswadi",
    "koramangla": "Koramangala",
    "marathalli": "Marathahalli",
    "marathahally": "Marathahalli",
    "white field": "Whitefield",
    "yelahanka newtown": "Yelahanka New Town",
    "devanhalli": "Devanahalli",
    "shivajinagara": "Shivajinagar",
    "rajajinagara": "Rajajinagar",
    "vijayanagara": "Vijayanagar",
    "basavanagudi": "Basavanagudi",
    "basavangudi": "Basavanagudi",
    "hebbala": "Hebbal",
    "nelamanagala": "Nelamangala",
    "electronic city": "Electronic City",
    "electronics city": "Electronic City",
}

STATION_NOISE_RE = re.compile(
    r"\b("
    r"400/220/66\s*kv|400/220\s*kv|220/66/11\s*kv|220/66\s*kv|220/33\s*kv|110/11\s*kv|66/11\s*kv|33/11\s*kv|"
    r"400\s*kv|220\s*kv|110\s*kv|66\s*kv|33\s*kv|11\s*kv|"
    r"power\s+distribution\s+cent(?:re|er)|distribution\s+cent(?:re|er)|receiving\s+station|"
    r"sub\s*-?\s*station|muss|r/s|s/s|ss|gis|station|powergrid|pgcil|bescom|kptcl|"
    r"side\s+only|and\s+downstream(?:\s+stations)?|downstream(?:\s+stations)?|line\s*-?\s*\d*"
    r")\b",
    re.I,
)


def now_utc_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def now_ist() -> datetime:
    return datetime.now(IST)


def clean_whitespace(text: str | None) -> str:
    if not text:
        return ""
    return re.sub(r"\s+", " ", str(text)).strip()


def normalize_place_name(name: str) -> str:
    """Normalize whitespace, trailing punctuation, and common BESCOM spelling variants."""
    s = clean_whitespace(name).strip(" ,;:-.")
    if not s:
        return ""
    key = re.sub(r"\s+", " ", s.lower())
    if key in SPELLING_ALIASES:
        return SPELLING_ALIASES[key]
    # Replace standalone known variants inside multi-word strings
    def _sub(match: re.Match[str]) -> str:
        w = match.group(0)
        return SPELLING_ALIASES.get(w.lower(), w)

    pattern = re.compile(
        r"\b(" + "|".join(re.escape(k) for k in sorted(SPELLING_ALIASES, key=len, reverse=True)) + r")\b",
        re.I,
    )
    out = pattern.sub(_sub, s)
    return clean_whitespace(out)


def slugify(value: str) -> str:
    """Convert any division/substation label into a URL-safe slug."""
    s = normalize_place_name(value).lower()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s or "unknown"


def canonical_station_key(station: str) -> str:
    """Strip voltage/suffix noise to produce a comparison key for deduplication and canonical feeds."""
    s = normalize_place_name(station).lower()
    s = re.sub(r"\(\s*(?:66/11|220|66|11)?\s*kv?\s*side(?:\s+only)?\s*\)", " ", s, flags=re.I)
    s = STATION_NOISE_RE.sub(" ", s)
    s = re.sub(r"^(?:400|220|110|66|33|11)\s+", "", s.strip())
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    return s


def canonical_station_slug(station: str) -> str:
    """Convert any station label into a clean, permanent, voltage-agnostic URL slug."""
    key = canonical_station_key(station)
    if key and len(key) >= 2:
        return slugify(key)
    return slugify(station)


def validate_date(date_str: str) -> str | None:
    """Validate and normalize a date string to YYYY-MM-DD."""
    s = clean_whitespace(date_str)
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d.%m.%Y", "%d/%m/%Y", "%Y/%m/%d"):
        try:
            dt = datetime.strptime(s, fmt)
            if 2020 <= dt.year <= 2035:
                return dt.strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def validate_time(time_str: str) -> str | None:
    """Validate and normalize a 24h time string to HH:MM."""
    s = clean_whitespace(time_str).lower()
    if not s:
        return None
    s = re.sub(r"\b(hrs?\.?|ist)\b", "", s).strip()
    # Handle 12h format e.g. "10:00 am" or "4:30 pm"
    m12 = re.match(r"^(\d{1,2})(?::(\d{2}))?\s*(am|pm)$", s)
    if m12:
        h = int(m12.group(1))
        m = int(m12.group(2) or "0")
        ap = m12.group(3)
        if not (1 <= h <= 12 and 0 <= m <= 59):
            return None
        if ap == "pm" and h != 12:
            h += 12
        elif ap == "am" and h == 12:
            h = 0
        return f"{h:02d}:{m:02d}"
    # Handle 24h format e.g. "10:00" or "10.00" or "10:00:00"
    m24 = re.match(r"^(\d{1,2})[:.](\d{2})(?::\d{2})?$", s)
    if m24:
        h, m = int(m24.group(1)), int(m24.group(2))
        if h == 24 and m == 0:
            return "23:59"
        if 0 <= h <= 23 and 0 <= m <= 59:
            return f"{h:02d}:{m:02d}"
    return None


def make_ist_iso(date_ymd: str, time_hm: str) -> str:
    return f"{date_ymd}T{time_hm}:00+05:30"


SOURCE_PRIORITY: dict[str, int] = {
    "bescom_portal": 100,
    "web_news": 50,
}


@dataclass
class SourceAttribution:
    """Attribution record for where an outage event was discovered."""

    source_type: str  # "bescom_portal" | "web_news"
    source_label: str  # Human-readable e.g. "BESCOM Portal (KPTCL Line Clear)" or "News (Deccan Herald)"
    source_url: str
    discovered_at_utc: str = field(default_factory=now_utc_iso)
    source_document: str = ""  # Optional file name or article title

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SourceAttribution":
        return cls(
            source_type=data.get("source_type", "bescom_portal"),
            source_label=data.get("source_label", "BESCOM Portal"),
            source_url=data.get("source_url", ""),
            discovered_at_utc=data.get("discovered_at_utc", now_utc_iso()),
            source_document=data.get("source_document", ""),
        )


@dataclass
class OutageEvent:
    """Normalized BESCOM/KPTCL scheduled power outage event."""

    id: str
    date: str  # YYYY-MM-DD (start date)
    end_date: str  # YYYY-MM-DD (usually same as date)
    start_time: str  # HH:MM (24h IST)
    end_time: str  # HH:MM (24h IST)
    start_iso: str  # YYYY-MM-DDTHH:MM:00+05:30
    end_iso: str  # YYYY-MM-DDTHH:MM:00+05:30
    station: str
    zone: str = ""
    circle: str = ""
    division: str = ""
    substations: list[str] = field(default_factory=list)
    feeders: list[str] = field(default_factory=list)
    areas: list[str] = field(default_factory=list)
    reason: str = ""
    alternate_supply: str = ""
    # Primary source fields (convenience) + full provenance list when merged
    source_type: str = "bescom_portal"
    source_label: str = "BESCOM Portal"
    source_url: str = ""
    sources: list[SourceAttribution] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["sources"] = [s.to_dict() for s in self.sources]
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "OutageEvent":
        raw_sources = data.get("sources") or []
        sources = [
            s if isinstance(s, SourceAttribution) else SourceAttribution.from_dict(s)
            for s in raw_sources
        ]
        if not sources and (data.get("source_label") or data.get("source_url")):
            sources = [
                SourceAttribution(
                    source_type=data.get("source_type", "bescom_portal"),
                    source_label=data.get("source_label", "BESCOM Portal"),
                    source_url=data.get("source_url", ""),
                )
            ]
        return cls(
            id=data["id"],
            date=data["date"],
            end_date=data.get("end_date") or data["date"],
            start_time=data["start_time"],
            end_time=data["end_time"],
            start_iso=data.get("start_iso") or make_ist_iso(data["date"], data["start_time"]),
            end_iso=data.get("end_iso") or make_ist_iso(data.get("end_date") or data["date"], data["end_time"]),
            station=data["station"],
            zone=data.get("zone", ""),
            circle=data.get("circle", ""),
            division=data.get("division", ""),
            substations=list(data.get("substations") or []),
            feeders=list(data.get("feeders") or []),
            areas=list(data.get("areas") or []),
            reason=data.get("reason", ""),
            alternate_supply=data.get("alternate_supply", ""),
            source_type=data.get("source_type", "bescom_portal"),
            source_label=data.get("source_label", "BESCOM Portal"),
            source_url=data.get("source_url", ""),
            sources=sources,
        )


def build_event_id(date: str, station: str, start_time: str) -> str:
    st_slug = slugify(canonical_station_key(station) or station)[:48]
    hhmm = start_time.replace(":", "")
    return f"{date}_{st_slug}_{hhmm}"
