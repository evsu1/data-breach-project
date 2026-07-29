#!/usr/bin/env python3
"""
Run Gemma 4 structured extraction over combined Maryland Markdown inputs.

The combined manifest can include native PyMuPDF Markdown and Gemma OCR
Markdown generated from scanned PDFs.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from run_qwen_md import (
    DEFAULT_METADATA_CSV,
    DEFAULT_PROMPT_PATH,
    DEFAULT_SCHEMA_PATH,
    MANIFEST_FIELDS,
    REVIEW_FIELDS,
    PromptTemplate,
    append_csv_row,
    build_messages,
    clean_json_object,
    load_oag_metadata_lookup,
    load_schema,
    match_oag_metadata,
    normalize_oag_table_metadata,
    now_utc,
    parse_model_json,
    read_csv_rows,
    resolve_path,
    setup_logging,
    truthy,
    validate_result_shape,
    write_json,
)


DEFAULT_MODEL = "google/gemma-4-12B-it"
DEFAULT_INPUT_MANIFEST = Path("/users/e/v/evsu1/data/interim/maryland_gemma_ocr_markdown/combined_native_and_ocr_manifest.csv")
DEFAULT_OUTPUT_DIR = Path("/users/e/v/evsu1/data/processed2/maryland/gemma_json")


@dataclass(frozen=True)
class GemmaWorkItem:
    row: Dict[str, str]
    markdown_path: Path
    output_path: Path
    messages: List[Dict[str, str]]
    prompt_tokens: int
    markdown_was_truncated: bool


def load_gemma_prompt_template(path: Path) -> PromptTemplate:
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

    system_prompt = system_prompt.replace("attached PDF", "supplied Markdown text extracted or transcribed from the PDF")
    system_prompt += (
        "\n\nIn this local Gemma run, you are receiving Markdown text and metadata, not PDF bytes. "
        "Use the supplied Markdown text and metadata as the only evidence. "
        "Return only one JSON object matching the required schema. Do not include a thinking process."
    )
    return PromptTemplate(system_prompt=system_prompt, field_guidance=field_guidance)


def select_combined_markdown_rows(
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
        text_length = int(float(row.get("text_length") or row.get("output_text_length") or 0))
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


def select_chunk(
    rows: List[Tuple[Dict[str, str], Path]],
    chunk_count: int,
    chunk_index: int,
) -> List[Tuple[Dict[str, str], Path]]:
    if chunk_count < 1:
        raise ValueError("--chunk-count must be >= 1")
    if chunk_index < 0 or chunk_index >= chunk_count:
        raise ValueError("--chunk-index must satisfy 0 <= chunk_index < chunk_count")
    if chunk_count == 1:
        return rows
    return [item for position, item in enumerate(rows) if position % chunk_count == chunk_index]


def chunk_run_dir(output_dir: Path, chunk_count: int, chunk_index: int) -> Path:
    return output_dir / "chunk_manifests" / f"chunk_{chunk_index:03d}_of_{chunk_count:03d}"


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
        "markdown_source": row.get("markdown_source") or "unknown",
        "state": row.get("state") or "MD",
        "pdf_sha256": row.get("sha256"),
        "file_size_bytes": row.get("file_size_bytes"),
        "text_length": row.get("text_length") or row.get("output_text_length"),
        "num_pages": row.get("num_pages"),
        "original_needs_ocr": row.get("original_needs_ocr"),
        "needs_ocr": row.get("needs_ocr"),
    }
    if oag_table is None:
        return {"pdf_metadata": pdf_metadata}
    return {"pdf_metadata": pdf_metadata, "maryland_oag_table": oag_table}


def apply_chat_template(processor: Any, messages: List[Dict[str, str]], **kwargs: Any) -> Any:
    try:
        return processor.apply_chat_template(messages, **kwargs, enable_thinking=False)
    except TypeError:
        return processor.apply_chat_template(messages, **kwargs)


def count_prompt_tokens(processor: Any, messages: List[Dict[str, str]]) -> int:
    encoded = apply_chat_template(
        processor,
        messages,
        tokenize=True,
        return_dict=True,
        return_tensors=None,
        add_generation_prompt=True,
    )
    input_ids = encoded["input_ids"] if isinstance(encoded, dict) else encoded
    return len(input_ids)


def build_messages_fit_to_context(
    processor: Any,
    prompt_template: PromptTemplate,
    schema: Dict[str, Any],
    metadata: Dict[str, Any],
    markdown_text: str,
    max_model_len: int,
    max_output_tokens: int,
) -> Tuple[List[Dict[str, str]], int, bool]:
    budget = max(max_model_len - max_output_tokens - 128, 1024)
    original_length = len(markdown_text)
    working_text = markdown_text
    was_truncated = False

    for _attempt in range(8):
        messages = build_messages(prompt_template, schema, metadata, working_text)
        prompt_tokens = count_prompt_tokens(processor, messages)
        if prompt_tokens <= budget:
            return messages, prompt_tokens, was_truncated

        was_truncated = True
        ratio = max(min(budget / max(prompt_tokens, 1), 0.90), 0.10)
        new_length = max(int(len(working_text) * ratio * 0.88), 1000)
        if new_length >= len(working_text):
            new_length = max(len(working_text) - 1000, 1000)
        working_text = (
            markdown_text[:new_length]
            + f"\n\n[TRUNCATED_BY_RUN_GEMMA_MD: original_chars={original_length}; kept_chars={new_length}]"
        )

    messages = build_messages(prompt_template, schema, metadata, working_text[:1000])
    return messages, count_prompt_tokens(processor, messages), True


def prepare_inputs(processor: Any, messages: List[Dict[str, str]], device: Any) -> Tuple[Any, int]:
    inputs = apply_chat_template(
        processor,
        messages,
        tokenize=True,
        return_dict=True,
        return_tensors="pt",
        add_generation_prompt=True,
    )
    inputs = inputs.to(device)
    return inputs, int(inputs["input_ids"].shape[-1])


def decode_response(processor: Any, output_ids: Any) -> str:
    decoded = processor.decode(output_ids, skip_special_tokens=False)
    parse_response = getattr(processor, "parse_response", None)
    if callable(parse_response):
        try:
            parsed = parse_response(decoded)
            if isinstance(parsed, str):
                return parsed
        except Exception:
            pass
    return decoded


def output_token_count(output_ids: Any) -> int:
    try:
        return int(output_ids.shape[-1])
    except Exception:
        try:
            return len(output_ids)
        except Exception:
            return 0


def process_completion(
    item: GemmaWorkItem,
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
        payload["maryland_oag_table"] = oag_table
    if status == "failed_json_parse":
        payload["cleaned_json_candidate"] = clean_json_object(cleaned_json)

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
    parser = argparse.ArgumentParser(description="Run Gemma extraction on combined Maryland Markdown.")
    parser.add_argument("--input-manifest", type=Path, default=DEFAULT_INPUT_MANIFEST)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--schema-path", type=Path, default=DEFAULT_SCHEMA_PATH)
    parser.add_argument("--prompt-path", type=Path, default=DEFAULT_PROMPT_PATH)
    parser.add_argument("--metadata-csv", type=Path, default=DEFAULT_METADATA_CSV)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--min-text-chars", type=int, default=500)
    parser.add_argument("--max-model-len", type=int, default=32768)
    parser.add_argument("--max-new-tokens", type=int, default=6144)
    parser.add_argument("--torch-dtype", default="auto")
    parser.add_argument("--device-map", default="auto")
    parser.add_argument("--chunk-count", type=int, default=1)
    parser.add_argument("--chunk-index", type=int, default=0)
    parser.add_argument("--no-oag-metadata", action="store_true")
    parser.add_argument("--log-level", default="INFO")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    output_dir: Path = args.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)

    try:
        if args.chunk_count < 1:
            raise ValueError("--chunk-count must be >= 1")
        if args.chunk_index < 0 or args.chunk_index >= args.chunk_count:
            raise ValueError("--chunk-index must satisfy 0 <= chunk_index < chunk_count")
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc

    run_dir = chunk_run_dir(output_dir, args.chunk_count, args.chunk_index) if args.chunk_count > 1 else output_dir
    setup_logging(run_dir / "logs" / "run_gemma_md.log", args.log_level)

    try:
        import torch
        from transformers import AutoModelForMultimodalLM, AutoProcessor
    except ImportError as exc:
        raise SystemExit("Missing dependency. Install transformers, torch, and accelerate.") from exc

    schema = load_schema(args.schema_path)
    prompt_template = load_gemma_prompt_template(args.prompt_path)
    manifest_rows = read_csv_rows(args.input_manifest)
    base_dirs = [Path("/users/e/v/evsu1"), args.input_manifest.parent]
    selected = select_combined_markdown_rows(manifest_rows, args.min_text_chars, base_dirs)
    if args.limit is not None:
        selected = selected[: args.limit]
    total_selected_before_chunk = len(selected)
    selected = select_chunk(selected, args.chunk_count, args.chunk_index)

    metadata_lookup: Dict[str, Dict[str, str]] = {}
    if not args.no_oag_metadata:
        metadata_lookup = load_oag_metadata_lookup(args.metadata_csv)

    logging.info("Input manifest: %s", args.input_manifest)
    logging.info("Rows in manifest: %d", len(manifest_rows))
    logging.info("Selected Markdown rows before chunking: %d", total_selected_before_chunk)
    logging.info("Chunk count: %d", args.chunk_count)
    logging.info("Chunk index: %d", args.chunk_index)
    logging.info("Selected Markdown rows for this chunk: %d", len(selected))
    logging.info("Output directory: %s", output_dir)
    logging.info("Manifest/review directory: %s", run_dir)
    logging.info("Model: %s", args.model)
    logging.info("Max model len: %d", args.max_model_len)
    logging.info("Max new tokens: %d", args.max_new_tokens)
    logging.info("OAG metadata rows loaded: %d", len(metadata_lookup))

    if not selected:
        logging.warning("No Markdown rows selected.")
        return 0

    processor = AutoProcessor.from_pretrained(args.model)
    model_kwargs: Dict[str, Any] = {"device_map": args.device_map}
    if args.torch_dtype != "auto":
        model_kwargs["torch_dtype"] = getattr(torch, args.torch_dtype)
    else:
        model_kwargs["dtype"] = "auto"
    model = AutoModelForMultimodalLM.from_pretrained(args.model, **model_kwargs)
    model.eval()

    manifest_path = run_dir / "extraction_manifest.csv"
    review_queue_path = run_dir / "review_queue.csv"
    if args.overwrite and args.chunk_count > 1:
        for stale_path in (manifest_path, review_queue_path):
            if stale_path.exists():
                stale_path.unlink()

    for index, (row, markdown_path) in enumerate(selected, start=1):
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

        logging.info("[%d/%d] Extracting %s", index, len(selected), markdown_path.name)
        try:
            markdown_text = markdown_path.read_text(encoding="utf-8", errors="replace")
            oag_table = normalize_oag_table_metadata(match_oag_metadata(row, metadata_lookup))
            metadata = build_metadata_for_prompt(row, markdown_path, oag_table)
            messages, prompt_tokens, was_truncated = build_messages_fit_to_context(
                processor=processor,
                prompt_template=prompt_template,
                schema=schema,
                metadata=metadata,
                markdown_text=markdown_text,
                max_model_len=args.max_model_len,
                max_output_tokens=args.max_new_tokens,
            )
            inputs, input_len = prepare_inputs(processor, messages, model.device)
            with torch.inference_mode():
                outputs = model.generate(**inputs, max_new_tokens=args.max_new_tokens, do_sample=False)
            generated_ids = outputs[0][input_len:]
            raw_text = decode_response(processor, generated_ids)
            finish_reason = "length" if output_token_count(generated_ids) >= args.max_new_tokens else "stop"
            manifest_row = process_completion(
                item=GemmaWorkItem(
                    row=row,
                    markdown_path=markdown_path,
                    output_path=output_path,
                    messages=messages,
                    prompt_tokens=prompt_tokens,
                    markdown_was_truncated=was_truncated,
                ),
                raw_text=raw_text,
                finish_reason=finish_reason,
                output_tokens=output_token_count(generated_ids),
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
        except Exception as exc:
            logging.exception("Gemma extraction failed for %s", markdown_path)
            failed_row = {
                "notice_id": notice_id,
                "input_markdown": str(markdown_path),
                "output_path": str(output_path),
                "status": "failed_llm_call",
                "error": repr(exc),
                "markdown_source": row.get("markdown_source") or "unknown",
                "text_length": row.get("text_length") or row.get("output_text_length"),
                "needs_ocr": row.get("needs_ocr"),
                "model": args.model,
            }
            append_csv_row(manifest_path, MANIFEST_FIELDS, failed_row)
            append_csv_row(
                review_queue_path,
                REVIEW_FIELDS,
                {
                    "notice_id": notice_id,
                    "input_markdown": str(markdown_path),
                    "output_path": str(output_path),
                    "reason": repr(exc),
                    "model": args.model,
                },
            )

    logging.info("Done. Results saved to %s", output_dir)
    logging.info("Manifest: %s", manifest_path)
    logging.info("Review queue: %s", review_queue_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
