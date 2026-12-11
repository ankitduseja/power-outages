"""BESCOM portal fetcher with fallback page discovery and SHA-256 tracking."""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
import hashlib
import re
from typing import Any
from urllib.parse import urljoin, urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .models import clean_whitespace, now_utc_iso

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (compatible; BESCOMOutageTracker/1.0; +https://github.com/)"
)

PRIMARY_PAGES: list[dict[str, str]] = [
    {
        "id": "page_319",
        "label": "BESCOM Portal (KPTCL Planned Outages)",
        "url": "https://bescom.karnataka.gov.in/319/planned-outages/en",
    },
    {
        "id": "page_320",
        "label": "BESCOM Portal (BESCOM Planned Outages)",
        "url": "https://bescom.karnataka.gov.in/320/Planned%20Outages%20-%20BESCOM%20Works/en",
    },
]

FALLBACK_DISCOVERY_URLS: list[str] = [
    "https://bescom.karnataka.gov.in/sitemap/en",
    "https://bescom.karnataka.gov.in/english",
]

# Static navbar/footer documents that appear across every BESCOM page and are NOT outage schedules.
STATIC_NAV_EXCLUDE_SUBSTRINGS: tuple[str, ...] = (
    "/storage/pdf-files/",
    "dept_logo",
    "dept_photo",
    "hod_photo",
    "minister_photo",
    "media_to_upload1757575623",  # Field Officers Contact Details
    "media_to_upload1757324871",  # Unelectrified Layouts
    "media_to_upload1760523194",  # Maintenance Manual
    "media_to_upload1751623108",  # Corporate Office PIO
    "media_to_upload1762521171",  # BMAZ North PIO
    "media_to_upload1779708546",  # Ready Reckoner
    "screen_reader",
    "adobe.com",
    "microsoft.com",
)

DOC_EXT_RE = re.compile(r"\.(pdf|xlsx|xls|docx|doc|csv)(?:$|\?)", re.I)
UPLOAD_URL_RE = re.compile(
    r"https?://bescom\.karnataka\.gov\.in/uploads/[^\s\"'<>]+\.(?:pdf|xlsx|xls|docx|doc|csv)",
    re.I,
)
OUTAGE_PAGE_HREF_RE = re.compile(
    r"(planned[-_%20 ]*outage|line[-_%20 ]*clear|scheduled[-_%20 ]*outage)",
    re.I,
)


@dataclass
class DiscoveredFile:
    url: str
    title: str
    page_id: str
    page_label: str
    page_url: str
    extension: str
    sha256: str = ""
    size_bytes: int = 0
    content: bytes = field(default=b"", repr=False)


@dataclass
class PageCheckResult:
    page_id: str
    url: str
    ok: bool
    http_status: int | None = None
    files_found: int = 0
    error: str | None = None
    fallback_discovered: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def build_http_session(timeout_retries: int = 3) -> requests.Session:
    session = requests.Session()
    retry = Retry(
        total=timeout_retries,
        backoff_factor=1.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET", "HEAD"),
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update({"User-Agent": DEFAULT_USER_AGENT})
    return session


def extract_main_content_html(html: str) -> str:
    """Isolate the main page content div on bescom.karnataka.gov.in, excluding header/nav/footer."""
    # BESCOM CMS pages put body inside `<div class="container ipage">...</div>`
    m = re.search(
        r'<div[^>]+class=["\'][^"\']*\bipage\b[^"\']*["\'][^>]*>(.*?)<div[^>]+id=["\']screen_reader',
        html,
        re.I | re.S,
    )
    if m:
        return m.group(1)

    # Secondary fallback: between the page "Back" link and "Screen Reader Access" modal/footer
    back_idx = html.rfind(">Back<")
    sr_idx = html.find("Screen Reader Access", back_idx if back_idx > 0 else 0)
    if back_idx > 0 and sr_idx > back_idx:
        return html[back_idx:sr_idx]

    # Tertiary fallback: <main>...</main>
    m_main = re.search(r"<main[^>]*>(.*?)</main>", html, re.I | re.S)
    if m_main:
        return m_main.group(1)

    return html


def is_excluded_url(url: str) -> bool:
    low = url.lower()
    return any(ex in low for ex in STATIC_NAV_EXCLUDE_SUBSTRINGS)


def guess_extension(url: str, content_type: str = "") -> str:
    path = urlparse(url).path.lower()
    m = DOC_EXT_RE.search(path)
    if m:
        return "." + m.group(1).lower()
    ct = (content_type or "").lower()
    if "pdf" in ct:
        return ".pdf"
    if "spreadsheetml" in ct or "xlsx" in ct:
        return ".xlsx"
    if "ms-excel" in ct:
        return ".xls"
    if "wordprocessingml" in ct:
        return ".docx"
    if "text/html" in ct:
        return ".html"
    return ""


def parse_document_links(
    html: str,
    page_id: str,
    page_label: str,
    page_url: str,
) -> list[DiscoveredFile]:
    """Extract schedule file links from a BESCOM planned-outages page."""
    body = extract_main_content_html(html)
    found: dict[str, DiscoveredFile] = {}

    # 1. Standard <a href="..."> tags inside main content
    for href, raw_text in re.findall(
        r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', body, re.I | re.S
    ):
        abs_url = urljoin(page_url, href.strip())
        if is_excluded_url(abs_url):
            continue
        ext = guess_extension(abs_url)
        if not ext:
            continue
        title = clean_whitespace(re.sub(r"<[^>]+>", " ", raw_text)) or urlparse(abs_url).path.split("/")[-1]
        if abs_url not in found:
            found[abs_url] = DiscoveredFile(
                url=abs_url,
                title=title,
                page_id=page_id,
                page_label=page_label,
                page_url=page_url,
                extension=ext,
            )

    # 2. Catch raw BESCOM upload URLs pasted into link text or paragraphs (a known BESCOM CMS quirk)
    for m in UPLOAD_URL_RE.finditer(body):
        abs_url = m.group(0).strip()
        if is_excluded_url(abs_url) or abs_url in found:
            continue
        ext = guess_extension(abs_url)
        found[abs_url] = DiscoveredFile(
            url=abs_url,
            title=urlparse(abs_url).path.split("/")[-1],
            page_id=page_id,
            page_label=page_label,
            page_url=page_url,
            extension=ext,
        )

    return list(found.values())


def discover_fallback_pages(
    session: requests.Session,
    known_urls: set[str],
    timeout: int = 20,
) -> tuple[list[dict[str, str]], list[str]]:
    """Scan BESCOM sitemap & homepage for moved/new planned-outage pages."""
    discovered: list[dict[str, str]] = []
    errors: list[str] = []
    seen_urls = {u.rstrip("/") for u in known_urls}

    for source_url in FALLBACK_DISCOVERY_URLS:
        try:
            resp = session.get(source_url, timeout=timeout)
            resp.raise_for_status()
            html = resp.text
        except Exception as exc:
            errors.append(f"Fallback discovery failed for {source_url}: {exc}")
            continue

        for href in re.findall(r'href=["\']([^"\']+)["\']', html, re.I):
            abs_url = urljoin(source_url, href.strip())
            if "bescom.karnataka.gov.in" not in abs_url.lower():
                continue
            if abs_url.rstrip("/") in seen_urls:
                continue
            if abs_url.lower().endswith("/kn"):
                continue
            if OUTAGE_PAGE_HREF_RE.search(abs_url) and not DOC_EXT_RE.search(abs_url):
                seen_urls.add(abs_url.rstrip("/"))
                discovered.append(
                    {
                        "id": f"fallback_{len(discovered) + 1}",
                        "label": "BESCOM Portal (Discovered Fallback Page)",
                        "url": abs_url,
                    }
                )

    return discovered, errors


def fetch_portal_documents(
    session: requests.Session | None = None,
    pages: list[dict[str, str]] | None = None,
    timeout: int = 25,
    max_file_bytes: int = 25 * 1024 * 1024,
    download_files: bool = True,
) -> tuple[list[DiscoveredFile], list[PageCheckResult], list[str]]:
    """Fetch all schedule files from primary BESCOM pages, triggering fallback discovery if needed."""
    sess = session or build_http_session()
    target_pages = list(pages if pages is not None else PRIMARY_PAGES)
    page_results: list[PageCheckResult] = []
    all_files: dict[str, DiscoveredFile] = {}
    warnings: list[str] = []

    def _scrape_page(pg: dict[str, str], is_fallback: bool = False) -> PageCheckResult:
        try:
            resp = sess.get(pg["url"], timeout=timeout)
            status = resp.status_code
            if status >= 400:
                return PageCheckResult(
                    page_id=pg["id"],
                    url=pg["url"],
                    ok=False,
                    http_status=status,
                    error=f"HTTP {status}",
                    fallback_discovered=is_fallback,
                )
            html = resp.text
            # Detect silent redirect back to BESCOM homepage
            if "carousel-inner" in html and "ipage" not in html:
                return PageCheckResult(
                    page_id=pg["id"],
                    url=pg["url"],
                    ok=False,
                    http_status=status,
                    error="Page redirected to homepage (missing ipage content)",
                    fallback_discovered=is_fallback,
                )
            files = parse_document_links(html, pg["id"], pg["label"], pg["url"])
            for f in files:
                if f.url not in all_files:
                    all_files[f.url] = f
            if not files:
                return PageCheckResult(
                    page_id=pg["id"],
                    url=pg["url"],
                    ok=False,
                    http_status=status,
                    files_found=0,
                    error="No outage schedule documents found on page",
                    fallback_discovered=is_fallback,
                )
            return PageCheckResult(
                page_id=pg["id"],
                url=pg["url"],
                ok=True,
                http_status=status,
                files_found=len(files),
                fallback_discovered=is_fallback,
            )
        except Exception as exc:
            return PageCheckResult(
                page_id=pg["id"],
                url=pg["url"],
                ok=False,
                error=str(exc),
                fallback_discovered=is_fallback,
            )

    for pg in target_pages:
        page_results.append(_scrape_page(pg, is_fallback=False))

    # Trigger fallback discovery if any primary page failed or yielded 0 files
    if any(not r.ok for r in page_results):
        known = {p["url"] for p in target_pages}
        extra_pages, disc_errs = discover_fallback_pages(sess, known, timeout=timeout)
        warnings.extend(disc_errs)
        for ep in extra_pages:
            warnings.append(f"Fallback discovery checked moved/new URL: {ep['url']}")
            page_results.append(_scrape_page(ep, is_fallback=True))

    # Download each unique discovered file and compute SHA-256
    downloaded: list[DiscoveredFile] = []
    for f in all_files.values():
        if not download_files:
            downloaded.append(f)
            continue
        try:
            resp = sess.get(f.url, timeout=timeout, stream=True)
            resp.raise_for_status()
            chunks: list[bytes] = []
            total = 0
            for chunk in resp.iter_content(chunk_size=65536):
                total += len(chunk)
                if total > max_file_bytes:
                    raise ValueError(f"File exceeds {max_file_bytes} byte limit")
                chunks.append(chunk)
            raw = b"".join(chunks)
            f.content = raw
            f.size_bytes = len(raw)
            f.sha256 = hashlib.sha256(raw).hexdigest()
            if not f.extension:
                f.extension = guess_extension(f.url, resp.headers.get("Content-Type", ""))
            downloaded.append(f)
        except Exception as exc:
            warnings.append(f"Failed to download {f.url}: {exc}")

    return downloaded, page_results, warnings


def make_seen_file_entry(f: DiscoveredFile, event_count: int) -> dict[str, Any]:
    return {
        "url": f.url,
        "title": f.title,
        "page_id": f.page_id,
        "extension": f.extension,
        "sha256": f.sha256,
        "size_bytes": f.size_bytes,
        "event_count": event_count,
        "parsed_at_utc": now_utc_iso(),
    }
