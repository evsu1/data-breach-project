#!/usr/bin/env python3
"""
Compare two directories of breach extraction JSON outputs.

Default comparison:
    all-PDF Maryland benchmark output vs hybrid Maryland benchmark output.
"""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
from typing import Any, Dict, Iterable, List, Tuple


DEFAULT_LEFT_DIR = Path("data") / "processed2" / "maryland" / "benchmark_model_json_pdf"
DEFAULT_RIGHT_DIR = Path("data") / "processed2" / "maryland" / "benchmark_model_json_hybrid"
DEFAULT_DIFF_CSV = (
    Path("data")
    / "processed2"
    / "maryland"
    / "comparisons"
    / "hybrid_vs_pdf_field_diff.csv"
)
DEFAULT_SUMMARY_CSV = (
    Path("data")
    / "processed2"
    / "maryland"
    / "comparisons"
    / "hybrid_vs_pdf_summary.csv"
)


def load_json(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def stable_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def display_value(value: Any) -> str:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    if value is None:
        return "null"
    return str(value)


def flatten_json(value: Any, prefix: str = "") -> Dict[str, Any]:
    if isinstance(value, dict):
        flattened: Dict[str, Any] = {}
        for key, child in value.items():
            child_prefix = f"{prefix}.{key}" if prefix else key
            flattened.update(flatten_json(child, child_prefix))
        return flattened

    return {prefix: value}


def list_output_jsons(directory: Path) -> Dict[str, Path]:
    if not directory.exists():
        return {}
    return {
        path.stem: path
        for path in sorted(directory.glob("*.json"))
        if path.is_file()
    }


def write_csv(path: Path, fieldnames: List[str], rows: Iterable[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def update_summary(
    summary: Dict[str, Dict[str, int]],
    route: str,
    compared: int = 0,
    matching: int = 0,
    differing: int = 0,
    missing_left: int = 0,
    missing_right: int = 0,
) -> None:
    for key in ("all", route):
        if key not in summary:
            summary[key] = {
                "notices_compared": 0,
                "matching_fields": 0,
                "differing_fields": 0,
                "missing_all_pdf_files": 0,
                "missing_hybrid_files": 0,
            }
        summary[key]["notices_compared"] += compared
        summary[key]["matching_fields"] += matching
        summary[key]["differing_fields"] += differing
        summary[key]["missing_all_pdf_files"] += missing_left
        summary[key]["missing_hybrid_files"] += missing_right


def compare_outputs(left_dir: Path, right_dir: Path) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    left_files = list_output_jsons(left_dir)
    right_files = list_output_jsons(right_dir)
    notice_ids = sorted(set(left_files) | set(right_files))

    diff_rows: List[Dict[str, Any]] = []
    summary: Dict[str, Dict[str, int]] = {}

    for notice_id in notice_ids:
        left_path = left_files.get(notice_id)
        right_path = right_files.get(notice_id)

        if left_path is None:
            route = "missing_hybrid_only"
            update_summary(summary, route, missing_left=1)
            diff_rows.append(
                {
                    "notice_id": notice_id,
                    "hybrid_route": route,
                    "field_path": "__missing_file__",
                    "all_pdf_value": "",
                    "hybrid_value": str(right_path),
                    "difference_type": "missing_all_pdf_file",
                }
            )
            continue

        if right_path is None:
            route = "missing_all_pdf_only"
            update_summary(summary, route, missing_right=1)
            diff_rows.append(
                {
                    "notice_id": notice_id,
                    "hybrid_route": route,
                    "field_path": "__missing_file__",
                    "all_pdf_value": str(left_path),
                    "hybrid_value": "",
                    "difference_type": "missing_hybrid_file",
                }
            )
            continue

        left_payload = load_json(left_path)
        right_payload = load_json(right_path)
        route = str(right_payload.get("input_mode") or "unknown")

        left_flat = flatten_json(left_payload.get("extracted", {}))
        right_flat = flatten_json(right_payload.get("extracted", {}))
        field_paths = sorted(set(left_flat) | set(right_flat))

        matching = 0
        differing = 0
        for field_path in field_paths:
            left_value = left_flat.get(field_path)
            right_value = right_flat.get(field_path)
            if stable_json(left_value) == stable_json(right_value):
                matching += 1
                continue

            differing += 1
            if field_path not in left_flat:
                difference_type = "missing_all_pdf_field"
            elif field_path not in right_flat:
                difference_type = "missing_hybrid_field"
            else:
                difference_type = "value_changed"

            diff_rows.append(
                {
                    "notice_id": notice_id,
                    "hybrid_route": route,
                    "field_path": field_path,
                    "all_pdf_value": display_value(left_value),
                    "hybrid_value": display_value(right_value),
                    "difference_type": difference_type,
                }
            )

        update_summary(summary, route, compared=1, matching=matching, differing=differing)

    summary_rows = [
        {"route": route, **counts}
        for route, counts in sorted(summary.items())
    ]
    return diff_rows, summary_rows


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Compare two extraction output directories field-by-field.")
    parser.add_argument("--left-dir", type=Path, default=DEFAULT_LEFT_DIR, help=f"All-PDF output directory. Default: {DEFAULT_LEFT_DIR}")
    parser.add_argument("--right-dir", type=Path, default=DEFAULT_RIGHT_DIR, help=f"Hybrid output directory. Default: {DEFAULT_RIGHT_DIR}")
    parser.add_argument("--output-csv", type=Path, default=DEFAULT_DIFF_CSV, help=f"Field diff CSV. Default: {DEFAULT_DIFF_CSV}")
    parser.add_argument("--summary-csv", type=Path, default=DEFAULT_SUMMARY_CSV, help=f"Summary CSV. Default: {DEFAULT_SUMMARY_CSV}")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    diff_rows, summary_rows = compare_outputs(args.left_dir, args.right_dir)

    write_csv(
        args.output_csv,
        [
            "notice_id",
            "hybrid_route",
            "field_path",
            "all_pdf_value",
            "hybrid_value",
            "difference_type",
        ],
        diff_rows,
    )
    write_csv(
        args.summary_csv,
        [
            "route",
            "notices_compared",
            "matching_fields",
            "differing_fields",
            "missing_all_pdf_files",
            "missing_hybrid_files",
        ],
        summary_rows,
    )

    print(f"Diff rows: {len(diff_rows)}")
    print(f"Diff CSV: {args.output_csv}")
    print(f"Summary CSV: {args.summary_csv}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
