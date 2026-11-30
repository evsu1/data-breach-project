"""Resumable discovery, document download, and manifest export."""

from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import signal
from tempfile import NamedTemporaryFile
import time
from urllib.parse import urlsplit

import requests

from .adapters import IOWA_SITEMAP, canonical, digest, document, is_pdf, parse_detail, parse_listing
from .config import DATA_ROOT, SOURCES


METADATA = Path("metadata/scrape_batch")
COMPLETE = "_SCRAPE_COMPLETE"
RECORD_FIELDS = (
    "record_id", "state", "organization_name", "reported_date", "breach_start_date",
    "breach_end_date", "state_residents", "archive_year", "listing_url", "detail_url",
    "raw_record_text", "document_count", "provenance", "source_fields_json",
)
DOCUMENT_FIELDS = (
    "record_id", "document_id", "document_type", "document_role", "link_text",
    "document_url", "local_path", "download_status", "sha256", "retry_count", "error",
)
PAGE_FIELDS = ("url", "final_url", "stage", "status", "local_path", "record_count", "error")


def atomic_write(path, write, *, binary=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    options = {"mode": "wb"} if binary else {"mode": "w", "encoding": "utf-8", "newline": ""}
    with NamedTemporaryFile(dir=path.parent, delete=False, **options) as file:
        temp = Path(file.name)
        try:
            write(file)
            file.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def write_json(path, data):
    atomic_write(path, lambda file: json.dump(data, file, ensure_ascii=False))


def write_rows(path, fields, rows):
    def write(file):
        writer = csv.DictWriter(file, fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)

    atomic_write(path, write)


def read_json(path):
    if path.is_file():
        with path.open(encoding="utf-8") as file:
            return json.load(file)
    return None


class OutOfTime(Exception):
    """Stop before starting more work and publish the current results."""


class FetchError(Exception):
    def __init__(self, message, status, retry_at=0):
        super().__init__(message)
        self.status = status
        self.retry_at = retry_at


class Deadline:
    def __init__(self, max_seconds):
        self.end = time.monotonic() + max_seconds
        if os.environ.get("SLURM_JOB_END_TIME"):
            left = float(os.environ["SLURM_JOB_END_TIME"]) - time.time() - 600
            self.end = min(self.end, time.monotonic() + left)
        self.stop = False

    def signal(self, *_):
        self.stop = True

    def check(self, delay=0):
        if self.stop or time.monotonic() + delay >= self.end:
            raise OutOfTime


def retry_after(value):
    if not value:
        return 0
    if value.isdigit():
        return time.time() + int(value)
    try:
        return parsedate_to_datetime(value).timestamp()
    except (ValueError, TypeError, OverflowError):
        return 0


class Fetcher:
    def __init__(self, deadline, delay):
        self.deadline = deadline
        self.delay = delay
        self.last_request = {}
        self.session = requests.Session()
        self.session.headers["User-Agent"] = "PublicBreachNoticeResearch/1.0"

    def get(self, url, referer=""):
        target = url
        for _ in range(6):
            host = urlsplit(target).hostname
            wait = max(0, self.last_request.get(host, 0) + self.delay - time.monotonic())
            self.deadline.check(wait + 20)
            time.sleep(wait)
            self.last_request[host] = time.monotonic()
            response = self.session.get(
                target, stream=True, allow_redirects=False, timeout=(10, 15),
                headers={"Referer": referer} if referer else None,
            )
            if response.is_redirect:
                with response:
                    target = canonical(response.headers["Location"], target)
                    if not target:
                        raise FetchError("Unsupported redirect", "unavailable")
                    continue
            if response.ok:
                return response
            with response:
                status = response.status_code
                message = f"HTTP {status} at {target}"
                if status in (401, 403):
                    raise FetchError(message, "blocked")
                if status in (408, 429) or status >= 500:
                    raise FetchError(message, "retry", retry_after(response.headers.get("Retry-After")))
                raise FetchError(message, "unavailable")
        raise FetchError("Too many redirects", "unavailable")

    def chunks(self, response):
        for chunk in response.iter_content(65536):
            self.deadline.check()
            if chunk:
                yield chunk


def pdf_hash(path, deadline):
    with path.open("rb") as file:
        if not re.match(rb"[\x00\t\n\f\r ]*%PDF-\d\.\d", file.read(1024)):
            return ""
        file.seek(max(0, path.stat().st_size - 65536))
        if not file.read().rstrip(b"\x00\t\n\f\r ").endswith(b"%%EOF"):
            return ""
        file.seek(0)
        checksum = sha256()
        for chunk in iter(lambda: file.read(65536), b""):
            deadline.check()
            checksum.update(chunk)
    return checksum.hexdigest()


@dataclass(frozen=True)
class Task:
    stage: str
    url: str
    referer: str = ""

    @property
    def key(self):
        return digest(f"{self.stage}:{self.url}")


def legacy_pdfs(root, state):
    matches = {}
    index = root / "metadata" / f"{state.lower()}_completed_pdf_downloads.csv"
    if not index.is_file():
        return matches
    with index.open(newline="", encoding="utf-8-sig") as file:
        for row in csv.DictReader(file):
            url = canonical(row.get("pdf_url", ""), "")
            filename = re.split(r"[/\\]", row.get("local_pdf_path") or "")[-1]
            if url and filename.lower().endswith(".pdf"):
                path = root / "raw_pdfs" / filename
                if path.is_file():
                    matches.setdefault(url, []).append((path, row))
    return matches


class Scrape:
    def __init__(self, args, deadline):
        self.state = args.state
        self.code, self.start_url = SOURCES[self.state]
        self.root = args.output_dir.resolve()
        self.meta = self.root / METADATA
        self.deadline = deadline
        self.fetcher = Fetcher(deadline, args.delay)
        self.limit = args.limit
        self.legacy = legacy_pdfs(self.root, self.code)
        self.reset = set()
        checkpoint = read_json(self.meta / "scrape_checkpoint.json")
        if not checkpoint or args.refresh:
            checkpoint = {"generation": str(time.time_ns()), "state": self.state}
            write_json(self.meta / "scrape_checkpoint.json", checkpoint)
            (self.meta / COMPLETE).unlink(missing_ok=True)
        self.work = self.meta / "work" / checkpoint["generation"]
        if args.retry_failed:
            self.reset = {
                file.stem for file in self.work.glob("*.json")
                if read_json(file)["status"] not in {"ok", "downloaded", "reused", "text"}
            }

    def relative(self, path):
        return path.relative_to(self.root).as_posix()

    def html(self, task):
        with self.fetcher.get(task.url, task.referer) as response:
            content = b"".join(self.fetcher.chunks(response))
            final_url = canonical(response.url, task.url)
        return content, final_url, self.cache_html(task, content)

    def cache_html(self, task, content):
        path = self.root / "raw_html" / "scrape_batch" / self.work.name / f"{task.key}.html"
        atomic_write(path, lambda file: file.write(content), binary=True)
        return self.relative(path)

    def discover(self, task):
        content, final_url, path = self.html(task)
        result = {"local_path": path, "final_url": final_url, "status": "ok"}
        try:
            if task.stage == "listing":
                page = parse_listing(self.state, content, final_url)
                result.update(records=page.records, next_urls=page.next_urls)
            else:
                text, attachments, fields = parse_detail(content, final_url)
                result.update(text=text, attachments=attachments, fields=fields)
        except ValueError as error:
            result.update(status="layout_error", error=str(error))
        return result

    def text_file(self, key, text):
        path = self.root / "raw_text" / "scrape_batch" / f"{key}.txt"
        data = (text.rstrip() + "\n").encode("utf-8")
        if not path.is_file() or path.read_bytes() != data:
            atomic_write(path, lambda file: file.write(data), binary=True)
        return {"local_path": self.relative(path), "sha256": sha256(data).hexdigest(), "status": "text"}

    def download(self, task):
        filename = f"{self.code.lower()}_{digest(task.url)}.pdf"
        path = self.root / "raw_pdfs" / filename
        candidates = [candidate for candidate, _ in self.legacy.get(task.url, [])] + [path]
        for candidate in candidates:
            if candidate.is_file() and (checksum := pdf_hash(candidate, self.deadline)):
                return {"local_path": self.relative(candidate), "sha256": checksum, "status": "reused"}
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(".pdf.part")
        try:
            with self.fetcher.get(task.url, task.referer) as response:
                final_url = canonical(response.url, task.url)
                with temp.open("wb") as file:
                    for chunk in self.fetcher.chunks(response):
                        file.write(chunk)
                if checksum := pdf_hash(temp, self.deadline):
                    temp.replace(path)
                    return {
                        "local_path": self.relative(path), "sha256": checksum,
                        "status": "downloaded", "final_url": final_url,
                    }
                mime = response.headers.get("Content-Type", "").split(";")[0].lower()
                if not is_pdf(task.url) and not is_pdf(final_url) and mime == "text/html":
                    content = temp.read_bytes()
                    text, attachments, _ = parse_detail(content, final_url)
                    self.cache_html(task, content)
                    return {
                        **self.text_file(digest(task.url), text),
                        "final_url": final_url, "attachments": attachments,
                    }
        finally:
            temp.unlink(missing_ok=True)
        raise FetchError("Response failed PDF validation or has an unsupported document type", "invalid")

    def process(self, task):
        self.deadline.check()
        path = self.work / f"{task.key}.json"
        if task.key in self.reset:
            path.unlink(missing_ok=True)
            self.reset.remove(task.key)
        saved = read_json(path)
        if saved and saved["status"] != "retry":
            if task.stage != "document" or not saved.get("local_path"):
                return saved
            output = self.root / saved["local_path"]
            if output.is_file():
                actual = (
                    pdf_hash(output, self.deadline) if saved["status"] != "text"
                    else sha256(output.read_bytes()).hexdigest()
                )
                if actual == saved["sha256"]:
                    return saved
            saved = None
        attempt = saved["retry_count"] if saved else 0
        result = saved
        while True:
            if result:
                wait = max(0, result["retry_at"] - time.time())
                try:
                    self.deadline.check(wait + 20)
                    while (wait := result["retry_at"] - time.time()) > 0:
                        self.deadline.check()
                        time.sleep(min(wait, 1))
                except OutOfTime:
                    # Keep the retry in the checkpoint and stop this allocation.
                    self.deadline.stop = True
                    return result
            try:
                result = self.download(task) if task.stage == "document" else self.discover(task)
            except (FetchError, requests.RequestException, ValueError) as error:
                status = error.status if isinstance(error, FetchError) else (
                    "retry" if isinstance(error, requests.RequestException) else "invalid"
                )
                attempt += 1
                next_try = getattr(error, "retry_at", 0) or time.time() + 2 ** attempt
                result = {"status": "failed" if status == "retry" and attempt >= 3 else status,
                          "error": str(error), "retry_at": next_try}
            result.update(url=task.url, stage=task.stage, retry_count=attempt)
            write_json(path, result)
            details = f" ({result['error']})" if result.get("error") else ""
            print(f"{task.stage}: {result['status']} {task.url}{details}")
            if result["status"] != "retry":
                return result

    def add_legacy_records(self, records):
        if self.state != "vermont" or self.limit is not None:
            return
        linked = {item["url"] for row in records.values() for item in row["attachments"]}
        by_detail = {}
        for row in records.values():
            if row.get("detail_url"):
                by_detail.setdefault(row["detail_url"], []).append(row)
        for url, candidates in self.legacy.items():
            if url in linked:
                continue
            for path, row in candidates:
                if pdf_hash(path, self.deadline):
                    detail = canonical(row.get("detail_url"), self.start_url)
                    matches = by_detail.get(detail, [])
                    attachment = document(url, row.get("pdf_link_text", ""))
                    if len(matches) == 1:
                        matches[0]["attachments"] = [*matches[0]["attachments"], attachment]
                        break
                    key = f"vt_legacy_{digest(detail or url)}"
                    legacy_record = records.setdefault(key, {
                        "record_id": key, "organization_name": row.get("notice_title", ""),
                        "archive_year": row.get("year_from_url", ""),
                        "detail_url": detail,
                        "raw_record_text": row.get("listing_context_text") or row.get("context_text", ""),
                        "provenance": "legacy_manifest", "attachments": [],
                    })
                    legacy_record["attachments"].append(attachment)
                    break

    def run(self):
        records, pages, documents, errors = {}, {}, [], []
        listings = {self.start_url: None}
        if self.state == "iowa":
            listings[IOWA_SITEMAP] = None
        signatures = set()
        results = {}
        exhausted = False
        try:
            while listings:
                url = next(iter(listings))
                listings.pop(url)
                if url in pages:
                    continue
                page = self.process(Task("listing", url))
                pages[url] = page
                if page["status"] != "ok":
                    continue
                found = page["records"]
                signature = tuple(row["record_id"] for row in found)
                if signature and signature in signatures:
                    if page["final_url"] in pages and page["final_url"] != url:
                        continue
                    pages[url] = {**page, "status": "layout_error", "error": "Repeated listing page"}
                    continue
                signatures.add(signature)
                for row in found:
                    records.setdefault(row["record_id"], row.copy())
                    if self.limit is not None and len(records) >= self.limit:
                        break
                if self.limit is not None and len(records) >= self.limit:
                    break
                for child in page["next_urls"]:
                    if child not in pages:
                        listings.setdefault(child, None)
            exhausted = not listings
            for row in records.values():
                if url := row.get("detail_url"):
                    if url not in pages:
                        pages[url] = self.process(Task("detail", url, row["listing_url"]))
                    detail = pages[url]
                    if detail["status"] == "ok":
                        row["attachments"] = row["attachments"] + detail["attachments"]
                        row["detail_fields"] = detail["fields"]
                        if not row["attachments"] and detail["text"]:
                            row["detail_text"] = detail["text"]
            self.add_legacy_records(records)
            for key, row in records.items():
                self.deadline.check()
                pending = {item["url"]: item for item in row["attachments"] if item["url"]}
                seen = set()
                has_document = False
                while pending:
                    url, item = pending.popitem()
                    if url in seen:
                        continue
                    seen.add(url)
                    if url not in results:
                        results[url] = self.process(Task("document", url, row.get("listing_url", "")))
                    result = results[url]
                    has_document |= result["status"] in {"downloaded", "reused", "text"}
                    entry = {**result, "document_type": "text" if result["status"] == "text" else "pdf"}
                    documents.append(document_entry(key, digest(url), item, entry))
                    for attachment in result.get("attachments", []):
                        pending.setdefault(attachment["url"], attachment)
                row["document_count"] = len(seen)
                if not has_document:
                    source = row.get("detail_text") or row["raw_record_text"]
                    kind = "text" if row.get("detail_text") else "table_metadata"
                    if source:
                        written = self.text_file(key, source)
                        entry = {**written, "document_type": kind}
                        item = document(
                            (row.get("detail_url") if kind == "text" else row.get("listing_url")) or "",
                            role=kind,
                        )
                        documents.append(document_entry(key, key, item, entry))
                        row["document_count"] += 1
        except OutOfTime:
            exhausted = False
            print("Stopping for wall time or signal. Progress will be reused by the next job.")
        for result in [*pages.values(), *results.values()]:
            if result["status"] not in {"ok", "downloaded", "reused", "text"}:
                errors.append(result)
        self.report(records, pages, documents, errors, exhausted)
        self.fetcher.session.close()
        return errors

    def report(self, records, pages, documents, errors, exhausted):
        completed = exhausted and not errors and self.limit is None and bool(records)
        for key, row in records.items():
            row["state"] = self.code
            row.setdefault("provenance", "public_listing")
            row["source_fields_json"] = json.dumps(
                {name: val for name, val in row.items() if name not in {"attachments", "detail_text"}},
                ensure_ascii=False,
            )
        write_rows(self.meta / "breach_records.csv", RECORD_FIELDS, records.values())
        write_rows(self.meta / "document_manifest.csv", DOCUMENT_FIELDS, documents)
        for page in pages.values():
            page["record_count"] = len(page.get("records", []))
        write_rows(self.meta / "source_pages.csv", PAGE_FIELDS, pages.values())
        write_rows(self.meta / "scrape_errors.csv", PAGE_FIELDS + ("retry_count", "retry_at"), errors)
        years = set()
        for row in records.values():
            years.update(re.findall(r"\b(?:19|20)\d{2}\b", row.get("archive_year") or row.get("reported_date", "")))
        summary = {
            "state": self.state, "completed": completed, "smoke_test": self.limit is not None,
            "resumable": not exhausted or any(error["status"] == "retry" for error in errors),
            "source_blocked": any(error["status"] == "blocked" and error["stage"] == "listing" for error in errors),
            "records": len(records), "pages_seen": len(pages), "years": sorted(years),
            "pdfs_downloaded": count_documents(documents, "downloaded", "download_status"),
            "pdfs_reused": count_documents(documents, "reused", "download_status"),
            "full_text": count_documents(documents, "text", "document_type"),
            "table_metadata": count_documents(documents, "table_metadata", "document_type"),
            "unresolved": len(errors), "updated_utc": datetime.now(timezone.utc).isoformat(),
        }
        write_json(self.meta / "summary.json", summary)
        if completed:
            write_json(self.meta / COMPLETE, summary)
        print(json.dumps(summary, indent=2))


def count_documents(documents, value, column):
    return len({row["document_id"] for row in documents if row[column] == value})


def document_entry(record_id, document_id, item, result):
    return {
        **result, "record_id": record_id, "document_id": document_id,
        "document_url": item["url"], "link_text": item["link_text"],
        "document_role": item["role"], "download_status": result["status"],
        "retry_count": result.get("retry_count", 0),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("state", choices=SOURCES)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--delay", type=float, default=1.0)
    parser.add_argument("--max-seconds", type=int, default=3 * 3600 + 50 * 60)
    parser.add_argument("--limit", type=int, help="Maximum records for an isolated smoke run")
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument("--retry-failed", action="store_true")
    args = parser.parse_args()
    if args.delay < 0 or args.max_seconds < 1 or (args.limit is not None and args.limit < 1):
        parser.error("delay must be nonnegative and max-seconds and limit must be positive")
    if args.limit is not None and args.output_dir is None:
        parser.error("--limit requires a separate --output-dir")
    args.output_dir = args.output_dir or DATA_ROOT / args.state
    meta = args.output_dir / METADATA
    if args.limit is not None and args.output_dir.resolve() == (DATA_ROOT / args.state).resolve():
        parser.error("smoke output cannot be the production state folder")
    if not args.refresh and not args.retry_failed:
        if (meta / COMPLETE).exists():
            print(f"{args.state}: already complete")
            return 0
        prior = read_json(meta / "summary.json")
        if prior and prior["source_blocked"] and not prior["resumable"]:
            print(f"{args.state}: source blocked, see {meta / 'scrape_errors.csv'}")
            return 1
    deadline = Deadline(args.max_seconds)
    for signum in (signal.SIGTERM, getattr(signal, "SIGUSR1", signal.SIGTERM)):
        signal.signal(signum, deadline.signal)
    errors = Scrape(args, deadline).run()
    return int(any(error["status"] != "retry" for error in errors))
