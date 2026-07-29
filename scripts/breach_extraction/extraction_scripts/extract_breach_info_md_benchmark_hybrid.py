#!/usr/bin/env python3
"""
Maryland hybrid benchmark breach notice extraction entrypoint.
"""

from __future__ import annotations

from pathlib import Path

from hybrid_extraction_core import HybridExtractionRunConfig, run_hybrid_extraction


MD_BENCHMARK_HYBRID_CONFIG = HybridExtractionRunConfig(
    script_name="extract_breach_info_md_benchmark_hybrid.py",
    description=(
        "Extract Maryland benchmark breach notice JSON from parser-readable Markdown, "
        "falling back to raw PDF file input when the parser manifest marks a notice as OCR-needed."
    ),
    schema_filename="test_schema_md_benchmark.json",
    prompt_filename="breach_extraction_prompt_md_benchmark.md",
    default_manifest_csv=Path("data") / "interim" / "maryland" / "manifest.csv",
    default_output_dir=Path("data") / "processed2" / "maryland" / "benchmark_model_json_hybrid",
    log_filename="extract_breach_info_md_benchmark_hybrid.log",
    response_schema_name="breach_notice_md_benchmark_hybrid",
    default_state="Maryland",
)


def main() -> None:
    run_hybrid_extraction(MD_BENCHMARK_HYBRID_CONFIG)


if __name__ == "__main__":
    main()
