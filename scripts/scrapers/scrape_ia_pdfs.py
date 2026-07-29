from __future__ import annotations


import argparse
import csv
import hashlib
import re
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


BASE_URL = "https://www.iowaattorneygeneral.gov"
LANDING_PATH = "/for-consumers/security-breach-notifications"
DEFAULT_OUTPUT_DIR = Path(r"D:\UNC\IRMII\data-breach-project\data\iowa")

# Iowa changed its year-page URL format several times.
KNOWN_YEAR_PATHS = {
    2017: "/2017",
    2018: "/2018-security-breach-notifications",
    2019: "/2019",
    2020: "/2020-security-breach-notification",
    2021: "/2021-security-breach-notifications",
    2022: "/2022-security-breach-notifications",
    2023: "/2023-security-breach-notification",
    2024: "/2024-security-breach-notification",
    2025: "/2025-security-breach-notification",
    2026: "/2026-security-breach-notification",
}


def make_session() -> requests.Session:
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


def clean_text(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "").replace("\xa0", " ")).strip()


def safe_filename(value: str, max_length: int = 70) -> str:
    value = unquote(str(value or "")).strip().lower()
    value = re.sub(r"[^\w\s.-]", "", value)
    value = re.sub(r"\s+", "_", value).strip("._-")
    return (value or "unknown")[:max_length]


def absolute_url(href: str, page_url: str) -> str:
    return urljoin(page_url, str(href or "").strip().replace(" ", "%20"))


def is_pdf_url(url: str) -> bool:
    return urlparse(url).path.lower().endswith(".pdf") or ".pdf?" in url.lower()


def year_url_candidates(year: int) -> list[str]:
    paths = [
        KNOWN_YEAR_PATHS.get(year),
        f"/{year}",
        f"/{year}-security-breach-notification",
        f"/{year}-security-breach-notifications",
    ]
    urls = []
    for path in paths:
        if not path:
            continue
        url = f"{BASE_URL}{LANDING_PATH}{path}"
        if url not in urls:
            urls.append(url)
    return urls


def fetch_year_page(
    session: requests.Session, year: int, delay: float
) -> tuple[str, str]:
    errors = []
    for url in year_url_candidates(year):
        try:
            time.sleep(delay)
            response = session.get(url, timeout=60, allow_redirects=True)
            response.raise_for_status()
            return response.text, response.url
        except requests.RequestException as error:
            errors.append(f"{url}: {error}")
    raise RuntimeError("No Iowa year-page URL worked. " + " | ".join(errors))


def header_type(value: str) -> str:
    value = clean_text(value).lower()
    if any(word in value for word in ["business", "company", "organization", "entity"]):
        return "business_name"
    if "industry" in value:
        return "industry"
    if "reported" in value and "date" in value:
        return "reported_date"
    if "notice" in value or "document" in value:
        return "notice"
    return ""


def find_breach_table(soup: BeautifulSoup):
    for table in soup.find_all("table"):
        for row in table.find_all("tr"):
            headers = [header_type(cell.get_text(" ", strip=True)) for cell in row.find_all(["th", "td"])]
            if "business_name" in headers and "notice" in headers:
                return table, row, headers
    return None, None, []


def get_notice_type(link_text: str) -> str:
    value = clean_text(link_text).lower()
    for kind in ["supplemental", "amended", "updated", "initial"]:
        if kind in value:
            return kind
    return "notice"


def extract_year_records(
    html_text: str, year: int, page_url: str
) -> tuple[list[dict], list[dict]]:
    soup = BeautifulSoup(html_text, "html.parser")
    table, header_row, headers = find_breach_table(soup)
    table_rows = []
    pdf_records = []

    if table:
        rows = table.find_all("tr")
        for row_number, row in enumerate(rows[rows.index(header_row) + 1 :], start=1):
            cells = row.find_all("td")
            if not cells:
                continue

            values = [clean_text(cell.get_text(" ", strip=True)) for cell in cells]
            fields = {
                headers[i]: values[i]
                for i in range(min(len(headers), len(values)))
                if headers[i]
            }
            business = fields.get("business_name", values[0] if values else "")
            industry = fields.get("industry", "")
            reported = fields.get("reported_date", "")

            links = []
            for link in row.select("a[href]"):
                pdf_url = absolute_url(link.get("href", ""), page_url)
                if is_pdf_url(pdf_url):
                    links.append((pdf_url, clean_text(link.get_text(" ", strip=True))))
            links = list(dict.fromkeys(links))

            table_rows.append(
                {
                    "state": "IA",
                    "year": year,
                    "row_number": row_number,
                    "business_name": business,
                    "industry": industry,
                    "reported_date": reported,
                    "pdf_count": len(links),
                    "pdf_urls": "; ".join(url for url, _ in links),
                    "year_page_url": page_url,
                    "row_text": clean_text(row.get_text(" ", strip=True)),
                }
            )

            for pdf_index, (pdf_url, link_text) in enumerate(links, start=1):
                pdf_records.append(
                    {
                        "state": "IA",
                        "source": "table_pdf_link",
                        "year": year,
                        "row_number": row_number,
                        "pdf_index_in_row": pdf_index,
                        "business_name": business,
                        "industry": industry,
                        "reported_date": reported,
                        "notice_type": get_notice_type(link_text),
                        "pdf_link_text": link_text,
                        "pdf_url": pdf_url,
                        "year_page_url": page_url,
                        "row_text": clean_text(row.get_text(" ", strip=True)),
                    }
                )

    # Older pages may use lists or other layouts instead of the current table.
    if not pdf_records:
        seen = set()
        for link_number, link in enumerate(soup.select("a[href]"), start=1):
            pdf_url = absolute_url(link.get("href", ""), page_url)
            if not is_pdf_url(pdf_url) or pdf_url in seen:
                continue
            seen.add(pdf_url)
            container = (
                link.find_parent("tr")
                or link.find_parent("li")
                or link.find_parent("article")
                or link.find_parent("p")
                or link.find_parent("div")
            )
            context = clean_text(container.get_text(" ", strip=True)) if container else ""
            cells = container.find_all("td") if container and container.name == "tr" else []
            values = [clean_text(cell.get_text(" ", strip=True)) for cell in cells]
            link_text = clean_text(link.get_text(" ", strip=True))
            pdf_records.append(
                {
                    "state": "IA",
                    "source": "fallback_page_pdf_link",
                    "year": year,
                    "row_number": link_number,
                    "pdf_index_in_row": 1,
                    "business_name": values[0] if values else "",
                    "industry": "",
                    "reported_date": values[-2] if len(values) >= 2 else "",
                    "notice_type": get_notice_type(link_text),
                    "pdf_link_text": link_text,
                    "pdf_url": pdf_url,
                    "year_page_url": page_url,
                    "row_text": context,
                }
            )

    return table_rows, pdf_records


def choose_pdf_filename(record: dict) -> str:
    business = safe_filename(record.get("business_name", ""))
    notice = safe_filename(record.get("notice_type", "notice"), 20)
    url_hash = hashlib.sha1(record["pdf_url"].encode("utf-8")).hexdigest()[:10]
    parts = ["ia", str(record["year"])]
    if business != "unknown":
        parts.append(business)
    parts.extend([notice, url_hash])
    return "_".join(parts) + ".pdf"


def download_pdf(
    session: requests.Session, pdf_url: str, output_path: Path, delay: float
) -> str:
    if output_path.exists() and output_path.stat().st_size > 0:
        return "already_exists"

    time.sleep(delay)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = output_path.with_suffix(".pdf.part")

    try:
        with session.get(pdf_url, stream=True, timeout=90, allow_redirects=True) as response:
            response.raise_for_status()
            content_type = response.headers.get("Content-Type", "unknown")
            with open(temp_path, "wb") as file:
                for chunk in response.iter_content(64 * 1024):
                    if chunk:
                        file.write(chunk)

        with open(temp_path, "rb") as file:
            if b"%PDF-" not in file.read(1024):
                temp_path.unlink(missing_ok=True)
                return f"not_pdf_content:{content_type}"

        temp_path.replace(output_path)
        return "downloaded"
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise


def write_csv(path: Path, rows: list[dict], fields: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def scrape_iowa(
    output_dir: Path,
    start_year: int,
    end_year: int,
    limit: int | None,
    delay: float,
    skip_download: bool,
) -> None:
    year_html_dir = output_dir / "raw_html" / "year_pages"
    pdf_dir = output_dir / "raw_pdfs"
    metadata_dir = output_dir / "metadata"
    log_dir = output_dir / "logs"
    for folder in [year_html_dir, pdf_dir, metadata_dir, log_dir]:
        folder.mkdir(parents=True, exist_ok=True)

    session = make_session()
    table_rows = []
    pdf_by_url = {}
    year_status = []
    errors = []

    for year in range(start_year, end_year + 1):
        print(f"Collecting Iowa {year} notices...")
        try:
            html_text, page_url = fetch_year_page(session, year, delay)
            (year_html_dir / f"iowa_{year}.html").write_text(html_text, encoding="utf-8")
            year_rows, year_pdfs = extract_year_records(html_text, year, page_url)
            table_rows.extend(year_rows)
            for record in year_pdfs:
                pdf_by_url.setdefault(record["pdf_url"], record)
            year_status.append(
                {
                    "year": year,
                    "year_page_url": page_url,
                    "table_rows_found": len(year_rows),
                    "pdf_links_found": len(year_pdfs),
                    "status": "collected",
                }
            )
            print(f"  Table rows: {len(year_rows)} | PDF links: {len(year_pdfs)}")
        except Exception as error:
            print(f"  ERROR: {error}")
            year_status.append(
                {
                    "year": year,
                    "year_page_url": "",
                    "table_rows_found": 0,
                    "pdf_links_found": 0,
                    "status": "error",
                }
            )
            errors.append(
                {
                    "state": "IA",
                    "year": year,
                    "source": "year_page",
                    "source_url": year_url_candidates(year)[0],
                    "pdf_url": "",
                    "local_pdf_path": "",
                    "error": str(error),
                }
            )

    pdf_records = sorted(
        pdf_by_url.values(),
        key=lambda row: (row["year"], row["row_number"], row["pdf_url"]),
    )
    if limit is not None:
        pdf_records = pdf_records[:limit]

    completed = []
    print(f"Total unique Iowa PDF notices found: {len(pdf_records)}")
    for index, record in enumerate(pdf_records, start=1):
        local_path = pdf_dir / choose_pdf_filename(record)
        print(f"[{index}/{len(pdf_records)}] {local_path.name}")
        try:
            status = "skipped" if skip_download else download_pdf(
                session, record["pdf_url"], local_path, delay
            )
            completed.append(
                {**record, "local_pdf_path": str(local_path), "download_status": status}
            )
        except Exception as error:
            print(f"  ERROR: {error}")
            errors.append(
                {
                    "state": "IA",
                    "year": record["year"],
                    "source": "pdf_download",
                    "source_url": record["year_page_url"],
                    "pdf_url": record["pdf_url"],
                    "local_pdf_path": str(local_path),
                    "error": str(error),
                }
            )

    write_csv(
        metadata_dir / "ia_year_pages.csv",
        year_status,
        ["year", "year_page_url", "table_rows_found", "pdf_links_found", "status"],
    )
    write_csv(
        metadata_dir / "ia_breach_table_rows.csv",
        table_rows,
        [
            "state", "year", "row_number", "business_name", "industry",
            "reported_date", "pdf_count", "pdf_urls", "year_page_url", "row_text",
        ],
    )
    write_csv(
        metadata_dir / "ia_completed_pdf_downloads.csv",
        completed,
        [
            "state", "source", "year", "row_number", "pdf_index_in_row",
            "business_name", "industry", "reported_date", "notice_type",
            "pdf_link_text", "pdf_url", "local_pdf_path", "download_status",
            "year_page_url", "row_text",
        ],
    )
    write_csv(
        log_dir / "ia_scrape_errors.csv",
        errors,
        ["state", "year", "source", "source_url", "pdf_url", "local_pdf_path", "error"],
    )
    (metadata_dir / "ia_pdf_urls.txt").write_text(
        "\n".join(record["pdf_url"] for record in pdf_records), encoding="utf-8"
    )

    print("\nDone.")
    print(f"Output folder: {output_dir}")
    print(f"PDF folder: {pdf_dir}")
    print(f"Metadata: {metadata_dir / 'ia_completed_pdf_downloads.csv'}")
    print(f"Error log: {log_dir / 'ia_scrape_errors.csv'}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Scrape Iowa Attorney General security-breach notice PDFs."
    )
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--start-year", type=int, default=2017)
    parser.add_argument("--end-year", type=int, default=datetime.now().year)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--delay", type=float, default=0.5)
    parser.add_argument("--skip-download", action="store_true")
    args = parser.parse_args()

    if args.start_year > args.end_year:
        raise SystemExit("--start-year cannot be greater than --end-year")

    scrape_iowa(
        args.output_dir,
        args.start_year,
        args.end_year,
        args.limit,
        args.delay,
        args.skip_download,
    )


if __name__ == "__main__":
    main()
