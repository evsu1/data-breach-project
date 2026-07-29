import argparse
import requests
from bs4 import BeautifulSoup
from urllib.parse import urlparse, urljoin
from urllib.robotparser import RobotFileParser


def normalize_site_url(input_url: str) -> str:
    """
    Converts a user-provided URL into the root site URL.

    Example:
    https://oag.ca.gov/privacy/databreach/list
    becomes:
    https://oag.ca.gov/
    """
    parsed = urlparse(input_url)

    if not parsed.scheme:
        input_url = "https://" + input_url
        parsed = urlparse(input_url)

    root_url = f"{parsed.scheme}://{parsed.netloc}/"
    return root_url


def get_path_from_url(input_url: str) -> str:
    """
    Extracts the path from the URL.

    Example:
    https://oag.ca.gov/privacy/databreach/list
    becomes:
    /privacy/databreach/list
    """
    parsed = urlparse(input_url)

    if not parsed.scheme:
        parsed = urlparse("https://" + input_url)

    return parsed.path or "/"


def fetch_page_title(url: str) -> str | None:
    """
    Uses BeautifulSoup to fetch and parse the page title.
    This is not required for robots.txt, but it confirms that the target page exists
    and demonstrates BeautifulSoup usage.
    """
    try:
        response = requests.get(
            url,
            timeout=15,
            headers={"User-Agent": "ResearchBot/1.0"}
        )

        if response.status_code >= 400:
            return None

        soup = BeautifulSoup(response.text, "html.parser")

        if soup.title and soup.title.string:
            return soup.title.string.strip()

        return None

    except requests.RequestException:
        return None


def fetch_robots_txt(site_url: str) -> tuple[int | None, str | None, str]:
    """
    Fetches the robots.txt file from the root of the site.

    Example:
    site_url = https://oag.ca.gov/
    robots_url = https://oag.ca.gov/robots.txt
    """
    robots_url = urljoin(site_url, "/robots.txt")

    try:
        response = requests.get(
            robots_url,
            timeout=15,
            headers={"User-Agent": "ResearchBot/1.0"}
        )

        return response.status_code, response.text, robots_url

    except requests.RequestException:
        return None, None, robots_url


def analyze_robots_txt(robots_text: str, robots_url: str, path: str, user_agent: str) -> dict:
    """
    Uses Python's RobotFileParser to determine whether a path can be fetched.
    """
    parser = RobotFileParser()
    parser.set_url(robots_url)
    parser.parse(robots_text.splitlines())

    can_fetch = parser.can_fetch(user_agent, path)

    crawl_delay = parser.crawl_delay(user_agent)
    request_rate = parser.request_rate(user_agent)

    return {
        "can_fetch": can_fetch,
        "crawl_delay": crawl_delay,
        "request_rate": request_rate,
    }


def print_robots_preview(robots_text: str, max_lines: int = 40) -> None:
    """
    Prints the first part of the robots.txt file.
    """
    lines = robots_text.splitlines()

    print("\n--- robots.txt preview ---")

    for line in lines[:max_lines]:
        print(line)

    if len(lines) > max_lines:
        print(f"... output truncated, {len(lines) - max_lines} more lines not shown")


def main():
    parser = argparse.ArgumentParser(
        description="Check a website's robots.txt file and test whether a path is allowed."
    )

    parser.add_argument(
        "url",
        help="The website or webpage URL to check, such as https://oag.ca.gov/privacy/databreach/list"
    )

    parser.add_argument(
        "--user-agent",
        default="*",
        help="User-agent to check against robots.txt rules. Default is '*'."
    )

    parser.add_argument(
        "--path",
        default=None,
        help="Specific path to check. If omitted, the path from the URL is used."
    )

    args = parser.parse_args()

    input_url = args.url
    site_url = normalize_site_url(input_url)
    path_to_check = args.path if args.path else get_path_from_url(input_url)

    if not path_to_check.startswith("/"):
        path_to_check = "/" + path_to_check

    print(f"Input URL:        {input_url}")
    print(f"Root site URL:   {site_url}")
    print(f"Path to check:   {path_to_check}")
    print(f"User-agent:      {args.user_agent}")

    page_title = fetch_page_title(input_url)

    if page_title:
        print(f"Page title:      {page_title}")
    else:
        print("Page title:      Could not retrieve page title")

    status_code, robots_text, robots_url = fetch_robots_txt(site_url)

    print(f"\nrobots.txt URL:  {robots_url}")

    if status_code is None:
        print("Result:          Could not connect to robots.txt")
        return

    print(f"HTTP status:     {status_code}")

    if status_code == 404:
        print("Result:          No robots.txt file found.")
        print("Interpretation:  The site has not published crawler instructions at the standard location.")
        return

    if status_code >= 400:
        print("Result:          robots.txt returned an error.")
        return

    if not robots_text or not robots_text.strip():
        print("Result:          robots.txt exists but is empty.")
        return

    print_robots_preview(robots_text)

    analysis = analyze_robots_txt(
        robots_text=robots_text,
        robots_url=robots_url,
        path=path_to_check,
        user_agent=args.user_agent
    )

    print("\n--- access check ---")

    if analysis["can_fetch"]:
        print(f"Allowed:         Yes, user-agent '{args.user_agent}' may fetch '{path_to_check}'")
    else:
        print(f"Allowed:         No, user-agent '{args.user_agent}' may not fetch '{path_to_check}'")

    if analysis["crawl_delay"] is not None:
        print(f"Crawl delay:     {analysis['crawl_delay']} seconds")

    if analysis["request_rate"] is not None:
        print(f"Request rate:    {analysis['request_rate']}")

    print("\nDone.")


if __name__ == "__main__":
    main()