from __future__ import annotations


import argparse
import csv
import hashlib
import json
import re
import time
from pathlib import Path
from urllib.parse import parse_qs, unquote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


BASE_URL = "https://www.atg.wa.gov"
LIST_URL = "https://www.atg.wa.gov/data-breach-notifications?page={page}"
DEFAULT_OUTPUT_DIR = Path(
    r"D:\UNC\IRMII\data-breach-project\data\washington"
)


def make_session() -> requests.Session:
    """Create a browser-like requests session with retries."""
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

    retry = Retry(
        total=3,
        backoff_factor=2,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET"],
        respect_retry_after_header=True,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def clean_text(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "").replace("\xa0", " ")).strip()


def safe_filename(value: str, max_length: int = 90) -> str:
    value = unquote(str(value or "")).lower().strip()
    value = re.sub(r"[^\w\s.-]", "", value)
    value = re.sub(r"\s+", "_", value).strip("._-")
    return (value or "unknown")[:max_length]


def fetch_html(
    session: requests.Session,
    url: str,
    delay: float,
    referer: str = "",
) -> str:
    time.sleep(delay)
    headers = {"Referer": referer} if referer else None
    response = session.get(url, timeout=90, headers=headers)
    response.raise_for_status()
    return response.text


def write_csv(path: Path, rows: list[dict], fields: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def normalized_header(value: str) -> str:
    value = clean_text(value).lower()
    return re.sub(r"[^a-z0-9]+", " ", value).strip()


def find_directory_table(soup: BeautifulSoup):
    """Find the table containing the five Washington directory columns."""
    required = [
        "date reported",
        "organization name",
        "date of breach",
        "washingtonians affected",
        "information compromised",
    ]

    for table in soup.find_all("table"):
        headers = " | ".join(
            normalized_header(cell.get_text(" ", strip=True))
            for cell in table.select("thead th, tr:first-child th")
        )
        if sum(term in headers for term in required) >= 4:
            return table
    return None


def map_columns(table) -> dict[str, int]:
    header_cells = table.select("thead th")
    if not header_cells:
        first_row = table.find("tr")
        header_cells = first_row.find_all(["th", "td"]) if first_row else []

    headers = [normalized_header(cell.get_text(" ", strip=True)) for cell in header_cells]
    aliases = {
        "date_reported": ["date reported", "reported date"],
        "organization_name": ["organization name", "organization"],
        "date_of_breach": ["date of breach", "breach date"],
        "washingtonians_affected": [
            "number of washingtonians affected",
            "washingtonians affected",
        ],
        "information_compromised": ["information compromised"],
    }

    mapping = {}
    for field, names in aliases.items():
        for index, header in enumerate(headers):
            if any(name in header for name in names):
                mapping[field] = index
                break
    return mapping


def cell_text(cells, index: int | None) -> str:
    if index is None or index >= len(cells):
        return ""
    return clean_text(cells[index].get_text(" ", strip=True))


def extract_listing_rows(
    soup: BeautifulSoup,
    page_url: str,
    page_number: int,
) -> list[dict]:
    """Extract directory metadata and each organization's detail URL."""
    table = find_directory_table(soup)
    if table is None:
        return []

    columns = map_columns(table)
    html_rows = table.select("tbody tr") or table.find_all("tr")[1:]
    records = []

    for row_number, row in enumerate(html_rows, start=1):
        cells = row.find_all("td", recursive=False) or row.find_all("td")
        if not cells:
            continue

        org_index = columns.get("organization_name")
        org_cell = cells[org_index] if org_index is not None and org_index < len(cells) else row
        org_link = org_cell.select_one("a[href]")

        detail_url = ""
        if org_link:
            possible_url = urljoin(page_url, org_link.get("href", ""))
            if "/data-breach-notifications/" in urlparse(possible_url).path.lower():
                detail_url = possible_url

        record = {
            "state": "WA",
            "listing_page_number": page_number,
            "listing_row_number": row_number,
            "listing_url": page_url,
            "date_reported": cell_text(cells, columns.get("date_reported")),
            "organization_name": cell_text(cells, org_index),
            "date_of_breach": cell_text(cells, columns.get("date_of_breach")),
            "washingtonians_affected": cell_text(
                cells, columns.get("washingtonians_affected")
            ),
            "information_compromised": cell_text(
                cells, columns.get("information_compromised")
            ),
            "detail_url": detail_url,
            "row_text": clean_text(row.get_text(" ", strip=True)),
        }

        if record["organization_name"] or record["detail_url"]:
            records.append(record)

    return records


def extract_listing_rows_fallback(
    soup: BeautifulSoup,
    page_url: str,
    page_number: int,
) -> list[dict]:
    """Fallback when the directory is not represented as a normal table."""
    records = []
    seen = set()

    for row_number, link in enumerate(
        soup.select("a[href*='/data-breach-notifications/search/']"), start=1
    ):
        detail_url = urljoin(page_url, link.get("href", ""))
        if detail_url in seen:
            continue
        seen.add(detail_url)

        container = link.find_parent("tr") or link.find_parent("article") or link.parent
        records.append(
            {
                "state": "WA",
                "listing_page_number": page_number,
                "listing_row_number": row_number,
                "listing_url": page_url,
                "date_reported": "",
                "organization_name": clean_text(link.get_text(" ", strip=True)),
                "date_of_breach": "",
                "washingtonians_affected": "",
                "information_compromised": "",
                "detail_url": detail_url,
                "row_text": clean_text(
                    container.get_text(" ", strip=True) if container else ""
                ),
            }
        )
    return records


def largest_page_index(soup: BeautifulSoup) -> int | None:
    values = []
    for link in soup.select("a[href*='page=']"):
        query = parse_qs(urlparse(link.get("href", "")).query)
        values.extend(int(value) for value in query.get("page", []) if value.isdigit())
    return max(values) if values else None


def detail_file_stem(record: dict) -> str:
    path_name = Path(urlparse(record["detail_url"]).path).name
    slug = safe_filename(path_name or record["organization_name"], 70)
    url_hash = hashlib.sha1(record["detail_url"].encode("utf-8")).hexdigest()[:10]
    return f"{slug}_{url_hash}"


def main_content(soup: BeautifulSoup):
    for selector in (
        "main",
        "article",
        "#block-wagov-content",
        ".region-content",
        "#content",
    ):
        node = soup.select_one(selector)
        if node:
            return node
    return soup.body or soup


def extract_labeled_fields(soup: BeautifulSoup) -> dict[str, str]:
    """Collect common label/value structures from an organization page."""
    content = main_content(soup)
    fields = {}

    for term in content.select("dt"):
        value = term.find_next_sibling("dd")
        if value:
            fields[clean_text(term.get_text(" ", strip=True)).rstrip(":")] = clean_text(
                value.get_text(" ", strip=True)
            )

    for row in content.select("table tr"):
        cells = row.find_all(["th", "td"])
        if len(cells) == 2:
            label = clean_text(cells[0].get_text(" ", strip=True)).rstrip(":")
            value = clean_text(cells[1].get_text(" ", strip=True))
            if label and value and len(label) <= 100:
                fields.setdefault(label, value)

    for field in content.select(".field"):
        label = field.select_one(".field__label, .field-label")
        value = field.select_one(".field__item, .field-item, .field__items")
        if label and value:
            fields.setdefault(
                clean_text(label.get_text(" ", strip=True)).rstrip(":"),
                clean_text(value.get_text(" ", strip=True)),
            )

    return fields


def extract_pdf_links(soup: BeautifulSoup, detail_url: str) -> list[dict]:
    """Find PDF links in anchors, iframes, embeds, and objects."""
    content = main_content(soup)
    found = {}

    selectors = [
        ("a[href]", "href", "a"),
        ("iframe[src]", "src", "iframe"),
        ("embed[src]", "src", "embed"),
        ("object[data]", "data", "object"),
    ]

    for selector, attribute, source in selectors:
        for node in content.select(selector):
            url = urljoin(detail_url, node.get(attribute, "").strip())
            if not unquote(urlparse(url).path).lower().endswith(".pdf"):
                continue

            found.setdefault(
                url,
                {
                    "pdf_url": url,
                    "pdf_link_text": clean_text(node.get_text(" ", strip=True)),
                    "pdf_source_element": source,
                },
            )

    return list(found.values())


def pdf_filename(record: dict, pdf_url: str, pdf_index: int) -> str:
    year_match = re.search(
        r"\b(20\d{2})\b",
        " ".join(
            [record.get("date_reported", ""), record.get("date_of_breach", ""), pdf_url]
        ),
    )
    year = year_match.group(1) if year_match else ""
    pdf_hash = hashlib.sha1(pdf_url.encode("utf-8")).hexdigest()[:10]

    parts = ["wa"]
    if year:
        parts.append(year)
    parts.extend([detail_file_stem(record), f"doc{pdf_index:02d}", pdf_hash])
    return "_".join(parts) + ".pdf"


def download_pdf(
    session: requests.Session,
    pdf_url: str,
    output_path: Path,
    delay: float,
    referer: str,
) -> str:
    """Download a PDF, skip exact existing files, and verify PDF bytes."""
    if output_path.exists() and output_path.stat().st_size > 0:
        return "already_exists"

    time.sleep(delay)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = output_path.with_suffix(".pdf.part")

    with session.get(
        pdf_url,
        stream=True,
        timeout=120,
        allow_redirects=True,
        headers={"Referer": referer},
    ) as response:
        response.raise_for_status()
        first_bytes = b""

        with temp_path.open("wb") as file:
            for chunk in response.iter_content(65536):
                if not chunk:
                    continue
                if not first_bytes:
                    first_bytes = chunk[:8]
                file.write(chunk)

        content_type = response.headers.get("Content-Type", "").lower()
        if not first_bytes.startswith(b"%PDF-") and "application/pdf" not in content_type:
            temp_path.unlink(missing_ok=True)
            return f"not_pdf_content:{content_type or 'unknown_content_type'}"

    temp_path.replace(output_path)
    return "downloaded"


def scrape_washington(
    output_dir: Path,
    start_page: int,
    max_pages: int,
    limit: int | None,
    delay: float,
    skip_download: bool,
    refresh_html: bool,
) -> None:
    list_html_dir = output_dir / "raw_html" / "list_pages"
    detail_html_dir = output_dir / "raw_html" / "detail_pages"
    pdf_dir = output_dir / "raw_pdfs"
    metadata_dir = output_dir / "metadata"
    log_dir = output_dir / "logs"

    for directory in (list_html_dir, detail_html_dir, pdf_dir, metadata_dir, log_dir):
        directory.mkdir(parents=True, exist_ok=True)

    session = make_session()
    listing_by_url = {}
    errors = []
    detected_last_page = None
    previous_signature = ""

    print("Collecting Washington directory pages...")

    for page_number in range(start_page, start_page + max_pages):
        if detected_last_page is not None and page_number > detected_last_page:
            break

        page_url = LIST_URL.format(page=page_number)
        html_path = list_html_dir / f"washington_page_{page_number:03d}.html"
        print(f"List page {page_number}: {page_url}")

        try:
            if html_path.exists() and not refresh_html:
                html = html_path.read_text(encoding="utf-8")
            else:
                html = fetch_html(session, page_url, delay)
                html_path.write_text(html, encoding="utf-8")

            soup = BeautifulSoup(html, "html.parser")
            if detected_last_page is None:
                detected_last_page = largest_page_index(soup)
                if detected_last_page is not None:
                    print(f"  Last page index shown by site: {detected_last_page}")

            rows = extract_listing_rows(soup, page_url, page_number)
            if not rows:
                rows = extract_listing_rows_fallback(soup, page_url, page_number)
            if not rows:
                print("  No rows found; stopping.")
                break

            signature = hashlib.sha1(
                "|".join(row["detail_url"] or row["row_text"] for row in rows).encode()
            ).hexdigest()
            if signature == previous_signature:
                print("  Repeated page results; stopping.")
                break
            previous_signature = signature

            for row in rows:
                key = row["detail_url"] or hashlib.sha1(row["row_text"].encode()).hexdigest()
                listing_by_url.setdefault(key, row)

            print(f"  {len(rows)} rows; {len(listing_by_url)} unique total.")
            if limit is not None and len(listing_by_url) >= limit:
                break

        except Exception as error:
            print(f"  ERROR: {error}")
            errors.append(
                {
                    "state": "WA",
                    "stage": "listing_page",
                    "listing_page_number": page_number,
                    "organization_name": "",
                    "detail_url": page_url,
                    "pdf_url": "",
                    "local_pdf_path": "",
                    "error": str(error),
                }
            )

    listing_rows = list(listing_by_url.values())
    listing_rows.sort(key=lambda row: (row["listing_page_number"], row["listing_row_number"]))
    if limit is not None:
        listing_rows = listing_rows[:limit]

    detail_rows = []
    pdf_rows = []

    print(f"\nProcessing {len(listing_rows)} organization pages...")

    for index, record in enumerate(listing_rows, start=1):
        print(f"[{index}/{len(listing_rows)}] {record['organization_name']}")
        detail_url = record["detail_url"]

        if not detail_url:
            errors.append(
                {
                    "state": "WA",
                    "stage": "detail_page",
                    "listing_page_number": record["listing_page_number"],
                    "organization_name": record["organization_name"],
                    "detail_url": "",
                    "pdf_url": "",
                    "local_pdf_path": "",
                    "error": "No detail URL found in listing row.",
                }
            )
            continue

        html_path = detail_html_dir / f"{detail_file_stem(record)}.html"

        try:
            if html_path.exists() and not refresh_html:
                html = html_path.read_text(encoding="utf-8")
            else:
                html = fetch_html(session, detail_url, delay, record["listing_url"])
                html_path.write_text(html, encoding="utf-8")

            soup = BeautifulSoup(html, "html.parser")
            content = main_content(soup)
            title_node = soup.select_one("h1") or soup.title
            pdf_links = extract_pdf_links(soup, detail_url)

            detail_rows.append(
                {
                    **record,
                    "detail_title": clean_text(
                        title_node.get_text(" ", strip=True) if title_node else ""
                    ),
                    "detail_fields_json": json.dumps(
                        extract_labeled_fields(soup), ensure_ascii=False
                    ),
                    "detail_text": clean_text(content.get_text(" ", strip=True)),
                    "pdf_count": len(pdf_links),
                    "pdf_urls": "; ".join(item["pdf_url"] for item in pdf_links),
                    "detail_html_path": str(html_path),
                }
            )

            for pdf_index, pdf_link in enumerate(pdf_links, start=1):
                pdf_url = pdf_link["pdf_url"]
                local_path = pdf_dir / pdf_filename(record, pdf_url, pdf_index)

                try:
                    status = (
                        "skipped"
                        if skip_download
                        else download_pdf(session, pdf_url, local_path, delay, detail_url)
                    )
                    pdf_rows.append(
                        {
                            **record,
                            "pdf_index_on_detail_page": pdf_index,
                            **pdf_link,
                            "local_pdf_path": str(local_path),
                            "download_status": status,
                        }
                    )
                except Exception as error:
                    errors.append(
                        {
                            "state": "WA",
                            "stage": "pdf_download",
                            "listing_page_number": record["listing_page_number"],
                            "organization_name": record["organization_name"],
                            "detail_url": detail_url,
                            "pdf_url": pdf_url,
                            "local_pdf_path": str(local_path),
                            "error": str(error),
                        }
                    )

        except Exception as error:
            print(f"  DETAIL ERROR: {error}")
            errors.append(
                {
                    "state": "WA",
                    "stage": "detail_page",
                    "listing_page_number": record["listing_page_number"],
                    "organization_name": record["organization_name"],
                    "detail_url": detail_url,
                    "pdf_url": "",
                    "local_pdf_path": "",
                    "error": str(error),
                }
            )

    listing_fields = [
        "state",
        "listing_page_number",
        "listing_row_number",
        "listing_url",
        "date_reported",
        "organization_name",
        "date_of_breach",
        "washingtonians_affected",
        "information_compromised",
        "detail_url",
        "row_text",
    ]
    detail_fields = listing_fields + [
        "detail_title",
        "detail_fields_json",
        "detail_text",
        "pdf_count",
        "pdf_urls",
        "detail_html_path",
    ]
    pdf_fields = listing_fields + [
        "pdf_index_on_detail_page",
        "pdf_url",
        "pdf_link_text",
        "pdf_source_element",
        "local_pdf_path",
        "download_status",
    ]
    error_fields = [
        "state",
        "stage",
        "listing_page_number",
        "organization_name",
        "detail_url",
        "pdf_url",
        "local_pdf_path",
        "error",
    ]

    write_csv(metadata_dir / "wa_breach_table_rows.csv", listing_rows, listing_fields)
    write_csv(metadata_dir / "wa_detail_pages.csv", detail_rows, detail_fields)
    write_csv(
        metadata_dir / "wa_completed_pdf_downloads.csv", pdf_rows, pdf_fields
    )
    write_csv(log_dir / "wa_scrape_errors.csv", errors, error_fields)
    (metadata_dir / "wa_pdf_urls.txt").write_text(
        "\n".join(row["pdf_url"] for row in pdf_rows), encoding="utf-8"
    )

    print("\nDone.")
    print(f"Directory records: {len(listing_rows)}")
    print(f"Detail pages: {len(detail_rows)}")
    print(f"PDF records: {len(pdf_rows)}")
    print(f"Errors: {len(errors)}")
    print(f"Output folder: {output_dir}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Scrape Washington's Data Breach Notifications Directory, visit "
            "each organization page, and download notice PDFs."
        )
    )
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--start-page", type=int, default=0)
    parser.add_argument(
        "--max-pages",
        type=int,
        default=100,
        help="Safety cap; the scraper normally detects the last page automatically.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Only process the first N breach records.",
    )
    parser.add_argument("--delay", type=float, default=0.5)
    parser.add_argument("--skip-download", action="store_true")
    parser.add_argument("--refresh-html", action="store_true")
    args = parser.parse_args()

    scrape_washington(
        output_dir=args.output_dir,
        start_page=args.start_page,
        max_pages=args.max_pages,
        limit=args.limit,
        delay=args.delay,
        skip_download=args.skip_download,
        refresh_html=args.refresh_html,
    )


if __name__ == "__main__":
    main()
