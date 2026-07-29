"""Generate a wide manual-review template for processed2 breach extraction.

The output mirrors outputs/archive_model_comparison/values_wide_all_keys.csv,
but keeps one blank manual-entry row per notice/file instead of one row per
model. Column headers are made readable for manual review.
"""

from __future__ import annotations

import csv
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from xml.sax.saxutils import escape


ROOT = Path(__file__).resolve().parents[1]
SOURCE_CSV = ROOT / "outputs" / "archive_model_comparison" / "values_wide_all_keys.csv"
OUTPUT_DIR = ROOT / "outputs" / "processed2_manual_review_template"
OUTPUT_CSV = OUTPUT_DIR / "processed2_manual_review_wide_template.csv"
OUTPUT_XLSX = OUTPUT_DIR / "processed2_manual_review_wide_template.xlsx"

MAIN_SHEET_NAME = "Manual Wide"
INSTRUCTIONS_SHEET_NAME = "Instructions"
HEADER_MAP_SHEET_NAME = "Header Map"

FIELD_PREFIX = "value:extracted."
FILE_ID_PREFIX_RE = re.compile(r"^sb24_\d+_")
SOURCE_PDF_PREFIX_RE = re.compile(r"^sb24-\d+[_-]+", re.IGNORECASE)

ACRONYMS = {
    "aad": "AAD",
    "accc": "ACCC",
    "bcbsma": "BCBSMA",
    "ca": "CA",
    "cm": "CM",
    "dba": "DBA",
    "eln": "ELN",
    "id": "ID",
    "idx": "IDX",
    "inc": "Inc",
    "llc": "LLC",
    "lp": "LP",
    "ltd": "Ltd",
    "prf": "PRF",
    "ronsc": "RONSC",
    "sb": "SB",
    "ssn": "SSN",
}


def title_token(token: str) -> str:
    lower = token.lower()
    if lower in ACRONYMS:
        return ACRONYMS[lower]
    if lower.startswith("r") and lower[1:].isdigit():
        return lower.upper()
    if lower.startswith("rev") and lower[3:].isdigit():
        return lower.capitalize()
    return lower.capitalize()


def readable_pdf_name(file_id: str, source_pdf: str) -> str:
    """Create a readable name from the source PDF/file ID after the SB24 ID."""
    raw = source_pdf or file_id
    raw = Path(raw).name
    raw = re.sub(r"\.pdf$", "", raw, flags=re.IGNORECASE)
    raw = SOURCE_PDF_PREFIX_RE.sub("", raw)
    if raw == source_pdf or raw.startswith("sb24_"):
        raw = FILE_ID_PREFIX_RE.sub("", file_id)
    raw = raw.replace("-", "_")
    raw = re.sub(r"_+", "_", raw).strip("_")
    tokens = [token for token in raw.split("_") if token]
    return " ".join(title_token(token) for token in tokens)


def readable_header(raw_header: str) -> str:
    """Convert value:extracted.section.field to field (section)."""
    if not raw_header.startswith(FIELD_PREFIX):
        return raw_header
    path = raw_header[len(FIELD_PREFIX) :]
    parts = path.split(".")
    if len(parts) == 2:
        section, field = parts
        return f"{field} ({section})"
    return path


def read_source_rows() -> tuple[list[str], list[dict[str, str]]]:
    with SOURCE_CSV.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        headers = reader.fieldnames or []
        rows = list(reader)
    if not headers:
        raise RuntimeError(f"No headers found in {SOURCE_CSV}")
    if not rows:
        raise RuntimeError(f"No rows found in {SOURCE_CSV}")
    return headers, rows


def build_template() -> tuple[list[str], list[dict[str, str]], list[list[str]]]:
    source_headers, source_rows = read_source_rows()
    extracted_headers = [header for header in source_headers if header.startswith(FIELD_PREFIX)]
    readable_headers = [readable_header(header) for header in extracted_headers]

    output_headers = [
        "pdf_name",
        "file_id",
        "notice_id",
        "source_pdf",
        "manual_analysis",
        *readable_headers,
    ]

    seen: set[str] = set()
    output_rows: list[dict[str, str]] = []
    for source_row in source_rows:
        file_id = source_row.get("file_id", "")
        if not file_id or file_id in seen:
            continue
        seen.add(file_id)

        source_pdf = source_row.get("source_pdf", "")
        output_row = {header: "" for header in output_headers}
        output_row["pdf_name"] = readable_pdf_name(file_id, source_pdf)
        output_row["file_id"] = file_id
        output_row["notice_id"] = source_row.get("notice_id", file_id)
        output_row["source_pdf"] = source_pdf
        output_rows.append(output_row)

    header_map = [["manual_header", "json_path", "source_csv_header"]]
    for source_header, manual_header in zip(extracted_headers, readable_headers):
        header_map.append(
            [
                manual_header,
                source_header.replace("value:extracted.", "extracted."),
                source_header,
            ]
        )

    return output_headers, output_rows, header_map


def write_csv(headers: list[str], rows: list[dict[str, str]]) -> None:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    with OUTPUT_CSV.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=headers, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def col_letter(index: int) -> str:
    result = ""
    while index:
        index, remainder = divmod(index - 1, 26)
        result = chr(65 + remainder) + result
    return result


def cell_xml(row_idx: int, col_idx: int, value: object, style: int = 0) -> str:
    ref = f"{col_letter(col_idx)}{row_idx}"
    style_attr = f' s="{style}"' if style else ""
    text = escape("" if value is None else str(value))
    return f'<c r="{ref}" t="inlineStr"{style_attr}><is><t>{text}</t></is></c>'


def rows_xml(rows: list[list[str]], header_rows: int = 1) -> str:
    chunks: list[str] = []
    for row_idx, row in enumerate(rows, start=1):
        cells = []
        for col_idx, value in enumerate(row, start=1):
            style = 2 if row_idx <= header_rows else 4
            if row_idx > header_rows and col_idx <= 4:
                style = 3
            elif row_idx > header_rows and col_idx >= 6:
                style = 5
            cells.append(cell_xml(row_idx, col_idx, value, style))
        chunks.append(f'<row r="{row_idx}">' + "".join(cells) + "</row>")
    return "".join(chunks)


def sheet_xml(
    rows: list[list[str]],
    widths: list[int],
    *,
    freeze_rows: int = 1,
    freeze_cols: int = 0,
) -> str:
    max_row = len(rows)
    max_col = max(len(row) for row in rows) if rows else 1
    dimension = f"A1:{col_letter(max_col)}{max_row}"
    columns = "".join(
        f'<col min="{idx}" max="{idx}" width="{width}" customWidth="1"/>'
        for idx, width in enumerate(widths, start=1)
    )
    if len(widths) < max_col:
        columns += f'<col min="{len(widths) + 1}" max="{max_col}" width="22" customWidth="1"/>'

    if freeze_rows or freeze_cols:
        top_left = f"{col_letter(freeze_cols + 1)}{freeze_rows + 1}"
        pane_attrs = []
        if freeze_cols:
            pane_attrs.append(f'xSplit="{freeze_cols}"')
        if freeze_rows:
            pane_attrs.append(f'ySplit="{freeze_rows}"')
        pane_attrs.extend(
            [
                f'topLeftCell="{top_left}"',
                'activePane="bottomRight"',
                'state="frozen"',
            ]
        )
        sheet_views = (
            '<sheetViews><sheetView workbookViewId="0"><pane '
            + " ".join(pane_attrs)
            + "/></sheetView></sheetViews>"
        )
    else:
        sheet_views = '<sheetViews><sheetView workbookViewId="0"/></sheetViews>'

    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<dimension ref="{dimension}"/>'
        f"{sheet_views}"
        '<sheetFormatPr defaultRowHeight="18"/>'
        f"<cols>{columns}</cols>"
        f"<sheetData>{rows_xml(rows)}</sheetData>"
        f'<autoFilter ref="A1:{col_letter(max_col)}{max_row}"/>'
        "</worksheet>"
    )


def styles_xml() -> str:
    return """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <fonts count="3">
    <font><sz val="11"/><color theme="1"/><name val="Calibri"/><family val="2"/></font>
    <font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Calibri"/><family val="2"/></font>
    <font><b/><sz val="11"/><color rgb="FF1F2937"/><name val="Calibri"/><family val="2"/></font>
  </fonts>
  <fills count="6">
    <fill><patternFill patternType="none"/></fill>
    <fill><patternFill patternType="gray125"/></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FF1F4E79"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFE5EDF6"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFF3F4F6"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFFFF2CC"/><bgColor indexed="64"/></patternFill></fill>
  </fills>
  <borders count="2">
    <border><left/><right/><top/><bottom/><diagonal/></border>
    <border><left style="thin"><color rgb="FFD1D5DB"/></left><right style="thin"><color rgb="FFD1D5DB"/></right><top style="thin"><color rgb="FFD1D5DB"/></top><bottom style="thin"><color rgb="FFD1D5DB"/></bottom><diagonal/></border>
  </borders>
  <cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
  <cellXfs count="6">
    <xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>
    <xf numFmtId="0" fontId="1" fillId="2" borderId="1" xfId="0" applyFill="1" applyFont="1" applyBorder="1" applyAlignment="1"><alignment vertical="center" wrapText="1"/></xf>
    <xf numFmtId="0" fontId="1" fillId="2" borderId="1" xfId="0" applyFill="1" applyFont="1" applyBorder="1" applyAlignment="1"><alignment vertical="center" wrapText="1"/></xf>
    <xf numFmtId="0" fontId="2" fillId="3" borderId="1" xfId="0" applyFill="1" applyFont="1" applyBorder="1" applyAlignment="1"><alignment vertical="top" wrapText="1"/></xf>
    <xf numFmtId="0" fontId="0" fillId="4" borderId="1" xfId="0" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="top" wrapText="1"/></xf>
    <xf numFmtId="0" fontId="0" fillId="5" borderId="1" xfId="0" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="top" wrapText="1"/></xf>
  </cellXfs>
  <cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>
  <dxfs count="0"/>
  <tableStyles count="0" defaultTableStyle="TableStyleMedium2" defaultPivotStyle="PivotStyleMedium9"/>
</styleSheet>"""


def workbook_xml(sheet_names: list[str]) -> str:
    sheets = "".join(
        f'<sheet name="{escape(name)}" sheetId="{idx}" r:id="rId{idx}"/>'
        for idx, name in enumerate(sheet_names, start=1)
    )
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"<sheets>{sheets}</sheets>"
        "</workbook>"
    )


def workbook_rels(sheet_count: int) -> str:
    relationships = "".join(
        f'<Relationship Id="rId{idx}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        f'Target="worksheets/sheet{idx}.xml"/>'
        for idx in range(1, sheet_count + 1)
    )
    relationships += (
        f'<Relationship Id="rId{sheet_count + 1}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
        'Target="styles.xml"/>'
    )
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f"{relationships}"
        "</Relationships>"
    )


def content_types(sheet_count: int) -> str:
    sheets = "".join(
        f'<Override PartName="/xl/worksheets/sheet{idx}.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        for idx in range(1, sheet_count + 1)
    )
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/styles.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        '<Override PartName="/docProps/core.xml" '
        'ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
        '<Override PartName="/docProps/app.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>'
        f"{sheets}"
        "</Types>"
    )


def root_rels() -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="xl/workbook.xml"/>'
        '<Relationship Id="rId2" '
        'Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" '
        'Target="docProps/core.xml"/>'
        '<Relationship Id="rId3" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" '
        'Target="docProps/app.xml"/>'
        "</Relationships>"
    )


def core_xml() -> str:
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:dcterms="http://purl.org/dc/terms/" '
        'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
        "<dc:title>processed2 manual review wide template</dc:title>"
        "<dc:creator>Codex</dc:creator>"
        f'<dcterms:created xsi:type="dcterms:W3CDTF">{now}</dcterms:created>'
        f'<dcterms:modified xsi:type="dcterms:W3CDTF">{now}</dcterms:modified>'
        "</cp:coreProperties>"
    )


def app_xml(sheet_names: list[str]) -> str:
    titles = "".join(f"<vt:lpstr>{escape(name)}</vt:lpstr>" for name in sheet_names)
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties" '
        'xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">'
        "<Application>Microsoft Excel</Application>"
        f'<TitlesOfParts><vt:vector size="{len(sheet_names)}" baseType="lpstr">{titles}</vt:vector></TitlesOfParts>'
        "</Properties>"
    )


def write_xlsx(headers: list[str], rows: list[dict[str, str]], header_map: list[list[str]]) -> None:
    main_rows = [headers] + [[row.get(header, "") for header in headers] for row in rows]
    instructions = [
        ["item", "guidance"],
        ["Purpose", "One blank manual processed2 extraction row per notice/file."],
        ["Fill order", "Use pdf_name/source_pdf to identify the notice, then fill the readable field columns from the notice text."],
        ["Readable headers", "Headers are formatted as field_name (schema_section), for example date_of_birth (data_types_exposed)."],
        ["Values", "Use JSON-style values: true, false, null, integers, strings, and arrays like [\"name\", \"address\"]."],
        ["Arrays", "Use [] when no item applies. Do not use null for array fields."],
        ["Evidence", "Use only the notice text and reliable metadata. Do not infer from boilerplate, credit monitoring, or placeholders."],
        ["Reference", "See Header Map for the exact JSON path behind each readable column."],
    ]
    sheet_names = [MAIN_SHEET_NAME, INSTRUCTIONS_SHEET_NAME, HEADER_MAP_SHEET_NAME]
    sheet_xmls = [
        sheet_xml(main_rows, [38, 52, 52, 58, 32], freeze_rows=1, freeze_cols=2),
        sheet_xml(instructions, [24, 120], freeze_rows=1),
        sheet_xml(header_map, [42, 54, 62], freeze_rows=1),
    ]

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(OUTPUT_XLSX, "w", zipfile.ZIP_DEFLATED) as workbook:
        workbook.writestr("[Content_Types].xml", content_types(len(sheet_names)))
        workbook.writestr("_rels/.rels", root_rels())
        workbook.writestr("xl/workbook.xml", workbook_xml(sheet_names))
        workbook.writestr("xl/_rels/workbook.xml.rels", workbook_rels(len(sheet_names)))
        workbook.writestr("xl/styles.xml", styles_xml())
        for idx, sheet in enumerate(sheet_xmls, start=1):
            workbook.writestr(f"xl/worksheets/sheet{idx}.xml", sheet)
        workbook.writestr("docProps/core.xml", core_xml())
        workbook.writestr("docProps/app.xml", app_xml(sheet_names))


def main() -> int:
    headers, rows, header_map = build_template()
    write_csv(headers, rows)
    write_xlsx(headers, rows, header_map)
    print(f"Wrote {OUTPUT_CSV}")
    print(f"Wrote {OUTPUT_XLSX}")
    print(f"Rows: {len(rows)}")
    print(f"Columns: {len(headers)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
