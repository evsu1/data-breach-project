#!/usr/bin/env python3
"""
Use Qwen vision to transcribe Delaware PDFs that native PyMuPDF marked as needing OCR.

The script renders only needs_ocr=True PDFs to page images, asks Qwen to
transcribe them to Markdown, and writes a combined manifest that points native
PDFs to their existing PyMuPDF Markdown and OCR-needed PDFs to Qwen Markdown.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from run_qwen_md import append_csv_row, output_token_count, read_csv_rows, resolve_path, setup_logging, truthy


DEFAULT_MODEL = "Qwen/Qwen2.5-VL-3B-Instruct"
DEFAULT_INPUT_MANIFEST = Path("/users/e/v/evsu1/data/interim/delaware_native_pdf_parse/manifest.csv")
DEFAULT_OUTPUT_DIR = Path("/users/e/v/evsu1/data/interim/delaware_qwen_ocr_markdown")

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
    prompt: str
    prompt_tokens: int
    images: List[Any]
    page_count: int
    rendered_pages: int
    pages_truncated: bool
    render_dpi: int
    max_image_side: int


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
                clean_row[field] = json.dumps(value, ensure_ascii=False) if isinstance(value, (list, dict)) else value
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
            "extraction_method": "qwen_pdf_images",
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
            "markdown_source": "qwen_pdf_images",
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
            page = doc.load_page(page_index)
            pixmap = page.get_pixmap(matrix=matrix, alpha=False)
            image = Image.open(io.BytesIO(pixmap.tobytes("png"))).convert("RGB")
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


def qwen_vision_placeholders(image_count: int) -> str:
    return "\n".join("<|vision_start|><|image_pad|><|vision_end|>" for _ in range(image_count))


def apply_chat_template(tokenizer: Any, messages: List[Dict[str, str]], **kwargs: Any) -> str:
    try:
        return tokenizer.apply_chat_template(messages, **kwargs, enable_thinking=False)
    except TypeError:
        return tokenizer.apply_chat_template(messages, **kwargs)


def build_prompt(tokenizer: Any, row: Dict[str, str], pdf_path: Path, image_count: int) -> Tuple[str, int]:
    metadata = {
        "notice_id": notice_id_from_row(row, pdf_path),
        "source_pdf": row.get("pdf_filename") or pdf_path.name,
        "source_pdf_path": str(pdf_path),
        "state": row.get("state") or "DE",
        "num_pages": row.get("num_pages"),
        "needs_ocr": row.get("needs_ocr"),
        "rendered_page_images": image_count,
    }
    user_text = f"""{qwen_vision_placeholders(image_count)}

Transcribe the supplied Delaware data breach notice page images into clean Markdown.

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
    messages = [
        {"role": "system", "content": "You are a careful OCR transcription assistant for scanned legal notices."},
        {"role": "user", "content": user_text},
    ]
    prompt = apply_chat_template(
        tokenizer,
        messages,
        tokenize=False,
        add_generation_prompt=True,
    )
    tokenized = tokenizer(prompt, add_special_tokens=False)
    return prompt, len(tokenized.get("input_ids", []))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Use Qwen vision to create Markdown for Delaware OCR-needed PDFs.")
    parser.add_argument("--input-manifest", type=Path, default=DEFAULT_INPUT_MANIFEST)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--batch-size", type=int, default=1)
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--max-pages", type=int, default=8)
    parser.add_argument("--render-dpi", type=int, default=144)
    parser.add_argument("--max-image-side", type=int, default=1600)
    parser.add_argument("--max-model-len", type=int, default=32768)
    parser.add_argument("--max-output-tokens", type=int, default=8192)
    parser.add_argument("--gpu-memory-utilization", type=float, default=0.90)
    parser.add_argument("--dtype", default="bfloat16")
    parser.add_argument("--log-level", default="INFO")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    output_dir: Path = args.output_dir
    markdown_dir = output_dir / "markdown"
    output_dir.mkdir(parents=True, exist_ok=True)
    markdown_dir.mkdir(parents=True, exist_ok=True)
    setup_logging(output_dir / "logs" / "run_qwen_ocr_to_md.log", args.log_level)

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

    manifest_path = output_dir / "manifest.csv"
    review_queue_path = output_dir / "review_queue.csv"
    raw_outputs_dir = output_dir / "raw_outputs"

    if not selected:
        logging.info("No OCR-needed rows selected; writing native-only combined manifest.")
        write_combined_manifest(manifest_rows, base_dirs, output_dir)
        return 0

    try:
        from vllm import LLM, SamplingParams
    except ImportError as exc:
        raise SystemExit("Missing dependency: vllm. Run this inside the local LLM environment.") from exc

    llm = LLM(
        model=args.model,
        dtype=args.dtype,
        max_model_len=args.max_model_len,
        gpu_memory_utilization=args.gpu_memory_utilization,
        limit_mm_per_prompt={"image": args.max_pages},
    )
    tokenizer = llm.get_tokenizer()
    sampling_params = SamplingParams(temperature=0.0, max_tokens=args.max_output_tokens)

    for batch_start in range(0, len(selected), max(args.batch_size, 1)):
        batch_rows = selected[batch_start : batch_start + max(args.batch_size, 1)]
        work_items: List[OcrWorkItem] = []

        for row, pdf_path in batch_rows:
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
                        "markdown_source": "qwen_pdf_images",
                        "original_needs_ocr": row.get("needs_ocr"),
                        "needs_ocr": "False",
                        "input_text_length": row.get("text_length"),
                        "model": args.model,
                        "created_utc": now_utc(),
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
                if not images:
                    raise RuntimeError("no_rendered_pages")
                prompt, prompt_tokens = build_prompt(tokenizer, row, pdf_path, len(images))
                work_items.append(
                    OcrWorkItem(
                        row=row,
                        pdf_path=pdf_path,
                        markdown_path=markdown_path,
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
            except Exception as exc:
                logging.exception("Failed to prepare OCR-to-Markdown for %s", pdf_path)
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
                        "markdown_source": "qwen_pdf_images",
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

        if not work_items:
            continue

        logging.info("Generating OCR Markdown batch %d-%d of %d", batch_start + 1, batch_start + len(work_items), len(selected))
        request_inputs = [{"prompt": item.prompt, "multi_modal_data": {"image": item.images}} for item in work_items]
        try:
            outputs = llm.generate(request_inputs, sampling_params)
        except Exception as exc:
            logging.exception("vLLM generation failed for batch starting at %d", batch_start + 1)
            for item in work_items:
                append_csv_row(
                    manifest_path,
                    MANIFEST_FIELDS,
                    {
                        "notice_id": notice_id_from_row(item.row, item.pdf_path),
                        "pdf_filename": item.row.get("pdf_filename") or item.pdf_path.name,
                        "pdf_path": str(item.pdf_path),
                        "markdown_path": str(item.markdown_path),
                        "status": "failed",
                        "error": repr(exc),
                        "markdown_source": "qwen_pdf_images",
                        "original_needs_ocr": item.row.get("needs_ocr"),
                        "needs_ocr": "False",
                        "input_text_length": item.row.get("text_length"),
                        "model": args.model,
                        "prompt_tokens": item.prompt_tokens,
                        "created_utc": now_utc(),
                    },
                )
            continue

        for item, request_output in zip(work_items, outputs):
            completion = request_output.outputs[0]
            raw_text = completion.text
            markdown_text = strip_markdown_fence(raw_text)
            finish_reason = str(getattr(completion, "finish_reason", "") or "")
            out_tokens = output_token_count(completion)
            notice_id = notice_id_from_row(item.row, item.pdf_path)

            item.markdown_path.write_text(markdown_text.rstrip() + "\n", encoding="utf-8")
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

            append_csv_row(
                manifest_path,
                MANIFEST_FIELDS,
                {
                    "notice_id": notice_id,
                    "pdf_filename": item.row.get("pdf_filename") or item.pdf_path.name,
                    "pdf_path": str(item.pdf_path),
                    "markdown_path": str(item.markdown_path),
                    "status": status,
                    "error": error,
                    "markdown_source": "qwen_pdf_images",
                    "original_needs_ocr": item.row.get("needs_ocr"),
                    "needs_ocr": "False",
                    "page_count": item.page_count,
                    "rendered_pages": item.rendered_pages,
                    "pages_truncated": item.pages_truncated,
                    "render_dpi": item.render_dpi,
                    "max_image_side": item.max_image_side,
                    "input_text_length": item.row.get("text_length"),
                    "output_text_length": len(markdown_text),
                    "model": args.model,
                    "finish_reason": finish_reason,
                    "prompt_tokens": item.prompt_tokens,
                    "output_tokens": out_tokens,
                    "created_utc": now_utc(),
                },
            )
            if status != "success":
                append_csv_row(
                    review_queue_path,
                    REVIEW_FIELDS,
                    {
                        "notice_id": notice_id,
                        "pdf_filename": item.row.get("pdf_filename") or item.pdf_path.name,
                        "pdf_path": str(item.pdf_path),
                        "markdown_path": str(item.markdown_path),
                        "reason": error or status,
                        "model": args.model,
                    },
                )

    write_combined_manifest(manifest_rows, base_dirs, output_dir)
    logging.info("Done. Markdown directory: %s", markdown_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
