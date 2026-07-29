#!/usr/bin/env python3
"""
Compare Maryland OAG table metadata with Maryland extraction JSON outputs.

This script intentionally does not modify extraction JSON files. It builds a
canonical OAG table CSV from the rendered Maryland OAG page HTML, joins table
rows to model JSONs by ITU case number, and writes field-level QC reports.
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from difflib import SequenceMatcher
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple
from urllib.parse import unquote, urljoin, urlparse


BASE_URL = "https://oag.maryland.gov"
DEFAULT_HTML = Path("data") / "maryland" / "raw_html" / "maryland_final_rendered_page.html"
DEFAULT_JSON_DIR = Path("data") / "processed2" / "maryland" / "model_json_pdf"
DEFAULT_OUTPUT_DIR = Path("data") / "processed2" / "maryland" / "comparisons"
DEFAULT_METADATA_CSV = DEFAULT_OUTPUT_DIR / "oag_table_metadata.csv"
DEFAULT_DIFF_CSV = DEFAULT_OUTPUT_DIR / "oag_vs_model_field_diff.csv"
DEFAULT_SUMMARY_CSV = DEFAULT_OUTPUT_DIR / "oag_vs_model_summary.csv"
DEFAULT_REVIEW_QUEUE_CSV = DEFAULT_OUTPUT_DIR / "oag_vs_model_review_queue.csv"

DATA_TYPE_FIELDS = [
    "name",
    "address",
    "date_of_birth",
    "social_security_number",
    "drivers_license_or_state_id",
    "financial_account",
    "payment_card",
    "medical_information",
    "health_insurance_information",
    "login_credentials",
    "passport_number",
    "tax_information",
    "biometric_information",
    "other",
]

DATE_FIELD_PATHS = [
    "dates.reported_date",
    "dates.notice_date",
    "dates.discovery_date",
    "dates.breach_start_date",
    "dates.breach_end_date",
]

DIFF_FIELDS = [
    "notice_id",
    "case_number",
    "field_path",
    "comparison_status",
    "difference_type",
    "review_priority",
    "oag_value",
    "model_value",
    "normalized_oag_value",
    "normalized_model_value",
    "note",
    "json_path",
    "pdf_url",
]

REVIEW_FIELDS = [
    "notice_id",
    "case_number",
    "review_priority",
    "mismatch_count",
    "mismatch_fields",
    "case_title",
    "json_path",
    "pdf_url",
    "oag_residents",
    "model_state_residents",
    "oag_date_received",
    "model_reported_date",
    "model_notice_date",
    "oag_date_matched_json_field",
    "oag_date_matched_json_value",
    "oag_information_categories",
    "model_information_categories",
    "oag_incident_type",
    "model_incident_type",
    "oag_attack_vector",
    "model_attack_vector",
    "model_qc_priority",
    "notes",
]

METADATA_FIELDS = [
    "state",
    "notice_id",
    "case_number",
    "year_from_url",
    "pdf_url",
    "case_title",
    "date_received",
    "date_received_iso",
    "no_of_maryland_residents",
    "no_of_maryland_residents_int",
    "information_breached",
    "information_breached_categories",
    "how_breach_occurred",
    "oag_incident_type",
    "oag_attack_vector",
    "row_signature",
]


def compact_ws(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def display_value(value: Any) -> str:
    if isinstance(value, (dict, list, set, tuple)):
        serializable = sorted(value) if isinstance(value, set) else value
        return json.dumps(serializable, ensure_ascii=False, sort_keys=True)
    if value is None:
        return "null"
    return str(value)


def normalize_case_number(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    match = re.search(r"\bITU[-_\s]?(\d+)\b", value, flags=re.IGNORECASE)
    if not match:
        return None
    return f"ITU-{match.group(1)}"


def notice_id_from_case_number(case_number: Optional[str], year: Optional[str]) -> str:
    normalized = normalize_case_number(case_number)
    if not normalized:
        return ""
    numeric = normalized.split("-", 1)[1]
    if year:
        return f"md_{year}_itu_{numeric}"
    return f"md_itu_{numeric}"


def case_number_from_notice_id(notice_id: str) -> Optional[str]:
    match = re.search(r"(?:^|_)itu_(\d+)(?:$|_)", notice_id, flags=re.IGNORECASE)
    if match:
        return f"ITU-{match.group(1)}"
    return normalize_case_number(notice_id)


def year_from_pdf_url(pdf_url: str) -> str:
    path = unquote(urlparse(pdf_url).path)
    match = re.search(r"/SBN Documents/(\d{4})/", path)
    return match.group(1) if match else ""


def parse_date(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    text = compact_ws(value)
    for fmt in ("%b %d, %Y", "%B %d, %Y", "%m/%d/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def parse_int(value: Optional[str]) -> Optional[int]:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    digits = re.sub(r"[^\d]", "", text)
    return int(digits) if digits else None


def normalize_text_for_match(value: Optional[str]) -> str:
    if not value:
        return ""
    text = html.unescape(value).lower()
    text = text.replace("&", " and ")
    text = re.sub(r"\bd/b/a\b|\bdba\b|\bdoing business as\b", " ", text)
    text = re.sub(r"[^a-z0-9]+", " ", text)
    stopwords = {
        "the",
        "inc",
        "incorporated",
        "llc",
        "l l c",
        "ltd",
        "limited",
        "corp",
        "corporation",
        "company",
        "co",
        "pllc",
        "pc",
        "lp",
        "llp",
        "and",
    }
    tokens = [token for token in text.split() if token not in stopwords]
    return " ".join(tokens)


def split_case_titles(value: Optional[str]) -> List[str]:
    if not value:
        return []
    parts = re.split(r"\s*(?:;|\||/|, d/b/a | dba | doing business as )\s*", value, flags=re.IGNORECASE)
    return [compact_ws(part) for part in parts if compact_ws(part)]


def entity_match(oag_title: str, model_values: Sequence[Optional[str]]) -> Tuple[bool, str]:
    oag_parts = split_case_titles(oag_title) or [oag_title]
    normalized_oag = [normalize_text_for_match(part) for part in oag_parts]
    normalized_model = [normalize_text_for_match(value) for value in model_values if value]
    normalized_model = [value for value in normalized_model if value]

    if not normalized_oag or not normalized_model:
        return False, "missing_oag_or_model_entity"

    best_score = 0.0
    for left in normalized_oag:
        if not left:
            continue
        for right in normalized_model:
            if left == right or left in right or right in left:
                return True, "normalized_name_contains_match"
            best_score = max(best_score, SequenceMatcher(None, left, right).ratio())

    return best_score >= 0.88, f"best_fuzzy_ratio={best_score:.3f}"


def regex_any(text: str, patterns: Sequence[str]) -> bool:
    return any(re.search(pattern, text, flags=re.IGNORECASE) for pattern in patterns)


def data_categories_from_text(value: Optional[str]) -> Set[str]:
    text = f" {html.unescape(value or '').lower()} "
    text = text.replace("driver’s", "driver's").replace("healthinsurance", "health insurance")
    categories: Set[str] = set()

    rules = [
        ("name", [r"\bnames?\b", r"\bdonor names?\b"]),
        ("address", [r"\baddresses?\b", r"\bmailing address\b", r"\bhome address\b"]),
        ("date_of_birth", [r"\bdates? of birth\b", r"\bdob\b", r"\bbirth dates?\b"]),
        ("social_security_number", [r"\bsocial security\b", r"\bssn\b"]),
        (
            "drivers_license_or_state_id",
            [
                r"\bdrivers?['’]?\s+license\b",
                r"\bdriver['’]s license\b",
                r"\bstate issued id\b",
                r"\bstate identification\b",
                r"\bstate id\b",
                r"\bgovernment identification\b",
                r"\bgovernment id\b",
            ],
        ),
        (
            "financial_account",
            [
                r"\bfinancial account\b",
                r"\bbank account\b",
                r"\bbanking information\b",
                r"\brouting number\b",
                r"\bchecking account\b",
                r"\bsavings account\b",
                r"\bdirect deposit\b",
            ],
        ),
        ("payment_card", [r"\bpayment card\b", r"\bcredit card\b", r"\bdebit card\b", r"\bcard number\b", r"\bcvv\b"]),
        (
            "medical_information",
            [
                r"\bmedical\b",
                r"\btreatment\b",
                r"\bdiagnosis\b",
                r"\bclinical\b",
                r"\bhealth information\b",
                r"\bpatient\b",
            ],
        ),
        (
            "health_insurance_information",
            [
                r"\bhealth insurance\b",
                r"\binsurance policy\b",
                r"\bsubscriber number\b",
                r"\bmedicare\b",
                r"\bmedicaid\b",
            ],
        ),
        (
            "login_credentials",
            [
                r"\bpasswords?\b",
                r"\buser ?ids?\b",
                r"\busernames?\b",
                r"\blogin\b",
                r"\bcredentials?\b",
                r"\bpins?\b",
                r"\bsecurity questions?\b",
            ],
        ),
        ("passport_number", [r"\bpassport\b"]),
        ("tax_information", [r"\btax\b", r"\btaxpayer\b", r"\bw-?2\b", r"\b1099\b"]),
        ("biometric_information", [r"\bbiometric\b", r"\bfingerprint\b", r"\bretina\b", r"\biris\b", r"\bgenetic\b"]),
    ]

    for category, patterns in rules:
        if regex_any(text, patterns):
            categories.add(category)

    other_patterns = [
        r"\bemail addresses?\b",
        r"\bphone numbers?\b",
        r"\bcontact information\b",
        r"\bemployment information\b",
        r"\bstudent id\b",
        r"\bemployee id\b",
        r"\bdonor id\b",
        r"\baccount username\b",
        r"\bbusiness contact information\b",
    ]
    if regex_any(text, other_patterns):
        categories.add("other")

    return categories


def model_data_categories(extracted: Dict[str, Any]) -> Set[str]:
    categories: Set[str] = set()
    flags = extracted.get("data_types_exposed") or {}
    for field_name in DATA_TYPE_FIELDS:
        value = flags.get(field_name)
        if field_name == "other":
            if isinstance(value, list) and value:
                categories.add("other")
            elif value is True:
                categories.add("other")
            continue
        if value is True:
            categories.add(field_name)

    standardized = (
        (extracted.get("information_compromised") or {}).get("standardized_types")
        or []
    )
    if isinstance(standardized, list):
        for item in standardized:
            if item in DATA_TYPE_FIELDS:
                categories.add(item)

    return categories


def incident_from_oag_text(value: Optional[str]) -> Tuple[Set[str], Set[str]]:
    text = f" {html.unescape(value or '').lower()} "
    text = text.replace("employee's", "employee ")
    incident_types: Set[str] = set()
    attack_vectors: Set[str] = set()

    if regex_any(text, [r"\bransom", r"\bransomware", r"\bencryption of system files\b", r"\bextortion\b"]):
        incident_types.add("ransomware")
        attack_vectors.add("ransomware_or_extortion")
    if regex_any(text, [r"\bphishing\b", r"\bsocial engineering\b"]):
        incident_types.add("phishing")
        attack_vectors.add("phishing_or_social_engineering")
    if regex_any(text, [r"\bthird party\b", r"\bvendor\b", r"\bservice provider\b", r"\bcontractor\b", r"\bplatform\b"]):
        incident_types.add("third_party_vendor")
        attack_vectors.add("third_party_vendor_system")
    if regex_any(text, [r"\blost\b", r"\bstolen\b", r"\btheft\b"]):
        incident_types.add("lost_or_stolen_device")
        attack_vectors.add("lost_or_stolen_device_or_files")
    if regex_any(text, [r"\bmisdirected\b", r"\bwrong recipient\b", r"\bincorrect recipient\b", r"\bmailed to\b"]):
        incident_types.add("misdirected_email_or_mail")
        attack_vectors.add("misdirected_email_or_mail")
    if regex_any(text, [r"\bmisconfiguration\b", r"\bunsecured\b", r"\bpublicly accessible\b"]):
        incident_types.add("system_misconfiguration")
        attack_vectors.add("system_misconfiguration")
    if regex_any(text, [r"\binadvertent\b", r"\baccidental\b", r"\bmistakenly\b"]):
        incident_types.add("accidental_disclosure")
        attack_vectors.add("employee_error")
    if regex_any(text, [r"\bmalware\b"]):
        incident_types.add("unauthorized_access")
        attack_vectors.add("malware")
    if regex_any(text, [r"\bemail account\b", r"\bmailbox\b", r"\boutlook account\b"]):
        incident_types.add("unauthorized_access")
        attack_vectors.add("compromised_credentials")
    if regex_any(text, [r"\bunauthorized access\b", r"\baccessed\b", r"\bacquisition of files\b"]):
        incident_types.add("unauthorized_access")
        if regex_any(text, [r"\bnetwork\b", r"\benvironment\b", r"\bsystems?\b", r"\bserver\b", r"\bcomputer systems?\b"]):
            attack_vectors.add("network_intrusion")
    if regex_any(text, [r"\bpaper\b", r"\bfiles?\b", r"\brecords?\b"]) and regex_any(text, [r"\blost\b", r"\bstolen\b"]):
        attack_vectors.add("paper_records")

    if value and not incident_types:
        incident_types.add("unknown")
    if value and not attack_vectors:
        attack_vectors.add("unknown")

    return incident_types, attack_vectors


def choose_incident_display(values: Set[str]) -> str:
    if not values:
        return ""
    return "|".join(sorted(values))


@dataclass
class HtmlCell:
    text: str
    links: List[Dict[str, str]] = field(default_factory=list)


class OagTableParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: List[List[HtmlCell]] = []
        self._in_tr = False
        self._in_cell = False
        self._row: List[HtmlCell] = []
        self._parts: List[str] = []
        self._links: List[Dict[str, str]] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        tag = tag.lower()
        if tag == "tr":
            self._in_tr = True
            self._row = []
            return
        if self._in_tr and tag in {"td", "th"}:
            self._in_cell = True
            self._parts = []
            self._links = []
            return
        if self._in_cell and tag == "a":
            self._links.append({key: value or "" for key, value in attrs})
        if self._in_cell and tag == "br":
            self._parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if self._in_cell and tag in {"td", "th"}:
            text = compact_ws("".join(self._parts))
            self._row.append(HtmlCell(text=text, links=list(self._links)))
            self._in_cell = False
            self._parts = []
            self._links = []
            return
        if self._in_tr and tag == "tr":
            if self._row:
                self.rows.append(list(self._row))
            self._in_tr = False
            self._row = []

    def handle_data(self, data: str) -> None:
        if self._in_cell:
            self._parts.append(data)


def extract_pdf_url(cell: HtmlCell) -> str:
    for link in cell.links:
        href = link.get("href", "")
        if ".pdf" in href.lower() and href != "#":
            return urljoin(BASE_URL, href.replace(" ", "%20"))
        onclick = link.get("onclick", "")
        match = re.search(r"handlePdfClick\([^,]+,\s*'([^']+\.pdf)'", onclick)
        if match:
            return urljoin(BASE_URL, match.group(1).replace(" ", "%20"))
    if ".pdf" in cell.text.lower():
        case_number = normalize_case_number(cell.text)
        if case_number:
            return cell.text
    return ""


def row_signature(values: Sequence[str]) -> str:
    return "|".join(compact_ws(value).lower() for value in values)


def extract_oag_records_from_html(html_path: Path) -> List[Dict[str, Any]]:
    parser = OagTableParser()
    parser.feed(html_path.read_text(encoding="utf-8", errors="replace"))

    records: List[Dict[str, Any]] = []
    seen_signatures: Set[str] = set()

    for row in parser.rows:
        if len(row) < 6:
            continue
        cell_texts = [cell.text for cell in row[:6]]
        if cell_texts[:6] == [
            "Case Title",
            "Case No.",
            "Date Received",
            "No of Maryland Residents",
            "Information Breached",
            "How Breach Occurred",
        ]:
            continue

        pdf_url = extract_pdf_url(row[1])
        case_number = normalize_case_number(row[1].text) or normalize_case_number(pdf_url)
        if not case_number:
            continue

        year = year_from_pdf_url(pdf_url)
        date_iso = parse_date(row[2].text)
        residents_int = parse_int(row[3].text)
        info_categories = data_categories_from_text(row[4].text)
        incident_types, attack_vectors = incident_from_oag_text(row[5].text)
        signature = row_signature(
            [
                row[0].text,
                case_number,
                row[2].text,
                row[3].text,
                row[4].text,
                row[5].text,
                pdf_url,
            ]
        )
        if signature in seen_signatures:
            continue
        seen_signatures.add(signature)

        records.append(
            {
                "state": "MD",
                "notice_id": notice_id_from_case_number(case_number, year),
                "case_number": case_number,
                "year_from_url": year,
                "pdf_url": pdf_url,
                "case_title": row[0].text,
                "date_received": row[2].text,
                "date_received_iso": date_iso or "",
                "no_of_maryland_residents": row[3].text,
                "no_of_maryland_residents_int": residents_int if residents_int is not None else "",
                "information_breached": row[4].text,
                "information_breached_categories": "|".join(sorted(info_categories)),
                "how_breach_occurred": row[5].text,
                "oag_incident_type": choose_incident_display(incident_types),
                "oag_attack_vector": choose_incident_display(attack_vectors),
                "row_signature": signature,
            }
        )

    records.sort(key=lambda row: (row.get("year_from_url", ""), row.get("case_number", ""), row.get("case_title", "")))
    return records


def load_json_outputs(json_dir: Path) -> Dict[str, Dict[str, Any]]:
    outputs: Dict[str, Dict[str, Any]] = {}
    if not json_dir.exists():
        return outputs
    for path in sorted(json_dir.glob("*.json")):
        if not path.is_file():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        notice_id = str(payload.get("notice_id") or path.stem)
        case_number = case_number_from_notice_id(notice_id) or case_number_from_notice_id(path.stem)
        if not case_number:
            continue
        outputs[case_number] = {
            "path": path,
            "notice_id": notice_id,
            "payload": payload,
        }
    return outputs


def group_oag_records(records: Sequence[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    grouped: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for record in records:
        grouped[str(record["case_number"])].append(record)

    aggregates: Dict[str, Dict[str, Any]] = {}
    for case_number, rows in grouped.items():
        aggregates[case_number] = {
            "case_number": case_number,
            "rows": rows,
            "notice_ids": sorted({str(row.get("notice_id") or "") for row in rows if row.get("notice_id")}),
            "case_titles": sorted({str(row.get("case_title") or "") for row in rows if row.get("case_title")}),
            "pdf_urls": sorted({str(row.get("pdf_url") or "") for row in rows if row.get("pdf_url")}),
            "date_received_iso_values": sorted({str(row.get("date_received_iso") or "") for row in rows if row.get("date_received_iso")}),
            "date_received_values": sorted({str(row.get("date_received") or "") for row in rows if row.get("date_received")}),
            "resident_values": sorted(
                {
                    int(row["no_of_maryland_residents_int"])
                    for row in rows
                    if str(row.get("no_of_maryland_residents_int", "")).strip()
                }
            ),
            "information_categories": sorted(
                {
                    category
                    for row in rows
                    for category in str(row.get("information_breached_categories") or "").split("|")
                    if category
                }
            ),
            "incident_types": sorted(
                {
                    item
                    for row in rows
                    for item in str(row.get("oag_incident_type") or "").split("|")
                    if item
                }
            ),
            "attack_vectors": sorted(
                {
                    item
                    for row in rows
                    for item in str(row.get("oag_attack_vector") or "").split("|")
                    if item
                }
            ),
        }
    return aggregates


def get_path(value: Dict[str, Any], path: str) -> Any:
    current: Any = value
    for part in path.split("."):
        if not isinstance(current, dict):
            return None
        current = current.get(part)
    return current


def compare_scalar_to_any(model_value: Any, oag_values: Sequence[Any]) -> bool:
    normalized_model = "" if model_value is None else str(model_value)
    return any(normalized_model == str(value) for value in oag_values)


def match_oag_date_to_json_dates(
    extracted: Dict[str, Any],
    oag_date_values: Sequence[str],
) -> Tuple[bool, str, Any, Dict[str, Any]]:
    json_dates = {
        field_path: get_path(extracted, field_path)
        for field_path in DATE_FIELD_PATHS
    }
    oag_dates = {str(value) for value in oag_date_values if value}

    for field_path in DATE_FIELD_PATHS:
        value = json_dates.get(field_path)
        if value is not None and str(value) in oag_dates:
            return True, field_path, value, json_dates

    return False, "", None, json_dates


def add_diff(
    diff_rows: List[Dict[str, Any]],
    notice_id: str,
    case_number: str,
    field_path: str,
    status: str,
    difference_type: str,
    review_priority: str,
    oag_value: Any,
    model_value: Any,
    normalized_oag_value: Any,
    normalized_model_value: Any,
    note: str,
    json_path: Optional[Path],
    pdf_url: str,
) -> None:
    diff_rows.append(
        {
            "notice_id": notice_id,
            "case_number": case_number,
            "field_path": field_path,
            "comparison_status": status,
            "difference_type": difference_type,
            "review_priority": review_priority,
            "oag_value": display_value(oag_value),
            "model_value": display_value(model_value),
            "normalized_oag_value": display_value(normalized_oag_value),
            "normalized_model_value": display_value(normalized_model_value),
            "note": note,
            "json_path": str(json_path) if json_path else "",
            "pdf_url": pdf_url,
        }
    )


def compare_records(
    oag_lookup: Dict[str, Dict[str, Any]],
    json_lookup: Dict[str, Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    diff_rows: List[Dict[str, Any]] = []
    review_rows: List[Dict[str, Any]] = []
    summary_counter: Dict[str, Counter[str]] = defaultdict(Counter)
    case_numbers = sorted(set(oag_lookup) | set(json_lookup))

    for case_number in case_numbers:
        oag = oag_lookup.get(case_number)
        model = json_lookup.get(case_number)

        if oag is None:
            notice_id = model["notice_id"] if model else ""
            json_path = model["path"] if model else None
            add_diff(
                diff_rows,
                notice_id,
                case_number,
                "__missing_oag_row__",
                "missing",
                "missing_oag_row",
                "medium",
                "",
                json_path,
                "",
                "",
                "Model JSON has no matching OAG table row.",
                json_path,
                "",
            )
            summary_counter["__missing_oag_row__"]["missing"] += 1
            continue

        notice_id = (oag.get("notice_ids") or [""])[0]
        pdf_url = (oag.get("pdf_urls") or [""])[0]
        if model is None:
            add_diff(
                diff_rows,
                notice_id,
                case_number,
                "__missing_model_json__",
                "missing",
                "missing_model_json",
                "high",
                oag.get("case_titles", []),
                "",
                "",
                "",
                "OAG table row has no matching model JSON.",
                None,
                pdf_url,
            )
            summary_counter["__missing_model_json__"]["missing"] += 1
            review_rows.append(
                {
                    "notice_id": notice_id,
                    "case_number": case_number,
                    "review_priority": "high",
                    "mismatch_count": 1,
                    "mismatch_fields": "__missing_model_json__",
                    "case_title": " | ".join(oag.get("case_titles", [])),
                    "json_path": "",
                    "pdf_url": pdf_url,
                    "oag_residents": display_value(oag.get("resident_values", [])),
                    "model_state_residents": "",
                    "oag_date_received": " | ".join(oag.get("date_received_values", [])),
                    "model_reported_date": "",
                    "model_notice_date": "",
                    "oag_information_categories": "|".join(oag.get("information_categories", [])),
                    "model_information_categories": "",
                    "oag_incident_type": "|".join(oag.get("incident_types", [])),
                    "model_incident_type": "",
                    "oag_attack_vector": "|".join(oag.get("attack_vectors", [])),
                    "model_attack_vector": "",
                    "model_qc_priority": "",
                    "notes": "OAG row exists without model JSON.",
                }
            )
            continue

        payload = model["payload"]
        extracted = payload.get("extracted") or {}
        json_path = model["path"]
        notice_id = model["notice_id"]
        mismatch_fields: List[str] = []
        high_priority = False
        medium_priority = False

        # Entity comparison.
        model_entities = extracted.get("entities") or {}
        model_entity_values = [
            model_entities.get("organization_name"),
            model_entities.get("notifying_entity"),
            model_entities.get("breached_entity"),
        ]
        entity_ok = False
        entity_notes: List[str] = []
        for title in oag.get("case_titles", []):
            matched, note = entity_match(title, model_entity_values)
            entity_notes.append(f"{title}: {note}")
            entity_ok = entity_ok or matched
        status = "match" if entity_ok else "mismatch"
        if not entity_ok:
            mismatch_fields.append("entities.organization_name")
            medium_priority = True
        add_diff(
            diff_rows,
            notice_id,
            case_number,
            "entities.organization_name",
            status,
            "" if entity_ok else "entity_name_mismatch",
            "low" if entity_ok else "medium",
            oag.get("case_titles", []),
            model_entity_values,
            [normalize_text_for_match(value) for value in oag.get("case_titles", [])],
            [normalize_text_for_match(value) for value in model_entity_values if value],
            "; ".join(entity_notes),
            json_path,
            pdf_url,
        )
        summary_counter["entities.organization_name"][status] += 1

        # Date received comparison maps to reported_date. This is diagnostic:
        # the broader any-date comparison below controls the review queue.
        model_reported_date = get_path(extracted, "dates.reported_date")
        date_values = oag.get("date_received_iso_values", [])
        date_ok = compare_scalar_to_any(model_reported_date, date_values)
        status = "match" if date_ok else "mismatch"
        add_diff(
            diff_rows,
            notice_id,
            case_number,
            "dates.reported_date",
            status,
            "" if date_ok else "date_received_mismatch",
            "low" if date_ok else "medium",
            oag.get("date_received_values", []),
            model_reported_date,
            date_values,
            model_reported_date,
            "Diagnostic check only: OAG Date Received is compared to model reported_date.",
            json_path,
            pdf_url,
        )
        summary_counter["dates.reported_date"][status] += 1

        # Broader OAG date comparison against all model date fields.
        date_any_ok, matched_date_field, matched_date_value, json_date_values = match_oag_date_to_json_dates(
            extracted,
            date_values,
        )
        status = "match" if date_any_ok else "mismatch"
        if not date_any_ok:
            mismatch_fields.append("dates.oag_table_date_any_json_date")
            medium_priority = True
        add_diff(
            diff_rows,
            notice_id,
            case_number,
            "dates.oag_table_date_any_json_date",
            status,
            "" if date_any_ok else "oag_date_missing_from_json_dates",
            "low" if date_any_ok else "medium",
            oag.get("date_received_values", []),
            json_date_values,
            date_values,
            json_date_values,
            f"matched_date_field={matched_date_field}" if date_any_ok else "No JSON date field matched OAG Date Received.",
            json_path,
            pdf_url,
        )
        summary_counter["dates.oag_table_date_any_json_date"][status] += 1

        # Maryland resident count comparison.
        model_residents = get_path(extracted, "affected_individuals.state_residents")
        resident_values = oag.get("resident_values", [])
        residents_ok = model_residents in resident_values
        status = "match" if residents_ok else "mismatch"
        if not residents_ok:
            mismatch_fields.append("affected_individuals.state_residents")
            high_priority = True
        add_diff(
            diff_rows,
            notice_id,
            case_number,
            "affected_individuals.state_residents",
            status,
            "" if residents_ok else "maryland_resident_count_mismatch",
            "low" if residents_ok else "high",
            resident_values,
            model_residents,
            resident_values,
            model_residents,
            "Matches if model count equals any OAG resident count for this case.",
            json_path,
            pdf_url,
        )
        summary_counter["affected_individuals.state_residents"][status] += 1

        # Information breached category comparison.
        oag_categories = set(oag.get("information_categories", []))
        model_categories = model_data_categories(extracted)
        info_ok = oag_categories == model_categories
        status = "match" if info_ok else "mismatch"
        if not info_ok:
            mismatch_fields.append("information_compromised.standardized_types")
            medium_priority = True
        note = ""
        if not info_ok:
            note = (
                f"oag_only={sorted(oag_categories - model_categories)}; "
                f"model_only={sorted(model_categories - oag_categories)}"
            )
        add_diff(
            diff_rows,
            notice_id,
            case_number,
            "information_compromised.standardized_types",
            status,
            "" if info_ok else "data_type_category_set_mismatch",
            "low" if info_ok else "medium",
            sorted(oag_categories),
            sorted(model_categories),
            sorted(oag_categories),
            sorted(model_categories),
            note,
            json_path,
            pdf_url,
        )
        summary_counter["information_compromised.standardized_types"][status] += 1

        # Incident type comparison.
        model_incident_type = get_path(extracted, "incident.incident_type")
        oag_incident_types = set(oag.get("incident_types", []))
        incident_ok = not oag_incident_types or model_incident_type in oag_incident_types
        status = "match" if incident_ok else "mismatch"
        if not incident_ok:
            mismatch_fields.append("incident.incident_type")
            medium_priority = True
        add_diff(
            diff_rows,
            notice_id,
            case_number,
            "incident.incident_type",
            status,
            "" if incident_ok else "incident_type_mismatch",
            "low" if incident_ok else "medium",
            sorted(oag_incident_types),
            model_incident_type,
            sorted(oag_incident_types),
            model_incident_type,
            "OAG cause is mapped heuristically to schema incident_type.",
            json_path,
            pdf_url,
        )
        summary_counter["incident.incident_type"][status] += 1

        # Attack vector comparison.
        model_attack_vector = get_path(extracted, "incident.attack_vector")
        oag_attack_vectors = set(oag.get("attack_vectors", []))
        attack_ok = not oag_attack_vectors or model_attack_vector in oag_attack_vectors
        status = "match" if attack_ok else "mismatch"
        if not attack_ok:
            mismatch_fields.append("incident.attack_vector")
            medium_priority = True
        add_diff(
            diff_rows,
            notice_id,
            case_number,
            "incident.attack_vector",
            status,
            "" if attack_ok else "attack_vector_mismatch",
            "low" if attack_ok else "medium",
            sorted(oag_attack_vectors),
            model_attack_vector,
            sorted(oag_attack_vectors),
            model_attack_vector,
            "OAG cause is mapped heuristically to schema attack_vector.",
            json_path,
            pdf_url,
        )
        summary_counter["incident.attack_vector"][status] += 1

        if mismatch_fields:
            if high_priority:
                priority = "high"
            elif medium_priority:
                priority = "medium"
            else:
                priority = "low"
            qc = extracted.get("quality_control") or {}
            review_rows.append(
                {
                    "notice_id": notice_id,
                    "case_number": case_number,
                    "review_priority": priority,
                    "mismatch_count": len(mismatch_fields),
                    "mismatch_fields": "|".join(mismatch_fields),
                    "case_title": " | ".join(oag.get("case_titles", [])),
                    "json_path": str(json_path),
                    "pdf_url": pdf_url,
                    "oag_residents": display_value(resident_values),
                    "model_state_residents": display_value(model_residents),
                    "oag_date_received": " | ".join(oag.get("date_received_values", [])),
                    "model_reported_date": display_value(model_reported_date),
                    "model_notice_date": display_value(get_path(extracted, "dates.notice_date")),
                    "oag_date_matched_json_field": matched_date_field,
                    "oag_date_matched_json_value": display_value(matched_date_value),
                    "oag_information_categories": "|".join(sorted(oag_categories)),
                    "model_information_categories": "|".join(sorted(model_categories)),
                    "oag_incident_type": "|".join(sorted(oag_incident_types)),
                    "model_incident_type": display_value(model_incident_type),
                    "oag_attack_vector": "|".join(sorted(oag_attack_vectors)),
                    "model_attack_vector": display_value(model_attack_vector),
                    "model_qc_priority": display_value(qc.get("review_priority")),
                    "notes": f"OAG rows for case: {len(oag.get('rows', []))}",
                }
            )

    summary_rows: List[Dict[str, Any]] = []
    total = Counter()
    for field_path, counts in sorted(summary_counter.items()):
        total.update(counts)
        compared = counts["match"] + counts["mismatch"]
        summary_rows.append(
            {
                "field_path": field_path,
                "compared": compared,
                "matches": counts["match"],
                "mismatches": counts["mismatch"],
                "missing": counts["missing"],
            }
        )
    summary_rows.insert(
        0,
        {
            "field_path": "__all__",
            "compared": total["match"] + total["mismatch"],
            "matches": total["match"],
            "mismatches": total["mismatch"],
            "missing": total["missing"],
        },
    )
    review_rows.sort(key=lambda row: ({"high": 0, "medium": 1, "low": 2}.get(row["review_priority"], 9), row["case_number"]))
    return diff_rows, summary_rows, review_rows


def write_csv(path: Path, fieldnames: Sequence[str], rows: Iterable[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Compare Maryland OAG table metadata with model JSON outputs."
    )
    parser.add_argument("--html", type=Path, default=DEFAULT_HTML, help=f"Rendered OAG HTML. Default: {DEFAULT_HTML}")
    parser.add_argument("--json-dir", type=Path, default=DEFAULT_JSON_DIR, help=f"Model JSON directory. Default: {DEFAULT_JSON_DIR}")
    parser.add_argument("--metadata-csv", type=Path, default=DEFAULT_METADATA_CSV, help=f"Canonical OAG metadata CSV output. Default: {DEFAULT_METADATA_CSV}")
    parser.add_argument("--diff-csv", type=Path, default=DEFAULT_DIFF_CSV, help=f"Field diff CSV output. Default: {DEFAULT_DIFF_CSV}")
    parser.add_argument("--summary-csv", type=Path, default=DEFAULT_SUMMARY_CSV, help=f"Summary CSV output. Default: {DEFAULT_SUMMARY_CSV}")
    parser.add_argument("--review-csv", type=Path, default=DEFAULT_REVIEW_QUEUE_CSV, help=f"Review queue CSV output. Default: {DEFAULT_REVIEW_QUEUE_CSV}")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if not args.html.exists():
        raise FileNotFoundError(f"Rendered Maryland OAG HTML does not exist: {args.html}")

    oag_records = extract_oag_records_from_html(args.html)
    json_lookup = load_json_outputs(args.json_dir)
    oag_lookup = group_oag_records(oag_records)

    diff_rows, summary_rows, review_rows = compare_records(oag_lookup, json_lookup)

    write_csv(args.metadata_csv, METADATA_FIELDS, oag_records)
    write_csv(args.diff_csv, DIFF_FIELDS, diff_rows)
    write_csv(args.summary_csv, ["field_path", "compared", "matches", "mismatches", "missing"], summary_rows)
    write_csv(args.review_csv, REVIEW_FIELDS, review_rows)

    print(f"OAG table rows: {len(oag_records)}")
    print(f"Unique OAG cases: {len(oag_lookup)}")
    print(f"Model JSON cases: {len(json_lookup)}")
    print(f"Diff rows: {len(diff_rows)}")
    print(f"Review queue rows: {len(review_rows)}")
    print(f"OAG metadata CSV: {args.metadata_csv}")
    print(f"Diff CSV: {args.diff_csv}")
    print(f"Summary CSV: {args.summary_csv}")
    print(f"Review queue CSV: {args.review_csv}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
