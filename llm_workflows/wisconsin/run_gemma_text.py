#!/usr/bin/env python3
"""Run Gemma 4 structured extraction over Wisconsin DATCP breach text files."""

from __future__ import annotations

import argparse
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Tuple

from run_qwen_text import (
    DEFAULT_INPUT_MANIFEST,
    DEFAULT_PROMPT_PATH,
    DEFAULT_RECORD_LINKS_CSV,
    DEFAULT_SCHEMA_PATH,
    MANIFEST_FIELDS,
    REVIEW_FIELDS,
    PromptTemplate,
    append_csv_row,
    apply_chat_template,
    build_messages,
    build_metadata_for_prompt,
    load_prompt_template,
    load_record_links,
    load_schema,
    process_completion,
    read_csv_rows,
    select_text_rows,
    setup_logging,
)


DEFAULT_MODEL = "google/gemma-4-12B-it"
DEFAULT_OUTPUT_DIR = Path("/users/e/v/evsu1/data/processed2/wisconsin/gemma_json")


@dataclass(frozen=True)
class GemmaWorkItem:
    row: Dict[str, str]
    text_path: Path
    output_path: Path
    messages: List[Dict[str, str]]
    prompt_tokens: int
    text_was_truncated: bool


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
    text: str,
    max_model_len: int,
    max_output_tokens: int,
) -> Tuple[List[Dict[str, str]], int, bool]:
    budget = max(max_model_len - max_output_tokens - 128, 1024)
    original_length = len(text)
    working_text = text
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
            new_length = max(len(working_text) - 500, 1000)
        working_text = text[:new_length] + f"\n\n[TRUNCATED_BY_RUN_GEMMA_TEXT: original_chars={original_length}; kept_chars={new_length}]"

    messages = build_messages(prompt_template, schema, metadata, text[:1000])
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
    cleaned = re.sub(r"<[^>]+>", "", decoded).strip()
    return cleaned


def output_token_count(output_ids: Any) -> int:
    try:
        return int(output_ids.shape[-1])
    except Exception:
        try:
            return len(output_ids)
        except Exception:
            return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run Gemma extraction on Wisconsin DATCP breach text files.")
    parser.add_argument("--input-manifest", type=Path, default=DEFAULT_INPUT_MANIFEST)
    parser.add_argument("--record-links-csv", type=Path, default=DEFAULT_RECORD_LINKS_CSV)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--schema-path", type=Path, default=DEFAULT_SCHEMA_PATH)
    parser.add_argument("--prompt-path", type=Path, default=DEFAULT_PROMPT_PATH)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--min-text-chars", type=int, default=1)
    parser.add_argument("--max-model-len", type=int, default=32768)
    parser.add_argument("--max-new-tokens", type=int, default=6144)
    parser.add_argument("--torch-dtype", default="auto")
    parser.add_argument("--device-map", default="auto")
    parser.add_argument("--log-level", default="INFO")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    output_dir: Path = args.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    setup_logging(output_dir / "logs" / "run_gemma_text.log", args.log_level)

    try:
        import torch
        from transformers import AutoModelForMultimodalLM, AutoProcessor
    except ImportError as exc:
        raise SystemExit("Missing dependency. Install transformers, torch, and accelerate.") from exc

    schema = load_schema(args.schema_path)
    prompt_template = load_prompt_template(args.prompt_path)
    manifest_rows = read_csv_rows(args.input_manifest)
    base_dirs = [Path("/users/e/v/evsu1"), Path.cwd(), args.input_manifest.parent]
    selected = select_text_rows(manifest_rows, args.min_text_chars, base_dirs)
    if args.limit is not None:
        selected = selected[: args.limit]
    record_links = load_record_links(args.record_links_csv)

    import logging

    logging.info("Input manifest: %s", args.input_manifest)
    logging.info("Rows in manifest: %d", len(manifest_rows))
    logging.info("Selected text rows: %d", len(selected))
    logging.info("Output directory: %s", output_dir)
    logging.info("Model: %s", args.model)
    logging.info("Max model len: %d", args.max_model_len)
    logging.info("Max new tokens: %d", args.max_new_tokens)
    logging.info("Record links loaded for records: %d", len(record_links))

    if not selected:
        logging.warning("No Wisconsin text rows selected.")
        return 0

    processor = AutoProcessor.from_pretrained(args.model)
    model_kwargs: Dict[str, Any] = {"device_map": args.device_map}
    if args.torch_dtype != "auto":
        model_kwargs["torch_dtype"] = getattr(torch, args.torch_dtype)
    else:
        model_kwargs["dtype"] = "auto"
    model = AutoModelForMultimodalLM.from_pretrained(args.model, **model_kwargs)
    model.eval()

    manifest_path = output_dir / "extraction_manifest.csv"
    review_queue_path = output_dir / "review_queue.csv"

    for index, (row, text_path) in enumerate(selected, start=1):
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

        logging.info("[%d/%d] Extracting %s", index, len(selected), text_path.name)
        try:
            text = text_path.read_text(encoding="utf-8", errors="replace")
            metadata = build_metadata_for_prompt(row, text_path, record_links.get(notice_id, []))
            messages, prompt_tokens, was_truncated = build_messages_fit_to_context(
                processor=processor,
                prompt_template=prompt_template,
                schema=schema,
                metadata=metadata,
                text=text,
                max_model_len=args.max_model_len,
                max_output_tokens=args.max_new_tokens,
            )
            inputs, input_len = prepare_inputs(processor, messages, model.device)
            with torch.inference_mode():
                outputs = model.generate(**inputs, max_new_tokens=args.max_new_tokens, do_sample=False)
            generated_ids = outputs[0][input_len:]
            raw_text = decode_response(processor, generated_ids)
            finish_reason = "length" if output_token_count(generated_ids) >= args.max_new_tokens else "stop"
            item = GemmaWorkItem(row, text_path, output_path, messages, prompt_tokens, was_truncated)
            manifest_row = process_completion(
                item=item,
                raw_text=raw_text,
                finish_reason=finish_reason,
                output_tokens=output_token_count(generated_ids),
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
        except Exception as exc:
            logging.exception("Gemma extraction failed for %s", text_path)
            failed_row = {
                "notice_id": notice_id,
                "input_text": str(text_path),
                "output_path": str(output_path),
                "status": "failed_llm_call",
                "error": repr(exc),
                "text_source": "wisconsin_datcp_page",
                "text_length": row.get("text_length"),
                "link_count": row.get("link_count"),
                "model": args.model,
            }
            append_csv_row(manifest_path, MANIFEST_FIELDS, failed_row)
            append_csv_row(
                review_queue_path,
                REVIEW_FIELDS,
                {
                    "notice_id": notice_id,
                    "input_text": str(text_path),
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
