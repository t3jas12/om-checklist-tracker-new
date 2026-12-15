import math
import re
from datetime import timedelta
from io import BytesIO
from pathlib import Path

from django.http import HttpResponse
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from checklist.models import ChecklistTemplate, SiteChecklist, resolve_equipment_label
from .summary import (
    check_numeric_standard,
    collect_issues_register_rows,
    summarize_submission_choices,
    supports_choice_summary,
)


def get_site_snapshot_text(site) -> str:
    """Return a concise site snapshot string (DC kWp | Inverters | Modules) from active matrix/DGPR data."""
    if not site:
        return ""
    dc_kwp = 0.0
    inv_count = 0
    mod_total = 0

    sc_links = list(
        SiteChecklist.objects.filter(
            site=site,
            active=True,
            template__active=True,
            template__template_kind__in=[
                ChecklistTemplate.TemplateKind.INVERTER_MATRIX,
                ChecklistTemplate.TemplateKind.HEALTHINESS,
            ],
        )
        .select_related("template")
    )
    sc_links.sort(
        key=lambda sc: (
            0 if sc.template.template_kind == ChecklistTemplate.TemplateKind.INVERTER_MATRIX else 1,
            -(sc.template_id or 0),
        )
    )
    for sc in sc_links:
        spec = sc.template.matrix_spec or {}
        if sc.template.template_kind == ChecklistTemplate.TemplateKind.INVERTER_MATRIX:
            invs = spec.get("inverters") or []
            c_inv = len(invs)
            rows = [r for inv in invs for r in (inv.get("rows") or [])]
        else:
            rows = spec.get("rows") or []
            c_inv = len(rows)
        c_mod = sum(int(float(r.get("modules") or 0)) for r in rows)
        c_kw = round(sum(float(r.get("connected_kw") or 0) for r in rows), 1)
        if c_inv > 0 and c_mod > 0:
            inv_count = c_inv
            mod_total = c_mod
            dc_kwp = c_kw
            break

    if inv_count == 0 or mod_total == 0:
        from dgpr.models import DgprInverter

        invs = list(DgprInverter.objects.filter(site=site, is_active=True))
        if invs:
            inv_count = inv_count or len(invs)
            mod_total = mod_total or sum(inv.total_modules for inv in invs)
            if dc_kwp <= 0:
                dc_kwp = round(sum(inv.dc_capacity for inv in invs), 1)

    parts = []
    if dc_kwp > 0:
        parts.append(f"{dc_kwp:g} kWp DC")
    if inv_count > 0:
        parts.append(f"{inv_count} Inverter{'s' if inv_count != 1 else ''}")
    if mod_total > 0:
        parts.append(f"{mod_total} Modules")
    return " | ".join(parts)


def site_label_with_snapshot(site) -> str:
    """Return 'Site Name (DC kWp | Inverters | Modules)' when snapshot metrics exist."""
    if not site:
        return ""
    snap = get_site_snapshot_text(site)
    return f"{site.name} ({snap})" if snap else site.name


def _format_checklist_value(value, item) -> str:
    """Return answer text with item.unit appended for numeric items when not already present."""
    raw = (value or "").strip()
    if not raw:
        return ""
    unit = (getattr(item, "unit", "") or "").strip()
    if unit and getattr(item, "answer_type", "") == "number" and unit.lower() not in raw.lower():
        return f"{raw} {unit}"
    return raw


def _format_pdf_status(value: str) -> str:
    """Normalize status spacing so multi-word statuses wrap cleanly between words in PDF tables."""
    text = re.sub(r"\s+", " ", (value or "").strip())
    if not text:
        return "—"
    if "non-" in text.lower():
        text = re.sub(r"\bnon-", lambda m: m.group(0)[:-1] + " ", text, flags=re.IGNORECASE)
    return text


def _equipment_label(submission):
    resolved = resolve_equipment_label(submission.site, submission.template)
    return resolved or submission.equipment_snapshot


def _split_section(section_text):
    """Split 'Section — Sub-section' into (section, subsection) when present."""
    if not section_text:
        return "", ""
    if " — " in section_text:
        sec, _, sub = section_text.partition(" — ")
        return sec.strip(), sub.strip()
    return section_text.strip(), ""


def _status_fill(value):
    low = (value or "").strip().lower().replace("-", " ")
    if low in {"yes", "ok", "operational", "pass", "true", "clean", "done", "working", "healthy"}:
        return PatternFill("solid", fgColor="E8F5EF")
    if low in {"no", "not ok", "non operational", "fail", "false", "not clean", "dirty", "faulty", "abnormal", "damaged"}:
        return PatternFill("solid", fgColor="FEE2E2")
    if "alarm" in low or "fault" in low or low in {"spare", "n/a", "na", "pending"}:
        return PatternFill("solid", fgColor="FEF3C7")
    return None


def _attach_row_dropdown(ws, item, row_idx, start_col, end_col):
    """Attach an Excel DataValidation dropdown to the exported value cell(s) for this item."""
    if item.answer_type == "choices" and item.choices:
        opts_str = item.choices.replace('"', "").strip()
    elif item.answer_type == "boolean":
        opts_str = "YES,NO"
    else:
        return
    if not opts_str or len(opts_str) > 250:
        return
    dv = DataValidation(type="list", formula1=f'"{opts_str}"', allow_blank=True)
    start_ref = f"{get_column_letter(start_col)}{row_idx}"
    end_ref = f"{get_column_letter(end_col)}{row_idx}"
    dv.sqref = start_ref if start_col == end_col else f"{start_ref}:{end_ref}"
    ws.add_data_validation(dv)


def _unique_sheet_title(existing_titles, raw_title):
    base = "".join(ch for ch in raw_title if ch not in r'[]:*?/\\').strip() or "Checklist"
    candidate = base[:31]
    counter = 2
    while candidate in existing_titles:
        suffix = f" ({counter})"
        candidate = f"{base[:31 - len(suffix)]}{suffix}"
        counter += 1
    existing_titles.add(candidate)
    return candidate


_THIN_GRID = Side(style="thin", color="64748B")
_MED_BRAND = Side(style="medium", color="123B32")
_THIN_BRAND = Side(style="thin", color="123B32")
_GRID_BORDER = Border(left=_THIN_GRID, right=_THIN_GRID, top=_THIN_GRID, bottom=_THIN_GRID)


def _apply_box_border(ws, min_row, min_col, max_row, max_col, outer_side=_MED_BRAND, inner_side=_THIN_GRID):
    """Apply crisp inner grid borders and a medium outer perimeter border to a range."""
    for r in range(min_row, max_row + 1):
        for c in range(min_col, max_col + 1):
            ws.cell(r, c).border = Border(
                left=outer_side if c == min_col else inner_side,
                right=outer_side if c == max_col else inner_side,
                top=outer_side if r == min_row else inner_side,
                bottom=outer_side if r == max_row else inner_side,
            )


def _estimate_row_height(pairs, min_height=22):
    """Estimate a comfortable Excel row height from (text, col_width) pairs."""
    max_lines = 1
    for text, width in pairs:
        if not text:
            continue
        usable = max(int(width) - 2, 8)
        lines = 0
        for para in str(text).splitlines() or [""]:
            lines += max(1, math.ceil(len(para) / usable))
        max_lines = max(max_lines, lines)
    return max(min_height, round(max_lines * 13.5 + 8))


def _merge_vertical_runs(ws, col_idx, row_values, font, fill):
    """Merge consecutive rows sharing the same non-empty label in a section column."""
    if not row_values:
        return
    align = Alignment(horizontal="center", vertical="center", wrap_text=True)
    run_start, prev_val = row_values[0]
    for idx in range(1, len(row_values) + 1):
        curr_row, curr_val = row_values[idx] if idx < len(row_values) else (None, None)
        if curr_val != prev_val:
            end_row = row_values[idx - 1][0]
            if prev_val:
                if end_row > run_start:
                    ws.merge_cells(start_row=run_start, start_column=col_idx, end_row=end_row, end_column=col_idx)
                for r in range(run_start, end_row + 1):
                    cell = ws.cell(r, col_idx)
                    cell.alignment = align
                    cell.font = font
                    cell.fill = fill
                ws.cell(run_start, col_idx).value = prev_val
            if idx < len(row_values):
                run_start, prev_val = curr_row, curr_val


def _configure_landscape_print(ws, repeat_rows="1:5"):
    ws.views.sheetView[0].showGridLines = True
    ws.page_setup.orientation = ws.ORIENTATION_LANDSCAPE
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.page_margins.left = 0.35
    ws.page_margins.right = 0.35
    ws.page_margins.top = 0.4
    ws.page_margins.bottom = 0.4
    if repeat_rows:
        ws.print_title_rows = repeat_rows


# ---------------------------------------------------------------------------
# Single-submission exports
# ---------------------------------------------------------------------------

def excel_response(submission):
    if getattr(submission.template, "template_kind", "") == ChecklistTemplate.TemplateKind.INVERTER_MATRIX:
        from .inverter_matrix import build_inverter_daily_workbook_bytes

        data = build_inverter_daily_workbook_bytes(submission)
        response = HttpResponse(data, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        response["Content-Disposition"] = (
            f'attachment; filename="{submission.site.name.replace(" ", "_")}_Inverter_{submission.checklist_date}.xlsx"'
        )
        return response

    template_path = Path(__file__).resolve().parents[2] / "Trafo_Checklist_Nov_2026_Populated.xlsx"
    use_trafo_sheet = template_path.exists() and "trafo" in submission.template.name.lower()
    workbook = load_workbook(template_path) if use_trafo_sheet else None
    if workbook is None:
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = _unique_sheet_title(set(), submission.template.name)

        HDR_FILL = PatternFill("solid", fgColor="123B32")
        HDR_FONT = Font(bold=True, color="FFFFFF", size=9)
        BODY_FONT = Font(size=9)
        BOLD_FONT = Font(bold=True, size=9)
        EVEN_FILL = PatternFill("solid", fgColor="F1F5F3")
        THIN = Side(style="thin", color="CBD5D1")
        BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
        LEFT = Alignment(horizontal="left", vertical="center", wrap_text=True)
        CENTER = Alignment(horizontal="center", vertical="center", wrap_text=True)

        items = list(submission.template.items.filter(active=True).order_by("position", "checkpoint_no"))
        has_sub = any(" — " in (it.section or "") for it in items)

        sheet["A1"] = f"Document No. {submission.template.document_number}" if submission.template.document_number else submission.template.name
        sheet["A1"].font = BOLD_FONT
        sheet["D1"] = site_label_with_snapshot(submission.site)
        sheet["D1"].font = BOLD_FONT
        sheet["A2"] = f"Equipment Name : {_equipment_label(submission) or '—'}"
        sheet["A2"].font = BOLD_FONT
        sheet["D2"] = f"Date : {submission.checklist_date:%d %b %Y}   |   Approved By :"
        sheet["D2"].font = BOLD_FONT

        headers = ["Section"] + (["Panel / Sub-section"] if has_sub else []) + [
            "Check point no.", "Job Description", "Standard", "Method/Tool", "Frequency", "Reading / Status", "Comment"
        ]
        for ci, label in enumerate(headers, start=1):
            c = sheet.cell(4, ci, label)
            c.fill = HDR_FILL
            c.font = HDR_FONT
            c.alignment = CENTER
            c.border = BORDER
        sheet.row_dimensions[4].height = 24

        answer_by_item = {a.item_id: a for a in submission.answers.select_related("item")}
        prev_sec = None
        prev_sub = None
        row_idx = 5
        for item in items:
            ans = answer_by_item.get(item.id)
            val = ans.value if ans else ""
            com = ans.comment if ans else ""
            sec, sub = _split_section(item.section)
            sec_disp = sec if sec != prev_sec else ""
            sub_disp = sub if (sub != prev_sub or sec != prev_sec) else ""
            prev_sec = sec
            prev_sub = sub

            row_vals = ([sec_disp, sub_disp] if has_sub else [sec_disp]) + [
                item.checkpoint_no, item.description, item.standard or "—", item.method or "—", item.frequency or "Daily", val, com
            ]
            row_fill = EVEN_FILL if row_idx % 2 == 0 else PatternFill()
            val_col = len(row_vals) - 1
            for ci, v in enumerate(row_vals, start=1):
                cell = sheet.cell(row_idx, ci, v)
                cell.font = BODY_FONT
                cell.border = BORDER
                cell.alignment = CENTER if ci in ((3,) if has_sub else (2,)) or ci == val_col else LEFT
                cell.fill = (_status_fill(v) if ci == val_col else None) or row_fill
            _attach_row_dropdown(sheet, item, row_idx, val_col, val_col)
            row_idx += 1

        choice_summary = summarize_submission_choices(submission)
        row_idx += 1
        if choice_summary:
            summary_txt = "   |   ".join(f"{opt['label']}: {opt['count']}" for opt in choice_summary["option_counts"])
            if choice_summary["non_operational_labels"]:
                summary_txt += f"   (Non-Operational: {', '.join(choice_summary['non_operational_labels'])})"
            sheet.cell(row_idx, 1, "Status Summary:").font = BOLD_FONT
            sheet.cell(row_idx, 2, summary_txt).font = BODY_FONT
            row_idx += 1
        sheet.cell(row_idx, 1, "Remarks:").font = BOLD_FONT
        sheet.cell(row_idx, 2, submission.remarks or "—").font = BODY_FONT
        row_idx += 1
        sheet.cell(row_idx, 1, "Legends:").font = BOLD_FONT
        sheet.cell(row_idx, 2, "IF OK : YES   |   IF NOT OK : NO   |   D - Daily   |   W - Weekly").font = BODY_FONT
        row_idx += 1
        sheet.cell(row_idx, 1, "Checked & done by:").font = BOLD_FONT
        sheet.cell(row_idx, 2, submission.signer_name or submission.submitted_by.get_full_name() or submission.submitted_by.username).font = BODY_FONT
        sheet.cell(row_idx, 4, f"Submitted at: {submission.submitted_at:%Y-%m-%d %H:%M %Z}").font = BODY_FONT
        row_idx += 1
        sheet.cell(row_idx, 1, "Note:").font = BOLD_FONT
        sheet.cell(row_idx, 2, "If found abnormal inform Maintenance Department.").font = BODY_FONT

        widths = [18, 18, 10, 42, 34, 14, 11, 16, 26] if has_sub else [20, 10, 42, 34, 14, 11, 16, 26]
        for ci, w in enumerate(widths, start=1):
            sheet.column_dimensions[get_column_letter(ci)].width = w
    else:
        sheet = workbook["spv"] if "spv" in workbook.sheetnames else workbook.active
        # Remove populated sample daily values; exports contain only live submitted data.
        for row in range(7, sheet.max_row + 1):
            for column in range(8, sheet.max_column + 1):
                cell = sheet.cell(row, column)
                if cell.__class__.__name__ != "MergedCell":
                    cell.value = None
        day_column = 8 + submission.checklist_date.day - 1
        sheet["C3"] = f"Document No. {submission.template.document_number}"
        sheet["E3"] = submission.site.company or submission.template.company
        sheet["H4"] = f"Equipment Name: {_equipment_label(submission)}"
        sheet["H5"] = f"Month - {submission.checklist_date:%b-%Y}"
        for day in range(1, 32):
            sheet.cell(6, 7 + day, day)
        answer_by_item = {a.item_id: a for a in submission.answers.select_related("item")}
        items = list(submission.template.items.filter(active=True).order_by("position", "checkpoint_no"))
        for item in items:
            row = item.position + 6
            answer = answer_by_item.get(item.id)
            if answer and row <= sheet.max_row:
                cell = sheet.cell(row, day_column, answer.value)
                cell.comment = None
        sheet["B35"] = f"Remarks: {submission.remarks}"
        sheet["C3"].comment = None
        sheet["B36"] = f"Submitted by: {submission.signer_name or submission.submitted_by.get_full_name() or submission.submitted_by.username}"
        sheet["E36"] = f"Submitted at: {submission.submitted_at.strftime('%Y-%m-%d %H:%M %Z')}"

    # Keep comments and remarks visible without relying on space in the imported workbook layout.
    review = workbook.create_sheet("Submission review")
    review.append(["Checkpoint", "Observation", "Reading / choice", "Comment"])
    for answer in submission.answers.select_related("item").order_by("item__position", "item__checkpoint_no"):
        review.append([answer.item.checkpoint_no, answer.item.description, _format_checklist_value(answer.value, answer.item), answer.comment])
    review.append([])
    review.append(["Overall remarks", submission.remarks])
    review.append(["Submitted by", submission.signer_name or submission.submitted_by.get_full_name() or submission.submitted_by.username])
    review.append(["Submitted at", submission.submitted_at.strftime("%Y-%m-%d %H:%M %Z")])

    output = BytesIO()
    workbook.save(output)
    response = HttpResponse(output.getvalue(), content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    response["Content-Disposition"] = f'attachment; filename="{submission.site.name.replace(" ", "_")}_{submission.checklist_date}.xlsx"'
    return response


def pdf_response(submission):
    output = BytesIO()
    doc = SimpleDocTemplate(output, pagesize=landscape(A4), rightMargin=28, leftMargin=28, topMargin=28, bottomMargin=28)
    styles = getSampleStyleSheet()
    story = [Paragraph("O and M Checklist Tracker", styles["Title"]), Spacer(1, 8)]
    story.append(Paragraph(f"{site_label_with_snapshot(submission.site)} — {submission.checklist_date:%d %B %Y}", styles["Heading2"]))
    doc_part = f"Doc No.: {submission.template.document_number} | " if submission.template.document_number else ""
    story.append(Paragraph(f"{doc_part}Equipment: {_equipment_label(submission)} | Submitted by: {submission.signer_name or submission.submitted_by.username} | Submitted: {submission.submitted_at:%H:%M IST}", styles["Normal"]))
    choice_summary = summarize_submission_choices(submission)
    if choice_summary:
        parts = "  |  ".join(f"{opt['label']}: {opt['count']}" for opt in choice_summary["option_counts"])
        non_op_note = f"  —  Non-Operational: {', '.join(choice_summary['non_operational_labels'])}" if choice_summary["non_operational_labels"] else ""
        story.append(Spacer(1, 6))
        story.append(Paragraph(f"<b>Status Summary ({choice_summary['total_items']} total):</b> {parts}{non_op_note}", styles["Normal"]))
    story.append(Spacer(1, 12))
    data = [["#", "Section", "Observation", "Standard", "Reading / Status", "Comment"]]
    for answer in submission.answers.select_related("item").order_by("item__position"):
        item = answer.item
        formatted_val = _format_pdf_status(_format_checklist_value(answer.value, item))
        data.append([str(item.checkpoint_no), item.section, Paragraph(item.description, styles["BodyText"]), Paragraph(item.standard or "—", styles["BodyText"]), formatted_val, Paragraph(answer.comment or "—", styles["BodyText"])])
    table = Table(data, colWidths=[28, 90, 220, 170, 100, 150], repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#123b32")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 8),
        ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#cbd5d1")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f1f5f3")]),
        ("PADDING", (0, 0), (-1, -1), 5),
    ]))
    story.extend([
        table,
        Spacer(1, 10),
        Paragraph(f"<b>Remarks:</b> {submission.remarks or '—'}", styles["Normal"]),
        Spacer(1, 6),
        Paragraph(
            f"<b>Legends:</b> IF OK : YES  |  IF NOT OK : NO  |  D - Daily  |  W - Weekly  &nbsp;&nbsp;·&nbsp;&nbsp; "
            f"<b>Checked &amp; done by:</b> {submission.signer_name or submission.submitted_by.get_full_name() or submission.submitted_by.username}  &nbsp;&nbsp;·&nbsp;&nbsp; "
            f"<b>Verify by:</b> ____________  &nbsp;&nbsp;·&nbsp;&nbsp; "
            f"<b>Note:</b> If Found abnormal inform Maintenance Department.",
            styles["Normal"],
        ),
    ])
    doc.build(story)
    response = HttpResponse(output.getvalue(), content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{submission.site.name.replace(" ", "_")}_{submission.checklist_date}.pdf"'
    return response


# ---------------------------------------------------------------------------
# Multi-day (monthly / date-range) exports
# ---------------------------------------------------------------------------

def _period_label(start_date, end_date):
    if start_date.year == end_date.year and start_date.month == end_date.month and start_date.day == 1:
        import calendar
        last_day = calendar.monthrange(start_date.year, start_date.month)[1]
        if end_date.day == last_day:
            return f"Month - {start_date:%b-%Y}"
    return f"{start_date:%d %b %Y} to {end_date:%d %b %Y}"


def _build_range_excel(submissions, site, start_date, end_date, *, version_label: str = ""):
    """
    Build a full-month / date-range Excel workbook in O&M matrix format:
      • Top block: Document No., Company, Equipment Name, Month/Period
      • Table header: Section, (Panel/Sub-section), Check point no., Job Description,
        Standard, Method/Tool, Frequency, and 1 column per calendar day (1..30/31)
      • Footer: Remarks, Legends (IF OK/NOT OK, D-Daily, W-Weekly), Signature, Note
      • Extra sheet: Comments & Remarks log across the month
    """
    total_days = (end_date - start_date).days + 1
    days = [start_date + timedelta(days=i) for i in range(total_days)]
    multi_month = (start_date.year, start_date.month) != (end_date.year, end_date.month)
    period_str = _period_label(start_date, end_date)

    # Group submissions by (site_id, template_id) so both single-site and all-sites exports work cleanly
    grouped = {}
    for sub in submissions:
        grouped.setdefault((sub.site_id, sub.template_id), []).append(sub)

    wb = Workbook()
    wb.remove(wb.active)
    used_titles = set()

    if not grouped:
        ws = wb.create_sheet("No Data")
        ws["A1"] = f"No submissions found for {site.name if site else 'selected sites'} ({period_str})."
        output = BytesIO()
        wb.save(output)
        return output.getvalue()

    HDR_FILL = PatternFill("solid", fgColor="123B32")
    SUB_HDR_FILL = PatternFill("solid", fgColor="1B4D42")
    BANNER_FILL = PatternFill("solid", fgColor="F4F7F5")
    SEC_FILL = PatternFill("solid", fgColor="EEF4F0")
    HDR_FONT = Font(bold=True, color="FFFFFF", size=9)
    TITLE_FONT = Font(bold=True, color="FFFFFF", size=11)
    META_FONT = Font(bold=True, size=9, color="19352F")
    BODY_FONT = Font(size=9, color="19352F")
    SMALL_BOLD = Font(bold=True, size=8.5, color="123B32")
    SEC_FONT = Font(bold=True, size=9, color="123B32")
    CENTER = Alignment(horizontal="center", vertical="center", wrap_text=True)
    LEFT = Alignment(horizontal="left", vertical="center", wrap_text=True)
    EVEN_FILL = PatternFill("solid", fgColor="F8FAF9")

    comments_rows = []

    for (_site_id, _tmpl_id), subs in grouped.items():
        subs = sorted(subs, key=lambda s: s.checklist_date)
        first_sub = subs[0]
        sub_site = first_sub.site
        template = first_sub.template
        if getattr(template, "template_kind", "") == ChecklistTemplate.TemplateKind.INVERTER_MATRIX:
            from .inverter_matrix import append_inverter_monthly_sheets

            append_inverter_monthly_sheets(
                wb,
                used_titles,
                subs,
                site,
                days,
                multi_group=(site is None),
                version_label=version_label,
            )
            continue
        items = list(template.items.filter(active=True).order_by("position", "checkpoint_no"))
        has_sub = any(" — " in (it.section or "") for it in items)

        raw_title = f"{sub_site.name[:12]} - {template.name}" if site is None else template.name
        ws = wb.create_sheet(title=_unique_sheet_title(used_titles, raw_title))

        meta_cols = (
            ["Section", "Panel / Sub-section", "Check point no.", "Job Description", "Standard", "Method/Tool", "Frequency"]
            if has_sub
            else ["Section", "Check point no.", "Job Description", "Standard", "Method/Tool", "Frequency"]
        )
        n_meta = len(meta_cols)
        last_col = n_meta + len(days)
        equip = _equipment_label(first_sub) or "—"
        comp = sub_site.company or template.company or sub_site.name
        doc_no = template.document_number or "—"

        col_widths = [18, 18, 9, 42, 34, 14, 10] if has_sub else [20, 9, 44, 34, 14, 10]
        for ci, w in enumerate(col_widths, start=1):
            ws.column_dimensions[get_column_letter(ci)].width = w

        # --- Top Metadata Banner (Rows 1–3, boxed cleanly across 1..last_col) ---
        ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=last_col)
        ver_tag = f" ({version_label})" if version_label else ""
        t_cell = ws.cell(1, 1, f"O&M MONTHLY CHECKLIST — {template.name.upper()}{ver_tag.upper()}")
        t_cell.font = TITLE_FONT
        t_cell.fill = HDR_FILL
        t_cell.alignment = CENTER
        for c in range(1, last_col + 1):
            ws.cell(1, c).fill = HDR_FILL
        ws.row_dimensions[1].height = 28

        mid_end = max(n_meta, 5)
        right_start = min(mid_end + 1, last_col)
        left_end = 3 if n_meta >= 5 else 2

        for r_num, blocks in (
            (2, [(1, left_end, f"Document No. : {doc_no}"), (left_end + 1, mid_end, f"Company : {comp}"), (right_start, last_col, f"Site : {site_label_with_snapshot(sub_site)}")]),
            (3, [(1, left_end, f"Period : {period_str}"), (left_end + 1, mid_end, f"Equipment Name : {equip}"), (right_start, last_col, "Approved By :")]),
        ):
            ws.row_dimensions[r_num].height = 22
            for b_start, b_end, text in blocks:
                if b_start > b_end:
                    continue
                if b_end > b_start:
                    ws.merge_cells(start_row=r_num, start_column=b_start, end_row=r_num, end_column=b_end)
                cell = ws.cell(r_num, b_start, text)
                cell.font = SMALL_BOLD
                cell.alignment = LEFT
                for c in range(b_start, b_end + 1):
                    ws.cell(r_num, c).fill = BANNER_FILL
        _apply_box_border(ws, 1, 1, 3, last_col, outer_side=_MED_BRAND, inner_side=_THIN_GRID)

        # --- Table Header (Rows 4 & 5) ---
        for ci, label in enumerate(meta_cols, start=1):
            ws.merge_cells(start_row=4, start_column=ci, end_row=5, end_column=ci)
            cell = ws.cell(4, ci, label)
            cell.fill = HDR_FILL
            cell.font = HDR_FONT
            cell.alignment = CENTER
            ws.cell(5, ci).fill = HDR_FILL

        ws.merge_cells(start_row=4, start_column=n_meta + 1, end_row=4, end_column=last_col)
        m_cell = ws.cell(4, n_meta + 1, period_str)
        m_cell.fill = HDR_FILL
        m_cell.font = HDR_FONT
        m_cell.alignment = CENTER
        for ci in range(n_meta + 1, last_col + 1):
            ws.cell(4, ci).fill = HDR_FILL

        for di, day in enumerate(days):
            ci = n_meta + 1 + di
            day_label = f"{day:%b}-{day.day}"
            d_cell = ws.cell(5, ci, day_label)
            d_cell.fill = SUB_HDR_FILL
            d_cell.font = HDR_FONT
            d_cell.alignment = CENTER
            ws.column_dimensions[get_column_letter(ci)].width = 9

        ws.row_dimensions[4].height = 22
        ws.row_dimensions[5].height = 22
        _apply_box_border(ws, 4, 1, 5, last_col, outer_side=_MED_BRAND, inner_side=_THIN_GRID)

        # Build lookup: day -> {item_id -> answer}
        day_answers = {}
        submitters = []
        seen_submitters = set()
        for sub in subs:
            signer = sub.signer_name or sub.submitted_by.get_full_name() or sub.submitted_by.username
            if signer and signer not in seen_submitters:
                seen_submitters.add(signer)
                submitters.append(signer)

            ans_list = list(sub.answers.select_related("item").all())
            day_answers[sub.checklist_date] = {a.item_id: a for a in ans_list}
            if sub.remarks:
                comments_rows.append({
                    "date": sub.checklist_date,
                    "site": sub_site.name,
                    "template": template.name,
                    "type": "Overall remark",
                    "checkpoint": "",
                    "observation": "",
                    "text": sub.remarks,
                    "by": signer,
                })
            for a in ans_list:
                if a.comment:
                    comments_rows.append({
                        "date": sub.checklist_date,
                        "site": sub_site.name,
                        "template": template.name,
                        "type": "Item comment",
                        "checkpoint": a.item.checkpoint_no,
                        "observation": a.item.description,
                        "text": a.comment,
                        "by": signer,
                    })

        # --- Data Rows ---
        data_start_row = 6
        row_idx = data_start_row
        has_choices = False
        sec_runs = []
        sub_runs = []
        desc_col = 4 if has_sub else 3
        std_col = 5 if has_sub else 4
        cp_col = 3 if has_sub else 2
        freq_col = n_meta

        for item in items:
            if item.answer_type == "choices":
                has_choices = True
            row_fill = EVEN_FILL if row_idx % 2 == 0 else PatternFill()
            sec, sub_sec = _split_section(item.section)
            sec_runs.append((row_idx, sec))
            if has_sub:
                sub_runs.append((row_idx, sub_sec))

            meta_vals = (
                [sec, sub_sec, item.checkpoint_no, item.description, item.standard or "—", item.method or "—", item.frequency or "Daily"]
                if has_sub
                else [sec, item.checkpoint_no, item.description, item.standard or "—", item.method or "—", item.frequency or "Daily"]
            )

            for ci, val in enumerate(meta_vals, start=1):
                cell = ws.cell(row_idx, ci, val)
                cell.font = META_FONT if ci == desc_col else BODY_FONT
                cell.alignment = CENTER if ci in (1, cp_col, freq_col) or (has_sub and ci == 2) else LEFT
                cell.border = _GRID_BORDER
                cell.fill = row_fill

            for di, day in enumerate(days):
                ci = n_meta + 1 + di
                ans = day_answers.get(day, {}).get(item.id)
                raw_val = (ans.value or "").strip() if ans else ""
                val = _format_checklist_value(raw_val, item) if raw_val else ""
                cell = ws.cell(row_idx, ci, val)
                cell.alignment = CENTER
                cell.border = _GRID_BORDER
                cell.font = BODY_FONT
                is_exceeded = (
                    check_numeric_standard(raw_val, item.standard)[0]
                    if item.answer_type == "number" and raw_val
                    else False
                )
                cell.fill = (
                    _status_fill(val)
                    or (PatternFill("solid", fgColor="FEF3C7") if is_exceeded else None)
                    or row_fill
                )
                if has_choices and val and len(val) > 8:
                    ws.column_dimensions[get_column_letter(ci)].width = max(
                        ws.column_dimensions[get_column_letter(ci)].width or 7, 14
                    )

            ws.row_dimensions[row_idx].height = _estimate_row_height([
                (item.description, col_widths[desc_col - 1]),
                (item.standard, col_widths[std_col - 1]),
                (sec, col_widths[0]),
            ])
            _attach_row_dropdown(ws, item, row_idx, n_meta + 1, last_col)
            row_idx += 1

        data_end_row = row_idx - 1
        if data_end_row >= data_start_row:
            _merge_vertical_runs(ws, 1, sec_runs, SEC_FONT, SEC_FILL)
            if has_sub:
                _merge_vertical_runs(ws, 2, sub_runs, SEC_FONT, SEC_FILL)

        # --- Dynamic Daily Option Counts (only for Inverter checklists, e.g. inv3) ---
        show_choice_counts = has_choices and supports_choice_summary(template)
        if show_choice_counts:
            day_summaries = {sub.checklist_date: summarize_submission_choices(sub) for sub in subs}
            ordered_labels = []
            label_kind = {}
            for summ in day_summaries.values():
                if not summ:
                    continue
                for opt in summ["option_counts"]:
                    if opt["label"] not in label_kind:
                        label_kind[opt["label"]] = opt["kind"]
                        ordered_labels.append(opt["label"])

            for opt_label in ordered_labels:
                kind = label_kind[opt_label]
                row_tint = (
                    PatternFill("solid", fgColor="FEE2E2") if kind == "fault"
                    else PatternFill("solid", fgColor="FEF3C7") if kind == "spare"
                    else PatternFill("solid", fgColor="E8F5EF") if kind == "ok"
                    else EVEN_FILL
                )
                for ci in range(1, n_meta + 1):
                    c = ws.cell(row_idx, ci, f"{opt_label} Count" if ci == desc_col else "")
                    c.font = SMALL_BOLD
                    c.alignment = LEFT
                    c.border = _GRID_BORDER
                    c.fill = row_tint
                for di, day in enumerate(days):
                    ci = n_meta + 1 + di
                    summ = day_summaries.get(day)
                    cnt = ""
                    if summ:
                        cnt = next((o["count"] for o in summ["option_counts"] if o["label"] == opt_label), 0)
                    c = ws.cell(row_idx, ci, cnt)
                    c.font = SMALL_BOLD
                    c.alignment = CENTER
                    c.border = _GRID_BORDER
                    c.fill = row_tint
                ws.row_dimensions[row_idx].height = 22
                row_idx += 1

        table_bottom_row = row_idx - 1
        if table_bottom_row >= data_start_row:
            _apply_box_border(ws, data_start_row, 1, table_bottom_row, last_col, outer_side=_MED_BRAND, inner_side=_THIN_GRID)
            # Emphasize outer right/left border of metadata block vs daily grid
            for r in range(4, table_bottom_row + 1):
                c_meta = ws.cell(r, n_meta)
                b = c_meta.border
                c_meta.border = Border(left=b.left, right=_MED_BRAND, top=b.top, bottom=b.bottom)
            # Separate daily summary count rows from checkpoint rows with a medium green line
            if show_choice_counts and table_bottom_row > data_end_row:
                for c in range(1, last_col + 1):
                    cell = ws.cell(data_end_row + 1, c)
                    b = cell.border
                    cell.border = Border(left=b.left, right=b.right, top=_MED_BRAND, bottom=b.bottom)

        # --- Footer Box: Remarks, Legends, Signature, Note ---
        sheet_has_comments = any(
            c["site"] == sub_site.name and c["template"] == template.name for c in comments_rows
        )
        row_idx += 1
        footer_start = row_idx
        footer_rows = [
            ("Remarks :", "See 'Comments & Remarks' sheet for daily remarks and item comments." if sheet_has_comments else "No abnormalities / remarks recorded."),
            ("Legends :", "IF OK : YES   |   IF NOT OK : NO   |   D - Daily   |   W - Weekly"),
            ("Signature :", f"Checked & done by: {', '.join(submitters) or '—'}     |     Verify by: ______________________"),
            ("Note :", "If Found abnormal inform Maintenance Department."),
        ]
        for label_txt, val_txt in footer_rows:
            ws.merge_cells(start_row=row_idx, start_column=1, end_row=row_idx, end_column=2)
            ws.merge_cells(start_row=row_idx, start_column=3, end_row=row_idx, end_column=last_col)
            lcell = ws.cell(row_idx, 1, label_txt)
            lcell.font = SMALL_BOLD
            lcell.alignment = LEFT
            vcell = ws.cell(row_idx, 3, val_txt)
            vcell.font = BODY_FONT
            vcell.alignment = LEFT
            for c in (1, 2):
                ws.cell(row_idx, c).fill = SEC_FILL
            for c in range(3, last_col + 1):
                ws.cell(row_idx, c).fill = PatternFill("solid", fgColor="FFFFFF")
            ws.row_dimensions[row_idx].height = 22
            row_idx += 1
        _apply_box_border(ws, footer_start, 1, row_idx - 1, last_col, outer_side=_MED_BRAND, inner_side=_THIN_GRID)

        ws.freeze_panes = f"{get_column_letter(n_meta + 1)}6"
        _configure_landscape_print(ws, repeat_rows="1:5")

    # --- Issues & Observations Register sheet (daily faults, exceeded values & comments) ---
    issues_rows = collect_issues_register_rows(submissions)
    iws = wb.create_sheet(_unique_sheet_title(used_titles, "Issues & Observations Register"))
    i_hdr = [
        "Date",
        "Site",
        "Checklist",
        "Issue / Entry Type",
        "Checkpoint #",
        "Observation",
        "Reading / Value",
        "Standard",
        "Comment / Remark",
        "Submitted by",
    ]
    for ci, h in enumerate(i_hdr, start=1):
        cell = iws.cell(1, ci, h)
        cell.fill = HDR_FILL
        cell.font = HDR_FONT
        cell.alignment = CENTER
        cell.border = _GRID_BORDER
    iws.row_dimensions[1].height = 24

    FAULT_FILL = PatternFill("solid", fgColor="FEE2E2")
    WARN_FILL = PatternFill("solid", fgColor="FEF3C7")
    NOTE_FILL = PatternFill("solid", fgColor="FFFBEB")

    if issues_rows:
        for ri, row in enumerate(issues_rows, start=2):
            vals = [
                row["date"].strftime("%d %b %Y"),
                row["site"],
                row["template"],
                row["issue_type"],
                row["checkpoint"],
                row["observation"],
                row["value"],
                row["standard"],
                row["comment"] or row["exceed_reason"] or "—",
                row["by"],
            ]
            row_tint = (
                FAULT_FILL if row["severity"] == "fault"
                else WARN_FILL if row["severity"] == "warn"
                else NOTE_FILL
            )
            for ci, v in enumerate(vals, start=1):
                cell = iws.cell(ri, ci, v)
                cell.font = SMALL_BOLD if ci == 4 else BODY_FONT
                cell.alignment = CENTER if ci in (1, 5, 7) else LEFT
                cell.border = _GRID_BORDER
                cell.fill = row_tint
            iws.row_dimensions[ri].height = _estimate_row_height([
                (row["observation"], 32),
                (row["comment"] or row["exceed_reason"], 40),
            ])
        _apply_box_border(iws, 1, 1, len(issues_rows) + 1, len(i_hdr), outer_side=_MED_BRAND, inner_side=_THIN_GRID)
    else:
        iws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=len(i_hdr))
        empty_cell = iws.cell(2, 1, "No non-operational items, abnormal checks, exceeded readings, or comments recorded in this period.")
        empty_cell.font = BODY_FONT
        empty_cell.alignment = CENTER
        empty_cell.fill = PatternFill("solid", fgColor="E8F5EF")
        iws.row_dimensions[2].height = 24
        _apply_box_border(iws, 1, 1, 2, len(i_hdr), outer_side=_MED_BRAND, inner_side=_THIN_GRID)

    for col, width in zip(["A", "B", "C", "D", "E", "F", "G", "H", "I", "J"], [13, 18, 22, 19, 12, 34, 15, 22, 42, 18]):
        iws.column_dimensions[col].width = width
    iws.freeze_panes = "A2"
    _configure_landscape_print(iws, repeat_rows="1:1")

    # --- Comments & Remarks sheet ---
    if comments_rows:
        cws = wb.create_sheet(_unique_sheet_title(used_titles, "Comments & Remarks"))
        hdr = ["Date", "Site", "Checklist", "Type", "Checkpoint #", "Observation", "Comment / Remark", "Submitted by"]
        for ci, h in enumerate(hdr, start=1):
            cell = cws.cell(1, ci, h)
            cell.fill = HDR_FILL
            cell.font = HDR_FONT
            cell.alignment = CENTER
            cell.border = _GRID_BORDER
        cws.row_dimensions[1].height = 24
        for ri, row in enumerate(sorted(comments_rows, key=lambda r: (r["date"], r["site"])), start=2):
            vals = [row["date"].strftime("%d %b %Y"), row["site"], row["template"], row["type"], row["checkpoint"], row["observation"], row["text"], row["by"]]
            fill = EVEN_FILL if ri % 2 == 0 else PatternFill()
            for ci, v in enumerate(vals, start=1):
                cell = cws.cell(ri, ci, v)
                cell.font = BODY_FONT
                cell.alignment = CENTER if ci in (1, 5) else LEFT
                cell.border = _GRID_BORDER
                cell.fill = fill
            cws.row_dimensions[ri].height = _estimate_row_height([(row["observation"], 34), (row["text"], 48)])
        _apply_box_border(cws, 1, 1, len(comments_rows) + 1, 8, outer_side=_MED_BRAND, inner_side=_THIN_GRID)
        for col, width in zip(["A", "B", "C", "D", "E", "F", "G", "H"], [14, 20, 24, 15, 13, 36, 50, 20]):
            cws.column_dimensions[col].width = width
        cws.freeze_panes = "A2"
        _configure_landscape_print(cws, repeat_rows="1:1")

    output = BytesIO()
    wb.save(output)
    return output.getvalue()


def _build_range_pdf(submissions, site, start_date, end_date, *, version_label: str = ""):
    """
    Build a Full-Month View landscape A4 PDF where days appear across columns
    (split cleanly into <=16-day chunks when the range exceeds 16 days so every
    reading remains crisp and legible), followed by Legends, Signatures, and a
    Daily Remarks & Comments log.
    """
    output = BytesIO()
    doc = SimpleDocTemplate(output, pagesize=landscape(A4), rightMargin=20, leftMargin=20, topMargin=20, bottomMargin=20)
    styles = getSampleStyleSheet()
    cell_style = ParagraphStyle("MatrixCell", parent=styles["BodyText"], fontSize=6.5, leading=8)
    day_cell_style = ParagraphStyle("DayCell", parent=styles["BodyText"], fontSize=6.0, leading=7.5, alignment=1)
    hdr_style = ParagraphStyle("MatrixHdr", parent=styles["BodyText"], fontSize=6.5, leading=8, textColor=colors.white, fontName="Helvetica-Bold")
    day_hdr_style = ParagraphStyle("DayHdr", parent=hdr_style, alignment=1)

    total_days = (end_date - start_date).days + 1
    days = [start_date + timedelta(days=i) for i in range(total_days)]
    multi_month = (start_date.year, start_date.month) != (end_date.year, end_date.month)
    period_str = _period_label(start_date, end_date)

    grouped = {}
    for sub in submissions:
        grouped.setdefault((sub.site_id, sub.template_id), []).append(sub)

    story = []
    if not grouped:
        story.append(Paragraph("O&M Monthly Checklist Report", styles["Title"]))
        story.append(Spacer(1, 10))
        story.append(Paragraph(f"No submissions found for {site.name if site else 'selected sites'} ({period_str}).", styles["Normal"]))
        doc.build(story)
        return output.getvalue()

    MAX_DAYS_PER_TABLE = 11
    day_chunks = [days[i:i + MAX_DAYS_PER_TABLE] for i in range(0, len(days), MAX_DAYS_PER_TABLE)]
    USABLE_WIDTH = 802.0  # landscape A4 (842pt) - 40pt horizontal margins

    for group_idx, ((_site_id, _tmpl_id), subs) in enumerate(grouped.items()):
        if group_idx > 0:
            story.append(PageBreak())

        subs = sorted(subs, key=lambda s: s.checklist_date)
        first_sub = subs[0]
        sub_site = first_sub.site
        template = first_sub.template
        items = list(template.items.order_by("position", "checkpoint_no"))
        equip = _equipment_label(first_sub) or "—"
        comp = sub_site.company or template.company or sub_site.name

        ver_tag = f" ({version_label})" if version_label else ""
        story.append(Paragraph(f"O&amp;M Monthly Checklist — {template.name}{ver_tag}", styles["Heading2"]))
        doc_part = f"Doc No.: {template.document_number}  |  " if template.document_number else ""
        story.append(Paragraph(
            f"<b>Site:</b> {site_label_with_snapshot(sub_site)} ({comp})  |  {doc_part}<b>Equipment:</b> {equip}  |  "
            f"<b>Period:</b> {period_str}  |  <b>Submitted days:</b> {len(subs)}/{len(days)}",
            styles["Normal"],
        ))
        story.append(Spacer(1, 8))

        day_answers = {}
        submitters = []
        seen_submitters = set()
        notes_log = []
        for sub in subs:
            signer = sub.signer_name or sub.submitted_by.get_full_name() or sub.submitted_by.username
            if signer and signer not in seen_submitters:
                seen_submitters.add(signer)
                submitters.append(signer)
            ans_list = list(sub.answers.select_related("item").all())
            day_answers[sub.checklist_date] = {a.item_id: a for a in ans_list}
            if sub.remarks:
                notes_log.append((sub.checklist_date, "Overall remark", sub.remarks, signer))
            for a in ans_list:
                if a.comment:
                    notes_log.append((sub.checklist_date, f"CP {a.item.checkpoint_no}", a.comment, signer))

        for chunk_idx, chunk in enumerate(day_chunks):
            if chunk_idx > 0:
                story.append(Spacer(1, 10))
                story.append(Paragraph(
                    f"<b>Days {chunk[0]:%d %b} – {chunk[-1]:%d %b %Y}</b>",
                    styles["Normal"],
                ))
                story.append(Spacer(1, 4))

            # Allocate column widths cleanly so sequential dates and status words fit without mid-word breaks
            day_col_w = min(44.0, max(38.0, (USABLE_WIDTH - 330.0) / len(chunk)))
            days_total_w = day_col_w * len(chunk)
            meta_budget = USABLE_WIDTH - days_total_w
            cp_w = 20.0
            sec_w = round(meta_budget * 0.20, 1)
            desc_w = round(meta_budget * 0.46, 1)
            std_w = round(meta_budget - cp_w - sec_w - desc_w, 1)

            header_row = [
                Paragraph("#", hdr_style),
                Paragraph("Section", hdr_style),
                Paragraph("Job Description", hdr_style),
                Paragraph("Standard", hdr_style),
            ] + [
                Paragraph(f"{d:%b}-{d.day}", day_hdr_style)
                for d in chunk
            ]
            rows_data = [header_row]
            style_cmds = [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#123b32")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#cbd5d1")),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f4f7f5")]),
                ("PADDING", (0, 0), (-1, -1), 3),
            ]

            prev_sec = None
            for ri, item in enumerate(items, start=1):
                sec_label = item.section if item.section != prev_sec else ""
                prev_sec = item.section
                row = [
                    Paragraph(str(item.checkpoint_no), day_cell_style),
                    Paragraph(sec_label or "", cell_style),
                    Paragraph(item.description, cell_style),
                    Paragraph(item.standard or "—", cell_style),
                ]
                for di, d in enumerate(chunk):
                    ans = day_answers.get(d, {}).get(item.id)
                    raw_val = (ans.value or "").strip() if ans else ""
                    val = _format_pdf_status(_format_checklist_value(raw_val, item))
                    low = val.strip().lower().replace("-", " ")
                    if low in {"no", "not ok", "non operational", "non functional", "fail", "false", "not clean", "dirty", "faulty", "abnormal", "damaged"}:
                        style_cmds.append(("BACKGROUND", (4 + di, ri), (4 + di, ri), colors.HexColor("#fee2e2")))
                    elif low in {"spare", "n/a", "na", "pending"} or "alarm" in low or "fault" in low:
                        style_cmds.append(("BACKGROUND", (4 + di, ri), (4 + di, ri), colors.HexColor("#fef3c7")))
                    row.append(Paragraph(val, day_cell_style))
                rows_data.append(row)

            table = Table(rows_data, colWidths=[cp_w, sec_w, desc_w, std_w] + [day_col_w] * len(chunk), repeatRows=1)
            table.setStyle(TableStyle(style_cmds))
            story.append(table)

        day_non_op = [
            f"{sub.checklist_date:%d %b}: {summ['non_operational_count']} Non-Op"
            for sub in subs
            for summ in [summarize_submission_choices(sub)]
            if summ
        ]
        if day_non_op:
            story.append(Spacer(1, 6))
            story.append(Paragraph(f"<b>Daily Non-Operational Summary:</b> {'  |  '.join(day_non_op)}", cell_style))

        story.append(Spacer(1, 8))
        story.append(Paragraph(
            f"<b>Legends:</b> IF OK : YES  |  IF NOT OK : NO  |  D - Daily  |  W - Weekly  &nbsp;&nbsp;·&nbsp;&nbsp; "
            f"<b>Checked &amp; done by:</b> {', '.join(submitters) or '—'}  &nbsp;&nbsp;·&nbsp;&nbsp; "
            f"<b>Note:</b> If Found abnormal inform Maintenance Department.",
            cell_style,
        ))

        if notes_log:
            story.append(Spacer(1, 8))
            story.append(Paragraph("<b>Daily Remarks &amp; Item Comments</b>", styles["Normal"]))
            story.append(Spacer(1, 4))
            note_rows = [[
                Paragraph("Date", hdr_style),
                Paragraph("Ref", hdr_style),
                Paragraph("Comment / Remark", hdr_style),
                Paragraph("Submitted by", hdr_style),
            ]]
            for d, ref, txt, signer in sorted(notes_log, key=lambda x: x[0]):
                note_rows.append([
                    Paragraph(f"{d:%d %b %Y}", cell_style),
                    Paragraph(ref, cell_style),
                    Paragraph(txt, cell_style),
                    Paragraph(signer, cell_style),
                ])
            nt = Table(note_rows, colWidths=[75, 85, 512, 130], repeatRows=1)
            nt.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#123b32")),
                ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#cbd5d1")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f4f7f5")]),
                ("PADDING", (0, 0), (-1, -1), 4),
            ]))
            story.append(nt)

    doc.build(story)
    return output.getvalue()


def build_monthly_workbook_preview(submissions, site, start_date, end_date):
    """
    Build structured HTML-friendly worksheet previews matching _build_range_excel,
    including every (site, checklist) daily matrix sheet plus 'Issues & Observations Register'
    and 'Comments & Remarks'.
    """
    total_days = max(1, (end_date - start_date).days + 1)
    days = [start_date + timedelta(days=i) for i in range(total_days)]
    multi_month = (start_date.year, start_date.month) != (end_date.year, end_date.month)
    period_str = _period_label(start_date, end_date)

    grouped = {}
    for sub in submissions:
        grouped.setdefault((sub.site_id, sub.template_id), []).append(sub)

    used_titles = set()
    sheets = []
    comments_rows = []

    for idx, ((_site_id, _tmpl_id), subs) in enumerate(grouped.items(), start=1):
        subs = sorted(subs, key=lambda s: s.checklist_date)
        first_sub = subs[0]
        sub_site = first_sub.site
        template = first_sub.template
        items = list(template.items.filter(active=True).order_by("position", "checkpoint_no"))

        raw_title = f"{sub_site.name[:12]} - {template.name}" if site is None else template.name
        title = _unique_sheet_title(used_titles, raw_title)

        day_answers = {}
        for sub in subs:
            signer = sub.signer_name or sub.submitted_by.get_full_name() or sub.submitted_by.username
            ans_list = list(sub.answers.select_related("item").all())
            day_answers[sub.checklist_date] = {a.item_id: a for a in ans_list}
            if sub.remarks:
                comments_rows.append({
                    "date": sub.checklist_date,
                    "site": sub_site.name,
                    "template": template.name,
                    "type": "Overall remark",
                    "checkpoint": "",
                    "observation": "",
                    "text": sub.remarks,
                    "by": signer,
                })
            for a in ans_list:
                if a.comment:
                    comments_rows.append({
                        "date": sub.checklist_date,
                        "site": sub_site.name,
                        "template": template.name,
                        "type": "Item comment",
                        "checkpoint": a.item.checkpoint_no,
                        "observation": a.item.description,
                        "text": a.comment,
                        "by": signer,
                    })

        matrix_rows = []
        has_choices = False
        for item in items:
            if item.answer_type == "choices":
                has_choices = True
            day_cells = []
            for day in days:
                ans = day_answers.get(day, {}).get(item.id)
                raw_val = (ans.value or "").strip() if ans else ""
                val = _format_checklist_value(raw_val, item) if raw_val else ""
                comment = (ans.comment or "").strip() if ans else ""
                kind = ""
                if raw_val:
                    low = raw_val.lower().replace("-", " ")
                    if low in {"yes", "ok", "operational", "pass", "true", "clean", "done", "working", "healthy"}:
                        kind = "ok"
                    elif low in {"no", "not ok", "non operational", "non functional", "fail", "false", "not clean", "dirty", "faulty", "abnormal", "damaged"}:
                        kind = "fault"
                    elif low in {"spare", "n/a", "na", "pending"}:
                        kind = "spare"
                    elif item.answer_type == "number":
                        is_ex, _ = check_numeric_standard(raw_val, item.standard)
                        if is_ex:
                            kind = "warn"
                day_cells.append({"val": val, "kind": kind, "comment": comment})
            matrix_rows.append({
                "section": item.section or "—",
                "checkpoint_no": item.checkpoint_no,
                "description": item.description,
                "standard": item.standard or "—",
                "cells": day_cells,
            })

        choice_summary_rows = []
        if has_choices and supports_choice_summary(template):
            day_summaries = {sub.checklist_date: summarize_submission_choices(sub) for sub in subs}
            ordered_labels = []
            label_kind = {}
            for summ in day_summaries.values():
                if not summ:
                    continue
                for opt in summ["option_counts"]:
                    if opt["label"] not in label_kind:
                        label_kind[opt["label"]] = opt["kind"]
                        ordered_labels.append(opt["label"])
            for opt_label in ordered_labels:
                cells = []
                for day in days:
                    summ = day_summaries.get(day)
                    cnt = ""
                    if summ:
                        cnt = next((o["count"] for o in summ["option_counts"] if o["label"] == opt_label), 0)
                    cells.append(cnt)
                choice_summary_rows.append({
                    "label": f"{opt_label} Count",
                    "kind": label_kind[opt_label],
                    "cells": cells,
                })

        sheets.append({
            "key": f"sheet_{idx}",
            "kind": "matrix",
            "title": title,
            "site_name": sub_site.name,
            "template_name": template.name,
            "doc_no": template.document_number or "—",
            "equipment": _equipment_label(first_sub) or "—",
            "period": period_str,
            "day_headers": [f"{d:%b}-{d.day}" for d in days],
            "rows": matrix_rows,
            "choice_summary_rows": choice_summary_rows,
        })

    issues_rows = collect_issues_register_rows(submissions)
    sheets.append({
        "key": "issues_register",
        "kind": "issues",
        "title": _unique_sheet_title(used_titles, "Issues & Observations Register"),
        "badge_count": len(issues_rows),
        "rows": issues_rows,
    })

    if comments_rows:
        sheets.append({
            "key": "comments_remarks",
            "kind": "comments",
            "title": _unique_sheet_title(used_titles, "Comments & Remarks"),
            "badge_count": len(comments_rows),
            "rows": sorted(comments_rows, key=lambda r: (r["date"], r["site"])),
        })

    return {
        "period": period_str,
        "sheets": sheets,
        "issues_count": len(issues_rows),
    }


def build_range_excel_bytes(
    submissions,
    site,
    start_date,
    end_date,
    *,
    inverter_workbook_only: bool = False,
    template_id: str = "",
    version_label: str = "",
):
    """Return raw XLSX bytes for a single-day or multi-day checklist export."""
    if inverter_workbook_only:
        from .inverter_matrix import build_inverter_monthly_workbook_bytes

        matrix_subs = [
            s for s in submissions
            if getattr(s.template, "template_kind", "") == ChecklistTemplate.TemplateKind.INVERTER_MATRIX
        ]
        return build_inverter_monthly_workbook_bytes(
            matrix_subs, site, start_date, end_date, version_label=version_label
        )

    explicit_healthiness = bool(
        template_id
        and any(
            str(s.template_id) == str(template_id)
            and getattr(s.template, "template_kind", "") == ChecklistTemplate.TemplateKind.HEALTHINESS
            for s in submissions
        )
    )
    has_matrix = any(
        getattr(s.template, "template_kind", "") == ChecklistTemplate.TemplateKind.INVERTER_MATRIX
        for s in submissions
    )
    filtered_subs = (
        [
            s for s in submissions
            if getattr(s.template, "template_kind", "") != ChecklistTemplate.TemplateKind.HEALTHINESS
        ]
        if (has_matrix and not explicit_healthiness)
        else list(submissions)
    )
    if filtered_subs and all(
        getattr(s.template, "template_kind", "") == ChecklistTemplate.TemplateKind.INVERTER_MATRIX
        for s in filtered_subs
    ):
        from .inverter_matrix import build_inverter_monthly_workbook_bytes

        return build_inverter_monthly_workbook_bytes(
            filtered_subs, site, start_date, end_date, version_label=version_label
        )

    return _build_range_excel(filtered_subs, site, start_date, end_date, version_label=version_label)


def range_excel_response(
    submissions,
    site,
    start_date,
    end_date,
    *,
    inverter_workbook_only: bool = False,
    template_id: str = "",
    version_label: str = "",
):
    """Django HttpResponse for a full-month / multi-day Excel export."""
    data = build_range_excel_bytes(
        submissions,
        site,
        start_date,
        end_date,
        inverter_workbook_only=inverter_workbook_only,
        template_id=template_id,
        version_label=version_label,
    )
    site_slug = site.name.replace(" ", "_") if site else "All_Sites"
    prefix = f"{site_slug}_Inverter" if inverter_workbook_only else site_slug
    if version_label:
        prefix = f"{prefix}_{version_label.replace(' ', '_')}"
    if start_date.year == end_date.year and start_date.month == end_date.month and start_date.day == 1:
        label = f"{prefix}_{start_date:%Y-%m}"
    else:
        label = f"{prefix}_{start_date:%Y-%m-%d}_to_{end_date:%Y-%m-%d}"
    response = HttpResponse(data, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    response["Content-Disposition"] = f'attachment; filename="{label}.xlsx"'
    return response


def range_pdf_response(submissions, site, start_date, end_date, *, version_label: str = ""):
    """Django HttpResponse for a full-month / multi-day PDF export."""
    data = _build_range_pdf(submissions, site, start_date, end_date, version_label=version_label)
    site_slug = site.name.replace(" ", "_") if site else "All_Sites"
    prefix = f"{site_slug}_{version_label.replace(' ', '_')}" if version_label else site_slug
    if start_date.year == end_date.year and start_date.month == end_date.month and start_date.day == 1:
        label = f"{prefix}_{start_date:%Y-%m}"
    else:
        label = f"{prefix}_{start_date:%Y-%m-%d}_to_{end_date:%Y-%m-%d}"
    response = HttpResponse(data, content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{label}.pdf"'
    return response
