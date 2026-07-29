#!/usr/bin/env python3
"""
Maryland PDF-only benchmark breach notice extraction entrypoint.
"""

from __future__ import annotations

from pathlib import Path

from processed2_extraction_core import ExtractionRunConfig, run_extraction


MD_BENCHMARK_CONFIG = ExtractionRunConfig(
    script_name="extract_breach_info_md_benchmark.py",
    description=(
        "Extract Maryland benchmark breach notice JSON from Markdown files using "
        "only notice/PDF text as model evidence."
    ),
    schema_filename="test_schema_md_benchmark.json",
    prompt_filename="breach_extraction_prompt_md_benchmark.md",
    default_output_dir=Path("data") / "processed2" / "maryland" / "benchmark_model_json",
    log_filename="extract_breach_info_md_benchmark.log",
    response_schema_name="breach_notice_md_benchmark",
    default_state="Maryland",
    prompt_metadata_fields=(
        "notice_id",
        "raw_text_path",
        "source_pdf",
        "state",
        "was_truncated_by_script",
    ),
)


def main() -> None:
    run_extraction(MD_BENCHMARK_CONFIG)


if __name__ == "__main__":
    main()
