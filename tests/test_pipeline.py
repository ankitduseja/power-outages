"""End-to-end mocked pipeline tests: 2A + 2B dedup, hash-gating, and >=2 consecutive failure alerting."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock

from bescom_outages.cli import run_pipeline
from bescom_outages.fetcher import DiscoveredFile, PageCheckResult
from bescom_outages.gemini_client import GeminiClient, GeminiClientError
from bescom_outages.models import OutageEvent, SourceAttribution, build_event_id, make_ist_iso, now_ist
from tests.test_extractors import _make_minimal_xlsx


class _MockGeminiClient:
    def __init__(
        self,
        portal_events: list[OutageEvent] | None = None,
        web_events: list[OutageEvent] | None = None,
    ) -> None:
        self.call_count = 0
        self._portal_events = portal_events or []
        self._web_events = web_events or []

    def parse_schedule_chunk(self, chunk_text, source_label, source_url, source_document=""):
        self.call_count += 1
        return list(self._portal_events), []

    def parse_scanned_pdf(self, pdf_bytes, source_label, source_url, source_document=""):
        self.call_count += 1
        return list(self._portal_events), []

    def parse_news_article(self, article_text, article_title, publisher, article_url, published_date=""):
        self.call_count += 1
        return list(self._web_events), []


class TestPipeline(unittest.TestCase):
    def _future_date(self) -> str:
        from datetime import timedelta

        return (now_ist().date() + timedelta(days=3)).strftime("%Y-%m-%d")

    def test_full_cycle_dedup_hash_gating_and_artifacts(self) -> None:
        raw_xlsx = _make_minimal_xlsx()
        sha = hashlib.sha256(raw_xlsx).hexdigest()
        day = self._future_date()

        portal_ev = OutageEvent(
            id=build_event_id(day, "66/11kV Indiranagar MUSS", "10:00"),
            date=day,
            end_date=day,
            start_time="10:00",
            end_time="16:00",
            start_iso=make_ist_iso(day, "10:00"),
            end_iso=make_ist_iso(day, "16:00"),
            station="66/11kV Indiranagar MUSS",
            division="Indiranagar",
            substations=["66/11kV Indiranagar MUSS"],
            areas=["Indiranagar", "HAL 2nd Stage"],
            reason="Quarterly maintenance",
            source_type="bescom_portal",
            source_label="BESCOM Portal (KPTCL Planned Outages)",
            source_url="https://bescom.karnataka.gov.in/uploads/test.xlsx",
            sources=[
                SourceAttribution(
                    source_type="bescom_portal",
                    source_label="BESCOM Portal (KPTCL Planned Outages)",
                    source_url="https://bescom.karnataka.gov.in/uploads/test.xlsx",
                )
            ],
        )
        # Duplicate news event + one unique news-only event
        news_dup = OutageEvent(
            id=build_event_id(day, "Indira Nagar Substation", "10:00"),
            date=day,
            end_date=day,
            start_time="10:00",
            end_time="17:00",
            start_iso=make_ist_iso(day, "10:00"),
            end_iso=make_ist_iso(day, "17:00"),
            station="Indira Nagar Substation",
            division="Indiranagar",
            substations=["Indira Nagar Substation"],
            areas=["Indiranagar", "Domlur"],
            reason="Maintenance",
            source_type="web_news",
            source_label="News (Deccan Herald)",
            source_url="https://example.com/news",
            sources=[
                SourceAttribution(
                    source_type="web_news",
                    source_label="News (Deccan Herald)",
                    source_url="https://example.com/news",
                )
            ],
        )
        news_unique = OutageEvent(
            id=build_event_id(day, "66/11kV HSR Layout", "09:00"),
            date=day,
            end_date=day,
            start_time="09:00",
            end_time="14:00",
            start_iso=make_ist_iso(day, "09:00"),
            end_iso=make_ist_iso(day, "14:00"),
            station="66/11kV HSR Layout",
            division="HSR Layout",
            substations=["66/11kV HSR Layout"],
            areas=["HSR Sector 2", "Agara"],
            reason="Feeder work",
            source_type="web_news",
            source_label="News (Deccan Herald)",
            source_url="https://example.com/news-hsr",
            sources=[
                SourceAttribution(
                    source_type="web_news",
                    source_label="News (Deccan Herald)",
                    source_url="https://example.com/news-hsr",
                )
            ],
        )

        def fake_fetcher():
            return (
                [
                    DiscoveredFile(
                        url="https://bescom.karnataka.gov.in/uploads/test.xlsx",
                        title="Test Schedule",
                        page_id="page_319",
                        page_label="BESCOM Portal (KPTCL Planned Outages)",
                        page_url="https://bescom.karnataka.gov.in/319/planned-outages/en",
                        extension=".xlsx",
                        sha256=sha,
                        size_bytes=len(raw_xlsx),
                        content=raw_xlsx,
                    )
                ],
                [PageCheckResult(page_id="page_319", url="https://bescom.karnataka.gov.in/319/planned-outages/en", ok=True, files_found=1)],
                [],
            )

        with tempfile.TemporaryDirectory() as td:
            docs = Path(td) / "docs"
            # Run 1: parses portal file + web news, deduplicates cleanly (3 inputs -> 2 events)
            c1 = _MockGeminiClient(portal_events=[portal_ev], web_events=[news_dup, news_unique])

            def fake_news(client, seen_files=None):
                evs, _ = client.parse_news_article("text", "title", "Deccan Herald", "https://example.com/news")
                return evs, {"ok": True, "events_found": len(evs), "error": None}

            st1, code1 = run_pipeline(docs, gemini_client=c1, portal_fetcher=fake_fetcher, news_fetcher=fake_news)
            self.assertEqual(code1, 0)
            self.assertEqual(st1["status"], "ok")
            self.assertEqual(st1["new_files_parsed"], 1)

            all_data = json.loads((docs / "data/all.json").read_text(encoding="utf-8"))
            self.assertEqual(all_data["event_count"], 2)
            # Confirm merged event preserves both sources
            indira = [e for e in all_data["events"] if "Indiranagar" in e["station"]][0]
            self.assertIn("+ News", indira["source_label"])
            self.assertEqual(len(indira["sources"]), 2)
            self.assertTrue((docs / "feeds/substation/66-11kv-indiranagar-muss.ics").exists())
            self.assertTrue((docs / "feeds/substation/66-11kv-hsr-layout.ics").exists())

            # Run 2: same file hash -> 0 portal Gemini calls (skip_web_search=True -> 0 total)
            c2 = _MockGeminiClient(portal_events=[portal_ev], web_events=[])
            st2, code2 = run_pipeline(docs, skip_web_search=True, gemini_client=c2, portal_fetcher=fake_fetcher)
            self.assertEqual(code2, 0)
            self.assertEqual(st2["new_files_detected"], 0)
            self.assertEqual(st2["gemini_calls_this_run"], 0)

    def test_consecutive_failure_threshold_is_two(self) -> None:
        def failing_fetcher():
            return (
                [],
                [
                    PageCheckResult(page_id="page_319", url="https://bescom.karnataka.gov.in/319/planned-outages/en", ok=False, error="HTTP 503"),
                    PageCheckResult(page_id="page_320", url="https://bescom.karnataka.gov.in/320/Planned%20Outages%20-%20BESCOM%20Works/en", ok=False, error="HTTP 503"),
                ],
                [],
            )

        with tempfile.TemporaryDirectory() as td:
            docs = Path(td) / "docs"
            # Failure #1: status=error, consecutive=1, exit code 0 (suppress 1-off hiccup)
            st1, code1 = run_pipeline(docs, skip_ai=True, portal_fetcher=failing_fetcher)
            self.assertEqual(st1["status"], "error")
            self.assertEqual(st1["consecutive_failures"], 1)
            self.assertEqual(code1, 0)

            # Failure #2: consecutive=2 -> exit code 1 (alert owner!)
            st2, code2 = run_pipeline(docs, skip_ai=True, portal_fetcher=failing_fetcher)
            self.assertEqual(st2["consecutive_failures"], 2)
            self.assertEqual(code2, 1)

    def test_archived_file_skips_gemini_calls(self) -> None:
        html_old = b"<html><body><table><tr><td>66/11kV Jayanagar</td><td>12-01-2025</td><td>10:00</td></tr></table></body></html>"
        sha = hashlib.sha256(html_old).hexdigest()

        def fetcher():
            return (
                [
                    DiscoveredFile(
                        url="https://bescom.karnataka.gov.in/uploads/old.html",
                        title="Old Jan 2025 Schedule",
                        page_id="page_320",
                        page_label="BESCOM Portal",
                        page_url="https://bescom.karnataka.gov.in/320/Planned%20Outages%20-%20BESCOM%20Works/en",
                        extension=".html",
                        sha256=sha,
                        size_bytes=len(html_old),
                        content=html_old,
                    )
                ],
                [PageCheckResult(page_id="page_320", url="https://bescom.karnataka.gov.in/320/Planned%20Outages%20-%20BESCOM%20Works/en", ok=True, files_found=1)],
                [],
            )

        with tempfile.TemporaryDirectory() as td:
            docs = Path(td) / "docs"
            client = _MockGeminiClient()
            st, code = run_pipeline(docs, skip_web_search=True, gemini_client=client, portal_fetcher=fetcher)
            self.assertEqual(code, 0)
            self.assertEqual(st["status"], "ok")
            self.assertEqual(client.call_count, 0)
            seen = json.loads((docs / "data/seen_files.json").read_text(encoding="utf-8"))
            self.assertIn("archived_older_than", seen[sha]["skipped_reason"])

    def test_chunk_checkpoint_resumes_from_failed_chunk(self) -> None:
        # Build a 2-chunk HTML document (>16k chars) so chunk 1 succeeds and chunk 2 fails on run 1
        day = self._future_date()
        row = f"<tr><td>66/11kV Indiranagar</td><td>{day}</td><td>10:00-16:00</td></tr>\n"
        big_html = ("<html><body><table>" + (row * 500) + "</table></body></html>").encode("utf-8")
        sha = hashlib.sha256(big_html).hexdigest()

        ev1 = OutageEvent(
            id=build_event_id(day, "66/11kV Indiranagar", "10:00"),
            date=day, end_date=day, start_time="10:00", end_time="16:00",
            start_iso=make_ist_iso(day, "10:00"), end_iso=make_ist_iso(day, "16:00"),
            station="66/11kV Indiranagar", division="Indiranagar",
            substations=["66/11kV Indiranagar"], areas=["Indiranagar"],
            source_type="bescom_portal", source_label="BESCOM Portal",
            source_url="https://bescom.karnataka.gov.in/uploads/big.html",
            sources=[SourceAttribution("bescom_portal", "BESCOM Portal", "https://bescom.karnataka.gov.in/uploads/big.html")],
        )
        ev2 = OutageEvent(
            id=build_event_id(day, "66/11kV Koramangala", "11:00"),
            date=day, end_date=day, start_time="11:00", end_time="17:00",
            start_iso=make_ist_iso(day, "11:00"), end_iso=make_ist_iso(day, "17:00"),
            station="66/11kV Koramangala", division="Koramangala",
            substations=["66/11kV Koramangala"], areas=["Koramangala"],
            source_type="bescom_portal", source_label="BESCOM Portal",
            source_url="https://bescom.karnataka.gov.in/uploads/big.html",
            sources=[SourceAttribution("bescom_portal", "BESCOM Portal", "https://bescom.karnataka.gov.in/uploads/big.html")],
        )

        class _FlakyClient:
            def __init__(self, fail_second: bool) -> None:
                self.call_count = 0
                self.fail_second = fail_second

            def parse_schedule_chunk(self, chunk_text, source_label, source_url, source_document=""):
                self.call_count += 1
                if self.fail_second and self.call_count == 2:
                    raise GeminiClientError("HTTP 503 temporary spike")
                return ([ev1] if self.fail_second else [ev2]), []

        def fetcher():
            return (
                [
                    DiscoveredFile(
                        url="https://bescom.karnataka.gov.in/uploads/big.html",
                        title="Big Schedule",
                        page_id="page_319",
                        page_label="BESCOM Portal",
                        page_url="https://bescom.karnataka.gov.in/319/planned-outages/en",
                        extension=".html",
                        sha256=sha,
                        size_bytes=len(big_html),
                        content=big_html,
                    )
                ],
                [PageCheckResult(page_id="page_319", url="https://bescom.karnataka.gov.in/319/planned-outages/en", ok=True, files_found=1)],
                [],
            )

        with tempfile.TemporaryDirectory() as td:
            docs = Path(td) / "docs"
            # Run 1: chunk 1 succeeds, chunk 2 fails -> checkpoint saved!
            c1 = _FlakyClient(fail_second=True)
            st1, code1 = run_pipeline(docs, skip_web_search=True, gemini_client=c1, portal_fetcher=fetcher)
            self.assertEqual(code1, 1)
            self.assertEqual(st1["status"], "error")
            self.assertTrue((docs / "data/pending_chunks.json").exists())

            # Run 2: resumes straight from chunk 2 (only 1 Gemini call, NOT 2!), merges both events, clears checkpoint!
            c2 = _FlakyClient(fail_second=False)
            st2, code2 = run_pipeline(docs, skip_web_search=True, gemini_client=c2, portal_fetcher=fetcher)
            self.assertEqual(code2, 0)
            self.assertEqual(st2["status"], "ok")
            self.assertEqual(c2.call_count, 1)
            self.assertFalse((docs / "data/pending_chunks.json").exists())
            all_data = json.loads((docs / "data/all.json").read_text(encoding="utf-8"))
            self.assertEqual(all_data["event_count"], 2)

    def test_gemini_client_disables_hard_quota_429_and_retries_503_round(self) -> None:
        sess = MagicMock()
        calls: list[str] = []

        def fake_post(url, **kwargs):
            model = url.split("/models/")[1].split(":")[0]
            calls.append(model)
            resp = MagicMock()
            resp.headers = {}
            if model == "gemini-flash-lite-latest":
                resp.status_code = 429
                resp.text = '{"error":{"code":429,"message":"You exceeded your current quota"}}'
                return resp
            if len([c for c in calls if c == "gemini-flash-latest"]) == 1:
                resp.status_code = 503
                resp.text = '{"error":{"code":503,"message":"High demand"}}'
                return resp
            resp.status_code = 200
            resp.json.return_value = {"candidates": [{"content": {"parts": [{"text": '{"events":[]}'}]}}]}
            return resp

        sess.post.side_effect = fake_post
        client = GeminiClient(
            api_key="test-dummy", session=sess, retry_rounds=2, base_backoff_s=0.0, auto_discover=False
        )
        evs, errs = client.parse_schedule_chunk("sample", "Portal", "https://example.com")
        self.assertEqual(evs, [])
        self.assertEqual(errs, [])
        self.assertIn("gemini-flash-lite-latest", client._disabled_models)
        self.assertEqual(client.model, "gemini-flash-latest")

    def test_dynamic_model_discovery_ranks_free_models(self) -> None:
        from bescom_outages.gemini_client import rank_discovered_free_models

        entries = [
            {"name": "models/gemini-3.1-pro-preview", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/gemini-3.8-flash-tts", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/gemini-4.2-flash-lite", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/gemini-3.5-flash-lite", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/gemini-flash-latest", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/gemini-flash-lite-latest", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/gemini-4.0-flash", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/gemma-4-31b-it", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/gemma-4-26b-a4b-it", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/gemini-2.5-flash", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/gemini-nano-banana-3", "supportedGenerationMethods": ["generateContent"]},
        ]
        ranked = rank_discovered_free_models(entries)
        self.assertEqual(
            ranked,
            [
                "gemini-flash-lite-latest",
                "gemini-4.2-flash-lite",
                "gemini-3.5-flash-lite",
                "gemini-flash-latest",
                "gemini-4.0-flash",
                "gemma-4-26b-a4b-it",
                "gemma-4-31b-it",
            ],
        )


if __name__ == "__main__":
    unittest.main()
