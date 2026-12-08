import csv
import io
import math
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from html.parser import HTMLParser
from pathlib import Path

from django.db import transaction
from openpyxl import Workbook, load_workbook

from checklist.models import ChecklistItem, ChecklistTemplate, Site, SiteEquipment, infer_checklist_category, resolve_equipment_label


_FREQ_MAP = {
    "d": "Daily",
    "daily": "Daily",
    "w": "Weekly",
    "weekly": "Weekly",
    "m": "Monthly",
    "monthly": "Monthly",
}

_FOOTER_PREFIXES = (
    "legends",
    "remarks",
    "signature",
    "if ok",
    "if not ok",
    "d - daily",
    "d -daily",
    "w - weekly",
    "w -weekly",
    "note :",
    "note:",
    "checked & done",
    "check & done",
    "verify by",
    "approved by",
)


_LONG_FLOAT_RE = re.compile(r"(?<![A-Za-z0-9_.])(-?\d+\.\d{6,})(?![A-Za-z0-9_.])")


def _format_clean_float(value):
    """Format an Excel/Python float without IEEE-754 binary64 tail artifacts (e.g. 15.400000000000002 -> 15.4)."""
    if math.isnan(value) or math.isinf(value):
        return ""
    rounded = round(value, 6)
    if rounded == 0:
        return "0"
    formatted = f"{rounded:.6f}".rstrip("0").rstrip(".")
    return "0" if formatted == "-0" else formatted


def _clean_float_noise_in_text(text):
    """Strip long IEEE-754 binary64 decimal tails inside imported strings (e.g. from XML/HTML/CSV)."""
    def _repl(match):
        raw = match.group(1)
        try:
            return _format_clean_float(float(raw))
        except ValueError:
            return raw

    return _LONG_FLOAT_RE.sub(_repl, text)


def _cell_text(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return _format_clean_float(value)
    return _clean_float_noise_in_text(str(value).strip())


def _normalize_frequency(value):
    text = _cell_text(value)
    return _FREQ_MAP.get(text.lower(), text)


def _extract_sheet_metadata(sheet):
    """Extract document_number, company, and equipment_name from top rows of a sheet."""
    document_number = ""
    company = ""
    equipment_name = ""
    for row in sheet.iter_rows(min_row=1, max_row=6, values_only=True):
        for value in row:
            text = _cell_text(value)
            if not text:
                continue
            doc_match = re.match(r"^document\s*no\.?\s*:?\s*(.+)$", text, re.IGNORECASE)
            if doc_match and not document_number:
                document_number = doc_match.group(1).strip()
                continue
            equip_match = re.match(r"^equipment\s*name\s*:?\s*(.+)$", text, re.IGNORECASE)
            if equip_match and not equipment_name:
                equipment_name = equip_match.group(1).strip()
                continue
            low = text.lower()
            if not company and any(tok in low for tok in ("energy india", "pvt ltd", "private limited", "pvt. ltd")):
                company = text
    return document_number, company, equipment_name


def _answer_type(description, standard):
    desc_low = (description or "").lower()
    text = f"{desc_low} {(standard or '').lower()}"
    is_temp_reading = (
        "temperature" in text
        and "temperature sensor" not in text
        and not (
            "visual inspection" in desc_low
            and not any(k in text for k in ("notedown", "note down", "°c", "below", "≤", "<="))
        )
    )
    if is_temp_reading:
        return ChecklistItem.AnswerType.NUMBER
    if any(phrase in text for phrase in ("value notedown", "value note down", "note down", "notedown")):
        return ChecklistItem.AnswerType.TEXT
    if any(
        word in text
        for word in (
            "should be",
            "must be",
            "no leakage",
            "no sign",
            "no damage",
            "should open",
            "should be clean",
            "no dirt",
            "no any sign",
            "no spark",
            "no humming",
            "confirm with",
            "rustfree",
            "rust free",
            "working condition",
            "working condtion",
            "functional ok",
            "funtional ok",
            "check ok",
        )
    ):
        return ChecklistItem.AnswerType.BOOLEAN
    return ChecklistItem.AnswerType.TEXT


def import_workbook(path, site_name=None):
    """Import checklist definitions from the sample workbook, ignoring daily values."""
    path = Path(path)
    workbook = load_workbook(path, read_only=True, data_only=True)
    sheet = workbook["spv"] if "spv" in workbook.sheetnames else workbook.active
    document_number = ""
    company = ""
    equipment = ""
    for row in sheet.iter_rows(min_row=1, max_row=5, values_only=True):
        for value in row:
            text = _cell_text(value)
            if text.startswith("Document No."):
                document_number = text.partition(":")[2].strip()
            elif "Energy India" in text or "Pvt Ltd" in text:
                company = text
            elif text.startswith("Equipment Name:"):
                equipment = text.partition(":")[2].strip()

    template, _ = ChecklistTemplate.objects.get_or_create(
        name="Trafo Daily Checklist", version=1,
        defaults={"document_number": document_number, "company": company, "equipment_name": equipment},
    )
    if template.items.exists():
        return template, 0

    current_section = ""
    created = 0
    for row in sheet.iter_rows(min_row=7, max_col=7, values_only=True):
        section, checkpoint_no, description, standard, method, frequency = row[1], row[2], row[3], row[4], row[5], row[6]
        if section:
            current_section = _cell_text(section)
        if not checkpoint_no or not description:
            continue
        description = _cell_text(description)
        standard = _cell_text(standard)
        kind = _answer_type(description, standard)
        unit = "°C" if "temperature" in description.lower() else ""
        ChecklistItem.objects.create(
            template=template,
            section=current_section,
            checkpoint_no=int(checkpoint_no),
            description=description,
            standard=standard,
            method=_cell_text(method),
            frequency=_cell_text(frequency),
            answer_type=kind,
            unit=unit,
            position=int(checkpoint_no),
        )
        created += 1

    if site_name:
        site, _ = Site.objects.get_or_create(
            name=site_name,
            defaults={"company": company, "location": "Jhatikara DL9"},
        )
        if equipment:
            SiteEquipment.objects.get_or_create(site=site, name=equipment)
    workbook.close()
    return template, created


def _norm(v):
    return re.sub(r'[\s\n_/]+', ' ', _cell_text(v)).lower().strip()


# Substring hint lists for header detection
_CP_HINTS = ["checkpoint", "check point", "point no", "s.no", "sl.no", "sr.no",
             "sl no", "sr no", "s/n", "item no", "no.", "no", "sl", "sr", "#"]
_DESC_HINTS = ["description", "job description", "observation", "activity",
               "parameter", "particulars", "check", "item", "title"]
_STD_HINTS = ["standard", "specification", "acceptance", "criteria", "limits", "norm", "requirement"]
_MTH_HINTS = ["method", "tool", "instrument", "procedure"]
_FRQ_HINTS = ["frequency", "freq", "period", "interval"]
_SEC_HINTS = ["section", "category", "system", "subsystem", "area", "group", "equipment"]
_STATUS_HINTS = ["operational", "status", "condition", "working", "inspection", "check", "state", "health", "result", "ok"]

# Strings that mark a header-only row (not a data row)
_HEADER_KEYWORDS = frozenset([
    "description", "job description", "observation", "check", "item",
    "checkpoint", "check point", "standard", "specification", "method", "tool",
    "frequency", "freq", "section", "category", "s.no", "sl.no", "sr.no", "sl", "sr", "no",
])


def _resolve_validation_options(formula1, wb_data, current_sheet):
    """
    Resolve an Excel data-validation list formula into a clean comma-separated
    string of options. Supports inline lists ("A,B,C"), cell ranges
    (=$Z$1:$Z$3 or =Lists!$A$1:$A$4), and workbook defined names (=Options).
    """
    f1 = (formula1 or "").strip()
    if not f1:
        return ""

    # 1. Inline list: "\"A,B,C\""
    if f1.startswith('"') and f1.endswith('"'):
        raw = f1[1:-1]
        sep = ";" if ";" in raw and "," not in raw else ","
        opts = [o.strip() for o in raw.split(sep) if o.strip()]
        return ",".join(opts)

    expr = f1[1:].strip() if f1.startswith("=") else f1

    # 2. Defined / Named range lookup
    if wb_data is not None and hasattr(wb_data, "defined_names") and expr in wb_data.defined_names:
        defn = wb_data.defined_names[expr]
        opts = []
        for s_name, coord in defn.destinations:
            if s_name in wb_data.sheetnames:
                opts.extend(_read_range_values(wb_data[s_name], coord))
        if opts:
            return ",".join(opts)

    # 3. Direct or cross-sheet cell range (e.g. "Lists!$A$1:$A$3" or "$Z$1:$Z$4")
    target_sheet = current_sheet
    coord = expr
    if "!" in expr:
        sheet_part, _, coord = expr.partition("!")
        sheet_part = sheet_part.strip().strip("'")
        if wb_data is not None and sheet_part in wb_data.sheetnames:
            target_sheet = wb_data[sheet_part]
        else:
            target_sheet = None

    if target_sheet is not None and coord:
        opts = _read_range_values(target_sheet, coord)
        if opts:
            return ",".join(opts)

    return ""


def _read_range_values(sheet, coord):
    """Read non-empty string values from an Excel cell or range coordinate."""
    clean_coord = coord.replace("$", "").strip()
    try:
        cells = sheet[clean_coord]
    except Exception:
        return []
    vals = []
    if hasattr(cells, "value"):
        t = _cell_text(cells.value)
        if t:
            vals.append(t)
    elif isinstance(cells, tuple):
        for item in cells:
            if isinstance(item, tuple):
                for cell in item:
                    t = _cell_text(cell.value)
                    if t:
                        vals.append(t)
            else:
                t = _cell_text(item.value)
                if t:
                    vals.append(t)
    return vals


def _extract_dropdown_info(ws_val, wb_data, current_sheet):
    """
    Extract Excel list data validations as:
      - col_options: {0-indexed col -> options_str}
      - dv_ranges: list of (min_row_1b, max_row_1b, min_col_0b, max_col_0b, options_str)
    """
    col_options = {}
    dv_ranges = []
    if ws_val and hasattr(ws_val, "data_validations"):
        for dv in getattr(ws_val.data_validations, "dataValidation", []) or []:
            try:
                if getattr(dv, "type", None) != "list":
                    continue
                options_str = _resolve_validation_options(dv.formula1, wb_data, current_sheet)
                if not options_str or not getattr(dv, "sqref", None):
                    continue
                for rng in dv.sqref.ranges:
                    dv_ranges.append((rng.min_row, rng.max_row, rng.min_col - 1, rng.max_col - 1, options_str))
                    for col_idx in range(rng.min_col, rng.max_col + 1):
                        col_options[col_idx - 1] = options_str
            except Exception:
                continue
    return col_options, dv_ranges


def _get_dropdown_cols(ws):
    """Backward-compatible wrapper returning {0-indexed col -> options_str}."""
    col_options, _ = _extract_dropdown_info(ws, None, ws)
    return col_options


def _lookup_row_dropdown(dv_ranges, row_idx_1b, min_value_col_0b, fallback_cols=()):
    """
    Find the dropdown options string for a given 1-based Excel row index.
    Prioritizes data/day columns (>= min_value_col_0b) and prefers the most
    specific (smallest row-span) rule when multiple validations overlap.
    """
    matches = [
        (max_r - min_r, opts)
        for min_r, max_r, min_c, max_c, opts in dv_ranges
        if min_r <= row_idx_1b <= max_r and max_c >= min_value_col_0b
    ]
    if matches:
        matches.sort(key=lambda pair: pair[0])
        return matches[0][1]

    for col_idx in fallback_cols:
        if col_idx is None:
            continue
        col_matches = [
            (max_r - min_r, opts)
            for min_r, max_r, min_c, max_c, opts in dv_ranges
            if min_r <= row_idx_1b <= max_r and min_c <= col_idx <= max_c
        ]
        if col_matches:
            col_matches.sort(key=lambda pair: pair[0])
            return col_matches[0][1]
    return ""


def _classify_options(options_str):
    """
    Given a comma-separated option string, return (answer_type, choices_str):
    - If only Yes/No/OK/Pass/True/False variants → BOOLEAN, choices_str=""
    - Otherwise → CHOICES, choices_str=options_str
    """
    if not options_str:
        return ChecklistItem.AnswerType.BOOLEAN, ""
    opts = [o.strip() for o in options_str.split(",") if o.strip()]
    opts_lower = {o.lower() for o in opts}
    boolean_words = {"yes", "no", "ok", "pass", "fail", "true", "false", "y", "n"}
    if opts_lower and opts_lower.issubset(boolean_words):
        return ChecklistItem.AnswerType.BOOLEAN, ""
    return ChecklistItem.AnswerType.CHOICES, ",".join(opts)


def _is_header_row(row_texts):
    """Return True if the row looks like a header (no useful data)."""
    non_empty = [t for t in row_texts if t]
    if not non_empty:
        return False
    has_cp = any(any(h in t for h in _CP_HINTS) for t in non_empty)
    has_desc = any(any(h in t for h in _DESC_HINTS) for t in non_empty)
    keyword_hits = sum(1 for t in non_empty if t in _HEADER_KEYWORDS or any(h in t for h in _DESC_HINTS + _CP_HINTS))
    numeric_cells = sum(1 for t in non_empty if t.isdigit() or (t.replace('.', '', 1).isdigit() and t.count('.') <= 1))
    return has_cp and has_desc and keyword_hits >= 2 and numeric_cells == 0


def _is_footer_row(row_texts_raw):
    """Return True if a row marks the footer / legends / signature area."""
    for val in row_texts_raw:
        low = _cell_text(val).lower()
        if low and low.startswith(_FOOTER_PREFIXES):
            return True
    return False


def _detect_strategy1_columns(sheet):
    """
    Scan rows 1..30 of a sheet for a Strategy 1 table header containing distinct
    checkpoint and description columns (ignoring Document No. / Equipment metadata rows).
    Returns (header_row, col_map, header_texts) or (None, {}, []).
    """
    for ri, row in enumerate(sheet.iter_rows(min_row=1, max_row=30, values_only=True), start=1):
        texts = [_norm(v) for v in row]
        # Ignore metadata banner rows (e.g. "Document No. WMS/CHECKLIST" contains "no." and "check")
        if any(t.startswith(("document no", "equipment name")) for t in texts if t):
            continue
        col_map = {}
        for ci, t in enumerate(texts):
            if not t:
                continue
            if "checkpoint" not in col_map and any(h in t for h in _CP_HINTS):
                col_map["checkpoint"] = ci
            elif "description" not in col_map and any(h in t for h in _DESC_HINTS):
                col_map["description"] = ci
            elif "standard" not in col_map and any(h in t for h in _STD_HINTS):
                col_map["standard"] = ci
            elif "method" not in col_map and any(h in t for h in _MTH_HINTS):
                col_map["method"] = ci
            elif "frequency" not in col_map and any(h in t for h in _FRQ_HINTS):
                col_map["frequency"] = ci
            elif "section" not in col_map and any(h in t for h in _SEC_HINTS):
                col_map["section"] = ci
        if "checkpoint" in col_map and "description" in col_map:
            return ri, col_map, texts
    return None, {}, []


def _import_workbook_pair(wb_data, wb_val, template_name):
    """Shared parser for an already-loaded openpyxl workbook pair."""
    sheets_to_process = []
    if "spv" in wb_data.sheetnames:
        sheets_to_process.append("spv")
    for name in wb_data.sheetnames:
        if name != "spv":
            sheets_to_process.append(name)

    strategy1_headers = {}
    for name in sheets_to_process:
        header_row, col_map, header_texts = _detect_strategy1_columns(wb_data[name])
        if header_row is not None:
            strategy1_headers[name] = (header_row, col_map, header_texts)

    parsed_items = []
    checkpoint_counter = 0
    seen_checkpoints = set()
    doc_number = ""
    company = ""
    equipment_name = ""

    for sheet_name in sheets_to_process:
        sheet = wb_data[sheet_name]
        ws_val = wb_val[sheet_name] if wb_val and sheet_name in wb_val.sheetnames else None
        dropdown_cols, dv_ranges = _extract_dropdown_info(ws_val, wb_data, sheet)

        s_doc, s_comp, s_equip = _extract_sheet_metadata(sheet)
        doc_number = doc_number or s_doc
        company = company or s_comp
        equipment_name = equipment_name or s_equip

        if sheet_name in strategy1_headers:
            # STRATEGY 1: Standard Checklist (Trafo / 11KV / WMS style)
            header_row, col_map, header_texts = strategy1_headers[sheet_name]
            col_map = dict(col_map)

            if (
                "section" in col_map
                and "checkpoint" in col_map
                and col_map["checkpoint"] - col_map["section"] == 2
                and not header_texts[col_map["section"] + 1]
            ):
                col_map["subsection"] = col_map["section"] + 1

            # Determine the first daily/value column (e.g. "Month-" or column after metadata)
            value_start_col = None
            for ci, t in enumerate(header_texts):
                if t.startswith("month") or t in {"value", "status", "result", "reading", "observation"}:
                    if ci not in col_map.values():
                        value_start_col = ci
                        break
            if value_start_col is None:
                value_start_col = (max(col_map.values()) + 1) if col_map else 0

            current_section = ""
            current_subsection = ""
            start_row_idx = (header_row or 1) + 1
            for ri, row in enumerate(sheet.iter_rows(min_row=start_row_idx, values_only=True), start=start_row_idx):
                row = list(row)
                if not any(v is not None and _cell_text(v) for v in row):
                    continue
                if _is_footer_row(row):
                    continue
                row_texts = [_norm(v) for v in row]
                if _is_header_row(row_texts):
                    continue

                def gcol(k):
                    idx = col_map.get(k)
                    return _cell_text(row[idx]) if idx is not None and idx < len(row) else ""

                sec = gcol("section")
                sub = gcol("subsection")
                if sec and not sec.isdigit():
                    current_section = sec
                    if not sub:
                        current_subsection = ""
                if sub and not sub.isdigit():
                    current_subsection = sub

                desc = gcol("description")
                if not desc or _norm(desc) in _HEADER_KEYWORDS:
                    continue

                cp_raw = gcol("checkpoint")
                try:
                    cp = int(float(cp_raw)) if cp_raw else None
                except (ValueError, TypeError):
                    cp = None

                if cp is None or cp <= 0 or cp in seen_checkpoints:
                    checkpoint_counter += 1
                    cp = checkpoint_counter
                else:
                    checkpoint_counter = max(checkpoint_counter, cp)
                seen_checkpoints.add(cp)

                std = gcol("standard")
                mth = gcol("method")
                frq = _normalize_frequency(gcol("frequency")) or "Daily"

                dropdown_opts = _lookup_row_dropdown(
                    dv_ranges,
                    ri,
                    value_start_col,
                    fallback_cols=(col_map.get("description"), col_map.get("standard")),
                )
                if dropdown_opts:
                    kind, choices_str = _classify_options(dropdown_opts)
                else:
                    kind = _answer_type(desc, std)
                    choices_str = ""

                unit = "°C" if kind == ChecklistItem.AnswerType.NUMBER and "temperature" in desc.lower() else ""

                if current_section and current_subsection:
                    combined_section = f"{current_section} — {current_subsection}"
                else:
                    combined_section = current_section or current_subsection or sheet_name

                parsed_items.append({
                    "checkpoint_no": cp,
                    "section": combined_section,
                    "description": desc,
                    "standard": std,
                    "method": mth,
                    "frequency": frq,
                    "answer_type": kind,
                    "choices": choices_str,
                    "unit": unit,
                    "position": len(parsed_items) + 1,
                })

        else:
            # STRATEGY 2: Equipment / Component Matrix Table (e.g. Dhansa Inverter1)
            matrix_header_row = None
            headers = []
            for ri, row in enumerate(sheet.iter_rows(min_row=1, max_row=5, values_only=True), start=1):
                row_texts = [_cell_text(v) for v in row]
                non_empty = [t for t in row_texts if t]
                if len(non_empty) >= 2:
                    matrix_header_row = ri
                    headers = row_texts
                    break

            if matrix_header_row is None:
                continue

            check_col = None
            check_col_options = ""
            for ci in range(len(headers)):
                if ci in dropdown_cols:
                    check_col = ci
                    check_col_options = dropdown_cols[ci]
                    break
            if check_col is None:
                for ci, h in enumerate(headers):
                    if any(sh in _norm(h) for sh in _STATUS_HINTS):
                        check_col = ci
                        break
            if check_col is None and len(headers) > 1:
                for ci in range(len(headers) - 1, -1, -1):
                    if headers[ci]:
                        check_col = ci
                        break

            col_0 = 0
            while col_0 < len(headers) and not headers[col_0]:
                col_0 += 1

            col_0_header = headers[col_0] if col_0 < len(headers) else ""
            if col_0_header and _norm(col_0_header) not in ["no", "sl", "s.no", "item", "#"]:
                section_name = col_0_header
            else:
                section_name = sheet_name

            check_name = headers[check_col] if check_col is not None and check_col < len(headers) and headers[check_col] else "Operational"
            has_dropdown = (check_col in dropdown_cols) or any(sh in _norm(check_name) for sh in _STATUS_HINTS)

            if check_col_options:
                col_kind, col_choices = _classify_options(check_col_options)
            elif has_dropdown:
                col_kind, col_choices = ChecklistItem.AnswerType.BOOLEAN, ""
            else:
                col_kind, col_choices = None, ""

            for row in sheet.iter_rows(min_row=matrix_header_row + 1, values_only=True):
                row = list(row)
                if not any(v is not None and _cell_text(v) for v in row):
                    continue

                item_val = _cell_text(row[col_0]) if col_0 < len(row) else ""
                if not item_val or _norm(item_val) in [_norm(h) for h in headers if h]:
                    continue
                if _norm(item_val) in ["total", "grand total", "summary", "subtotal", "average", "avg"]:
                    continue

                checkpoint_counter += 1
                seen_checkpoints.add(checkpoint_counter)

                specs = []
                for ci in range(col_0 + 1, len(row)):
                    if ci == check_col:
                        continue
                    if ci < len(headers) and headers[ci] and _cell_text(row[ci]):
                        specs.append(f"{headers[ci]}: {_cell_text(row[ci])}")
                standard_str = " | ".join(specs)

                if check_name.lower() in item_val.lower():
                    desc = item_val
                else:
                    desc = f"{item_val} - {check_name} Check"

                if col_kind is not None:
                    kind = col_kind
                    choices_str = col_choices
                else:
                    kind = _answer_type(desc, standard_str)
                    choices_str = ""

                parsed_items.append({
                    "checkpoint_no": checkpoint_counter,
                    "section": section_name,
                    "description": desc,
                    "standard": standard_str,
                    "method": "Visual / SCADA",
                    "frequency": "Daily",
                    "answer_type": kind,
                    "choices": choices_str,
                    "unit": "",
                    "position": len(parsed_items) + 1,
                })

    with transaction.atomic():
        existing = ChecklistTemplate.objects.filter(name=template_name).order_by("-version").first()
        version = (existing.version + 1) if existing else 1
        resolved_cat = infer_checklist_category(template_name, equipment_name, doc_number)[:60]
        if not equipment_name:
            m_inv = re.search(r"\binv(?:erter)?[\s_-]*(\d+)\b", template_name, re.IGNORECASE)
            if m_inv:
                equipment_name = f"Inverter {m_inv.group(1)}"
        template = ChecklistTemplate.objects.create(
            name=template_name,
            category=resolved_cat,
            version=version,
            document_number=doc_number[:120],
            company=company[:200],
            equipment_name=equipment_name[:200],
        )

        items_to_create = [
            ChecklistItem(
                template=template,
                section=it["section"],
                checkpoint_no=it["checkpoint_no"],
                description=it["description"],
                standard=it["standard"],
                method=it["method"],
                frequency=it["frequency"],
                answer_type=it["answer_type"],
                choices=it.get("choices", ""),
                unit=it["unit"],
                position=it["position"],
            )
            for it in parsed_items
        ]
        ChecklistItem.objects.bulk_create(items_to_create)

    return template, len(items_to_create)


_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_ZIP_MAGICS = (b"PK\x03\x04", b"PK\x05\x06")


def _convert_via_libreoffice(file_bytes, src_ext):
    """Convert .xls / XML / HTML spreadsheet bytes to .xlsx using LibreOffice."""
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if not soffice:
        return None
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        in_file = tmp_path / f"upload{src_ext}"
        out_dir = tmp_path / "out"
        profile_dir = tmp_path / "lo_profile"
        out_dir.mkdir()
        profile_dir.mkdir()
        in_file.write_bytes(file_bytes)
        cmd = [
            soffice,
            f"-env:UserInstallation=file://{profile_dir}",
            "--headless",
            "--norestore",
            "--convert-to",
            "xlsx",
            "--outdir",
            str(out_dir),
            str(in_file),
        ]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
        except Exception:
            return None
        out_file = out_dir / "upload.xlsx"
        if res.returncode == 0 and out_file.exists():
            return out_file.read_bytes()
    return None


def _read_file_bytes(file_obj):
    if hasattr(file_obj, "read"):
        raw = file_obj.read()
        if hasattr(file_obj, "seek"):
            file_obj.seek(0)
        return raw
    with open(file_obj, "rb") as fp:
        return fp.read()


def _detect_csv_delimiter(text):
    """Detect comma, tab, or semicolon CSV delimiter reliably."""
    sample_lines = [ln for ln in text.splitlines() if ln.strip()][:25]
    if not sample_lines:
        return ","
    counts = {d: sum(ln.count(d) for ln in sample_lines) for d in ("\t", ";", ",")}
    if counts["\t"] > max(counts[","], counts[";"]):
        return "\t"
    if counts[";"] > counts[","] and counts[";"] >= len(sample_lines):
        return ";"
    try:
        dialect = csv.Sniffer().sniff("\n".join(sample_lines), delimiters=",\t;")
        if dialect.delimiter in {",", "\t", ";"}:
            return dialect.delimiter
    except csv.Error:
        pass
    return ","


def _looks_like_text_csv(file_bytes):
    """Return True if bytes look like plain-text CSV/TSV rather than binary or XML/HTML."""
    head = file_bytes[:4096]
    if b"\x00" in head:
        # Could be UTF-16 text; avoid misclassifying binary files
        if not (head.startswith(b"\xff\xfe") or head.startswith(b"\xfe\xff")):
            return False
    for enc in ("utf-8-sig", "utf-8", "utf-16", "latin-1"):
        try:
            text = head.decode(enc)
            stripped = text.lstrip()
            if stripped.startswith("<"):
                return False  # XML / HTML table
            if "\n" in text and ("," in text or "\t" in text or ";" in text):
                return True
        except UnicodeDecodeError:
            continue
    return False


def _xls_bytes_to_workbook(file_bytes):
    """Convert legacy OLE2 .xls bytes into an in-memory openpyxl Workbook via xlrd."""
    import xlrd

    book = xlrd.open_workbook(file_contents=file_bytes)
    wb = Workbook()
    default_ws = wb.active
    for s_idx in range(book.nsheets):
        xl_sheet = book.sheet_by_index(s_idx)
        ws = wb.create_sheet(title=(xl_sheet.name or f"Sheet{s_idx + 1}")[:31])
        for r in range(xl_sheet.nrows):
            row_vals = []
            for c in range(xl_sheet.ncols):
                cell = xl_sheet.cell(r, c)
                ctype = cell.ctype
                val = cell.value
                if ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK, xlrd.XL_CELL_ERROR):
                    row_vals.append(None)
                elif ctype == xlrd.XL_CELL_DATE:
                    try:
                        row_vals.append(xlrd.xldate_as_datetime(val, book.datemode))
                    except Exception:
                        row_vals.append(val)
                elif ctype == xlrd.XL_CELL_BOOLEAN:
                    row_vals.append(bool(val))
                else:
                    row_vals.append(val)
            ws.append(row_vals)
    if len(wb.sheetnames) > 1 and default_ws in wb.worksheets:
        wb.remove(default_ws)
    return wb


def _xml_bytes_to_workbook(file_bytes):
    """Convert SpreadsheetML 2003 XML (<Workbook>) into an in-memory openpyxl Workbook."""
    root = ET.fromstring(file_bytes)
    ns_ss = "{urn:schemas-microsoft-com:office:spreadsheet}"
    wb = Workbook()
    default_ws = wb.active

    def _local(tag):
        return tag.split("}", 1)[-1].lower()

    for elem in root.iter():
        if _local(elem.tag) != "worksheet":
            continue
        name = elem.attrib.get(f"{ns_ss}Name") or elem.attrib.get("Name") or f"Sheet{len(wb.sheetnames) + 1}"
        ws = wb.create_sheet(title=name[:31])
        for row_el in elem.iter():
            if _local(row_el.tag) != "row":
                continue
            row_vals = []
            for cell_el in row_el:
                if _local(cell_el.tag) != "cell":
                    continue
                idx_attr = cell_el.attrib.get(f"{ns_ss}Index") or cell_el.attrib.get("Index")
                if idx_attr and idx_attr.isdigit():
                    target_idx = int(idx_attr) - 1
                    while len(row_vals) < target_idx:
                        row_vals.append(None)
                data_txt = ""
                for child in cell_el:
                    if _local(child.tag) == "data":
                        data_txt = "".join(child.itertext()).strip()
                        break
                row_vals.append(data_txt or None)
            if row_vals:
                ws.append(row_vals)
    if len(wb.sheetnames) > 1 and default_ws in wb.worksheets:
        wb.remove(default_ws)
    return wb


class _HtmlTableParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows = []
        self._in_row = False
        self._in_cell = False
        self._cur_row = []
        self._cur_cell = []

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        if t == "tr":
            self._in_row = True
            self._cur_row = []
        elif t in ("td", "th") and self._in_row:
            self._in_cell = True
            self._cur_cell = []
        elif t == "br" and self._in_cell:
            self._cur_cell.append("\n")

    def handle_endtag(self, tag):
        t = tag.lower()
        if t in ("td", "th") and self._in_cell:
            self._in_cell = False
            self._cur_row.append("".join(self._cur_cell).strip())
        elif t == "tr" and self._in_row:
            self._in_row = False
            if any(c for c in self._cur_row):
                self.rows.append(self._cur_row)

    def handle_data(self, data):
        if self._in_cell:
            self._cur_cell.append(data)


def _html_bytes_to_workbook(file_bytes):
    """Convert an HTML <table> exported as .xls/.xlx into an in-memory openpyxl Workbook."""
    try:
        html_text = file_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        html_text = file_bytes.decode("latin-1", errors="replace")
    parser = _HtmlTableParser()
    parser.feed(html_text)
    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    for row in parser.rows:
        ws.append(row)
    return wb


def import_uploaded_excel(file_obj, template_name):
    """
    Parse an uploaded Excel / spreadsheet file into a new ChecklistTemplate.
    Supports .xlsx, .xlsm, .xlx, legacy .xls (via LibreOffice or xlrd fallback),
    .xlsb, .ods, XML/HTML spreadsheets, and CSV/TSV files saved with an Excel extension.
    Returns (template, items_created).
    """
    file_bytes = _read_file_bytes(file_obj)
    if not file_bytes:
        raise ValueError("The uploaded file is empty.")

    orig_name = (getattr(file_obj, "name", "") or str(file_obj)).lower()
    direct_wb = None

    if not file_bytes.startswith(_ZIP_MAGICS):
        # 1. Check for encrypted OLE2 Excel workbook
        if file_bytes.startswith(_OLE2_MAGIC) and b"E\x00n\x00c\x00r\x00y\x00p\x00t\x00e\x00d\x00P\x00a\x00c\x00k\x00a\x00g\x00e" in file_bytes:
            raise ValueError("This Excel file is password-protected or encrypted. Please remove the password and re-upload.")

        # 2. Check if it's actually a CSV/TSV saved with .xls/.xlsx/.xlx extension
        if not file_bytes.startswith(_OLE2_MAGIC) and _looks_like_text_csv(file_bytes):
            return import_uploaded_csv(io.BytesIO(file_bytes), template_name)

        # 3. Convert legacy .xls / XML / HTML / XLX to .xlsx via LibreOffice, or parse natively
        head_low = file_bytes[:512].lstrip().lower()
        if file_bytes.startswith(_OLE2_MAGIC):
            src_ext = ".xls"
        elif head_low.startswith(b"<?xml") or b"<workbook" in head_low:
            src_ext = ".xml"
        elif head_low.startswith((b"<html", b"<!doctype", b"<table")):
            src_ext = ".html"
        else:
            src_ext = ".xls"

        converted = _convert_via_libreoffice(file_bytes, src_ext)
        if converted:
            file_bytes = converted
        elif file_bytes.startswith(_OLE2_MAGIC):
            try:
                direct_wb = _xls_bytes_to_workbook(file_bytes)
            except Exception as exc:
                raise ValueError(
                    "Could not open this legacy .xls file. Please re-save it as '.xlsx' or '.csv' and upload again."
                ) from exc
        elif src_ext == ".xml":
            try:
                direct_wb = _xml_bytes_to_workbook(file_bytes)
            except Exception as exc:
                raise ValueError(
                    "Could not parse this XML spreadsheet. Please re-save it as '.xlsx' or '.csv' and upload again."
                ) from exc
        elif src_ext == ".html":
            try:
                direct_wb = _html_bytes_to_workbook(file_bytes)
            except Exception as exc:
                raise ValueError(
                    "Could not parse this HTML table spreadsheet. Please re-save it as '.xlsx' or '.csv' and upload again."
                ) from exc
        else:
            raise ValueError(
                "Could not open this Excel file (it is not a standard .xlsx ZIP workbook). "
                "Please re-save it as 'Excel Workbook (.xlsx)' or '.csv' and upload again."
            )
    else:
        # ZIP-backed formats that openpyxl cannot read directly (.ods, .xlsb)
        if orig_name.endswith(".ods") or b"application/vnd.oasis.opendocument.spreadsheet" in file_bytes[:256]:
            converted = _convert_via_libreoffice(file_bytes, ".ods")
            if converted:
                file_bytes = converted
        elif orig_name.endswith(".xlsb") or b"xl/workbook.bin" in file_bytes[:4096]:
            converted = _convert_via_libreoffice(file_bytes, ".xlsb")
            if converted:
                file_bytes = converted

    if direct_wb is not None:
        try:
            return _import_workbook_pair(direct_wb, None, template_name)
        finally:
            direct_wb.close()

    try:
        wb_data = load_workbook(io.BytesIO(file_bytes), data_only=True)
    except Exception as exc:
        # Attempt automatic LibreOffice repair for strict OOXML / malformed SCADA Excel exports
        repaired = _convert_via_libreoffice(file_bytes, ".xlsx")
        if repaired:
            try:
                wb_data = load_workbook(io.BytesIO(repaired), data_only=True)
                file_bytes = repaired
            except Exception as exc2:
                raise ValueError(
                    "Invalid or corrupted Excel file. Please open and re-save it as '.xlsx' or '.csv' and upload again."
                ) from exc2
        else:
            try:
                wb_data = load_workbook(io.BytesIO(file_bytes), data_only=True, read_only=True)
            except Exception:
                raise ValueError(
                    "Invalid or corrupted Excel file. Please open and re-save it as '.xlsx' or '.csv' and upload again."
                ) from exc

    if getattr(wb_data, "read_only", False):
        wb_val = None
    else:
        try:
            wb_val = load_workbook(io.BytesIO(file_bytes), data_only=False)
        except Exception:
            wb_val = None

    try:
        return _import_workbook_pair(wb_data, wb_val, template_name)
    finally:
        wb_data.close()
        if wb_val:
            wb_val.close()


def import_uploaded_csv(file_obj, template_name):
    """
    Parse an uploaded CSV file (such as an exported Excel sheet) into a new ChecklistTemplate
    by converting it to an in-memory Workbook and delegating to _import_workbook_pair.
    """
    raw = _read_file_bytes(file_obj)
    if not raw:
        raise ValueError("The uploaded CSV file is empty.")

    if isinstance(raw, bytes):
        if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            text = raw.decode("utf-16")
        else:
            try:
                text = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                text = raw.decode("latin-1")
    else:
        text = raw

    delimiter = _detect_csv_delimiter(text)

    wb = Workbook()
    ws = wb.active
    ws.title = template_name[:31] or "Checklist"
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    for row in reader:
        ws.append(row)

    try:
        return _import_workbook_pair(wb, None, template_name)
    finally:
        wb.close()


def import_uploaded_pdf(file_obj, template_name):
    """
    Parse an uploaded PDF into a ChecklistTemplate using pdfplumber,
    extracting tables cleanly through the shared Strategy 1/2 workbook parser
    and falling back to a placeholder item when the PDF has no readable table text.
    Returns (template, items_created).
    """
    raw = _read_file_bytes(file_obj)
    if not raw:
        raise ValueError("The uploaded PDF file is empty.")

    try:
        import pdfplumber  # optional dependency
    except ImportError:
        existing = ChecklistTemplate.objects.filter(name=template_name).order_by("-version").first()
        version = (existing.version + 1) if existing else 1
        template = ChecklistTemplate.objects.create(name=template_name, version=version)
        ChecklistItem.objects.create(
            template=template,
            checkpoint_no=1,
            description="[PDF import not available — install pdfplumber or re-upload as Excel]",
            answer_type=ChecklistItem.AnswerType.TEXT,
            position=1,
        )
        return template, 1

    def _tables_to_workbook(table_rows, meta_lines):
        wb_pdf = Workbook()
        ws_pdf = wb_pdf.active
        ws_pdf.title = template_name[:31] or "Checklist"
        for line in meta_lines:
            ws_pdf.append([line])
        for r in table_rows:
            ws_pdf.append(r)
        return wb_pdf

    extracted_rows = []
    text_table_rows = []
    meta_lines = []

    with pdfplumber.open(io.BytesIO(raw)) as pdf:
        for p_idx, page in enumerate(pdf.pages):
            if p_idx == 0:
                page_txt = page.extract_text() or ""
                for line in page_txt.splitlines()[:10]:
                    clean_line = line.strip()
                    low = clean_line.lower()
                    if clean_line and (
                        low.startswith(("document no", "equipment name"))
                        or any(tok in low for tok in ("energy india", "pvt ltd", "private limited", "pvt. ltd"))
                    ):
                        meta_lines.append(clean_line)

            for table in page.extract_tables() or []:
                for row in table:
                    if not row:
                        continue
                    cleaned = [_cell_text(c) for c in row]
                    if any(cleaned):
                        extracted_rows.append(cleaned)

            if not extracted_rows:
                for table in page.extract_tables({"vertical_strategy": "text", "horizontal_strategy": "text"}) or []:
                    for row in table:
                        if not row:
                            continue
                        cleaned = [_cell_text(c) for c in row]
                        if any(cleaned):
                            text_table_rows.append(cleaned)

    candidate_rows = extracted_rows or text_table_rows
    if candidate_rows:
        wb_pdf = _tables_to_workbook(candidate_rows, meta_lines)
        try:
            if _detect_strategy1_columns(wb_pdf.active)[0] is not None or len(candidate_rows) >= 2:
                template, count = _import_workbook_pair(wb_pdf, None, template_name)
                if count > 0:
                    return template, count
                template.delete()
        finally:
            wb_pdf.close()

    existing = ChecklistTemplate.objects.filter(name=template_name).order_by("-version").first()
    version = (existing.version + 1) if existing else 1
    template = ChecklistTemplate.objects.create(name=template_name, version=version)
    ChecklistItem.objects.create(
        template=template,
        checkpoint_no=1,
        description="[No table rows found in PDF — please re-upload as Excel (.xlsx) or CSV for best results]",
        answer_type=ChecklistItem.AnswerType.TEXT,
        position=1,
    )
    return template, 1
