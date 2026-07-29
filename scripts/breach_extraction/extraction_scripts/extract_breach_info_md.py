#!/usr/bin/env python3
"""
Maryland metadata-enabled direct-PDF breach notice extraction entrypoint.
"""

from __future__ import annotations

from pathlib import Path

from pdf_extraction_core import PdfExtractionRunConfig, run_pdf_extraction


MD_PDF_CONFIG = PdfExtractionRunConfig(
    script_name="extract_breach_info_md.py",
    description=(
        "Extract Maryland breach notice JSON directly from raw PDF files, using "
        "Maryland OAG table metadata as supporting/fallback evidence when available."
    ),
    schema_filename="test_schema_md.json",
    prompt_filename="breach_extraction_prompt_md_enriched_pdf.md",
    default_input_dir=Path("data") / "maryland" / "raw_pdfs",
    default_output_dir=Path("data") / "processed2" / "maryland" / "model_json_pdf",
    log_filename="extract_breach_info_md.log",
    response_schema_name="breach_notice_md_pdf",
    default_state="Maryland",
    evidence_instruction=(
        "Use the attached PDF as primary evidence. Use Maryland OAG table metadata "
        "as supporting or fallback evidence when the PDF is scanned, incomplete, "
        "ambiguous, or missing the relevant field. Do not use external sources."
    ),
    allow_oag_table_metadata=True,
    default_metadata_csv=Path("data") / "maryland" / "metadata" / "md_completed_pdf_downloads.csv",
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
    run_pdf_extraction(MD_PDF_CONFIG)


if __name__ == "__main__":
    main()
