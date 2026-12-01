"""Freeze the scraper handoff and prepare native text for both models."""

from __future__ import annotations

import csv
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from .storage import (
    SETTINGS, STATES, atomic_write, checkpoint, file_hash, fingerprint, read_json,
    valid_artifact, write_json,
)


def csv_rows(content, expected):
    reader = csv.DictReader(StringIO(content.decode("utf-8-sig"), newline=""))
    if not expected <= set(reader.fieldnames or []):
        raise ValueError(f"Missing scraper columns: {sorted(expected - set(reader.fieldnames or []))}")
    return list(reader)


def source_path(state_root, relative):
    path = (state_root / relative).resolve()
    if not relative or Path(relative).is_absolute() or not path.is_relative_to(state_root):
        raise ValueError("Manifest path must be relative to the state folder")
    return path


def snapshot(data_root, state, run_dir, allow_partial):
    output = run_dir / "input_snapshot.json"
    previous = read_json(output)
    if previous is not None:
        return previous
    state_root = (data_root / state).resolve()
    metadata = state_root / "metadata" / "scrape_batch"
    names = ("breach_records.csv", "document_manifest.csv", "summary.json", "_SCRAPE_COMPLETE")
    files = {name: (metadata / name).read_bytes() for name in names[:3]}
    marker = metadata / names[3]
    files[names[3]] = marker.read_bytes() if marker.is_file() else None
    summary = json.loads(files["summary.json"])
    if summary.get("state") != state or summary.get("smoke_test"):
        raise ValueError("Scraper summary must be for this state's production run")
    complete = bool(summary.get("completed") and files[names[3]])
    if complete and json.loads(files[names[3]]) != summary:
        raise ValueError("Scraper completion marker does not match its summary")
    if not complete and not allow_partial:
        raise ValueError(f"{state}: scrape incomplete. Finish scraping or pass --allow-partial.")
    records = {}
    code = STATES[state][0]
    for row in csv_rows(files[names[0]], {"record_id", "state"}):
        key = row["record_id"]
        if not key or key in records or row["state"] != code:
            raise ValueError(f"Invalid or duplicate {state} record: {key!r}")
        records[key] = row
    if len(records) != summary.get("records"):
        raise ValueError("Scraper summary and records disagree. Wait for the scrape to finish writing.")

    items, excluded, metadata_only, seen = [], [], set(), set()
    with_notice, with_document_row = set(), set()
    known_hashes = {}
    fields = {"record_id", "document_id", "document_type", "download_status", "local_path", "sha256"}
    for row in csv_rows(files[names[1]], fields):
        pair = (row["record_id"], row["document_id"])
        if pair[0] not in records or not pair[1] or pair in seen:
            raise ValueError(f"Invalid or duplicate manifest association: {pair!r}")
        seen.add(pair)
        with_document_row.add(pair[0])
        kind, status = row["document_type"], row["download_status"]
        if kind == "table_metadata" and status == "text":
            metadata_only.add(pair[0])
            continue
        if (kind == "pdf" and status in {"downloaded", "reused"}) or (kind == "text" and status == "text"):
            try:
                path = source_path(state_root, row["local_path"])
                if path not in known_hashes:
                    known_hashes[path] = file_hash(path)
                if not row["sha256"] or known_hashes[path] != row["sha256"]:
                    raise ValueError("File hash differs from scraper manifest")
            except (ValueError, OSError) as error:
                excluded.append({**row, "reason": str(error)})
                continue
            items.append({**row, "path": str(path), "item_id": fingerprint(list(pair))[:24]})
            with_notice.add(pair[0])
        else:
            excluded.append({**row, "reason": row.get("error") or f"{kind}: {status}"})
    for record_id in sorted(records.keys() - with_document_row):
        excluded.append({"record_id": record_id, "reason": "Scraper supplied no document manifest row"})
    for name, data in files.items():
        path = metadata / name
        if (path.read_bytes() if path.is_file() else None) != data:
            raise ValueError("Scraper manifests changed during preparation. Wait for the scraper jobs.")
    frozen = {
        "partial": not complete, "scraper_summary": summary, "records": records,
        "items": items, "excluded": excluded, "table_only_record_ids": sorted(metadata_only - with_notice),
    }
    for name, data in files.items():
        if data is not None:
            atomic_write(run_dir / "scrape_snapshot" / name, lambda f: f.write(data), binary=True)
    write_json(output, frozen)
    return frozen


def parse_pdf(item, run_dir, code, retry_failed):
    from scripts import parse_breach_pdfs as parser

    sha = item["sha256"]
    key = fingerprint([sha, file_hash(Path(parser.__file__)), SETTINGS])
    folder = run_dir / "parsed"
    result_path = folder / f"{sha}.json"
    markdown = folder / f"{sha}.md"
    sections = folder / f"{sha}_sections.json"
    cached = checkpoint(result_path, key)
    if cached:
        if cached["status"] == "failed" and not retry_failed:
            return cached
        if cached["status"] == "success" and valid_artifact(markdown, cached["markdown_sha256"]):
            if valid_artifact(sections, cached["sections_sha256"]):
                return cached
    result = {"key": key, "status": "failed"}
    pdf = Path(item["path"])
    if not valid_artifact(pdf, sha):
        result["error"] = "PDF missing or changed after snapshot"
    else:
        folder.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=folder) as temp:
            profile, error = parser.process_one_pdf(
                pdf, sha, code, Path(temp), SETTINGS["min_total_chars"],
                SETTINGS["min_avg_chars_per_page"], SETTINGS["replacement_char_threshold"],
                use_generic_headings=False, include_page_text=False, overwrite=True,
            )
            if profile.parse_status == "success" and profile.num_pages > 0:
                Path(profile.markdown_path).replace(markdown)
                Path(profile.sections_json_path).replace(sections)
                result.update(
                    status="success", needs_ocr=profile.needs_ocr, num_pages=profile.num_pages,
                    markdown_path=str(markdown), markdown_sha256=file_hash(markdown),
                    sections_sha256=file_hash(sections), review_reasons=profile.review_reasons,
                )
            else:
                result["error"] = error or "PDF contains no pages"
    write_json(result_path, result)
    return result


def prepare(config, state, run_dir, deadline, retry_failed):
    frozen = snapshot(Path(config["data_root"]), state, run_dir, config["allow_partial"])
    code, _ = STATES[state]
    items = sorted(frozen["items"], key=lambda row: (row["record_id"], row["document_id"]))
    parsed = {}
    candidates = items
    if config["smoke_test"]:
        # Look for contrasting PDF routes in a bounded sample, plus available web notices.
        candidates = [item for item in items if item["document_type"] == "pdf"][:30]
        candidates += [item for item in items if item["document_type"] == "text"][:5]
    for item in candidates:
        if item["document_type"] == "pdf" and item["sha256"] not in parsed:
            if not deadline.ready():
                return False
            parsed[item["sha256"]] = parse_pdf(item, run_dir, code, retry_failed)
    prepared = []
    for item in candidates:
        row = {**item}
        if row["document_type"] == "text":
            row.update(route="full_text", text_path=row["path"], text_sha256=row["sha256"])
        else:
            result = parsed[row["sha256"]]
            if result["status"] == "failed":
                row.update(route="parse_failed", reason=result["error"])
            elif result["needs_ocr"]:
                row.update(route="ocr", num_pages=result["num_pages"])
            else:
                row.update(route="native_pymupdf", text_path=result["markdown_path"],
                           text_sha256=result["markdown_sha256"])
        prepared.append(row)
    if config["smoke_test"]:
        first = {}
        for item in prepared:
            if item["route"] != "parse_failed":
                first.setdefault(item["route"], item["item_id"])
        preferred = set(first.values())
        prepared.sort(key=lambda row: (row["route"] == "parse_failed", row["item_id"] not in preferred))
        prepared = prepared[:5]
    write_json(run_dir / "prepared.json", {
        "state": state, "partial": frozen["partial"], "items": prepared,
        "records": {item["record_id"]: frozen["records"][item["record_id"]] for item in prepared},
    })
    print(f"{state}: prepared {len(prepared)} notice/document pairs")
    return True
