#!/usr/bin/env python3
"""
Run Qwen over combined Hawaii PDF-to-Markdown outputs.

This extraction path reads a combined manifest that can include native PyMuPDF
Markdown and model-transcribed OCR Markdown.
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import unquote, urlparse


DEFAULT_MODEL = "Qwen/Qwen3.5-9B"
DEFAULT_INPUT_MANIFEST = Path("/users/e/v/evsu1/data/interim/hawaii_qwen_ocr_markdown/combined_native_and_ocr_manifest.csv")
DEFAULT_OUTPUT_DIR = Path("/users/e/v/evsu1/data/processed2/hawaii/local_qwen_json_md_combined")
DEFAULT_METADATA_CSV = Path("/users/e/v/evsu1/data/hawaii/metadata/hi_completed_pdf_downloads.csv")
DEFAULT_SCHEMA_PATH = Path(__file__).resolve().with_name("test_schema_hi.json")
DEFAULT_PROMPT_PATH = Path(__file__).resolve().with_name("breach_extraction_prompt_hi_enriched_pdf.md")


MANIFEST_FIELDS = [
    "notice_id",
    "input_markdown",
    "output_path",
    "status",
    "error",
    "markdown_source",
    "text_length",
    "needs_ocr",
    "model",
    "finish_reason",
    "prompt_tokens",
    "output_tokens",
]

REVIEW_FIELDS = [
    "notice_id",
    "input_markdown",
    "output_path",
    "reason",
    "model",
]


@dataclass(frozen=True)
class PromptTemplate:
    system_prompt: str
    field_guidance: str


@dataclass(frozen=True)
class PromptWorkItem:
    row: Dict[str, str]
    markdown_path: Path
    output_path: Path
    prompt: str
    prompt_tokens: int
    markdown_was_truncated: bool


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def truthy(value: Any) -> bool:
    return str(value).strip().lower() in {"1", "true", "t", "yes", "y"}


def setup_logging(log_path: Path, level: str) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.FileHandler(log_path, encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
    )


def append_csv_row(path: Path, fieldnames: List[str], row: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_header = not path.exists() or path.stat().st_size == 0
    with path.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        if write_header:
            writer.writeheader()
        clean_row: Dict[str, Any] = {}
        for field in fieldnames:
            value = row.get(field, "")
            if isinstance(value, (list, dict)):
                clean_row[field] = json.dumps(value, ensure_ascii=False)
            else:
                clean_row[field] = value
        writer.writerow(clean_row)


def write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def read_csv_rows(path: Path) -> List[Dict[str, str]]:
    if not path.exists():
        raise FileNotFoundError(f"CSV does not exist: {path}")
    with path.open("r", newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def load_schema(path: Path) -> Dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(f"Schema file does not exist: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def load_prompt_template(path: Path) -> PromptTemplate:
    if not path.exists():
        raise FileNotFoundError(f"Prompt file does not exist: {path}")
    prompt_text = path.read_text(encoding="utf-8")
    system_heading = re.search(r"^##\s+System Prompt\s*$", prompt_text, flags=re.MULTILINE)
    if not system_heading:
        raise ValueError(f"Prompt file must contain a '## System Prompt' heading: {path}")

    after_heading = prompt_text[system_heading.end() :].lstrip()
    next_heading = re.search(r"^##\s+", after_heading, flags=re.MULTILINE)
    if next_heading:
        system_prompt = after_heading[: next_heading.start()].strip()
        field_guidance = after_heading[next_heading.start() :].strip()
    else:
        system_prompt = after_heading.strip()
        field_guidance = ""

    system_prompt = system_prompt.replace("attached PDF", "supplied Markdown text extracted from the PDF")
    system_prompt += (
        "\n\nIn this local Qwen run, you are not receiving PDF bytes. "
        "Use the supplied Markdown text and metadata as the only evidence. "
        "Return only one JSON object matching the required schema."
    )
    return PromptTemplate(system_prompt=system_prompt, field_guidance=field_guidance)


def resolve_path(raw_path: str, base_dirs: Iterable[Path]) -> Path:
    path = Path(raw_path)
    if path.is_absolute():
        return path
    candidates = [Path.cwd() / path, *[base / path for base in base_dirs]]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return path


def table_value(row: Dict[str, str], *keys: str) -> Optional[str]:
    for key in keys:
        value = row.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return None


def path_name_from_any_platform(value: str) -> str:
    path_name = Path(value).name
    windows_name = PureWindowsPath(value).name
    return windows_name if len(windows_name) < len(path_name) else path_name


def normalize_oag_table_metadata(row: Optional[Dict[str, str]]) -> Optional[Dict[str, Optional[str]]]:
    if not row:
        return None
    return {
        "date_notified": table_value(row, "date_notified", "Date Notified"),
        "case_number": table_value(row, "case_number", "Case Number"),
        "breached_entity_name": table_value(row, "breached_entity_name", "Breached Entity Name"),
        "breach_type": table_value(row, "breach_type", "Breach Type"),
        "hawaii_residents_impacted": table_value(
            row,
            "hawaii_residents_impacted",
            "Hawaii Residents Impacted",
            "affected_hawaii_residents",
        ),
        "pdf_url": table_value(row, "pdf_url", "PDF URL"),
        "row_text": table_value(row, "row_text", "Row Text"),
    }


def case_numbers_from_text(value: str) -> List[str]:
    return [match.lower() for match in re.findall(r"\b\d{4}-\d{4}\b", value or "")]


def metadata_lookup_keys(row: Dict[str, str]) -> List[str]:
    keys: List[str] = []
    for source_key in ("local_pdf_path", "pdf_path", "input_pdf_path"):
        value = row.get(source_key)
        if value:
            keys.append(path_name_from_any_platform(value).lower())
            keys.extend(case_numbers_from_text(value))

    pdf_url = row.get("pdf_url")
    if pdf_url:
        keys.append(Path(unquote(urlparse(pdf_url).path)).name.lower())
        keys.extend(case_numbers_from_text(pdf_url))

    case_number = row.get("case_number")
    if case_number:
        keys.append(case_number.lower())

    return [key for key in dict.fromkeys(keys) if key]


def load_oag_metadata_lookup(metadata_csv: Optional[Path]) -> Dict[str, Dict[str, str]]:
    if metadata_csv is None or not metadata_csv.exists():
        return {}
    lookup: Dict[str, Dict[str, str]] = {}
    with metadata_csv.open("r", newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for row in reader:
            for key in metadata_lookup_keys(row):
                lookup[key] = dict(row)
    return lookup


def match_oag_metadata(row: Dict[str, str], lookup: Dict[str, Dict[str, str]]) -> Optional[Dict[str, str]]:
    for key in ("pdf_path", "source_pdf", "pdf_filename"):
        value = row.get(key)
        if value:
            matched = lookup.get(path_name_from_any_platform(value).lower())
            if matched is not None:
                return matched
            for case_number in case_numbers_from_text(value):
                matched = lookup.get(case_number)
                if matched is not None:
                    return matched
    return None


def select_native_markdown_rows(
    rows: List[Dict[str, str]],
    min_text_chars: int,
    base_dirs: Iterable[Path],
) -> List[Tuple[Dict[str, str], Path]]:
    selected: List[Tuple[Dict[str, str], Path]] = []
    for row in rows:
        if row.get("parse_status") != "success":
            continue
        if truthy(row.get("needs_ocr")):
            continue
        text_length = int(float(row.get("text_length") or 0))
        if text_length < min_text_chars:
            continue
        markdown_path_raw = row.get("markdown_path", "")
        if not markdown_path_raw:
            continue
        markdown_path = resolve_path(markdown_path_raw, base_dirs)
        if not markdown_path.exists() or markdown_path.stat().st_size == 0:
            continue
        selected.append((row, markdown_path))
    return selected


def build_metadata_for_prompt(
    row: Dict[str, str],
    markdown_path: Path,
    oag_table: Optional[Dict[str, Optional[str]]],
) -> Dict[str, Any]:
    pdf_metadata = {
        "notice_id": row.get("notice_id"),
        "source_pdf": row.get("pdf_filename") or Path(row.get("pdf_path", "")).name,
        "source_pdf_path": row.get("pdf_path"),
        "markdown_path": str(markdown_path),
        "state": row.get("state") or "HI",
        "pdf_sha256": row.get("sha256"),
        "file_size_bytes": row.get("file_size_bytes"),
        "text_length": row.get("text_length"),
        "num_pages": row.get("num_pages"),
        "needs_ocr": row.get("needs_ocr"),
    }
    if oag_table is None:
        return {"pdf_metadata": pdf_metadata}
    return {"pdf_metadata": pdf_metadata, "hawaii_ag_table": oag_table}


def format_chat_prompt(tokenizer: Any, messages: List[Dict[str, str]]) -> str:
    return tokenizer.apply_chat_template(
        messages,
        tokenize=False,
        add_generation_prompt=True,
        enable_thinking=False,
    )


def build_messages(
    prompt_template: PromptTemplate,
    schema: Dict[str, Any],
    metadata: Dict[str, Any],
    markdown_text: str,
) -> List[Dict[str, str]]:
    user_content = f"""Extract one JSON record from the supplied Hawaii breach notice Markdown text.

Document metadata:
{json.dumps(metadata, ensure_ascii=False, indent=2)}

Required JSON schema:
{json.dumps(schema, ensure_ascii=False)}

{prompt_template.field_guidance}

Markdown notice text:
```markdown
{markdown_text}
```

Return only one valid JSON object matching the required schema exactly.
The first character of your response must be "{{" and the last character must be "}}".
Do not output explanations, commentary, markdown fences, reasoning, a thinking process, or bullet points.
"""
    return [
        {"role": "system", "content": prompt_template.system_prompt},
        {"role": "user", "content": user_content},
    ]


def count_prompt_tokens(tokenizer: Any, prompt: str) -> int:
    tokenized = tokenizer(prompt, add_special_tokens=False)
    return len(tokenized.get("input_ids", []))


def build_prompt_fit_to_context(
    tokenizer: Any,
    prompt_template: PromptTemplate,
    schema: Dict[str, Any],
    metadata: Dict[str, Any],
    markdown_text: str,
    max_model_len: int,
    max_output_tokens: int,
) -> Tuple[str, int, bool]:
    budget = max(max_model_len - max_output_tokens - 128, 1024)
    original_length = len(markdown_text)
    working_text = markdown_text
    was_truncated = False

    for _attempt in range(8):
        messages = build_messages(prompt_template, schema, metadata, working_text)
        prompt = format_chat_prompt(tokenizer, messages)
        prompt_tokens = count_prompt_tokens(tokenizer, prompt)
        if prompt_tokens <= budget:
            return prompt, prompt_tokens, was_truncated

        was_truncated = True
        ratio = max(min(budget / max(prompt_tokens, 1), 0.90), 0.10)
        new_length = max(int(len(working_text) * ratio * 0.88), 1000)
        if new_length >= len(working_text):
            new_length = max(len(working_text) - 1000, 1000)
        working_text = (
            markdown_text[:new_length]
            + f"\n\n[TRUNCATED_BY_RUN_QWEN_MD: original_chars={original_length}; kept_chars={new_length}]"
        )

    messages = build_messages(prompt_template, schema, metadata, working_text[:1000])
    prompt = format_chat_prompt(tokenizer, messages)
    return prompt, count_prompt_tokens(tokenizer, prompt), True


def clean_json_object(text: str) -> str:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].strip().startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()

    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and start <= end:
        return cleaned[start : end + 1]
    return cleaned


def is_valid_date_value(value: Any) -> bool:
    if value is None:
        return True
    if not isinstance(value, str):
        return False
    return bool(re.fullmatch(r"\d{4}(-\d{2}(-\d{2})?)?", value))


def validate_result_shape(result: Any, schema: Dict[str, Any]) -> List[str]:
    issues: List[str] = []
    if not isinstance(result, dict):
        return ["result_not_object"]

    required_top = set(schema.get("required", []))
    missing_top = required_top - set(result.keys())
    extra_top = set(result.keys()) - required_top
    if missing_top:
        issues.append(f"missing_top_fields={sorted(missing_top)}")
    if extra_top:
        issues.append(f"extra_top_fields={sorted(extra_top)}")

    for top_field, spec in schema.get("properties", {}).items():
        if top_field not in result:
            continue
        if not isinstance(result[top_field], dict):
            issues.append(f"{top_field}_not_object")
            continue
        expected = set(spec.get("required", []))
        actual = set(result[top_field].keys())
        missing = expected - actual
        extra = actual - expected
        if missing:
            issues.append(f"{top_field}_missing={sorted(missing)}")
        if extra:
            issues.append(f"{top_field}_extra={sorted(extra)}")

    for path in (("affected_individuals", "total"), ("affected_individuals", "state_residents")):
        value = result.get(path[0], {}).get(path[1]) if isinstance(result.get(path[0]), dict) else None
        if value is not None and not isinstance(value, int):
            issues.append(f"{'.'.join(path)}_not_integer_or_null")

    for field in ("breach_start_date", "breach_end_date", "discovery_date", "notice_date", "reported_date"):
        dates = result.get("dates", {})
        value = dates.get(field) if isinstance(dates, dict) else None
        if not is_valid_date_value(value):
            issues.append(f"dates.{field}_bad_date_format")

    return issues


def parse_model_json(raw_text: str) -> Tuple[Optional[Dict[str, Any]], List[str], str]:
    cleaned = clean_json_object(raw_text)
    notes: List[str] = []
    try:
        parsed = json.loads(cleaned)
    except Exception:
        return None, notes, cleaned

    if isinstance(parsed, dict) and isinstance(parsed.get("extracted"), dict):
        schema_like_keys = {
            "entities",
            "dates",
            "affected_individuals",
            "incident",
            "data_types_exposed",
            "information_compromised",
            "remediation_actions",
            "remediation_flags",
            "severity_flags",
            "quality_control",
        }
        if not schema_like_keys.intersection(parsed.keys()):
            notes.append("unwrapped_extracted")
            parsed = parsed["extracted"]

    return parsed if isinstance(parsed, dict) else None, notes, cleaned


def output_token_count(completion: Any) -> int:
    token_ids = getattr(completion, "token_ids", None)
    if token_ids is None:
        return 0
    return len(token_ids)


def process_completion(
    item: PromptWorkItem,
    raw_text: str,
    finish_reason: str,
    output_tokens: int,
    schema: Dict[str, Any],
    model: str,
    output_dir: Path,
    oag_table: Optional[Dict[str, Optional[str]]],
) -> Dict[str, Any]:
    notice_id = item.row.get("notice_id") or item.markdown_path.stem
    raw_outputs_dir = output_dir / "raw_outputs"
    extracted, normalization_notes, cleaned_json = parse_model_json(raw_text)

    validation_issues: List[str] = []
    status = "success"
    error = ""
    if extracted is None:
        status = "failed_json_parse"
        error = "json_parse_failed"
        raw_outputs_dir.mkdir(parents=True, exist_ok=True)
        (raw_outputs_dir / f"{notice_id}.txt").write_text(raw_text, encoding="utf-8")
        extracted = {}
    else:
        validation_issues = validate_result_shape(extracted, schema)
        if validation_issues:
            status = "success_with_validation_issues"
            error = "; ".join(validation_issues)

    if finish_reason == "length":
        validation_issues.append("finish_reason_length")
        status = "failed_truncated" if status == "success" else status
        error = (error + "; " if error else "") + "finish_reason_length"
        raw_outputs_dir.mkdir(parents=True, exist_ok=True)
        (raw_outputs_dir / f"{notice_id}.txt").write_text(raw_text, encoding="utf-8")

    if item.markdown_was_truncated:
        normalization_notes.append("markdown_truncated_to_fit_context")

    markdown_source = item.row.get("markdown_source") or "unknown"
    payload: Dict[str, Any] = {
        "notice_id": notice_id,
        "input_mode": "markdown",
        "markdown_source": markdown_source,
        "input_markdown": str(item.markdown_path),
        "source_pdf": item.row.get("pdf_filename") or Path(item.row.get("pdf_path", "")).name,
        "source_pdf_path": item.row.get("pdf_path"),
        "model": model,
        "created_utc": now_utc(),
        "validation_issues": validation_issues,
        "normalization_notes": normalization_notes,
        "finish_reason": finish_reason,
        "prompt_tokens": item.prompt_tokens,
        "output_tokens": output_tokens,
        "extracted": extracted,
    }
    if oag_table is not None:
        payload["hawaii_ag_table"] = oag_table
    if status == "failed_json_parse":
        payload["cleaned_json_candidate"] = cleaned_json

    write_json(item.output_path, payload)
    return {
        "notice_id": notice_id,
        "input_markdown": str(item.markdown_path),
        "output_path": str(item.output_path),
        "status": status,
        "error": error,
        "markdown_source": markdown_source,
        "text_length": item.row.get("text_length") or item.row.get("output_text_length"),
        "needs_ocr": item.row.get("needs_ocr"),
        "model": model,
        "finish_reason": finish_reason,
        "prompt_tokens": item.prompt_tokens,
        "output_tokens": output_tokens,
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run Qwen extraction on combined Hawaii Markdown.")
    parser.add_argument("--input-manifest", type=Path, default=DEFAULT_INPUT_MANIFEST)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--schema-path", type=Path, default=DEFAULT_SCHEMA_PATH)
    parser.add_argument("--prompt-path", type=Path, default=DEFAULT_PROMPT_PATH)
    parser.add_argument("--metadata-csv", type=Path, default=DEFAULT_METADATA_CSV)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--batch-size", type=int, default=2)
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--min-text-chars", type=int, default=500)
    parser.add_argument("--max-model-len", type=int, default=32768)
    parser.add_argument("--max-output-tokens", type=int, default=6144)
    parser.add_argument("--gpu-memory-utilization", type=float, default=0.90)
    parser.add_argument("--dtype", default="bfloat16")
    parser.add_argument("--no-oag-metadata", action="store_true")
    parser.add_argument("--log-level", default="INFO")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    output_dir: Path = args.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    setup_logging(output_dir / "logs" / "run_qwen_md.log", args.log_level)

    try:
        from vllm import LLM, SamplingParams
    except ImportError as exc:
        raise SystemExit("Missing dependency: vllm. Run this inside the local LLM environment.") from exc

    schema = load_schema(args.schema_path)
    prompt_template = load_prompt_template(args.prompt_path)
    manifest_rows = read_csv_rows(args.input_manifest)
    base_dirs = [Path("/users/e/v/evsu1"), args.input_manifest.parent]
    selected = select_native_markdown_rows(manifest_rows, args.min_text_chars, base_dirs)
    if args.limit is not None:
        selected = selected[: args.limit]

    metadata_lookup: Dict[str, Dict[str, str]] = {}
    if not args.no_oag_metadata:
        metadata_lookup = load_oag_metadata_lookup(args.metadata_csv)

    logging.info("Input manifest: %s", args.input_manifest)
    logging.info("Rows in manifest: %d", len(manifest_rows))
    logging.info("Selected combined Markdown rows: %d", len(selected))
    logging.info("Output directory: %s", output_dir)
    logging.info("Model: %s", args.model)
    logging.info("Batch size: %d", args.batch_size)
    logging.info("Max model len: %d", args.max_model_len)
    logging.info("Max output tokens: %d", args.max_output_tokens)
    logging.info("Table metadata rows loaded: %d", len(metadata_lookup))

    if not selected:
        logging.warning("No combined Markdown rows selected.")
        return 0

    llm = LLM(
        model=args.model,
        dtype=args.dtype,
        max_model_len=args.max_model_len,
        gpu_memory_utilization=args.gpu_memory_utilization,
    )
    tokenizer = llm.get_tokenizer()
    sampling_params = SamplingParams(
        temperature=0.0,
        max_tokens=args.max_output_tokens,
    )

    manifest_path = output_dir / "extraction_manifest.csv"
    review_queue_path = output_dir / "review_queue.csv"

    for batch_start in range(0, len(selected), max(args.batch_size, 1)):
        batch_rows = selected[batch_start : batch_start + max(args.batch_size, 1)]
        work_items: List[PromptWorkItem] = []
        oag_tables: List[Optional[Dict[str, Optional[str]]]] = []

        for row, markdown_path in batch_rows:
            notice_id = row.get("notice_id") or markdown_path.stem
            output_path = output_dir / f"{notice_id}.json"
            if output_path.exists() and not args.overwrite:
                append_csv_row(
                    manifest_path,
                    MANIFEST_FIELDS,
                    {
                        "notice_id": notice_id,
                        "input_markdown": str(markdown_path),
                        "output_path": str(output_path),
                        "status": "skipped_existing",
                        "error": "",
                        "markdown_source": row.get("markdown_source") or "unknown",
                        "text_length": row.get("text_length") or row.get("output_text_length"),
                        "needs_ocr": row.get("needs_ocr"),
                        "model": args.model,
                    },
                )
                continue

            markdown_text = markdown_path.read_text(encoding="utf-8", errors="replace")
            oag_table = normalize_oag_table_metadata(match_oag_metadata(row, metadata_lookup))
            metadata = build_metadata_for_prompt(row, markdown_path, oag_table)
            prompt, prompt_tokens, was_truncated = build_prompt_fit_to_context(
                tokenizer=tokenizer,
                prompt_template=prompt_template,
                schema=schema,
                metadata=metadata,
                markdown_text=markdown_text,
                max_model_len=args.max_model_len,
                max_output_tokens=args.max_output_tokens,
            )
            work_items.append(
                PromptWorkItem(
                    row=row,
                    markdown_path=markdown_path,
                    output_path=output_path,
                    prompt=prompt,
                    prompt_tokens=prompt_tokens,
                    markdown_was_truncated=was_truncated,
                )
            )
            oag_tables.append(oag_table)

        if not work_items:
            continue

        logging.info(
            "Generating batch %d-%d of %d",
            batch_start + 1,
            batch_start + len(work_items),
            len(selected),
        )
        try:
            outputs = llm.generate([item.prompt for item in work_items], sampling_params)
        except Exception as exc:
            logging.exception("vLLM generation failed for batch starting at %d", batch_start + 1)
            for item in work_items:
                row = {
                    "notice_id": item.row.get("notice_id") or item.markdown_path.stem,
                    "input_markdown": str(item.markdown_path),
                    "output_path": str(item.output_path),
                    "status": "failed_llm_call",
                    "error": repr(exc),
                    "markdown_source": item.row.get("markdown_source") or "unknown",
                    "text_length": item.row.get("text_length") or item.row.get("output_text_length"),
                    "needs_ocr": item.row.get("needs_ocr"),
                    "model": args.model,
                    "prompt_tokens": item.prompt_tokens,
                }
                append_csv_row(manifest_path, MANIFEST_FIELDS, row)
                append_csv_row(
                    review_queue_path,
                    REVIEW_FIELDS,
                    {
                        "notice_id": row["notice_id"],
                        "input_markdown": row["input_markdown"],
                        "output_path": row["output_path"],
                        "reason": row["error"],
                        "model": args.model,
                    },
                )
            continue

        for item, oag_table, request_output in zip(work_items, oag_tables, outputs):
            completion = request_output.outputs[0]
            finish_reason = str(getattr(completion, "finish_reason", "") or "")
            raw_text = completion.text
            output_tokens = output_token_count(completion)
            manifest_row = process_completion(
                item=item,
                raw_text=raw_text,
                finish_reason=finish_reason,
                output_tokens=output_tokens,
                schema=schema,
                model=args.model,
                output_dir=output_dir,
                oag_table=oag_table,
            )
            append_csv_row(manifest_path, MANIFEST_FIELDS, manifest_row)
            if manifest_row["status"] not in {"success", "skipped_existing"}:
                append_csv_row(
                    review_queue_path,
                    REVIEW_FIELDS,
                    {
                        "notice_id": manifest_row["notice_id"],
                        "input_markdown": manifest_row["input_markdown"],
                        "output_path": manifest_row["output_path"],
                        "reason": manifest_row["error"] or manifest_row["status"],
                        "model": args.model,
                    },
                )

    logging.info("Done. Results saved to %s", output_dir)
    logging.info("Manifest: %s", manifest_path)
    logging.info("Review queue: %s", review_queue_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
