#!/usr/bin/env python3
"""
processed2_extraction_core.py

Purpose:
    Shared runner for processed2 breach extraction scripts. Entry points provide
    state/use-case specific schemas, prompts, defaults, and metadata filters.

Recommended workflow:
    PDF -> Markdown -> state/use-case entrypoint script -> JSON -> validation/review

Security:
    Do not hardcode your API key in this script.
    Use OPENAI_API_KEY as an environment variable, or pass --api-key-file
    pointing to a plain text file that contains only the key.

Install:
    pip install openai

PowerShell example:
    $env:OPENAI_API_KEY = "sk-..."
    python .\scripts\breach_extraction\extraction_scripts\extract_breach_info_ca.py `
      --input-dir .\data\interim\california\markdown `
      --limit 10 `
      --overwrite

Linux / SLURM example:
    export OPENAI_API_KEY="sk-..."
    python scripts/breach_extraction/extraction_scripts/extract_breach_info_ca.py \
      --input-dir data/interim/california/markdown \
      --limit 10 \
      --overwrite

Default output folder:
    data/processed2/california/model_json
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
# Structured output schema constants for processed2 extraction
# ---------------------------------------------------------------------------

STANDARDIZED_DATA_TYPES = [
    "name",
    "address",
    "date_of_birth",
    "social_security_number",
    "drivers_license_or_state_id",
    "financial_account",
    "payment_card",
    "medical_information",
    "health_insurance_information",
    "login_credentials",
    "passport_number",
    "tax_information",
    "biometric_information",
    "other",
    "unknown",
]

STANDARDIZED_REMEDIATION_ACTIONS = [
    "contained_incident",
    "secured_network_or_systems",
    "launched_investigation",
    "hired_cybersecurity_professionals",
    "reviewed_files_or_data",
    "restored_systems",
    "reset_or_rotated_credentials",
    "enhanced_security_controls",
    "ceased_use_of_affected_tool_or_vendor",
    "notified_law_enforcement",
    "notified_regulators",
    "offered_credit_monitoring",
    "provided_call_center",
    "other",
    "unknown",
]

REMEDIATION_ACTION_TO_FLAG = {
    "contained_incident": "contained_incident",
    "secured_network_or_systems": "secured_network_or_systems",
    "launched_investigation": "launched_investigation",
    "hired_cybersecurity_professionals": "hired_cybersecurity_professionals",
    "reviewed_files_or_data": "reviewed_files_or_data",
    "restored_systems": "restored_systems",
    "reset_or_rotated_credentials": "reset_or_rotated_credentials",
    "enhanced_security_controls": "enhanced_security_controls",
    "ceased_use_of_affected_tool_or_vendor": "ceased_use_of_affected_tool_or_vendor",
    "notified_law_enforcement": "law_enforcement_notified",
    "notified_regulators": "regulators_notified",
    "offered_credit_monitoring": "credit_monitoring_offered",
    "provided_call_center": "call_center_provided",
    "other": "other_remediation_action",
    "unknown": "unknown_remediation_action",
}
REMEDIATION_FLAG_FIELDS = list(REMEDIATION_ACTION_TO_FLAG.values())

INCIDENT_TYPES = [
    "unauthorized_access",
    "ransomware",
    "phishing",
    "employee_error",
    "lost_or_stolen_device",
    "third_party_vendor",
    "misdirected_email_or_mail",
    "system_misconfiguration",
    "accidental_disclosure",
    "data_exposure",
    "unknown",
    "other",
]

ATTACK_VECTORS = [
    "network_intrusion",
    "unauthorized_server_access",
    "phishing_or_social_engineering",
    "compromised_credentials",
    "malware",
    "ransomware_or_extortion",
    "third_party_vendor_system",
    "misdirected_email_or_mail",
    "lost_or_stolen_device_or_files",
    "employee_error",
    "system_misconfiguration",
    "paper_records",
    "unknown",
    "other",
]

EXTRACTION_CONFIDENCE_LEVELS = ["high", "medium", "low"]
REVIEW_PRIORITIES = ["low", "medium", "high"]
DEFAULT_MODEL = "gpt-5.4-mini"
DEFAULT_REASONING_EFFORT = "low"
DEFAULT_TEXT_VERBOSITY = "low"
DEFAULT_MAX_OUTPUT_TOKENS = 12000
REASONING_EFFORTS = ["none", "minimal", "low", "medium", "high", "xhigh"]
TEXT_VERBOSITIES = ["low", "medium", "high"]

REVIEW_REASON_CODES = [
    "unreadable_or_incomplete_notice",
    "low_ocr_quality",
    "sample_notice_placeholders",
    "unclear_breached_entity",
    "unclear_notifying_entity",
    "unclear_vendor_involvement",
    "information_types_unclear",
    "affected_count_missing",
    "state_resident_count_missing",
    "missing_notice_date",
    "missing_breach_or_discovery_date",
    "conflicting_incident_dates",
    "ambiguous_incident_type",
    "ambiguous_attack_vector",
    "conflicting_information_types",
    "metadata_document_conflict",
]

IMPORTANT_FIELD_PATHS = [
    "entities.organization_name",
    "entities.notifying_entity",
    "entities.breached_entity",
    "entities.vendor_name",
    "dates.breach_start_date",
    "dates.breach_end_date",
    "dates.discovery_date",
    "dates.notice_date",
    "dates.reported_date",
    "affected_individuals.total",
    "affected_individuals.state",
    "affected_individuals.state_residents",
    "incident.incident_type",
    "incident.attack_vector",
    "information_compromised.raw_text",
    "remediation_actions.raw_text",
]

DATA_TYPE_FIELDS = [
    "name",
    "address",
    "date_of_birth",
    "social_security_number",
    "drivers_license_or_state_id",
    "financial_account",
    "payment_card",
    "medical_information",
    "health_insurance_information",
    "login_credentials",
    "passport_number",
    "tax_information",
    "biometric_information",
]

DATA_TYPE_TO_STANDARDIZED = {
    "name": "name",
    "address": "address",
    "date_of_birth": "date_of_birth",
    "social_security_number": "social_security_number",
    "drivers_license_or_state_id": "drivers_license_or_state_id",
    "financial_account": "financial_account",
    "payment_card": "payment_card",
    "medical_information": "medical_information",
    "health_insurance_information": "health_insurance_information",
    "login_credentials": "login_credentials",
    "passport_number": "passport_number",
    "tax_information": "tax_information",
    "biometric_information": "biometric_information",
}

SENSITIVE_DATA_TYPE_FIELDS = [
    "social_security_number",
    "drivers_license_or_state_id",
    "financial_account",
    "payment_card",
    "medical_information",
    "health_insurance_information",
    "login_credentials",
    "passport_number",
    "tax_information",
    "biometric_information",
]

SENSITIVE_OTHER_PATTERNS = [
    r"\bgenetic\b",
    r"\bdna\b",
    r"\bprecise geolocation\b",
    r"\bgeolocation\b",
    r"\blocation data\b",
    r"\bcitizenship\b",
    r"\bimmigration\b",
    r"\brace\b",
    r"\bracial\b",
    r"\bethnic\b",
    r"\breligious\b",
    r"\breligion\b",
    r"\bphilosophical\b",
    r"\bunion membership\b",
    r"\bmail contents?\b",
    r"\bemail contents?\b",
    r"\btext message contents?\b",
    r"\bsex life\b",
    r"\bsexual orientation\b",
    r"\bmilitary id\b",
    r"\bmilitary identification\b",
    r"\bgovernment id\b",
    r"\bgovernment identification\b",
    r"\btax identification\b",
    r"\btaxpayer identification\b",
]

STATE_NAME_BY_ABBREVIATION = {
    "AL": "Alabama",
    "AK": "Alaska",
    "AZ": "Arizona",
    "AR": "Arkansas",
    "CA": "California",
    "CO": "Colorado",
    "CT": "Connecticut",
    "DE": "Delaware",
    "DC": "District of Columbia",
    "FL": "Florida",
    "GA": "Georgia",
    "HI": "Hawaii",
    "ID": "Idaho",
    "IL": "Illinois",
    "IN": "Indiana",
    "IA": "Iowa",
    "KS": "Kansas",
    "KY": "Kentucky",
    "LA": "Louisiana",
    "ME": "Maine",
    "MD": "Maryland",
    "MA": "Massachusetts",
    "MI": "Michigan",
    "MN": "Minnesota",
    "MS": "Mississippi",
    "MO": "Missouri",
    "MT": "Montana",
    "NE": "Nebraska",
    "NV": "Nevada",
    "NH": "New Hampshire",
    "NJ": "New Jersey",
    "NM": "New Mexico",
    "NY": "New York",
    "NC": "North Carolina",
    "ND": "North Dakota",
    "OH": "Ohio",
    "OK": "Oklahoma",
    "OR": "Oregon",
    "PA": "Pennsylvania",
    "RI": "Rhode Island",
    "SC": "South Carolina",
    "SD": "South Dakota",
    "TN": "Tennessee",
    "TX": "Texas",
    "UT": "Utah",
    "VT": "Vermont",
    "VA": "Virginia",
    "WA": "Washington",
    "WV": "West Virginia",
    "WI": "Wisconsin",
    "WY": "Wyoming",
}
STATE_NAMES = set(STATE_NAME_BY_ABBREVIATION.values())


FALLBACK_BREACH_NOTICE_JSON_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "entities": {
            "type": "object",
            "properties": {
                "organization_name": {
                    "type": ["string", "null"],
                    "description": "Best overall organization name for the notice. Usually the breached entity unless a separate notifying entity is more central.",
                },
                "notifying_entity": {
                    "type": ["string", "null"],
                    "description": "Entity that sent or filed the notice. If the organization notified on its own behalf, use the same name as breached_entity.",
                },
                "breached_entity": {
                    "type": ["string", "null"],
                    "description": "Entity whose systems, files, network, or data were breached or exposed.",
                },
                "third_party_vendor_involved": {
                    "type": ["boolean", "null"],
                    "description": "Whether a vendor/service provider/contractor/outside third party was involved in the incident or affected system.",
                },
                "vendor_name": {
                    "type": ["string", "null"],
                    "description": "Vendor/service provider/contractor name if stated. Otherwise null.",
                },
            },
            "required": [
                "organization_name",
                "notifying_entity",
                "breached_entity",
                "third_party_vendor_involved",
                "vendor_name",
            ],
            "additionalProperties": False,
        },
        "dates": {
            "type": "object",
            "properties": {
                "breach_start_date": {
                    "type": ["string", "null"],
                    "description": "Earliest stated date of unauthorized access, exposure, intrusion, acquisition, or incident. Use YYYY-MM-DD, YYYY-MM, or YYYY.",
                },
                "breach_end_date": {
                    "type": ["string", "null"],
                    "description": "Latest stated date of unauthorized access, exposure, intrusion, acquisition, or incident. Null if only one date or no range is stated.",
                },
                "discovery_date": {
                    "type": ["string", "null"],
                    "description": "Date the organization discovered or identified the incident. Use YYYY-MM-DD, YYYY-MM, or YYYY.",
                },
                "notice_date": {
                    "type": ["string", "null"],
                    "description": "Date of the notification letter. Use YYYY-MM-DD, YYYY-MM, or YYYY.",
                },
                "reported_date": {
                    "type": ["string", "null"],
                    "description": "Date reported to the state regulator if stated in metadata or the document. Otherwise null.",
                },
            },
            "required": [
                "breach_start_date",
                "breach_end_date",
                "discovery_date",
                "notice_date",
                "reported_date",
            ],
            "additionalProperties": False,
        },
        "affected_individuals": {
            "type": "object",
            "properties": {
                "total": {
                    "type": ["integer", "null"],
                    "description": "Total number of affected individuals if explicitly stated. Null if not stated.",
                },
                "state": {
                    "type": ["string", "null"],
                    "description": "State associated with state_residents count, for example California. Null if not stated.",
                },
                "state_residents": {
                    "type": ["integer", "null"],
                    "description": "Number of affected residents in the named state if explicitly stated. Null if not stated.",
                },
            },
            "required": ["total", "state", "state_residents"],
            "additionalProperties": False,
        },
        "incident": {
            "type": "object",
            "properties": {
                "incident_type": {
                    "type": ["string", "null"],
                    "enum": INCIDENT_TYPES + [None],
                    "description": "Standardized incident type.",
                },
                "attack_vector": {
                    "type": ["string", "null"],
                    "enum": ATTACK_VECTORS + [None],
                    "description": "Standardized attack vector or cause if stated or strongly described.",
                },
                "ransomware_mentioned": {
                    "type": ["boolean", "null"],
                    "description": "True only if ransomware, ransom, extortion, encryption for payment, or a clear ransomware/extortion event is mentioned.",
                },
                "business_interruption_mentioned": {
                    "type": ["boolean", "null"],
                    "description": "True only if the notice mentions operational disruption, system outage, business interruption, inability to access systems, or similar disruption.",
                },
            },
            "required": [
                "incident_type",
                "attack_vector",
                "ransomware_mentioned",
                "business_interruption_mentioned",
            ],
            "additionalProperties": False,
        },
        "data_types_exposed": {
            "type": "object",
            "properties": {
                "name": {"type": ["boolean", "null"]},
                "address": {"type": ["boolean", "null"]},
                "date_of_birth": {"type": ["boolean", "null"]},
                "social_security_number": {"type": ["boolean", "null"]},
                "drivers_license_or_state_id": {"type": ["boolean", "null"]},
                "financial_account": {"type": ["boolean", "null"]},
                "payment_card": {"type": ["boolean", "null"]},
                "medical_information": {"type": ["boolean", "null"]},
                "health_insurance_information": {"type": ["boolean", "null"]},
                "login_credentials": {"type": ["boolean", "null"]},
                "passport_number": {"type": ["boolean", "null"]},
                "tax_information": {"type": ["boolean", "null"]},
                "biometric_information": {"type": ["boolean", "null"]},
                "other": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Other explicitly stated compromised information types that do not fit the standard flags.",
                },
            },
            "required": [
                "name",
                "address",
                "date_of_birth",
                "social_security_number",
                "drivers_license_or_state_id",
                "financial_account",
                "payment_card",
                "medical_information",
                "health_insurance_information",
                "login_credentials",
                "passport_number",
                "tax_information",
                "biometric_information",
                "other",
            ],
            "additionalProperties": False,
        },
        "information_compromised": {
            "type": "object",
            "properties": {
                "raw_text": {
                    "type": ["string", "null"],
                    "description": "Short quote or close excerpt from the notice describing the involved information. Null if not stated.",
                },
                "standardized_types": {
                    "type": "array",
                    "items": {"type": "string", "enum": STANDARDIZED_DATA_TYPES},
                    "description": "Standardized list of information types that were exposed or potentially involved.",
                },
            },
            "required": ["raw_text", "standardized_types"],
            "additionalProperties": False,
        },
        "remediation_actions": {
            "type": "object",
            "properties": {
                "raw_text": {
                    "type": ["string", "null"],
                    "description": "Shortest contiguous excerpt from the organization response section describing remediation, investigation, containment, notification, or consumer-protection actions. Do not quote generic consumer advice unless it describes an action the organization provided or paid for.",
                },
                "standardized_actions": {
                    "type": "array",
                    "items": {"type": "string", "enum": STANDARDIZED_REMEDIATION_ACTIONS},
                    "description": "Standardized response/remediation action categories supported by remediation_actions.raw_text. Use unknown only when the notice says action was taken but does not identify the action; do not combine unknown with specific actions.",
                },
            },
            "required": ["raw_text", "standardized_actions"],
            "additionalProperties": False,
        },
        "remediation_flags": {
            "type": "object",
            "properties": {
                "contained_incident": {"type": ["boolean", "null"]},
                "secured_network_or_systems": {"type": ["boolean", "null"]},
                "launched_investigation": {"type": ["boolean", "null"]},
                "hired_cybersecurity_professionals": {"type": ["boolean", "null"]},
                "reviewed_files_or_data": {"type": ["boolean", "null"]},
                "restored_systems": {"type": ["boolean", "null"]},
                "reset_or_rotated_credentials": {"type": ["boolean", "null"]},
                "enhanced_security_controls": {"type": ["boolean", "null"]},
                "ceased_use_of_affected_tool_or_vendor": {"type": ["boolean", "null"]},
                "law_enforcement_notified": {"type": ["boolean", "null"]},
                "regulators_notified": {"type": ["boolean", "null"]},
                "credit_monitoring_offered": {"type": ["boolean", "null"]},
                "call_center_provided": {"type": ["boolean", "null"]},
                "other_remediation_action": {"type": ["boolean", "null"]},
                "unknown_remediation_action": {"type": ["boolean", "null"]},
            },
            "required": [
                "contained_incident",
                "secured_network_or_systems",
                "launched_investigation",
                "hired_cybersecurity_professionals",
                "reviewed_files_or_data",
                "restored_systems",
                "reset_or_rotated_credentials",
                "enhanced_security_controls",
                "ceased_use_of_affected_tool_or_vendor",
                "law_enforcement_notified",
                "regulators_notified",
                "credit_monitoring_offered",
                "call_center_provided",
                "other_remediation_action",
                "unknown_remediation_action",
            ],
            "additionalProperties": False,
        },
        "severity_flags": {
            "type": "object",
            "properties": {
                "sensitive_records_exposed": {
                    "type": ["boolean", "null"],
                    "description": "Derived sensitive-records flag using California Civil Code Section 1798.140(ae)'s sensitive personal information categories and related breach-notification personal-information categories in Section 1798.82. True if exposed data includes SPII such as Social Security number, driver's license/state ID, passport number, financial account or payment card access data, medical or health insurance information, login credentials, tax ID/tax records, biometric information, or other explicitly sensitive categories such as genetic data, precise geolocation, citizenship/immigration status, racial or ethnic origin, religious or philosophical beliefs, union membership, mail/email/text contents, sex life or sexual orientation, military ID, or another government identity number. False if the involved-information section is clear and none of those categories were exposed. Null if the exposed data types are missing, unreadable, placeholder-only, or too vague to classify.",
                },
                "financial_info_exposed": {"type": ["boolean", "null"]},
                "large_breach": {
                    "type": ["boolean", "null"],
                    "description": "True if affected count is 500 or more. False if affected count is stated and below 500. Null if no count is available.",
                },
                "state_residents_count_available": {"type": ["boolean", "null"]},
                "total_count_available": {"type": ["boolean", "null"]},
                "has_notice_document": {"type": ["boolean", "null"]},
            },
            "required": [
                "sensitive_records_exposed",
                "financial_info_exposed",
                "large_breach",
                "state_residents_count_available",
                "total_count_available",
                "has_notice_document",
            ],
            "additionalProperties": False,
        },
        "quality_control": {
            "type": "object",
            "properties": {
                "extraction_confidence": {
                    "type": ["string", "null"],
                    "enum": EXTRACTION_CONFIDENCE_LEVELS + [None],
                    "description": "Overall confidence in the extraction: high, medium, or low. Use null only if the text is not readable enough to assess.",
                },
                "review_priority": {
                    "type": ["string", "null"],
                    "enum": REVIEW_PRIORITIES + [None],
                    "description": "Manual review priority: high for unreadable/contradictory/high-impact uncertain records, medium for partial uncertainty, low for clean straightforward notices.",
                },
                "review_reasons": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Short reasons this record may need manual review. Use [] when no special review reason is present.",
                },
                "missing_important_fields": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Important fields that could not be extracted because they were absent or unclear, using schema paths such as dates.discovery_date.",
                },
            },
            "required": [
                "extraction_confidence",
                "review_priority",
                "review_reasons",
                "missing_important_fields",
            ],
            "additionalProperties": False,
        },
    },
    "required": [
        "entities",
        "dates",
        "affected_individuals",
        "incident",
        "data_types_exposed",
        "information_compromised",
        "remediation_actions",
        "remediation_flags",
        "severity_flags",
        "quality_control",
    ],
    "additionalProperties": False,
}


@dataclass(frozen=True)
class PromptTemplate:
    system_prompt: str
    field_guidance: str


@dataclass(frozen=True)
class ExtractionRunConfig:
    script_name: str
    description: str
    schema_filename: str
    prompt_filename: str
    default_output_dir: Path
    log_filename: str
    response_schema_name: str = "breach_notice_processed2"
    default_state: str = "California"
    prompt_metadata_fields: Tuple[str, ...] = (
        "notice_id",
        "raw_text_path",
        "source_url",
        "pdf_url",
        "source_pdf",
        "state",
        "was_truncated_by_script",
    )


def find_project_root(start_path: Path) -> Path:
    """Find the nearest parent containing repo schema and prompt folders."""
    for candidate in [start_path, *start_path.parents]:
        if (
            (candidate / "schema").is_dir()
            and (candidate / "scripts" / "breach_extraction" / "extraction_prompts").is_dir()
        ):
            return candidate
    raise FileNotFoundError(
        "Could not find project root containing schema/ and scripts/breach_extraction/extraction_prompts/ "
        f"from {start_path}"
    )


def load_breach_notice_json_schema(schema_path: Path) -> Dict[str, Any]:
    """
    Load the configured processed2 extraction schema.
    """
    if not schema_path.exists():
        raise FileNotFoundError(f"Configured schema file does not exist: {schema_path}")

    with schema_path.open("r", encoding="utf-8") as schema_file:
        return json.load(schema_file)


def load_prompt_template(prompt_path: Path) -> PromptTemplate:
    """
    Load a Markdown extraction prompt and split it at the System Prompt section.
    """
    if not prompt_path.exists():
        raise FileNotFoundError(f"Configured prompt file does not exist: {prompt_path}")

    prompt_text = prompt_path.read_text(encoding="utf-8")
    system_heading = re.search(r"^##\s+System Prompt\s*$", prompt_text, flags=re.MULTILINE)
    if not system_heading:
        raise ValueError(f"Prompt file must contain a '## System Prompt' heading: {prompt_path}")

    after_heading = prompt_text[system_heading.end() :].lstrip()
    next_heading = re.search(r"^##\s+", after_heading, flags=re.MULTILINE)
    if next_heading:
        system_prompt = after_heading[: next_heading.start()].strip()
        field_guidance = after_heading[next_heading.start() :].strip()
    else:
        system_prompt = after_heading.strip()
        field_guidance = ""

    if not system_prompt:
        raise ValueError(f"Prompt file contains an empty System Prompt section: {prompt_path}")

    return PromptTemplate(system_prompt=system_prompt, field_guidance=field_guidance)


BREACH_NOTICE_JSON_SCHEMA: Dict[str, Any] = FALLBACK_BREACH_NOTICE_JSON_SCHEMA
SCHEMA_PATH: Optional[Path] = None
PROMPT_PATH: Optional[Path] = None
RESPONSE_SCHEMA_NAME = "breach_notice_processed2"
PROMPT_METADATA_FIELDS: Tuple[str, ...] = (
    "notice_id",
    "raw_text_path",
    "source_url",
    "pdf_url",
    "source_pdf",
    "state",
    "was_truncated_by_script",
)
DEFAULT_PROMPT_STATE = "California"


SYSTEM_PROMPT = """You are a careful research data extraction assistant.

Your task is to extract structured information from U.S. data breach notification letters.

Rules:
- Use only the supplied document text and metadata.
- Do not guess, fill placeholders, or complete sample-template language.
- Prefer the main notice letter over attached credit monitoring, identity-theft, and mailing boilerplate.
- Do not treat credit bureau boilerplate as evidence that financial information, SSNs, payment cards, medical data, driver's licenses, or credentials were exposed.
- Do not treat generic identity-theft advice as evidence of exposed data types.
- Ignore mailing artifacts, recipient addresses, barcodes, page codes, return-mail processing text, and notice-administrator boilerplate.
- Return only the JSON object requested by the schema.
"""


FIELD_GUIDANCE = """Field guidance:

Global evidence rules:
- true means there is direct support in the notice or metadata for that exact field.
- false means the relevant notice section is present and clearly excludes that field or category.
- null means the relevant section is missing, unreadable, placeholder-only, or too vague to determine.
- For data type fields, use false only when the notice identifies the involved information and the category is absent from that list.
- Use null, not false, when the notice only says "personal information" or uses placeholders such as "Variable Text", "[INSERT]", "<<Data Elements>>", or similar template text.

Entities:
- organization_name is the main organization for the record, usually the breached entity.
- notifying_entity is the entity sending or filing the notice. It may be the same as breached_entity.
- breached_entity is the entity whose systems, files, network, account, email, vendor relationship, or data were breached or exposed.
- third_party_vendor_involved is true only when a vendor, service provider, contractor, outside company, external platform, or third party handled the affected system/data or caused the event.
- third_party_vendor_involved is false when the reporting organization itself was breached and no vendor involvement is stated.
- vendor_name is only the involved vendor/service provider/contractor name, if stated.
- Do not treat IDX, Cyberscout, Experian, Equifax, TransUnion, outside counsel, mailing vendors, call centers, or forensic investigators as vendor_name unless the notice says that entity was the breached or affected vendor.

Dates:
- Use YYYY-MM-DD for full dates, YYYY-MM for month/year only, YYYY for year only, and null if not stated.
- Do not invent missing day or month values.
- breach_start_date is the earliest stated date of unauthorized access, exposure, intrusion, acquisition, theft, loss, disclosure, or incident.
- breach_end_date is the latest stated date in a breach or access range. Use null if only one incident date is stated.
- discovery_date is when the organization discovered, identified, detected, or learned of the incident.
- Do not use file-review completion, restoration, law-enforcement notification, vendor notification, or credit-monitoring enrollment dates as breach/discovery dates unless the notice explicitly says they are the only discovery-like date.
- notice_date is the date of the notification letter.
- reported_date is the date reported to a state regulator only if explicitly stated in metadata or the document.

Affected individuals:
- total is the total number of affected people only if explicitly stated. Remove commas before converting to an integer.
- state is the full state name tied to state_residents, not the filing jurisdiction, metadata state, recipient state, organization location, or return address.
- state_residents is the number of affected residents of the named state only if explicitly stated.
- If state_residents is null, state must be null.
- If a state count is stated as an abbreviation such as CA or RI, return the full state name.
- If multiple state counts are present, use the count for the state named in the metadata when it is explicitly stated; otherwise use the clearest California count for California SB24 notices. Do not combine multiple states.

Incident classification:
- Choose the most specific incident_type supported by the main incident description.
- Precedence: ransomware, phishing, third_party_vendor, lost_or_stolen_device, misdirected_email_or_mail, system_misconfiguration, employee_error, accidental_disclosure, unauthorized_access, data_exposure, unknown, other.
- Use ransomware when ransomware or extortion is named or clearly described.
- Use phishing when phishing or social engineering caused credential compromise.
- Use third_party_vendor when the main event occurred at a vendor/service provider.
- Use unauthorized_access for hacking, intrusion, unauthorized person gained access, unauthorized activity, or unauthorized acquisition.
- Use data_exposure when data was exposed but the mechanism is not clear.
- Use unknown when an incident happened but the type is not stated.
- Use other only if none of the allowed categories fit.

Attack vector:
- Choose the most specific allowed value supported by the notice.
- Precedence: ransomware_or_extortion, phishing_or_social_engineering, compromised_credentials, third_party_vendor_system, lost_or_stolen_device_or_files, misdirected_email_or_mail, system_misconfiguration, employee_error, malware, unauthorized_server_access, network_intrusion, paper_records, unknown, other.
- Use third_party_vendor_system only when the affected system/data was handled by an outside vendor/service provider/contractor.
- Use unauthorized_server_access when the notice mentions unauthorized access to servers, systems, network, or files but does not identify a more specific vector.
- Use network_intrusion when the notice describes intrusion into a network environment.
- Use unknown when the notice says an incident occurred but does not describe the vector.

Ransomware and interruption flags:
- ransomware_mentioned is true if ransomware, ransom, extortion, encryption for payment, or a clear ransomware/extortion event is mentioned.
- ransomware_mentioned is false if the incident is described and ransomware/extortion is not mentioned.
- ransomware_mentioned is null only when the incident text is not readable enough to tell.
- business_interruption_mentioned is true only if the notice mentions operational disruption, outage, systems unavailable, operations affected, inability to access systems, or business interruption.
- business_interruption_mentioned is false if the incident is described and operational disruption is not mentioned.
- business_interruption_mentioned is null only when the incident text is not readable enough to tell.

Data types exposed:
- Set fields based only on the main section describing the involved information, such as "What Information Was Involved".
- Do not use credit monitoring boilerplate, generic fraud-prevention advice, or sample placeholders as data-type evidence.
- name is true if name is listed or named personal information is clearly part of the compromised information.
- financial_account includes bank account, routing number, financial account number, account number, or banking information.
- payment_card includes credit card, debit card, payment card number, expiration, CVV, or payment card information.
- medical_information includes treatment, diagnosis, clinical information, medical record number, provider, patient ID, or care information.
- health_insurance_information includes policy number, subscriber number, health plan, insurance information, Medicaid ID, or Medicare ID.
- login_credentials includes usernames with passwords, passwords, PINs, security questions/answers, access credentials, tokens, or account login data.
- drivers_license_or_state_id includes driver's license, driver license, state ID, or government-issued ID where state ID is indicated.
- other should list only concrete, explicitly stated data types that do not fit a standard field, such as phone number, email address, employee ID, student ID, or username without password.
- Do not put "personal information", "data elements", "information", "Variable Text", placeholders, full sentences, or boilerplate phrases in other.

information_compromised.raw_text:
- Return the shortest contiguous excerpt from the main involved-information section that lists the exposed or potentially exposed information.
- Do not quote credit monitoring boilerplate, generic fraud prevention text, or notice-administrator text.
- For placeholder-only sample language, return the placeholder excerpt only if it is the only evidence and add sample_notice_placeholders to review_reasons.
- Return null if the notice does not state what information was involved.

information_compromised.standardized_types:
- Use only the allowed standardized categories.
- Include every category whose data_types_exposed flag is true.
- Include other only when data_types_exposed.other has at least one concrete item.
- Use unknown only when the notice says personal information was involved but does not identify the type.
- Do not combine unknown with any specific standardized type.
- Use [] only if the notice clearly says no personal information was exposed.

remediation_actions.raw_text:
- Return the shortest contiguous excerpt from the organization's response/remediation section describing actions taken.
- Prefer sections such as "What We Are Doing", "What We Did", "Our Response", "What Happened", or equivalent response language.
- Include organization actions such as investigation, containment, system restoration, password rotation, security enhancements, law-enforcement notification, regulator notification, credit monitoring offers, or call-center support.
- Do not quote generic consumer advice such as fraud alerts, security freezes, free credit reports, or "remain vigilant" unless it describes a service or action the organization provided or paid for.
- Return null if the notice does not describe any organization response or remediation action.

remediation_actions.standardized_actions:
- Use only the allowed standardized remediation action categories.
- Include every supported action described in remediation_actions.raw_text.
- Use offered_credit_monitoring when the organization offers paid or complimentary credit monitoring, identity monitoring, identity protection, or similar services.
- Use provided_call_center when the organization provides a dedicated hotline, call center, response line, or assistance line for the incident.
- Use unknown only when the notice says response/remediation action was taken but does not identify the action.
- Do not combine unknown with specific actions.
- Use [] only if the notice clearly describes no organization remediation action.

remediation_flags:
- These fields are derived from remediation_actions.standardized_actions.
- Set a flag to true when the corresponding standardized action is present.
- Set a flag to false when remediation_actions.standardized_actions is a clear list and the corresponding action is absent.
- Use null only when remediation_actions.standardized_actions cannot be determined.
- contained_incident matches contained_incident.
- secured_network_or_systems matches secured_network_or_systems.
- launched_investigation matches launched_investigation.
- hired_cybersecurity_professionals matches hired_cybersecurity_professionals.
- reviewed_files_or_data matches reviewed_files_or_data.
- restored_systems matches restored_systems.
- reset_or_rotated_credentials matches reset_or_rotated_credentials.
- enhanced_security_controls matches enhanced_security_controls.
- ceased_use_of_affected_tool_or_vendor matches ceased_use_of_affected_tool_or_vendor.
- law_enforcement_notified matches notified_law_enforcement.
- regulators_notified matches notified_regulators.
- credit_monitoring_offered matches offered_credit_monitoring.
- call_center_provided matches provided_call_center.
- other_remediation_action matches other.
- unknown_remediation_action matches unknown.

severity_flags:
- These fields are derived from data_types_exposed and affected_individuals.
- sensitive_records_exposed is derived using California Civil Code Section 1798.140(ae)'s sensitive personal information categories and related breach-notification categories in Section 1798.82.
- Set sensitive_records_exposed true when exposed data includes Social Security number, driver's license/state ID, passport number, financial account or payment card access data, medical or health insurance information, login credentials, tax ID/tax records, biometric information, or another explicitly sensitive category such as genetic data, precise geolocation, citizenship/immigration status, racial or ethnic origin, religious or philosophical beliefs, union membership, mail/email/text contents, sex life or sexual orientation, military ID, or other government identity number.
- Set sensitive_records_exposed false when the involved-information section is clear and none of those sensitive categories were exposed.
- Set sensitive_records_exposed null when the involved-information section is missing, unreadable, placeholder-only, or too vague to classify.
- financial_info_exposed is true if financial_account or payment_card is true; false if both are false; null otherwise.
- large_breach is true if total or state_residents is 500 or higher; false if at least one affected count is stated and every stated count is below 500; null if no affected count is available.
- state_residents_count_available is true if state_residents is not null, otherwise false.
- total_count_available is true if total is not null, otherwise false.
- has_notice_document is true if the supplied text is a readable notice; false if parsing failed or no notice text is present; null if unclear.

quality_control.extraction_confidence:
- high means the notice text is readable and key fields are stated clearly.
- medium means the notice is mostly readable but important fields are absent, ambiguous, placeholder-only, or require careful interpretation.
- low means the text is hard to read, incomplete, conflicting, or the extraction depends on weak evidence.
- null only when the document is not readable enough to judge confidence.

quality_control.review_priority:
- high when confidence is low, the notice is unreadable/incomplete, entity roles or exposed information are unclear, or important dates/counts conflict.
- medium when confidence is medium or important fields are missing but the core record is usable.
- low when confidence is high and no special review concern is present.
- null only when the document is not readable enough to assign priority.

quality_control.review_reasons:
- Use only these codes:
  unreadable_or_incomplete_notice, low_ocr_quality, sample_notice_placeholders, unclear_breached_entity, unclear_notifying_entity, unclear_vendor_involvement, information_types_unclear, affected_count_missing, state_resident_count_missing, missing_notice_date, missing_breach_or_discovery_date, conflicting_incident_dates, ambiguous_incident_type, ambiguous_attack_vector, conflicting_information_types, metadata_document_conflict.
- Use [] when review_priority is low and there are no special review reasons.

quality_control.missing_important_fields:
- Use only schema paths from this list:
  entities.organization_name, entities.notifying_entity, entities.breached_entity, entities.vendor_name, dates.breach_start_date, dates.breach_end_date, dates.discovery_date, dates.notice_date, dates.reported_date, affected_individuals.total, affected_individuals.state, affected_individuals.state_residents, incident.incident_type, incident.attack_vector, information_compromised.raw_text, remediation_actions.raw_text.
- Include a path only when it is null or unclear and matters for downstream analysis.
- Use [] when no important field is missing.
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
    text = text.lstrip("\ufeff")
    if not text.startswith("---"):
        return {}, text

    end_match = re.search(r"\n---\s*\n", text[3:], flags=re.MULTILINE)
    if not end_match:
        return {}, text

    end_index = 3 + end_match.end()
    frontmatter_block = text[3 : 3 + end_match.start()]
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


def build_prompt_metadata(extraction_input: ExtractionInput, was_truncated: bool) -> Dict[str, Any]:
    all_metadata: Dict[str, Any] = {
        "notice_id": extraction_input.notice_id,
        "raw_text_path": str(extraction_input.md_path),
        "source_url": extraction_input.metadata.get("source_url") or None,
        "pdf_url": extraction_input.metadata.get("pdf_url") or extraction_input.metadata.get("source_pdf_url") or None,
        "source_pdf": extraction_input.metadata.get("source_pdf") or None,
        "state": extraction_input.metadata.get("state") or DEFAULT_PROMPT_STATE,
        "was_truncated_by_script": was_truncated,
    }

    prompt_metadata: Dict[str, Any] = {}
    for field in PROMPT_METADATA_FIELDS:
        if field in all_metadata:
            prompt_metadata[field] = all_metadata[field]
        else:
            prompt_metadata[field] = extraction_input.metadata.get(field) or None

    return prompt_metadata


def build_user_prompt(extraction_input: ExtractionInput, max_chars: int) -> Tuple[str, bool]:
    clean_text, was_truncated = clean_for_prompt(extraction_input.document_text, max_chars=max_chars)

    metadata_for_prompt = build_prompt_metadata(extraction_input, was_truncated)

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


def supports_reasoning_controls(model: str) -> bool:
    """
    Reasoning controls are supported by GPT-5-family and o-series reasoning models.
    Keep this conservative so older model overrides such as gpt-4o-mini still work.
    """
    normalized = model.lower()
    return normalized.startswith("gpt-5") or re.match(r"^o\d", normalized) is not None


def supports_text_verbosity(model: str) -> bool:
    normalized = model.lower()
    return normalized.startswith("gpt-5")


def to_debug_value(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, list):
        return [to_debug_value(item) for item in value]
    if isinstance(value, dict):
        return {key: to_debug_value(item) for key, item in value.items()}
    if hasattr(value, "model_dump"):
        try:
            return value.model_dump(mode="json")
        except TypeError:
            return value.model_dump()
    if hasattr(value, "to_dict"):
        return value.to_dict()
    return repr(value)


def compact_json(value: Any, max_chars: int = 1200) -> str:
    text = json.dumps(to_debug_value(value), ensure_ascii=False, default=str)
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + "...[truncated]"


def get_attr_or_key(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


def get_response_output_text(response: Any) -> Optional[str]:
    output_text = get_attr_or_key(response, "output_text")
    if isinstance(output_text, str) and output_text:
        return output_text

    text_parts: List[str] = []
    for item in get_attr_or_key(response, "output", []) or []:
        for content in get_attr_or_key(item, "content", []) or []:
            text = get_attr_or_key(content, "text")
            if isinstance(text, str) and text:
                text_parts.append(text)

    if text_parts:
        return "".join(text_parts)
    return None


def summarize_response(response: Any) -> str:
    output_summary: List[Dict[str, Any]] = []
    for item in get_attr_or_key(response, "output", []) or []:
        content_summary: List[Dict[str, Any]] = []
        for content in get_attr_or_key(item, "content", []) or []:
            text = get_attr_or_key(content, "text")
            content_summary.append(
                {
                    "type": get_attr_or_key(content, "type"),
                    "text_chars": len(text) if isinstance(text, str) else None,
                    "refusal": get_attr_or_key(content, "refusal"),
                }
            )
        output_summary.append(
            {
                "type": get_attr_or_key(item, "type"),
                "status": get_attr_or_key(item, "status"),
                "role": get_attr_or_key(item, "role"),
                "content": content_summary,
            }
        )

    return (
        f"response_status={get_attr_or_key(response, 'status')}; "
        f"incomplete_details={compact_json(get_attr_or_key(response, 'incomplete_details'))}; "
        f"error={compact_json(get_attr_or_key(response, 'error'))}; "
        f"usage={compact_json(get_attr_or_key(response, 'usage'))}; "
        f"output={compact_json(output_summary)}"
    )


def call_openai(
    client: OpenAI,
    model: str,
    system_prompt: str,
    user_prompt: str,
    max_output_tokens: int,
    reasoning_effort: Optional[str],
    text_verbosity: Optional[str],
) -> Dict[str, Any]:
    """
    Calls the Responses API with Structured Outputs.
    """
    text_options: Dict[str, Any] = {
        "format": {
            "type": "json_schema",
            "name": RESPONSE_SCHEMA_NAME,
            "schema": BREACH_NOTICE_JSON_SCHEMA,
            "strict": True,
        }
    }
    if text_verbosity and supports_text_verbosity(model):
        text_options["verbosity"] = text_verbosity

    request_options: Dict[str, Any] = {
        "model": model,
        "input": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "text": text_options,
        "max_output_tokens": max_output_tokens,
    }
    if reasoning_effort and supports_reasoning_controls(model):
        request_options["reasoning"] = {"effort": reasoning_effort}

    response = client.responses.create(**request_options)
    response_summary = summarize_response(response)

    status = get_attr_or_key(response, "status")
    if status in {"failed", "cancelled", "incomplete"}:
        raise RuntimeError(f"OpenAI response did not complete. {response_summary}")

    output_text = get_response_output_text(response)
    if not output_text:
        raise RuntimeError(f"OpenAI response contained no output text. {response_summary}")

    try:
        return json.loads(output_text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"Model output was not valid JSON: {exc}; "
            f"output_chars={len(output_text)}; {response_summary}"
        ) from exc


def _nested_get(data: Dict[str, Any], path: str) -> Any:
    current: Any = data
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def _nested_set(data: Dict[str, Any], path: str, value: Any) -> None:
    current: Any = data
    parts = path.split(".")
    for part in parts[:-1]:
        if not isinstance(current, dict):
            return
        current = current.setdefault(part, {})
    if isinstance(current, dict):
        current[parts[-1]] = value


DATE_VALUE_RE = re.compile(r"^\d{4}(-\d{2}(-\d{2})?)?$")
PLACEHOLDER_RE = re.compile(
    r"variable\s+text|\binsert\b|<<|>>|\[\s*insert|data\s+elements?",
    flags=re.IGNORECASE,
)
GENERIC_OTHER_VALUES = {
    "data",
    "data element",
    "data elements",
    "information",
    "personal information",
    "personally identifiable information",
    "pii",
    "protected health information",
    "phi",
}


def is_valid_date_value(value: Any) -> bool:
    if value is None:
        return True
    if not isinstance(value, str) or not DATE_VALUE_RE.match(value):
        return False
    try:
        if len(value) == 4:
            return 1 <= int(value) <= 9999
        if len(value) == 7:
            year, month = value.split("-")
            return 1 <= int(year) <= 9999 and 1 <= int(month) <= 12
        datetime.strptime(value, "%Y-%m-%d")
        return True
    except ValueError:
        return False


def normalize_state_name(value: Any) -> Any:
    if value is None or not isinstance(value, str):
        return value

    cleaned = value.strip()
    if not cleaned:
        return None

    abbreviation = cleaned.upper().replace(".", "")
    if abbreviation in STATE_NAME_BY_ABBREVIATION:
        return STATE_NAME_BY_ABBREVIATION[abbreviation]

    for state_name in STATE_NAMES:
        if cleaned.lower() == state_name.lower():
            return state_name

    return cleaned


def ordered_unique(values: Iterable[str]) -> List[str]:
    seen = set()
    unique_values: List[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            unique_values.append(value)
    return unique_values


def clean_other_values(values: Any) -> Tuple[List[str], bool]:
    if not isinstance(values, list):
        return [], values not in (None, [])

    cleaned_values: List[str] = []
    changed = False
    for value in values:
        if not isinstance(value, str):
            changed = True
            continue

        cleaned = re.sub(r"\s+", " ", value).strip()
        lower_cleaned = cleaned.lower()
        if not cleaned:
            changed = True
            continue
        if lower_cleaned in GENERIC_OTHER_VALUES or PLACEHOLDER_RE.search(cleaned):
            changed = True
            continue
        if len(cleaned) > 120 or cleaned.endswith((".", ";", ":")):
            changed = True
            continue

        cleaned_values.append(cleaned)

    unique_values = ordered_unique(cleaned_values)
    if unique_values != values:
        changed = True
    return unique_values, changed


def normalize_standardized_types(result: Dict[str, Any]) -> Tuple[List[str], bool]:
    standardized = _nested_get(result, "information_compromised.standardized_types")
    if not isinstance(standardized, list):
        standardized = []
        changed = True
    else:
        changed = False

    cleaned = [
        value
        for value in standardized
        if isinstance(value, str) and value in STANDARDIZED_DATA_TYPES
    ]
    if cleaned != standardized:
        changed = True

    derived: List[str] = []
    for data_type_field in DATA_TYPE_FIELDS:
        if _nested_get(result, f"data_types_exposed.{data_type_field}") is True:
            derived.append(DATA_TYPE_TO_STANDARDIZED[data_type_field])

    other_values = _nested_get(result, "data_types_exposed.other")
    if isinstance(other_values, list) and other_values:
        derived.append("other")

    derived = ordered_unique(derived)
    if not derived and "unknown" in cleaned:
        derived = ["unknown"]

    ordered = [value for value in STANDARDIZED_DATA_TYPES if value in derived]
    if ordered != standardized:
        changed = True

    return ordered, changed


def combine_financial_flag(financial_account: Any, payment_card: Any) -> Optional[bool]:
    if financial_account is True or payment_card is True:
        return True
    if financial_account is False and payment_card is False:
        return False
    return None


def derive_sensitive_records_exposed(result: Dict[str, Any]) -> Optional[bool]:
    """
    Derived from California Civil Code Section 1798.140(ae)'s sensitive
    personal information categories, with Section 1798.82 breach-notification
    categories mapped onto this schema's available data-type fields.
    """
    sensitive_values = [
        _nested_get(result, f"data_types_exposed.{field}")
        for field in SENSITIVE_DATA_TYPE_FIELDS
    ]
    if any(value is True for value in sensitive_values):
        return True

    other_values = _nested_get(result, "data_types_exposed.other")
    if isinstance(other_values, list):
        for value in other_values:
            if not isinstance(value, str):
                continue
            if any(re.search(pattern, value, flags=re.IGNORECASE) for pattern in SENSITIVE_OTHER_PATTERNS):
                return True

    if all(value is False for value in sensitive_values):
        return False

    non_sensitive_fields = [
        field for field in DATA_TYPE_FIELDS if field not in SENSITIVE_DATA_TYPE_FIELDS
    ]
    if any(_nested_get(result, f"data_types_exposed.{field}") is True for field in non_sensitive_fields):
        return False

    if isinstance(other_values, list) and other_values:
        return False

    all_standard_values = [
        _nested_get(result, f"data_types_exposed.{field}") for field in DATA_TYPE_FIELDS
    ]
    if all(value is False for value in all_standard_values) and isinstance(other_values, list):
        return False

    return None


def derive_large_breach(total: Any, state_residents: Any) -> Optional[bool]:
    counts = [value for value in (total, state_residents) if isinstance(value, int)]
    if not counts:
        return None
    return any(value >= 500 for value in counts)


def derive_remediation_flags(actions: Any) -> Dict[str, Optional[bool]]:
    if not isinstance(actions, list):
        return {flag: None for flag in REMEDIATION_FLAG_FIELDS}

    present_actions = {
        value
        for value in actions
        if isinstance(value, str) and value in REMEDIATION_ACTION_TO_FLAG
    }
    flags: Dict[str, Optional[bool]] = {flag: False for flag in REMEDIATION_FLAG_FIELDS}
    for action in present_actions:
        flags[REMEDIATION_ACTION_TO_FLAG[action]] = True
    return flags


def normalize_extraction_result(result: Dict[str, Any]) -> List[str]:
    """
    Apply deterministic cleanup after model extraction.

    The model still extracts the primary facts, but derived flags and mechanical
    normalization should not vary across model families.
    """
    notes: List[str] = []

    state_residents = _nested_get(result, "affected_individuals.state_residents")
    current_state = _nested_get(result, "affected_individuals.state")
    normalized_state = None if state_residents is None else normalize_state_name(current_state)
    if normalized_state != current_state:
        _nested_set(result, "affected_individuals.state", normalized_state)
        notes.append("normalized_affected_individuals_state")

    other_values, other_changed = clean_other_values(_nested_get(result, "data_types_exposed.other"))
    if other_changed:
        _nested_set(result, "data_types_exposed.other", other_values)
        notes.append("cleaned_data_types_exposed_other")

    standardized_types, standardized_changed = normalize_standardized_types(result)
    if standardized_changed:
        _nested_set(result, "information_compromised.standardized_types", standardized_types)
        notes.append("normalized_standardized_types")

    incident_type = _nested_get(result, "incident.incident_type")
    attack_vector = _nested_get(result, "incident.attack_vector")
    ransomware_mentioned = _nested_get(result, "incident.ransomware_mentioned")
    if (incident_type == "ransomware" or attack_vector == "ransomware_or_extortion") and ransomware_mentioned is not True:
        _nested_set(result, "incident.ransomware_mentioned", True)
        notes.append("derived_ransomware_mentioned")

    remediation_derivations = {
        f"remediation_flags.{flag}": value
        for flag, value in derive_remediation_flags(
            _nested_get(result, "remediation_actions.standardized_actions")
        ).items()
    }

    remediation_changed = False
    for path, derived_value in remediation_derivations.items():
        if _nested_get(result, path) != derived_value:
            _nested_set(result, path, derived_value)
            remediation_changed = True
    if remediation_changed:
        notes.append("derived_remediation_flags")

    derivations = {
        "severity_flags.sensitive_records_exposed": derive_sensitive_records_exposed(result),
        "severity_flags.financial_info_exposed": combine_financial_flag(
            _nested_get(result, "data_types_exposed.financial_account"),
            _nested_get(result, "data_types_exposed.payment_card"),
        ),
        "severity_flags.large_breach": derive_large_breach(
            _nested_get(result, "affected_individuals.total"),
            _nested_get(result, "affected_individuals.state_residents"),
        ),
        "severity_flags.state_residents_count_available": state_residents is not None,
        "severity_flags.total_count_available": _nested_get(result, "affected_individuals.total") is not None,
    }

    severity_changed = False
    for path, derived_value in derivations.items():
        if _nested_get(result, path) != derived_value:
            _nested_set(result, path, derived_value)
            severity_changed = True
    if severity_changed:
        notes.append("derived_severity_flags")

    return notes


def validate_result_shape(result: Dict[str, Any]) -> List[str]:
    """
    Lightweight local validation. The API schema enforces most of this, but this
    catches problems before the JSON enters your research dataset.
    """
    issues: List[str] = []
    required_top = set(BREACH_NOTICE_JSON_SCHEMA["required"])

    missing_top = required_top - set(result.keys())
    extra_top = set(result.keys()) - required_top
    if missing_top:
        issues.append(f"missing_top_fields={sorted(missing_top)}")
    if extra_top:
        issues.append(f"extra_top_fields={sorted(extra_top)}")

    for top_field, spec in BREACH_NOTICE_JSON_SCHEMA["properties"].items():
        if top_field not in result:
            continue
        if not isinstance(result[top_field], dict):
            issues.append(f"{top_field}_not_object")
            continue
        expected = set(spec.get("required", []))
        actual = set(result[top_field].keys())
        missing = expected - actual
        extra = actual - expected
        if missing:
            issues.append(f"{top_field}_missing={sorted(missing)}")
        if extra:
            issues.append(f"{top_field}_extra={sorted(extra)}")

    for path in (
        "affected_individuals.total",
        "affected_individuals.state_residents",
    ):
        value = _nested_get(result, path)
        if value is not None and not isinstance(value, int):
            issues.append(f"{path}_not_integer_or_null")

    for path in (
        "dates.breach_start_date",
        "dates.breach_end_date",
        "dates.discovery_date",
        "dates.notice_date",
        "dates.reported_date",
    ):
        value = _nested_get(result, path)
        if not is_valid_date_value(value):
            issues.append(f"{path}_bad_date_format")

    state = _nested_get(result, "affected_individuals.state")
    state_residents = _nested_get(result, "affected_individuals.state_residents")
    if state_residents is None and state is not None:
        issues.append("affected_individuals.state_without_state_residents")
    if state_residents is not None and state not in STATE_NAMES:
        issues.append("affected_individuals.state_not_full_state_name")

    for path in (
        "information_compromised.standardized_types",
        "remediation_actions.standardized_actions",
        "data_types_exposed.other",
        "quality_control.review_reasons",
        "quality_control.missing_important_fields",
    ):
        value = _nested_get(result, path)
        if not isinstance(value, list):
            issues.append(f"{path}_not_list")

    for path in (f"remediation_flags.{flag}" for flag in REMEDIATION_FLAG_FIELDS):
        value = _nested_get(result, path)
        if value is not None and not isinstance(value, bool):
            issues.append(f"{path}_not_boolean_or_null")

    incident_type = _nested_get(result, "incident.incident_type")
    if incident_type is not None and incident_type not in INCIDENT_TYPES:
        issues.append("bad_incident_type")

    attack_vector = _nested_get(result, "incident.attack_vector")
    if attack_vector is not None and attack_vector not in ATTACK_VECTORS:
        issues.append("bad_attack_vector")

    standardized = _nested_get(result, "information_compromised.standardized_types")
    if isinstance(standardized, list):
        bad = [x for x in standardized if x not in STANDARDIZED_DATA_TYPES]
        if bad:
            issues.append(f"bad_standardized_types={bad}")
        if "unknown" in standardized and len(standardized) > 1:
            issues.append("standardized_types_unknown_mixed_with_specific_types")

    remediation_actions = _nested_get(result, "remediation_actions.standardized_actions")
    if isinstance(remediation_actions, list):
        bad_actions = [
            value
            for value in remediation_actions
            if value not in STANDARDIZED_REMEDIATION_ACTIONS
        ]
        if bad_actions:
            issues.append(f"bad_standardized_remediation_actions={bad_actions}")
        if "unknown" in remediation_actions and len(remediation_actions) > 1:
            issues.append("standardized_remediation_actions_unknown_mixed_with_specific_actions")

    other_values = _nested_get(result, "data_types_exposed.other")
    if isinstance(other_values, list):
        bad_other = [
            value
            for value in other_values
            if not isinstance(value, str)
            or value.lower().strip() in GENERIC_OTHER_VALUES
            or PLACEHOLDER_RE.search(value)
        ]
        if bad_other:
            issues.append(f"bad_other_values={bad_other}")

    confidence = _nested_get(result, "quality_control.extraction_confidence")
    if confidence is not None and confidence not in EXTRACTION_CONFIDENCE_LEVELS:
        issues.append("bad_extraction_confidence")

    review_priority = _nested_get(result, "quality_control.review_priority")
    if review_priority is not None and review_priority not in REVIEW_PRIORITIES:
        issues.append("bad_review_priority")

    review_reasons = _nested_get(result, "quality_control.review_reasons")
    if isinstance(review_reasons, list):
        bad_reasons = [value for value in review_reasons if value not in REVIEW_REASON_CODES]
        if bad_reasons:
            issues.append(f"bad_review_reason_codes={bad_reasons}")

    missing_fields = _nested_get(result, "quality_control.missing_important_fields")
    if isinstance(missing_fields, list):
        bad_missing = [value for value in missing_fields if value not in IMPORTANT_FIELD_PATHS]
        if bad_missing:
            issues.append(f"bad_missing_important_fields={bad_missing}")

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
    reasoning_effort: Optional[str],
    text_verbosity: Optional[str],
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
                reasoning_effort=reasoning_effort,
                text_verbosity=text_verbosity,
            )

            normalization_notes = normalize_extraction_result(result)
            issues = validate_result_shape(result)
            output_payload = {
                "notice_id": notice_id,
                "input_markdown": str(md_path),
                "source_pdf": metadata.get("source_pdf") or None,
                "source_url": metadata.get("source_url") or None,
                "pdf_url": metadata.get("pdf_url") or metadata.get("source_pdf_url") or None,
                "model": model,
                "created_utc": datetime.now(timezone.utc).isoformat(),
                "was_truncated": was_truncated,
                "validation_issues": issues,
                "normalization_notes": normalization_notes,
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


def configure_extraction(config: ExtractionRunConfig) -> Tuple[Path, Path]:
    global BREACH_NOTICE_JSON_SCHEMA
    global DEFAULT_PROMPT_STATE
    global FIELD_GUIDANCE
    global PROMPT_METADATA_FIELDS
    global PROMPT_PATH
    global RESPONSE_SCHEMA_NAME
    global SCHEMA_PATH
    global SYSTEM_PROMPT

    project_root = find_project_root(Path(__file__).resolve())
    schema_path = project_root / "schema" / config.schema_filename
    prompt_path = (
        project_root
        / "scripts"
        / "breach_extraction"
        / "extraction_prompts"
        / config.prompt_filename
    )

    BREACH_NOTICE_JSON_SCHEMA = load_breach_notice_json_schema(schema_path)
    prompt_template = load_prompt_template(prompt_path)

    SCHEMA_PATH = schema_path
    PROMPT_PATH = prompt_path
    SYSTEM_PROMPT = prompt_template.system_prompt
    FIELD_GUIDANCE = prompt_template.field_guidance
    RESPONSE_SCHEMA_NAME = config.response_schema_name
    PROMPT_METADATA_FIELDS = config.prompt_metadata_fields
    DEFAULT_PROMPT_STATE = config.default_state

    return schema_path, prompt_path


def run_extraction(config: ExtractionRunConfig) -> None:
    parser = argparse.ArgumentParser(description=config.description, prog=config.script_name)
    parser.add_argument("--input-dir", required=True, type=Path, help="Folder containing .md files.")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=config.default_output_dir,
        help=f"Folder for JSON outputs. Default: {config.default_output_dir}",
    )
    parser.add_argument("--api-key-file", type=Path, default=None, help="Optional file containing the OpenAI API key.")
    parser.add_argument("--model", default=DEFAULT_MODEL, help=f"OpenAI model to use. Default: {DEFAULT_MODEL}")
    parser.add_argument(
        "--reasoning-effort",
        choices=REASONING_EFFORTS,
        default=DEFAULT_REASONING_EFFORT,
        help=(
            "Reasoning effort for GPT-5/o-series models. "
            f"Default: {DEFAULT_REASONING_EFFORT}. Ignored for models that do not support reasoning controls."
        ),
    )
    parser.add_argument(
        "--text-verbosity",
        choices=TEXT_VERBOSITIES,
        default=DEFAULT_TEXT_VERBOSITY,
        help=f"Text verbosity for GPT-5-family models. Default: {DEFAULT_TEXT_VERBOSITY}",
    )
    parser.add_argument("--limit", type=int, default=None, help="Only process the first N Markdown files.")
    parser.add_argument("--recursive", action="store_true", help="Find Markdown files recursively.")
    parser.add_argument("--overwrite", action="store_true", help="Overwrite existing JSON outputs.")
    parser.add_argument("--max-chars", type=int, default=70000, help="Max input characters per document. Use 0 for no truncation.")
    parser.add_argument(
        "--max-output-tokens",
        type=int,
        default=DEFAULT_MAX_OUTPUT_TOKENS,
        help=(
            "Max output tokens per API response, including reasoning tokens for reasoning models. "
            f"Default: {DEFAULT_MAX_OUTPUT_TOKENS}"
        ),
    )
    parser.add_argument("--retries", type=int, default=3, help="Retry failed API calls this many times.")
    parser.add_argument("--sleep", type=float, default=2.0, help="Base sleep seconds between retries.")
    parser.add_argument("--dry-run", action="store_true", help="Do not call API; print the first prompt preview.")
    args = parser.parse_args()

    schema_path, prompt_path = configure_extraction(config)

    if not args.input_dir.exists():
        raise FileNotFoundError(f"Input directory does not exist: {args.input_dir}")

    args.output_dir.mkdir(parents=True, exist_ok=True)
    logs_dir = args.output_dir / "logs"
    setup_logging(logs_dir / config.log_filename)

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
        print(f"Schema path: {schema_path}")
        print(f"Prompt path: {prompt_path}")
        print(f"Output directory: {args.output_dir}")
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
    logging.info("Reasoning effort: %s", args.reasoning_effort)
    logging.info("Text verbosity: %s", args.text_verbosity)
    logging.info("Max output tokens: %s", args.max_output_tokens)
    logging.info("Schema path: %s", schema_path)
    logging.info("Prompt path: %s", prompt_path)
    logging.info("Output directory: %s", args.output_dir)

    for i, md_path in enumerate(md_files, start=1):
        logging.info("[%s/%s] Processing %s", i, len(md_files), md_path.name)

        row = process_one_file(
            client=client,
            md_path=md_path,
            output_dir=args.output_dir,
            model=args.model,
            max_chars=args.max_chars,
            max_output_tokens=args.max_output_tokens,
            reasoning_effort=args.reasoning_effort,
            text_verbosity=args.text_verbosity,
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


DEFAULT_CA_CONFIG = ExtractionRunConfig(
    script_name="processed2_extraction_core.py",
    description="Extract California processed2 breach notice JSON from Markdown files using the OpenAI API.",
    schema_filename="test_schema_ca.json",
    prompt_filename="breach_extraction_prompt_processed2.md",
    default_output_dir=Path("data") / "processed2" / "california" / "model_json",
    log_filename="extract_breach_info_ca.log",
    response_schema_name="breach_notice_ca_processed2",
    default_state="California",
)


def main() -> None:
    run_extraction(DEFAULT_CA_CONFIG)


if __name__ == "__main__":
    main()
