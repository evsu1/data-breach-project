"""Generate CSV comparison tables for archived breach-extraction JSON outputs.

The archive directory is expected to contain one folder per model/pass. Each
folder should contain JSON files with matching base filenames across models.
Outputs are written as CSV files that can be opened directly in Excel.
"""

from __future__ import annotations

import argparse
import csv
import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any


MISSING = object()


def is_scalar(value: Any) -> bool:
    return value is None or isinstance(value, (str, int, float, bool))


def flatten_json(value: Any, prefix: str = "") -> dict[str, Any]:
    """Flatten dictionaries into dotted paths; keep lists as leaf values."""
    if isinstance(value, dict):
        if not value:
            return {prefix: value} if prefix else {}

        flattened: dict[str, Any] = {}
        for key, child in value.items():
            child_prefix = f"{prefix}.{key}" if prefix else str(key)
            flattened.update(flatten_json(child, child_prefix))
        return flattened

    return {prefix: value}


def canonical_value(value: Any) -> str:
    """Return a stable comparison string for a JSON value."""
    if value is MISSING:
        return "[MISSING]"

    if isinstance(value, str):
        return value.strip()

    if isinstance(value, list) and all(is_scalar(item) for item in value):
        sorted_items = sorted(
            value,
            key=lambda item: json.dumps(
                item, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ),
        )
        return json.dumps(
            sorted_items, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )

    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def display_value(value: Any) -> str:
    """Return a readable CSV value while preserving nulls and structured values."""
    if value is MISSING:
        return "[MISSING]"

    if isinstance(value, str):
        return value

    if value is None:
        return "null"

    if isinstance(value, bool):
        return "true" if value else "false"

    if isinstance(value, (int, float)):
        return str(value)

    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def read_archive(archive_dir: Path) -> tuple[list[str], dict[str, dict[str, dict[str, Any]]]]:
    model_dirs = sorted(
        [path for path in archive_dir.iterdir() if path.is_dir() and list(path.glob("*.json"))],
        key=lambda path: path.name.lower(),
    )
    model_names = [path.name for path in model_dirs]

    records: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for model_dir in model_dirs:
        for json_path in sorted(model_dir.glob("*.json"), key=lambda path: path.name.lower()):
            with json_path.open("r", encoding="utf-8") as handle:
                data = json.load(handle)

            file_id = json_path.stem
            flat = flatten_json(data)
            records[file_id][model_dir.name] = {
                "path": str(json_path),
                "file_name": json_path.name,
                "notice_id": data.get("notice_id", file_id),
                "source_pdf": data.get("source_pdf", ""),
                "json_model": data.get("model", ""),
                "created_utc": data.get("created_utc", ""),
                "was_truncated": data.get("was_truncated", ""),
                "flat": flat,
            }

    return model_names, dict(sorted(records.items()))


def write_csv(path: Path, fieldnames: list[str], rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def first_available(records_for_file: dict[str, dict[str, Any]], key: str) -> Any:
    for record in records_for_file.values():
        value = record.get(key)
        if value not in (None, ""):
            return value
    return ""


def build_values_long(
    model_names: list[str],
    records: dict[str, dict[str, dict[str, Any]]],
    extracted_only: bool = False,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for file_id, by_model in records.items():
        for model_name in model_names:
            record = by_model.get(model_name)
            if not record:
                continue

            for key_path, value in sorted(record["flat"].items()):
                if extracted_only and not key_path.startswith("extracted."):
                    continue
                rows.append(
                    {
                        "file_id": file_id,
                        "notice_id": record["notice_id"],
                        "source_pdf": record["source_pdf"],
                        "model_folder": model_name,
                        "json_model": record["json_model"],
                        "key_path": key_path,
                        "value": display_value(value),
                        "manual_analysis": "",
                    }
                )
    return rows


def build_values_wide(
    model_names: list[str],
    records: dict[str, dict[str, dict[str, Any]]],
) -> tuple[list[str], list[dict[str, Any]]]:
    all_keys = sorted(
        {
            key_path
            for by_model in records.values()
            for record in by_model.values()
            for key_path in record["flat"].keys()
        }
    )

    rows: list[dict[str, Any]] = []
    for file_id, by_model in records.items():
        for model_name in model_names:
            record = by_model.get(model_name)
            if not record:
                rows.append(
                    {
                        "file_id": file_id,
                        "notice_id": "",
                        "source_pdf": first_available(by_model, "source_pdf"),
                        "model_folder": model_name,
                        "json_model": "",
                        "manual_analysis": "",
                    }
                )
                continue

            row = {
                "file_id": file_id,
                "notice_id": record["notice_id"],
                "source_pdf": record["source_pdf"],
                "model_folder": model_name,
                "json_model": record["json_model"],
                "manual_analysis": "",
            }
            for key_path in all_keys:
                row[f"value:{key_path}"] = display_value(
                    record["flat"].get(key_path, MISSING)
                )
            rows.append(row)

    fields = [
        "file_id",
        "notice_id",
        "source_pdf",
        "model_folder",
        "json_model",
        "manual_analysis",
        *[f"value:{key_path}" for key_path in all_keys],
    ]
    return fields, rows


def majority_models(values_by_model: dict[str, str]) -> list[str]:
    present_values = {
        model: value for model, value in values_by_model.items() if value != "[MISSING]"
    }
    if not present_values:
        return []

    counts = Counter(present_values.values())
    majority_value, _ = counts.most_common(1)[0]
    return [model for model, value in present_values.items() if value != majority_value]


def build_comparison(
    model_names: list[str],
    records: dict[str, dict[str, dict[str, Any]]],
    extracted_only: bool = False,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for file_id, by_model in records.items():
        key_paths = sorted(
            {
                key_path
                for record in by_model.values()
                for key_path in record["flat"].keys()
                if not extracted_only or key_path.startswith("extracted.")
            }
        )

        for key_path in key_paths:
            display_by_model: dict[str, str] = {}
            canonical_by_model: dict[str, str] = {}
            for model_name in model_names:
                record = by_model.get(model_name)
                value = record["flat"].get(key_path, MISSING) if record else MISSING
                display_by_model[model_name] = display_value(value)
                canonical_by_model[model_name] = canonical_value(value)

            present_count = sum(
                1 for value in canonical_by_model.values() if value != "[MISSING]"
            )
            missing_models = [
                model for model, value in canonical_by_model.items() if value == "[MISSING]"
            ]
            distinct_present_values = {
                value for value in canonical_by_model.values() if value != "[MISSING]"
            }
            all_models_same = (
                present_count == len(model_names) and len(distinct_present_values) == 1
            )

            row = {
                "file_id": file_id,
                "notice_id": first_available(by_model, "notice_id"),
                "source_pdf": first_available(by_model, "source_pdf"),
                "key_path": key_path,
                "all_models_same": "true" if all_models_same else "false",
                "present_model_count": present_count,
                "missing_model_count": len(missing_models),
                "distinct_value_count": len(distinct_present_values),
                "missing_model_folders": "; ".join(missing_models),
                "non_majority_model_folders": "; ".join(majority_models(canonical_by_model)),
                "manual_analysis": "",
            }
            row.update(display_by_model)
            rows.append(row)

    return rows


def build_document_summary(
    model_names: list[str],
    records: dict[str, dict[str, dict[str, Any]]],
    comparison_all: list[dict[str, Any]],
    comparison_extracted: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    all_by_file: dict[str, list[dict[str, Any]]] = defaultdict(list)
    extracted_by_file: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in comparison_all:
        all_by_file[row["file_id"]].append(row)
    for row in comparison_extracted:
        extracted_by_file[row["file_id"]].append(row)

    rows: list[dict[str, Any]] = []
    for file_id, by_model in records.items():
        all_rows = all_by_file[file_id]
        extracted_rows = extracted_by_file[file_id]
        rows.append(
            {
                "file_id": file_id,
                "notice_id": first_available(by_model, "notice_id"),
                "source_pdf": first_available(by_model, "source_pdf"),
                "models_present": len(by_model),
                "models_expected": len(model_names),
                "missing_model_folders": "; ".join(
                    model for model in model_names if model not in by_model
                ),
                "all_key_count": len(all_rows),
                "all_keys_same_count": sum(
                    1 for row in all_rows if row["all_models_same"] == "true"
                ),
                "all_keys_different_count": sum(
                    1 for row in all_rows if row["all_models_same"] == "false"
                ),
                "extracted_key_count": len(extracted_rows),
                "extracted_keys_same_count": sum(
                    1 for row in extracted_rows if row["all_models_same"] == "true"
                ),
                "extracted_keys_different_count": sum(
                    1 for row in extracted_rows if row["all_models_same"] == "false"
                ),
                "manual_analysis": "",
            }
        )
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Generate CSV comparison tables for archive model JSON outputs."
    )
    parser.add_argument("--archive-dir", default="archive", type=Path)
    parser.add_argument(
        "--output-dir",
        default=Path("outputs/archive_model_comparison"),
        type=Path,
    )
    args = parser.parse_args()

    archive_dir = args.archive_dir.resolve()
    output_dir = args.output_dir.resolve()
    if not archive_dir.exists():
        raise FileNotFoundError(f"Archive directory not found: {archive_dir}")

    model_names, records = read_archive(archive_dir)
    if not model_names:
        raise RuntimeError(f"No model folders with JSON files found in {archive_dir}")

    comparison_all = build_comparison(model_names, records, extracted_only=False)
    comparison_extracted = build_comparison(model_names, records, extracted_only=True)
    values_long = build_values_long(model_names, records, extracted_only=False)
    values_long_extracted = build_values_long(model_names, records, extracted_only=True)
    values_wide_fields, values_wide = build_values_wide(model_names, records)
    summary = build_document_summary(
        model_names, records, comparison_all, comparison_extracted
    )

    comparison_fields = [
        "file_id",
        "notice_id",
        "source_pdf",
        "key_path",
        "all_models_same",
        "present_model_count",
        "missing_model_count",
        "distinct_value_count",
        "missing_model_folders",
        "non_majority_model_folders",
        "manual_analysis",
        *model_names,
    ]
    values_long_fields = [
        "file_id",
        "notice_id",
        "source_pdf",
        "model_folder",
        "json_model",
        "key_path",
        "value",
        "manual_analysis",
    ]
    summary_fields = [
        "file_id",
        "notice_id",
        "source_pdf",
        "models_present",
        "models_expected",
        "missing_model_folders",
        "all_key_count",
        "all_keys_same_count",
        "all_keys_different_count",
        "extracted_key_count",
        "extracted_keys_same_count",
        "extracted_keys_different_count",
        "manual_analysis",
    ]

    write_csv(output_dir / "comparison_all_keys.csv", comparison_fields, comparison_all)
    write_csv(
        output_dir / "comparison_extracted_keys.csv",
        comparison_fields,
        comparison_extracted,
    )
    write_csv(output_dir / "values_long_all_keys.csv", values_long_fields, values_long)
    write_csv(
        output_dir / "values_long_extracted_keys.csv",
        values_long_fields,
        values_long_extracted,
    )
    write_csv(output_dir / "values_wide_all_keys.csv", values_wide_fields, values_wide)
    write_csv(output_dir / "document_summary.csv", summary_fields, summary)

    run_summary = [
        {
            "model_folder": model_name,
            "json_file_count": sum(1 for by_model in records.values() if model_name in by_model),
            "manual_analysis": "",
        }
        for model_name in model_names
    ]
    write_csv(
        output_dir / "model_file_counts.csv",
        ["model_folder", "json_file_count", "manual_analysis"],
        run_summary,
    )

    print(f"Wrote CSV outputs to {output_dir}")
    print(f"Model folders: {', '.join(model_names)}")
    print(f"Document/file groups: {len(records)}")
    print(f"JSON outputs: {sum(len(by_model) for by_model in records.values())}")
    print(f"All-key comparison rows: {len(comparison_all)}")
    print(f"Extracted-key comparison rows: {len(comparison_extracted)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
