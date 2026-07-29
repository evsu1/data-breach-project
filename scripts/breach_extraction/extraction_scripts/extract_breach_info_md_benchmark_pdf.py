#!/usr/bin/env python3
"""
Maryland direct-PDF benchmark breach notice extraction entrypoint.
"""

from __future__ import annotations

from pathlib import Path

from pdf_extraction_core import PdfExtractionRunConfig, run_pdf_extraction


MD_BENCHMARK_PDF_CONFIG = PdfExtractionRunConfig(
    script_name="extract_breach_info_md_benchmark_pdf.py",
    description=(
        "Extract Maryland benchmark breach notice JSON directly from raw PDF files "
        "using only the PDF and neutral provenance metadata as model evidence."
    ),
    schema_filename="test_schema_md_benchmark.json",
    prompt_filename="breach_extraction_prompt_md_benchmark.md",
    default_input_dir=Path("data") / "maryland" / "raw_pdfs",
    default_output_dir=Path("data") / "processed2" / "maryland" / "benchmark_model_json_pdf",
    log_filename="extract_breach_info_md_benchmark_pdf.log",
    response_schema_name="breach_notice_md_benchmark_pdf",
    default_state="Maryland",
    prompt_metadata_fields=(
        "notice_id",
        "source_pdf",
        "input_pdf_path",
        "state",
        "pdf_sha256",
        "file_size_bytes",
    ),
)


def main() -> None:
    run_pdf_extraction(MD_BENCHMARK_PDF_CONFIG)


if __name__ == "__main__":
    main()
