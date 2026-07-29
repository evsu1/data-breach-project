#!/usr/bin/env python3
"""
California processed2 breach notice extraction entrypoint.
"""

from __future__ import annotations

from pathlib import Path

from processed2_extraction_core import ExtractionRunConfig, run_extraction


CA_CONFIG = ExtractionRunConfig(
    script_name="extract_breach_info_ca.py",
    description="Extract California processed2 breach notice JSON from Markdown files using the OpenAI API.",
    schema_filename="test_schema_ca.json",
    prompt_filename="breach_extraction_prompt_processed2.md",
    default_output_dir=Path("data") / "processed2" / "california" / "model_json",
    log_filename="extract_breach_info_ca.log",
    response_schema_name="breach_notice_ca_processed2",
    default_state="California",
)


def main() -> None:
    run_extraction(CA_CONFIG)


if __name__ == "__main__":
    main()
