# Manual Fill-In Template for processed2 Schema

Use this file as a human reference template for manually extracting one U.S. data breach notice into the same JSON shape used by `breach_extraction_prompt_processed2.md` and `schema/test_schema_ca.json`.

The API prompt should remain the input for model runs. This manual template is for hand-filled comparison records, quality review, and adjudication.

Important distinction:

- `schema/test_schema_ca.json` is the formal JSON Schema. It describes valid output with `type`, `properties`, `required`, `enum`, descriptions, and validation rules.
- The blank JSON block at the bottom of this file is not the formal schema. It is an empty example output record, also called a schema instance, that a human can fill in.
- The blank record looks simpler because it contains only the fields and placeholder values that should appear in an extracted result.

## Fill-In Rules

- Use only the supplied notice text and reliable metadata for that notice.
- Do not guess, fill placeholders, or complete sample-template language.
- Prefer the main notification letter over credit monitoring pages, identity-theft advice, mailing artifacts, outside-counsel boilerplate, call-center text, and notice-administrator boilerplate.
- Do not treat credit bureau boilerplate as evidence that financial information, SSNs, payment cards, medical data, driver's licenses, or credentials were exposed.
- Do not treat generic identity-theft advice as evidence of exposed data types.
- Use exact strings from the allowed value lists below.
- Use integers without commas for counts, for example `1250`, not `"1,250"`.
- Keep array fields as arrays. Use `[]` when no item applies; do not use `null` for array fields.

## Evidence Rules

- `true` means there is direct support in the notice or metadata for that exact field.
- `false` means the relevant notice section is present and clearly excludes that field or category.
- `null` means the relevant section is missing, unreadable, placeholder-only, or too vague to determine.
- For data-type flags, use `false` only when the notice identifies the involved information and the category is absent from that list.
- Use `null`, not `false`, when the notice only says "personal information" or uses placeholders such as "Variable Text", `[INSERT]`, `<<Data Elements>>`, or similar template text.

## Entity Fields

- `organization_name`: main organization for the record, usually the breached entity.
- `notifying_entity`: entity sending or filing the notice. If the organization sends notice for itself, this can match `breached_entity`.
- `breached_entity`: entity whose systems, files, network, account, email, vendor relationship, or data were breached or exposed.
- `third_party_vendor_involved`: `true` only when an outside vendor, service provider, contractor, platform, or other third party handled the affected data/system or caused the incident.
- `third_party_vendor_involved`: `false` when the reporting organization itself was breached and no vendor involvement is stated.
- `vendor_name`: only the involved breached or affected vendor/service provider/contractor name, if stated.

Do not use IDX, Cyberscout, Experian, Equifax, TransUnion, outside counsel, mailing vendors, call centers, credit monitoring vendors, or forensic investigators as `vendor_name` unless the notice says that entity was the breached or affected vendor.

## Date Fields

Use `YYYY-MM-DD` for full dates, `YYYY-MM` for month/year only, `YYYY` for year only, and `null` when no date is stated. Do not invent missing day or month values.

- `breach_start_date`: earliest stated date of unauthorized access, exposure, intrusion, acquisition, theft, loss, disclosure, or incident.
- `breach_end_date`: latest stated date in a breach/access range. Use `null` if only one incident date is stated.
- `discovery_date`: when the organization discovered, identified, detected, or learned of the incident.
- `notice_date`: date of the notification letter.
- `reported_date`: date reported to a state regulator only if explicitly stated in metadata or the document.

Do not use file-review completion, restoration, law-enforcement notification, vendor notification, or credit-monitoring enrollment dates as breach/discovery dates unless the notice explicitly says they are the only discovery-like date.

## Affected Individual Fields

- `total`: total number of affected people only if explicitly stated.
- `state`: full state name tied to `state_residents`.
- `state_residents`: number of affected residents of the named state only if explicitly stated.

Important state-count rules:

- `state` is not the filing jurisdiction, metadata state, recipient state, organization location, or return address.
- If `state_residents` is `null`, `state` must be `null`.
- If a state count is stated as an abbreviation such as `CA` or `RI`, write the full state name, such as `California` or `Rhode Island`.
- If multiple state counts are present, use the count for the state named in the metadata when it is explicitly stated; otherwise use the clearest California count for California SB24 notices. Do not combine multiple states.

## Incident Fields

Use one `incident.incident_type` value:

- `ransomware`
- `phishing`
- `third_party_vendor`
- `lost_or_stolen_device`
- `misdirected_email_or_mail`
- `system_misconfiguration`
- `employee_error`
- `accidental_disclosure`
- `unauthorized_access`
- `data_exposure`
- `unknown`
- `other`
- `null`

Incident type precedence:

1. `ransomware`
2. `phishing`
3. `third_party_vendor`
4. `lost_or_stolen_device`
5. `misdirected_email_or_mail`
6. `system_misconfiguration`
7. `employee_error`
8. `accidental_disclosure`
9. `unauthorized_access`
10. `data_exposure`
11. `unknown`
12. `other`

Use one `incident.attack_vector` value:

- `ransomware_or_extortion`
- `phishing_or_social_engineering`
- `compromised_credentials`
- `third_party_vendor_system`
- `lost_or_stolen_device_or_files`
- `misdirected_email_or_mail`
- `system_misconfiguration`
- `employee_error`
- `malware`
- `unauthorized_server_access`
- `network_intrusion`
- `paper_records`
- `unknown`
- `other`
- `null`

Attack vector precedence:

1. `ransomware_or_extortion`
2. `phishing_or_social_engineering`
3. `compromised_credentials`
4. `third_party_vendor_system`
5. `lost_or_stolen_device_or_files`
6. `misdirected_email_or_mail`
7. `system_misconfiguration`
8. `employee_error`
9. `malware`
10. `unauthorized_server_access`
11. `network_intrusion`
12. `paper_records`
13. `unknown`
14. `other`

Use `third_party_vendor_system` only when the affected system/data was handled by an outside vendor/service provider/contractor. Use `unknown` when the notice says an incident occurred but does not describe the type or vector. Use `other` only when the notice clearly describes something outside the allowed categories.

## Ransomware And Interruption Flags

- `ransomware_mentioned` is `true` if ransomware, ransom, extortion, encryption for payment, or a clear ransomware/extortion event is mentioned.
- `ransomware_mentioned` is `false` if the incident is described and ransomware/extortion is not mentioned.
- `ransomware_mentioned` is `null` only when the incident text is not readable enough to tell.
- `business_interruption_mentioned` is `true` only if the notice mentions operational disruption, outage, systems unavailable, operations affected, inability to access systems, or business interruption.
- `business_interruption_mentioned` is `false` if the incident is described and operational disruption is not mentioned.
- `business_interruption_mentioned` is `null` only when the incident text is not readable enough to tell.

## Data-Type Fields

Set `data_types_exposed` from the main involved-information section, usually a section like "What Information Was Involved".

- `name`: name was listed or named personal information is clearly involved.
- `address`: mailing, physical, home, or residential address was involved.
- `date_of_birth`: date of birth was involved.
- `social_security_number`: Social Security number or SSN was involved.
- `drivers_license_or_state_id`: driver's license, driver license, state ID, or state-indicated government ID was involved.
- `financial_account`: bank account, routing number, financial account number, account number, or banking information was involved.
- `payment_card`: credit card, debit card, payment card number, expiration, CVV, or payment card information was involved.
- `medical_information`: treatment, diagnosis, clinical information, medical record number, provider, patient ID, or care information was involved.
- `health_insurance_information`: policy number, subscriber number, health plan, insurance information, Medicaid ID, or Medicare ID was involved.
- `login_credentials`: username with password, password, PIN, security question/answer, access credential, token, or account login data was involved.
- `passport_number`: passport number was involved.
- `tax_information`: tax information, taxpayer ID, W-2, 1099, or tax return information was involved.
- `biometric_information`: biometric information was involved.
- `other`: concrete, explicitly stated data types that do not fit standard fields, such as phone number, email address, employee ID, student ID, or username without password.

Do not put "personal information", "data elements", "information", "Variable Text", placeholders, full sentences, or boilerplate phrases in `other`.

## Information Compromised Fields

- `raw_text`: shortest contiguous excerpt from the main involved-information section that lists the exposed or potentially exposed information.
- Do not quote credit monitoring boilerplate, generic fraud prevention text, notice-administrator text, or mailing boilerplate.
- For placeholder-only sample language, return the placeholder excerpt only if it is the only evidence and add `sample_notice_placeholders` to `review_reasons`.
- Use `null` if the notice does not state what information was involved.

For `standardized_types`, use only:

- `name`
- `address`
- `date_of_birth`
- `social_security_number`
- `drivers_license_or_state_id`
- `financial_account`
- `payment_card`
- `medical_information`
- `health_insurance_information`
- `login_credentials`
- `passport_number`
- `tax_information`
- `biometric_information`
- `other`
- `unknown`

Rules for `standardized_types`:

- Include every category whose `data_types_exposed` flag is `true`.
- Include `other` only when `data_types_exposed.other` contains at least one concrete item.
- Use `unknown` only when the notice says personal information was involved but does not identify the type.
- Do not combine `unknown` with specific types.
- Use `[]` only if the notice clearly says no personal information was exposed.

## Remediation Action Fields

Use `remediation_actions` to preserve the notice's own wording about organization response actions and to standardize those actions for financial-loss modeling.

- `raw_text`: shortest contiguous excerpt from the organization's response/remediation section describing actions taken.
- Prefer sections such as "What We Are Doing", "What We Did", "Our Response", "What Happened", or equivalent response language.
- Include organization actions such as investigation, containment, system restoration, password rotation, security enhancements, law-enforcement notification, regulator notification, credit monitoring offers, or call-center support.
- Do not quote generic consumer advice such as fraud alerts, security freezes, free credit reports, or "remain vigilant" unless it describes a service or action the organization provided or paid for.
- Use `null` if the notice does not describe any organization response or remediation action.

For `standardized_actions`, use only:

- `contained_incident`
- `secured_network_or_systems`
- `launched_investigation`
- `hired_cybersecurity_professionals`
- `reviewed_files_or_data`
- `restored_systems`
- `reset_or_rotated_credentials`
- `enhanced_security_controls`
- `ceased_use_of_affected_tool_or_vendor`
- `notified_law_enforcement`
- `notified_regulators`
- `offered_credit_monitoring`
- `provided_call_center`
- `other`
- `unknown`

Rules for `standardized_actions`:

- Include every supported action described in `remediation_actions.raw_text`.
- Use `offered_credit_monitoring` when the organization offers paid or complimentary credit monitoring, identity monitoring, identity protection, or similar services.
- Use `provided_call_center` when the organization provides a dedicated hotline, call center, response line, or assistance line for the incident.
- Use `unknown` only when the notice says response/remediation action was taken but does not identify the action.
- Do not combine `unknown` with specific actions.
- Use `[]` only if the notice clearly describes no organization remediation action.

## Remediation Flag Fields

Fill `remediation_flags` after filling `remediation_actions.standardized_actions`.

- Set a flag to `true` when the corresponding standardized action is present.
- Set a flag to `false` when `remediation_actions.standardized_actions` is a clear list and the corresponding action is absent.
- Use `null` only when `remediation_actions.standardized_actions` cannot be determined.
- `contained_incident` matches `contained_incident`.
- `secured_network_or_systems` matches `secured_network_or_systems`.
- `launched_investigation` matches `launched_investigation`.
- `hired_cybersecurity_professionals` matches `hired_cybersecurity_professionals`.
- `reviewed_files_or_data` matches `reviewed_files_or_data`.
- `restored_systems` matches `restored_systems`.
- `reset_or_rotated_credentials` matches `reset_or_rotated_credentials`.
- `enhanced_security_controls` matches `enhanced_security_controls`.
- `ceased_use_of_affected_tool_or_vendor` matches `ceased_use_of_affected_tool_or_vendor`.
- `law_enforcement_notified` matches `notified_law_enforcement`.
- `regulators_notified` matches `notified_regulators`.
- `credit_monitoring_offered` matches `offered_credit_monitoring`.
- `call_center_provided` matches `provided_call_center`.
- `other_remediation_action` matches `other`.
- `unknown_remediation_action` matches `unknown`.

## Severity Flags

Fill `severity_flags` after filling `data_types_exposed` and `affected_individuals`.

- `sensitive_records_exposed` is derived using California Civil Code Section 1798.140(ae)'s sensitive personal information categories and related breach-notification categories in Section 1798.82. Set true when exposed data includes Social Security number, driver's license/state ID, passport number, financial account or payment card access data, medical or health insurance information, login credentials, tax ID/tax records, biometric information, or another explicitly sensitive category such as genetic data, precise geolocation, citizenship/immigration status, racial or ethnic origin, religious or philosophical beliefs, union membership, mail/email/text contents, sex life or sexual orientation, military ID, or other government identity number. Set false when the involved-information section is clear and none of those categories were exposed. Set null when missing, unreadable, placeholder-only, or too vague to classify.
- `financial_info_exposed` is `true` if `financial_account` or `payment_card` is `true`; `false` if both are `false`; otherwise `null`.
- `large_breach` is `true` if `total` or `state_residents` is 500 or higher; `false` if at least one affected count is stated and every stated count is below 500; otherwise `null`.
- `state_residents_count_available` is `true` if `state_residents` is not `null`; otherwise `false`.
- `total_count_available` is `true` if `total` is not `null`; otherwise `false`.
- `has_notice_document` is `true` when the supplied text is a readable notice, `false` when no notice text is available or parsing failed, and `null` if unclear.

## Quality Control Fields

Use one `quality_control.extraction_confidence` value:

- `high`: readable notice and key fields are stated clearly.
- `medium`: mostly readable, but important fields are missing, ambiguous, placeholder-only, or require careful interpretation.
- `low`: hard to read, incomplete, conflicting, or dependent on weak evidence.
- `null`: not readable enough to judge.

Use one `quality_control.review_priority` value:

- `high`: low confidence, unreadable/incomplete notice, unclear entities or exposed information, or conflicting important dates/counts.
- `medium`: medium confidence or important missing fields, but the core record is usable.
- `low`: high confidence with no special review concern.
- `null`: not readable enough to assign priority.

Allowed `review_reasons` codes:

- `unreadable_or_incomplete_notice`
- `low_ocr_quality`
- `sample_notice_placeholders`
- `unclear_breached_entity`
- `unclear_notifying_entity`
- `unclear_vendor_involvement`
- `information_types_unclear`
- `affected_count_missing`
- `state_resident_count_missing`
- `missing_notice_date`
- `missing_breach_or_discovery_date`
- `conflicting_incident_dates`
- `ambiguous_incident_type`
- `ambiguous_attack_vector`
- `conflicting_information_types`
- `metadata_document_conflict`

Allowed `missing_important_fields` paths:

- `entities.organization_name`
- `entities.notifying_entity`
- `entities.breached_entity`
- `entities.vendor_name`
- `dates.breach_start_date`
- `dates.breach_end_date`
- `dates.discovery_date`
- `dates.notice_date`
- `dates.reported_date`
- `affected_individuals.total`
- `affected_individuals.state`
- `affected_individuals.state_residents`
- `incident.incident_type`
- `incident.attack_vector`
- `information_compromised.raw_text`
- `remediation_actions.raw_text`

## Blank JSON Record Template

Copy the JSON object below into your manual record and replace `null`, `[]`, and any blank arrays with supported values. This is the extracted-record shape, not the formal JSON Schema in `schema/test_schema_ca.json`.

```json
{
  "entities": {
    "organization_name": null,
    "notifying_entity": null,
    "breached_entity": null,
    "third_party_vendor_involved": null,
    "vendor_name": null
  },
  "dates": {
    "breach_start_date": null,
    "breach_end_date": null,
    "discovery_date": null,
    "notice_date": null,
    "reported_date": null
  },
  "affected_individuals": {
    "total": null,
    "state": null,
    "state_residents": null
  },
  "incident": {
    "incident_type": null,
    "attack_vector": null,
    "ransomware_mentioned": null,
    "business_interruption_mentioned": null
  },
  "data_types_exposed": {
    "name": null,
    "address": null,
    "date_of_birth": null,
    "social_security_number": null,
    "drivers_license_or_state_id": null,
    "financial_account": null,
    "payment_card": null,
    "medical_information": null,
    "health_insurance_information": null,
    "login_credentials": null,
    "passport_number": null,
    "tax_information": null,
    "biometric_information": null,
    "other": []
  },
  "information_compromised": {
    "raw_text": null,
    "standardized_types": []
  },
  "remediation_actions": {
    "raw_text": null,
    "standardized_actions": []
  },
  "remediation_flags": {
    "contained_incident": null,
    "secured_network_or_systems": null,
    "launched_investigation": null,
    "hired_cybersecurity_professionals": null,
    "reviewed_files_or_data": null,
    "restored_systems": null,
    "reset_or_rotated_credentials": null,
    "enhanced_security_controls": null,
    "ceased_use_of_affected_tool_or_vendor": null,
    "law_enforcement_notified": null,
    "regulators_notified": null,
    "credit_monitoring_offered": null,
    "call_center_provided": null,
    "other_remediation_action": null,
    "unknown_remediation_action": null
  },
  "severity_flags": {
    "sensitive_records_exposed": null,
    "financial_info_exposed": null,
    "large_breach": null,
    "state_residents_count_available": null,
    "total_count_available": null,
    "has_notice_document": null
  },
  "quality_control": {
    "extraction_confidence": null,
    "review_priority": null,
    "review_reasons": [],
    "missing_important_fields": []
  }
}
```
