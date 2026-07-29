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


BASE_URL = "https://ago.vermont.gov"
START_URL_TEMPLATE = "https://ago.vermont.gov/categories/security-breach-notices?page={page}"

DEFAULT_OUTPUT_DIR = Path(r"D:\UNC\IRMII\data-breach-project\data\vermont")


def make_session() -> requests.Session:
    """
    Creates a reusable requests session with retry behavior and browser-like headers.
    """
    session = requests.Session()

    #session.headers.update(
    #{
    #    "User-Agent": "Mozilla/5.0"
    #}
#)


    session.headers.update(
        {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/125.0.0.0 Safari/537.36"
            ),
            "Accept": (
                "text/html,application/xhtml+xml,application/xml;"
                "q=0.9,image/avif,image/webp,*/*;q=0.8"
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

def safe_filename(text: str, max_length: int = 120) -> str:
    """
    Converts text into a Windows-safe filename.
    """
    text = unquote(str(text))
    text = text.strip().lower()
    text = re.sub(r"[^\w\s.-]", "", text)
    text = re.sub(r"\s+", "_", text)
    text = text.strip("._-")

    if not text:
        return "unknown"

    return text[:max_length]


def is_same_site_or_vermont(url: str) -> bool:
    """
    Keeps Vermont AG/internal Vermont links.
    """
    parsed = urlparse(url)

    if not parsed.netloc:
        return True

    return parsed.netloc.endswith("ago.vermont.gov") or parsed.netloc.endswith("vermont.gov")


def fetch_html(session: requests.Session, url: str, delay: float) -> str:
    """
    Downloads an HTML page.
    """
    time.sleep(delay)

    response = session.get(url, timeout=60)
    response.raise_for_status()

    return response.text


def extract_pdf_links(soup: BeautifulSoup, page_url: str) -> list[dict]:
    """
    Extracts PDF links from a page.
    """
    pdf_records = []
    seen_urls = set()

    for link in soup.select("a[href]"):
        href = link.get("href", "").strip()

        if not href:
            continue

        absolute_url = urljoin(page_url, href)

        if ".pdf" not in absolute_url.lower():
            continue

        if absolute_url in seen_urls:
            continue

        seen_urls.add(absolute_url)

        link_text = link.get_text(" ", strip=True)

        container = (
            link.find_parent("article")
            or link.find_parent("li")
            or link.find_parent("tr")
            or link.find_parent("div")
        )

        context_text = ""
        if container:
            context_text = container.get_text(" ", strip=True)
            context_text = re.sub(r"\s+", " ", context_text)

        pdf_records.append(
            {
                "pdf_url": absolute_url,
                "pdf_link_text": link_text,
                "context_text": context_text,
            }
        )

    return pdf_records


def looks_like_notice_detail_url(url: str) -> bool:
    """
    Determines whether a URL is likely to be an individual Vermont breach notice page.
    """
    parsed = urlparse(url)
    path = parsed.path.lower().rstrip("/")

    if not is_same_site_or_vermont(url):
        return False

    if not path:
        return False

    if path.startswith("/categories/security-breach-notices"):
        return False

    if path.endswith(".pdf"):
        return False

    if any(bad_piece in path for bad_piece in ["/taxonomy/", "/tags/", "/search", "/user"]):
        return False

    if "security-breach" in path:
        return True

    if "breach-notice" in path:
        return True

    if "data-breach" in path:
        return True

    return False


def extract_detail_links(soup: BeautifulSoup, page_url: str) -> list[dict]:
    """
    Extracts likely individual notice/detail page links from a Vermont listing page.
    """
    records = []
    seen_urls = set()

    for link in soup.select("a[href]"):
        href = link.get("href", "").strip()

        if not href:
            continue

        detail_url = urljoin(page_url, href)

        if not looks_like_notice_detail_url(detail_url):
            continue

        if detail_url in seen_urls:
            continue

        seen_urls.add(detail_url)

        title = link.get_text(" ", strip=True)
        title = re.sub(r"\s+", " ", title)

        container = (
            link.find_parent("article")
            or link.find_parent("li")
            or link.find_parent("div")
        )

        context_text = ""
        if container:
            context_text = container.get_text(" ", strip=True)
            context_text = re.sub(r"\s+", " ", context_text)

        records.append(
            {
                "detail_url": detail_url,
                "notice_title": title,
                "listing_context_text": context_text,
            }
        )

    return records


def infer_year(*values: str) -> str:
    """
    Tries to infer a year from text, URL, or filename.
    """
    combined = " ".join(str(value) for value in values if value)

    match = re.search(r"\b(20\d{2})\b", combined)

    if match:
        return match.group(1)

    return ""


def get_pdf_stem(pdf_url: str) -> str:
    """
    Pulls a usable stem from the PDF URL.
    """
    filename = Path(unquote(urlparse(pdf_url).path)).name
    stem = Path(filename).stem

    stem = safe_filename(stem, max_length=90)

    if stem in ["unknown", "download", "file"]:
        return "notice"

    return stem


def choose_pdf_filename(record: dict) -> str:
    """
    Creates a stable Vermont PDF filename.

    Uses:
    vt + year + PDF stem + short hash of the PDF URL

    The hash prevents duplicate names when different PDFs have similar names.
    """
    pdf_url = record["pdf_url"]

    year = infer_year(
        record.get("year_from_url", ""),
        record.get("notice_title", ""),
        record.get("context_text", ""),
        record.get("listing_context_text", ""),
        pdf_url,
    )

    pdf_stem = get_pdf_stem(pdf_url)

    url_hash = hashlib.sha1(pdf_url.encode("utf-8")).hexdigest()[:10]

    if year:
        return f"vt_{year}_{pdf_stem}_{url_hash}.pdf"

    return f"vt_{pdf_stem}_{url_hash}.pdf"


def download_pdf(session: requests.Session, pdf_url: str, output_path: Path, delay: float) -> str:
    """
    Downloads one PDF.

    Returns:
    downloaded
    already_exists
    """
    if output_path.exists() and output_path.stat().st_size > 0:
        return "already_exists"

    time.sleep(delay)

    output_path.parent.mkdir(parents=True, exist_ok=True)

    with session.get(pdf_url, stream=True, timeout=90) as response:
        response.raise_for_status()

        content_type = response.headers.get("Content-Type", "").lower()

        if "pdf" not in content_type and not pdf_url.lower().endswith(".pdf"):
            print(f"Warning: URL may not be a PDF: {pdf_url}")
            print(f"Content-Type: {content_type}")

        with open(output_path, "wb") as file:
            for chunk in response.iter_content(chunk_size=1024 * 64):
                if chunk:
                    file.write(chunk)

    return "downloaded"


def write_csv(path: Path, rows: list[dict], fieldnames: list[str]) -> None:
    """
    Writes rows to a CSV file.
    """
    path.parent.mkdir(parents=True, exist_ok=True)

    with open(path, "w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def scrape_vermont(
    output_dir: Path,
    start_page: int,
    pages: int,
    limit: int | None,
    delay: float,
    skip_download: bool,
) -> None:
    raw_html_dir = output_dir / "raw_html"
    list_html_dir = raw_html_dir / "list_pages"
    detail_html_dir = raw_html_dir / "detail_pages"
    pdf_dir = output_dir / "raw_pdfs"
    metadata_dir = output_dir / "metadata"
    log_dir = output_dir / "logs"

    list_html_dir.mkdir(parents=True, exist_ok=True)
    detail_html_dir.mkdir(parents=True, exist_ok=True)
    pdf_dir.mkdir(parents=True, exist_ok=True)
    metadata_dir.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)

    session = make_session()

    detail_records_by_url: dict[str, dict] = {}
    pdf_records_by_url: dict[str, dict] = {}
    error_rows = []

    print("Collecting Vermont list pages...")

    for page_number in range(start_page, start_page + pages):
        list_url = START_URL_TEMPLATE.format(page=page_number)
        print(f"List page {page_number}: {list_url}")

        try:
            html_text = fetch_html(session, list_url, delay=delay)

            list_html_path = list_html_dir / f"vermont_page_{page_number:02d}.html"
            list_html_path.write_text(html_text, encoding="utf-8")

            soup = BeautifulSoup(html_text, "html.parser")

            # Collect direct PDF links from list pages, if present.
            for pdf_record in extract_pdf_links(soup, list_url):
                pdf_url = pdf_record["pdf_url"]

                pdf_records_by_url.setdefault(
                    pdf_url,
                    {
                        "state": "VT",
                        "source": "list_page_pdf",
                        "page_number": page_number,
                        "detail_url": "",
                        "notice_title": "",
                        "listing_context_text": "",
                        "pdf_url": pdf_url,
                        "pdf_link_text": pdf_record.get("pdf_link_text", ""),
                        "context_text": pdf_record.get("context_text", ""),
                        "year_from_url": infer_year(pdf_url),
                    },
                )

            # Collect likely individual notice pages.
            for detail_record in extract_detail_links(soup, list_url):
                detail_url = detail_record["detail_url"]

                detail_records_by_url.setdefault(
                    detail_url,
                    {
                        "page_number": page_number,
                        **detail_record,
                    },
                )

        except Exception as error:
            print(f"  ERROR on list page {page_number}: {error}")

            error_rows.append(
                {
                    "state": "VT",
                    "source": "list_page",
                    "page_number": page_number,
                    "detail_url": "",
                    "pdf_url": "",
                    "error": str(error),
                }
            )

    detail_records = list(detail_records_by_url.values())

    print()
    print(f"Found {len(detail_records)} likely Vermont detail pages.")
    print(f"Found {len(pdf_records_by_url)} direct PDF links from list pages.")

    print()
    print("Collecting PDFs from detail pages...")

    for index, detail_record in enumerate(detail_records, start=1):
        detail_url = detail_record["detail_url"]
        page_number = detail_record["page_number"]

        print(f"[{index}/{len(detail_records)}] {detail_url}")

        try:
            detail_slug = safe_filename(urlparse(detail_url).path.strip("/").replace("/", "_"), max_length=100)
            detail_html_path = detail_html_dir / f"{detail_slug}.html"

            if detail_html_path.exists() and detail_html_path.stat().st_size > 0:
                detail_html = detail_html_path.read_text(encoding="utf-8")
            else:
                detail_html = fetch_html(session, detail_url, delay=delay)
                detail_html_path.write_text(detail_html, encoding="utf-8")

            soup = BeautifulSoup(detail_html, "html.parser")
            pdf_links = extract_pdf_links(soup, detail_url)

            if not pdf_links:
                error_rows.append(
                    {
                        "state": "VT",
                        "source": "detail_page",
                        "page_number": page_number,
                        "detail_url": detail_url,
                        "pdf_url": "",
                        "error": "No PDF links found on detail page.",
                    }
                )
                continue

            for pdf_record in pdf_links:
                pdf_url = pdf_record["pdf_url"]

                pdf_records_by_url.setdefault(
                    pdf_url,
                    {
                        "state": "VT",
                        "source": "detail_page",
                        "page_number": page_number,
                        "detail_url": detail_url,
                        "notice_title": detail_record.get("notice_title", ""),
                        "listing_context_text": detail_record.get("listing_context_text", ""),
                        "pdf_url": pdf_url,
                        "pdf_link_text": pdf_record.get("pdf_link_text", ""),
                        "context_text": pdf_record.get("context_text", ""),
                        "year_from_url": infer_year(
                            pdf_url,
                            detail_record.get("notice_title", ""),
                            pdf_record.get("context_text", ""),
                        ),
                    },
                )

        except Exception as error:
            print(f"  ERROR on detail page: {error}")

            error_rows.append(
                {
                    "state": "VT",
                    "source": "detail_page",
                    "page_number": page_number,
                    "detail_url": detail_url,
                    "pdf_url": "",
                    "error": str(error),
                }
            )

    records = list(pdf_records_by_url.values())
    records.sort(key=lambda row: (row.get("year_from_url", ""), row.get("pdf_url", "")))

    if limit is not None:
        records = records[:limit]

    print()
    print(f"Total unique Vermont PDF records found: {len(records)}")

    completed_rows = []

    for index, record in enumerate(records, start=1):
        pdf_url = record["pdf_url"]
        local_pdf_name = choose_pdf_filename(record)
        local_pdf_path = pdf_dir / local_pdf_name

        print(f"[{index}/{len(records)}] {local_pdf_name}")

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
            print(f"  ERROR downloading PDF: {error}")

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
        "page_number",
        "year_from_url",
        "notice_title",
        "detail_url",
        "pdf_url",
        "local_pdf_path",
        "download_status",
        "pdf_link_text",
        "listing_context_text",
        "context_text",
    ]

    error_fields = [
        "state",
        "source",
        "page_number",
        "detail_url",
        "pdf_url",
        "local_pdf_path",
        "notice_title",
        "error",
    ]

    write_csv(
        metadata_dir / "vt_completed_pdf_downloads.csv",
        completed_rows,
        completed_fields,
    )

    write_csv(
        log_dir / "vt_pdf_download_errors.csv",
        error_rows,
        error_fields,
    )

    url_list_path = metadata_dir / "vt_pdf_urls.txt"
    url_list_path.write_text(
        "\n".join(record["pdf_url"] for record in records),
        encoding="utf-8",
    )

    print()
    print("Done.")
    print(f"Output folder: {output_dir}")
    print(f"PDF folder: {pdf_dir}")
    print(f"Metadata CSV: {metadata_dir / 'vt_completed_pdf_downloads.csv'}")
    print(f"Error log: {log_dir / 'vt_pdf_download_errors.csv'}")
    print(f"URL list: {url_list_path}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Download Vermont AG security breach notice PDFs."
    )

    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help=r"Output folder. Default: D:\UNC\IRMII\data-breach-project\data\vermont",
    )

    parser.add_argument(
        "--start-page",
        type=int,
        default=0,
        help="First Vermont listing page to scrape. Default: 0",
    )

    parser.add_argument(
        "--pages",
        type=int,
        default=50,
        help="Number of Vermont listing pages to scrape. Default: 50",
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
        help="Collect PDF URLs and metadata only; do not download PDFs.",
    )

    args = parser.parse_args()

    scrape_vermont(
        output_dir=args.output_dir,
        start_page=args.start_page,
        pages=args.pages,
        limit=args.limit,
        delay=args.delay,
        skip_download=args.skip_download,
    )


if __name__ == "__main__":
    main()