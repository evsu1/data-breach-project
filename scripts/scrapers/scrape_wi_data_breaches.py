#!/usr/bin/env python3
"""Scrape Wisconsin DATCP data breach records from page text.

Wisconsin publishes breach notices as structured HTML text blocks rather than
as a table of PDF notice links. This scraper treats each "Company Name:" block
as one breach record and captures links inside that block as supporting
metadata.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup, Tag
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "data" / "wisconsin"
DEFAULT_INTERIM_DIR = PROJECT_ROOT / "data" / "interim" / "wisconsin"

SOURCE_PAGES = {
    "current": "https://datcp.wi.gov/Pages/Programs_Services/DataBreaches.aspx",
    "archive": "https://datcp.wi.gov/Pages/Programs_Services/DataBreachArchive.aspx",
}

MONTH_NAMES = (
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
)

FIELD_PATTERNS: Sequence[Tuple[str, str]] = (
    ("company_name", r"company\s*name"),
    ("date_of_incident", r"date\s*of\s*incident"),
    ("date_public_notified", r"date\s*public\s*notified"),
    ("data_accessed", r"d\s*ata\s*accessed|data\s*accessed"),
    ("who_is_affected", r"who\s+is\s+affected"),
    ("number_of_individuals_affected", r"number\s+of\s+individuals\s+affected"),
    ("number_of_wisconsin_residents_affected", r"number\s+of\s+wisconsin\s+residents\s+affected"),
    (
        "contact_or_more_information",
        r"who\s+and\s+how\s+to\s+contact.*|who\s+and\s+how.*questions.*additional\s+information.*",
    ),
    ("details", r"details"),
    ("notes", r"notes"),
)

RECORD_FIELDS = [
    "record_id",
    "state",
    "source_page",
    "source_url",
    "year_heading",
    "month_heading",
    "company_name",
    "date_of_incident",
    "date_public_notified",
    "data_accessed",
    "who_is_affected",
    "number_of_individuals_affected",
    "number_of_wisconsin_residents_affected",
    "contact_or_more_information",
    "details",
    "notes",
    "raw_record_text",
]

LINK_FIELDS = [
    "record_id",
    "state",
    "source_page",
    "source_url",
    "year_heading",
    "month_heading",
    "company_name",
    "link_number",
    "link_text",
    "url",
    "context_text",
]

SOURCE_FIELDS = [
    "state",
    "source_page",
    "source_url",
    "raw_html_path",
    "from_cache",
    "fetched_utc",
    "status",
    "record_count",
    "record_link_count",
    "error",
]

ERROR_FIELDS = [
    "state",
    "source_page",
    "source_url",
    "error",
]

TEXT_MANIFEST_FIELDS = [
    "record_id",
    "state",
    "source_page",
    "source_url",
    "year_heading",
    "month_heading",
    "company_name",
    "date_public_notified",
    "text_path",
    "text_length",
    "link_count",
]


@dataclass
class TextBlock:
    text: str
    links: List[Dict[str, str]] = field(default_factory=list)


@dataclass
class WorkingRecord:
    source_page: str
    source_url: str
    year_heading: str
    month_heading: str
    record_number: int
    field_parts: Dict[str, List[str]] = field(default_factory=dict)
    raw_lines: List[str] = field(default_factory=list)
    links: List[Dict[str, str]] = field(default_factory=list)
    current_field: Optional[str] = None


def make_session() -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/125.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }
    )
    retries = Retry(
        total=3,
        backoff_factor=2,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET"],
    )
    adapter = HTTPAdapter(max_retries=retries)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_text(value: str) -> str:
    text = str(value or "")
    replacements = {
        "\xa0": " ",
        "\u200b": "",
        "\ufeff": "",
        "â€‹": "",
        "：": ":",
    }
    for old, new in replacements.items():
        text = text.replace(old, new)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\s+([:;,.])", r"\1", text)
    text = re.sub(r"([:])(?=\S)", r"\1 ", text)
    return text.strip()


def normalize_url(url: str, page_url: str) -> str:
    return urljoin(page_url, str(url or "").strip())


def field_from_label(label: str) -> Optional[str]:
    cleaned = normalize_text(label).strip(": ").lower()
    for field_name, pattern in FIELD_PATTERNS:
        if re.fullmatch(pattern, cleaned, flags=re.I):
            return field_name
    return None


def is_label_without_colon(line: str) -> bool:
    return field_from_label(line) is not None


def match_field_line(line: str) -> Tuple[Optional[str], str]:
    cleaned = normalize_text(line)
    for field_name, pattern in FIELD_PATTERNS:
        match = re.match(rf"^\s*(?:{pattern})\s*:\s*(.*)$", cleaned, flags=re.I)
        if match:
            return field_name, normalize_text(match.group(1))
    return None, ""


def compact_split_label_lines(lines: Iterable[str]) -> List[str]:
    compacted: List[str] = []
    clean_lines = [normalize_text(line) for line in lines]
    clean_lines = [line for line in clean_lines if line and line not in {"*", "* * *", "---"}]

    i = 0
    while i < len(clean_lines):
        line = clean_lines[i]
        next_line = clean_lines[i + 1] if i + 1 < len(clean_lines) else ""

        if next_line and match_field_line(line + next_line)[0]:
            compacted.append(normalize_text(line + next_line))
            i += 2
            continue

        if is_label_without_colon(line) and next_line.startswith(":"):
            compacted.append(normalize_text(line + next_line))
            i += 2
            continue

        compacted.append(line)
        i += 1

    return compacted


def parse_month_heading(line: str) -> Tuple[str, str]:
    cleaned = normalize_text(line).strip("#*- ")
    match = re.fullmatch(r"([A-Za-z]+)\s+(20\d{2})", cleaned, flags=re.I)
    if not match or match.group(1).lower() not in MONTH_NAMES:
        return "", ""
    month = match.group(1).capitalize()
    year = match.group(2)
    return year, f"{month} {year}"


def parse_year_heading(line: str) -> str:
    cleaned = normalize_text(line).strip("#*- ")
    cleaned = re.sub(r"\s+", " ", cleaned)
    match = re.fullmatch(r"(20\d{2})(?:\s+Data\s+Breaches)?", cleaned, flags=re.I)
    return match.group(1) if match else ""


def is_record_start(line: str) -> bool:
    field_name, _value = match_field_line(line)
    return field_name == "company_name"


def make_record_id(record: Dict[str, str]) -> str:
    key = "|".join(
        [
            record.get("source_page", ""),
            record.get("year_heading", ""),
            record.get("month_heading", ""),
            record.get("company_name", ""),
            record.get("date_of_incident", ""),
            record.get("date_public_notified", ""),
            record.get("data_accessed", ""),
            record.get("raw_record_text", ""),
        ]
    )
    return "wi_" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]


def find_main_content(soup: BeautifulSoup) -> Tag:
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()

    label = soup.find(id=re.compile(r"ctl01_label$", re.I))
    if label:
        sibling = label.find_next_sibling("div")
        if isinstance(sibling, Tag):
            return sibling

    candidates = soup.select("div.ms-rtestate-field")
    if candidates:
        return max(candidates, key=lambda tag: tag.get_text(" ", strip=True).lower().count("company name"))

    body = soup.body
    if body is None:
        raise ValueError("Could not find page body")
    return body


def has_block_parent(tag: Tag, root: Tag, block_names: set[str]) -> bool:
    parent = tag.parent
    while isinstance(parent, Tag) and parent is not root:
        if parent.name in block_names:
            return True
        parent = parent.parent
    return False


def extract_links(tag: Tag, source_url: str) -> List[Dict[str, str]]:
    links: List[Dict[str, str]] = []
    seen: set[str] = set()
    context_text = normalize_text(tag.get_text(" ", strip=True))
    for link in tag.select("a[href]"):
        href = link.get("href", "")
        absolute_url = normalize_url(href, source_url)
        if not absolute_url or absolute_url in seen:
            continue
        seen.add(absolute_url)
        links.append(
            {
                "link_text": normalize_text(link.get_text(" ", strip=True)),
                "url": absolute_url,
                "context_text": context_text,
            }
        )
    return links


def iter_text_blocks(main: Tag, source_url: str) -> List[TextBlock]:
    block_names = {"h1", "h2", "h3", "h4", "h5", "h6", "p", "li", "button"}
    blocks: List[TextBlock] = []
    for tag in main.find_all(block_names, recursive=True):
        if not isinstance(tag, Tag):
            continue
        if has_block_parent(tag, main, block_names):
            continue
        lines = compact_split_label_lines(tag.get_text("\n", strip=True).splitlines())
        text = "\n".join(lines)
        if not text:
            continue
        blocks.append(TextBlock(text=text, links=extract_links(tag, source_url)))
    return blocks


def initial_field_parts() -> Dict[str, List[str]]:
    return {
        "company_name": [],
        "date_of_incident": [],
        "date_public_notified": [],
        "data_accessed": [],
        "who_is_affected": [],
        "number_of_individuals_affected": [],
        "number_of_wisconsin_residents_affected": [],
        "contact_or_more_information": [],
        "details": [],
        "notes": [],
    }


def append_record_line(record: WorkingRecord, line: str) -> None:
    field_name, field_value = match_field_line(line)
    record.raw_lines.append(line)
    if field_name:
        record.current_field = field_name
        if field_value:
            record.field_parts[field_name].append(field_value)
        return
    if record.current_field:
        record.field_parts[record.current_field].append(line)


def finalize_record(record: WorkingRecord) -> Dict[str, str]:
    values = {
        key: normalize_text(" ".join(parts))
        for key, parts in record.field_parts.items()
    }
    row = {
        "record_id": "",
        "state": "WI",
        "source_page": record.source_page,
        "source_url": record.source_url,
        "year_heading": record.year_heading,
        "month_heading": record.month_heading,
        **values,
        "raw_record_text": "\n".join(record.raw_lines),
    }
    row["record_id"] = make_record_id(row)
    return row


def parse_records_from_html(html_text: str, source_page: str, source_url: str) -> Tuple[List[Dict[str, str]], List[Dict[str, str]]]:
    soup = BeautifulSoup(html_text, "html.parser")
    main = find_main_content(soup)
    blocks = iter_text_blocks(main, source_url)

    records: List[Dict[str, str]] = []
    record_links: List[Dict[str, str]] = []
    current: Optional[WorkingRecord] = None
    current_year = ""
    current_month = ""
    record_number = 0

    def flush_current() -> None:
        nonlocal current
        if current is None:
            return
        row = finalize_record(current)
        if row.get("company_name"):
            records.append(row)
            seen_links: set[str] = set()
            link_number = 0
            for link in current.links:
                url = link.get("url", "")
                if not url or url in seen_links:
                    continue
                seen_links.add(url)
                link_number += 1
                record_links.append(
                    {
                        "record_id": row["record_id"],
                        "state": "WI",
                        "source_page": row["source_page"],
                        "source_url": row["source_url"],
                        "year_heading": row["year_heading"],
                        "month_heading": row["month_heading"],
                        "company_name": row["company_name"],
                        "link_number": str(link_number),
                        "link_text": link.get("link_text", ""),
                        "url": url,
                        "context_text": link.get("context_text", ""),
                    }
                )
        current = None

    for block in blocks:
        lines = compact_split_label_lines(block.text.splitlines())
        if not lines:
            continue

        block_belongs_to_record = False
        for line in lines:
            year, month = parse_month_heading(line)
            if month:
                flush_current()
                current_year = year
                current_month = month
                continue

            year_only = parse_year_heading(line)
            if year_only:
                flush_current()
                current_year = year_only
                current_month = ""
                continue

            if is_record_start(line):
                flush_current()
                record_number += 1
                current = WorkingRecord(
                    source_page=source_page,
                    source_url=source_url,
                    year_heading=current_year,
                    month_heading=current_month,
                    record_number=record_number,
                    field_parts=initial_field_parts(),
                )
                append_record_line(current, line)
                block_belongs_to_record = True
                continue

            if current is not None:
                append_record_line(current, line)
                block_belongs_to_record = True

        if current is not None and block_belongs_to_record:
            current.links.extend(block.links)

    flush_current()
    return records, record_links


def fetch_html(session: requests.Session, url: str, delay: float) -> str:
    time.sleep(delay)
    response = session.get(url, timeout=90)
    response.raise_for_status()
    return response.text


def write_csv(path: Path, rows: Iterable[Dict[str, Any]], fieldnames: Sequence[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def clean_directory_text_files(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    for stale_file in path.glob("*.txt"):
        stale_file.unlink()


def write_breach_text_files(
    records: Sequence[Dict[str, str]],
    links: Sequence[Dict[str, str]],
    interim_dir: Path,
) -> List[Dict[str, Any]]:
    text_dir = interim_dir / "breach_texts"
    clean_directory_text_files(text_dir)

    link_counts: Dict[str, int] = {}
    for link in links:
        record_id = link.get("record_id", "")
        if record_id:
            link_counts[record_id] = link_counts.get(record_id, 0) + 1

    manifest_rows: List[Dict[str, Any]] = []
    for record in records:
        record_id = record["record_id"]
        text_path = text_dir / f"{record_id}.txt"
        raw_text = str(record.get("raw_record_text", "")).rstrip() + "\n"
        text_path.write_text(raw_text, encoding="utf-8")
        manifest_rows.append(
            {
                "record_id": record_id,
                "state": record.get("state", "WI"),
                "source_page": record.get("source_page", ""),
                "source_url": record.get("source_url", ""),
                "year_heading": record.get("year_heading", ""),
                "month_heading": record.get("month_heading", ""),
                "company_name": record.get("company_name", ""),
                "date_public_notified": record.get("date_public_notified", ""),
                "text_path": str(text_path),
                "text_length": len(raw_text),
                "link_count": link_counts.get(record_id, 0),
            }
        )

    write_csv(interim_dir / "wi_breach_text_manifest.csv", manifest_rows, TEXT_MANIFEST_FIELDS)
    return manifest_rows


def scrape_wisconsin(
    output_dir: Path,
    interim_dir: Path,
    sources: Sequence[str],
    from_cache: bool,
    delay: float,
) -> None:
    raw_html_dir = output_dir / "raw_html"
    metadata_dir = output_dir / "metadata"
    log_dir = output_dir / "logs"
    raw_html_dir.mkdir(parents=True, exist_ok=True)
    metadata_dir.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)

    session = make_session()
    all_records: List[Dict[str, str]] = []
    all_links: List[Dict[str, str]] = []
    source_rows: List[Dict[str, Any]] = []
    error_rows: List[Dict[str, str]] = []

    for source_page in sources:
        source_url = SOURCE_PAGES[source_page]
        html_path = raw_html_dir / f"wi_{source_page}.html"
        source_row: Dict[str, Any] = {
            "state": "WI",
            "source_page": source_page,
            "source_url": source_url,
            "raw_html_path": str(html_path),
            "from_cache": str(bool(from_cache)),
            "fetched_utc": "",
            "status": "success",
            "record_count": 0,
            "record_link_count": 0,
            "error": "",
        }

        print(f"Processing Wisconsin {source_page} page...")
        print(source_url)
        try:
            if from_cache:
                if not html_path.exists():
                    raise FileNotFoundError(f"Cached HTML does not exist: {html_path}")
                html_text = html_path.read_text(encoding="utf-8", errors="replace")
            else:
                html_text = fetch_html(session, source_url, delay)
                html_path.write_text(html_text, encoding="utf-8")
                source_row["fetched_utc"] = now_utc()

            records, links = parse_records_from_html(html_text, source_page, source_url)
            source_row["record_count"] = len(records)
            source_row["record_link_count"] = len(links)
            all_records.extend(records)
            all_links.extend(links)
            print(f"  Extracted {len(records)} record(s), {len(links)} record link(s).")
        except Exception as exc:
            source_row["status"] = "failed"
            source_row["error"] = repr(exc)
            error_rows.append(
                {
                    "state": "WI",
                    "source_page": source_page,
                    "source_url": source_url,
                    "error": repr(exc),
                }
            )
            print(f"  ERROR: {exc}")
        source_rows.append(source_row)

    all_records.sort(key=lambda row: (row["source_page"], row["year_heading"], row["month_heading"], row["company_name"]))
    all_links.sort(key=lambda row: (row["source_page"], row["record_id"], int(row["link_number"] or 0)))

    write_csv(metadata_dir / "wi_breach_records.csv", all_records, RECORD_FIELDS)
    write_csv(metadata_dir / "wi_record_links.csv", all_links, LINK_FIELDS)
    write_csv(metadata_dir / "wi_source_pages.csv", source_rows, SOURCE_FIELDS)
    write_csv(log_dir / "wi_scrape_errors.csv", error_rows, ERROR_FIELDS)
    text_manifest_rows = write_breach_text_files(all_records, all_links, interim_dir)

    print()
    print("Done.")
    print(f"Records: {len(all_records)}")
    print(f"Record links: {len(all_links)}")
    print(f"Breach text files: {len(text_manifest_rows)}")
    print(f"Breach records CSV: {metadata_dir / 'wi_breach_records.csv'}")
    print(f"Record links CSV: {metadata_dir / 'wi_record_links.csv'}")
    print(f"Source pages CSV: {metadata_dir / 'wi_source_pages.csv'}")
    print(f"Error log: {log_dir / 'wi_scrape_errors.csv'}")
    print(f"Breach text manifest: {interim_dir / 'wi_breach_text_manifest.csv'}")
    print(f"Breach text folder: {interim_dir / 'breach_texts'}")


def parse_sources(values: Sequence[str]) -> List[str]:
    if "all" in values:
        return ["current", "archive"]
    invalid = [value for value in values if value not in SOURCE_PAGES]
    if invalid:
        raise ValueError(f"Invalid source(s): {invalid}. Valid choices: current, archive, all")
    return list(values)


def main() -> None:
    parser = argparse.ArgumentParser(description="Scrape Wisconsin DATCP data breach text records.")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--interim-dir", type=Path, default=DEFAULT_INTERIM_DIR)
    parser.add_argument("--sources", nargs="+", default=["all"], help="Sources: current, archive, or all.")
    parser.add_argument("--from-cache", action="store_true", help="Parse existing raw_html files instead of fetching.")
    parser.add_argument("--delay", type=float, default=0.5, help="Delay before each live page fetch.")
    parser.add_argument("--skip-download", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--limit-pdfs", type=int, default=None, help=argparse.SUPPRESS)
    args = parser.parse_args()

    sources = parse_sources(args.sources)
    scrape_wisconsin(
        output_dir=args.output_dir,
        interim_dir=args.interim_dir,
        sources=sources,
        from_cache=args.from_cache,
        delay=args.delay,
    )


if __name__ == "__main__":
    main()
