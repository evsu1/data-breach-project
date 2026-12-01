"""Schema validation and reproducible agency-table fallback."""

from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime
import re

from .storage import SCHEMA, read_json


def notice_schema():
    # The Vermont schema defines the shared processed2 output shape.
    schema = read_json(SCHEMA)
    schema["description"] = "Canonical structured fields for a public data breach notice."
    props = schema["properties"]
    props["entities"]["properties"]["organization_name"]["description"] = (
        "Main organization named in the notice, usually the breached entity."
    )
    props["entities"]["properties"]["notifying_entity"]["description"] = (
        "Entity sending or filing the notice to affected people or to the filing agency."
    )
    props["entities"]["properties"]["vendor_name"]["description"] = (
        "Involved third-party vendor if stated. Exclude counsel, administrators, and mailing vendors "
        "unless the notice identifies them as the breached vendor."
    )
    props["dates"]["description"] = "Dates supported by the notice."
    props["dates"]["properties"]["notice_date"]["description"] = (
        "Date of the consumer notification letter."
    )
    props["dates"]["properties"]["reported_date"]["description"] = (
        "Date explicitly reported to or received by the filing agency."
    )
    props["affected_individuals"]["description"] = "Counts explicitly given by the notice."
    props["affected_individuals"]["properties"]["state"]["description"] = (
        "Full filing state name if the notice explicitly gives its resident count. Null otherwise."
    )
    props["affected_individuals"]["properties"]["state_residents"]["description"] = (
        "Affected residents of the filing state if explicitly stated. Null otherwise."
    )
    props["incident"]["properties"]["incident_type"]["description"] = "Most specific supported incident type."
    props["incident"]["properties"]["attack_vector"]["description"] = "Most specific supported attack vector."
    props["information_compromised"]["properties"]["raw_text"]["description"] = (
        "Shortest contiguous excerpt listing exposed information. Exclude generic advice and boilerplate."
    )
    severity = props["severity_flags"]["properties"]["sensitive_records_exposed"]
    severity["description"] = severity["description"].replace(
        "Vermont breach-notification personal information categories and closely related breach-notification categories",
        "the following sensitive data categories",
    )
    return schema


def date_value(raw):
    if not isinstance(raw, str):
        return None
    value = raw.strip()
    try:
        if re.fullmatch(r"[0-9]{4}", value):
            date(int(value), 1, 1)
            return value
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}", value):
            date.fromisoformat(value + "-01")
            return value
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            return date.fromisoformat(value).isoformat()
        if re.fullmatch(r"[0-9]{1,2}([/-])[0-9]{1,2}\1[0-9]{4}", value):
            return datetime.strptime(value.replace("-", "/"), "%m/%d/%Y").date().isoformat()
    except ValueError:
        pass
    return None


def count_value(raw):
    value = (raw or "").strip()
    if re.fullmatch(r"[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+", value):
        return int(value.replace(",", ""))
    return None


def organization_value(raw):
    value = (raw or "").strip()
    return value if value.casefold() not in {"", "-", "n/a", "unknown", "not available", "none"} else None


def validation_issues(document, schema, state_name):
    from jsonschema import Draft202012Validator

    issues = [
        f"{'.'.join(map(str, issue.absolute_path)) or '$'}: {issue.message}"
        for issue in Draft202012Validator(schema).iter_errors(document)
    ]
    if issues:
        return issues
    for field, value in document["dates"].items():
        if value is not None and date_value(value) != value:
            issues.append(f"dates.{field}: invalid ISO date")
    counts = document["affected_individuals"]
    for key in ("state_residents", "total"):
        if counts[key] is not None and counts[key] < 0:
            issues.append(f"affected_individuals.{key}: negative count")
    expected_state = state_name if counts["state_residents"] is not None else None
    if counts["state"] != expected_state:
        issues.append("affected_individuals.state: does not match the filing state's resident count")
    return issues


def apply_table_fallback(document, record, state_name):
    extracted = deepcopy(document)
    evidence, conflicts = {}, {}
    url = record.get("listing_url")
    if not url or record.get("provenance") == "legacy_manifest":
        return extracted, evidence, conflicts
    fields = {
        "entities.organization_name": ("organization_name", organization_value),
        "dates.reported_date": ("reported_date", date_value),
        "dates.breach_start_date": ("breach_start_date", date_value),
        "dates.breach_end_date": ("breach_end_date", date_value),
        "affected_individuals.state_residents": ("state_residents", count_value),
    }
    for field, (column, normalize) in fields.items():
        group, name = field.split(".")
        raw = record.get(column)
        value = normalize(raw)
        if value is None:
            continue
        current = document[group][name]
        source = {"column": column, "raw_value": raw, "value": value, "source_url": url}
        if current is None:
            extracted[group][name] = value
            evidence[field] = source
            if column == "state_residents":
                extracted[group]["state"] = state_name
                evidence["affected_individuals.state"] = {**source, "value": state_name}
        elif field.startswith("dates.") and (
            current.startswith(value + "-") or value.startswith(current + "-")
        ):
            continue
        elif str(current).strip().casefold() != str(value).casefold():
            conflicts[field] = {**source, "document_value": current}
    quality = extracted["quality_control"]
    quality["missing_important_fields"] = [
        field for field in quality["missing_important_fields"] if field not in evidence
    ]
    if "affected_individuals.state_residents" in evidence:
        extracted["severity_flags"]["state_residents_count_available"] = True
        quality["review_reasons"] = [
            reason for reason in quality["review_reasons"] if reason != "state_resident_count_missing"
        ]
    if conflicts:
        quality["review_priority"] = "high"
        if "metadata_document_conflict" not in quality["review_reasons"]:
            quality["review_reasons"].append("metadata_document_conflict")
    return extracted, evidence, conflicts
