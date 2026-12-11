"""Lightweight Gemini REST client for structured BESCOM schedule & news parsing (100% free-tier)."""

from __future__ import annotations

import base64
import json
import os
import re
import time
from typing import Any
from urllib.parse import urlparse

import requests

from .models import (
    OutageEvent,
    SourceAttribution,
    build_event_id,
    clean_whitespace,
    make_ist_iso,
    normalize_place_name,
    validate_date,
    validate_time,
)

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
# Official rolling aliases (auto-advance when Google ships newer releases; no hardcoded version needed).
# Flash-Lite has 25x higher free-tier daily quota (500 RPD / 15 RPM vs 20 RPD / 5 RPM for Flash).
DEFAULT_GEMINI_MODEL = "gemini-flash-lite-latest"
FALLBACK_GEMINI_MODELS: tuple[str, ...] = (
    "gemini-flash-lite-latest",
    "gemini-flash-latest",
    "gemma-4-26b-a4b-it",
)
_EXCLUDED_MODEL_TOKENS: tuple[str, ...] = (
    "pro",
    "tts",
    "image",
    "nano-banana",
    "transcribe",
    "robotics",
    "computer-use",
    "customtools",
    "omni",
    "embedding",
    "aqa",
    "veo",
    "imagen",
    "2.5",
    "2.0",
    "1.5",
    "1.0",
)


def rank_discovered_free_models(model_entries: list[dict[str, Any]]) -> list[str]:
    """Rank models from GET /v1beta/models by free-tier suitability (aliases & Flash-Lite first, newest versions first)."""
    candidates: list[tuple[tuple[int, int, int, int, str], str]] = []
    seen: set[str] = set()

    for entry in model_entries:
        methods = entry.get("supportedGenerationMethods") or []
        if "generateContent" not in methods:
            continue
        raw_name = str(entry.get("name") or "")
        name = raw_name.replace("models/", "").strip()
        low = name.lower()
        if not name or name in seen:
            continue
        if not (low.startswith("gemini-") or low.startswith("gemma-")):
            continue
        if any(tok in low for tok in _EXCLUDED_MODEL_TOKENS):
            continue
        # Skip experimental codename models (e.g. gemini-4-argon) unless they are flash/gemma
        if low.startswith("gemini-") and "flash" not in low:
            continue
        if low.startswith("gemma-") and not low.endswith("-it"):
            continue
        seen.add(name)

        ver_match = re.search(r"(\d+)(?:\.(\d+))?", low)
        major = int(ver_match.group(1)) if ver_match else 0
        minor = int(ver_match.group(2)) if (ver_match and ver_match.group(2)) else 0
        is_preview = 1 if "preview" in low else 0

        if low == "gemini-flash-lite-latest":
            tier = 0
        elif "flash-lite" in low:
            tier = 1
        elif low == "gemini-flash-latest":
            tier = 2
        elif "flash" in low:
            tier = 3
        elif low.startswith("gemma-"):
            # Prefer fast MoE variants (e.g. a4b) over dense giant variants within same Gemma version
            tier = 4
            is_preview = 0 if "a4b" in low else 1
        else:
            tier = 5

        sort_key = (tier, -major, -minor, is_preview, low)
        candidates.append((sort_key, name))

    candidates.sort(key=lambda x: x[0])
    return [name for _, name in candidates]

OUTAGE_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "events": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "date": {"type": "STRING", "description": "Start date in YYYY-MM-DD format"},
                    "end_date": {"type": "STRING", "description": "End date in YYYY-MM-DD format (same as date if single day)"},
                    "start_time": {"type": "STRING", "description": "Start time in 24h HH:MM IST format"},
                    "end_time": {"type": "STRING", "description": "End time in 24h HH:MM IST format"},
                    "zone": {"type": "STRING"},
                    "circle": {"type": "STRING"},
                    "division": {"type": "STRING"},
                    "station": {"type": "STRING", "description": "Primary substation or line name (e.g. 66/11kV Indiranagar MUSS)"},
                    "substations": {
                        "type": "ARRAY",
                        "items": {"type": "STRING"},
                        "description": "All affected substations including downstream 66/11kV substations",
                    },
                    "feeders": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "areas": {
                        "type": "ARRAY",
                        "items": {"type": "STRING"},
                        "description": "Individual affected localities, layouts, or landmarks",
                    },
                    "reason": {"type": "STRING"},
                    "alternate_supply": {"type": "STRING"},
                    "source_label": {"type": "STRING", "description": "Optional publication/source name if from news"},
                    "source_url": {"type": "STRING", "description": "Optional article URL if from news"},
                },
                "required": ["date", "start_time", "end_time", "station"],
            },
        }
    },
    "required": ["events"],
}

JSON_SHAPE_HINT = (
    'Return ONLY valid JSON (no markdown prose) with shape: '
    '{"events": [{"date":"YYYY-MM-DD","end_date":"YYYY-MM-DD","start_time":"HH:MM","end_time":"HH:MM",'
    '"zone":"","circle":"","division":"","station":"","substations":[""],"feeders":[""],"areas":[""],'
    '"reason":"","alternate_supply":""}]}'
)

PORTAL_PARSE_INSTRUCTIONS = """\
You are a precise data extraction engine for BESCOM / KPTCL scheduled power outage documents in Bengaluru & Karnataka, India.

Extract EVERY scheduled power outage row present in the provided table/document excerpt.
Rules:
1. Convert all dates to YYYY-MM-DD and times to 24-hour HH:MM (IST). If a row spans multiple days, set date and end_date accordingly.
2. Skip summary/abstract rows that do not represent an actual scheduled outage (e.g., totals tables or header rows).
3. Put the primary substation/line in `station`. Put ALL affected substations (including any downstream 66/11kV substations listed under a 220kV station) in `substations`.
4. Split comma/semicolon-separated affected areas into clean individual items in `areas` (e.g. ["Indiranagar", "HAL 2nd Stage", "Domlur"]).
5. Fix obvious typos in standard Bengaluru place names while preserving the exact substation/locality identity.
6. Do NOT invent or guess rows that are not in the input. If the excerpt contains no outage rows, return {"events": []}.
"""

NEWS_PARSE_INSTRUCTIONS = """\
You are a precise data extraction engine for Bengaluru BESCOM / KPTCL scheduled power outage news articles.

Extract ONLY concrete, dated scheduled power outages explicitly announced in the article text below.
Rules:
1. Only include events with a clear specific date (YYYY-MM-DD), time window (24-hour HH:MM IST), and substation/feeder or affected locality list.
2. If an article mentions a multi-day schedule (e.g. Dec 9 and Dec 10 from 7 AM to 6 PM), emit one event per day (or set date & end_date accurately).
3. Skip generic helpline advice, past recap statistics, or vague statements without dates/areas.
4. Put the primary substation/distribution centre in `station` (or main division/locality if no substation is named), and list every named affected locality in `areas`.
5. If the article contains NO concrete scheduled power outages, return {"events": []}.
"""


class GeminiClientError(Exception):
    """Raised when the Gemini API returns an error or invalid response."""


class GeminiClient:
    """Minimal REST client for Google Gemini API (free-tier compatible, automatic fallback)."""

    def __init__(
        self,
        api_key: str | None = None,
        model: str | None = None,
        timeout: int = 60,
        session: requests.Session | None = None,
        retry_rounds: int = 2,
        base_backoff_s: float = 4.0,
        auto_discover: bool = True,
    ) -> None:
        self.api_key = (api_key or os.environ.get("GEMINI_API_KEY") or "").strip()
        self.model = (model or os.environ.get("GEMINI_MODEL") or DEFAULT_GEMINI_MODEL).strip()
        self.timeout = timeout
        self.session = session or requests.Session()
        self.retry_rounds = max(1, retry_rounds)
        self.base_backoff_s = max(0.0, base_backoff_s)
        self.auto_discover = auto_discover
        self.call_count = 0
        # Models that returned 404 or daily/hard 429 quota exhaustion during this run
        self._disabled_models: set[str] = set()
        self._discovered_models: list[str] | None = None

    def discover_free_models(self) -> list[str]:
        """Query GET /v1beta/models (0 AI quota cost) to auto-discover newest free-tier models."""
        if self._discovered_models is not None:
            return self._discovered_models
        if not self.auto_discover or not self.api_key:
            self._discovered_models = []
            return self._discovered_models
        try:
            resp = self.session.get(
                f"{GEMINI_API_BASE}?pageSize=100&key={self.api_key}",
                timeout=min(15, self.timeout),
            )
            if resp.status_code == 200:
                payload = resp.json()
                entries = payload.get("models") if isinstance(payload, dict) else None
                if isinstance(entries, list):
                    self._discovered_models = rank_discovered_free_models(entries)
                    return self._discovered_models
        except Exception:
            pass
        self._discovered_models = []
        return self._discovered_models

    def _endpoint(self, model_name: str | None = None) -> str:
        if not self.api_key:
            raise GeminiClientError("GEMINI_API_KEY is not set")
        m = model_name or self.model
        return f"{GEMINI_API_BASE}/{m}:generateContent?key={self.api_key}"

    def _model_candidates(self) -> list[str]:
        discovered = self.discover_free_models()
        ordered = [self.model, *discovered, *FALLBACK_GEMINI_MODELS]
        seen: set[str] = set()
        out: list[str] = []
        for m in ordered:
            if m and m not in seen and m not in self._disabled_models:
                seen.add(m)
                out.append(m)
        return out

    @staticmethod
    def _parse_retry_delay_s(resp: requests.Response, default_s: float) -> float:
        """Respect HTTP Retry-After header or Gemini JSON retryDelay if present (capped at 45s)."""
        ra = resp.headers.get("Retry-After")
        if ra and ra.strip().isdigit():
            return min(45.0, max(1.0, float(ra.strip())))
        m = re.search(r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"', resp.text or "")
        if m:
            return min(45.0, max(1.0, float(m.group(1))))
        return min(45.0, default_s)

    @staticmethod
    def _is_hard_quota_429(resp_text: str) -> bool:
        low = (resp_text or "").lower()
        return any(k in low for k in ("exceeded your current quota", "billing", "perday", "free_tier_requests"))

    @staticmethod
    def _adapt_payload_for_model(payload: dict[str, Any], model_name: str) -> dict[str, Any]:
        """Adjust generationConfig per model family (minimal thinking for Gemini 3; plain JSON prompt for Gemma)."""
        adapted = dict(payload)
        gen = dict(payload.get("generationConfig") or {})
        low = model_name.lower()

        if low.startswith("gemma-"):
            gen.pop("responseMimeType", None)
            gen.pop("responseSchema", None)
            gen["thinkingConfig"] = {"thinkingLevel": "MINIMAL"}
        elif "gemini-3" in low or "flash-latest" in low or "flash-lite-latest" in low:
            gen.setdefault("thinkingConfig", {"thinkingLevel": "MINIMAL"})

        adapted["generationConfig"] = gen
        return adapted

    def _post(self, payload: dict[str, Any], max_retries: int = 1) -> dict[str, Any]:
        last_err = ""
        for round_idx in range(self.retry_rounds):
            candidates = self._model_candidates()
            if not candidates:
                break
            if round_idx > 0 and self.base_backoff_s > 0:
                round_wait = min(45.0, self.base_backoff_s * (3 * round_idx))
                print(
                    f"  [gemini] All models temporarily busy; waiting {round_wait:.0f}s before retry round "
                    f"{round_idx + 1}/{self.retry_rounds}...",
                    flush=True,
                )
                time.sleep(round_wait)

            for model_name in candidates:
                model_payload = self._adapt_payload_for_model(payload, model_name)
                for attempt in range(max_retries + 1):
                    self.call_count += 1
                    t0 = time.monotonic()
                    try:
                        resp = self.session.post(
                            self._endpoint(model_name),
                            json=model_payload,
                            timeout=self.timeout,
                            headers={"Content-Type": "application/json"},
                        )
                    except requests.RequestException as exc:
                        dt = time.monotonic() - t0
                        last_err = f"{model_name} network/timeout error ({dt:.1f}s): {exc}"
                        print(f"  [gemini] {last_err}", flush=True)
                        if attempt < max_retries and self.base_backoff_s > 0:
                            time.sleep(self.base_backoff_s)
                            continue
                        break

                    dt = time.monotonic() - t0
                    if resp.status_code in (400, 404):
                        last_err = f"{model_name} HTTP {resp.status_code}: {resp.text[:250]}"
                        print(f"  [gemini] {model_name} unavailable ({resp.status_code}), skipping for this run...", flush=True)
                        self._disabled_models.add(model_name)
                        break
                    if resp.status_code == 429:
                        last_err = f"{model_name} HTTP 429: {resp.text[:300]}"
                        if self._is_hard_quota_429(resp.text):
                            print(f"  [gemini] {model_name} daily/plan quota exhausted (429), rotating model...", flush=True)
                            self._disabled_models.add(model_name)
                            break
                        if attempt < max_retries and self.base_backoff_s > 0:
                            wait_s = self._parse_retry_delay_s(resp, self.base_backoff_s * (2 ** attempt))
                            print(f"  [gemini] {model_name} rate-limited (429), retrying in {wait_s:.0f}s...", flush=True)
                            time.sleep(wait_s)
                            continue
                        print(f"  [gemini] {model_name} still rate-limited (429), trying fallback...", flush=True)
                        break
                    if resp.status_code in (500, 502, 503, 504):
                        last_err = f"{model_name} HTTP {resp.status_code}: {resp.text[:300]}"
                        if attempt < max_retries and self.base_backoff_s > 0:
                            wait_s = self._parse_retry_delay_s(resp, self.base_backoff_s * (2 ** attempt))
                            print(
                                f"  [gemini] {model_name} HTTP {resp.status_code} ({dt:.1f}s), "
                                f"retrying in {wait_s:.0f}s (attempt {attempt + 1}/{max_retries})...",
                                flush=True,
                            )
                            time.sleep(wait_s)
                            continue
                        print(f"  [gemini] {model_name} still failing ({resp.status_code}), trying fallback...", flush=True)
                        break
                    if resp.status_code >= 400:
                        snippet = resp.text[:400]
                        raise GeminiClientError(f"Gemini HTTP {resp.status_code}: {snippet}")

                    self.model = model_name
                    return resp.json()

        raise GeminiClientError(last_err or "All Gemini fallback models failed")

    @staticmethod
    def _extract_text(data: dict[str, Any]) -> str:
        candidates = data.get("candidates") or []
        if not candidates:
            raise GeminiClientError("Gemini returned no candidates")
        parts = candidates[0].get("content", {}).get("parts") or []
        # Skip internal thought parts (Gemma 4 / Gemini thinking models)
        non_thought = [p.get("text", "") for p in parts if "text" in p and not p.get("thought")]
        return "\n".join(non_thought).strip()

    def parse_schedule_chunk(
        self,
        chunk_text: str,
        source_label: str,
        source_url: str,
        source_document: str = "",
    ) -> tuple[list[OutageEvent], list[str]]:
        """Parse a text/table chunk from a BESCOM document into normalized OutageEvents."""
        payload = {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {
                            "text": (
                                f"{PORTAL_PARSE_INSTRUCTIONS}\n{JSON_SHAPE_HINT}\n\n"
                                f"Document title: {source_document or source_label}\n\n"
                                f"--- BEGIN EXCERPT ---\n{chunk_text}\n--- END EXCERPT ---"
                            )
                        }
                    ],
                }
            ],
            "generationConfig": {
                "temperature": 0.0,
                "responseMimeType": "application/json",
                "responseSchema": OUTAGE_RESPONSE_SCHEMA,
            },
        }
        raw = self._post(payload)
        return _parse_json_events(
            self._extract_text(raw),
            default_source_type="bescom_portal",
            default_source_label=source_label,
            default_source_url=source_url,
            default_source_document=source_document,
        )

    def parse_scanned_pdf(
        self,
        pdf_bytes: bytes,
        source_label: str,
        source_url: str,
        source_document: str = "",
    ) -> tuple[list[OutageEvent], list[str]]:
        """Send a scanned/image PDF directly to Gemini via inline PDF bytes."""
        b64 = base64.b64encode(pdf_bytes).decode("ascii")
        payload = {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {
                            "inline_data": {
                                "mime_type": "application/pdf",
                                "data": b64,
                            }
                        },
                        {
                            "text": (
                                f"{PORTAL_PARSE_INSTRUCTIONS}\n{JSON_SHAPE_HINT}\n\n"
                                f"Document title: {source_document or source_label}"
                            )
                        },
                    ],
                }
            ],
            "generationConfig": {
                "temperature": 0.0,
                "responseMimeType": "application/json",
                "responseSchema": OUTAGE_RESPONSE_SCHEMA,
            },
        }
        raw = self._post(payload)
        return _parse_json_events(
            self._extract_text(raw),
            default_source_type="bescom_portal",
            default_source_label=source_label,
            default_source_url=source_url,
            default_source_document=source_document,
        )

    def parse_news_article(
        self,
        article_text: str,
        article_title: str,
        publisher: str,
        article_url: str,
        published_date: str = "",
    ) -> tuple[list[OutageEvent], list[str]]:
        """Extract concrete scheduled BESCOM power outages from a news article."""
        src_label = _format_news_source_label(publisher, article_url, "BESCOM News / Press Release")
        payload = {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {
                            "text": (
                                f"{NEWS_PARSE_INSTRUCTIONS}\n{JSON_SHAPE_HINT}\n\n"
                                f"Article Title: {article_title}\n"
                                f"Publisher: {publisher}\n"
                                f"Published Date: {published_date}\n\n"
                                f"--- ARTICLE TEXT ---\n{article_text[:12000]}\n--- END ARTICLE ---"
                            )
                        }
                    ],
                }
            ],
            "generationConfig": {
                "temperature": 0.0,
                "responseMimeType": "application/json",
                "responseSchema": OUTAGE_RESPONSE_SCHEMA,
            },
        }
        raw = self._post(payload)
        return _parse_json_events(
            self._extract_text(raw),
            default_source_type="web_news",
            default_source_label=src_label,
            default_source_url=article_url,
            default_source_document=article_title[:120],
        )


def _dedupe_strings(items: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in items:
        norm = normalize_place_name(raw)
        if not norm:
            continue
        key = norm.lower()
        if key not in seen:
            seen.add(key)
            out.append(norm)
    return out


def _format_news_source_label(raw_label: str, url: str, default_label: str) -> str:
    label = clean_whitespace(raw_label)
    if label:
        if "news" not in label.lower() and "bescom" not in label.lower() and "press" not in label.lower():
            return f"News ({label})"
        return label
    if url:
        host = urlparse(url).netloc.lower().removeprefix("www.")
        if host and "news.google.com" not in host and "bing.com" not in host:
            return f"News ({host})"
    return default_label


def _parse_json_events(
    raw_json_text: str,
    default_source_type: str,
    default_source_label: str,
    default_source_url: str,
    default_source_document: str,
) -> tuple[list[OutageEvent], list[str]]:
    """Validate and convert Gemini JSON output into canonical OutageEvents."""
    errors: list[str] = []
    cleaned = raw_json_text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.I | re.S).strip()

    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        return [], [f"Invalid JSON returned by Gemini: {exc}"]

    raw_items = parsed.get("events") if isinstance(parsed, dict) else parsed
    if not isinstance(raw_items, list):
        return [], ["Gemini JSON missing 'events' array"]

    events: list[OutageEvent] = []
    for idx, item in enumerate(raw_items):
        if not isinstance(item, dict):
            errors.append(f"Row {idx}: not an object")
            continue

        date = validate_date(str(item.get("date") or ""))
        if not date:
            errors.append(f"Row {idx}: invalid date {item.get('date')!r}")
            continue
        end_date = validate_date(str(item.get("end_date") or "")) or date
        if end_date < date:
            end_date = date

        start_time = validate_time(str(item.get("start_time") or ""))
        end_time = validate_time(str(item.get("end_time") or ""))
        if not start_time or not end_time:
            errors.append(
                f"Row {idx} ({date}): invalid time window {item.get('start_time')!r}-{item.get('end_time')!r}"
            )
            continue

        station = normalize_place_name(str(item.get("station") or ""))
        areas = _dedupe_strings([str(a) for a in (item.get("areas") or [])])
        substations = _dedupe_strings([str(s) for s in (item.get("substations") or [])])
        feeders = _dedupe_strings([str(f) for f in (item.get("feeders") or [])])

        if not station and substations:
            station = substations[0]
        if not station and areas:
            station = areas[0]
        if not station:
            errors.append(f"Row {idx} ({date}): missing station and areas")
            continue

        if station.lower() not in {s.lower() for s in substations}:
            substations.insert(0, station)

        src_url = clean_whitespace(item.get("source_url")) or default_source_url
        if default_source_type == "web_news":
            src_label = _format_news_source_label(
                str(item.get("source_label") or ""), src_url, default_source_label
            )
        else:
            src_label = default_source_label

        attribution = SourceAttribution(
            source_type=default_source_type,
            source_label=src_label,
            source_url=src_url,
            source_document=default_source_document,
        )

        ev = OutageEvent(
            id=build_event_id(date, station, start_time),
            date=date,
            end_date=end_date,
            start_time=start_time,
            end_time=end_time,
            start_iso=make_ist_iso(date, start_time),
            end_iso=make_ist_iso(end_date, end_time),
            station=station,
            zone=clean_whitespace(item.get("zone")),
            circle=clean_whitespace(item.get("circle")),
            division=normalize_place_name(str(item.get("division") or "")),
            substations=substations,
            feeders=feeders,
            areas=areas,
            reason=clean_whitespace(item.get("reason")),
            alternate_supply=clean_whitespace(item.get("alternate_supply")),
            source_type=default_source_type,
            source_label=src_label,
            source_url=src_url,
            sources=[attribution],
        )
        events.append(ev)

    return events, errors
