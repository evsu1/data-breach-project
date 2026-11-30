"""Parsers for the public breach notice listings in the first scraping batch."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import hashlib
import json
import re
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup

import scrape_ia_pdfs as ia
import scrape_vt_pdfs as vt
import scrape_wa_pdfs as wa

from .config import SOURCES

IOWA_SITEMAP = f"{ia.BASE_URL}/sitemap"
IOWA_YEAR = re.compile(
    rf"^{re.escape(ia.LANDING_PATH)}/(20\d\d)(?:-security-breach-notifications?)?/?$"
)


def clean(value):
    return " ".join((value or "").split())


def label(value):
    return re.sub(r"[^a-z0-9]+", " ", clean(value).lower()).strip()


def canonical(href, base):
    if not href or not href.strip() or href.strip().startswith("#"):
        return ""
    parts = urlsplit(urljoin(base, href.strip().replace(" ", "%20")))
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
        return ""
    # Keep functional query parameters and their original encoding.
    query = "&".join(
        pair for pair in parts.query.split("&") if not pair.lower().startswith("utm_")
    )
    path = re.sub(r"%[0-9a-fA-F]{2}", lambda match: match[0].upper(), parts.path)
    return urlunsplit((parts.scheme, parts.netloc.lower(), path or "/", query, ""))


def is_pdf(url):
    return unquote(urlsplit(url).path).lower().endswith(".pdf")


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]


def document(url, title="", role="notice"):
    return {"url": url, "link_text": title, "role": role}


def links(node, url, *, all_links=False):
    attachments = {}
    for element in node.select("a[href], iframe[src], embed[src], object[data]"):
        target = canonical(element.get("href") or element.get("src") or element.get("data"), url)
        if target and (all_links or is_pdf(target)):
            title = clean(element.get_text(" ", strip=True))
            role = ia.get_notice_type(title)
            if role == "notice" and "update" in title.lower():
                role = "updated"
            attachments.setdefault(target, document(target, title, role))
    return list(attachments.values())


@dataclass
class Page:
    records: list[dict] = field(default_factory=list)
    next_urls: list[str] = field(default_factory=list)


def record(url, text, attachments=(), detail_url="", **fields):
    return {
        **fields, "listing_url": url, "raw_record_text": clean(text),
        "detail_url": detail_url, "attachments": list(attachments),
    }


def identify_records(state, records):
    counts = Counter()
    for row in records:
        identity = json.dumps(
            [row.get("detail_url"), row.get("archive_year"), row.get("raw_record_text"),
             sorted(item["url"] for item in row["attachments"])],
            ensure_ascii=True,
        )
        counts[identity] += 1
        row["record_id"] = f"{state.lower()}_{digest(identity + str(counts[identity]))}"


def same_site_pages(soup, url):
    current = urlsplit(url)
    pages = {}
    for anchor in soup.select("a[href]"):
        target = canonical(anchor["href"], url)
        parts = urlsplit(target)
        if (
            parts.hostname == current.hostname
            and parts.path.rstrip("/") == current.path.rstrip("/")
            and (re.search(r"(?:^|&)page=\d+(?:&|$)", parts.query) or "next" in anchor.get("rel", []))
            and target != url
        ):
            # Drupal's explicit page=0 points back to the unnumbered seed page.
            if parts.query == "page=0":
                target = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
            if target != url:
                pages[target] = None
    return list(pages)


def table_rows(soup, aliases, required):
    """Yield cells by named header, including row headers and merged cells."""
    for table in soup.find_all("table"):
        if table.find_parent("table"):
            continue
        columns = {}
        spanning = {}
        for tr in table.find_all("tr"):
            if tr.find_parent("table") is not table:
                continue
            cells = tr.find_all(["td", "th"], recursive=False)
            headers = [label(cell.get_text(" ", strip=True)) for cell in cells]
            candidate = {
                name: i
                for name, variants in aliases.items()
                for i, header in enumerate(headers)
                if header in variants
            }
            if set(required) <= candidate.keys():
                columns = candidate
                spanning.clear()
                continue
            if not columns or not cells:
                continue
            grid = {i: cell for i, (cell, _) in spanning.items()}
            spanning = {i: (cell, count - 1) for i, (cell, count) in spanning.items() if count > 1}
            i = 0
            for cell in cells:
                while i in grid:
                    i += 1
                try:
                    colspan, rowspan = int(cell.get("colspan", 1)), int(cell.get("rowspan", 1))
                except ValueError:
                    colspan, rowspan = 1, 1
                for j in range(i, i + max(1, colspan)):
                    grid[j] = cell
                    if rowspan > 1:
                        spanning[j] = (cell, rowspan - 1)
                i += max(1, colspan)
            if len(grid) <= max(columns.values()):
                continue
            yield tr, {name: grid.get(i) for name, i in columns.items()}


ORG = "organization_name"
REPORTED = "reported_date"
RESIDENTS = "state_residents"
TABLES = {
    "idaho": {
        ORG: ("notifying agency or entity", "notifying agency entity"),
        REPORTED: ("notification date",),
    },
    "montana": {
        ORG: ("business name",),
        "documents": ("notification documents",),
        "breach_start_date": ("start of breach",),
        "breach_end_date": ("end of breach",),
        REPORTED: ("date reported",),
        RESIDENTS: ("montanans affected",),
    },
    "south_carolina": {
        ORG: ("organization name",),
        REPORTED: ("date reported",),
        RESIDENTS: ("affected sc residents",),
    },
    "vermont": {
        ORG: ("organization name", "business name", "entity name", "name of entity",
              "name of data collector", "data collector", "organization", "entity", "name"),
        REPORTED: ("date reported", "date received", "date notified", "date",
                   "notification date", "date of notice", "date notice received"),
        RESIDENTS: ("vermonters affected", "vermont residents affected",
                    "number of vermonters affected", "number of vermont residents affected",
                    "number affected", "vt residents affected", "number of vt residents affected",
                    "of vermonters affected", "resident count", "vermonters impacted",
                    "number of vermonters", "number of consumers affected"),
        "industry": ("industry", "sector", "type of entity", "entity type", "type",
                     "type of business", "business type", "category"),
        "information_compromised": ("information compromised", "information affected",
                                    "data compromised", "types of information",
                                    "type of information", "information impacted", "data types",
                                    "type of data", "types of data"),
    },
}


def cell_text(node):
    return clean(node.get_text(" ", strip=True)) if node else ""


def parse_table(state, soup, url):
    rows = []
    for tr, cells in table_rows(soup, TABLES[state], (ORG, REPORTED)):
        doc_cell = cells.get("documents") or cells.get(ORG)
        if not any(cell_text(cell) for cell in cells.values()):
            continue
        attachments = links(doc_cell, url, all_links=state != "vermont") if doc_cell else []
        detail_url = ""
        if state == "vermont" and doc_cell:
            detail_links = links(doc_cell, url, all_links=True)
            detail_url = next(
                (link["url"] for link in detail_links if vt.looks_like_notice_detail_url(link["url"])), ""
            )
        fields = {name: cell_text(cell) for name, cell in cells.items() if name != "documents"}
        if state == "south_carolina" and doc_cell:
            organization_link = doc_cell.find("a", href=True)
            if organization_link:
                fields[ORG] = cell_text(organization_link)
        if not fields.get(ORG) and not fields.get(REPORTED) and not attachments:
            continue
        rows.append(record(url, cell_text(tr), attachments, detail_url, **fields))
    return Page(rows, same_site_pages(soup, url))


def parse_washington(soup, url):
    rows = wa.extract_listing_rows(soup, url, 0) or wa.extract_listing_rows_fallback(soup, url, 0)
    return Page([
        record(
            url, row["row_text"], detail_url=canonical(row["detail_url"], url),
            organization_name=row["organization_name"], reported_date=row["date_reported"],
            breach_start_date=row["date_of_breach"], state_residents=row["washingtonians_affected"],
            information_compromised=row["information_compromised"],
        )
        for row in rows
    ], same_site_pages(soup, url))


def parse_vermont(soup, url):
    page = parse_table("vermont", soup, url)
    if page.records:
        return page
    content = wa.main_content(soup)
    for row in vt.extract_detail_links(content, url):
        page.records.append(record(
            url, row["listing_context_text"], detail_url=canonical(row["detail_url"], url),
            organization_name=row["notice_title"],
        ))
    for link in vt.extract_pdf_links(content, url):
        title = link["pdf_link_text"]
        if re.search(r"data breach|security breach|notice to consumers", title, re.I):
            page.records.append(record(
                url, link["context_text"], [document(canonical(link["pdf_url"], url), title)],
                organization_name=title,
            ))
    return page


def iowa_card_fields(card):
    fields = {}
    for element in card.find_all(string=True):
        key = label(str(element))
        if key in {"business name", "industry", "date reported", "year reported"}:
            parent = element.parent
            value = parent.find_next_sibling()
            if value is None and parent.parent is not card:
                value = parent.parent.find_next_sibling()
            if value is not None and label(cell_text(value)) not in {
                "business name", "industry", "date reported", "year reported"
            }:
                fields[key] = cell_text(value)
    return fields


def parse_iowa(soup, url):
    current = urlsplit(url)
    found_years = {}
    for element in soup.select("a[href], option[value]"):
        if element.name == "option" and re.fullmatch(r"20\d\d", element["value"]):
            target = ia.year_url_candidates(int(element["value"]))[0]
        else:
            target = canonical(element.get("href") or element.get("value"), url)
        parts = urlsplit(target)
        if parts.hostname == current.hostname and (match := IOWA_YEAR.fullmatch(parts.path)):
            found_years.setdefault(match[1], target)
    year_match = IOWA_YEAR.fullmatch(current.path)
    if not year_match:
        if current.path.rstrip("/") != "/sitemap":
            return Page(next_urls=[IOWA_SITEMAP, *found_years.values()])
        return Page(next_urls=list(found_years.values()))

    year = year_match[1]
    page = Page()
    visited = set()
    for marker in soup.find_all(string=lambda value: value and label(value) == "business name"):
        for card in marker.parents:
            markers = card.find_all(string=lambda value: value and label(value) == "business name")
            if len(markers) != 1:
                break
            fields = iowa_card_fields(card)
            if "business name" not in fields or not ({"date reported", "year reported"} & fields.keys()):
                continue
            if id(card) not in visited:
                visited.add(id(card))
                page.records.append(record(
                    url, cell_text(card), links(card, url),
                    organization_name=fields["business name"], industry=fields.get("industry", ""),
                    reported_date=fields.get("date reported", fields.get("year reported", "")),
                    archive_year=year,
                ))
            break
    if page.records:
        return page

    table, header, _ = ia.find_breach_table(soup)
    if table and header:
        parsed_rows, pdfs = ia.extract_year_records(str(table), int(year), url)
        by_row = {}
        for item in pdfs:
            target = canonical(item["pdf_url"], url)
            if target:
                by_row.setdefault(item["row_number"], []).append(
                    document(target, item["pdf_link_text"], item["notice_type"])
                )
        page.records = [
            record(
                url, row["row_text"], by_row.get(row["row_number"], []),
                organization_name=row["business_name"], industry=row["industry"],
                reported_date=row["reported_date"], archive_year=year,
            )
            for row in parsed_rows
        ]
    return page


def parse_listing(state, html, url):
    soup = BeautifulSoup(html, "html.parser")
    if state == "washington":
        page = parse_washington(soup, url)
    elif state == "vermont":
        page = parse_vermont(soup, url)
    elif state == "iowa":
        page = parse_iowa(soup, url)
    else:
        page = parse_table(state, soup, url)
    if not page.records and (state != "iowa" or not page.next_urls):
        raise ValueError("No notice records matched the expected listing layout")
    identify_records(SOURCES[state][0], page.records)
    return page


def parse_detail(html, url):
    soup = BeautifulSoup(html, "html.parser")
    content = wa.main_content(soup)
    if content is soup or content is soup.body:
        raise ValueError("No main notice content found on the detail page")
    attachments = links(content, url)
    for node in content.select("nav, header, footer, script, style"):
        node.decompose()
    text = "\n".join(clean(line) for line in content.stripped_strings if clean(line))
    if not text and not attachments:
        raise ValueError("Empty detail page")
    return text, attachments, wa.extract_labeled_fields(soup)
