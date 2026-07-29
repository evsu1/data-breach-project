#!/usr/bin/env python3
"""
Parse Maryland data breach notice PDFs into Markdown, segment them by common
notice headings, and create a manifest for downstream local LLM extraction.

Typical use:
    sbatch < parse_md_pdfs.sh

Outputs:
    output_dir/
      markdown/            One .md file per PDF
      sections/            One _sections.json file per PDF
      profiles/            pdf_profiles.jsonl
      manifest.csv         One row per PDF
      review_queue.csv     PDFs needing manual review or OCR
      logs/parse_pdfs.log  Run log

Dependency:
    pip install pymupdf
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import logging
import re
import sys
import unicodedata
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple


DEFAULT_INPUT_DIR = Path("/users/e/v/evsu1/data/maryland/raw_pdfs")
DEFAULT_OUTPUT_DIR = Path("/users/e/v/evsu1/data/interim/maryland_native_pdf_parse")
DEFAULT_STATE = "MD"

try:
    import fitz  # PyMuPDF
except ImportError as exc:
    raise SystemExit(
        "PyMuPDF is required. Install it with: pip install pymupdf\n"
        "On a cluster, you may need to install it inside your venv."
    ) from exc


# -----------------------------
# Heading rules for segmentation
# -----------------------------

# These cover common breach-notice headings, including the two examples you shared.
# Generic ALL-CAPS heading detection is available with --generic-headings, but it is off
# by default because breach notices often contain ALL-CAPS sample names and addresses.
#   What Happened?
#   What Information Was Involved?
#   What We Are Doing.
#   What You Can Do.
#   For More Information.
#   WHAT PERSONAL INFORMATION WAS INVOLVED?
#   WHAT WE ARE DOING TO PROTECT YOUR INFORMATION
#   WHAT YOU CAN DO TO PROTECT YOUR INFORMATION
KNOWN_HEADING_PATTERNS: List[Tuple[str, List[str]]] = [
    (
        "notice_header",
        [
            r"^notice of data breach\.?$",
            r"^re:\s*notice of data breach\.?$",
            r"^notice of security incident\.?$",
            r"^data breach notification\.?$",
            r"^notice of data security incident\.?$",
        ],
    ),
    (
        "what_happened",
        [
            r"^what happened\??\.?$",
            r"^what happened to my information\??\.?$",
            r"^description of (the )?incident\.?$",
            r"^incident details\.?$",
            r"^summary of the incident\.?$",
        ],
    ),
    (
        "information_involved",
        [
            r"^what (personal )?information was involved\??\.?$",
            r"^what information was involved\??\.?$",
            r"^what personal information was impacted\??\.?$",
            r"^what information was impacted\??\.?$",
            r"^what data was involved\??\.?$",
            r"^personal information involved\.?$",
            r"^information involved\.?$",
            r"^types of information involved\.?$",
            r"^information that may have been involved\.?$",
        ],
    ),
    (
        "what_we_are_doing",
        [
            r"^what we are doing\.?$",
            r"^what we are doing to protect your information\.?$",
            r"^what we have done\.?$",
            r"^what are we doing\??\.?$",
            r"^our response\.?$",
            r"^steps we have taken\.?$",
        ],
    ),
    (
        "what_you_can_do",
        [
            r"^what you can do\.?$",
            r"^what you can do to protect your information\.?$",
            r"^what can you do\??\.?$",
            r"^steps you can take\.?$",
            r"^additional steps you can take\.?$",
            r"^recommended steps\.?$",
        ],
    ),
    (
        "for_more_information",
        [
            r"^for more information\.?$",
            r"^for more information:?$",
            r"^contact information\.?$",
            r"^who can you contact for more information\??\.?$",
        ],
    ),
    (
        "credit_monitoring",
        [
            r"^credit monitoring\.?$",
            r"^identity monitoring\.?$",
            r"^identity protection services\.?$",
            r"^experian identityworks(?:®)?(?: membership)?\.?$",
            r"^additional details regarding.*identityworks.*$",
            r"^additional details regarding.*membership.*$",
        ],
    ),
    (
        "fraud_alerts_security_freezes",
        [
            r"^fraud alerts and credit( or)? security freezes:?$",
            r"^fraud alerts:?$",
            r"^credit( or)? security freezes:?$",
            r"^security freezes:?$",
        ],
    ),
    (
        "exhibit",
        [
            r"^exhibit\s+[a-z0-9]+.*$",
            r"^appendix\s+[a-z0-9]+.*$",
            r"^attachment\s+[a-z0-9]+.*$",
        ],
    ),
]

COMPILED_HEADING_PATTERNS: List[Tuple[str, List[re.Pattern[str]]]] = [
    (label, [re.compile(pattern, flags=re.IGNORECASE) for pattern in patterns])
    for label, patterns in KNOWN_HEADING_PATTERNS
]


@dataclass
class PageText:
    page: int
    text: str
    char_count: int


@dataclass
class Section:
    section_id: int
    section_type: str
    heading: str
    page_start: int
    page_end: int
    text: str


@dataclass
class PdfProfile:
    notice_id: str
    state: str
    pdf_filename: str
    pdf_path: str
    file_size_bytes: int
    sha256: str
    extraction_method: str
    parse_status: str
    num_pages: int
    nonempty_pages: int
    text_length: int
    avg_chars_per_page: float
    replacement_char_count: int
    replacement_char_ratio: float
    probably_scanned: bool
    suspicious_low_text: bool
    needs_ocr: bool
    review_reasons: List[str]
    section_count: int
    markdown_path: str
    sections_json_path: str
    created_utc: str


# -----------------------------
# Utility functions
# -----------------------------


def now_utc() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()



def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()



def safe_id_from_filename(path: Path, max_len: int = 120) -> str:
    stem = path.stem.lower()
    stem = re.sub(r"[^a-z0-9]+", "_", stem)
    stem = re.sub(r"_+", "_", stem).strip("_")
    return stem[:max_len] or "pdf"



def make_unique_notice_id(path: Path, used_ids: set[str]) -> str:
    base = safe_id_from_filename(path)
    notice_id = base
    if notice_id in used_ids:
        short_hash = sha256_file(path)[:10]
        notice_id = f"{base}_{short_hash}"
    counter = 2
    while notice_id in used_ids:
        notice_id = f"{base}_{counter}"
        counter += 1
    used_ids.add(notice_id)
    return notice_id



def normalize_text(text: str) -> str:
    """Basic cleanup while preserving content and line structure."""
    if not text:
        return ""

    text = unicodedata.normalize("NFKC", text)

    replacements = {
        "\r\n": "\n",
        "\r": "\n",
        "\u00a0": " ",
        "\u2022": "- ",
        "\u2219": "- ",
        "\u25e6": "- ",
        "\u2023": "- ",
        "∑": "- ",
        "\uf0b7": "- ",
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u2013": "-",
        "\u2014": "-",
        "\u00ad": "",
    }
    for old, new in replacements.items():
        text = text.replace(old, new)

    # Remove spaces before newlines and collapse excessive spaces within a line.
    cleaned_lines: List[str] = []
    for line in text.split("\n"):
        line = re.sub(r"[ \t]+", " ", line).strip()
        cleaned_lines.append(line)

    # Collapse long blank-line runs to a single blank line.
    cleaned = "\n".join(cleaned_lines)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()



def markdown_escape(text: str) -> str:
    """Keep text mostly as-is but avoid accidental thematic breaks from bare --- lines."""
    lines = []
    for line in text.splitlines():
        if re.fullmatch(r"[-*_]{3,}", line.strip()):
            lines.append(f"\\{line}")
        else:
            lines.append(line)
    return "\n".join(lines).strip()



def yaml_quote(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value).replace('"', '\\"')
    return f'"{text}"'


# -----------------------------
# PDF extraction
# -----------------------------


def extract_pdf_pages(pdf_path: Path) -> Tuple[List[PageText], Dict[str, Any]]:
    """Extract page-level text with PyMuPDF."""
    pages: List[PageText] = []
    with fitz.open(pdf_path) as doc:
        metadata = dict(doc.metadata or {})
        for idx, page in enumerate(doc, start=1):
            # sort=True tends to produce more natural reading order for notices.
            raw_text = page.get_text("text", sort=True) or ""
            text = normalize_text(raw_text)
            pages.append(PageText(page=idx, text=text, char_count=len(text)))
    return pages, metadata



def profile_pdf_text(
    notice_id: str,
    state: str,
    pdf_path: Path,
    pages: List[PageText],
    sha256: str,
    markdown_path: Path,
    sections_json_path: Path,
    section_count: int,
    min_total_chars: int,
    min_avg_chars_per_page: int,
    replacement_char_threshold: float,
    parse_status: str = "success",
    parse_error: Optional[str] = None,
) -> PdfProfile:
    num_pages = len(pages)
    text_length = sum(page.char_count for page in pages)
    nonempty_pages = sum(1 for page in pages if page.text.strip())
    avg_chars = round(text_length / max(num_pages, 1), 2)

    all_text = "\n".join(page.text for page in pages)
    replacement_count = all_text.count("\ufffd")
    replacement_ratio = round(replacement_count / max(len(all_text), 1), 6)

    review_reasons: List[str] = []

    if parse_error:
        review_reasons.append(f"parse_error: {parse_error}")

    if num_pages == 0:
        review_reasons.append("zero_pages")

    if text_length == 0:
        review_reasons.append("no_text_extracted")

    probably_scanned = num_pages > 0 and text_length < min_total_chars
    suspicious_low_text = avg_chars < min_avg_chars_per_page if num_pages > 0 else True

    if probably_scanned:
        review_reasons.append(f"probably_scanned_or_image_pdf: text_length<{min_total_chars}")

    if suspicious_low_text:
        review_reasons.append(f"low_average_text_per_page: avg_chars_per_page<{min_avg_chars_per_page}")

    if num_pages > 0 and nonempty_pages / num_pages < 0.5:
        review_reasons.append("many_empty_pages")

    if replacement_ratio >= replacement_char_threshold:
        review_reasons.append("many_replacement_characters_possible_encoding_issue")

    needs_ocr = probably_scanned or text_length == 0

    return PdfProfile(
        notice_id=notice_id,
        state=state,
        pdf_filename=pdf_path.name,
        pdf_path=str(pdf_path),
        file_size_bytes=pdf_path.stat().st_size if pdf_path.exists() else 0,
        sha256=sha256,
        extraction_method="pymupdf",
        parse_status=parse_status,
        num_pages=num_pages,
        nonempty_pages=nonempty_pages,
        text_length=text_length,
        avg_chars_per_page=avg_chars,
        replacement_char_count=replacement_count,
        replacement_char_ratio=replacement_ratio,
        probably_scanned=probably_scanned,
        suspicious_low_text=suspicious_low_text,
        needs_ocr=needs_ocr,
        review_reasons=review_reasons,
        section_count=section_count,
        markdown_path=str(markdown_path),
        sections_json_path=str(sections_json_path),
        created_utc=now_utc(),
    )


# -----------------------------
# Segmentation
# -----------------------------


def canonicalize_heading_text(line: str) -> str:
    line = normalize_text(line)
    line = re.sub(r"\s+", " ", line).strip()
    line = line.strip("#:-–— ")
    return line



def classify_known_heading(line: str) -> Optional[str]:
    normalized = canonicalize_heading_text(line).lower()
    normalized = re.sub(r"\s+", " ", normalized)
    for label, patterns in COMPILED_HEADING_PATTERNS:
        for pattern in patterns:
            if pattern.match(normalized):
                return label
    return None



def looks_like_generic_uppercase_heading(line: str) -> bool:
    """Catch headings such as EXHIBIT A without capturing addresses/noise."""
    stripped = canonicalize_heading_text(line)
    if not stripped:
        return False
    if len(stripped) < 4 or len(stripped) > 120:
        return False
    if "@" in stripped or "www." in stripped.lower() or "http" in stripped.lower():
        return False
    if re.search(r"\b\d{5}(?:-\d{4})?\b", stripped):
        return False
    if re.search(r"\b(P\.?O\.? Box|PO Box|Apt|Street|St\.|Ave\.|Road|Rd\.|Blvd\.)\b", stripped, re.I):
        return False
    if sum(ch.isdigit() for ch in stripped) > 3:
        return False

    letters = [ch for ch in stripped if ch.isalpha()]
    if len(letters) < 4:
        return False

    upper_ratio = sum(ch.isupper() for ch in letters) / len(letters)
    word_count = len(re.findall(r"[A-Za-z]+", stripped))

    # Most breach-notice section headings are short uppercase lines.
    return upper_ratio >= 0.85 and 1 <= word_count <= 14



def classify_heading(line: str, use_generic_headings: bool = True) -> Optional[str]:
    known = classify_known_heading(line)
    if known:
        return known
    if use_generic_headings and looks_like_generic_uppercase_heading(line):
        return "generic_heading"
    return None



def pages_to_line_entries(pages: List[PageText]) -> List[Dict[str, Any]]:
    entries: List[Dict[str, Any]] = []
    for page in pages:
        for raw_line in page.text.splitlines():
            line = normalize_text(raw_line)
            if line:
                entries.append({"page": page.page, "text": line})
    return entries



def build_section_text(entries: List[Dict[str, Any]]) -> str:
    """Build text and insert page markers when a section crosses pages."""
    output: List[str] = []
    last_page: Optional[int] = None
    for entry in entries:
        page = int(entry["page"])
        if page != last_page:
            output.append(f"[[Page {page}]]")
            last_page = page
        output.append(entry["text"])
    return normalize_text("\n".join(output))



def segment_pages(pages: List[PageText], use_generic_headings: bool = True) -> List[Section]:
    entries = pages_to_line_entries(pages)
    if not entries:
        return []

    heading_positions: List[Tuple[int, str, str]] = []
    for idx, entry in enumerate(entries):
        label = classify_heading(entry["text"], use_generic_headings=use_generic_headings)
        if label:
            heading_positions.append((idx, label, canonicalize_heading_text(entry["text"])))

    sections: List[Section] = []

    # If no headings are detected, fall back to page-level sections.
    if not heading_positions:
        for page in pages:
            if page.text.strip():
                sections.append(
                    Section(
                        section_id=len(sections) + 1,
                        section_type="page_text",
                        heading=f"Page {page.page}",
                        page_start=page.page,
                        page_end=page.page,
                        text=f"[[Page {page.page}]]\n{page.text.strip()}",
                    )
                )
        return sections

    first_heading_idx = heading_positions[0][0]
    if first_heading_idx > 0:
        pre_entries = entries[:first_heading_idx]
        sections.append(
            Section(
                section_id=len(sections) + 1,
                section_type="document_header",
                heading="Document Header",
                page_start=int(pre_entries[0]["page"]),
                page_end=int(pre_entries[-1]["page"]),
                text=build_section_text(pre_entries),
            )
        )

    for pos_idx, (start_idx, label, heading) in enumerate(heading_positions):
        next_start_idx = heading_positions[pos_idx + 1][0] if pos_idx + 1 < len(heading_positions) else len(entries)
        content_entries = entries[start_idx + 1 : next_start_idx]

        # If a heading has no content, keep an empty text field rather than dropping it.
        if content_entries:
            page_start = int(entries[start_idx]["page"])
            page_end = int(content_entries[-1]["page"])
            section_text = build_section_text(content_entries)
        else:
            page_start = int(entries[start_idx]["page"])
            page_end = page_start
            section_text = ""

        sections.append(
            Section(
                section_id=len(sections) + 1,
                section_type=label,
                heading=heading,
                page_start=page_start,
                page_end=page_end,
                text=section_text,
            )
        )

    return sections


# -----------------------------
# Output writers
# -----------------------------


def write_sections_json(
    sections_json_path: Path,
    notice_id: str,
    state: str,
    pdf_path: Path,
    sections: List[Section],
) -> None:
    payload = {
        "notice_id": notice_id,
        "state": state,
        "source_pdf": pdf_path.name,
        "source_pdf_path": str(pdf_path),
        "section_count": len(sections),
        "sections": [asdict(section) for section in sections],
    }
    sections_json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")



def write_markdown(
    markdown_path: Path,
    profile: PdfProfile,
    sections: List[Section],
    pages: List[PageText],
    include_page_text: bool = False,
) -> None:
    front_matter = [
        "---",
        f"notice_id: {yaml_quote(profile.notice_id)}",
        f"state: {yaml_quote(profile.state)}",
        f"source_pdf: {yaml_quote(profile.pdf_filename)}",
        f"source_pdf_path: {yaml_quote(profile.pdf_path)}",
        f"sha256: {yaml_quote(profile.sha256)}",
        f"extraction_method: {yaml_quote(profile.extraction_method)}",
        f"parse_status: {yaml_quote(profile.parse_status)}",
        f"num_pages: {profile.num_pages}",
        f"text_length: {profile.text_length}",
        f"avg_chars_per_page: {profile.avg_chars_per_page}",
        f"probably_scanned: {yaml_quote(profile.probably_scanned)}",
        f"suspicious_low_text: {yaml_quote(profile.suspicious_low_text)}",
        f"needs_ocr: {yaml_quote(profile.needs_ocr)}",
        f"section_count: {profile.section_count}",
        f"created_utc: {yaml_quote(profile.created_utc)}",
        "---",
        "",
    ]

    lines: List[str] = front_matter
    lines.append(f"# Data Breach Notice: {profile.pdf_filename}")
    lines.append("")

    lines.append("## Extraction Profile")
    lines.append("")
    lines.append(f"- Parse status: `{profile.parse_status}`")
    lines.append(f"- Pages: {profile.num_pages}")
    lines.append(f"- Extracted characters: {profile.text_length}")
    lines.append(f"- Average characters per page: {profile.avg_chars_per_page}")
    lines.append(f"- Probably scanned/image PDF: `{str(profile.probably_scanned).lower()}`")
    lines.append(f"- Needs OCR: `{str(profile.needs_ocr).lower()}`")
    if profile.review_reasons:
        lines.append("- Review reasons:")
        for reason in profile.review_reasons:
            lines.append(f"  - {reason}")
    lines.append("")

    lines.append("## Segmented Document")
    lines.append("")
    if not sections:
        lines.append("No extractable text was found.")
        lines.append("")
    else:
        for section in sections:
            page_span = (
                str(section.page_start)
                if section.page_start == section.page_end
                else f"{section.page_start}-{section.page_end}"
            )
            lines.append(f"### Section {section.section_id}: {section.heading}")
            lines.append("")
            lines.append(f"- Section type: `{section.section_type}`")
            lines.append(f"- Pages: {page_span}")
            lines.append("")
            if section.text.strip():
                lines.append(markdown_escape(section.text))
            else:
                lines.append("[No text captured under this heading.]")
            lines.append("")

    if include_page_text:
        lines.append("## Raw Text by Page")
        lines.append("")
        for page in pages:
            lines.append(f"### Page {page.page}")
            lines.append("")
            lines.append(markdown_escape(page.text) if page.text.strip() else "[No text extracted from this page.]")
            lines.append("")

    markdown_path.write_text("\n".join(lines).strip() + "\n", encoding="utf-8")



def write_csv(path: Path, rows: List[Dict[str, Any]], fieldnames: List[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            clean_row = {}
            for key in fieldnames:
                value = row.get(key)
                if isinstance(value, (list, dict)):
                    clean_row[key] = json.dumps(value, ensure_ascii=False)
                else:
                    clean_row[key] = value
            writer.writerow(clean_row)


# -----------------------------
# Main processing
# -----------------------------


def find_pdfs(input_dir: Path, glob_pattern: str, recursive: bool) -> List[Path]:
    if recursive:
        return sorted(input_dir.rglob(glob_pattern))
    return sorted(input_dir.glob(glob_pattern))



def load_metadata_csv(metadata_csv: Optional[Path], metadata_key: str) -> Dict[str, Dict[str, str]]:
    """
    Optional helper if you already have scraper metadata.
    Expected: a CSV with at least a filename column, often pdf_filename/source_url/download_date.
    """
    if not metadata_csv:
        return {}
    lookup: Dict[str, Dict[str, str]] = {}
    with metadata_csv.open("r", newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        if metadata_key not in (reader.fieldnames or []):
            raise ValueError(f"metadata key column '{metadata_key}' not found in {metadata_csv}")
        for row in reader:
            lookup[row[metadata_key]] = dict(row)
    return lookup



def process_one_pdf(
    pdf_path: Path,
    notice_id: str,
    state: str,
    output_dir: Path,
    min_total_chars: int,
    min_avg_chars_per_page: int,
    replacement_char_threshold: float,
    use_generic_headings: bool,
    include_page_text: bool,
    overwrite: bool,
) -> Tuple[PdfProfile, Optional[str]]:
    markdown_dir = output_dir / "markdown"
    sections_dir = output_dir / "sections"
    markdown_dir.mkdir(parents=True, exist_ok=True)
    sections_dir.mkdir(parents=True, exist_ok=True)

    markdown_path = markdown_dir / f"{notice_id}.md"
    sections_json_path = sections_dir / f"{notice_id}_sections.json"

    if markdown_path.exists() and sections_json_path.exists() and not overwrite:
        logging.info("Skipping existing outputs for %s", pdf_path.name)

    file_hash = sha256_file(pdf_path)
    pages: List[PageText] = []
    sections: List[Section] = []
    parse_status = "success"
    parse_error: Optional[str] = None

    try:
        pages, _metadata = extract_pdf_pages(pdf_path)
        sections = segment_pages(pages, use_generic_headings=use_generic_headings)
    except Exception as exc:  # keep batch runs going
        parse_status = "error"
        parse_error = f"{type(exc).__name__}: {exc}"
        logging.exception("Failed to parse %s", pdf_path)

    # Profile first, then write Markdown using the profile.
    profile = profile_pdf_text(
        notice_id=notice_id,
        state=state,
        pdf_path=pdf_path,
        pages=pages,
        sha256=file_hash,
        markdown_path=markdown_path,
        sections_json_path=sections_json_path,
        section_count=len(sections),
        min_total_chars=min_total_chars,
        min_avg_chars_per_page=min_avg_chars_per_page,
        replacement_char_threshold=replacement_char_threshold,
        parse_status=parse_status,
        parse_error=parse_error,
    )

    if overwrite or not sections_json_path.exists():
        write_sections_json(sections_json_path, notice_id, state, pdf_path, sections)
    if overwrite or not markdown_path.exists():
        write_markdown(markdown_path, profile, sections, pages, include_page_text=include_page_text)

    return profile, parse_error



def setup_logging(log_path: Path) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.FileHandler(log_path, encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
    )



def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Parse Maryland breach notice PDFs into Markdown, sections JSON, and a manifest CSV."
    )
    parser.add_argument(
        "--input-dir",
        default=DEFAULT_INPUT_DIR,
        type=Path,
        help=f"Directory containing PDFs. Default: {DEFAULT_INPUT_DIR}",
    )
    parser.add_argument(
        "--output-dir",
        default=DEFAULT_OUTPUT_DIR,
        type=Path,
        help=f"Directory for outputs. Default: {DEFAULT_OUTPUT_DIR}",
    )
    parser.add_argument(
        "--state",
        default=DEFAULT_STATE,
        help=f"State code to store in manifest/front matter. Default: {DEFAULT_STATE}",
    )
    parser.add_argument("--glob", default="*.pdf", help="PDF filename pattern. Default: *.pdf")
    parser.add_argument("--recursive", action="store_true", help="Search input directory recursively.")
    parser.add_argument("--limit", type=int, default=None, help="Only process the first N PDFs. Useful for testing.")
    parser.add_argument("--overwrite", action="store_true", help="Overwrite existing Markdown/section outputs.")
    parser.add_argument("--include-page-text", action="store_true", help="Include raw page text after segmented sections in Markdown.")
    parser.add_argument("--generic-headings", action="store_true", help="Also segment short ALL-CAPS lines as generic headings. Off by default to avoid sample-name/address false positives.")

    parser.add_argument("--min-total-chars", type=int, default=500, help="Below this total text length, flag as probably scanned. Default: 500")
    parser.add_argument("--min-avg-chars-per-page", type=int, default=200, help="Below this average, flag as suspicious low text. Default: 200")
    parser.add_argument("--replacement-char-threshold", type=float, default=0.01, help="Flag encoding issues at or above this replacement-character ratio. Default: 0.01")

    parser.add_argument("--metadata-csv", type=Path, default=None, help="Optional scraper metadata CSV to merge into manifest.")
    parser.add_argument("--metadata-key", default="pdf_filename", help="Column in metadata CSV matching PDF filename. Default: pdf_filename")

    return parser.parse_args()



def main() -> int:
    args = parse_args()
    input_dir: Path = args.input_dir
    output_dir: Path = args.output_dir

    if not input_dir.exists():
        raise SystemExit(f"Input directory does not exist: {input_dir}")

    output_dir.mkdir(parents=True, exist_ok=True)
    setup_logging(output_dir / "logs" / "parse_pdfs.log")

    metadata_lookup = load_metadata_csv(args.metadata_csv, args.metadata_key)

    pdfs = find_pdfs(input_dir, args.glob, args.recursive)
    if args.limit is not None:
        pdfs = pdfs[: args.limit]

    if not pdfs:
        logging.warning("No PDFs found in %s using pattern %s", input_dir, args.glob)
        return 0

    logging.info("Found %d PDF(s)", len(pdfs))

    profiles: List[PdfProfile] = []
    manifest_rows: List[Dict[str, Any]] = []
    review_rows: List[Dict[str, Any]] = []
    used_ids: set[str] = set()

    for idx, pdf_path in enumerate(pdfs, start=1):
        notice_id = make_unique_notice_id(pdf_path, used_ids)
        logging.info("[%d/%d] Parsing %s", idx, len(pdfs), pdf_path.name)

        profile, _parse_error = process_one_pdf(
            pdf_path=pdf_path,
            notice_id=notice_id,
            state=args.state,
            output_dir=output_dir,
            min_total_chars=args.min_total_chars,
            min_avg_chars_per_page=args.min_avg_chars_per_page,
            replacement_char_threshold=args.replacement_char_threshold,
            use_generic_headings=args.generic_headings,
            include_page_text=args.include_page_text,
            overwrite=args.overwrite,
        )
        profiles.append(profile)

        row = asdict(profile)

        # Merge optional scraper metadata if available.
        extra_metadata = metadata_lookup.get(pdf_path.name, {})
        for key, value in extra_metadata.items():
            if key not in row:
                row[key] = value

        manifest_rows.append(row)

        if profile.review_reasons:
            review_rows.append(
                {
                    "notice_id": profile.notice_id,
                    "pdf_filename": profile.pdf_filename,
                    "pdf_path": profile.pdf_path,
                    "parse_status": profile.parse_status,
                    "probably_scanned": profile.probably_scanned,
                    "needs_ocr": profile.needs_ocr,
                    "text_length": profile.text_length,
                    "avg_chars_per_page": profile.avg_chars_per_page,
                    "replacement_char_ratio": profile.replacement_char_ratio,
                    "review_reasons": profile.review_reasons,
                    "markdown_path": profile.markdown_path,
                    "sections_json_path": profile.sections_json_path,
                }
            )

    profiles_path = output_dir / "profiles" / "pdf_profiles.jsonl"
    profiles_path.parent.mkdir(parents=True, exist_ok=True)
    with profiles_path.open("w", encoding="utf-8") as f:
        for profile in profiles:
            f.write(json.dumps(asdict(profile), ensure_ascii=False) + "\n")

    # Build stable field order for manifest.
    base_fields = list(asdict(profiles[0]).keys()) if profiles else []
    extra_fields: List[str] = []
    for row in manifest_rows:
        for key in row.keys():
            if key not in base_fields and key not in extra_fields:
                extra_fields.append(key)

    write_csv(output_dir / "manifest.csv", manifest_rows, base_fields + extra_fields)

    review_fields = [
        "notice_id",
        "pdf_filename",
        "pdf_path",
        "parse_status",
        "probably_scanned",
        "needs_ocr",
        "text_length",
        "avg_chars_per_page",
        "replacement_char_ratio",
        "review_reasons",
        "markdown_path",
        "sections_json_path",
    ]
    write_csv(output_dir / "review_queue.csv", review_rows, review_fields)

    logging.info("Done.")
    logging.info("Manifest: %s", output_dir / "manifest.csv")
    logging.info("Profiles: %s", profiles_path)
    logging.info("Review queue: %s", output_dir / "review_queue.csv")
    logging.info("Markdown directory: %s", output_dir / "markdown")
    logging.info("Sections directory: %s", output_dir / "sections")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
