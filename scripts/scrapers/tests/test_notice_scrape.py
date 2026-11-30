"""Fixture and restart tests for the six-state Longleaf scraper."""

from argparse import Namespace
from contextlib import redirect_stdout
import csv
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from unittest import TestCase
from unittest.mock import patch

import requests

from notice_scrape.adapters import IOWA_SITEMAP, parse_listing
from notice_scrape.config import SOURCES
from notice_scrape.runner import COMPLETE, METADATA, Deadline, FetchError, OutOfTime, Scrape, read_json
from submit_scrape_batch import submit


def table(headers, rows):
    return "<main><table><tr>" + "".join(f"<th>{h}</th>" for h in headers) + "</tr>" + rows + "</table></main>"


def rows(root, filename):
    with (root / METADATA / filename).open(encoding="utf-8", newline="") as file:
        return list(csv.DictReader(file))


class AdapterTests(TestCase):
    def parse(self, state, html, url=None):
        return parse_listing(state, html, url or SOURCES[state][1])

    def test_washington_pager_and_detail_url(self):
        source = SOURCES["washington"][1]
        html = table(
            ["Date Reported", "Organization Name", "Date of Breach",
             "Number of Washingtonians Affected", "Information Compromised"],
            "<tr><td>4/1/2026</td><td><a href='/data-breach-notifications/search/example'>"
            "Example</a></td><td>3/1/26</td><td>17</td><td>Name</td></tr>",
        ) + "<a href='?page=0'>First</a><a href='?page=1' rel='next'>Next</a>"
        page = self.parse("washington", html)
        self.assertEqual(page.next_urls, [source + "?page=1"])
        self.assertEqual(page.records[0]["state_residents"], "17")
        self.assertTrue(page.records[0]["detail_url"].endswith("/search/example"))

    def test_idaho_keeps_supplement_and_legacy_host(self):
        html = table(
            ["Notifying Agency or Entity", "Notification Date"],
            """<tr><td><a href="https://ag.idaho.gov/example%20notice.pdf">Example</a></td><td>1/2/2021</td></tr>
               <tr><td><a href="/supplement.pdf">Example Supplemental</a></td><td>1/2/2021</td></tr>""",
        )
        first, second = self.parse("idaho", html).records
        self.assertNotEqual(first["record_id"], second["record_id"])
        self.assertEqual(first["attachments"][0]["url"], "https://ag.idaho.gov/example%20notice.pdf")
        self.assertEqual(second["attachments"][0]["role"], "supplemental")

    def test_montana_preserves_bad_and_missing_values(self):
        html = table(
            ["Business Name", "Notification Documents", "Start of Breach", "End of Breach",
             "Date Reported", "Montanans Affected"],
            """<tr><td></td><td><a href="/a.pdf">Letter</a><a href="/b.pdf">Updated</a></td>
               <td>6/11/2025</td><td>6/12/25025</td><td>6/13/2025</td><td>17</td></tr>""",
        )
        row, = self.parse("montana", html).records
        self.assertEqual(row["organization_name"], "")
        self.assertEqual(row["breach_end_date"], "6/12/25025")
        self.assertEqual(len(row["attachments"]), 2)

    def test_vermont_metadata_and_distinct_identical_rows(self):
        html = table(
            ["Date Notice Received", "Name of Data Collector", "Type of Entity",
             "Number of Vermont Residents Affected", "Types of Information"],
            "<tr><td>7/1/2026</td><td>Example</td><td>Insurance</td><td>0</td><td>Name</td></tr>" * 2,
        )
        first, second = self.parse("vermont", html).records
        self.assertEqual(first["state_residents"], "0")
        self.assertEqual(first["attachments"], [])
        self.assertNotEqual(first["record_id"], second["record_id"])

    def test_south_carolina_nested_documents_and_unlinked_row(self):
        html = table(
            ["Organization Name", "Date Reported", "Affected SC Residents"],
            """<tr><td><a href="/parent.pdf">Main company</a><ul><li><a href="/school.pdf">School</a></li></ul>
               </td><td>7/1/2026</td><td>100</td></tr><tr><td>Unlinked</td><td>7/2/2026</td><td></td></tr>""",
        )
        first, second = self.parse("south_carolina", html).records
        self.assertEqual(first["organization_name"], "Main company")
        self.assertEqual(len(first["attachments"]), 2)
        self.assertEqual(second["state_residents"], "")
        self.assertEqual(second["attachments"], [])

    def test_iowa_archive_discovery_and_multi_document_card(self):
        base = SOURCES["iowa"][1]
        archive = base + "/2011-security-breach-notifications"
        hub = self.parse("iowa", "<select><option value=''>Choose</option></select>")
        self.assertEqual(hub.next_urls, [IOWA_SITEMAP])
        sitemap = self.parse("iowa", f"<a href='{archive}'>2011</a>", IOWA_SITEMAP)
        self.assertEqual(sitemap.next_urls, [archive])
        html = """<article class="sby-record-card"><div class="sby-record-grid">
               <div><span>Business Name</span><p>Example</p></div>
               <div><span>Industry</span><p>Education</p></div>
               <div><span>Year Reported</span><p>2011</p></div>
               <a href="/a.pdf">Initial Notice</a><a href="/b.pdf">Supplemental Notice</a>
               </div></article>"""
        row, = self.parse("iowa", html, archive).records
        self.assertEqual(row["reported_date"], "2011")
        self.assertEqual([item["role"] for item in row["attachments"]], ["initial", "supplemental"])


class WorkerTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def worker(self, state="idaho", **kwargs):
        return Scrape(Namespace(state=state, output_dir=self.root, delay=0, limit=None,
                                refresh=False, retry_failed=kwargs.get("retry_failed", False)), Deadline(60))

    def response(self, url, content, mime):
        response = requests.Response()
        response.url, response.status_code = url, 200
        response.headers["Content-Type"] = mime
        response._content = content
        response._content_consumed = True
        return response

    def test_resume_after_interrupted_download(self):
        seed = SOURCES["idaho"][1]
        listing = table(["Notifying Agency or Entity", "Notification Date"],
                        "<tr><td><a href='/a.pdf'>A</a></td><td>2026</td></tr>"
                        "<tr><td><a href='/b.pdf'>B</a></td><td>2026</td></tr>").encode()
        pdf_content = b"%PDF-1.7\nfixture\n%%EOF\n"
        requested = []

        def fetch(url, referer):
            requested.append(url)
            return self.response(url, listing if url == seed else pdf_content,
                                 "text/html" if url == seed else "application/pdf")

        first = self.worker()

        def interrupted(response):
            yield response.content[:10]
            if response.url.endswith("/b.pdf"):
                raise OutOfTime()
            yield response.content[10:]

        second = self.worker()
        with redirect_stdout(StringIO()):
            with patch.object(first.fetcher, "get", side_effect=fetch), patch.object(
                    first.fetcher, "chunks", side_effect=interrupted):
                first.run()
            self.assertTrue(read_json(self.root / METADATA / "summary.json")["resumable"])
            self.assertFalse((self.root / METADATA / COMPLETE).exists())
            self.assertEqual(len(list((self.root / "raw_pdfs").glob("*.pdf"))), 1)
            self.assertEqual(list((self.root / "raw_pdfs").glob("*.part")), [])
            with patch.object(second.fetcher, "get", side_effect=fetch):
                second.run()
        self.assertEqual(requested.count(seed), 1)
        self.assertEqual(sum(url.endswith("/a.pdf") for url in requested), 1)
        self.assertEqual(sum(url.endswith("/b.pdf") for url in requested), 2)
        self.assertEqual(len(rows(self.root, "document_manifest.csv")), 2)
        self.assertTrue((self.root / METADATA / COMPLETE).exists())

    def test_blocked_vermont_retains_valid_legacy_pdf_and_reports_incomplete(self):
        index = self.root / "metadata" / "vt_completed_pdf_downloads.csv"
        index.parent.mkdir()
        index.write_text("notice_title,pdf_url,local_pdf_path\n"
                         "Historic,https://ago.vermont.gov/historic.pdf,C:\\cache\\old.pdf\n", encoding="utf-8")
        pdf = self.root / "raw_pdfs" / "old.pdf"
        pdf.parent.mkdir()
        pdf.write_bytes(b"%PDF-1.7\nfixture\n%%EOF\n")
        worker = self.worker("vermont")
        with redirect_stdout(StringIO()), patch.object(
                worker.fetcher, "get", side_effect=FetchError("HTTP 403", "blocked")) as fetch:
            worker.run()
        fetch.assert_called_once()
        self.assertFalse((self.root / METADATA / COMPLETE).exists())
        self.assertTrue(read_json(self.root / METADATA / "summary.json")["source_blocked"])
        self.assertEqual(rows(self.root, "document_manifest.csv")[0]["download_status"], "reused")

    def test_shared_document_keeps_each_notice_and_saves_unlinked_row(self):
        worker = self.worker("south_carolina")
        listing = table(["Organization Name", "Date Reported", "Affected SC Residents"],
                        "<tr><td><a href='/a.pdf'>A</a></td><td>2026</td><td>0</td></tr>"
                        "<tr><td><a href='/a.pdf'>B</a></td><td>2026</td><td></td></tr>"
                        "<tr><td>C</td><td>2026</td><td></td></tr>").encode()

        def fetch(url, referer):
            return self.response(url, b"%PDF-1.7\nfixture\n%%EOF\n", "application/pdf") if url.endswith(
                ".pdf") else self.response(url, listing, "text/html")

        with redirect_stdout(StringIO()), patch.object(worker.fetcher, "get", side_effect=fetch) as get:
            worker.run()
        self.assertEqual(get.call_count, 2)
        manifests = rows(self.root, "document_manifest.csv")
        self.assertEqual(len(manifests), 3)
        self.assertEqual(manifests[0]["document_id"], manifests[1]["document_id"])
        self.assertEqual(manifests[2]["document_type"], "table_metadata")

    def test_invalid_pdf_response_is_logged_and_listing_text_is_retained(self):
        worker = self.worker()
        listing = table(["Notifying Agency or Entity", "Notification Date"],
                        "<tr><td><a href='/notice.pdf'>Org</a></td><td>2026</td></tr>").encode()

        def fetch(url, referer):
            if url.endswith(".pdf"):
                return self.response(url, b"<html>Error</html>", "application/pdf")
            return self.response(url, listing, "text/html")

        with redirect_stdout(StringIO()), patch.object(worker.fetcher, "get", side_effect=fetch):
            worker.run()
        self.assertFalse((self.root / METADATA / COMPLETE).exists())
        self.assertEqual(list((self.root / "raw_pdfs").glob("*.pdf")), [])
        self.assertEqual(rows(self.root, "scrape_errors.csv")[0]["status"], "invalid")
        self.assertEqual(rows(self.root, "document_manifest.csv")[1]["document_type"], "table_metadata")

    def test_rate_limit_survives_wall_time_and_retries_are_bounded(self):
        worker = self.worker()
        with redirect_stdout(StringIO()), patch.object(
            worker.fetcher, "get", side_effect=FetchError("HTTP 429", "retry", time.time() + 3600),
        ) as fetch:
            worker.run()
        fetch.assert_called_once()
        self.assertTrue(read_json(self.root / METADATA / "summary.json")["resumable"])
        self.assertEqual(rows(self.root, "scrape_errors.csv")[0]["status"], "retry")
        continued = self.worker(retry_failed=True)
        with redirect_stdout(StringIO()), patch.object(
            continued.fetcher, "get", side_effect=FetchError("HTTP 503", "retry", time.time() - 1),
        ) as fetch:
            continued.run()
        self.assertEqual(fetch.call_count, 3)
        self.assertEqual(rows(self.root, "scrape_errors.csv")[0]["status"], "failed")


class SubmissionTests(TestCase):
    def test_only_later_jobs_depend_on_prior_id_and_refresh_starts_once(self):
        with TemporaryDirectory() as temp, redirect_stdout(StringIO()), patch(
                "submit_scrape_batch.subprocess.run") as run:
            run.side_effect = [Namespace(stdout=f"{job};cluster\n") for job in (10, 11, 12)]
            args = Namespace(data_root=Path(temp), states=["vermont"], jobs_per_state=3,
                             smoke_test=False, dry_run=False, refresh=True, retry_failed=False)
            self.assertEqual(submit(args), 0)
            commands = [call.args[0] for call in run.call_args_list]
            self.assertIn("--dependency=singleton", commands[0])
            self.assertIn("--dependency=singleton,afterany:10", commands[1])
            self.assertIn("--dependency=singleton,afterany:11", commands[2])
            self.assertEqual([i for i, command in enumerate(commands) if "--refresh" in command], [0])
            self.assertEqual(len(next(Path(temp).rglob("jobs.jsonl")).read_text().splitlines()), 3)
