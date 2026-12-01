"""Longleaf worker modes for the manifest-driven notice pipeline."""

from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import shutil
import subprocess
import sys

from llm_workflows.vermont.run_qwen_md import parse_model_json

from .engines import ContextLimit, load_engine, render_page
from .evidence import apply_table_fallback, notice_schema, validation_issues
from .inputs import prepare
from .storage import (
    MODELS, OCR_PROMPT, PROMPT, SETTINGS, STATES, Deadline, checkpoint, file_hash,
    fingerprint, read_json, settings_key, state_dir, valid_artifact, write_csv, write_json, write_text,
)


TEMPORARY_EXIT = 75


def page_result(run_dir, model, sha, index):
    path = run_dir / f"{model}_ocr" / "pages" / sha / f"{index + 1:05d}.json"
    key = fingerprint([sha, index, SETTINGS, OCR_PROMPT, model])
    saved = checkpoint(path, key)
    if saved and saved.get("status") == "success":
        text = saved.get("text")
        if not isinstance(text, str) or fingerprint(text) != saved.get("text_hash"):
            saved = None
    return path, key, saved


def ocr_state(run_dir, model, item):
    pages = [page_result(run_dir, model, item["sha256"], index)[2] for index in range(item["num_pages"])]
    missing = sum(not page or page["status"] != "success" for page in pages)
    if missing:
        errors = [page["error"] for page in pages if page and page["status"] != "success"]
        return None, "", missing, "; ".join(dict.fromkeys(errors)) or "OCR pages pending"
    text = "\n\n".join(
        f"<!-- Page {index} -->\n\n{page['text']}"
        for index, page in enumerate(pages, 1)
    )
    if all(not page["text"] for page in pages):
        return None, "", 0, "OCR found no readable text"
    return text, fingerprint(text), 0, ""


def finish_ocr(run_dir, model, item):
    text, _, _, _ = ocr_state(run_dir, model, item)
    if text is not None:
        markdown = run_dir / f"{model}_ocr" / "markdown" / f"{item['sha256']}.md"
        if not markdown.is_file() or markdown.read_text(encoding="utf-8") != text:
            write_text(markdown, text)


def ocr(prepared, run_dir, model, deadline, retry_failed):
    documents = {}
    for item in prepared["items"]:
        if item["route"] == "ocr":
            documents.setdefault(item["sha256"], []).append(item)
    if not documents:
        print(f"{model}: no OCR-needed PDFs")
        return 0
    import fitz

    engine = None
    for sha, copies in documents.items():
        if not deadline.ready():
            return TEMPORARY_EXIT
        item = copies[0]
        pending = []
        for index in range(item["num_pages"]):
            output, key, saved = page_result(run_dir, model, sha, index)
            if not saved or (saved["status"] != "success" and retry_failed):
                pending.append((index, output, key))
        if not pending:
            finish_ocr(run_dir, model, item)
            continue
        pdf_path = next(
            (Path(copy["path"]) for copy in copies if valid_artifact(Path(copy["path"]), sha)), None
        )
        if pdf_path is None:
            for _, output, key in pending:
                write_json(output, {"key": key, "status": "failed", "error": "PDF missing or changed"})
            continue
        with fitz.open(pdf_path) as pdf:
            for index, output, key in pending:
                if not deadline.ready():
                    return TEMPORARY_EXIT
                if engine is None:
                    engine = load_engine(model, "ocr")
                    if not deadline.ready():
                        return TEMPORARY_EXIT
                print(f"{model} OCR {item['document_id']} page {index + 1}/{len(pdf)}", flush=True)
                messages = [{"role": "user", "content": OCR_PROMPT}]
                try:
                    request = engine.prepare(messages, SETTINGS["ocr_tokens"], render_page(pdf, index))
                    if not deadline.ready():
                        return TEMPORARY_EXIT
                    generation, = engine.generate([request], SETTINGS["ocr_tokens"])
                    text = generation.text.strip()
                    if text.startswith("```") and text.endswith("```"):
                        text = "\n".join(text.splitlines()[1:-1]).strip()
                    if generation.finish_reason == "length":
                        raise ValueError("OCR output truncated")
                    if not text or text == "[UNREADABLE]":
                        raise ValueError("OCR page unreadable or empty")
                    if text == "[BLANK]":
                        text = ""
                    result = {"status": "success", "text": text, "text_hash": fingerprint(text)}
                except Exception as error:
                    result = {"status": "failed", "error": f"{type(error).__name__}: {error}"}
                write_json(output, {**result, "key": key})
        finish_ocr(run_dir, model, item)
    return 0


def text_for_item(run_dir, model, item, *, check_source=False):
    route = item["route"]
    if route == "parse_failed":
        return None, "", 0, item["reason"]
    if route == "ocr":
        if check_source and not valid_artifact(Path(item["path"]), item["sha256"]):
            return None, "", item["num_pages"], "PDF missing or changed after snapshot"
        return ocr_state(run_dir, model, item)
    path = Path(item["text_path"])
    if not valid_artifact(path, item["text_sha256"]):
        return None, "", 0, "Text missing or changed after preparation"
    if check_source and route == "native_pymupdf" and not valid_artifact(Path(item["path"]), item["sha256"]):
        return None, "", 0, "PDF missing or changed after snapshot"
    text = path.read_text(encoding="utf-8")
    return (text, item["text_sha256"], 0, "") if text.strip() else (None, "", 0, "Text is empty")


def extraction_files(run_dir, model, item):
    directory = run_dir / f"{model}_json"
    return directory / f"{item['item_id']}.json", directory / "work" / f"{item['item_id']}.json"


def extraction_key(model, item, record, text_hash, schema, prompt):
    return fingerprint([model, item, record, text_hash, SETTINGS, schema, prompt])


def save_completion(model, state, job, generation, schema):
    item, record, output, status_path, key, _ = job
    document, notes, _ = parse_model_json(generation.text)
    issues = validation_issues(document, schema, STATES[state][1])
    if generation.finish_reason == "length":
        issues.insert(0, "Extraction output truncated")
    if issues:
        raw = output.parent / "raw_outputs" / f"{item['item_id']}.txt"
        write_text(raw, generation.text)
        error_type = "output_truncated" if generation.finish_reason == "length" else "invalid_output"
        write_json(status_path, {"key": key, "status": "failed", "error_type": error_type,
                                 "error": " | ".join(issues)})
        return
    extracted, evidence, conflicts = apply_table_fallback(document, record, STATES[state][1])
    payload = {
        "notice_id": item["item_id"], "record_id": item["record_id"],
        "document_id": item["document_id"], "document_role": item.get("document_role"),
        "state": STATES[state][0], "source_url": item.get("document_url"),
        "source_sha256": item["sha256"], "source_path": item["path"],
        "input_mode": "text" if item["route"] == "full_text" else "markdown",
        "markdown_source": f"{model}_pdf_images" if item["route"] == "ocr" else item["route"],
        "model": MODELS[model]["extract"], "ocr_model": MODELS[model]["ocr"] if item["route"] == "ocr" else None,
        "validation_issues": [], "normalization_notes": notes, "finish_reason": generation.finish_reason,
        "document_extracted": document, "extracted": extracted, "table_fallback": evidence,
        "table_conflicts": conflicts,
    }
    write_json(output, payload)
    write_json(status_path, {
        "key": key, "status": "success", "sha256": file_hash(output),
        "manual_review_needed": (
            extracted["quality_control"]["review_priority"] in {"medium", "high"}
            or bool(extracted["quality_control"]["review_reasons"])
        ),
        "fallback_fields": len(evidence),
    })


def extraction_messages(prompt, schema_json, state, text):
    return [
        {"role": "system", "content": prompt},
        {"role": "user", "content": (
            f"Filing state: {STATES[state][1]}.\n\nJSON schema:\n{schema_json}\n\n"
            f"Notice begins below.\n\n{text}"
        )},
    ]


def extract(prepared, run_dir, model, deadline, retry_failed):
    from jsonschema import Draft202012Validator

    schema, prompt = notice_schema(), PROMPT.read_text(encoding="utf-8")
    Draft202012Validator.check_schema(schema)
    schema_json = json.dumps(schema, separators=(",", ":"))
    engine, batch = None, []
    batch_size = SETTINGS["qwen_batch_size"] if model == "qwen" else 1
    state = prepared["state"]

    def generate():
        print(f"{model}: extracting {', '.join(job[0]['item_id'] for job in batch)}", flush=True)
        try:
            results = engine.generate([job[-1] for job in batch], SETTINGS["extract_tokens"])
            if len(results) != len(batch):
                raise ValueError("Model returned a different number of results than requested")
        except Exception as error:
            for _, _, _, status_path, key, _ in batch:
                write_json(status_path, {"key": key, "status": "failed", "error": repr(error)})
        else:
            for job, result in zip(batch, results):
                save_completion(model, state, job, result, schema)
        batch.clear()

    for item in prepared["items"]:
        if not deadline.ready():
            return TEMPORARY_EXIT
        text, text_hash, _, _ = text_for_item(run_dir, model, item, check_source=True)
        if text is None:
            continue
        record = prepared["records"][item["record_id"]]
        output, status_path = extraction_files(run_dir, model, item)
        key = extraction_key(model, item, record, text_hash, schema, prompt)
        saved = checkpoint(status_path, key)
        if saved:
            if saved["status"] == "success" and valid_artifact(output, saved["sha256"]):
                continue
            if saved["status"] == "failed" and not retry_failed:
                continue
        if engine is None:
            engine = load_engine(model, "extract")
            if not deadline.ready():
                return TEMPORARY_EXIT
        try:
            request = engine.prepare(extraction_messages(prompt, schema_json, state, text), SETTINGS["extract_tokens"])
        except (ContextLimit, ValueError) as error:
            write_json(status_path, {"key": key, "status": "failed", "error": str(error)})
            continue
        batch.append((item, record, output, status_path, key, request))
        if len(batch) >= batch_size and deadline.ready():
            generate()
    if batch:
        if not deadline.ready():
            return TEMPORARY_EXIT
        generate()
    return 0


MANIFEST_FIELDS = (
    "record_id", "document_id", "item_id", "document_role", "route", "status",
    "missing_ocr_pages", "fallback_fields", "output_path", "error_type", "reason",
)


def model_summary(prepared, run_dir, model, schema, prompt):
    rows = []
    counts = Counter()
    missing_by_pdf = {}
    for item in prepared["items"]:
        route = item["route"]
        counts[route] += 1
        row = {**item}
        text, text_hash, missing, error = text_for_item(run_dir, model, item, check_source=True)
        row["missing_ocr_pages"] = missing
        if missing:
            missing_by_pdf[item["sha256"]] = max(missing, missing_by_pdf.get(item["sha256"], 0))
        if text is None:
            row.update(status="unresolved", reason=error)
        else:
            record = prepared["records"][item["record_id"]]
            key = extraction_key(model, item, record, text_hash, schema, prompt)
            output, status_path = extraction_files(run_dir, model, item)
            saved = checkpoint(status_path, key)
            if saved and saved["status"] == "success" and valid_artifact(output, saved["sha256"]):
                review = saved.get("manual_review_needed")
                if route == "ocr" and "[UNREADABLE]" in text:
                    review = True
                row.update(status="success_review" if review else "success", output_path=str(output),
                           fallback_fields=saved["fallback_fields"],
                           reason="See extraction quality control or OCR transcript" if review else "")
            else:
                row.update(
                    status="unresolved",
                    reason=(saved or {}).get("error") or "Extraction pending or cached result invalid",
                    error_type=(saved or {}).get("error_type") or ("invalid_checkpoint" if saved else "pending"),
                )
        counts[row["status"]] += 1
        rows.append(row)
    output_dir = run_dir / f"{model}_json"
    write_csv(output_dir / "extraction_manifest.csv", MANIFEST_FIELDS, rows)
    write_csv(output_dir / "review_queue.csv", MANIFEST_FIELDS, (row for row in rows if row["status"] != "success"))
    return {
        **{key: counts[key] for key in (
            "success", "success_review", "unresolved", "native_pymupdf", "ocr", "full_text", "parse_failed",
        )},
        "eligible_pairs": len(rows), "missing_ocr_pages": sum(missing_by_pdf.values()),
        "table_fallback_fields": sum(row.get("fallback_fields", 0) for row in rows),
        "invalid_outputs": sum(row.get("error_type") == "invalid_output" for row in rows),
        "truncated_outputs": sum(row.get("error_type") == "output_truncated" for row in rows),
    }


def job_statuses(journal, state, session):
    if not session or not journal.is_file():
        return []
    jobs = []
    for line in journal.read_text(encoding="utf-8").splitlines():
        entry = json.loads(line)
        if entry["session"] == session and entry["state"] == state and entry["stage"] != "report":
            jobs.append({**entry, "slurm_state": "UNKNOWN", "exit_code": ""})
    if jobs and shutil.which("sacct"):
        ids = ",".join(job["job_id"] for job in jobs)
        try:
            output = subprocess.run(
                ["sacct", "-n", "-P", "-X", "-j", ids, "--format=JobIDRaw,State,ExitCode"],
                check=True, capture_output=True, text=True, timeout=30,
            ).stdout
            by_id = {job["job_id"]: job for job in jobs}
            for line in output.splitlines():
                job_id, slurm_state, exit_code = line.strip().split("|")[:3]
                if job_id in by_id:
                    by_id[job_id].update(slurm_state=slurm_state, exit_code=exit_code)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"Could not read Slurm accounting: {error}", file=sys.stderr)
    return jobs


def report(config, state, run_dir, jobs=()):
    try:
        frozen = read_json(run_dir / "input_snapshot.json")
        prepared = read_json(run_dir / "prepared.json")
    except (ValueError, OSError) as error:
        frozen, prepared = None, None
        print(error, file=sys.stderr)
    summary = {
        "state": state, "run_id": config["run_id"], "smoke_test": config["smoke_test"],
        "partial_scrape": (frozen or {}).get("partial"),
        "discovered_records": len((frozen or {}).get("records", {})),
        "table_only_records": len((frozen or {}).get("table_only_record_ids", [])),
        "excluded_documents": len((frozen or {}).get("excluded", [])),
        "scrape_unresolved": (frozen or {}).get("scraper_summary", {}).get("unresolved"),
        "prepared": prepared is not None,
        "models": {},
        "jobs": list(jobs),
        "jobs_without_success": sum(job["slurm_state"] != "COMPLETED" for job in jobs),
    }
    if frozen:
        fields = ("record_id", "document_id", "document_type", "document_url", "download_status", "reason")
        write_csv(run_dir / "input_exclusions.csv", fields, frozen["excluded"])
        write_csv(run_dir / "table_only_records.csv", ("record_id", "listing_url"),
                  (frozen["records"][key] for key in frozen["table_only_record_ids"]))
    if prepared:
        schema, prompt = notice_schema(), PROMPT.read_text(encoding="utf-8")
        for model in config["models"]:
            summary["models"][model] = model_summary(prepared, run_dir, model, schema, prompt)
    summary["processing_complete"] = bool(prepared) and all(
        not model.get("unresolved") for model in summary["models"].values()
    )
    summary["complete"] = (
        summary["processing_complete"] and not summary["partial_scrape"]
        and not summary["excluded_documents"] and not summary["smoke_test"]
    )
    write_json(run_dir / "summary.json", summary)
    print(json.dumps(summary, indent=2))
    return int(not summary["processing_complete"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("prepare", "model-pass", "ocr", "extract", "report"))
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--state", choices=STATES, required=True)
    parser.add_argument("--model", choices=MODELS)
    parser.add_argument("--retry-failed", action="store_true")
    parser.add_argument("--submission-id")
    args = parser.parse_args()
    config = read_json(args.config)
    if not config or args.state not in config["states"]:
        parser.error("Run configuration does not contain this state")
    if config["settings_key"] != settings_key():
        parser.error("Pipeline settings differ from this run's original settings")
    if args.stage in {"model-pass", "ocr", "extract"} and args.model not in config["models"]:
        parser.error("Model is required and must be selected in the run configuration")
    run_dir = state_dir(Path(config["data_root"]), args.state, config["run_id"])
    if args.stage == "report":
        jobs = job_statuses(args.config.with_name("jobs.jsonl"), args.state, args.submission_id)
        return report(config, args.state, run_dir, jobs)
    deadline = Deadline()
    if args.stage == "prepare":
        return 0 if prepare(config, args.state, run_dir, deadline, args.retry_failed) else TEMPORARY_EXIT
    prepared = read_json(run_dir / "prepared.json")
    if prepared is None:
        raise RuntimeError(f"{args.state}: prepared input manifest missing")
    if args.stage == "ocr":
        return ocr(prepared, run_dir, args.model, deadline, args.retry_failed)
    if args.stage == "extract":
        return extract(prepared, run_dir, args.model, deadline, args.retry_failed)
    for stage in ("ocr", "extract"):
        if not deadline.ready():
            return TEMPORARY_EXIT
        # Exit the OCR process before starting extraction, including the vLLM engine.
        command = [
            sys.executable, "-u", "-m", "llm_workflows.notice_pipeline.worker", stage,
            "--config", str(args.config), "--state", args.state, "--model", args.model,
        ]
        if args.retry_failed:
            command.append("--retry-failed")
        code = subprocess.run(command).returncode
        if code:
            return code
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
