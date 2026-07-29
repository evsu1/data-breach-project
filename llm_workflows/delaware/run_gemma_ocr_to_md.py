#!/usr/bin/env python3
"""
Use Gemma 4 vision to OCR Delaware PDFs that native PyMuPDF marked as needing OCR.

The script renders only needs_ocr=True PDFs to page images, asks Gemma to
transcribe them to Markdown, and writes a combined manifest that points native
PDFs to their existing PyMuPDF Markdown and OCR-needed PDFs to Gemma Markdown.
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
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from run_qwen_md import append_csv_row, read_csv_rows, resolve_path, setup_logging, truthy


DEFAULT_MODEL = "google/gemma-4-12B-it"
DEFAULT_INPUT_MANIFEST = Path("/users/e/v/evsu1/data/interim/delaware_native_pdf_parse/manifest.csv")
DEFAULT_OUTPUT_DIR = Path("/users/e/v/evsu1/data/interim/delaware_gemma_ocr_markdown")

MANIFEST_FIELDS = [
    "notice_id",
    "pdf_filename",
    "pdf_path",
    "markdown_path",
    "status",
    "error",
    "markdown_source",
    "original_needs_ocr",
    "needs_ocr",
    "page_count",
    "rendered_pages",
    "pages_truncated",
    "render_dpi",
    "max_image_side",
    "input_text_length",
    "output_text_length",
    "model",
    "finish_reason",
    "prompt_tokens",
    "output_tokens",
    "created_utc",
]

REVIEW_FIELDS = [
    "notice_id",
    "pdf_filename",
    "pdf_path",
    "markdown_path",
    "reason",
    "model",
]


@dataclass(frozen=True)
class OcrWorkItem:
    row: Dict[str, str]
    pdf_path: Path
    markdown_path: Path
    images: List[Any]
    page_count: int
    rendered_pages: int
    pages_truncated: bool
    prompt_tokens: int


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def write_csv(path: Path, fieldnames: Sequence[str], rows: Iterable[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            clean_row: Dict[str, Any] = {}
            for field in fieldnames:
                value = row.get(field, "")
                if isinstance(value, (list, dict)):
                    clean_row[field] = json.dumps(value, ensure_ascii=False)
                else:
                    clean_row[field] = value
            writer.writerow(clean_row)


def notice_id_from_row(row: Dict[str, str], pdf_path: Optional[Path] = None) -> str:
    if row.get("notice_id"):
        return row["notice_id"]
    if pdf_path is not None:
        return pdf_path.stem.lower().replace("-", "_")
    if row.get("pdf_filename"):
        return Path(row["pdf_filename"]).stem.lower().replace("-", "_")
    if row.get("pdf_path"):
        return Path(row["pdf_path"]).stem.lower().replace("-", "_")
    return "unknown_notice"


def select_ocr_rows(rows: List[Dict[str, str]], base_dirs: Iterable[Path]) -> List[Tuple[Dict[str, str], Path]]:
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


def native_combined_rows(rows: List[Dict[str, str]], base_dirs: Iterable[Path]) -> List[Dict[str, Any]]:
    combined: List[Dict[str, Any]] = []
    for row in rows:
        if row.get("parse_status") != "success" or truthy(row.get("needs_ocr")):
            continue
        markdown_raw = row.get("markdown_path", "")
        if not markdown_raw:
            continue
        markdown_path = resolve_path(markdown_raw, base_dirs)
        if not markdown_path.exists() or markdown_path.stat().st_size == 0:
            continue
        combined_row = dict(row)
        combined_row["markdown_path"] = str(markdown_path)
        combined_row["markdown_source"] = "native_pymupdf"
        combined_row["original_needs_ocr"] = row.get("needs_ocr")
        combined_row["needs_ocr"] = "False"
        combined.append(combined_row)
    return combined


def successful_ocr_combined_rows(ocr_manifest_path: Path) -> List[Dict[str, Any]]:
    if not ocr_manifest_path.exists():
        return []
    rows_by_notice_id: Dict[str, Dict[str, Any]] = {}
    for row in read_csv_rows(ocr_manifest_path):
        if row.get("status") not in {"success", "success_with_review"}:
            continue
        markdown_path = Path(row.get("markdown_path", ""))
        if not markdown_path.exists() or markdown_path.stat().st_size == 0:
            continue
        notice_id = row.get("notice_id", "")
        rows_by_notice_id[notice_id] = {
            "notice_id": notice_id,
            "state": "DE",
            "pdf_filename": row.get("pdf_filename", ""),
            "pdf_path": row.get("pdf_path", ""),
            "file_size_bytes": "",
            "sha256": "",
            "extraction_method": "gemma_pdf_images",
            "parse_status": "success",
            "num_pages": row.get("page_count", ""),
            "nonempty_pages": row.get("rendered_pages", ""),
            "text_length": row.get("output_text_length", ""),
            "avg_chars_per_page": "",
            "replacement_char_count": "",
            "replacement_char_ratio": "",
            "probably_scanned": "True",
            "suspicious_low_text": "",
            "needs_ocr": "False",
            "original_needs_ocr": "True",
            "review_reasons": "",
            "section_count": "",
            "markdown_path": str(markdown_path),
            "sections_json_path": "",
            "markdown_source": "gemma_pdf_images",
            "created_utc": row.get("created_utc", ""),
        }
    return list(rows_by_notice_id.values())


def write_combined_manifest(native_manifest_rows: List[Dict[str, str]], base_dirs: Iterable[Path], output_dir: Path) -> Path:
    native_rows = native_combined_rows(native_manifest_rows, base_dirs)
    ocr_rows = successful_ocr_combined_rows(output_dir / "manifest.csv")
    combined_rows = ocr_rows + native_rows

    fieldnames: List[str] = []
    preferred = [
        "notice_id",
        "state",
        "pdf_filename",
        "pdf_path",
        "parse_status",
        "markdown_path",
        "markdown_source",
        "needs_ocr",
        "original_needs_ocr",
        "text_length",
        "num_pages",
        "created_utc",
    ]
    for field in preferred:
        if any(field in row for row in combined_rows):
            fieldnames.append(field)
    for row in combined_rows:
        for field in row:
            if field not in fieldnames:
                fieldnames.append(field)

    combined_path = output_dir / "combined_native_and_ocr_manifest.csv"
    write_csv(combined_path, fieldnames, combined_rows)
    logging.info("Combined manifest rows: %d", len(combined_rows))
    logging.info("Combined manifest: %s", combined_path)
    return combined_path


def render_pdf_pages(
    pdf_path: Path,
    max_pages: int,
    render_dpi: int,
    max_image_side: int,
) -> Tuple[List[Any], int, bool]:
    try:
        import fitz
        from PIL import Image
    except ImportError as exc:
        raise RuntimeError("PDF rendering requires PyMuPDF and Pillow.") from exc

    images: List[Any] = []
    scale = render_dpi / 72
    matrix = fitz.Matrix(scale, scale)
    with fitz.open(pdf_path) as doc:
        page_count = len(doc)
        for page_index in range(min(page_count, max_pages)):
            pixmap = doc.load_page(page_index).get_pixmap(matrix=matrix, alpha=False)
            image = Image.frombytes("RGB", [pixmap.width, pixmap.height], pixmap.samples)
            if max_image_side and max(image.size) > max_image_side:
                image.thumbnail((max_image_side, max_image_side), Image.Resampling.LANCZOS)
            images.append(image.copy())
    return images, page_count, page_count > len(images)


def strip_markdown_fence(text: str) -> str:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].strip().startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()
    return cleaned


def build_ocr_messages(row: Dict[str, str], pdf_path: Path, image_count: int) -> List[Dict[str, Any]]:
    metadata = {
        "notice_id": notice_id_from_row(row, pdf_path),
        "source_pdf": row.get("pdf_filename") or pdf_path.name,
        "source_pdf_path": str(pdf_path),
        "state": row.get("state") or "DE",
        "num_pages": row.get("num_pages"),
        "needs_ocr": row.get("needs_ocr"),
        "rendered_page_images": image_count,
    }
    text = f"""Transcribe the supplied Delaware data breach notice page images into clean Markdown.

Document metadata:
{json.dumps(metadata, ensure_ascii=False, indent=2)}

Rules:
- Preserve the main notice text, headings, dates, organization names, tables, and lists.
- Preserve page order.
- Do not summarize.
- Do not extract JSON.
- Do not add commentary, explanations, or a thinking process.
- Ignore visual artifacts that are clearly page borders, barcodes, or blank margins.
- If a section is unreadable, write `[UNREADABLE]` at that location.
- Return only Markdown text.
"""
    content: List[Dict[str, Any]] = [{"type": "image", "image": None} for _ in range(image_count)]
    content.append({"type": "text", "text": text})
    return [
        {"role": "system", "content": "You are a careful OCR transcription assistant for scanned legal notices."},
        {"role": "user", "content": content},
    ]


def apply_chat_template(processor: Any, messages: List[Dict[str, Any]], **kwargs: Any) -> Any:
    try:
        return processor.apply_chat_template(messages, **kwargs, enable_thinking=False)
    except TypeError:
        return processor.apply_chat_template(messages, **kwargs)


def prepare_inputs(processor: Any, messages: List[Dict[str, Any]], images: List[Any], device: Any) -> Tuple[Any, int]:
    image_iter = iter(images)
    prepared_messages: List[Dict[str, Any]] = []
    for message in messages:
        content = message.get("content")
        if isinstance(content, list):
            prepared_content: List[Dict[str, Any]] = []
            for item in content:
                if item.get("type") == "image":
                    prepared_content.append({"type": "image", "image": next(image_iter)})
                else:
                    prepared_content.append(item)
            prepared_messages.append({"role": message.get("role"), "content": prepared_content})
        else:
            prepared_messages.append(message)

    inputs = apply_chat_template(
        processor,
        prepared_messages,
        tokenize=True,
        return_dict=True,
        return_tensors="pt",
        add_generation_prompt=True,
    )
    inputs = inputs.to(device)
    input_len = inputs["input_ids"].shape[-1]
    return inputs, input_len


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


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Use Gemma 4 vision to create Markdown for Delaware OCR-needed PDFs.")
    parser.add_argument("--input-manifest", type=Path, default=DEFAULT_INPUT_MANIFEST)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--max-pages", type=int, default=12)
    parser.add_argument("--render-dpi", type=int, default=144)
    parser.add_argument("--max-image-side", type=int, default=1600)
    parser.add_argument("--max-new-tokens", type=int, default=8192)
    parser.add_argument("--torch-dtype", default="auto")
    parser.add_argument("--device-map", default="auto")
    parser.add_argument("--log-level", default="INFO")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    output_dir: Path = args.output_dir
    markdown_dir = output_dir / "markdown"
    output_dir.mkdir(parents=True, exist_ok=True)
    markdown_dir.mkdir(parents=True, exist_ok=True)
    setup_logging(output_dir / "logs" / "run_gemma_ocr_to_md.log", args.log_level)

    manifest_rows = read_csv_rows(args.input_manifest)
    base_dirs = [Path("/users/e/v/evsu1"), args.input_manifest.parent]
    selected = select_ocr_rows(manifest_rows, base_dirs)
    if args.limit is not None:
        selected = selected[: args.limit]

    logging.info("Input manifest: %s", args.input_manifest)
    logging.info("Rows in manifest: %d", len(manifest_rows))
    logging.info("Selected OCR-needed rows: %d", len(selected))
    logging.info("Output directory: %s", output_dir)
    logging.info("Model: %s", args.model)

    if not selected:
        logging.info("No OCR-needed rows selected; writing native-only combined manifest.")
        write_combined_manifest(manifest_rows, base_dirs, output_dir)
        return 0

    try:
        import torch
        from transformers import AutoModelForMultimodalLM, AutoProcessor
    except ImportError as exc:
        raise SystemExit("Missing dependency. Install transformers, torch, accelerate, PyMuPDF, and Pillow.") from exc

    processor = AutoProcessor.from_pretrained(args.model)
    model_kwargs: Dict[str, Any] = {"device_map": args.device_map}
    if args.torch_dtype != "auto":
        model_kwargs["torch_dtype"] = getattr(torch, args.torch_dtype)
    else:
        model_kwargs["dtype"] = "auto"
    model = AutoModelForMultimodalLM.from_pretrained(args.model, **model_kwargs)
    model.eval()

    manifest_path = output_dir / "manifest.csv"
    review_queue_path = output_dir / "review_queue.csv"
    raw_outputs_dir = output_dir / "raw_outputs"

    for index, (row, pdf_path) in enumerate(selected, start=1):
        notice_id = notice_id_from_row(row, pdf_path)
        markdown_path = markdown_dir / f"{notice_id}.md"
        if markdown_path.exists() and markdown_path.stat().st_size > 0 and not args.overwrite:
            append_csv_row(
                manifest_path,
                MANIFEST_FIELDS,
                {
                    "notice_id": notice_id,
                    "pdf_filename": row.get("pdf_filename") or pdf_path.name,
                    "pdf_path": str(pdf_path),
                    "markdown_path": str(markdown_path),
                    "status": "skipped_existing",
                    "markdown_source": "gemma_pdf_images",
                    "original_needs_ocr": row.get("needs_ocr"),
                    "needs_ocr": "False",
                    "input_text_length": row.get("text_length"),
                    "model": args.model,
                    "created_utc": now_utc(),
                },
            )
            continue

        logging.info("[%d/%d] Rendering %s", index, len(selected), pdf_path.name)
        try:
            images, page_count, pages_truncated = render_pdf_pages(
                pdf_path=pdf_path,
                max_pages=args.max_pages,
                render_dpi=args.render_dpi,
                max_image_side=args.max_image_side,
            )
            if not images:
                raise RuntimeError("no_rendered_pages")

            messages = build_ocr_messages(row, pdf_path, len(images))
            inputs, input_len = prepare_inputs(processor, messages, images, model.device)
            prompt_tokens = int(inputs["input_ids"].shape[-1])
            with torch.inference_mode():
                outputs = model.generate(**inputs, max_new_tokens=args.max_new_tokens, do_sample=False)
            generated_ids = outputs[0][input_len:]
            raw_text = decode_response(processor, generated_ids)
            markdown_text = strip_markdown_fence(raw_text)
            finish_reason = "length" if output_token_count(generated_ids) >= args.max_new_tokens else "stop"

            markdown_path.write_text(markdown_text.rstrip() + "\n", encoding="utf-8")
            raw_outputs_dir.mkdir(parents=True, exist_ok=True)
            (raw_outputs_dir / f"{notice_id}.txt").write_text(raw_text, encoding="utf-8")

            status = "success"
            error = ""
            if len(markdown_text.strip()) < 100:
                status = "success_with_review"
                error = "very_short_markdown"
            if finish_reason == "length":
                status = "success_with_review"
                error = (error + "; " if error else "") + "finish_reason_length"

            manifest_row = {
                "notice_id": notice_id,
                "pdf_filename": row.get("pdf_filename") or pdf_path.name,
                "pdf_path": str(pdf_path),
                "markdown_path": str(markdown_path),
                "status": status,
                "error": error,
                "markdown_source": "gemma_pdf_images",
                "original_needs_ocr": row.get("needs_ocr"),
                "needs_ocr": "False",
                "page_count": page_count,
                "rendered_pages": len(images),
                "pages_truncated": pages_truncated,
                "render_dpi": args.render_dpi,
                "max_image_side": args.max_image_side,
                "input_text_length": row.get("text_length"),
                "output_text_length": len(markdown_text),
                "model": args.model,
                "finish_reason": finish_reason,
                "prompt_tokens": prompt_tokens,
                "output_tokens": output_token_count(generated_ids),
                "created_utc": now_utc(),
            }
            append_csv_row(manifest_path, MANIFEST_FIELDS, manifest_row)
            if status != "success":
                append_csv_row(
                    review_queue_path,
                    REVIEW_FIELDS,
                    {
                        "notice_id": notice_id,
                        "pdf_filename": row.get("pdf_filename") or pdf_path.name,
                        "pdf_path": str(pdf_path),
                        "markdown_path": str(markdown_path),
                        "reason": error or status,
                        "model": args.model,
                    },
                )
        except Exception as exc:
            logging.exception("Failed OCR-to-Markdown for %s", pdf_path)
            append_csv_row(
                manifest_path,
                MANIFEST_FIELDS,
                {
                    "notice_id": notice_id,
                    "pdf_filename": row.get("pdf_filename") or pdf_path.name,
                    "pdf_path": str(pdf_path),
                    "markdown_path": str(markdown_path),
                    "status": "failed",
                    "error": repr(exc),
                    "markdown_source": "gemma_pdf_images",
                    "original_needs_ocr": row.get("needs_ocr"),
                    "needs_ocr": "False",
                    "input_text_length": row.get("text_length"),
                    "model": args.model,
                    "created_utc": now_utc(),
                },
            )
            append_csv_row(
                review_queue_path,
                REVIEW_FIELDS,
                {
                    "notice_id": notice_id,
                    "pdf_filename": row.get("pdf_filename") or pdf_path.name,
                    "pdf_path": str(pdf_path),
                    "markdown_path": str(markdown_path),
                    "reason": repr(exc),
                    "model": args.model,
                },
            )

    write_combined_manifest(manifest_rows, base_dirs, output_dir)
    logging.info("Done. Markdown directory: %s", markdown_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
