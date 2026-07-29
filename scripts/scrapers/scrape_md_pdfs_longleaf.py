from __future__ import annotations


import argparse
import csv
import html
import re
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse, unquote

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


try:
    from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError
except ImportError:
    raise SystemExit(
        "Playwright is not installed.\n\n"
        "Run:\n"
        "  python -m pip install playwright requests\n"
        "  python -m playwright install chromium\n"
    )


BASE_URL = "https://oag.maryland.gov"
START_URL = "https://oag.maryland.gov/resources-info/Pages/security-breach-notices.aspx"

DEFAULT_OUTPUT_DIR = Path(r"D:\UNC\IRMII\data-breach-project\data\maryland")

PDF_URL_RE = re.compile(
    r"""(?ix)
    (
        https?://[^\s"'<>]+?\.pdf
        |
        /resources-info/SBN(?:%20|\s)Documents/[^\s"'<>]+?\.pdf
    )
    """
)


def make_session() -> requests.Session:
    """
    Creates a reusable requests session for downloading PDFs.
    """
    session = requests.Session()

    session.headers.update(
        {
            "User-Agent": "Mozilla/5.0"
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
    Converts messy text into a Windows-safe filename.
    """
    text = unquote(text)
    text = text.strip().lower()
    text = re.sub(r"[^\w\s.-]", "", text)
    text = re.sub(r"\s+", "_", text)
    text = text.strip("._-")

    if not text:
        return "unknown"

    return text[:max_length]


def normalize_url(value: str) -> str:
    """
    Cleans and absolutizes a possible PDF URL.
    """
    value = html.unescape(value)
    value = value.replace("\\/", "/")
    value = value.strip().strip('"').strip("'")
    value = value.replace(" ", "%20")
    return urljoin(BASE_URL, value)


def is_maryland_sbn_pdf(url: str) -> bool:
    """
    Keeps only Maryland OAG Security Breach Notice PDFs.
    """
    parsed = urlparse(url)
    path = unquote(parsed.path).lower()

    return (
        parsed.netloc.endswith("oag.maryland.gov")
        and "/resources-info/sbn documents/" in path
        and path.endswith(".pdf")
    )


def extract_pdf_urls_from_text(text: str) -> set[str]:
    """
    Extracts Maryland SBN PDF URLs from HTML, JavaScript, or JSON text.
    """
    urls = set()

    for match in PDF_URL_RE.findall(text):
        url = normalize_url(match)

        if is_maryland_sbn_pdf(url):
            urls.add(url)

    return urls


def get_case_number_from_url(pdf_url: str) -> str:
    """
    Example:
    https://oag.maryland.gov/resources-info/SBN%20Documents/2024/ITU-374102.pdf

    becomes:
    ITU-374102
    """
    filename = Path(unquote(urlparse(pdf_url).path)).stem
    return filename.strip()


def get_year_from_url(pdf_url: str) -> str:
    """
    Pulls the year from the PDF path when available.
    """
    path = unquote(urlparse(pdf_url).path)
    match = re.search(r"/SBN Documents/(\d{4})/", path)

    if match:
        return match.group(1)

    return ""


def collect_pdf_records_from_page(page) -> list[dict]:
    """
    Extracts PDF links and nearby row/context text from the rendered page.
    This works after JavaScript has loaded the Maryland table.
    """
    items = page.evaluate(
        """
        () => {
            const anchors = Array.from(document.querySelectorAll("a[href]"));

            return anchors.map((a) => {
                const href = a.href || "";
                const text = (a.innerText || a.textContent || "").trim();

                let container =
                    a.closest("tr") ||
                    a.closest("[role='row']") ||
                    a.closest("li") ||
                    a.closest("article") ||
                    a.closest("div");

                let cells = [];

                if (container) {
                    cells = Array.from(
                        container.querySelectorAll("td, th, [role='cell'], [role='gridcell']")
                    ).map((cell) =>
                        (cell.innerText || cell.textContent || "")
                            .replace(/\\s+/g, " ")
                            .trim()
                    ).filter(Boolean);
                }

                const contextText = container
                    ? (container.innerText || container.textContent || "")
                        .replace(/\\s+/g, " ")
                        .trim()
                    : "";

                return {
                    href: href,
                    link_text: text,
                    context_text: contextText,
                    cells: cells
                };
            });
        }
        """
    )

    records = []

    for item in items:
        href = item.get("href", "")

        if ".pdf" not in href.lower() and "SBN" not in href:
            continue

        pdf_url = normalize_url(href)

        if not is_maryland_sbn_pdf(pdf_url):
            continue

        cells = item.get("cells", [])

        record = {
            "state": "MD",
            "case_number_from_url": get_case_number_from_url(pdf_url),
            "year_from_url": get_year_from_url(pdf_url),
            "pdf_url": pdf_url,
            "link_text": item.get("link_text", ""),
            "row_context_text": item.get("context_text", ""),
            "cell_1": cells[0] if len(cells) > 0 else "",
            "cell_2": cells[1] if len(cells) > 1 else "",
            "cell_3": cells[2] if len(cells) > 2 else "",
            "cell_4": cells[3] if len(cells) > 3 else "",
            "cell_5": cells[4] if len(cells) > 4 else "",
            "cell_6": cells[5] if len(cells) > 5 else "",
            "source": "rendered_dom",
        }

        records.append(record)

    return records


def click_next_page(page) -> bool:
    """
    Tries to click a table pagination Next button.
    Returns True if it clicked something, False if no enabled Next button was found.
    """
    return page.evaluate(
        """
        () => {
            function isVisible(el) {
                const style = window.getComputedStyle(el);
                const rect = el.getBoundingClientRect();

                return (
                    style.display !== "none" &&
                    style.visibility !== "hidden" &&
                    rect.width > 0 &&
                    rect.height > 0
                );
            }

            function isDisabled(el) {
                const className = String(el.className || "").toLowerCase();

                return (
                    el.disabled ||
                    el.getAttribute("aria-disabled") === "true" ||
                    className.includes("disabled")
                );
            }

            const elements = Array.from(document.querySelectorAll("a, button"));

            const candidates = elements.filter((el) => {
                const text = (el.innerText || el.textContent || "").trim().toLowerCase();
                const aria = (el.getAttribute("aria-label") || "").trim().toLowerCase();
                const title = (el.getAttribute("title") || "").trim().toLowerCase();
                const className = String(el.className || "").toLowerCase();

                return (
                    text === "next" ||
                    text === ">" ||
                    text === "›" ||
                    text === "»" ||
                    aria.includes("next") ||
                    title.includes("next") ||
                    className.includes("next")
                );
            });

            const nextButton = candidates.find((el) => isVisible(el) && !isDisabled(el));

            if (!nextButton) {
                return false;
            }

            nextButton.click();
            return true;
        }
        """
    )


def download_pdf(session: requests.Session, pdf_url: str, output_path: Path, delay: float) -> str:
    """
    Downloads one PDF.
    Returns download status.
    """
    if output_path.exists() and output_path.stat().st_size > 0:
        return "already_exists"

    time.sleep(delay)

    output_path.parent.mkdir(parents=True, exist_ok=True)

    with session.get(pdf_url, stream=True, timeout=60) as response:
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


def choose_pdf_filename(record: dict) -> str:
    """
    Creates a stable Maryland PDF filename.

    Uses state + year + case number.
    Does not include business name because the Maryland scraper
    may not reliably capture it from the JavaScript table.
    """
    case_number = safe_filename(
        record.get("case_number_from_url", "unknown_case"),
        max_length=50,
    )

    year = safe_filename(
        record.get("year_from_url", ""),
        max_length=10,
    )

    if year:
        return f"md_{year}_{case_number}.pdf"

    return f"md_{case_number}.pdf"


def write_csv(path: Path, rows: list[dict], fieldnames: list[str]) -> None:
    """
    Writes dictionaries to a CSV file.
    """
    path.parent.mkdir(parents=True, exist_ok=True)

    with open(path, "w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def scrape_maryland(
    output_dir: Path,
    limit: int | None,
    delay: float,
    max_pages: int,
    headful: bool,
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

    records_by_url: dict[str, dict] = {}
    network_pdf_urls: set[str] = set()

    print("Opening Maryland breach notice page with Playwright...")

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=not headful)
        context = browser.new_context()
        page = context.new_page()

        def handle_response(response):
            """
            Looks through text-like network responses for PDF URLs.
            This helps if the table data is loaded from JSON or JavaScript.
            """
            content_type = response.headers.get("content-type", "").lower()

            if not any(kind in content_type for kind in ["text", "json", "javascript"]):
                return

            try:
                body = response.text()
            except Exception:
                return

            found = extract_pdf_urls_from_text(body)
            network_pdf_urls.update(found)

        page.on("response", handle_response)

        page.goto(START_URL, wait_until="networkidle", timeout=90_000)

        try:
            page.wait_for_selector("a[href*='.pdf'], a[href*='SBN']", timeout=30_000)
        except PlaywrightTimeoutError:
            print("No PDF links appeared within 30 seconds. Saving rendered HTML anyway.")

        page.wait_for_timeout(2_000)

        rendered_html = page.content()
        rendered_html_path = raw_html_dir / "maryland_rendered_page.html"
        rendered_html_path.write_text(rendered_html, encoding="utf-8")

        for pdf_url in extract_pdf_urls_from_text(rendered_html):
            network_pdf_urls.add(pdf_url)

        print("Extracting PDF links from rendered page...")

        stagnant_pages = 0

        for page_number in range(1, max_pages + 1):
            current_records = collect_pdf_records_from_page(page)
            before_count = len(records_by_url)

            for record in current_records:
                records_by_url.setdefault(record["pdf_url"], record)

            after_count = len(records_by_url)

            print(
                f"Page scan {page_number}: "
                f"found {after_count} unique PDF URLs so far."
            )

            clicked = click_next_page(page)

            if not clicked:
                break

            try:
                page.wait_for_load_state("networkidle", timeout=15_000)
            except PlaywrightTimeoutError:
                pass

            page.wait_for_timeout(1_000)

            if after_count == before_count:
                stagnant_pages += 1
            else:
                stagnant_pages = 0

            if stagnant_pages >= 5:
                print("Stopping pagination after several pages with no new PDF URLs.")
                break

        final_html = page.content()
        final_html_path = raw_html_dir / "maryland_final_rendered_page.html"
        final_html_path.write_text(final_html, encoding="utf-8")

        browser.close()

    for pdf_url in sorted(network_pdf_urls):
        records_by_url.setdefault(
            pdf_url,
            {
                "state": "MD",
                "case_number_from_url": get_case_number_from_url(pdf_url),
                "year_from_url": get_year_from_url(pdf_url),
                "pdf_url": pdf_url,
                "link_text": "",
                "row_context_text": "",
                "cell_1": "",
                "cell_2": "",
                "cell_3": "",
                "cell_4": "",
                "cell_5": "",
                "cell_6": "",
                "source": "network_or_html_regex",
            },
        )

    records = list(records_by_url.values())
    records.sort(key=lambda row: (row.get("year_from_url", ""), row.get("case_number_from_url", "")))

    if limit is not None:
        records = records[:limit]

    all_urls_path = metadata_dir / "md_pdf_urls.txt"
    all_urls_path.write_text(
        "\n".join(record["pdf_url"] for record in records),
        encoding="utf-8",
    )

    print(f"Total Maryland PDF records found: {len(records)}")

    completed_rows = []
    error_rows = []

    for index, record in enumerate(records, start=1):
        pdf_url = record["pdf_url"]
        local_pdf_name = choose_pdf_filename(record)
        local_pdf_path = pdf_dir / local_pdf_name

        print(f"[{index}/{len(records)}] {record['case_number_from_url']}")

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
        "case_number_from_url",
        "year_from_url",
        "pdf_url",
        "local_pdf_path",
        "download_status",
        "link_text",
        "cell_1",
        "cell_2",
        "cell_3",
        "cell_4",
        "cell_5",
        "cell_6",
        "row_context_text",
        "source",
    ]

    error_fields = [
        "state",
        "case_number_from_url",
        "year_from_url",
        "pdf_url",
        "local_pdf_path",
        "link_text",
        "cell_1",
        "cell_2",
        "cell_3",
        "cell_4",
        "cell_5",
        "cell_6",
        "row_context_text",
        "source",
        "error",
    ]

    write_csv(
        metadata_dir / "md_completed_pdf_downloads.csv",
        completed_rows,
        completed_fields,
    )

    write_csv(
        log_dir / "md_pdf_download_errors.csv",
        error_rows,
        error_fields,
    )

    print()
    print("Done.")
    print(f"Output folder: {output_dir}")
    print(f"PDF folder: {pdf_dir}")
    print(f"Metadata CSV: {metadata_dir / 'md_completed_pdf_downloads.csv'}")
    print(f"Error log: {log_dir / 'md_pdf_download_errors.csv'}")
    print(f"URL list: {all_urls_path}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Download Maryland OAG security breach notice PDFs."
    )

    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help="Output folder. Default: D:\\UNC\\IRMII\\data-breach-project\\data\\maryland",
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
        help="Seconds to wait before each PDF download. Default: 0.5",
    )

    parser.add_argument(
        "--max-pages",
        type=int,
        default=200,
        help="Maximum pagination pages to scan. Default: 200",
    )

    parser.add_argument(
        "--headful",
        action="store_true",
        help="Show the browser window instead of running hidden.",
    )

    parser.add_argument(
        "--skip-download",
        action="store_true",
        help="Only collect PDF URLs and metadata; do not download PDFs.",
    )

    args = parser.parse_args()

    scrape_maryland(
        output_dir=args.output_dir,
        limit=args.limit,
        delay=args.delay,
        max_pages=args.max_pages,
        headful=args.headful,
        skip_download=args.skip_download,
    )


if __name__ == "__main__":
    main()