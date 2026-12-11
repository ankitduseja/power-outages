"""Tests for BESCOM page link extraction and fallback discovery."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock

from bescom_outages.fetcher import fetch_portal_documents, parse_document_links


SAMPLE_BESCOM_HTML = """\
<html><body>
<nav>
  <a href="https://bescom.karnataka.gov.in/uploads/media_to_upload1757575623.xlsx">Field Officers Contact Details</a>
  <a href="https://bescom.karnataka.gov.in/storage/pdf-files/2.pdf">GOK 1972 Circular</a>
</nav>
<div class="container ipage">
  <p><a href="https://bescom.karnataka.gov.in/uploads/media_to_upload1900000001.pdf">Approved Line Clear December 2026</a></p>
  <p><a href="https://bescom.karnataka.gov.in/uploads/media_to_upload1900000002.xlsx">https://bescom.karnataka.gov.in/uploads/media_to_upload1900000003.xlsxPlanned Outages</a></p>
</div>
<div class="modal fade" id="screen_reader_en">Screen Reader Access</div>
</body></html>
"""

SAMPLE_SITEMAP_HTML = """\
<html><body>
  <a href="https://bescom.karnataka.gov.in/999/planned-outages-new/en">Planned Outages</a>
  <a href="https://bescom.karnataka.gov.in/999/planned-outages-new/kn">Kannada</a>
</body></html>
"""


class TestFetcher(unittest.TestCase):
    def test_parse_document_links_excludes_nav_and_catches_raw_urls(self) -> None:
        files = parse_document_links(
            SAMPLE_BESCOM_HTML,
            page_id="page_319",
            page_label="BESCOM Portal",
            page_url="https://bescom.karnataka.gov.in/319/planned-outages/en",
        )
        urls = {f.url for f in files}
        self.assertIn("https://bescom.karnataka.gov.in/uploads/media_to_upload1900000001.pdf", urls)
        self.assertIn("https://bescom.karnataka.gov.in/uploads/media_to_upload1900000002.xlsx", urls)
        self.assertIn("https://bescom.karnataka.gov.in/uploads/media_to_upload1900000003.xlsx", urls)
        # Static nav documents must be excluded
        self.assertNotIn("https://bescom.karnataka.gov.in/uploads/media_to_upload1757575623.xlsx", urls)
        self.assertNotIn("https://bescom.karnataka.gov.in/storage/pdf-files/2.pdf", urls)

    def test_fallback_discovery_runs_when_primary_page_404s(self) -> None:
        sess = MagicMock()

        def fake_get(url: str, **kwargs):
            resp = MagicMock()
            if "/319/" in url:
                resp.status_code = 404
                resp.text = "Not Found"
            elif "/sitemap/en" in url:
                resp.status_code = 200
                resp.text = SAMPLE_SITEMAP_HTML
                resp.raise_for_status = MagicMock()
            elif "/999/" in url:
                resp.status_code = 200
                resp.text = SAMPLE_BESCOM_HTML
            else:
                resp.status_code = 200
                resp.text = "<html></html>"
                resp.raise_for_status = MagicMock()
            return resp

        sess.get.side_effect = fake_get
        files, results, warnings = fetch_portal_documents(
            session=sess,
            pages=[{"id": "page_319", "label": "KPTCL", "url": "https://bescom.karnataka.gov.in/319/planned-outages/en"}],
            download_files=False,
        )
        self.assertEqual(len(files), 3)
        self.assertTrue(any(r.fallback_discovered and r.ok for r in results))
        self.assertTrue(any("Fallback discovery" in w for w in warnings))


if __name__ == "__main__":
    unittest.main()
