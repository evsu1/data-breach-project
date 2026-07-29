#!/usr/bin/env python3
"""
Run GLM-OCR on Maryland PDFs flagged as needing OCR.

This script reads the native parser manifest/review queue, runs the GLM-OCR
CLI for rows where needs_ocr is true, and writes a small manifest around the
OCR Markdown outputs. It intentionally does not perform final breach-schema
extraction.
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import shlex
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional


DEFAULT_INPUT_CSV = Path("/users/e/v/evsu1/data/interim/maryland_native_pdf_parse/manifest.csv")
DEFAULT_OUTPUT_DIR = Path("/users/e/v/evsu1/data/interim/maryland_glm_ocr")
DEFAULT_MODEL = "zai-org/GLM-OCR"


MANIFEST_FIELDS = [
    "notice_id",
    "pdf_path",
    "status",
    "error",
    "output_dir",
    "markdown_path",
    "ocr_text_length",
    "json_paths",
    "model",
    "command",
    "created_utc",
]

REVIEW_FIELDS = [
    "notice_id",
    "pdf_path",
    "status",
    "error",
    "output_dir",
    "created_utc",
]


def now_utc() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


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


def read_rows(input_csv: Path) -> List[Dict[str, str]]:
    if not input_csv.exists():
        raise FileNotFoundError(f"Input CSV does not exist: {input_csv}")
    with input_csv.open("r", newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def find_project_root(start_path: Path) -> Optional[Path]:
    for candidate in [start_path, *start_path.parents]:
        if (candidate / "scripts").is_dir() and (candidate / "local_LLMs").is_dir():
            return candidate
    return None


def resolve_pdf_path(raw_path: str, project_root: Optional[Path]) -> Path:
    pdf_path = Path(raw_path)
    if pdf_path.is_absolute():
        return pdf_path

    candidates = [Path.cwd() / pdf_path]
    if project_root is not None:
        candidates.append(project_root / pdf_path)

    for candidate in candidates:
        if candidate.exists():
            return candidate
    return pdf_path


def select_ocr_rows(
    rows: Iterable[Dict[str, str]],
    needs_ocr_column: str,
) -> List[Dict[str, str]]:
    selected: List[Dict[str, str]] = []
    for row in rows:
        if needs_ocr_column not in row:
            selected.append(row)
        elif truthy(row.get(needs_ocr_column)):
            selected.append(row)
    return selected


def find_markdown_files(path: Path) -> List[Path]:
    patterns = ["*.md", "*.markdown"]
    files: List[Path] = []
    for pattern in patterns:
        files.extend(path.rglob(pattern))
    return sorted(set(files), key=lambda item: (item.stat().st_size, str(item)), reverse=True)


def write_process_logs(doc_output_dir: Path, stdout: str, stderr: str) -> None:
    doc_output_dir.mkdir(parents=True, exist_ok=True)
    (doc_output_dir / "glmocr_stdout.txt").write_text(stdout or "", encoding="utf-8")
    (doc_output_dir / "glmocr_stderr.txt").write_text(stderr or "", encoding="utf-8")


def build_glmocr_command(
    glmocr_bin: str,
    pdf_path: Path,
    doc_output_dir: Path,
    config_path: Optional[Path],
    log_level: Optional[str],
) -> List[str]:
    command = [
        glmocr_bin,
        "parse",
        str(pdf_path),
        "--output",
        str(doc_output_dir),
    ]
    if config_path is not None:
        command.extend(["--config", str(config_path)])
    if log_level:
        command.extend(["--log-level", log_level])
    return command


def process_one_pdf(
    row: Dict[str, str],
    args: argparse.Namespace,
    output_dir: Path,
    project_root: Optional[Path],
) -> Dict[str, Any]:
    notice_id = row.get(args.notice_id_column, "").strip()
    raw_pdf_path = row.get(args.pdf_path_column, "").strip()
    created_utc = now_utc()

    if not notice_id:
        notice_id = Path(raw_pdf_path).stem.lower().replace("-", "_")
    if not raw_pdf_path:
        return {
            "notice_id": notice_id,
            "pdf_path": "",
            "status": "failed",
            "error": f"missing_pdf_path_column={args.pdf_path_column}",
            "output_dir": "",
            "created_utc": created_utc,
        }

    pdf_path = resolve_pdf_path(raw_pdf_path, project_root)
    doc_output_dir = output_dir / "documents" / notice_id
    markdown_dir = output_dir / "markdown"
    markdown_dir.mkdir(parents=True, exist_ok=True)
    combined_markdown_path = markdown_dir / f"{notice_id}.md"

    if combined_markdown_path.exists() and not args.overwrite:
        text_length = len(combined_markdown_path.read_text(encoding="utf-8", errors="replace"))
        return {
            "notice_id": notice_id,
            "pdf_path": str(pdf_path),
            "status": "skipped_existing",
            "error": "",
            "output_dir": str(doc_output_dir),
            "markdown_path": str(combined_markdown_path),
            "ocr_text_length": text_length,
            "json_paths": [],
            "model": DEFAULT_MODEL,
            "command": "",
            "created_utc": created_utc,
        }

    if not pdf_path.exists():
        return {
            "notice_id": notice_id,
            "pdf_path": str(pdf_path),
            "status": "failed",
            "error": "pdf_not_found",
            "output_dir": str(doc_output_dir),
            "created_utc": created_utc,
        }

    command = build_glmocr_command(
        glmocr_bin=args.glmocr_bin,
        pdf_path=pdf_path,
        doc_output_dir=doc_output_dir,
        config_path=args.config,
        log_level=args.glmocr_log_level,
    )
    command_text = shlex.join(command)

    if args.dry_run:
        return {
            "notice_id": notice_id,
            "pdf_path": str(pdf_path),
            "status": "dry_run",
            "error": "",
            "output_dir": str(doc_output_dir),
            "markdown_path": "",
            "ocr_text_length": "",
            "json_paths": [],
            "model": DEFAULT_MODEL,
            "command": command_text,
            "created_utc": created_utc,
        }

    doc_output_dir.mkdir(parents=True, exist_ok=True)
    try:
        completed = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=args.timeout_seconds if args.timeout_seconds > 0 else None,
        )
    except FileNotFoundError:
        return {
            "notice_id": notice_id,
            "pdf_path": str(pdf_path),
            "status": "failed",
            "error": (
                f"glmocr executable not found: {args.glmocr_bin}. "
                "Install with: pip install \"glmocr[selfhosted]\""
            ),
            "output_dir": str(doc_output_dir),
            "model": DEFAULT_MODEL,
            "command": command_text,
            "created_utc": created_utc,
        }
    except subprocess.TimeoutExpired as exc:
        write_process_logs(doc_output_dir, exc.stdout or "", exc.stderr or "")
        return {
            "notice_id": notice_id,
            "pdf_path": str(pdf_path),
            "status": "failed",
            "error": f"timeout_after_seconds={args.timeout_seconds}",
            "output_dir": str(doc_output_dir),
            "model": DEFAULT_MODEL,
            "command": command_text,
            "created_utc": created_utc,
        }

    write_process_logs(doc_output_dir, completed.stdout, completed.stderr)
    if completed.returncode != 0:
        return {
            "notice_id": notice_id,
            "pdf_path": str(pdf_path),
            "status": "failed",
            "error": f"glmocr_returncode={completed.returncode}",
            "output_dir": str(doc_output_dir),
            "model": DEFAULT_MODEL,
            "command": command_text,
            "created_utc": created_utc,
        }

    markdown_files = find_markdown_files(doc_output_dir)
    json_paths = [str(path) for path in sorted(doc_output_dir.rglob("*.json"))]
    if not markdown_files:
        return {
            "notice_id": notice_id,
            "pdf_path": str(pdf_path),
            "status": "failed",
            "error": "no_markdown_output_found",
            "output_dir": str(doc_output_dir),
            "markdown_path": "",
            "ocr_text_length": 0,
            "json_paths": json_paths,
            "model": DEFAULT_MODEL,
            "command": command_text,
            "created_utc": created_utc,
        }

    source_markdown = markdown_files[0]
    shutil.copyfile(source_markdown, combined_markdown_path)
    text_length = len(combined_markdown_path.read_text(encoding="utf-8", errors="replace"))
    status = "success" if text_length > 0 else "success_empty_markdown"

    return {
        "notice_id": notice_id,
        "pdf_path": str(pdf_path),
        "status": status,
        "error": "" if status == "success" else "empty_markdown",
        "output_dir": str(doc_output_dir),
        "markdown_path": str(combined_markdown_path),
        "ocr_text_length": text_length,
        "json_paths": json_paths,
        "model": DEFAULT_MODEL,
        "command": command_text,
        "created_utc": created_utc,
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run GLM-OCR on Maryland PDFs flagged as needing OCR."
    )
    parser.add_argument("--input-csv", type=Path, default=DEFAULT_INPUT_CSV)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--pdf-path-column", default="pdf_path")
    parser.add_argument("--notice-id-column", default="notice_id")
    parser.add_argument("--needs-ocr-column", default="needs_ocr")
    parser.add_argument("--config", type=Path, default=None, help="Optional GLM-OCR config.yaml path.")
    parser.add_argument("--glmocr-bin", default="glmocr")
    parser.add_argument("--glmocr-log-level", default=None)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--timeout-seconds",
        type=int,
        default=0,
        help="Per-PDF timeout. 0 means no timeout.",
    )
    parser.add_argument("--log-level", default="INFO")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    output_dir: Path = args.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    setup_logging(output_dir / "logs" / "run_glm_ocr.log", args.log_level)

    rows = read_rows(args.input_csv)
    selected_rows = select_ocr_rows(rows, args.needs_ocr_column)
    if args.limit is not None:
        selected_rows = selected_rows[: args.limit]

    logging.info("Input CSV: %s", args.input_csv)
    logging.info("Rows in CSV: %d", len(rows))
    logging.info("Rows selected for OCR: %d", len(selected_rows))
    logging.info("Output directory: %s", output_dir)

    if not selected_rows:
        logging.warning("No OCR rows selected.")
        return 0

    project_root = find_project_root(Path(__file__).resolve())
    manifest_path = output_dir / "manifest.csv"
    review_queue_path = output_dir / "review_queue.csv"

    for index, row in enumerate(selected_rows, start=1):
        notice_id = row.get(args.notice_id_column, "").strip() or f"row_{index}"
        logging.info("[%d/%d] OCR %s", index, len(selected_rows), notice_id)
        result = process_one_pdf(row, args, output_dir, project_root)
        append_csv_row(manifest_path, MANIFEST_FIELDS, result)
        if result.get("status") not in {"success", "skipped_existing", "dry_run"}:
            append_csv_row(review_queue_path, REVIEW_FIELDS, result)

    logging.info("Done. Manifest: %s", manifest_path)
    logging.info("Review queue: %s", review_queue_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
