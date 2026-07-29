#!/usr/bin/env python3
"""
hybrid_extraction_core.py

Purpose:
    Shared runner for hybrid breach extraction scripts. Hybrid runs use parser
    manifest metadata to send readable notices as Markdown text and OCR-flagged
    notices as direct PDF file inputs.

Security:
    Do not hardcode your API key in this script.
    Use OPENAI_API_KEY as an environment variable, or pass --api-key-file
    pointing to a plain text file that contains only the key.
"""

from __future__ import annotations

import argparse
import base64
import csv
import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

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
    clean_for_prompt,
    compact_json,
    find_project_root,
    get_attr_or_key,
    get_response_output_text,
    load_breach_notice_json_schema,
    load_prompt_template,
    parse_frontmatter,
    read_api_key,
    setup_logging,
    supports_reasoning_controls,
    supports_text_verbosity,
    validate_result_shape,
    write_json,
)


ROUTE_FILTERS = ("all", "markdown", "pdf")


@dataclass(frozen=True)
class HybridExtractionRunConfig:
    script_name: str
    description: str
    schema_filename: str
    prompt_filename: str
    default_manifest_csv: Path
    default_output_dir: Path
    log_filename: str
    response_schema_name: str = "breach_notice_hybrid"
    default_state: str = "Maryland"


@dataclass(frozen=True)
class ManifestRecord:
    notice_id: str
    source_pdf: str
    state: str
    pdf_path: Path
    markdown_path: Path
    needs_ocr: bool
    pdf_sha256: Optional[str]
    file_size_bytes: Optional[int]
    raw_row: Dict[str, str]

    @property
    def input_mode(self) -> str:
        return "pdf" if self.needs_ocr else "markdown"

    @property
    def hybrid_route_reason(self) -> str:
        return "needs_ocr_true_pdf" if self.needs_ocr else "needs_ocr_false_markdown"

    @property
    def input_path(self) -> Path:
        return self.pdf_path if self.needs_ocr else self.markdown_path


@dataclass(frozen=True)
class HybridExtractionInput:
    record: ManifestRecord
    metadata: Dict[str, Any]
    document_text: Optional[str] = None


BREACH_NOTICE_JSON_SCHEMA: Dict[str, Any] = {}
SCHEMA_PATH: Optional[Path] = None
PROMPT_PATH: Optional[Path] = None
RESPONSE_SCHEMA_NAME = "breach_notice_hybrid"
SYSTEM_PROMPT = ""
FIELD_GUIDANCE = ""
DEFAULT_PROMPT_STATE = "Maryland"


def parse_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    normalized = str(value or "").strip().lower()
    return normalized in {"true", "1", "yes", "y"}


def parse_int_or_none(value: Any) -> Optional[int]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return int(float(text))
    except ValueError:
        return None


def resolve_project_path(value: str, project_root: Path) -> Path:
    path = Path(value)
    return path if path.is_absolute() else project_root / path


def encode_pdf_for_input_file(pdf_path: Path) -> str:
    with pdf_path.open("rb") as f:
        base64_string = base64.b64encode(f.read()).decode("utf-8")
    return f"data:application/pdf;base64,{base64_string}"


def load_manifest_records(manifest_csv: Path, project_root: Path, default_state: str) -> List[ManifestRecord]:
    if not manifest_csv.exists():
        raise FileNotFoundError(
            f"Hybrid extraction requires parser manifest CSV: {manifest_csv}\n"
            "Run scripts/parse_breach_pdfs.py first to create data/interim/maryland/manifest.csv."
        )

    with manifest_csv.open("r", newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        required_columns = {"notice_id", "pdf_filename", "pdf_path", "markdown_path", "needs_ocr"}
        missing = required_columns - set(reader.fieldnames or [])
        if missing:
            raise ValueError(f"Manifest is missing required column(s): {sorted(missing)}")

        records: List[ManifestRecord] = []
        for row in reader:
            notice_id = (row.get("notice_id") or "").strip()
            if not notice_id:
                raise ValueError(f"Manifest row is missing notice_id: {row}")

            state = default_state
            manifest_state = (row.get("state") or "").strip()
            if manifest_state and manifest_state.upper() != "MD":
                state = manifest_state

            records.append(
                ManifestRecord(
                    notice_id=notice_id,
                    source_pdf=(row.get("pdf_filename") or "").strip(),
                    state=state,
                    pdf_path=resolve_project_path(row.get("pdf_path") or "", project_root),
                    markdown_path=resolve_project_path(row.get("markdown_path") or "", project_root),
                    needs_ocr=parse_bool(row.get("needs_ocr")),
                    pdf_sha256=(row.get("sha256") or "").strip() or None,
                    file_size_bytes=parse_int_or_none(row.get("file_size_bytes")),
                    raw_row=dict(row),
                )
            )

    return records


def filter_records(
    records: List[ManifestRecord],
    route_filter: str,
    notice_ids: Optional[List[str]],
    limit: Optional[int],
) -> List[ManifestRecord]:
    selected = records
    if route_filter == "markdown":
        selected = [record for record in selected if record.input_mode == "markdown"]
    elif route_filter == "pdf":
        selected = [record for record in selected if record.input_mode == "pdf"]

    if notice_ids:
        wanted = set(notice_ids)
        selected = [record for record in selected if record.notice_id in wanted]

    if limit is not None:
        selected = selected[:limit]

    return selected


def count_routes(records: Iterable[ManifestRecord]) -> Dict[str, int]:
    counts = {"markdown": 0, "pdf": 0}
    for record in records:
        counts[record.input_mode] += 1
    return counts


def configure_hybrid_extraction(config: HybridExtractionRunConfig) -> Tuple[Path, Path, Path]:
    global BREACH_NOTICE_JSON_SCHEMA
    global DEFAULT_PROMPT_STATE
    global FIELD_GUIDANCE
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
    DEFAULT_PROMPT_STATE = config.default_state

    # Reuse the existing local schema validator without changing the old file.
    text_core.BREACH_NOTICE_JSON_SCHEMA = BREACH_NOTICE_JSON_SCHEMA

    return project_root, schema_path, prompt_path


def build_markdown_metadata(record: ManifestRecord) -> Dict[str, Any]:
    return {
        "notice_id": record.notice_id,
        "source_pdf": record.source_pdf,
        "state": record.state,
        "raw_text_path": str(record.markdown_path),
        "hybrid_route_reason": record.hybrid_route_reason,
    }


def build_pdf_metadata(record: ManifestRecord) -> Dict[str, Any]:
    return {
        "notice_id": record.notice_id,
        "source_pdf": record.source_pdf,
        "state": record.state,
        "input_pdf_path": str(record.pdf_path),
        "pdf_sha256": record.pdf_sha256,
        "file_size_bytes": record.file_size_bytes,
        "hybrid_route_reason": record.hybrid_route_reason,
    }


def build_markdown_user_prompt(extraction_input: HybridExtractionInput, max_chars: int) -> Tuple[str, bool]:
    document_text = extraction_input.document_text or ""
    clean_text, was_truncated = clean_for_prompt(document_text, max_chars=max_chars)

    prompt = f"""Extract one JSON record from the breach notice below.

Document metadata:
{json.dumps(extraction_input.metadata, indent=2)}

{FIELD_GUIDANCE}

Return a JSON object matching the required schema exactly.

Use only the supplied notice/PDF text and the neutral metadata above as evidence. Do not use Maryland OAG website table fields or external sources.

Document text:
<document>
{clean_text}
</document>
"""
    return prompt, was_truncated


def build_pdf_user_instruction(extraction_input: HybridExtractionInput) -> str:
    return f"""Extract one JSON record from the attached breach notice PDF.

Document metadata:
{json.dumps(extraction_input.metadata, indent=2)}

{FIELD_GUIDANCE}

Return a JSON object matching the required schema exactly.

Use only the attached PDF and the neutral metadata above as evidence. Do not use Maryland OAG website table fields or external sources.
"""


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


def response_to_json(response: Any) -> Dict[str, Any]:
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


def build_text_options(model: str, text_verbosity: Optional[str]) -> Dict[str, Any]:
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
    return text_options


def call_openai_markdown(
    client: OpenAI,
    model: str,
    user_prompt: str,
    max_output_tokens: int,
    reasoning_effort: Optional[str],
    text_verbosity: Optional[str],
) -> Dict[str, Any]:
    request_options: Dict[str, Any] = {
        "model": model,
        "input": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
        "text": build_text_options(model, text_verbosity),
        "max_output_tokens": max_output_tokens,
    }
    if reasoning_effort and supports_reasoning_controls(model):
        request_options["reasoning"] = {"effort": reasoning_effort}

    return response_to_json(client.responses.create(**request_options))


def call_openai_pdf(
    client: OpenAI,
    model: str,
    user_instruction: str,
    pdf_path: Path,
    max_output_tokens: int,
    reasoning_effort: Optional[str],
    text_verbosity: Optional[str],
) -> Dict[str, Any]:
    request_options: Dict[str, Any] = {
        "model": model,
        "input": [
            {"role": "system", "content": SYSTEM_PROMPT},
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
        "text": build_text_options(model, text_verbosity),
        "max_output_tokens": max_output_tokens,
    }
    if reasoning_effort and supports_reasoning_controls(model):
        request_options["reasoning"] = {"effort": reasoning_effort}

    return response_to_json(client.responses.create(**request_options))


def normalize_hybrid_extraction_result(result: Dict[str, Any]) -> List[str]:
    """
    Keep Maryland benchmark hybrid extraction governed by the Maryland schema and
    prompt. The old markdown normalizer includes California-specific derivations.
    """
    return []


def check_record_inputs(record: ManifestRecord, max_file_mb: float) -> Optional[str]:
    if record.input_mode == "markdown":
        if not record.markdown_path.exists():
            return f"Markdown input does not exist: {record.markdown_path}"
        return None

    if not record.pdf_path.exists():
        return f"PDF input does not exist: {record.pdf_path}"

    max_bytes = int(max_file_mb * 1024 * 1024)
    file_size = record.pdf_path.stat().st_size
    if file_size > max_bytes:
        return f"PDF is {file_size} bytes, above --max-file-mb={max_file_mb}: {record.pdf_path}"
    return None


def build_hybrid_input(record: ManifestRecord, max_chars: int) -> Tuple[HybridExtractionInput, Optional[str], bool]:
    if record.input_mode == "pdf":
        extraction_input = HybridExtractionInput(
            record=record,
            metadata=build_pdf_metadata(record),
            document_text=None,
        )
        return extraction_input, build_pdf_user_instruction(extraction_input), False

    raw_text = record.markdown_path.read_text(encoding="utf-8", errors="replace")
    frontmatter, body = parse_frontmatter(raw_text)
    metadata = build_markdown_metadata(record)
    if frontmatter.get("source_pdf") and not metadata["source_pdf"]:
        metadata["source_pdf"] = frontmatter["source_pdf"]

    extraction_input = HybridExtractionInput(
        record=record,
        metadata=metadata,
        document_text=body,
    )
    prompt, was_truncated = build_markdown_user_prompt(extraction_input, max_chars=max_chars)
    return extraction_input, prompt, was_truncated


def process_one_record(
    client: OpenAI,
    record: ManifestRecord,
    output_dir: Path,
    model: str,
    max_chars: int,
    max_file_mb: float,
    max_output_tokens: int,
    reasoning_effort: Optional[str],
    text_verbosity: Optional[str],
    overwrite: bool,
    retries: int,
    sleep_seconds: float,
) -> Dict[str, Any]:
    out_path = output_dir / f"{record.notice_id}.json"

    if out_path.exists() and not overwrite:
        return {
            "notice_id": record.notice_id,
            "input_path": str(record.input_path),
            "output_path": str(out_path),
            "status": "skipped_existing",
            "error": "",
            "input_mode": record.input_mode,
            "hybrid_route_reason": record.hybrid_route_reason,
            "model": model,
        }

    input_error = check_record_inputs(record, max_file_mb=max_file_mb)
    if input_error:
        return {
            "notice_id": record.notice_id,
            "input_path": str(record.input_path),
            "output_path": str(out_path),
            "status": "failed",
            "error": input_error,
            "input_mode": record.input_mode,
            "hybrid_route_reason": record.hybrid_route_reason,
            "model": model,
        }

    _extraction_input, prompt_or_instruction, was_truncated = build_hybrid_input(record, max_chars=max_chars)
    last_error = ""

    for attempt in range(1, retries + 1):
        try:
            if record.input_mode == "pdf":
                result = call_openai_pdf(
                    client=client,
                    model=model,
                    user_instruction=prompt_or_instruction or "",
                    pdf_path=record.pdf_path,
                    max_output_tokens=max_output_tokens,
                    reasoning_effort=reasoning_effort,
                    text_verbosity=text_verbosity,
                )
            else:
                result = call_openai_markdown(
                    client=client,
                    model=model,
                    user_prompt=prompt_or_instruction or "",
                    max_output_tokens=max_output_tokens,
                    reasoning_effort=reasoning_effort,
                    text_verbosity=text_verbosity,
                )

            normalization_notes = normalize_hybrid_extraction_result(result)
            issues = validate_result_shape(result)
            output_payload = {
                "notice_id": record.notice_id,
                "input_mode": record.input_mode,
                "hybrid_route_reason": record.hybrid_route_reason,
                "input_markdown": str(record.markdown_path) if record.input_mode == "markdown" else None,
                "input_pdf": str(record.pdf_path) if record.input_mode == "pdf" else None,
                "source_pdf": record.source_pdf,
                "model": model,
                "created_utc": datetime.now(timezone.utc).isoformat(),
                "was_truncated": was_truncated,
                "validation_issues": issues,
                "normalization_notes": normalization_notes,
                "extracted": result,
            }
            write_json(out_path, output_payload)

            return {
                "notice_id": record.notice_id,
                "input_path": str(record.input_path),
                "output_path": str(out_path),
                "status": "success" if not issues else "success_with_validation_issues",
                "error": "; ".join(issues),
                "input_mode": record.input_mode,
                "hybrid_route_reason": record.hybrid_route_reason,
                "model": model,
            }

        except Exception as exc:
            last_error = repr(exc)
            logging.warning("Attempt %s/%s failed for %s: %s", attempt, retries, record.notice_id, last_error)
            if attempt < retries:
                wait = sleep_seconds * attempt
                time.sleep(wait)

    return {
        "notice_id": record.notice_id,
        "input_path": str(record.input_path),
        "output_path": str(out_path),
        "status": "failed",
        "error": last_error,
        "input_mode": record.input_mode,
        "hybrid_route_reason": record.hybrid_route_reason,
        "model": model,
    }


def print_dry_run(
    selected_records: List[ManifestRecord],
    all_counts: Dict[str, int],
    selected_counts: Dict[str, int],
    schema_path: Path,
    prompt_path: Path,
    output_dir: Path,
    max_chars: int,
    max_file_mb: float,
) -> None:
    print("DRY RUN. No API call made.")
    print(f"Selected records: {len(selected_records)}")
    print(f"All route counts: markdown={all_counts['markdown']}, pdf={all_counts['pdf']}")
    print(f"Selected route counts: markdown={selected_counts['markdown']}, pdf={selected_counts['pdf']}")
    print(f"Schema path: {schema_path}")
    print(f"Prompt path: {prompt_path}")
    print(f"Output directory: {output_dir}")
    print(f"Max chars: {max_chars}")
    print(f"Max file MB: {max_file_mb}")

    for route in ("markdown", "pdf"):
        record = next((item for item in selected_records if item.input_mode == route), None)
        if not record:
            print(f"\n--- FIRST {route.upper()} ROUTE ---\n")
            print("[No selected record for this route.]")
            continue

        print(f"\n--- FIRST {route.upper()} ROUTE ---\n")
        print(f"Notice ID: {record.notice_id}")
        print(f"Input path: {record.input_path}")
        print(f"Route reason: {record.hybrid_route_reason}")
        input_error = check_record_inputs(record, max_file_mb=max_file_mb)
        if input_error:
            print(f"Input check: {input_error}")
            continue

        extraction_input, prompt_or_instruction, was_truncated = build_hybrid_input(record, max_chars=max_chars)
        print("\nMetadata:")
        print(json.dumps(extraction_input.metadata, indent=2))
        if route == "markdown":
            print(f"\nPrompt truncated: {was_truncated}")
            print("\nUser prompt preview:")
        else:
            print("\nUser instruction preview:")
        preview = (prompt_or_instruction or "")[:5000]
        print(preview)
        if prompt_or_instruction and len(prompt_or_instruction) > 5000:
            print("\n[Prompt preview cut off after 5000 characters.]")
        if route == "pdf":
            print("\n[Base64 PDF content omitted from dry run.]")


def run_hybrid_extraction(config: HybridExtractionRunConfig) -> None:
    parser = argparse.ArgumentParser(description=config.description, prog=config.script_name)
    parser.add_argument(
        "--manifest-csv",
        type=Path,
        default=config.default_manifest_csv,
        help=f"Parser manifest CSV. Default: {config.default_manifest_csv}",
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
    parser.add_argument("--limit", type=int, default=None, help="Only process the first N selected records.")
    parser.add_argument("--overwrite", action="store_true", help="Overwrite existing JSON outputs.")
    parser.add_argument("--route-filter", choices=ROUTE_FILTERS, default="all", help="Limit records by hybrid route.")
    parser.add_argument("--notice-id", action="append", default=None, help="Only process this notice_id. Repeatable.")
    parser.add_argument("--max-chars", type=int, default=70000, help="Max input characters for markdown-route documents. Use 0 for no truncation.")
    parser.add_argument("--max-file-mb", type=float, default=50.0, help="Maximum PDF size per request in MB. Default: 50.")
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
    parser.add_argument("--dry-run", action="store_true", help="Do not call API; print route and prompt previews.")
    args = parser.parse_args()

    project_root, schema_path, prompt_path = configure_hybrid_extraction(config)
    manifest_csv = resolve_project_path(str(args.manifest_csv), project_root)

    all_records = load_manifest_records(manifest_csv, project_root, default_state=config.default_state)
    selected_records = filter_records(
        all_records,
        route_filter=args.route_filter,
        notice_ids=args.notice_id,
        limit=args.limit,
    )

    if not selected_records:
        logging.warning("No records selected from %s", manifest_csv)
        return

    all_counts = count_routes(all_records)
    selected_counts = count_routes(selected_records)

    if args.dry_run:
        print_dry_run(
            selected_records=selected_records,
            all_counts=all_counts,
            selected_counts=selected_counts,
            schema_path=schema_path,
            prompt_path=prompt_path,
            output_dir=args.output_dir,
            max_chars=args.max_chars,
            max_file_mb=args.max_file_mb,
        )
        return

    args.output_dir.mkdir(parents=True, exist_ok=True)
    logs_dir = args.output_dir / "logs"
    setup_logging(logs_dir / config.log_filename)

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
        "hybrid_route_reason",
        "model",
    ]

    review_fields = [
        "notice_id",
        "input_path",
        "output_path",
        "reason",
        "input_mode",
        "hybrid_route_reason",
        "model",
    ]

    logging.info("Processing %s hybrid records with model=%s", len(selected_records), args.model)
    logging.info("All route counts: markdown=%s pdf=%s", all_counts["markdown"], all_counts["pdf"])
    logging.info("Selected route counts: markdown=%s pdf=%s", selected_counts["markdown"], selected_counts["pdf"])
    logging.info("Route filter: %s", args.route_filter)
    logging.info("Schema path: %s", schema_path)
    logging.info("Prompt path: %s", prompt_path)
    logging.info("Output directory: %s", args.output_dir)

    for i, record in enumerate(selected_records, start=1):
        logging.info("[%s/%s] Processing %s via %s", i, len(selected_records), record.notice_id, record.input_mode)
        row = process_one_record(
            client=client,
            record=record,
            output_dir=args.output_dir,
            model=args.model,
            max_chars=args.max_chars,
            max_file_mb=args.max_file_mb,
            max_output_tokens=args.max_output_tokens,
            reasoning_effort=args.reasoning_effort,
            text_verbosity=args.text_verbosity,
            overwrite=args.overwrite,
            retries=args.retries,
            sleep_seconds=args.sleep,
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
                    "input_mode": row["input_mode"],
                    "hybrid_route_reason": row["hybrid_route_reason"],
                    "model": row["model"],
                },
            )

    logging.info("Done. Results saved to %s", args.output_dir)
    logging.info("Run manifest: %s", run_manifest_path)
    logging.info("Review queue: %s", review_queue_path)
