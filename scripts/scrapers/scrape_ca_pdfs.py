import argparse
import csv
import re
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse, unquote

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


BASE_URL = "https://oag.ca.gov"
LIST_URL = "https://oag.ca.gov/privacy/databreach/list"

DEFAULT_OUTPUT_DIR = Path("data/california") #update this when directory changes


def make_session() -> requests.Session: #called in line 245
    """
    Creates a requests session with retries.
    This makes the scraper more stable if the website briefly fails.
    """
    session = requests.Session() #creates a new session



    session.headers.update(
        {
            "User-Agent": (
                "UNC-IRMII-data-breach-research/0.1 "
                "(educational research; contact: replace-with-your-email)"
            ) 
            #if not necessary, delete the session.headers.update
        }
    )

    retries = Retry(
        total = 3, #this means scraper will retry up to 3 times
        backoff_factor = 2, #how long to wait between retries
        status_forcelist = [429, 500, 502, 503, 504], #which status codes to retry scraper
        allowed_methods = ["GET"], #which HTTP methods to retry 
        
        #currently, only GET requests are being retried
    )

    adapter = HTTPAdapter(max_retries=retries)

    #adapter tells the session how to handle retries


    session.mount("https://", adapter) #attaches adapter to all URLs starting with https://
    session.mount("http://", adapter) #attaches adapter to all URLs starting with http://

    return session


def safe_filename(text: str, max_length: int = 120) -> str: 

    #text should be string
    #max length defaults to 120 characters
    """
    Converts organization names and PDF names into safe file names.
    """
    text = unquote(text) #decodes URL-encoded characters
    #Example: "Hello%20World" becomes "Hello World"

    text = text.strip().lower()
    #Converts the text to lowercase and removes extra spaces from beginning and end

    text = re.sub(r"[^\w\s.-]", "", text)
    #re.sub- Find text matching a pattern and replace it with something else.
    #re.sub structure- re.sub(pattern, replacement, text)



    text = re.sub(r"\s+", "_", text)
    text = text.strip("._-") #removes periods, underscores, and hyphens from the beginning and end of the filename

    if not text:
        return "unknown" 

    return text[:max_length] 
    #Take the string from the beginning up to max_length characters


def get_record_id(detail_url: str) -> str:
    """
    Example:
    https://oag.ca.gov/ecrime/databreach/reports/sb24-623545
    becomes:
    sb24-623545
    """
    path = urlparse(detail_url).path.rstrip("/")
    #urlparse- breaks down a URL into components (scheme, netloc, path, etc.)
        #scheme- protocol (e.g., https)
        #netloc- domain (e.g., oag.ca.gov)
        #path- the part of the URL after the domain (e.g., /ecrime/databreach/reports/sb24-623545)
    #.path- gets the path component of the URL Example: /ecrime/databreach/reports/sb24-623545
    #rstrip("/")- removes any trailing slashes from the path


    return path.split("/")[-1]
    #path.split("/")- splits the path into parts based on the "/" character
    #[-1]- give last item in list i.e. takes the last part of the split path, which is the record ID



def fetch_html(session: requests.Session, url: str, delay: float) -> str:
    """
    Downloads an HTML page.
    """
    time.sleep(delay)

    response = session.get(url, timeout=30) #sends a GET request to the specified URL, 
    #timeout means if no response is received within 30 seconds, it will raise a timeout error
    response.raise_for_status() #checks whether request failed and raises an error if it did

    return response.text #returns HTML content of the page as a string


def download_file(session: requests.Session, url: str, output_path: Path, delay: float) -> bool:
    """
    Downloads a PDF file and saves it to disk.
    Returns True if downloaded, False if skipped because the file already exists.
    """
    if output_path.exists() and output_path.stat().st_size > 0: 
        #output_path.exists()- checks if a file already exists at the specified path
        #output_path.stat().st_size- gets the size of the existing file in bytes
        #if the file exists and has a size greater than 0 bytes, it is assumed to be already downloaded and valid, so the function returns False to indicate that the download was skipped.
        
        #note: if a file was partially downloaded, the scraper may think it already exists 
        return False

    time.sleep(delay)

    with session.get(url, timeout=60, stream=True) as response:
        #stream=True- allows downloading the file in chunks, which is more efficient for large files
        response.raise_for_status() #raises exception if the download failed, prevents scraper from saving an error page instead of the PDF

        

        content_type = response.headers.get("Content-Type", "").lower()

        if "pdf" not in content_type and not url.lower().endswith(".pdf"): #checks if file might not be a PDF based on content type and URL
            print(f"Warning: URL may not be a PDF: {url}")
            print(f"Content-Type: {content_type}")

        output_path.parent.mkdir(parents=True, exist_ok=True)
        #parents = True - allows creating any necessary parent directories along the path
        #exist_ok = True - allows creating the directory if it doesn't exist/do not crash if the folder already exists

        with open(output_path, "wb") as file:
            #wb - write-binary mode, which is necessary for writing PDF files
            #PDF files are binary files, not normal text files, so they must be opened in binary mode to ensure they are saved correctly without corruption.
            for chunk in response.iter_content(chunk_size=1024 * 64):
                #response.iter_content() - iterates over the response content in chunks
                #loops through the content of the response in chunks of 64KB (1024 bytes * 64)

                if chunk: #if chunk is not empty, write it to the file
                    file.write(chunk)

    return True #returns True to indicate that the file was downloaded successfully


def extract_breach_records_from_list(html: str) -> list[dict]:
    """
    Finds all organization links on the California list page.

    Expected page pattern:
    /ecrime/databreach/reports/sb24-...
    """
    soup = BeautifulSoup(html, "html.parser")

    records = []
    seen_urls = set()

    links = soup.select("a[href*='/ecrime/databreach/reports/']")

    for link in links:
        href = link.get("href", "").strip()
        if not href:
            continue

        detail_url = urljoin(BASE_URL, href)
        path = urlparse(detail_url).path

        if not re.search(r"/ecrime/databreach/reports/sb\d+-\d+", path):
            continue

        if detail_url in seen_urls:
            continue

        seen_urls.add(detail_url)

        organization_name = link.get_text(" ", strip=True)
        breach_dates = ""
        reported_date = ""

        row = link.find_parent("tr")

        if row:
            cells = [cell.get_text(" ", strip=True) for cell in row.find_all(["td", "th"])]

            if len(cells) >= 1:
                organization_name = cells[0]
            if len(cells) >= 2:
                breach_dates = cells[1]
            if len(cells) >= 3:
                reported_date = cells[2]

        record = {
            "state": "CA",
            "record_id": get_record_id(detail_url),
            "organization_name": organization_name,
            "breach_dates_from_list": breach_dates,
            "reported_date_from_list": reported_date,
            "detail_url": detail_url,
        }

        records.append(record)

    return records


def find_sample_notice_pdf(detail_html: str) -> str | None:
    """
    Finds the sample notice PDF on an individual California breach page.

    The detail page may contain other PDF links in the sidebar, such as older reports.
    So this function prefers PDFs stored under /system/files/.
    """
    soup = BeautifulSoup(detail_html, "html.parser")

    pdf_candidates = []

    for link in soup.select("a[href]"):
        href = link.get("href", "").strip()
        text = link.get_text(" ", strip=True)

        if ".pdf" not in href.lower():
            continue

        pdf_url = urljoin(BASE_URL, href)

        pdf_candidates.append(
            {
                "url": pdf_url,
                "text": text,
                "href": href,
            }
        )

    if not pdf_candidates:
        return None

    # Most California sample notices appear under /system/files/.
    system_file_pdfs = [
        candidate
        for candidate in pdf_candidates
        if "/system/files/" in urlparse(candidate["url"]).path
    ]

    if system_file_pdfs:
        return system_file_pdfs[0]["url"]

    # Fallback: use the first PDF on the page.
    return pdf_candidates[0]["url"]


def write_csv(path: Path, rows: list[dict], fieldnames: list[str]) -> None:
    """
    Writes a list of dictionaries to a CSV file.
    """
    path.parent.mkdir(parents=True, exist_ok=True)

    with open(path, "w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def scrape_california(limit: int | None, delay: float, output_dir: Path) -> None:
    session = make_session()

    html_dir = output_dir / "raw_html"
    pdf_dir = output_dir / "raw_pdfs"
    metadata_dir = output_dir / "metadata"
    log_dir = output_dir / "logs"

    html_dir.mkdir(parents=True, exist_ok=True)
    pdf_dir.mkdir(parents=True, exist_ok=True)
    metadata_dir.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)

    print("Downloading California breach list page...")
    list_html = fetch_html(session, LIST_URL, delay=delay)

    list_html_path = html_dir / "california_breach_list.html"
    list_html_path.write_text(list_html, encoding="utf-8")

    records = extract_breach_records_from_list(list_html)

    if limit is not None:
        records = records[:limit]

    print(f"Found {len(records)} breach records to process.")

    completed_rows = []
    error_rows = []

    for index, record in enumerate(records, start=1):
        record_id = record["record_id"]
        organization_name = record["organization_name"]
        detail_url = record["detail_url"]

        print(f"[{index}/{len(records)}] {record_id} | {organization_name}")

        detail_html_path = html_dir / "detail_pages" / f"{record_id}.html"

        try:
            if detail_html_path.exists():
                detail_html = detail_html_path.read_text(encoding="utf-8")
            else:
                detail_html = fetch_html(session, detail_url, delay=delay)
                detail_html_path.parent.mkdir(parents=True, exist_ok=True)
                detail_html_path.write_text(detail_html, encoding="utf-8")

            pdf_url = find_sample_notice_pdf(detail_html)

            if not pdf_url:
                raise ValueError("No sample notice PDF found on detail page.")

            pdf_name_from_url = Path(unquote(urlparse(pdf_url).path)).name
            pdf_name_safe = safe_filename(pdf_name_from_url)

            if not pdf_name_safe.endswith(".pdf"):
                pdf_name_safe += ".pdf"

            org_safe = safe_filename(organization_name, max_length=70)
            local_pdf_name = f"{record_id}_{org_safe}_{pdf_name_safe}"
            local_pdf_path = pdf_dir / local_pdf_name

            was_downloaded = download_file(
                session=session,
                url=pdf_url,
                output_path=local_pdf_path,
                delay=delay,
            )

            completed_row = {
                **record,
                "pdf_url": pdf_url,
                "local_pdf_path": str(local_pdf_path),
                "detail_html_path": str(detail_html_path),
                "download_status": "downloaded" if was_downloaded else "already_exists",
            }

            completed_rows.append(completed_row)

        except Exception as error:
            print(f"  ERROR: {error}")

            error_rows.append(
                {
                    **record,
                    "error": str(error),
                }
            )

    completed_fields = [
        "state",
        "record_id",
        "organization_name",
        "breach_dates_from_list",
        "reported_date_from_list",
        "detail_url",
        "pdf_url",
        "local_pdf_path",
        "detail_html_path",
        "download_status",
    ]

    error_fields = [
        "state",
        "record_id",
        "organization_name",
        "breach_dates_from_list",
        "reported_date_from_list",
        "detail_url",
        "error",
    ]

    write_csv(
        metadata_dir / "ca_completed_pdf_downloads.csv",
        completed_rows,
        completed_fields,
    )

    write_csv(
        log_dir / "ca_pdf_download_errors.csv",
        error_rows,
        error_fields,
    )

    print()
    print("Done.")
    print(f"Completed records: {len(completed_rows)}")
    print(f"Errors: {len(error_rows)}")
    print(f"PDF folder: {pdf_dir}")
    print(f"Metadata CSV: {metadata_dir / 'ca_completed_pdf_downloads.csv'}")
    print(f"Error log: {log_dir / 'ca_pdf_download_errors.csv'}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Download sample notice PDFs from the California AG data breach list."
    )

    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Only process the first N records. Use this for testing.",
    )

    parser.add_argument(
        "--delay",
        type=float,
        default=1.0,
        help="Seconds to wait between requests. Default: 1.0",
    )

    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help="Folder where PDFs, HTML, metadata, and logs will be saved.",
    )

    args = parser.parse_args()

    scrape_california(
        limit=args.limit,
        delay=args.delay,
        output_dir=args.output_dir,
    )


if __name__ == "__main__":
    main()