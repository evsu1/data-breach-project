#!/usr/bin/env python3
"""
pdf_extraction_core.py

Purpose:
    Shared runner for direct-PDF breach extraction scripts. Entry points provide
    state/use-case specific schemas, prompts, defaults, and metadata filters.

Security:
    Do not hardcode your API key in this script.
    Use OPENAI_API_KEY as an environment variable, or pass --api-key-file
    pointing to a plain text file that contains only the key.
"""

from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import unquote, urlparse

import processed2_extraction_core as text_core
from processed2_extraction_core import (
    DEFAULT_MAX_OUTPUT_TOKENS,
    DEFAULT_MODEL,
    DEFAULT_REASONING_EFFORT,
    DEFAULT_TEXT_VERBOSITY,
    OpenAI,
    REASONING_EFFORTS,
    TEXT_VERBOSITIES,
    append_csv_row,
    compact_json,
    find_project_root,
    get_attr_or_key,
    get_response_output_text,
    load_breach_notice_json_schema,
    load_prompt_template,
    read_api_key,
    setup_logging,
    supports_reasoning_controls,
    supports_text_verbosity,
    validate_result_shape,
    write_json,
)


@dataclass(frozen=True)
class PdfExtractionRunConfig:
    script_name: str
    description: str
    schema_filename: str
    prompt_filename: str
    default_input_dir: Path
    default_output_dir: Path
    log_filename: str
    response_schema_name: str = "breach_notice_pdf"
    default_state: str = "Maryland"
    evidence_instruction: str = (
        "Use only the attached PDF and the neutral metadata above as evidence. "
        "Do not use any Maryland OAG website table fields or external sources."
    )
    allow_oag_table_metadata: bool = False
    default_metadata_csv: Optional[Path] = None
    prompt_metadata_fields: Tuple[str, ...] = (
        "notice_id",
        "source_pdf",
        "input_pdf_path",
        "state",
        "pdf_sha256",
        "file_size_bytes",
    )


@dataclass(frozen=True)
class PdfExtractionInput:
    pdf_path: Path
    notice_id: str
    metadata: Dict[str, Any]


BREACH_NOTICE_JSON_SCHEMA: Dict[str, Any] = {}
SCHEMA_PATH: Optional[Path] = None
PROMPT_PATH: Optional[Path] = None
RESPONSE_SCHEMA_NAME = "breach_notice_pdf"
PROMPT_METADATA_FIELDS: Tuple[str, ...] = (
    "notice_id",
    "source_pdf",
    "input_pdf_path",
    "state",
    "pdf_sha256",
    "file_size_bytes",
)
DEFAULT_PROMPT_STATE = "Maryland"
EVIDENCE_INSTRUCTION = (
    "Use only the attached PDF and the neutral metadata above as evidence. "
    "Do not use any Maryland OAG website table fields or external sources."
)
SYSTEM_PROMPT = ""
FIELD_GUIDANCE = ""


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def safe_id_from_filename(path: Path, max_len: int = 120) -> str:
    stem = path.stem.lower()
    safe_chars: List[str] = []
    last_was_sep = False
    for char in stem:
        if char.isalnum():
            safe_chars.append(char)
            last_was_sep = False
        elif not last_was_sep:
            safe_chars.append("_")
            last_was_sep = True
    notice_id = "".join(safe_chars).strip("_")
    return notice_id[:max_len] or "pdf"


def make_unique_notice_id(path: Path, used_ids: set[str]) -> str:
    base = safe_id_from_filename(path)
    notice_id = base
    if notice_id in used_ids:
        notice_id = f"{base}_{sha256_file(path)[:10]}"
    counter = 2
    while notice_id in used_ids:
        notice_id = f"{base}_{counter}"
        counter += 1
    used_ids.add(notice_id)
    return notice_id


def iter_pdf_files(input_dir: Path, recursive: bool) -> Iterable[Path]:
    pattern = "**/*.pdf" if recursive else "*.pdf"
    yield from sorted(input_dir.glob(pattern))


def build_pdf_metadata(
    pdf_path: Path,
    notice_id: str,
    default_state: str,
    sha256: Optional[str] = None,
) -> Dict[str, Any]:
    return {
        "notice_id": notice_id,
        "source_pdf": pdf_path.name,
        "input_pdf_path": str(pdf_path),
        "state": default_state,
        "pdf_sha256": sha256 if sha256 is not None else sha256_file(pdf_path),
        "file_size_bytes": pdf_path.stat().st_size,
    }


def table_value(row: Dict[str, str], *keys: str) -> Optional[str]:
    for key in keys:
        value = row.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return None


def normalize_oag_table_metadata(row: Optional[Dict[str, str]]) -> Optional[Dict[str, Optional[str]]]:
    if not row:
        return None

    return {
        "case_title": table_value(row, "case_title", "Case Title", "business_name", "Business Name", "cell_1", "link_text"),
        "date_received": table_value(row, "date_received", "Date Received", "cell_2"),
        "no_of_maryland_residents": table_value(
            row,
            "no_of_maryland_residents",
            "No of Maryland Residents",
            "number_of_maryland_residents",
            "cell_3",
        ),
        "information_breached": table_value(row, "information_breached", "Information Breached", "cell_4"),
        "how_breach_occurred": table_value(row, "how_breach_occurred", "How Breach Occurred", "cell_5"),
    }


def oag_table_has_values(table: Optional[Dict[str, Optional[str]]]) -> bool:
    return bool(table and any(value for value in table.values()))


def oag_table_status(table: Optional[Dict[str, Optional[str]]]) -> str:
    if table is None:
        return "missing"
    return "populated" if oag_table_has_values(table) else "blank"


def metadata_lookup_keys(row: Dict[str, str]) -> List[str]:
    keys: List[str] = []
    for source_key in ("local_pdf_path", "pdf_path", "input_pdf_path"):
        value = row.get(source_key)
        if value:
            keys.append(Path(value).name.lower())

    pdf_url = row.get("pdf_url")
    if pdf_url:
        keys.append(Path(unquote(urlparse(pdf_url).path)).name.lower())

    case_number = row.get("case_number_from_url")
    year = row.get("year_from_url")
    if case_number and year:
        keys.append(f"md_{year}_{case_number}".lower() + ".pdf")

    return [key for key in dict.fromkeys(keys) if key]


def load_oag_metadata_lookup(metadata_csv: Optional[Path]) -> Dict[str, Dict[str, str]]:
    if not metadata_csv:
        return {}
    if not metadata_csv.exists():
        raise FileNotFoundError(f"Metadata CSV does not exist: {metadata_csv}")

    lookup: Dict[str, Dict[str, str]] = {}
    with metadata_csv.open("r", newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for row in reader:
            for key in metadata_lookup_keys(row):
                lookup[key] = dict(row)
    return lookup


def match_oag_metadata_row(pdf_path: Path, metadata_lookup: Dict[str, Dict[str, str]]) -> Optional[Dict[str, str]]:
    return metadata_lookup.get(pdf_path.name.lower())


def filter_prompt_metadata(metadata: Dict[str, Any]) -> Dict[str, Any]:
    pdf_metadata = {field: metadata.get(field) for field in PROMPT_METADATA_FIELDS}
    oag_table = metadata.get("maryland_oag_table")
    if oag_table is None:
        return pdf_metadata

    return {
        "pdf_metadata": pdf_metadata,
        "maryland_oag_table": oag_table,
    }


def build_user_instruction(extraction_input: PdfExtractionInput) -> str:
    metadata_for_prompt = filter_prompt_metadata(extraction_input.metadata)
    return f"""Extract one JSON record from the attached breach notice PDF.

Document metadata:
{json.dumps(metadata_for_prompt, indent=2)}

{FIELD_GUIDANCE}

Return a JSON object matching the required schema exactly.

{EVIDENCE_INSTRUCTION}
"""


def encode_pdf_for_input_file(pdf_path: Path) -> str:
    with pdf_path.open("rb") as f:
        base64_string = base64.b64encode(f.read()).decode("utf-8")
    return f"data:application/pdf;base64,{base64_string}"


def summarize_response(response: Any) -> str:
    output_summary: List[Dict[str, Any]] = []
    for item in get_attr_or_key(response, "output", []) or []:
        content_summary: List[Dict[str, Any]] = []
        for content in get_attr_or_key(item, "content", []) or []:
            text = get_attr_or_key(content, "text")
            content_summary.append(
                {
                    "type": get_attr_or_key(content, "type"),
                    "text_chars": len(text) if isinstance(text, str) else None,
                    "refusal": get_attr_or_key(content, "refusal"),
                }
            )
        output_summary.append(
            {
                "type": get_attr_or_key(item, "type"),
                "status": get_attr_or_key(item, "status"),
                "role": get_attr_or_key(item, "role"),
                "content": content_summary,
            }
        )

    return (
        f"response_status={get_attr_or_key(response, 'status')}; "
        f"incomplete_details={compact_json(get_attr_or_key(response, 'incomplete_details'))}; "
        f"error={compact_json(get_attr_or_key(response, 'error'))}; "
        f"usage={compact_json(get_attr_or_key(response, 'usage'))}; "
        f"output={compact_json(output_summary)}"
    )


def call_openai_pdf(
    client: OpenAI,
    model: str,
    system_prompt: str,
    user_instruction: str,
    pdf_path: Path,
    max_output_tokens: int,
    reasoning_effort: Optional[str],
    text_verbosity: Optional[str],
) -> Dict[str, Any]:
    text_options: Dict[str, Any] = {
        "format": {
            "type": "json_schema",
            "name": RESPONSE_SCHEMA_NAME,
            "schema": BREACH_NOTICE_JSON_SCHEMA,
            "strict": True,
        }
    }
    if text_verbosity and supports_text_verbosity(model):
        text_options["verbosity"] = text_verbosity

    request_options: Dict[str, Any] = {
        "model": model,
        "input": [
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": [
                    {
                        "type": "input_file",
                        "filename": pdf_path.name,
                        "file_data": encode_pdf_for_input_file(pdf_path),
                    },
                    {
                        "type": "input_text",
                        "text": user_instruction,
                    },
                ],
            },
        ],
        "text": text_options,
        "max_output_tokens": max_output_tokens,
    }
    if reasoning_effort and supports_reasoning_controls(model):
        request_options["reasoning"] = {"effort": reasoning_effort}

    response = client.responses.create(**request_options)
    response_summary = summarize_response(response)

    status = get_attr_or_key(response, "status")
    if status in {"failed", "cancelled", "incomplete"}:
        raise RuntimeError(f"OpenAI response did not complete. {response_summary}")

    output_text = get_response_output_text(response)
    if not output_text:
        raise RuntimeError(f"OpenAI response contained no output text. {response_summary}")

    try:
        return json.loads(output_text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"Model output was not valid JSON: {exc}; "
            f"output_chars={len(output_text)}; {response_summary}"
        ) from exc


def configure_pdf_extraction(config: PdfExtractionRunConfig) -> Tuple[Path, Path]:
    global BREACH_NOTICE_JSON_SCHEMA
    global DEFAULT_PROMPT_STATE
    global EVIDENCE_INSTRUCTION
    global FIELD_GUIDANCE
    global PROMPT_METADATA_FIELDS
    global PROMPT_PATH
    global RESPONSE_SCHEMA_NAME
    global SCHEMA_PATH
    global SYSTEM_PROMPT

    project_root = find_project_root(Path(__file__).resolve())
    schema_path = project_root / "schema" / config.schema_filename
    prompt_path = (
        project_root
        / "scripts"
        / "breach_extraction"
        / "extraction_prompts"
        / config.prompt_filename
    )

    BREACH_NOTICE_JSON_SCHEMA = load_breach_notice_json_schema(schema_path)
    prompt_template = load_prompt_template(prompt_path)

    SCHEMA_PATH = schema_path
    PROMPT_PATH = prompt_path
    SYSTEM_PROMPT = prompt_template.system_prompt
    FIELD_GUIDANCE = prompt_template.field_guidance
    RESPONSE_SCHEMA_NAME = config.response_schema_name
    PROMPT_METADATA_FIELDS = config.prompt_metadata_fields
    DEFAULT_PROMPT_STATE = config.default_state
    EVIDENCE_INSTRUCTION = config.evidence_instruction

    # Reuse the markdown core's local normalization/validation helpers with the
    # PDF run's configured schema, while leaving the file itself unchanged.
    text_core.BREACH_NOTICE_JSON_SCHEMA = BREACH_NOTICE_JSON_SCHEMA

    return schema_path, prompt_path


def check_pdf_size(pdf_path: Path, max_file_mb: float) -> None:
    max_bytes = int(max_file_mb * 1024 * 1024)
    file_size = pdf_path.stat().st_size
    if file_size > max_bytes:
        raise ValueError(
            f"PDF is {file_size} bytes, above --max-file-mb={max_file_mb}: {pdf_path}"
        )


def normalize_pdf_extraction_result(result: Dict[str, Any]) -> List[str]:
    """
    Keep Maryland benchmark PDF extraction governed by the Maryland schema and
    prompt. The markdown core normalizer includes California-specific legal
    derivations, so this PDF path only records an empty normalization pass.
    """
    return []


def process_one_pdf(
    client: OpenAI,
    pdf_path: Path,
    notice_id: str,
    output_dir: Path,
    model: str,
    max_file_mb: float,
    max_output_tokens: int,
    reasoning_effort: Optional[str],
    text_verbosity: Optional[str],
    overwrite: bool,
    retries: int,
    sleep_seconds: float,
    oag_metadata_row: Optional[Dict[str, str]] = None,
    metadata_required: bool = False,
) -> Dict[str, Any]:
    metadata = build_pdf_metadata(pdf_path, notice_id, DEFAULT_PROMPT_STATE)
    maryland_oag_table = normalize_oag_table_metadata(oag_metadata_row)
    if maryland_oag_table is not None:
        metadata["maryland_oag_table"] = maryland_oag_table
    out_path = output_dir / f"{notice_id}.json"

    if out_path.exists() and not overwrite:
        return {
            "notice_id": notice_id,
            "input_path": str(pdf_path),
            "output_path": str(out_path),
            "status": "skipped_existing",
            "error": "",
            "input_mode": "pdf",
            "metadata_status": oag_table_status(maryland_oag_table),
            "model": model,
        }

    if metadata_required and oag_metadata_row is None:
        return {
            "notice_id": notice_id,
            "input_path": str(pdf_path),
            "output_path": str(out_path),
            "status": "failed",
            "error": f"No metadata row matched PDF: {pdf_path.name}",
            "input_mode": "pdf",
            "metadata_status": "missing",
            "model": model,
        }

    try:
        check_pdf_size(pdf_path, max_file_mb=max_file_mb)
    except Exception as exc:
        return {
            "notice_id": notice_id,
            "input_path": str(pdf_path),
            "output_path": str(out_path),
            "status": "failed",
            "error": repr(exc),
            "input_mode": "pdf",
            "metadata_status": oag_table_status(maryland_oag_table),
            "model": model,
        }

    extraction_input = PdfExtractionInput(
        pdf_path=pdf_path,
        notice_id=notice_id,
        metadata=metadata,
    )
    user_instruction = build_user_instruction(extraction_input)

    last_error = ""
    for attempt in range(1, retries + 1):
        try:
            result = call_openai_pdf(
                client=client,
                model=model,
                system_prompt=SYSTEM_PROMPT,
                user_instruction=user_instruction,
                pdf_path=pdf_path,
                max_output_tokens=max_output_tokens,
                reasoning_effort=reasoning_effort,
                text_verbosity=text_verbosity,
            )

            normalization_notes = normalize_pdf_extraction_result(result)
            issues = validate_result_shape(result)
            output_payload = {
                "notice_id": notice_id,
                "input_pdf": str(pdf_path),
                "input_mode": "pdf",
                "source_pdf": pdf_path.name,
                "model": model,
                "created_utc": datetime.now(timezone.utc).isoformat(),
                "validation_issues": issues,
                "normalization_notes": normalization_notes,
                "extracted": result,
            }
            if maryland_oag_table is not None:
                output_payload["maryland_oag_table"] = maryland_oag_table
            write_json(out_path, output_payload)

            metadata_status = oag_table_status(maryland_oag_table)
            return {
                "notice_id": notice_id,
                "input_path": str(pdf_path),
                "output_path": str(out_path),
                "status": "success" if not issues else "success_with_validation_issues",
                "error": "; ".join(issues),
                "input_mode": "pdf",
                "metadata_status": metadata_status,
                "model": model,
            }

        except Exception as exc:
            last_error = repr(exc)
            logging.warning("Attempt %s/%s failed for %s: %s", attempt, retries, pdf_path.name, last_error)
            if attempt < retries:
                wait = sleep_seconds * attempt
                time.sleep(wait)

    return {
        "notice_id": notice_id,
        "input_path": str(pdf_path),
        "output_path": str(out_path),
        "status": "failed",
        "error": last_error,
        "input_mode": "pdf",
        "metadata_status": oag_table_status(maryland_oag_table),
        "model": model,
    }


def write_pdf_size_report(
    output_dir: Path,
    pdf_files: List[Path],
    max_file_mb: float,
) -> None:
    report_path = output_dir / "pdf_input_profile.csv"
    fields = ["pdf_filename", "pdf_path", "file_size_bytes", "max_file_mb", "within_limit"]
    report_path.parent.mkdir(parents=True, exist_ok=True)
    max_bytes = int(max_file_mb * 1024 * 1024)
    with report_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for pdf_path in pdf_files:
            file_size = pdf_path.stat().st_size
            writer.writerow(
                {
                    "pdf_filename": pdf_path.name,
                    "pdf_path": str(pdf_path),
                    "file_size_bytes": file_size,
                    "max_file_mb": max_file_mb,
                    "within_limit": file_size <= max_bytes,
                }
            )


def run_pdf_extraction(config: PdfExtractionRunConfig) -> None:
    parser = argparse.ArgumentParser(description=config.description, prog=config.script_name)
    parser.add_argument(
        "--input-dir",
        type=Path,
        default=config.default_input_dir,
        help=f"Folder containing .pdf files. Default: {config.default_input_dir}",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=config.default_output_dir,
        help=f"Folder for JSON outputs. Default: {config.default_output_dir}",
    )
    parser.add_argument("--api-key-file", type=Path, default=None, help="Optional file containing the OpenAI API key.")
    parser.add_argument("--model", default=DEFAULT_MODEL, help=f"OpenAI model to use. Default: {DEFAULT_MODEL}")
    parser.add_argument(
        "--reasoning-effort",
        choices=REASONING_EFFORTS,
        default=DEFAULT_REASONING_EFFORT,
        help=(
            "Reasoning effort for GPT-5/o-series models. "
            f"Default: {DEFAULT_REASONING_EFFORT}. Ignored for models that do not support reasoning controls."
        ),
    )
    parser.add_argument(
        "--text-verbosity",
        choices=TEXT_VERBOSITIES,
        default=DEFAULT_TEXT_VERBOSITY,
        help=f"Text verbosity for GPT-5-family models. Default: {DEFAULT_TEXT_VERBOSITY}",
    )
    parser.add_argument("--limit", type=int, default=None, help="Only process the first N PDF files.")
    parser.add_argument("--recursive", action="store_true", help="Find PDF files recursively.")
    parser.add_argument("--overwrite", action="store_true", help="Overwrite existing JSON outputs.")
    parser.add_argument(
        "--max-file-mb",
        type=float,
        default=50.0,
        help="Maximum PDF size per request in MB. Default: 50.",
    )
    parser.add_argument(
        "--max-output-tokens",
        type=int,
        default=DEFAULT_MAX_OUTPUT_TOKENS,
        help=(
            "Max output tokens per API response, including reasoning tokens for reasoning models. "
            f"Default: {DEFAULT_MAX_OUTPUT_TOKENS}"
        ),
    )
    parser.add_argument("--retries", type=int, default=3, help="Retry failed API calls this many times.")
    parser.add_argument("--sleep", type=float, default=2.0, help="Base sleep seconds between retries.")
    parser.add_argument("--dry-run", action="store_true", help="Do not call API; print the first prompt preview.")
    if config.allow_oag_table_metadata:
        parser.add_argument(
            "--metadata-csv",
            type=Path,
            default=config.default_metadata_csv,
            help=f"Optional Maryland OAG metadata CSV. Default: {config.default_metadata_csv}",
        )
        parser.add_argument(
            "--metadata-required",
            action="store_true",
            help="Fail records that do not have a matching metadata row.",
        )
    args = parser.parse_args()

    schema_path, prompt_path = configure_pdf_extraction(config)

    if not args.input_dir.exists():
        raise FileNotFoundError(f"Input directory does not exist: {args.input_dir}")

    args.output_dir.mkdir(parents=True, exist_ok=True)
    logs_dir = args.output_dir / "logs"
    setup_logging(logs_dir / config.log_filename)

    pdf_files = list(iter_pdf_files(args.input_dir, recursive=args.recursive))
    if args.limit is not None:
        pdf_files = pdf_files[: args.limit]

    if not pdf_files:
        logging.warning("No PDF files found in %s", args.input_dir)
        return

    used_ids: set[str] = set()
    notice_ids = {pdf_path: make_unique_notice_id(pdf_path, used_ids) for pdf_path in pdf_files}

    metadata_lookup: Dict[str, Dict[str, str]] = {}
    metadata_csv: Optional[Path] = None
    metadata_required = False
    if config.allow_oag_table_metadata:
        metadata_csv_arg = getattr(args, "metadata_csv", None)
        metadata_csv = metadata_csv_arg if metadata_csv_arg is None or metadata_csv_arg.is_absolute() else Path.cwd() / metadata_csv_arg
        metadata_lookup = load_oag_metadata_lookup(metadata_csv)
        metadata_required = bool(getattr(args, "metadata_required", False))

    if args.dry_run:
        first_pdf = pdf_files[0]
        first_id = notice_ids[first_pdf]
        first_hash = sha256_file(first_pdf)
        metadata = build_pdf_metadata(first_pdf, first_id, config.default_state, sha256=first_hash)
        matched_metadata_row = match_oag_metadata_row(first_pdf, metadata_lookup)
        maryland_oag_table = normalize_oag_table_metadata(matched_metadata_row)
        if maryland_oag_table is not None:
            metadata["maryland_oag_table"] = maryland_oag_table
        extraction_input = PdfExtractionInput(
            pdf_path=first_pdf,
            notice_id=first_id,
            metadata=metadata,
        )
        prompt = build_user_instruction(extraction_input)
        print("DRY RUN. No API call made.")
        print(f"Files found: {len(pdf_files)}")
        print(f"First PDF: {first_pdf}")
        print(f"First PDF size bytes: {first_pdf.stat().st_size}")
        print(f"Schema path: {schema_path}")
        print(f"Prompt path: {prompt_path}")
        print(f"Output directory: {args.output_dir}")
        print(f"Max file MB: {args.max_file_mb}")
        if config.allow_oag_table_metadata:
            print(f"Metadata CSV: {metadata_csv}")
            print(f"Metadata required: {metadata_required}")
            print(f"Matched metadata row: {matched_metadata_row is not None}")
            print(
                "OAG table metadata status: "
                + oag_table_status(maryland_oag_table)
            )
            if matched_metadata_row is not None:
                print("\n--- MATCHED METADATA ROW ---\n")
                print(json.dumps(matched_metadata_row, indent=2))
        print("\n--- METADATA ---\n")
        print(json.dumps(filter_prompt_metadata(metadata), indent=2))
        print("\n--- SYSTEM PROMPT ---\n")
        print(SYSTEM_PROMPT)
        print("\n--- USER INSTRUCTION PREVIEW ---\n")
        print(prompt[:5000])
        if len(prompt) > 5000:
            print("\n[Prompt preview cut off after 5000 characters.]")
        print("\n[Base64 PDF content omitted from dry run.]")
        return

    write_pdf_size_report(args.output_dir, pdf_files, max_file_mb=args.max_file_mb)

    api_key = read_api_key(args.api_key_file)
    if not api_key:
        raise RuntimeError(
            "No OpenAI API key found. Set OPENAI_API_KEY or pass --api-key-file.\n"
            "PowerShell example:\n"
            '    $env:OPENAI_API_KEY = "sk-..."\n'
        )

    if OpenAI is None:
        raise RuntimeError(
            "Missing dependency: openai\n"
            "Install it with:\n\n"
            "    pip install openai\n"
        )

    client = OpenAI(api_key=api_key)

    run_manifest_path = args.output_dir / "extraction_manifest.csv"
    review_queue_path = args.output_dir / "review_queue.csv"

    manifest_fields = [
        "notice_id",
        "input_path",
        "output_path",
        "status",
        "error",
        "input_mode",
        "metadata_status",
        "model",
    ]

    review_fields = [
        "notice_id",
        "input_path",
        "output_path",
        "reason",
        "metadata_status",
        "model",
    ]

    logging.info("Processing %s PDF files with model=%s", len(pdf_files), args.model)
    logging.info("Reasoning effort: %s", args.reasoning_effort)
    logging.info("Text verbosity: %s", args.text_verbosity)
    logging.info("Max output tokens: %s", args.max_output_tokens)
    logging.info("Max file MB: %s", args.max_file_mb)
    logging.info("Schema path: %s", schema_path)
    logging.info("Prompt path: %s", prompt_path)
    logging.info("Output directory: %s", args.output_dir)
    if config.allow_oag_table_metadata:
        logging.info("Metadata CSV: %s", metadata_csv)
        logging.info("Metadata required: %s", metadata_required)

    for i, pdf_path in enumerate(pdf_files, start=1):
        logging.info("[%s/%s] Processing %s", i, len(pdf_files), pdf_path.name)
        matched_metadata_row = match_oag_metadata_row(pdf_path, metadata_lookup)

        row = process_one_pdf(
            client=client,
            pdf_path=pdf_path,
            notice_id=notice_ids[pdf_path],
            output_dir=args.output_dir,
            model=args.model,
            max_file_mb=args.max_file_mb,
            max_output_tokens=args.max_output_tokens,
            reasoning_effort=args.reasoning_effort,
            text_verbosity=args.text_verbosity,
            overwrite=args.overwrite,
            retries=args.retries,
            sleep_seconds=args.sleep,
            oag_metadata_row=matched_metadata_row,
            metadata_required=metadata_required,
        )
        append_csv_row(run_manifest_path, manifest_fields, row)

        if row["status"] not in {"success", "skipped_existing"}:
            append_csv_row(
                review_queue_path,
                review_fields,
                {
                    "notice_id": row["notice_id"],
                    "input_path": row["input_path"],
                    "output_path": row["output_path"],
                    "reason": row["error"] or row["status"],
                    "metadata_status": row.get("metadata_status", ""),
                    "model": row["model"],
                },
            )

    logging.info("Done. Results saved to %s", args.output_dir)
    logging.info("Run manifest: %s", run_manifest_path)
    logging.info("Review queue: %s", review_queue_path)
