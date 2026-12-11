"""CLI orchestrator for BESCOM scheduled outage fetching, AI parsing, dedup, and publishing."""

from __future__ import annotations

import argparse
from datetime import timedelta
from pathlib import Path
import re
import sys
from typing import Any

from .deduplicator import deduplicate_events, prune_old_events
from .extractors import ExtractedDocument, UnsupportedFormatError, extract_document
from .fetcher import (
    DiscoveredFile,
    fetch_portal_documents,
    make_seen_file_entry,
)
from .gemini_client import GeminiClient, GeminiClientError
from .models import OutageEvent, now_ist, now_utc_iso, validate_date
from .site_builder import load_json, write_json, write_site_artifacts
from .web_search import fetch_web_search_outages

DATE_TOKEN_RE = re.compile(r"\b(?:20\d{2}[-./]\d{1,2}[-./]\d{1,2}|\d{1,2}[-./]\d{1,2}[-./]20\d{2})\b")


def is_archived_document(extracted: ExtractedDocument, keep_past_days: int = 90) -> bool:
    """Return True if no plausible recent/upcoming dates exist in extracted text.

    Requires at least one date within [today - keep_past_days, today + 120 days],
    preventing isolated year typos (e.g. '2027-08-14' in an August 2026 sheet)
    from forcing AI parsing of archived documents.
    """
    if extracted.needs_vision_pdf or not extracted.text_chunks:
        return False
    today = now_ist().date()
    cutoff = (today - timedelta(days=keep_past_days)).strftime("%Y-%m-%d")
    horizon = (today + timedelta(days=120)).strftime("%Y-%m-%d")
    found_dates: list[str] = []
    for ch in extracted.text_chunks:
        for tok in DATE_TOKEN_RE.findall(ch):
            d = validate_date(tok)
            if d:
                found_dates.append(d)
    if not found_dates:
        return False
    in_window = [d for d in found_dates if cutoff <= d <= horizon]
    return len(in_window) == 0


def _parse_single_file(
    doc_file: DiscoveredFile,
    client: GeminiClient,
    keep_past_days: int = 90,
    pending_chunks: dict[str, Any] | None = None,
) -> tuple[list[OutageEvent], list[str], list[str], bool]:
    """Extract and AI-parse one BESCOM schedule file with chunk-level checkpoint/resume.

    If a later chunk fails due to transient Gemini 503/429, already-parsed chunks are kept in
    `pending_chunks[doc_file.sha256]` so the next retry resumes from the failed chunk instead
    of re-parsing from chunk 1.
    """
    parse_errors: list[str] = []
    warnings: list[str] = []

    try:
        extracted = extract_document(doc_file.content, doc_file.extension)
    except UnsupportedFormatError as exc:
        return [], [f"{doc_file.url}: {exc}"], [], False
    except Exception as exc:
        return [], [f"{doc_file.url}: extraction failed ({exc})"], [], False

    warnings.extend(f"{doc_file.title}: {w}" for w in extracted.warnings)

    if is_archived_document(extracted, keep_past_days=keep_past_days):
        warnings.append(
            f"{doc_file.title}: all dates are older than {keep_past_days} days; skipped AI parsing"
        )
        return [], [], warnings, True

    events: list[OutageEvent] = []
    val_errors: list[str] = []
    checkpoint_store = pending_chunks if pending_chunks is not None else {}
    file_ckpt = checkpoint_store.get(doc_file.sha256)
    saved_chunks: dict[str, list[dict[str, Any]]] = (
        dict(file_ckpt.get("chunks") or {})
        if isinstance(file_ckpt, dict) and file_ckpt.get("total_chunks") == len(extracted.text_chunks)
        else {}
    )

    try:
        if extracted.needs_vision_pdf and doc_file.extension == ".pdf":
            warnings.append(
                f"{doc_file.title}: low text density detected; using Gemini native PDF parsing"
            )
            evs, errs = client.parse_scanned_pdf(
                extracted.raw_bytes,
                source_label=doc_file.page_label,
                source_url=doc_file.url,
                source_document=doc_file.title,
            )
            events.extend(evs)
            val_errors.extend(errs)
        else:
            total_chunks = len(extracted.text_chunks)
            for idx, chunk in enumerate(extracted.text_chunks, start=1):
                ckey = str(idx)
                if ckey in saved_chunks:
                    resumed = [OutageEvent.from_dict(d) for d in saved_chunks[ckey]]
                    print(
                        f"  [parse] {doc_file.title[:45]} chunk {idx}/{total_chunks} (resumed from checkpoint: {len(resumed)} events)",
                        flush=True,
                    )
                    events.extend(resumed)
                    continue

                print(
                    f"  [parse] {doc_file.title[:45]} chunk {idx}/{total_chunks} ({len(chunk)} chars)...",
                    flush=True,
                )
                evs, errs = client.parse_schedule_chunk(
                    chunk,
                    source_label=doc_file.page_label,
                    source_url=doc_file.url,
                    source_document=doc_file.title,
                )
                print(
                    f"  [parse]   -> {len(evs)} events, {len(errs)} row warnings",
                    flush=True,
                )
                events.extend(evs)
                val_errors.extend(f"chunk {idx}: {e}" for e in errs)
                # Checkpoint completed chunk immediately so partial progress survives retries
                saved_chunks[ckey] = [e.to_dict() for e in evs]
                checkpoint_store[doc_file.sha256] = {
                    "url": doc_file.url,
                    "title": doc_file.title,
                    "total_chunks": total_chunks,
                    "completed_chunks": len(saved_chunks),
                    "updated_at_utc": now_utc_iso(),
                    "chunks": saved_chunks,
                }
    except GeminiClientError as exc:
        done_n = len(saved_chunks)
        tot_n = len(extracted.text_chunks)
        progress = f" (checkpoint saved: {done_n}/{tot_n} chunks)" if done_n else ""
        return [], [f"{doc_file.url}: Gemini API error{progress} ({exc})"], warnings, False
    except Exception as exc:
        return [], [f"{doc_file.url}: unexpected parse error ({exc})"], warnings, False

    # All chunks completed — clear checkpoint for this file
    checkpoint_store.pop(doc_file.sha256, None)

    # Sanity checks to catch silent format changes
    total_attempted = len(events) + len(val_errors)
    if not events and (extracted.estimated_rows > 0 or len(doc_file.content) > 5_000):
        parse_errors.append(
            f"{doc_file.title} ({doc_file.url}): parsed 0 valid outages from non-empty file"
        )
    elif total_attempted > 0 and (len(val_errors) / total_attempted) > 0.30:
        parse_errors.append(
            f"{doc_file.title} ({doc_file.url}): high validation failure rate "
            f"({len(val_errors)}/{total_attempted} rows invalid)"
        )
    elif val_errors:
        warnings.append(
            f"{doc_file.title}: skipped {len(val_errors)} malformed row(s): {val_errors[:3]}"
        )

    return events, parse_errors, warnings, False


def run_pipeline(
    docs_dir: Path,
    skip_ai: bool = False,
    skip_web_search: bool = False,
    dry_run: bool = False,
    keep_past_days: int = 90,
    hot_past_days: int = 30,
    ics_past_days: int = 14,
    geocode_missing: bool = False,
    gemini_client: GeminiClient | None = None,
    portal_fetcher=fetch_portal_documents,
    news_fetcher=fetch_web_search_outages,
) -> tuple[dict[str, Any], int]:
    """Run one full update cycle. Returns (status_report, suggested_exit_code)."""
    data_dir = docs_dir / "data"
    prev_all = load_json(data_dir / "all.json", {"events": []})
    seen_files: dict[str, Any] = load_json(data_dir / "seen_files.json", {})
    prev_status: dict[str, Any] = load_json(data_dir / "status.json", {})
    pending_chunks: dict[str, Any] = load_json(data_dir / "pending_chunks.json", {})

    existing_events = [OutageEvent.from_dict(e) for e in (prev_all.get("events") or [])]
    seen_hashes = {v.get("sha256") for v in seen_files.values() if isinstance(v, dict) and v.get("sha256")}

    run_ts = now_utc_iso()
    parse_errors: list[str] = []
    warnings: list[str] = []
    new_portal_events: list[OutageEvent] = []
    new_web_events: list[OutageEvent] = []
    new_files_parsed = 0
    last_new_file_utc = prev_status.get("last_new_file_utc")

    # 1. Fetch BESCOM portal pages (Source 2A)
    discovered_files, page_results, fetch_warnings = portal_fetcher()
    warnings.extend(fetch_warnings)

    primary_results = [r for r in page_results if not r.fallback_discovered]
    fallback_results = [r for r in page_results if r.fallback_discovered]

    new_files = [f for f in discovered_files if f.sha256 and f.sha256 not in seen_hashes]

    client = gemini_client
    if not skip_ai and client is None:
        client = GeminiClient()

    # 2. Parse only newly discovered / modified files (hash-gated)
    for f in new_files:
        if skip_ai:
            warnings.append(f"Skipped AI parsing (--skip-ai) for new file: {f.title} ({f.url})")
            continue
        assert client is not None
        evs, p_errs, p_warns, archived = _parse_single_file(
            f, client, keep_past_days=keep_past_days, pending_chunks=pending_chunks
        )
        warnings.extend(p_warns)
        if p_errs:
            parse_errors.extend(p_errs)
        else:
            new_portal_events.extend(evs)
            entry = make_seen_file_entry(f, len(evs))
            if archived:
                entry["skipped_reason"] = f"archived_older_than_{keep_past_days}d"
            seen_files[f.sha256] = entry
            seen_hashes.add(f.sha256)
            if not archived:
                new_files_parsed += 1
                last_new_file_utc = run_ts

    # 3. Daily web search for short-notice Bengaluru outages (Source 2B)
    web_search_status: dict[str, Any] = {
        "ok": True,
        "skipped": skip_ai or skip_web_search,
        "events_found": 0,
        "error": None,
    }
    if not skip_ai and not skip_web_search:
        assert client is not None
        new_web_events, web_search_status = news_fetcher(client, seen_files=seen_files)
        web_search_status["skipped"] = False

    # 4. Merge & deduplicate (portal > news); archival & hot/ICS windowing happen in write_site_artifacts
    combined = deduplicate_events([*existing_events, *new_portal_events, *new_web_events])

    # 5. Compute health status & consecutive failure counter
    all_primary_failed = bool(primary_results) and all(not r.ok for r in primary_results)
    any_primary_failed = any(not r.ok for r in primary_results)
    web_failed = not web_search_status.get("ok", True)

    if all_primary_failed or parse_errors:
        overall_status = "error"
    elif any_primary_failed or fallback_results or web_failed:
        overall_status = "degraded"
    else:
        overall_status = "ok"

    prev_failures = int(prev_status.get("consecutive_failures") or 0)
    consecutive_failures = 0 if overall_status == "ok" else prev_failures + 1

    sources_summary: dict[str, Any] = {r.page_id: r.to_dict() for r in page_results}
    sources_summary["web_search"] = web_search_status

    status_report: dict[str, Any] = {
        "status": overall_status,
        "last_run_utc": run_ts,
        "consecutive_failures": consecutive_failures,
        "files_discovered": len(discovered_files),
        "new_files_detected": len(new_files),
        "new_files_parsed": new_files_parsed,
        "last_new_file_utc": last_new_file_utc,
        "gemini_calls_this_run": client.call_count if client is not None else 0,
        "fallback_urls_checked": [r.url for r in fallback_results],
        "sources": sources_summary,
        "parse_errors": parse_errors,
        "warnings": warnings,
    }

    if not dry_run:
        pending_path = data_dir / "pending_chunks.json"
        if pending_chunks:
            write_json(pending_path, pending_chunks)
        elif pending_path.exists():
            pending_path.unlink(missing_ok=True)
        write_site_artifacts(
            docs_dir,
            combined,
            seen_files,
            status_report,
            hot_past_days=hot_past_days,
            ics_past_days=ics_past_days,
            geocode_missing=geocode_missing,
        )

    # Fail CI (alert owner) on >= 2 consecutive failures OR any parse error on a newly uploaded file
    should_fail = consecutive_failures >= 2 or bool(parse_errors)
    return status_report, (1 if should_fail else 0)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="bescom-outages",
        description="Fetch BESCOM scheduled power outages, parse with Gemini, and publish JSON/ICS feeds.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    run_cmd = sub.add_parser("run", help="Run a fetch/parse/publish cycle")
    run_cmd.add_argument(
        "--docs-dir",
        type=Path,
        default=Path("docs"),
        help="Path to the GitHub Pages docs/ directory (default: ./docs)",
    )
    run_cmd.add_argument("--skip-ai", action="store_true", help="Skip Gemini calls (portal discovery check only)")
    run_cmd.add_argument("--skip-web-search", action="store_true", help="Skip Source 2B daily web search")
    run_cmd.add_argument("--dry-run", action="store_true", help="Do not write output files")
    run_cmd.add_argument(
        "--no-fail-on-error",
        action="store_true",
        help="Always exit 0 even when status indicates failure",
    )
    run_cmd.add_argument(
        "--keep-past-days",
        type=int,
        default=90,
        help="Skip AI parsing of newly discovered files whose dates are all older than N days (default: 90)",
    )
    run_cmd.add_argument(
        "--hot-past-days",
        type=int,
        default=30,
        help="Past days kept in hot docs/data/all.json (older months stay in archive/; default: 30)",
    )
    run_cmd.add_argument(
        "--ics-past-days",
        type=int,
        default=14,
        help="Past days kept inside rolling .ics calendar feeds (default: 14)",
    )

    args = parser.parse_args(argv)
    if args.command == "run":
        report, code = run_pipeline(
            docs_dir=args.docs_dir,
            skip_ai=args.skip_ai,
            skip_web_search=args.skip_web_search,
            dry_run=args.dry_run,
            keep_past_days=args.keep_past_days,
            hot_past_days=args.hot_past_days,
            ics_past_days=args.ics_past_days,
            geocode_missing=not args.skip_ai,
        )
        print(
            f"[bescom-outages] status={report['status']} "
            f"consecutive_failures={report['consecutive_failures']} "
            f"files_discovered={report['files_discovered']} "
            f"new_parsed={report['new_files_parsed']} "
            f"gemini_calls={report['gemini_calls_this_run']} "
            f"parse_errors={len(report['parse_errors'])}"
        )
        for err in report["parse_errors"]:
            print(f"  ERROR: {err}", file=sys.stderr)
        for w in report["warnings"]:
            print(f"  WARN: {w}")
        return 0 if args.no_fail_on_error else code
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
