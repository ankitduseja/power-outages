"""Source 2B: Free News RSS watcher (Bing News + Google News) + Gemini article parser."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import hashlib
import re
from typing import Any
from urllib.parse import parse_qs, urlparse
import xml.etree.ElementTree as ET

import requests

from .extractors import extract_html
from .fetcher import build_http_session
from .gemini_client import GeminiClient, GeminiClientError
from .models import OutageEvent, clean_whitespace, now_ist, now_utc_iso

NEWS_RSS_FEEDS: tuple[tuple[str, str], ...] = (
    (
        "bing_news",
        "https://www.bing.com/news/search?q=BESCOM+power+cut+Bengaluru&format=rss",
    ),
    (
        "google_news",
        "https://news.google.com/rss/search?q=BESCOM+(%22power+cut%22+OR+%22power+outage%22)+Bengaluru+when:7d&hl=en-IN&gl=IN&ceid=IN:en",
    ),
)


@dataclass
class NewsItem:
    title: str
    url: str
    publisher: str
    published_utc: datetime | None
    snippet: str
    article_key: str


def _unwrap_rss_url(url: str) -> str:
    """Extract direct publisher URL from Bing News redirect wrappers."""
    if "bing.com/news/apiclick" in url:
        qs = parse_qs(urlparse(url).query)
        target = (qs.get("url") or [""])[0]
        if target:
            return target
    return url


def _publisher_from_item(el: ET.Element, url: str) -> str:
    # Google News uses <source>, Bing News uses <news:Source>
    for child in el:
        tag = child.tag.split("}")[-1].lower()
        if tag == "source" and child.text and child.text.strip():
            return child.text.strip()
    host = urlparse(url).netloc.lower().removeprefix("www.")
    if host and "news.google.com" not in host and "bing.com" not in host:
        return host.split(".")[0].title()
    return "Bengaluru News"


def _parse_pub_date(raw: str) -> datetime | None:
    if not raw:
        return None
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _strip_html(raw: str) -> str:
    return clean_whitespace(re.sub(r"<[^>]+>", " ", raw or ""))


def fetch_recent_rss_items(
    session: requests.Session | None = None,
    max_age_days: int = 4,
    max_items: int = 8,
    timeout: int = 15,
) -> tuple[list[NewsItem], list[str]]:
    """Fetch recent BESCOM Bengaluru power-cut news articles from free RSS feeds."""
    sess = session or build_http_session()
    cutoff = datetime.now(timezone.utc) - timedelta(days=max_age_days)
    items: list[NewsItem] = []
    seen_keys: set[str] = set()
    errors: list[str] = []

    for feed_name, feed_url in NEWS_RSS_FEEDS:
        try:
            resp = sess.get(feed_url, timeout=timeout)
            resp.raise_for_status()
            root = ET.fromstring(resp.content)
        except Exception as exc:
            errors.append(f"{feed_name} RSS error: {exc}")
            continue

        for el in root.findall(".//item"):
            title = clean_whitespace(el.findtext("title"))
            raw_link = clean_whitespace(el.findtext("link"))
            if not title or not raw_link:
                continue
            url = _unwrap_rss_url(raw_link)
            pub_dt = _parse_pub_date(el.findtext("pubDate") or "")
            if pub_dt is not None and pub_dt < cutoff:
                continue

            # Must look relevant to BESCOM / Bengaluru power outage
            hay = f"{title} {_strip_html(el.findtext('description') or '')}".lower()
            if not any(k in hay for k in ("bescom", "kptcl", "bengaluru", "bangalore")):
                continue
            if not any(k in hay for k in ("power cut", "power outage", "shutdown", "outage", "blackout", "maintenance")):
                continue

            # Deduplicate across Bing & Google feeds by normalized headline (preferring Bing's direct URL first)
            norm_title = re.sub(r"[^a-z0-9]+", "", title.lower())[:55]
            article_key = "news_" + hashlib.sha256(f"title:{norm_title}".encode("utf-8")).hexdigest()[:16]
            if article_key in seen_keys:
                continue
            seen_keys.add(article_key)

            items.append(
                NewsItem(
                    title=title,
                    url=url,
                    publisher=_publisher_from_item(el, url),
                    published_utc=pub_dt,
                    snippet=_strip_html(el.findtext("description") or ""),
                    article_key=article_key,
                )
            )
            if len(items) >= max_items:
                break

    return items, errors


def _fetch_article_text(session: requests.Session, item: NewsItem, timeout: int = 15) -> str:
    """Download publisher page and extract readable text, falling back to RSS snippet."""
    if "news.google.com" in item.url:
        return f"{item.title}\n{item.snippet}"
    try:
        resp = session.get(item.url, timeout=timeout)
        if resp.status_code < 400 and len(resp.content) > 500:
            doc = extract_html(resp.content, max_chars_per_chunk=12000)
            if doc.text_chunks and len(doc.text_chunks[0]) > 200:
                return doc.text_chunks[0]
    except Exception:
        pass
    return f"{item.title}\n{item.snippet}"


def fetch_web_search_outages(
    client: GeminiClient,
    seen_files: dict[str, Any] | None = None,
    session: requests.Session | None = None,
    days_ahead: int = 14,
    max_article_age_days: int = 4,
    rss_fetcher=fetch_recent_rss_items,
) -> tuple[list[OutageEvent], dict[str, Any]]:
    """Fetch recent BESCOM news via free RSS and parse only unseen articles with Gemini."""
    sess = session or build_http_session()
    today_ymd = now_ist().strftime("%Y-%m-%d")
    min_ymd = (now_ist().date() - timedelta(days=2)).strftime("%Y-%m-%d")
    max_ymd = (now_ist().date() + timedelta(days=days_ahead)).strftime("%Y-%m-%d")

    status: dict[str, Any] = {
        "ok": True,
        "rss_items_found": 0,
        "new_articles_parsed": 0,
        "events_found": 0,
        "error": None,
        "validation_warnings": [],
    }

    rss_items, rss_errors = rss_fetcher(session=sess, max_age_days=max_article_age_days)
    status["rss_items_found"] = len(rss_items)
    if rss_errors and not rss_items:
        status["ok"] = False
        status["error"] = "; ".join(rss_errors)
        return [], status
    if rss_errors:
        status["validation_warnings"].extend(rss_errors)

    all_events: list[OutageEvent] = []
    seen_store = seen_files if seen_files is not None else {}

    for item in rss_items:
        if item.article_key in seen_store:
            continue
        article_text = _fetch_article_text(sess, item)
        pub_str = item.published_utc.strftime("%Y-%m-%d") if item.published_utc else today_ymd
        print(f"  [news] Parsing: ({item.publisher}) {item.title[:65]}...", flush=True)
        try:
            evs, val_errs = client.parse_news_article(
                article_text=article_text,
                article_title=item.title,
                publisher=item.publisher,
                article_url=item.url,
                published_date=pub_str,
            )
        except GeminiClientError as exc:
            status["ok"] = False
            status["error"] = str(exc)
            break
        except Exception as exc:
            status["validation_warnings"].append(f"{item.url}: {exc}")
            continue

        status["validation_warnings"].extend(val_errs)
        fresh = [ev for ev in evs if min_ymd <= ev.end_date <= max_ymd]
        all_events.extend(fresh)
        status["new_articles_parsed"] += 1
        seen_store[item.article_key] = {
            "type": "web_news",
            "url": item.url,
            "title": item.title,
            "publisher": item.publisher,
            "event_count": len(fresh),
            "parsed_at_utc": now_utc_iso(),
        }

    status["events_found"] = len(all_events)
    return all_events, status
