from __future__ import annotations


import argparse
import csv
import hashlib
import re
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse, unquote

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


BASE_URL = "https://cca.hawaii.gov"
START_URL = "https://cca.hawaii.gov/ocp/notices/security-breach/"

DEFAULT_OUTPUT_DIR = Path(r"D:\UNC\IRMII\data-breach-project\data\hawaii")


def make_session() -> requests.Session:
    """
    Creates a reusable requests session with retry behavior.
    """
    session = requests.Session()

    session.headers.update(
        {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/125.0.0.0 Safari/537.36"
            ),
            "Accept": (
                "text/html,application/xhtml+xml,application/xml;"
                "q=0.9,application/pdf,*/*;q=0.8"
            ),
            "Accept-Language": "en-US,en;q=0.9",
            "Connection": "keep-alive",
            "Upgrade-Insecure-Requests": "1",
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


def safe_filename(text: str, max_length: int = 100) -> str:
    """
    Converts messy text into a Windows-safe filename.
    """
    text = unquote(str(text or ""))
    text = text.strip().lower()
    text = re.sub(r"[^\w\s.-]", "", text)
    text = re.sub(r"\s+", "_", text)
    text = text.strip("._-")

    if not text:
        return "unknown"

    return text[:max_length]


def normalize_text(text: str) -> str:
    """
    Collapses repeated whitespace.
    """
    return re.sub(r"\s+", " ", str(text or "")).strip()


def normalize_url(url: str, page_url: str = START_URL) -> str:
    """
    Converts relative URLs into absolute URLs.
    """
    url = str(url or "").strip()
    url = url.replace(" ", "%20")
    return urljoin(page_url, url)


def is_pdf_url(url: str) -> bool:
    """
    Returns True if a URL looks like a PDF.
    """
    parsed = urlparse(url)
    path = parsed.path.lower()

    return path.endswith(".pdf") or ".pdf?" in url.lower()


def fetch_html(session: requests.Session, url: str, delay: float) -> str:
    """
    Downloads an HTML page.
    """
    time.sleep(delay)

    response = session.get(url, timeout=60)
    response.raise_for_status()

    return response.text


def find_hawaii_table(soup: BeautifulSoup):
    """
    Finds the Hawaii security breach notice table.

    Expected headers:
    Date Notified, Case Number, Breached Entity Name,
    Breach type, Hawaii Residents Impacted, Link to Letter.
    """
    tables = soup.find_all("table")

    for table in tables:
        table_text = normalize_text(table.get_text(" ", strip=True)).lower()

        has_date = "date notified" in table_text
        has_case = "case number" in table_text
        has_entity = "breached entity name" in table_text
        has_residents = "hawaii residents impacted" in table_text
        has_letter = "link to letter" in table_text or "letter" in table_text

        if has_date and has_case and has_entity and has_residents and has_letter:
            return table

    return None


def extract_pdf_links_from_cell(cell, page_url: str) -> list[dict]:
    """
    Extracts PDF links from one table cell.
    """
    links = []

    for link in cell.select("a[href]"):
        href = link.get("href", "").strip()

        if not href:
            continue

        pdf_url = normalize_url(href, page_url)

        if not is_pdf_url(pdf_url):
            continue

        links.append(
            {
                "pdf_url": pdf_url,
                "pdf_link_text": normalize_text(link.get_text(" ", strip=True)),
            }
        )

    return links


def infer_year(*values: str) -> str:
    """
    Finds the first 20xx year in supplied text values.
    """
    combined = " ".join(str(value or "") for value in values)
    match = re.search(r"\b(20\d{2})\b", combined)

    if match:
        return match.group(1)

    return ""


def choose_pdf_filename(record: dict) -> str:
    """
    Creates a stable Hawaii PDF filename.

    Pattern:
    hi_YEAR_CASE_HASH.pdf

    Business/entity name stays in the metadata CSV rather than the filename.
    """
    pdf_url = record["pdf_url"]

    year = infer_year(
        record.get("date_notified", ""),
        record.get("case_number", ""),
        pdf_url,
    )

    case_number = safe_filename(record.get("case_number", ""), max_length=40)
    url_hash = hashlib.sha1(pdf_url.encode("utf-8")).hexdigest()[:10]

    parts = ["hi"]

    if year:
        parts.append(year)

    if case_number != "unknown":
        parts.append(case_number)

    parts.append(url_hash)

    return "_".join(parts) + ".pdf"


def extract_records_from_table(soup: BeautifulSoup, page_url: str) -> tuple[list[dict], list[dict]]:
    """
    Extracts Hawaii table rows and PDF records.

    Returns:
    - all_table_rows: one row per breach table row
    - pdf_records: one row per PDF link
    """
    table = find_hawaii_table(soup)

    if table is None:
        raise ValueError("Could not find the Hawaii security breach notice table.")

    all_table_rows = []
    pdf_records = []

    rows = table.find_all("tr")
    data_row_number = 0

    for row in rows:
        cells = row.find_all(["td", "th"])

        if not cells:
            continue

        cell_texts = [normalize_text(cell.get_text(" ", strip=True)) for cell in cells]
        joined = " ".join(cell_texts).lower()

        if "date notified" in joined and "case number" in joined:
            continue

        if len(cells) < 5:
            continue

        data_row_number += 1

        date_notified = cell_texts[0] if len(cell_texts) > 0 else ""
        case_number = cell_texts[1] if len(cell_texts) > 1 else ""
        breached_entity_name = cell_texts[2] if len(cell_texts) > 2 else ""
        breach_type = cell_texts[3] if len(cell_texts) > 3 else ""
        hawaii_residents_impacted = cell_texts[4] if len(cell_texts) > 4 else ""

        notice_cell = cells[5] if len(cells) > 5 else cells[-1]
        notice_links = extract_pdf_links_from_cell(notice_cell, page_url)

        table_row = {
            "state": "HI",
            "row_number": data_row_number,
            "date_notified": date_notified,
            "case_number": case_number,
            "breached_entity_name": breached_entity_name,
            "breach_type": breach_type,
            "hawaii_residents_impacted": hawaii_residents_impacted,
            "pdf_count": len(notice_links),
            "pdf_urls": "; ".join(link["pdf_url"] for link in notice_links),
            "row_text": normalize_text(row.get_text(" ", strip=True)),
        }

        all_table_rows.append(table_row)

        for pdf_index, link_record in enumerate(notice_links, start=1):
            pdf_records.append(
                {
                    "state": "HI",
                    "source": "table_pdf_link",
                    "row_number": data_row_number,
                    "pdf_index_in_row": pdf_index,
                    "date_notified": date_notified,
                    "case_number": case_number,
                    "breached_entity_name": breached_entity_name,
                    "breach_type": breach_type,
                    "hawaii_residents_impacted": hawaii_residents_impacted,
                    "pdf_url": link_record["pdf_url"],
                    "pdf_link_text": link_record["pdf_link_text"],
                    "row_text": normalize_text(row.get_text(" ", strip=True)),
                }
            )

    return all_table_rows, pdf_records


def extract_fallback_pdf_records(soup: BeautifulSoup, page_url: str) -> list[dict]:
    """
    Fallback if table parsing fails.

    Collects all PDF links from the page with nearby context.
    """
    records = []
    seen_urls = set()

    for index, link in enumerate(soup.select("a[href]"), start=1):
        href = link.get("href", "").strip()

        if not href:
            continue

        pdf_url = normalize_url(href, page_url)

        if not is_pdf_url(pdf_url):
            continue

        if pdf_url in seen_urls:
            continue

        seen_urls.add(pdf_url)

        container = (
            link.find_parent("tr")
            or link.find_parent("li")
            or link.find_parent("article")
            or link.find_parent("div")
        )

        context_text = ""
        if container:
            context_text = normalize_text(container.get_text(" ", strip=True))

        records.append(
            {
                "state": "HI",
                "source": "fallback_page_pdf_link",
                "row_number": index,
                "pdf_index_in_row": 1,
                "date_notified": "",
                "case_number": "",
                "breached_entity_name": "",
                "breach_type": "",
                "hawaii_residents_impacted": "",
                "pdf_url": pdf_url,
                "pdf_link_text": normalize_text(link.get_text(" ", strip=True)),
                "row_text": context_text,
            }
        )

    return records


def download_pdf(session: requests.Session, pdf_url: str, output_path: Path, delay: float) -> str:
    """
    Downloads one PDF.

    Returns:
    downloaded
    already_exists
    not_pdf_content
    """
    if output_path.exists() and output_path.stat().st_size > 0:
        return "already_exists"

    time.sleep(delay)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = output_path.with_suffix(output_path.suffix + ".part")

    with session.get(pdf_url, stream=True, timeout=90, allow_redirects=True) as response:
        response.raise_for_status()

        content_type = response.headers.get("Content-Type", "").lower()
        final_url = response.url.lower()

        looks_like_pdf = (
            "pdf" in content_type
            or final_url.endswith(".pdf")
            or ".pdf?" in final_url
        )

        if not looks_like_pdf:
            return f"not_pdf_content:{content_type or 'unknown_content_type'}"

        with open(temp_path, "wb") as file:
            for chunk in response.iter_content(chunk_size=1024 * 64):
                if chunk:
                    file.write(chunk)

    temp_path.replace(output_path)

    return "downloaded"


def write_csv(path: Path, rows: list[dict], fieldnames: list[str]) -> None:
    """
    Writes dictionaries to a CSV file.
    """
    path.parent.mkdir(parents=True, exist_ok=True)

    with open(path, "w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def scrape_hawaii(
    output_dir: Path,
    limit: int | None,
    delay: float,
    skip_download: bool,
) -> None:
    raw_html_dir = output_dir / "raw_html"
    pdf_dir = output_dir / "raw_pdfs"
    metadata_dir = output_dir / "metadata"
    log_dir = output_dir / "logs"

    raw_html_dir.mkdir(parents=True, exist_ok=True)
    pdf_dir.mkdir(parents=True, exist_ok=True)
    metadata_dir.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)

    session = make_session()

    print("Downloading Hawaii security breach notices page...")
    html_text = fetch_html(session, START_URL, delay=delay)

    html_path = raw_html_dir / "hawaii_security_breach_notices.html"
    html_path.write_text(html_text, encoding="utf-8")

    soup = BeautifulSoup(html_text, "html.parser")

    error_rows = []

    try:
        all_table_rows, pdf_records = extract_records_from_table(soup, START_URL)
    except Exception as error:
        print(f"Table parsing failed: {error}")
        print("Using fallback PDF-link extraction.")

        all_table_rows = []
        pdf_records = extract_fallback_pdf_records(soup, START_URL)

        error_rows.append(
            {
                "state": "HI",
                "source": "table_parse",
                "row_number": "",
                "case_number": "",
                "breached_entity_name": "",
                "pdf_url": "",
                "local_pdf_path": "",
                "error": str(error),
            }
        )

    print(f"Found {len(all_table_rows)} Hawaii table rows.")
    print(f"Found {len(pdf_records)} Hawaii PDF link records.")

    if limit is not None:
        pdf_records = pdf_records[:limit]

    all_rows_fields = [
        "state",
        "row_number",
        "date_notified",
        "case_number",
        "breached_entity_name",
        "breach_type",
        "hawaii_residents_impacted",
        "pdf_count",
        "pdf_urls",
        "row_text",
    ]

    write_csv(
        metadata_dir / "hi_breach_table_rows.csv",
        all_table_rows,
        all_rows_fields,
    )

    completed_rows = []

    for index, record in enumerate(pdf_records, start=1):
        pdf_url = record["pdf_url"]
        local_pdf_name = choose_pdf_filename(record)
        local_pdf_path = pdf_dir / local_pdf_name

        print(f"[{index}/{len(pdf_records)}] {local_pdf_name}")

        try:
            if skip_download:
                download_status = "skipped"
            else:
                download_status = download_pdf(
                    session=session,
                    pdf_url=pdf_url,
                    output_path=local_pdf_path,
                    delay=delay,
                )

            completed_rows.append(
                {
                    **record,
                    "local_pdf_path": str(local_pdf_path),
                    "download_status": download_status,
                }
            )

        except Exception as error:
            print(f"  ERROR: {error}")

            error_rows.append(
                {
                    **record,
                    "local_pdf_path": str(local_pdf_path),
                    "error": str(error),
                }
            )

    completed_fields = [
        "state",
        "source",
        "row_number",
        "pdf_index_in_row",
        "date_notified",
        "case_number",
        "breached_entity_name",
        "breach_type",
        "hawaii_residents_impacted",
        "pdf_url",
        "local_pdf_path",
        "download_status",
        "pdf_link_text",
        "row_text",
    ]

    error_fields = [
        "state",
        "source",
        "row_number",
        "case_number",
        "breached_entity_name",
        "pdf_url",
        "local_pdf_path",
        "error",
    ]

    write_csv(
        metadata_dir / "hi_completed_pdf_downloads.csv",
        completed_rows,
        completed_fields,
    )

    write_csv(
        log_dir / "hi_pdf_download_errors.csv",
        error_rows,
        error_fields,
    )

    url_list_path = metadata_dir / "hi_pdf_urls.txt"
    url_list_path.write_text(
        "\n".join(record["pdf_url"] for record in pdf_records),
        encoding="utf-8",
    )

    print()
    print("Done.")
    print(f"Output folder: {output_dir}")
    print(f"PDF folder: {pdf_dir}")
    print(f"Table metadata CSV: {metadata_dir / 'hi_breach_table_rows.csv'}")
    print(f"Download metadata CSV: {metadata_dir / 'hi_completed_pdf_downloads.csv'}")
    print(f"Error log: {log_dir / 'hi_pdf_download_errors.csv'}")
    print(f"URL list: {url_list_path}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Download notice PDFs from Hawaii OCP Security Breach Notices."
    )

    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help=r"Output folder. Default: D:\UNC\IRMII\data-breach-project\data\hawaii",
    )

    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Only process the first N PDFs. Use this for testing.",
    )

    parser.add_argument(
        "--delay",
        type=float,
        default=0.5,
        help="Seconds to wait before each request. Default: 0.5",
    )

    parser.add_argument(
        "--skip-download",
        action="store_true",
        help="Collect metadata and PDF URLs only; do not download PDFs.",
    )

    args = parser.parse_args()

    scrape_hawaii(
        output_dir=args.output_dir,
        limit=args.limit,
        delay=args.delay,
        skip_download=args.skip_download,
    )


if __name__ == "__main__":
    main()