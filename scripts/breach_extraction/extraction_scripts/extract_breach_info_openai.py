#!/usr/bin/env python3
"""
extract_breach_info_openai.py

Purpose:
    Read Markdown files produced from data breach notice PDFs and use the
    OpenAI API to extract structured JSON records matching the project's
    California breach notice schema.

Recommended workflow:
    PDF -> Markdown -> this script -> JSON -> validation/review

Security:
    Do not hardcode your API key in this script.
    Use OPENAI_API_KEY as an environment variable, or pass --api-key-file
    pointing to a plain text file that contains only the key.

Install:
    pip install openai

PowerShell example:
    $env:OPENAI_API_KEY = "sk-..."
    python .\scripts\breach_extraction\extraction_scripts\extract_breach_info_openai.py `
      --input-dir .\data\interim\california\markdown `
      --output-dir .\data\processed\california\model_json `
      --limit 10 `
      --overwrite

Linux / SLURM example:
    export OPENAI_API_KEY="sk-..."
    python scripts/breach_extraction/extraction_scripts/extract_breach_info_openai.py \
      --input-dir data/interim/california/markdown \
      --output-dir data/processed/california/model_json \
      --limit 10 \
      --overwrite
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

try:
    from openai import OpenAI
except ImportError:
    OpenAI = None  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# Structured output schema
# ---------------------------------------------------------------------------

# This is a formal JSON Schema version of the example schema you are testing.
# It keeps the exact same top-level fields as your v3 example schema.
BREACH_NOTICE_JSON_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "schema_version": {
            "type": "string",
            "enum": ["v3"],
            "description": "The schema version. Always return v3."
        },
        "state": {
            "type": "string",
            "description": "The state database/source. For this California pipeline, return California."
        },
        "organization_name": {
            "type": ["string", "null"],
            "description": "The organization/entity that issued the breach notice or experienced the breach. Use the legal/official name if stated."
        },
        "breach_date": {
            "type": ["string", "null"],
            "description": "The date the breach/unauthorized access occurred or began. Use YYYY-MM-DD if a full date is stated; use YYYY-MM if only month/year; use YYYY if only year; use null if not stated."
        },
        "notice_date": {
            "type": ["string", "null"],
            "description": "The date of the notice letter. Use YYYY-MM-DD if a full date is stated; use YYYY-MM if only month/year; use YYYY if only year; use null if not stated."
        },
        "people_affected": {
            "type": ["integer", "null"],
            "description": "Number of people affected. Use the total number if clearly stated. Use California residents only if the notice specifically gives that as the only affected count. Use null if no count is stated."
        },
        "information_exposed": {
            "type": "array",
            "description": "Standardized categories of personal information exposed, accessed, acquired, or reasonably believed involved.",
            "items": {
                "type": "string",
                "enum": [
                    "name",
                    "address",
                    "email",
                    "phone",
                    "date_of_birth",
                    "ssn",
                    "driver_license_or_state_id",
                    "passport",
                    "financial_account",
                    "payment_card",
                    "medical_information",
                    "health_insurance",
                    "username_or_password",
                    "tax_id",
                    "student_information",
                    "biometric_information",
                    "other",
                    "unknown"
                ]
            }
        },
        "breach_type": {
            "type": ["string", "null"],
            "enum": [
                "unauthorized access",
                "ransomware",
                "phishing",
                "employee error",
                "lost or stolen device",
                "third-party vendor",
                "misdirected email or mail",
                "system misconfiguration",
                "unknown",
                "other",
                None
            ],
            "description": "Best standardized description of the incident type."
        },
        "vendor_involved": {
            "type": ["boolean", "null"],
            "description": "true if the notice says a third-party service provider/vendor/contractor was involved in the breach; false if clearly not; null if unclear or not stated."
        },
        "ransomware_mentioned": {
            "type": ["boolean", "null"],
            "description": "true if ransomware is explicitly mentioned or strongly described as ransomware; false if not mentioned; null if unclear."
        },
        "lawsuit_mentioned": {
            "type": ["boolean", "null"],
            "description": "true if the notice mentions a lawsuit, litigation, class action, settlement, or legal complaint related to the breach; false if not mentioned; null if unclear."
        },
        "raw_text_path": {
            "type": ["string", "null"],
            "description": "Path to the Markdown/text file used as model input."
        },
        "source_url": {
            "type": ["string", "null"],
            "description": "Source page URL if available from metadata; otherwise null."
        },
        "pdf_url": {
            "type": ["string", "null"],
            "description": "Direct PDF URL if available from metadata; otherwise null."
        },
        "extraction_confidence": {
            "type": "string",
            "enum": ["high", "medium", "low"],
            "description": "Overall confidence in the extracted JSON values based only on the supplied document text."
        }
    },
    "required": [
        "schema_version",
        "state",
        "organization_name",
        "breach_date",
        "notice_date",
        "people_affected",
        "information_exposed",
        "breach_type",
        "vendor_involved",
        "ransomware_mentioned",
        "lawsuit_mentioned",
        "raw_text_path",
        "source_url",
        "pdf_url",
        "extraction_confidence"
    ],
    "additionalProperties": False
}


SYSTEM_PROMPT = """You are a careful research data extraction assistant.

Your task is to extract structured information from U.S. data breach notification letters.

Rules:
- Use only the supplied document text and metadata.
- Do not guess.
- If a field is not stated, return null for that field.
- If a boolean field is not clearly stated, return null.
- Do not infer ransomware unless ransomware is explicitly mentioned or the text clearly describes ransomware/extortion.
- Do not infer a vendor breach unless the notice says a third-party vendor, service provider, contractor, or outside company was involved in the incident.
- Do not treat generic credit bureau boilerplate as evidence that financial information was exposed.
- Do not treat generic identity-theft advice as evidence that SSNs, medical data, or financial data were exposed.
- Ignore mailing artifacts, sample placeholders, recipient addresses, barcodes, page codes, and return-mail processing text.
- Prefer the main notice letter over attached boilerplate pages.
- Return only the JSON object requested by the schema.
"""


FIELD_GUIDANCE = """Field guidance:

schema_version:
- Always return "v3".

state:
- Return "California" for this project unless metadata clearly says otherwise.

organization_name:
- The organization that suffered or reported the breach.
- Usually appears in the letterhead, signature, first paragraph, or title.
- Do not return Cyberscout, Experian, Equifax, TransUnion, a return-mail processor, or a law firm unless they are clearly the breached organization.

breach_date:
- Use the date the unauthorized access, breach, intrusion, exposure, or incident occurred.
- If a range is stated, use the start date or earliest stated date.
- If the text only says "in August 2024", return "2024-08".
- If no breach/incident date is stated, return null.

notice_date:
- Use the date of the notification letter, not the discovery date.
- It often appears near the top or bottom of page 1.
- Use YYYY-MM-DD when possible.

people_affected:
- Extract the affected-person count only if explicitly stated.
- If several counts exist, prefer the total number affected.
- If only California resident count is stated, use that.
- Remove commas before converting to an integer.
- Return null if no count appears.

information_exposed:
- Return standardized categories from the allowed list.
- Use "ssn" for Social Security number.
- Use "financial_account" for bank account, routing number, financial account number, or banking information.
- Use "payment_card" for credit/debit card numbers.
- Use "medical_information" for diagnosis, treatment, medical record, provider, patient number, or clinical data.
- Use "health_insurance" for policy number, subscriber number, health plan, or insurance information.
- Use "username_or_password" for login credentials, password, account access credentials, security questions, or PIN.
- Use "other" for a stated data type that does not fit the allowed list.
- Use ["unknown"] only when the notice says information was involved but does not identify what type.
- Return [] only when the text clearly says no personal information was exposed.

breach_type:
- Use "unauthorized access" for hacking, intrusion, unauthorized person gained access, or unauthorized activity.
- Use "ransomware" when ransomware is named or the event is clearly ransomware/extortion.
- Use "phishing" when email phishing/social engineering caused credential compromise.
- Use "employee error" for accidental disclosure by an employee.
- Use "lost or stolen device" for lost/stolen laptop, drive, phone, paper files, etc.
- Use "third-party vendor" when the main event occurred at a vendor/service provider.
- Use "misdirected email or mail" for notices sent to wrong recipients, mail merge errors, or misdirected correspondence.
- Use "system misconfiguration" for exposed databases, public cloud buckets, portal misconfigurations, or permission errors.
- Use "unknown" when an incident happened but the type is not stated.
- Use "other" only if none of the listed categories fit.

vendor_involved:
- true only when a vendor/service provider/contractor/third party handled the affected system, service, data, or breach.
- false if the organization itself was breached and no third-party breach is stated.
- null if unclear.

ransomware_mentioned:
- true if the notice says ransomware.
- true if it clearly states encryption plus ransom/extortion.
- false if there is no mention of ransomware/extortion.

lawsuit_mentioned:
- true only if lawsuit, litigation, class action, settlement, or legal complaint is mentioned.
- false if not mentioned.

extraction_confidence:
- high: most key fields are clearly stated.
- medium: some fields are missing or ambiguous but the main event is readable.
- low: text is garbled, scanned/OCR-like, missing sections, or many fields are uncertain.
"""


@dataclass
class ExtractionInput:
    md_path: Path
    notice_id: str
    metadata: Dict[str, str]
    document_text: str


def setup_logging(log_path: Path) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
        handlers=[
            logging.FileHandler(log_path, encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
    )


def read_api_key(api_key_file: Optional[Path], env_var: str = "OPENAI_API_KEY") -> Optional[str]:
    if api_key_file:
        key = api_key_file.read_text(encoding="utf-8").strip()
        return key or None
    return os.environ.get(env_var)


def iter_markdown_files(input_dir: Path, recursive: bool) -> Iterable[Path]:
    pattern = "**/*.md" if recursive else "*.md"
    yield from sorted(input_dir.glob(pattern))


def parse_frontmatter(text: str) -> Tuple[Dict[str, str], str]:
    """
    Reads simple YAML-style frontmatter from Markdown files:

    ---
    notice_id: ca_000001
    source_url: https://...
    ---

    This intentionally avoids requiring PyYAML.
    """
    if not text.startswith("---"):
        return {}, text

    end_match = re.search(r"\n---\s*\n", text[3:], flags=re.MULTILINE)
    if not end_match:
        return {}, text

    # end_match is relative to text[3:], so account for first 3 chars
    end_index = 3 + end_match.end()
    frontmatter_block = text[3: 3 + end_match.start()]
    body = text[end_index:]

    metadata: Dict[str, str] = {}
    for line in frontmatter_block.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, value = line.split(":", 1)
        metadata[key.strip()] = value.strip().strip('"').strip("'")

    return metadata, body


def clean_for_prompt(text: str, max_chars: int) -> Tuple[str, bool]:
    """
    Keep the document under a rough character limit.

    For long notices, keep the beginning and end because the first pages usually
    contain the notice details and the ending may contain exhibits/credit monitoring.
    """
    text = text.replace("\x00", "")
    text = re.sub(r"\n{4,}", "\n\n\n", text).strip()

    if max_chars <= 0 or len(text) <= max_chars:
        return text, False

    head_chars = int(max_chars * 0.70)
    tail_chars = max_chars - head_chars
    truncated = (
        text[:head_chars]
        + "\n\n[... DOCUMENT TRUNCATED BY SCRIPT DUE TO LENGTH ...]\n\n"
        + text[-tail_chars:]
    )
    return truncated, True


def make_notice_id(md_path: Path, metadata: Dict[str, str]) -> str:
    for key in ("notice_id", "id", "pdf_stem", "source_pdf"):
        value = metadata.get(key)
        if value:
            return Path(value).stem
    return md_path.stem


def build_user_prompt(extraction_input: ExtractionInput, max_chars: int) -> Tuple[str, bool]:
    clean_text, was_truncated = clean_for_prompt(extraction_input.document_text, max_chars=max_chars)

    metadata_for_prompt = {
        "notice_id": extraction_input.notice_id,
        "raw_text_path": str(extraction_input.md_path),
        "source_url": extraction_input.metadata.get("source_url") or None,
        "pdf_url": extraction_input.metadata.get("pdf_url") or extraction_input.metadata.get("source_pdf_url") or None,
        "source_pdf": extraction_input.metadata.get("source_pdf") or None,
        "state": extraction_input.metadata.get("state") or "California",
        "was_truncated_by_script": was_truncated,
    }

    prompt = f"""Extract one JSON record from the breach notice below.

Document metadata:
{json.dumps(metadata_for_prompt, indent=2)}

{FIELD_GUIDANCE}

Return a JSON object matching the required schema exactly.

Document text:
<document>
{clean_text}
</document>
"""
    return prompt, was_truncated


def call_openai(
    client: OpenAI,
    model: str,
    system_prompt: str,
    user_prompt: str,
    max_output_tokens: int,
) -> Dict[str, Any]:
    """
    Calls the Responses API with Structured Outputs.

    The API should return JSON matching BREACH_NOTICE_JSON_SCHEMA because
    strict schema mode is enabled. The code still validates by loading JSON.
    """
    response = client.responses.create(
        model=model,
        input=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        text={
            "format": {
                "type": "json_schema",
                "name": "breach_notice_v3",
                "schema": BREACH_NOTICE_JSON_SCHEMA,
                "strict": True,
            }
        },
        max_output_tokens=max_output_tokens,
    )

    # openai-python usually exposes output_text. This fallback helps if the
    # SDK response shape changes or output_text is missing.
    output_text = getattr(response, "output_text", None)
    if not output_text:
        try:
            output_text = response.output[0].content[0].text
        except Exception as exc:
            raise RuntimeError(f"Could not read model output text: {exc}") from exc

    return json.loads(output_text)


def validate_result_shape(result: Dict[str, Any]) -> List[str]:
    """
    Lightweight local validation. The API schema enforces most of this, but this
    catches problems before the JSON enters your research dataset.
    """
    issues: List[str] = []
    required = set(BREACH_NOTICE_JSON_SCHEMA["required"])

    missing = required - set(result.keys())
    extra = set(result.keys()) - required
    if missing:
        issues.append(f"missing_fields={sorted(missing)}")
    if extra:
        issues.append(f"extra_fields={sorted(extra)}")

    if result.get("schema_version") != "v3":
        issues.append("schema_version_not_v3")

    if result.get("extraction_confidence") not in {"high", "medium", "low"}:
        issues.append("bad_extraction_confidence")

    if not isinstance(result.get("information_exposed"), list):
        issues.append("information_exposed_not_list")

    if result.get("people_affected") is not None and not isinstance(result.get("people_affected"), int):
        issues.append("people_affected_not_integer_or_null")

    return issues


def write_json(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def append_csv_row(csv_path: Path, fieldnames: List[str], row: Dict[str, Any]) -> None:
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    exists = csv_path.exists()
    with csv_path.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        if not exists:
            writer.writeheader()
        writer.writerow(row)


def process_one_file(
    client: OpenAI,
    md_path: Path,
    output_dir: Path,
    model: str,
    max_chars: int,
    max_output_tokens: int,
    overwrite: bool,
    retries: int,
    sleep_seconds: float,
) -> Dict[str, Any]:
    raw_text = md_path.read_text(encoding="utf-8", errors="replace")
    metadata, body = parse_frontmatter(raw_text)
    notice_id = make_notice_id(md_path, metadata)

    out_path = output_dir / f"{notice_id}.json"
    if out_path.exists() and not overwrite:
        return {
            "notice_id": notice_id,
            "input_path": str(md_path),
            "output_path": str(out_path),
            "status": "skipped_existing",
            "error": "",
            "was_truncated": False,
            "model": model,
        }

    extraction_input = ExtractionInput(
        md_path=md_path,
        notice_id=notice_id,
        metadata=metadata,
        document_text=body,
    )
    user_prompt, was_truncated = build_user_prompt(extraction_input, max_chars=max_chars)

    last_error = ""
    for attempt in range(1, retries + 1):
        try:
            result = call_openai(
                client=client,
                model=model,
                system_prompt=SYSTEM_PROMPT,
                user_prompt=user_prompt,
                max_output_tokens=max_output_tokens,
            )

            # Fill fields that are metadata, not usually in the notice itself.
            # This avoids asking the model to invent paths or URLs.
            result["raw_text_path"] = str(md_path)
            result["source_url"] = metadata.get("source_url") or result.get("source_url")
            result["pdf_url"] = (
                metadata.get("pdf_url")
                or metadata.get("source_pdf_url")
                or result.get("pdf_url")
            )

            issues = validate_result_shape(result)
            output_payload = {
                "notice_id": notice_id,
                "input_markdown": str(md_path),
                "model": model,
                "created_utc": datetime.now(timezone.utc).isoformat(),
                "was_truncated": was_truncated,
                "validation_issues": issues,
                "extracted": result,
            }
            write_json(out_path, output_payload)

            return {
                "notice_id": notice_id,
                "input_path": str(md_path),
                "output_path": str(out_path),
                "status": "success" if not issues else "success_with_validation_issues",
                "error": "; ".join(issues),
                "was_truncated": was_truncated,
                "model": model,
            }

        except Exception as exc:
            last_error = repr(exc)
            logging.warning("Attempt %s/%s failed for %s: %s", attempt, retries, md_path.name, last_error)
            if attempt < retries:
                wait = sleep_seconds * attempt
                time.sleep(wait)

    return {
        "notice_id": notice_id,
        "input_path": str(md_path),
        "output_path": str(out_path),
        "status": "failed",
        "error": last_error,
        "was_truncated": was_truncated,
        "model": model,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Extract structured breach notice JSON from Markdown files using the OpenAI API."
    )
    parser.add_argument("--input-dir", required=True, type=Path, help="Folder containing .md files.")
    parser.add_argument("--output-dir", required=True, type=Path, help="Folder for JSON outputs.")
    parser.add_argument("--api-key-file", type=Path, default=None, help="Optional file containing the OpenAI API key.")
    parser.add_argument("--model", default="gpt-4o-mini", help="OpenAI model to use. Default: gpt-4o-mini")
    parser.add_argument("--limit", type=int, default=None, help="Only process the first N Markdown files.")
    parser.add_argument("--recursive", action="store_true", help="Find Markdown files recursively.")
    parser.add_argument("--overwrite", action="store_true", help="Overwrite existing JSON outputs.")
    parser.add_argument("--max-chars", type=int, default=70000, help="Max input characters per document. Use 0 for no truncation.")
    parser.add_argument("--max-output-tokens", type=int, default=1200, help="Max output tokens per API response.")
    parser.add_argument("--retries", type=int, default=3, help="Retry failed API calls this many times.")
    parser.add_argument("--sleep", type=float, default=2.0, help="Base sleep seconds between retries.")
    parser.add_argument("--dry-run", action="store_true", help="Do not call API; print the first prompt preview.")
    args = parser.parse_args()

    if not args.input_dir.exists():
        raise FileNotFoundError(f"Input directory does not exist: {args.input_dir}")

    args.output_dir.mkdir(parents=True, exist_ok=True)
    logs_dir = args.output_dir / "logs"
    setup_logging(logs_dir / "extract_breach_info_openai.log")

    md_files = list(iter_markdown_files(args.input_dir, recursive=args.recursive))
    if args.limit is not None:
        md_files = md_files[: args.limit]

    if not md_files:
        logging.warning("No Markdown files found in %s", args.input_dir)
        return

    if args.dry_run:
        sample_text = md_files[0].read_text(encoding="utf-8", errors="replace")
        metadata, body = parse_frontmatter(sample_text)
        extraction_input = ExtractionInput(
            md_path=md_files[0],
            notice_id=make_notice_id(md_files[0], metadata),
            metadata=metadata,
            document_text=body,
        )
        prompt, was_truncated = build_user_prompt(extraction_input, max_chars=args.max_chars)
        print("DRY RUN. No API call made.")
        print(f"Files found: {len(md_files)}")
        print(f"First file: {md_files[0]}")
        print(f"Prompt truncated: {was_truncated}")
        print("\n--- SYSTEM PROMPT ---\n")
        print(SYSTEM_PROMPT)
        print("\n--- USER PROMPT PREVIEW ---\n")
        print(prompt[:5000])
        if len(prompt) > 5000:
            print("\n[Prompt preview cut off after 5000 characters.]")
        return

    api_key = read_api_key(args.api_key_file)
    if not api_key:
        raise RuntimeError(
            "No OpenAI API key found. Set OPENAI_API_KEY or pass --api-key-file.\n"
            "PowerShell example:\n"
            '    $env:OPENAI_API_KEY = "sk-..."\n'
        )

    if OpenAI is None:
        raise RuntimeError(
            "Missing dependency: openai\n"
            "Install it with:\n\n"
            "    pip install openai\n"
        )

    client = OpenAI(api_key=api_key)

    run_manifest_path = args.output_dir / "extraction_manifest.csv"
    review_queue_path = args.output_dir / "review_queue.csv"

    manifest_fields = [
        "notice_id",
        "input_path",
        "output_path",
        "status",
        "error",
        "was_truncated",
        "model",
    ]

    review_fields = [
        "notice_id",
        "input_path",
        "output_path",
        "reason",
        "model",
    ]

    logging.info("Processing %s Markdown files with model=%s", len(md_files), args.model)

    for i, md_path in enumerate(md_files, start=1):
        logging.info("[%s/%s] Processing %s", i, len(md_files), md_path.name)

        row = process_one_file(
            client=client,
            md_path=md_path,
            output_dir=args.output_dir,
            model=args.model,
            max_chars=args.max_chars,
            max_output_tokens=args.max_output_tokens,
            overwrite=args.overwrite,
            retries=args.retries,
            sleep_seconds=args.sleep,
        )
        append_csv_row(run_manifest_path, manifest_fields, row)

        if row["status"] not in {"success", "skipped_existing"}:
            append_csv_row(
                review_queue_path,
                review_fields,
                {
                    "notice_id": row["notice_id"],
                    "input_path": row["input_path"],
                    "output_path": row["output_path"],
                    "reason": row["error"] or row["status"],
                    "model": row["model"],
                },
            )

    logging.info("Done. Results saved to %s", args.output_dir)
    logging.info("Run manifest: %s", run_manifest_path)
    logging.info("Review queue: %s", review_queue_path)


if __name__ == "__main__":
    main()
