#!/usr/bin/env python3
"""
Run a vision-capable Qwen model over Maryland PDFs that need OCR.

This is an experimental multimodal path. It selects only native parser manifest
rows where needs_ocr=True, renders PDF pages to images, and sends those images
to vLLM with the Maryland schema extraction prompt.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import logging
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from run_qwen_md import (
    DEFAULT_INPUT_MANIFEST,
    DEFAULT_METADATA_CSV,
    DEFAULT_PROMPT_PATH,
    DEFAULT_SCHEMA_PATH,
    append_csv_row,
    clean_json_object,
    load_oag_metadata_lookup,
    load_schema,
    match_oag_metadata,
    normalize_oag_table_metadata,
    now_utc,
    output_token_count,
    parse_model_json,
    read_csv_rows,
    resolve_path,
    setup_logging,
    truthy,
    validate_result_shape,
    write_json,
)


DEFAULT_MODEL = "Qwen/Qwen2.5-VL-3B-Instruct"
DEFAULT_OUTPUT_DIR = Path("/users/e/v/evsu1/data/processed2/maryland/local_qwen_json_pdf_ocr_needed")

MANIFEST_FIELDS = [
    "notice_id",
    "input_pdf",
    "output_path",
    "status",
    "error",
    "input_mode",
    "page_count",
    "rendered_pages",
    "pages_truncated",
    "render_dpi",
    "max_image_side",
    "text_length",
    "needs_ocr",
    "model",
    "finish_reason",
    "prompt_tokens",
    "output_tokens",
]

REVIEW_FIELDS = [
    "notice_id",
    "input_pdf",
    "output_path",
    "reason",
    "model",
]


@dataclass(frozen=True)
class PromptTemplate:
    system_prompt: str
    field_guidance: str


@dataclass(frozen=True)
class PdfWorkItem:
    row: Dict[str, str]
    pdf_path: Path
    output_path: Path
    prompt: str
    prompt_tokens: int
    images: List[Any]
    page_count: int
    rendered_pages: int
    pages_truncated: bool
    render_dpi: int
    max_image_side: int


def load_visual_prompt_template(path: Path) -> PromptTemplate:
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

    system_prompt = system_prompt.replace("attached PDF", "supplied rendered PDF page images")
    system_prompt += (
        "\n\nIn this local Qwen vision run, you are receiving rendered images of PDF pages, "
        "not extracted Markdown text. Read the page images directly. Use supplied metadata "
        "only as supporting or fallback evidence. Return only one JSON object matching the "
        "required schema."
    )
    return PromptTemplate(system_prompt=system_prompt, field_guidance=field_guidance)


def select_ocr_pdf_rows(
    rows: List[Dict[str, str]],
    base_dirs: Iterable[Path],
) -> List[Tuple[Dict[str, str], Path]]:
    selected: List[Tuple[Dict[str, str], Path]] = []
    for row in rows:
        if row.get("parse_status") != "success":
            continue
        if not truthy(row.get("needs_ocr")):
            continue
        pdf_path_raw = row.get("pdf_path", "")
        if not pdf_path_raw:
            continue
        pdf_path = resolve_path(pdf_path_raw, base_dirs)
        if not pdf_path.exists() or pdf_path.stat().st_size == 0:
            continue
        selected.append((row, pdf_path))
    return selected


def render_pdf_pages(
    pdf_path: Path,
    max_pages: int,
    render_dpi: int,
    max_image_side: int,
) -> Tuple[List[Any], int, bool]:
    try:
        import fitz  # PyMuPDF
        from PIL import Image
    except ImportError as exc:
        raise RuntimeError(
            "PDF rendering requires PyMuPDF and Pillow. Install with: "
            "python3.12 -m pip install --no-user pymupdf pillow"
        ) from exc

    images: List[Any] = []
    scale = render_dpi / 72
    matrix = fitz.Matrix(scale, scale)
    with fitz.open(pdf_path) as doc:
        page_count = len(doc)
        pages_to_render = min(page_count, max_pages)
        for page_index in range(pages_to_render):
            page = doc.load_page(page_index)
            pixmap = page.get_pixmap(matrix=matrix, alpha=False)
            image = Image.open(io.BytesIO(pixmap.tobytes("png"))).convert("RGB")
            if max_image_side and max(image.size) > max_image_side:
                image.thumbnail((max_image_side, max_image_side), Image.Resampling.LANCZOS)
            images.append(image.copy())
    return images, page_count, page_count > len(images)


def build_metadata_for_prompt(
    row: Dict[str, str],
    pdf_path: Path,
    oag_table: Optional[Dict[str, Optional[str]]],
    page_count: int,
    rendered_pages: int,
    pages_truncated: bool,
) -> Dict[str, Any]:
    pdf_metadata = {
        "notice_id": row.get("notice_id"),
        "source_pdf": row.get("pdf_filename") or pdf_path.name,
        "source_pdf_path": str(pdf_path),
        "state": row.get("state") or "MD",
        "pdf_sha256": row.get("sha256"),
        "file_size_bytes": row.get("file_size_bytes"),
        "text_length": row.get("text_length"),
        "num_pages": row.get("num_pages"),
        "needs_ocr": row.get("needs_ocr"),
        "page_count": page_count,
        "rendered_pages": rendered_pages,
        "pages_truncated_for_model": pages_truncated,
    }
    if oag_table is None:
        return {"pdf_metadata": pdf_metadata}
    return {"pdf_metadata": pdf_metadata, "maryland_oag_table": oag_table}


def build_user_text(
    prompt_template: PromptTemplate,
    schema: Dict[str, Any],
    metadata: Dict[str, Any],
) -> str:
    return f"""Extract one JSON record from the supplied rendered Maryland breach notice PDF page images.

The page images appear before this text in the model input. Read the rendered page images directly.

Document metadata:
{json.dumps(metadata, ensure_ascii=False, indent=2)}

Required JSON schema:
{json.dumps(schema, ensure_ascii=False)}

{prompt_template.field_guidance}

Return only one valid JSON object matching the required schema exactly.
The first character of your response must be "{{" and the last character must be "}}".
Do not output explanations, commentary, markdown fences, reasoning, a thinking process, or bullet points.
"""


def qwen_vision_placeholders(image_count: int) -> str:
    return "\n".join("<|vision_start|><|image_pad|><|vision_end|>" for _ in range(image_count))


def build_multimodal_prompt(
    tokenizer: Any,
    prompt_template: PromptTemplate,
    schema: Dict[str, Any],
    metadata: Dict[str, Any],
    image_count: int,
) -> Tuple[str, int]:
    user_text = build_user_text(prompt_template, schema, metadata)
    user_content = f"{qwen_vision_placeholders(image_count)}\n\n{user_text}"
    messages = [
        {"role": "system", "content": prompt_template.system_prompt},
        {"role": "user", "content": user_content},
    ]
    prompt = tokenizer.apply_chat_template(
        messages,
        tokenize=False,
        add_generation_prompt=True,
    )
    tokenized = tokenizer(prompt, add_special_tokens=False)
    return prompt, len(tokenized.get("input_ids", []))


def process_completion(
    item: PdfWorkItem,
    raw_text: str,
    finish_reason: str,
    output_tokens: int,
    schema: Dict[str, Any],
    model: str,
    output_dir: Path,
    oag_table: Optional[Dict[str, Optional[str]]],
) -> Dict[str, Any]:
    notice_id = item.row.get("notice_id") or item.pdf_path.stem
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

    if item.pages_truncated:
        normalization_notes.append(
            f"pdf_pages_truncated_to_first_{item.rendered_pages}_of_{item.page_count}"
        )

    payload: Dict[str, Any] = {
        "notice_id": notice_id,
        "input_mode": "pdf_images",
        "image_source": "pymupdf_rendered_pages",
        "input_pdf": str(item.pdf_path),
        "source_pdf": item.row.get("pdf_filename") or item.pdf_path.name,
        "source_pdf_path": str(item.pdf_path),
        "model": model,
        "created_utc": now_utc(),
        "validation_issues": validation_issues,
        "normalization_notes": normalization_notes,
        "finish_reason": finish_reason,
        "prompt_tokens": item.prompt_tokens,
        "output_tokens": output_tokens,
        "page_count": item.page_count,
        "rendered_pages": item.rendered_pages,
        "render_dpi": item.render_dpi,
        "max_image_side": item.max_image_side,
        "extracted": extracted,
    }
    if oag_table is not None:
        payload["maryland_oag_table"] = oag_table
    if status == "failed_json_parse":
        payload["cleaned_json_candidate"] = clean_json_object(cleaned_json)

    write_json(item.output_path, payload)
    return {
        "notice_id": notice_id,
        "input_pdf": str(item.pdf_path),
        "output_path": str(item.output_path),
        "status": status,
        "error": error,
        "input_mode": "pdf_images",
        "page_count": item.page_count,
        "rendered_pages": item.rendered_pages,
        "pages_truncated": item.pages_truncated,
        "render_dpi": item.render_dpi,
        "max_image_side": item.max_image_side,
        "text_length": item.row.get("text_length"),
        "needs_ocr": item.row.get("needs_ocr"),
        "model": model,
        "finish_reason": finish_reason,
        "prompt_tokens": item.prompt_tokens,
        "output_tokens": output_tokens,
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run Qwen vision extraction on Maryland PDFs needing OCR.")
    parser.add_argument("--input-manifest", type=Path, default=DEFAULT_INPUT_MANIFEST)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--schema-path", type=Path, default=DEFAULT_SCHEMA_PATH)
    parser.add_argument("--prompt-path", type=Path, default=DEFAULT_PROMPT_PATH)
    parser.add_argument("--metadata-csv", type=Path, default=DEFAULT_METADATA_CSV)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--batch-size", type=int, default=1)
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--max-pages", type=int, default=8)
    parser.add_argument("--render-dpi", type=int, default=144)
    parser.add_argument("--max-image-side", type=int, default=1600)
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
    setup_logging(output_dir / "logs" / "run_qwen_pdf_ocr.log", args.log_level)

    try:
        from vllm import LLM, SamplingParams
    except ImportError as exc:
        raise SystemExit("Missing dependency: vllm. Run this inside the local LLM environment.") from exc

    schema = load_schema(args.schema_path)
    prompt_template = load_visual_prompt_template(args.prompt_path)
    manifest_rows = read_csv_rows(args.input_manifest)
    base_dirs = [Path("/users/e/v/evsu1"), args.input_manifest.parent]
    selected = select_ocr_pdf_rows(manifest_rows, base_dirs)
    if args.limit is not None:
        selected = selected[: args.limit]

    metadata_lookup: Dict[str, Dict[str, str]] = {}
    if not args.no_oag_metadata:
        metadata_lookup = load_oag_metadata_lookup(args.metadata_csv)

    logging.info("Input manifest: %s", args.input_manifest)
    logging.info("Rows in manifest: %d", len(manifest_rows))
    logging.info("Selected OCR-needed PDF rows: %d", len(selected))
    logging.info("Output directory: %s", output_dir)
    logging.info("Model: %s", args.model)
    logging.info("Batch size: %d", args.batch_size)
    logging.info("Max pages per PDF: %d", args.max_pages)
    logging.info("Render DPI: %d", args.render_dpi)
    logging.info("Max image side: %d", args.max_image_side)
    logging.info("Max model len: %d", args.max_model_len)
    logging.info("Max output tokens: %d", args.max_output_tokens)
    logging.info("OAG metadata rows loaded: %d", len(metadata_lookup))

    if not selected:
        logging.warning("No OCR-needed PDF rows selected.")
        return 0

    llm = LLM(
        model=args.model,
        dtype=args.dtype,
        max_model_len=args.max_model_len,
        gpu_memory_utilization=args.gpu_memory_utilization,
        limit_mm_per_prompt={"image": args.max_pages},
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
        work_items: List[PdfWorkItem] = []
        oag_tables: List[Optional[Dict[str, Optional[str]]]] = []

        for row, pdf_path in batch_rows:
            notice_id = row.get("notice_id") or pdf_path.stem
            output_path = output_dir / f"{notice_id}.json"
            if output_path.exists() and not args.overwrite:
                append_csv_row(
                    manifest_path,
                    MANIFEST_FIELDS,
                    {
                        "notice_id": notice_id,
                        "input_pdf": str(pdf_path),
                        "output_path": str(output_path),
                        "status": "skipped_existing",
                        "error": "",
                        "input_mode": "pdf_images",
                        "text_length": row.get("text_length"),
                        "needs_ocr": row.get("needs_ocr"),
                        "model": args.model,
                    },
                )
                continue

            try:
                images, page_count, pages_truncated = render_pdf_pages(
                    pdf_path=pdf_path,
                    max_pages=args.max_pages,
                    render_dpi=args.render_dpi,
                    max_image_side=args.max_image_side,
                )
            except Exception as exc:
                logging.exception("Failed to render %s", pdf_path)
                row_out = {
                    "notice_id": notice_id,
                    "input_pdf": str(pdf_path),
                    "output_path": str(output_path),
                    "status": "failed_pdf_render",
                    "error": repr(exc),
                    "input_mode": "pdf_images",
                    "text_length": row.get("text_length"),
                    "needs_ocr": row.get("needs_ocr"),
                    "model": args.model,
                }
                append_csv_row(manifest_path, MANIFEST_FIELDS, row_out)
                append_csv_row(
                    review_queue_path,
                    REVIEW_FIELDS,
                    {
                        "notice_id": notice_id,
                        "input_pdf": str(pdf_path),
                        "output_path": str(output_path),
                        "reason": row_out["error"],
                        "model": args.model,
                    },
                )
                continue

            if not images:
                row_out = {
                    "notice_id": notice_id,
                    "input_pdf": str(pdf_path),
                    "output_path": str(output_path),
                    "status": "failed_pdf_render",
                    "error": "no_rendered_pages",
                    "input_mode": "pdf_images",
                    "page_count": page_count,
                    "rendered_pages": 0,
                    "pages_truncated": pages_truncated,
                    "render_dpi": args.render_dpi,
                    "max_image_side": args.max_image_side,
                    "text_length": row.get("text_length"),
                    "needs_ocr": row.get("needs_ocr"),
                    "model": args.model,
                }
                append_csv_row(manifest_path, MANIFEST_FIELDS, row_out)
                append_csv_row(
                    review_queue_path,
                    REVIEW_FIELDS,
                    {
                        "notice_id": notice_id,
                        "input_pdf": str(pdf_path),
                        "output_path": str(output_path),
                        "reason": "no_rendered_pages",
                        "model": args.model,
                    },
                )
                continue

            oag_table = normalize_oag_table_metadata(match_oag_metadata(row, metadata_lookup))
            metadata = build_metadata_for_prompt(
                row=row,
                pdf_path=pdf_path,
                oag_table=oag_table,
                page_count=page_count,
                rendered_pages=len(images),
                pages_truncated=pages_truncated,
            )
            prompt, prompt_tokens = build_multimodal_prompt(
                tokenizer=tokenizer,
                prompt_template=prompt_template,
                schema=schema,
                metadata=metadata,
                image_count=len(images),
            )
            work_items.append(
                PdfWorkItem(
                    row=row,
                    pdf_path=pdf_path,
                    output_path=output_path,
                    prompt=prompt,
                    prompt_tokens=prompt_tokens,
                    images=images,
                    page_count=page_count,
                    rendered_pages=len(images),
                    pages_truncated=pages_truncated,
                    render_dpi=args.render_dpi,
                    max_image_side=args.max_image_side,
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
        request_inputs = [
            {"prompt": item.prompt, "multi_modal_data": {"image": item.images}}
            for item in work_items
        ]
        try:
            outputs = llm.generate(request_inputs, sampling_params)
        except Exception as exc:
            logging.exception("vLLM generation failed for batch starting at %d", batch_start + 1)
            for item in work_items:
                row_out = {
                    "notice_id": item.row.get("notice_id") or item.pdf_path.stem,
                    "input_pdf": str(item.pdf_path),
                    "output_path": str(item.output_path),
                    "status": "failed_llm_call",
                    "error": repr(exc),
                    "input_mode": "pdf_images",
                    "page_count": item.page_count,
                    "rendered_pages": item.rendered_pages,
                    "pages_truncated": item.pages_truncated,
                    "render_dpi": item.render_dpi,
                    "max_image_side": item.max_image_side,
                    "text_length": item.row.get("text_length"),
                    "needs_ocr": item.row.get("needs_ocr"),
                    "model": args.model,
                    "prompt_tokens": item.prompt_tokens,
                }
                append_csv_row(manifest_path, MANIFEST_FIELDS, row_out)
                append_csv_row(
                    review_queue_path,
                    REVIEW_FIELDS,
                    {
                        "notice_id": row_out["notice_id"],
                        "input_pdf": row_out["input_pdf"],
                        "output_path": row_out["output_path"],
                        "reason": row_out["error"],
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
                        "input_pdf": manifest_row["input_pdf"],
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
