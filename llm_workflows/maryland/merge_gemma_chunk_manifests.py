#!/usr/bin/env python3
"""Merge Maryland Gemma per-chunk manifests after Slurm array extraction."""

from __future__ import annotations

import argparse
import csv
from pathlib import Path
from typing import Dict, Iterable, List, Sequence

from run_qwen_md import MANIFEST_FIELDS, REVIEW_FIELDS


DEFAULT_OUTPUT_DIR = Path("/users/e/v/evsu1/data/processed2/maryland/gemma_json")


def read_rows(path: Path) -> List[Dict[str, str]]:
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def write_rows(path: Path, fieldnames: Sequence[str], rows: Iterable[Dict[str, str]]) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
            count += 1
    return count


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Merge Maryland Gemma chunk manifest CSVs.")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--chunk-dir", type=Path, default=None)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    output_dir: Path = args.output_dir
    chunk_dir: Path = args.chunk_dir or output_dir / "chunk_manifests"

    chunk_paths = sorted(path for path in chunk_dir.glob("chunk_*_of_*") if path.is_dir())
    if not chunk_paths:
        raise SystemExit(f"No chunk manifest directories found under: {chunk_dir}")

    manifest_rows: List[Dict[str, str]] = []
    review_rows: List[Dict[str, str]] = []
    for chunk_path in chunk_paths:
        manifest_rows.extend(read_rows(chunk_path / "extraction_manifest.csv"))
        review_rows.extend(read_rows(chunk_path / "review_queue.csv"))

    manifest_count = write_rows(output_dir / "extraction_manifest.csv", MANIFEST_FIELDS, manifest_rows)
    review_count = write_rows(output_dir / "review_queue.csv", REVIEW_FIELDS, review_rows)

    print(f"Merged chunk directories: {len(chunk_paths)}")
    print(f"Merged manifest rows: {manifest_count}")
    print(f"Merged review rows: {review_count}")
    print(f"Manifest: {output_dir / 'extraction_manifest.csv'}")
    print(f"Review queue: {output_dir / 'review_queue.csv'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
