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


BASE_URL = "https://attorneygeneral.delaware.gov"
START_URL = "https://attorneygeneral.delaware.gov/fraud/cpu/securitybreachnotification/database/"

DEFAULT_OUTPUT_DIR = Path(r"D:\UNC\IRMII\data-breach-project\data\delaware")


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
    Collapses whitespace.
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

    return path.endswith(".pdf") or ".pdf/" in path or ".pdf?" in url.lower()


def fetch_html(session: requests.Session, url: str, delay: float) -> str:
    """
    Downloads an HTML page.
    """
    time.sleep(delay)

    response = session.get(url, timeout=60)
    response.raise_for_status()

    return response.text


def find_delaware_table(soup: BeautifulSoup):
    """
    Finds the Delaware data breach table.

    The target table has headers like:
    Organization Name, Date(s) of Breach, Reported Date,
    Number of Potentially Affected Delaware Residents, Sample of Notice.
    """
    tables = soup.find_all("table")

    for table in tables:
        table_text = normalize_text(table.get_text(" ", strip=True)).lower()

        has_org = "organization name" in table_text
        has_breach = "date" in table_text and "breach" in table_text
        has_notice = "sample of notice" in table_text or "notice" in table_text

        if has_org and has_breach and has_notice:
            return table

    return None


def extract_pdf_links_from_cell(cell, page_url: str) -> list[dict]:
    """
    Extracts PDF links from a table cell.
    """
    links = []

    for link in cell.select("a[href]"):
        href = link.get("href", "").strip()
        link_text = normalize_text(link.get_text(" ", strip=True))

        if not href:
            continue

        pdf_url = normalize_url(href, page_url)

        if not is_pdf_url(pdf_url):
            continue

        links.append(
            {
                "pdf_url": pdf_url,
                "pdf_link_text": link_text,
            }
        )

    return links


def infer_year(*values: str) -> str:
    """
    Finds the first 20xx year in the supplied text values.
    """
    combined = " ".join(str(value or "") for value in values)
    match = re.search(r"\b(20\d{2})\b", combined)

    if match:
        return match.group(1)

    return ""


def get_pdf_stem(pdf_url: str) -> str:
    """
    Gets a safe stem from the PDF URL filename.
    """
    filename = Path(unquote(urlparse(pdf_url).path)).name
    stem = Path(filename).stem

    stem = safe_filename(stem, max_length=90)

    if not stem or stem == "unknown":
        return "notice"

    return stem


def choose_pdf_filename(record: dict) -> str:
    """
    Creates a stable Delaware PDF filename.

    Pattern:
    de_YEAR_ORG_HASH.pdf

    Delaware does not appear to provide a simple case ID in the table,
    so the URL hash prevents collisions and stays stable across reruns.
    """
    pdf_url = record["pdf_url"]

    year = infer_year(
        record.get("reported_date", ""),
        record.get("breach_dates", ""),
        pdf_url,
    )

    organization = safe_filename(record.get("organization_name", ""), max_length=70)
    url_hash = hashlib.sha1(pdf_url.encode("utf-8")).hexdigest()[:10]

    parts = ["de"]

    if year:
        parts.append(year)

    if organization != "unknown":
        parts.append(organization)

    parts.append(url_hash)

    return "_".join(parts) + ".pdf"


def extract_records_from_table(soup: BeautifulSoup, page_url: str) -> tuple[list[dict], list[dict]]:
    """
    Extracts Delaware table metadata and PDF-link records.

    Returns:
    - all_table_rows: one row per table row
    - pdf_records: one row per PDF link
    """
    table = find_delaware_table(soup)

    if table is None:
        raise ValueError("Could not find the Delaware breach table.")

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

        if "organization name" in joined and "sample of notice" in joined:
            continue

        if len(cells) < 4:
            continue

        data_row_number += 1

        organization_name = cell_texts[0] if len(cell_texts) > 0 else ""
        breach_dates = cell_texts[1] if len(cell_texts) > 1 else ""
        reported_date = cell_texts[2] if len(cell_texts) > 2 else ""
        affected_residents = cell_texts[3] if len(cell_texts) > 3 else ""

        notice_cell = cells[4] if len(cells) > 4 else cells[-1]
        notice_links = extract_pdf_links_from_cell(notice_cell, page_url)

        table_row = {
            "state": "DE",
            "row_number": data_row_number,
            "organization_name": organization_name,
            "breach_dates": breach_dates,
            "reported_date": reported_date,
            "affected_delaware_residents": affected_residents,
            "pdf_count": len(notice_links),
            "pdf_urls": "; ".join(link["pdf_url"] for link in notice_links),
            "row_text": normalize_text(row.get_text(" ", strip=True)),
        }

        all_table_rows.append(table_row)

        for pdf_index, link_record in enumerate(notice_links, start=1):
            pdf_records.append(
                {
                    "state": "DE",
                    "source": "table_pdf_link",
                    "row_number": data_row_number,
                    "pdf_index_in_row": pdf_index,
                    "organization_name": organization_name,
                    "breach_dates": breach_dates,
                    "reported_date": reported_date,
                    "affected_delaware_residents": affected_residents,
                    "pdf_url": link_record["pdf_url"],
                    "pdf_link_text": link_record["pdf_link_text"],
                    "row_text": normalize_text(row.get_text(" ", strip=True)),
                }
            )

    return all_table_rows, pdf_records


def extract_fallback_pdf_records(soup: BeautifulSoup, page_url: str) -> list[dict]:
    """
    Fallback if table parsing fails.

    This collects all PDF links from the page with nearby context.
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
                "state": "DE",
                "source": "fallback_page_pdf_link",
                "row_number": index,
                "pdf_index_in_row": 1,
                "organization_name": "",
                "breach_dates": "",
                "reported_date": "",
                "affected_delaware_residents": "",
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


def scrape_delaware(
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

    print("Downloading Delaware data breach database page...")
    html_text = fetch_html(session, START_URL, delay=delay)

    html_path = raw_html_dir / "delaware_breach_database.html"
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
                "state": "DE",
                "source": "table_parse",
                "row_number": "",
                "organization_name": "",
                "pdf_url": "",
                "local_pdf_path": "",
                "error": str(error),
            }
        )

    print(f"Found {len(all_table_rows)} Delaware table rows.")
    print(f"Found {len(pdf_records)} Delaware PDF link records.")

    if limit is not None:
        pdf_records = pdf_records[:limit]

    all_rows_fields = [
        "state",
        "row_number",
        "organization_name",
        "breach_dates",
        "reported_date",
        "affected_delaware_residents",
        "pdf_count",
        "pdf_urls",
        "row_text",
    ]

    write_csv(
        metadata_dir / "de_breach_table_rows.csv",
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
        "organization_name",
        "breach_dates",
        "reported_date",
        "affected_delaware_residents",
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
        "organization_name",
        "pdf_url",
        "local_pdf_path",
        "error",
    ]

    write_csv(
        metadata_dir / "de_completed_pdf_downloads.csv",
        completed_rows,
        completed_fields,
    )

    write_csv(
        log_dir / "de_pdf_download_errors.csv",
        error_rows,
        error_fields,
    )

    url_list_path = metadata_dir / "de_pdf_urls.txt"
    url_list_path.write_text(
        "\n".join(record["pdf_url"] for record in pdf_records),
        encoding="utf-8",
    )

    print()
    print("Done.")
    print(f"Output folder: {output_dir}")
    print(f"PDF folder: {pdf_dir}")
    print(f"Table metadata CSV: {metadata_dir / 'de_breach_table_rows.csv'}")
    print(f"Download metadata CSV: {metadata_dir / 'de_completed_pdf_downloads.csv'}")
    print(f"Error log: {log_dir / 'de_pdf_download_errors.csv'}")
    print(f"URL list: {url_list_path}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Download notice PDFs from Delaware's Data Security Breach Database."
    )

    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help=r"Output folder. Default: D:\UNC\IRMII\data-breach-project\data\delaware",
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

    scrape_delaware(
        output_dir=args.output_dir,
        limit=args.limit,
        delay=args.delay,
        skip_download=args.skip_download,
    )


if __name__ == "__main__":
    main()