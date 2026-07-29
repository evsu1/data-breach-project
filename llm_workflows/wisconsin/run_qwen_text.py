#!/usr/bin/env python3
"""Run Qwen structured extraction over Wisconsin DATCP breach text files."""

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


DEFAULT_MODEL = "Qwen/Qwen3.5-9B"
DEFAULT_INPUT_MANIFEST = Path("/users/e/v/evsu1/data/interim/wisconsin/wi_breach_text_manifest.csv")
DEFAULT_RECORD_LINKS_CSV = Path("/users/e/v/evsu1/data/wisconsin/metadata/wi_record_links.csv")
DEFAULT_OUTPUT_DIR = Path("/users/e/v/evsu1/data/processed2/wisconsin/qwen_json")
DEFAULT_SCHEMA_PATH = Path(__file__).resolve().with_name("test_schema_wi.json")
DEFAULT_PROMPT_PATH = Path(__file__).resolve().with_name("breach_extraction_prompt_wi_enriched_text.md")


MANIFEST_FIELDS = [
    "notice_id",
    "input_text",
    "output_path",
    "status",
    "error",
    "text_source",
    "text_length",
    "link_count",
    "model",
    "finish_reason",
    "prompt_tokens",
    "output_tokens",
]

REVIEW_FIELDS = [
    "notice_id",
    "input_text",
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
    text_path: Path
    output_path: Path
    prompt: str
    prompt_tokens: int
    text_was_truncated: bool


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
            clean_row[field] = json.dumps(value, ensure_ascii=False) if isinstance(value, (list, dict)) else value
        writer.writerow(clean_row)


def write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def read_csv_rows(path: Path) -> List[Dict[str, str]]:
    if not path.exists():
        raise FileNotFoundError(f"CSV does not exist: {path}")
    with path.open("r", newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def path_name_from_any_platform(value: str) -> str:
    raw = str(value or "").strip()
    if "\\" in raw:
        return PureWindowsPath(raw).name
    return Path(raw).name


def normalized_path_string(value: str) -> str:
    return str(value or "").strip().replace("\\", "/")


def resolve_path(raw_path: str, base_dirs: Iterable[Path]) -> Path:
    raw = normalized_path_string(raw_path)
    if not raw:
        return Path("")
    path = Path(raw)
    if path.is_absolute() and path.exists():
        return path
    candidates = [path]
    for base_dir in base_dirs:
        candidates.append(base_dir / raw)
        if raw.startswith("data/"):
            candidates.append(base_dir / raw)
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return candidates[-1]


def load_schema(path: Path) -> Dict[str, Any]:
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
    return PromptTemplate(system_prompt=system_prompt, field_guidance=field_guidance)


def load_record_links(path: Path) -> Dict[str, List[Dict[str, str]]]:
    if not path.exists():
        return {}
    grouped: Dict[str, List[Dict[str, str]]] = {}
    for row in read_csv_rows(path):
        record_id = row.get("record_id", "")
        if record_id:
            grouped.setdefault(record_id, []).append(
                {
                    "link_text": row.get("link_text", ""),
                    "url": row.get("url", ""),
                    "context_text": row.get("context_text", ""),
                }
            )
    return grouped


def select_text_rows(
    rows: List[Dict[str, str]],
    min_text_chars: int,
    base_dirs: Iterable[Path],
) -> List[Tuple[Dict[str, str], Path]]:
    selected: List[Tuple[Dict[str, str], Path]] = []
    for row in rows:
        text_length = int(float(row.get("text_length") or 0))
        if text_length < min_text_chars:
            continue
        text_path_raw = row.get("text_path", "")
        if not text_path_raw:
            continue
        text_path = resolve_path(text_path_raw, base_dirs)
        if not text_path.exists() or text_path.stat().st_size == 0:
            continue
        selected.append((row, text_path))
    return selected


def build_metadata_for_prompt(row: Dict[str, str], text_path: Path, record_links: List[Dict[str, str]]) -> Dict[str, Any]:
    text_metadata = {
        "record_id": row.get("record_id"),
        "source_page": row.get("source_page"),
        "source_url": row.get("source_url"),
        "year_heading": row.get("year_heading"),
        "month_heading": row.get("month_heading"),
        "text_path": str(text_path),
        "text_length": row.get("text_length"),
        "link_count": row.get("link_count"),
        "state": row.get("state") or "WI",
    }
    wisconsin_record = {
        "company_name": row.get("company_name"),
        "date_public_notified": row.get("date_public_notified"),
        "year_heading": row.get("year_heading"),
        "month_heading": row.get("month_heading"),
        "source_page": row.get("source_page"),
        "source_url": row.get("source_url"),
        "record_links": record_links,
    }
    return {"text_metadata": text_metadata, "wisconsin_datcp_record": wisconsin_record}


def build_messages(
    prompt_template: PromptTemplate,
    schema: Dict[str, Any],
    metadata: Dict[str, Any],
    text: str,
) -> List[Dict[str, str]]:
    schema_json = json.dumps(schema, ensure_ascii=False, indent=2)
    metadata_json = json.dumps(metadata, ensure_ascii=False, indent=2)
    user_content = (
        f"{prompt_template.field_guidance}\n\n"
        "## Required JSON Schema\n\n"
        f"```json\n{schema_json}\n```\n\n"
        "## Supplied Metadata\n\n"
        f"```json\n{metadata_json}\n```\n\n"
        "## Wisconsin Breach Text\n\n"
        f"{text}\n\n"
        "Return only one valid JSON object matching the schema. "
        "The first character must be `{` and the last character must be `}`."
    )
    return [
        {"role": "system", "content": prompt_template.system_prompt},
        {"role": "user", "content": user_content},
    ]


def apply_chat_template(tokenizer: Any, messages: List[Dict[str, str]], **kwargs: Any) -> Any:
    try:
        return tokenizer.apply_chat_template(messages, **kwargs, enable_thinking=False)
    except TypeError:
        return tokenizer.apply_chat_template(messages, **kwargs)


def count_prompt_tokens(tokenizer: Any, messages: List[Dict[str, str]]) -> int:
    tokenized = apply_chat_template(tokenizer, messages, return_tensors=None, add_generation_prompt=True)
    if isinstance(tokenized, list):
        return len(tokenized)
    return len(tokenizer.encode(str(tokenized)))


def build_prompt_fit_to_context(
    tokenizer: Any,
    prompt_template: PromptTemplate,
    schema: Dict[str, Any],
    metadata: Dict[str, Any],
    text: str,
    max_model_len: int,
    max_output_tokens: int,
) -> Tuple[str, int, bool]:
    budget = max(max_model_len - max_output_tokens - 128, 1024)
    original_length = len(text)
    working_text = text
    was_truncated = False
    for _attempt in range(8):
        messages = build_messages(prompt_template, schema, metadata, working_text)
        prompt_tokens = count_prompt_tokens(tokenizer, messages)
        if prompt_tokens <= budget:
            prompt = apply_chat_template(tokenizer, messages, tokenize=False, add_generation_prompt=True)
            return str(prompt), prompt_tokens, was_truncated
        was_truncated = True
        ratio = max(min(budget / max(prompt_tokens, 1), 0.90), 0.10)
        new_length = max(int(len(working_text) * ratio * 0.88), 1000)
        if new_length >= len(working_text):
            new_length = max(len(working_text) - 500, 1000)
        working_text = text[:new_length] + f"\n\n[TRUNCATED_BY_RUN_QWEN_TEXT: original_chars={original_length}; kept_chars={new_length}]"

    messages = build_messages(prompt_template, schema, metadata, text[:1000])
    prompt = apply_chat_template(tokenizer, messages, tokenize=False, add_generation_prompt=True)
    return str(prompt), count_prompt_tokens(tokenizer, messages), True


def clean_json_object(text: str) -> str:
    cleaned = str(text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.I)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        cleaned = cleaned[start : end + 1]
    return cleaned.strip()


def parse_model_json(text: str) -> Tuple[Optional[Dict[str, Any]], List[str], str]:
    cleaned = clean_json_object(text)
    notes: List[str] = []
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        return None, ["json_parse_failed"], cleaned
    return parsed if isinstance(parsed, dict) else None, notes, cleaned


def validate_result_shape(result: Dict[str, Any], schema: Dict[str, Any]) -> List[str]:
    issues: List[str] = []
    for key in schema.get("required", []):
        if key not in result:
            issues.append(f"missing_top_field:{key}")
    for key, spec in schema.get("properties", {}).items():
        if key in result and isinstance(spec, dict) and spec.get("type") == "object":
            required = spec.get("required", [])
            if isinstance(result.get(key), dict):
                missing = [field for field in required if field not in result[key]]
                if missing:
                    issues.append(f"{key}_missing:{','.join(missing)}")
    return issues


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
    metadata: Dict[str, Any],
) -> Dict[str, Any]:
    notice_id = item.row.get("record_id") or item.text_path.stem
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

    if item.text_was_truncated:
        normalization_notes.append("text_truncated_to_fit_context")

    payload: Dict[str, Any] = {
        "notice_id": notice_id,
        "input_mode": "text",
        "text_source": "wisconsin_datcp_page",
        "input_text": str(item.text_path),
        "source_url": item.row.get("source_url"),
        "model": model,
        "created_utc": now_utc(),
        "validation_issues": validation_issues,
        "normalization_notes": normalization_notes,
        "finish_reason": finish_reason,
        "prompt_tokens": item.prompt_tokens,
        "output_tokens": output_tokens,
        "wisconsin_datcp_record": metadata.get("wisconsin_datcp_record", {}),
        "extracted": extracted,
    }
    if status == "failed_json_parse":
        payload["cleaned_json_candidate"] = cleaned_json

    write_json(item.output_path, payload)
    return {
        "notice_id": notice_id,
        "input_text": str(item.text_path),
        "output_path": str(item.output_path),
        "status": status,
        "error": error,
        "text_source": "wisconsin_datcp_page",
        "text_length": item.row.get("text_length"),
        "link_count": item.row.get("link_count"),
        "model": model,
        "finish_reason": finish_reason,
        "prompt_tokens": item.prompt_tokens,
        "output_tokens": output_tokens,
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run Qwen extraction on Wisconsin DATCP breach text files.")
    parser.add_argument("--input-manifest", type=Path, default=DEFAULT_INPUT_MANIFEST)
    parser.add_argument("--record-links-csv", type=Path, default=DEFAULT_RECORD_LINKS_CSV)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--schema-path", type=Path, default=DEFAULT_SCHEMA_PATH)
    parser.add_argument("--prompt-path", type=Path, default=DEFAULT_PROMPT_PATH)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--batch-size", type=int, default=4)
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--min-text-chars", type=int, default=1)
    parser.add_argument("--max-model-len", type=int, default=32768)
    parser.add_argument("--max-output-tokens", type=int, default=6144)
    parser.add_argument("--gpu-memory-utilization", type=float, default=0.90)
    parser.add_argument("--dtype", default="bfloat16")
    parser.add_argument("--log-level", default="INFO")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    output_dir: Path = args.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    setup_logging(output_dir / "logs" / "run_qwen_text.log", args.log_level)

    try:
        from vllm import LLM, SamplingParams
    except ImportError as exc:
        raise SystemExit("Missing dependency: vllm. Run this inside the local LLM environment.") from exc

    schema = load_schema(args.schema_path)
    prompt_template = load_prompt_template(args.prompt_path)
    manifest_rows = read_csv_rows(args.input_manifest)
    base_dirs = [Path("/users/e/v/evsu1"), Path.cwd(), args.input_manifest.parent]
    selected = select_text_rows(manifest_rows, args.min_text_chars, base_dirs)
    if args.limit is not None:
        selected = selected[: args.limit]
    record_links = load_record_links(args.record_links_csv)

    logging.info("Input manifest: %s", args.input_manifest)
    logging.info("Rows in manifest: %d", len(manifest_rows))
    logging.info("Selected text rows: %d", len(selected))
    logging.info("Output directory: %s", output_dir)
    logging.info("Model: %s", args.model)
    logging.info("Batch size: %d", args.batch_size)
    logging.info("Max model len: %d", args.max_model_len)
    logging.info("Max output tokens: %d", args.max_output_tokens)
    logging.info("Record links loaded for records: %d", len(record_links))

    if not selected:
        logging.warning("No Wisconsin text rows selected.")
        return 0

    llm = LLM(
        model=args.model,
        dtype=args.dtype,
        max_model_len=args.max_model_len,
        gpu_memory_utilization=args.gpu_memory_utilization,
    )
    tokenizer = llm.get_tokenizer()
    sampling_params = SamplingParams(temperature=0.0, max_tokens=args.max_output_tokens)

    manifest_path = output_dir / "extraction_manifest.csv"
    review_queue_path = output_dir / "review_queue.csv"

    for batch_start in range(0, len(selected), max(args.batch_size, 1)):
        batch_rows = selected[batch_start : batch_start + max(args.batch_size, 1)]
        work_items: List[PromptWorkItem] = []
        metadata_items: List[Dict[str, Any]] = []

        for row, text_path in batch_rows:
            notice_id = row.get("record_id") or text_path.stem
            output_path = output_dir / f"{notice_id}.json"
            if output_path.exists() and not args.overwrite:
                append_csv_row(
                    manifest_path,
                    MANIFEST_FIELDS,
                    {
                        "notice_id": notice_id,
                        "input_text": str(text_path),
                        "output_path": str(output_path),
                        "status": "skipped_existing",
                        "error": "",
                        "text_source": "wisconsin_datcp_page",
                        "text_length": row.get("text_length"),
                        "link_count": row.get("link_count"),
                        "model": args.model,
                    },
                )
                continue

            text = text_path.read_text(encoding="utf-8", errors="replace")
            metadata = build_metadata_for_prompt(row, text_path, record_links.get(notice_id, []))
            prompt, prompt_tokens, was_truncated = build_prompt_fit_to_context(
                tokenizer=tokenizer,
                prompt_template=prompt_template,
                schema=schema,
                metadata=metadata,
                text=text,
                max_model_len=args.max_model_len,
                max_output_tokens=args.max_output_tokens,
            )
            work_items.append(PromptWorkItem(row, text_path, output_path, prompt, prompt_tokens, was_truncated))
            metadata_items.append(metadata)

        if not work_items:
            continue

        logging.info("Generating batch %d-%d of %d", batch_start + 1, batch_start + len(work_items), len(selected))
        try:
            outputs = llm.generate([item.prompt for item in work_items], sampling_params)
        except Exception as exc:
            logging.exception("vLLM generation failed for batch starting at %d", batch_start + 1)
            for item in work_items:
                row = {
                    "notice_id": item.row.get("record_id") or item.text_path.stem,
                    "input_text": str(item.text_path),
                    "output_path": str(item.output_path),
                    "status": "failed_llm_call",
                    "error": repr(exc),
                    "text_source": "wisconsin_datcp_page",
                    "text_length": item.row.get("text_length"),
                    "link_count": item.row.get("link_count"),
                    "model": args.model,
                    "prompt_tokens": item.prompt_tokens,
                }
                append_csv_row(manifest_path, MANIFEST_FIELDS, row)
                append_csv_row(
                    review_queue_path,
                    REVIEW_FIELDS,
                    {
                        "notice_id": row["notice_id"],
                        "input_text": row["input_text"],
                        "output_path": row["output_path"],
                        "reason": row["error"],
                        "model": args.model,
                    },
                )
            continue

        for item, metadata, request_output in zip(work_items, metadata_items, outputs):
            completion = request_output.outputs[0]
            finish_reason = str(getattr(completion, "finish_reason", "") or "")
            manifest_row = process_completion(
                item=item,
                raw_text=completion.text,
                finish_reason=finish_reason,
                output_tokens=output_token_count(completion),
                schema=schema,
                model=args.model,
                output_dir=output_dir,
                metadata=metadata,
            )
            append_csv_row(manifest_path, MANIFEST_FIELDS, manifest_row)
            if manifest_row["status"] not in {"success", "skipped_existing"}:
                append_csv_row(
                    review_queue_path,
                    REVIEW_FIELDS,
                    {
                        "notice_id": manifest_row["notice_id"],
                        "input_text": manifest_row["input_text"],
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
