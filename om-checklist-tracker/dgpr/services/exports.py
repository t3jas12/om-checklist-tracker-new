from copy import copy
from io import BytesIO
import re

from django.http import HttpResponse
from openpyxl import Workbook
from openpyxl.formatting.rule import FormulaRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from checklist.services.exports import site_label_with_snapshot
from .calculations import compute_monthly_dgpr


_THIN = Side(style="thin", color="000000")
_GRID = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)

_YELLOW_FILL = PatternFill("solid", fgColor="FFFF00")
_CLEAR_FILL = PatternFill(fill_type=None)
_DAY_BEST_FILL = PatternFill("solid", fgColor="E2EFDA")
_DAY_WORST_FILL = PatternFill("solid", fgColor="FEE2E2")
_NEGATIVE_FILL = PatternFill("solid", fgColor="FFF2CC")
_DIFF_WARN_FILL = PatternFill("solid", fgColor="FFE699")
_DIFF_WARN_FONT = Font(name="Calibri", bold=True, size=11, color="7F6000")
_DIFF_ALERT_FILL = PatternFill("solid", fgColor="FFC7CE")
_DIFF_ALERT_FONT = Font(name="Calibri", bold=True, size=11, color="9C0006")


def _highlight_daily_best_worst(
    ws, metric_key, data, inverters, dates, inv_start, first_day_col, *, highlight_negative=False
):
    """
    Highlight each day's best (light green) and worst (light red) inverter cell
    via both static fill for filed days and Excel Conditional Formatting rules.
    When highlight_negative=True, non-extreme cells with values < 0 are filled light yellow.
    """
    n_inv = len(inverters)
    if n_inv == 0:
        return
    inv_end = inv_start + n_inv - 1
    for di, d in enumerate(dates):
        col = first_day_col + di
        cl = get_column_letter(col)
        rng = f"{cl}{inv_start}:{cl}{inv_end}"
        col_range = f"{cl}${inv_start}:{cl}${inv_end}"
        if n_inv >= 2:
            ws.conditional_formatting.add(
                rng,
                FormulaRule(
                    formula=[f"AND(ISNUMBER({cl}{inv_start}),COUNT({col_range})>=2,{cl}{inv_start}=MAX({col_range}),MAX({col_range})<>MIN({col_range}))"],
                    stopIfTrue=True,
                    fill=_DAY_BEST_FILL,
                ),
            )
            ws.conditional_formatting.add(
                rng,
                FormulaRule(
                    formula=[f"AND(ISNUMBER({cl}{inv_start}),COUNT({col_range})>=2,{cl}{inv_start}=MIN({col_range}),MAX({col_range})<>MIN({col_range}))"],
                    stopIfTrue=True,
                    fill=_DAY_WORST_FILL,
                ),
            )
        if highlight_negative:
            ws.conditional_formatting.add(
                rng,
                FormulaRule(
                    formula=[f"AND(ISNUMBER({cl}{inv_start}),{cl}{inv_start}<0)"],
                    fill=_NEGATIVE_FILL,
                ),
            )

        day_inv = data["daily"][d]["inverters"]
        numeric = [
            (inv_start + idx, day_inv[inv.id][metric_key])
            for idx, inv in enumerate(inverters)
            if day_inv[inv.id][metric_key] is not None
        ]
        if not numeric:
            continue
        has_distinct_extremes = False
        max_v = max(v for _, v in numeric)
        min_v = min(v for _, v in numeric)
        if len(numeric) >= 2 and abs(max_v - min_v) > 1e-9:
            has_distinct_extremes = True
        for row_idx, val in numeric:
            if has_distinct_extremes and abs(val - max_v) <= 1e-9:
                ws.cell(row_idx, col).fill = _DAY_BEST_FILL
            elif has_distinct_extremes and abs(val - min_v) <= 1e-9:
                ws.cell(row_idx, col).fill = _DAY_WORST_FILL
            elif highlight_negative and val < -1e-12:
                ws.cell(row_idx, col).fill = _NEGATIVE_FILL

_META_HDR_FONT = Font(name="Calibri", bold=True, size=12, color="000000")
_DATE_HDR_FONT = Font(name="Calibri", bold=True, size=11, color="000000")
_BOLD_FONT = Font(name="Calibri", bold=True, size=11, color="000000")
_BODY_FONT = Font(name="Calibri", bold=False, size=11, color="000000")
_INV_NAME_FONT = Font(name="Arial", bold=False, size=10, color="000000")

_CENTER = Alignment(horizontal="center", vertical="center", wrap_text=True)
_LEFT = Alignment(horizontal="left", vertical="center", wrap_text=True)
_RIGHT = Alignment(horizontal="right", vertical="center")
_DATE_NUM_FMT = r"d\-mmm\-yy"


def _apply_grid_borders(ws, min_row, min_col, max_row, max_col):
    for r in range(min_row, max_row + 1):
        for c in range(min_col, max_col + 1):
            ws.cell(r, c).border = _GRID


def _style_meta_headers(ws, row_idx, headers, row_height=30):
    ws.row_dimensions[row_idx].height = row_height
    for offset, h in enumerate(headers):
        col = 1 + offset
        c = ws.cell(row_idx, col, h)
        c.font = _META_HDR_FONT
        c.alignment = _CENTER
        c.border = _GRID
        if col == 2:
            c.fill = _YELLOW_FILL


_CELL_REF_RE = re.compile(
    r"(?:(?:'([^']+)'|([A-Za-z0-9_.\-]+))!)?"
    r"(?<![A-Za-z0-9_])(\$?[A-Z]{1,3})(\$?)(\d+)"
    r"(?::(\$?[A-Z]{1,3})(\$?)(\d+))?"
    r"(?![A-Za-z0-9_(])"
)
_QUOTED_STR_RE = re.compile(r'("[^"]*")')


def _shift_formula_rows(formula: str, owner_title: str, shifted_titles: set[str]) -> str:
    """Increment row indices by +1 for references targeting sheets in shifted_titles."""
    parts = _QUOTED_STR_RE.split(formula)

    def _repl(match):
        quoted_sheet, bare_sheet, col1, d1, row1_str, col2, d2, row2_str = match.groups()
        target = quoted_sheet or bare_sheet
        should_shift = (target in shifted_titles) if target is not None else (owner_title in shifted_titles)
        if not should_shift:
            return match.group(0)
        new_row1 = int(row1_str) + 1
        prefix = f"'{quoted_sheet}'!" if quoted_sheet is not None else (f"{bare_sheet}!" if bare_sheet else "")
        res = f"{prefix}{col1}{d1}{new_row1}"
        if col2 is not None:
            new_row2 = int(row2_str) + 1
            res += f":{col2}{d2}{new_row2}"
        return res

    for idx in range(0, len(parts), 2):
        parts[idx] = _CELL_REF_RE.sub(_repl, parts[idx])
    return "".join(parts)


def _shift_sqref(sqref: str) -> str:
    def _repl(match):
        col_part, dollar_row, row_str = match.groups()
        return f"{col_part}{dollar_row}{int(row_str) + 1}"

    return re.sub(r"(\$?[A-Z]{1,3})(\$?)(\d+)", _repl, str(sqref))


def _prepend_dgpr_row1_titles(wb: Workbook, site_name: str, month_name: str):
    """
    Add a merged Row 1 worksheet title banner across every DGPR sheet (except Summary,
    which already has its A1:H1 merged banner) and shift all formulas & formatting cleanly.
    """
    shifted_titles = {ws.title for ws in wb.worksheets if ws.title != "Summary"}
    if not shifted_titles:
        return

    title_fill = PatternFill("solid", fgColor="1F4E78")
    title_font = Font(name="Calibri", bold=True, size=13, color="FFFFFF")

    for ws in wb.worksheets:
        for r in range(1, ws.max_row + 1):
            for c in range(1, ws.max_column + 1):
                cell = ws.cell(r, c)
                if isinstance(cell.value, str) and cell.value.startswith("="):
                    cell.value = _shift_formula_rows(cell.value, ws.title, shifted_titles)

    for ws in wb.worksheets:
        if ws.title not in shifted_titles:
            continue

        max_row = ws.max_row
        max_col = max(1, ws.max_column)

        cf_entries = list(ws.conditional_formatting)
        ws.conditional_formatting._cf_rules.clear()
        for cf in cf_entries:
            new_sqref = _shift_sqref(cf.sqref)
            for rule in cf.rules:
                if getattr(rule, "formula", None):
                    rule.formula = [
                        _shift_formula_rows(f"={f}", ws.title, shifted_titles).lstrip("=")
                        for f in rule.formula
                    ]
                ws.conditional_formatting.add(new_sqref, rule)

        old_merges = [
            (mr.min_row, mr.min_col, mr.max_row, mr.max_col)
            for mr in list(ws.merged_cells.ranges)
        ]
        for min_r, min_c, max_r, max_c in old_merges:
            ws.unmerge_cells(start_row=min_r, start_column=min_c, end_row=max_r, end_column=max_c)

        for r in range(max_row, 0, -1):
            ws.row_dimensions[r + 1].height = ws.row_dimensions[r].height
            for c in range(1, max_col + 1):
                src = ws.cell(r, c)
                dst = ws.cell(r + 1, c)
                dst.value = src.value
                if src.has_style:
                    dst.font = copy(src.font)
                    dst.fill = copy(src.fill)
                    dst.border = copy(src.border)
                    dst.alignment = copy(src.alignment)
                    dst.number_format = src.number_format

        for min_r, min_c, max_r, max_c in old_merges:
            ws.merge_cells(
                start_row=min_r + 1,
                start_column=min_c,
                end_row=max_r + 1,
                end_column=max_c,
            )

        for c in range(1, max_col + 1):
            rc = ws.cell(1, c)
            rc.value = None
            rc.fill = title_fill
            rc.border = _GRID
        if max_col > 1:
            ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=max_col)
        ws.row_dimensions[1].height = 30
        b_cell = ws.cell(1, 1, f"{ws.title} — {site_name} ({month_name})")
        b_cell.font = title_font
        b_cell.fill = title_fill
        b_cell.alignment = _CENTER

        if ws.freeze_panes:
            m_fp = re.fullmatch(r"([A-Z]+)(\d+)", str(ws.freeze_panes))
            if m_fp:
                ws.freeze_panes = f"{m_fp.group(1)}{int(m_fp.group(2)) + 1}"


def build_dgpr_excel_bytes(site, year, month):
    """
    Build the 8-sheet DGPR Excel workbook matching the reference template:
      1. GENERATION
      2. Difference Vs Average
      3. KWH-KWPDC
      4. Gen Loss Vs Average
      5. Gen. Loss Vs Top Performing Inv
      6. Daily CUF
      7. Summary
      8. Cleaning Register
    All derived values use Excel formulas; revenue columns show 'N/A' when site tariff is blank.
    """
    data = compute_monthly_dgpr(site, year, month)
    inverters = data["inverters"]
    dates = data["all_dates"]
    tariff = data["tariff"]
    n_inv = len(inverters)
    n_days = len(dates)

    # Row geometry for Sheet 1 (GENERATION)
    inv_start = 2
    inv_end = max(inv_start, 1 + n_inv)
    tot_row = 2 + n_inv
    irr_row = 3 + n_inv
    pr_start = 4 + n_inv
    net_row = 4 + 2 * n_inv
    diff_row = 5 + 2 * n_inv
    pr_main_row = 6 + 2 * n_inv

    # Sheet 3 (KWH-KWPDC) special rows
    kwp_avg_row = 2 + n_inv
    kwp_max_row = 3 + n_inv

    wb = Workbook()

    # =========================================================
    # Sheet 1: GENERATION
    # =========================================================
    ws1 = wb.active
    ws1.title = "GENERATION"
    first_day_col = 6  # F
    last_day_col = 5 + n_days
    total_col = 6 + n_days
    first_dl = get_column_letter(first_day_col)
    last_dl = get_column_letter(last_day_col)
    tot_cl = get_column_letter(total_col)

    _style_meta_headers(
        ws1,
        1,
        ["S.R. No.", "Inverter No.", "Inverter Capacity (kW)", "Total Modules (nos)", "DC Capacity (kWp)"],
        row_height=28,
    )
    for di, d in enumerate(dates):
        col = first_day_col + di
        cell = ws1.cell(1, col, d if di == 0 else f"={get_column_letter(col - 1)}1+1")
        cell.number_format = _DATE_NUM_FMT
        cell.font = _DATE_HDR_FONT
        cell.alignment = _CENTER
        cell.border = _GRID
    t_hdr = ws1.cell(1, total_col, "Total")
    t_hdr.font = _DATE_HDR_FONT
    t_hdr.alignment = _CENTER
    t_hdr.border = _GRID

    for idx, inv in enumerate(inverters):
        r = inv_start + idx
        ws1.row_dimensions[r].height = 17
        c_sr = ws1.cell(r, 1, inv.sr_no)
        c_sr.font = _BODY_FONT
        c_sr.alignment = _CENTER

        c_name = ws1.cell(r, 2, inv.name)
        c_name.font = _INV_NAME_FONT
        c_name.alignment = _LEFT

        c_ac = ws1.cell(r, 3, inv.inverter_capacity_kw)
        c_ac.font = _BODY_FONT
        c_ac.alignment = _CENTER

        c_mod = ws1.cell(r, 4, inv.total_modules)
        c_mod.font = _BODY_FONT
        c_mod.alignment = _CENTER

        dc_cell = ws1.cell(r, 5, f"=D{r}*{inv.module_wp_kw}")
        dc_cell.font = _BODY_FONT
        dc_cell.alignment = _CENTER
        dc_cell.number_format = "0.0"

        for di, d in enumerate(dates):
            col = first_day_col + di
            val = data["daily"][d]["inverters"][inv.id]["gen"]
            c = ws1.cell(r, col, val)
            c.font = _BODY_FONT
            c.alignment = _RIGHT
            c.number_format = "0.0"

        tot_c = ws1.cell(r, total_col, f"=SUM({first_dl}{r}:{last_dl}{r})")
        tot_c.font = _BODY_FONT
        tot_c.alignment = _RIGHT
        tot_c.number_format = "0.0"

    # Row tot_row: Totals (A:C blank like reference, D..Total summed via formulas)
    ws1.row_dimensions[tot_row].height = 17
    if n_inv > 0:
        d_tot = ws1.cell(tot_row, 4, f"=SUM(D{inv_start}:D{inv_end})")
        d_tot.font = _BOLD_FONT
        d_tot.alignment = _CENTER
        d_tot.number_format = "0"

        e_tot = ws1.cell(tot_row, 5, f"=SUM(E{inv_start}:E{inv_end})")
        e_tot.font = _BOLD_FONT
        e_tot.alignment = _CENTER
        e_tot.number_format = "0.0"

        for di in range(n_days):
            col = first_day_col + di
            cl = get_column_letter(col)
            c = ws1.cell(
                tot_row,
                col,
                f'=IF(COUNT({cl}{inv_start}:{cl}{inv_end})=0,"",SUM({cl}{inv_start}:{cl}{inv_end}))',
            )
            c.font = _BOLD_FONT
            c.alignment = _RIGHT
            c.number_format = "0.0"

        ct = ws1.cell(tot_row, total_col, f"=SUM({first_dl}{tot_row}:{last_dl}{tot_row})")
        ct.font = _BOLD_FONT
        ct.alignment = _RIGHT
        ct.number_format = "0.0"

    # Helper for merged label rows (Irradiation, PR Inverter i, Net Billed, Net Billed Diff)
    def _setup_merged_row(row_idx, label, bold=False, yellow=False):
        ws1.row_dimensions[row_idx].height = 17
        ws1.merge_cells(start_row=row_idx, start_column=1, end_row=row_idx, end_column=5)
        lbl = ws1.cell(row_idx, 1, label)
        lbl.font = Font(name="Arial", bold=bold, size=10, color="000000")
        lbl.alignment = _CENTER
        if yellow:
            for c_i in range(1, 6):
                ws1.cell(row_idx, c_i).fill = _YELLOW_FILL

    # Row irr_row: Irradiation
    _setup_merged_row(irr_row, "Irradiation", bold=True, yellow=True)
    for di, d in enumerate(dates):
        col = first_day_col + di
        val = data["daily"][d]["irradiation"]
        c = ws1.cell(irr_row, col, val)
        c.font = _BODY_FONT
        c.alignment = _RIGHT
        c.number_format = "0.000"
    ci_tot = ws1.cell(irr_row, total_col, f"=SUM({first_dl}{irr_row}:{last_dl}{irr_row})")
    ci_tot.font = _BOLD_FONT
    ci_tot.alignment = _RIGHT
    ci_tot.number_format = "0.000"

    # PR Inverter 1..N
    for idx, inv in enumerate(inverters):
        pr_r = pr_start + idx
        src_r = inv_start + idx
        _setup_merged_row(pr_r, f"PR {inv.name}", bold=False, yellow=False)
        for di in range(n_days):
            col = first_day_col + di
            cl = get_column_letter(col)
            c = ws1.cell(
                pr_r,
                col,
                f'=IF(OR({cl}${irr_row}="",{cl}${irr_row}=0,{cl}{src_r}=""),"",{cl}{src_r}/($E{src_r}*{cl}${irr_row}))',
            )
            c.font = _BODY_FONT
            c.alignment = _RIGHT
            c.number_format = "0.0%"
        ct = ws1.cell(
            pr_r,
            total_col,
            f'=IF(OR({tot_cl}${irr_row}="",{tot_cl}${irr_row}=0),"",{tot_cl}{src_r}/($E{src_r}*{tot_cl}${irr_row}))',
        )
        ct.font = _BODY_FONT
        ct.alignment = _RIGHT
        ct.number_format = "0.0%"

    # Net Billed row
    _setup_merged_row(net_row, "Net Billed ", bold=True, yellow=True)
    for di, d in enumerate(dates):
        col = first_day_col + di
        val = data["daily"][d]["net_billed"]
        c = ws1.cell(net_row, col, val)
        c.font = _BODY_FONT
        c.alignment = _RIGHT
        c.number_format = "0.0"
    cn_tot = ws1.cell(net_row, total_col, f"=SUM({first_dl}{net_row}:{last_dl}{net_row})")
    cn_tot.font = _BOLD_FONT
    cn_tot.alignment = _RIGHT
    cn_tot.number_format = "0.0"

    # Net Billed Vs Inverter Generation Difference
    _setup_merged_row(diff_row, "Net Billed Vs Inverter Generation Difference", bold=True, yellow=True)
    month_net_sum = 0.0
    month_gen_sum = 0.0
    has_month_net = False
    has_month_gen = False
    for di, d in enumerate(dates):
        col = first_day_col + di
        cl = get_column_letter(col)
        c = ws1.cell(
            diff_row,
            col,
            f'=IF(OR({cl}{tot_row}="",{cl}{tot_row}=0,{cl}{net_row}=""),"",({cl}{net_row}-{cl}{tot_row})/{cl}{tot_row})',
        )
        c.font = _BODY_FONT
        c.alignment = _RIGHT
        c.number_format = "0.0%"

        day_net = data["daily"][d]["net_billed"]
        day_inv_vals = [
            data["daily"][d]["inverters"][inv.id]["gen"]
            for inv in inverters
            if data["daily"][d]["inverters"][inv.id]["gen"] is not None
        ]
        if day_net is not None:
            month_net_sum += float(day_net)
            has_month_net = True
        if day_inv_vals:
            day_gen_total = sum(float(v) for v in day_inv_vals)
            month_gen_sum += day_gen_total
            has_month_gen = True
            if day_net is not None and day_gen_total > 0:
                diff_ratio = (float(day_net) - day_gen_total) / day_gen_total
                if diff_ratio > 0.05 or diff_ratio < -0.10:
                    c.fill = _DIFF_ALERT_FILL
                    c.font = _DIFF_ALERT_FONT
                elif (0.02 < diff_ratio <= 0.05) or (-0.10 <= diff_ratio < -0.08):
                    c.fill = _DIFF_WARN_FILL
                    c.font = _DIFF_WARN_FONT

    cd_tot = ws1.cell(
        diff_row,
        total_col,
        f'=IF(OR({tot_cl}{tot_row}="",{tot_cl}{tot_row}=0),"",({tot_cl}{net_row}-{tot_cl}{tot_row})/{tot_cl}{tot_row})',
    )
    cd_tot.font = _BOLD_FONT
    cd_tot.alignment = _RIGHT
    cd_tot.number_format = "0.0%"
    if has_month_net and has_month_gen and month_gen_sum > 0:
        tot_diff_ratio = (month_net_sum - month_gen_sum) / month_gen_sum
        if tot_diff_ratio > 0.05 or tot_diff_ratio < -0.10:
            cd_tot.fill = _DIFF_ALERT_FILL
            cd_tot.font = _DIFF_ALERT_FONT
        elif (0.02 < tot_diff_ratio <= 0.05) or (-0.10 <= tot_diff_ratio < -0.08):
            cd_tot.fill = _DIFF_WARN_FILL
            cd_tot.font = _DIFF_WARN_FONT

    # Dynamic Excel conditional formatting for Net Billed Vs Inverter Generation Difference
    # Red: > 5% or < -10% (alert); Yellow: (2% to 5%] or [-10% to -8%) (warning)
    diff_cf_range = f"{first_dl}{diff_row}:{tot_cl}{diff_row}"
    ws1.conditional_formatting.add(
        diff_cf_range,
        FormulaRule(
            formula=[f"AND(ISNUMBER({first_dl}{diff_row}),OR({first_dl}{diff_row}>0.05,{first_dl}{diff_row}<-0.1))"],
            stopIfTrue=True,
            fill=_DIFF_ALERT_FILL,
            font=_DIFF_ALERT_FONT,
        ),
    )
    ws1.conditional_formatting.add(
        diff_cf_range,
        FormulaRule(
            formula=[
                f"AND(ISNUMBER({first_dl}{diff_row}),OR(AND({first_dl}{diff_row}>0.02,{first_dl}{diff_row}<=0.05),AND({first_dl}{diff_row}>=-0.1,{first_dl}{diff_row}<-0.08)))"
            ],
            stopIfTrue=True,
            fill=_DIFF_WARN_FILL,
            font=_DIFF_WARN_FONT,
        ),
    )

    # PR Main Meter: Net Billed / (Total DC Capacity * Irradiation)
    _setup_merged_row(pr_main_row, "PR Main Meter", bold=True, yellow=True)
    for di in range(n_days):
        col = first_day_col + di
        cl = get_column_letter(col)
        c = ws1.cell(
            pr_main_row,
            col,
            f'=IF(OR({cl}${irr_row}="",{cl}${irr_row}=0,$E${tot_row}="",$E${tot_row}=0,{cl}${net_row}=""),"",{cl}${net_row}/($E${tot_row}*{cl}${irr_row}))',
        )
        c.font = _BOLD_FONT
        c.alignment = _RIGHT
        c.number_format = "0.0%"
    pm_tot = ws1.cell(
        pr_main_row,
        total_col,
        f'=IF(OR({tot_cl}${irr_row}="",{tot_cl}${irr_row}=0,$E${tot_row}="",$E${tot_row}=0),"",{tot_cl}${net_row}/($E${tot_row}*{tot_cl}${irr_row}))',
    )
    pm_tot.font = _BOLD_FONT
    pm_tot.alignment = _RIGHT
    pm_tot.number_format = "0.0%"

    _apply_grid_borders(ws1, 1, 1, pr_main_row, total_col)
    ws1.column_dimensions["A"].width = 9.5
    ws1.column_dimensions["B"].width = 24
    ws1.column_dimensions["C"].width = 23
    ws1.column_dimensions["D"].width = 15
    ws1.column_dimensions["E"].width = 12.5
    for col in range(first_day_col, total_col + 1):
        ws1.column_dimensions[get_column_letter(col)].width = 11
    ws1.freeze_panes = "F2"

    # Helper for Sheets 2..6 (metadata cols A..D + day cols E..{4+n_days})
    s_first_day = 5  # E
    s_last_day = 4 + n_days

    def _init_secondary_sheet(title, extra_headers=()):
        ws = wb.create_sheet(title)
        _style_meta_headers(
            ws,
            1,
            ["S.R. No.", "Inverter No.", "Inverter Capacity (kW)", "DC Capacity (kWp)"],
            row_height=34,
        )
        for di in range(n_days):
            col = s_first_day + di
            gen_cl = get_column_letter(first_day_col + di)
            c = ws.cell(1, col, f"=GENERATION!{gen_cl}1")
            c.number_format = _DATE_NUM_FMT
            c.font = _DATE_HDR_FONT
            c.alignment = _CENTER
            c.border = _GRID
        for off, eh in enumerate(extra_headers):
            c = ws.cell(1, s_last_day + 1 + off, eh)
            c.font = _DATE_HDR_FONT
            c.alignment = _CENTER
            c.border = _GRID
        for idx, inv in enumerate(inverters):
            r = inv_start + idx
            ws.row_dimensions[r].height = 17
            c_sr = ws.cell(r, 1, inv.sr_no)
            c_sr.font = _BODY_FONT
            c_sr.alignment = _CENTER

            c_name = ws.cell(r, 2, inv.name)
            c_name.font = _INV_NAME_FONT
            c_name.alignment = _LEFT

            c_ac = ws.cell(r, 3, inv.inverter_capacity_kw)
            c_ac.font = _BODY_FONT
            c_ac.alignment = _CENTER

            dc_c = ws.cell(r, 4, f"=GENERATION!E{r}")
            dc_c.font = _BODY_FONT
            dc_c.alignment = _CENTER
            dc_c.number_format = "0.0"
        ws.column_dimensions["A"].width = 9.5
        ws.column_dimensions["B"].width = 14
        ws.column_dimensions["C"].width = 23
        ws.column_dimensions["D"].width = 13
        for col in range(s_first_day, s_last_day + len(extra_headers) + 1):
            ws.column_dimensions[get_column_letter(col)].width = 11
        ws.freeze_panes = "E2"
        return ws

    # =========================================================
    # Sheet 2: Difference Vs Average
    # =========================================================
    ws2 = _init_secondary_sheet("Difference Vs Average")
    for idx, _inv in enumerate(inverters):
        r = inv_start + idx
        for di in range(n_days):
            col = s_first_day + di
            cl = get_column_letter(col)
            c = ws2.cell(
                r,
                col,
                f"=IF(OR('KWH-KWPDC'!{cl}{r}=\"\",'KWH-KWPDC'!{cl}${kwp_avg_row}=\"\",'KWH-KWPDC'!{cl}${kwp_avg_row}=0),\"\",('KWH-KWPDC'!{cl}{r}-'KWH-KWPDC'!{cl}${kwp_avg_row})/'KWH-KWPDC'!{cl}${kwp_avg_row})",
            )
            c.font = _BODY_FONT
            c.alignment = _RIGHT
            c.number_format = "0.00%"
    if n_inv > 0:
        _apply_grid_borders(ws2, 1, 1, inv_end, s_last_day)
        _highlight_daily_best_worst(
            ws2, "diff_vs_avg_pct", data, inverters, dates, inv_start, s_first_day, highlight_negative=True
        )

    # =========================================================
    # Sheet 3: KWH-KWPDC
    # =========================================================
    ws3 = _init_secondary_sheet("KWH-KWPDC")
    for idx, _inv in enumerate(inverters):
        r = inv_start + idx
        for di in range(n_days):
            col = s_first_day + di
            gen_cl = get_column_letter(first_day_col + di)
            c = ws3.cell(
                r,
                col,
                f'=IF(GENERATION!{gen_cl}{r}="","",GENERATION!{gen_cl}{r}/\'KWH-KWPDC\'!$D{r})',
            )
            c.font = _BODY_FONT
            c.alignment = _RIGHT
            c.number_format = "0.00"
    if n_inv > 0:
        ws3.row_dimensions[kwp_avg_row].height = 17
        ws3.row_dimensions[kwp_max_row].height = 17
        ws3.cell(kwp_avg_row, 2, "Plant Avg").font = _BOLD_FONT
        d_sum = ws3.cell(kwp_avg_row, 4, f"=SUM(D{inv_start}:D{inv_end})")
        d_sum.font = _BOLD_FONT
        d_sum.alignment = _CENTER
        d_sum.number_format = "0.0"

        dm_lbl = ws3.cell(kwp_max_row, 4, "Days Max")
        dm_lbl.font = _BOLD_FONT
        dm_lbl.alignment = _CENTER
        for di in range(n_days):
            col = s_first_day + di
            cl = get_column_letter(col)
            gen_cl = get_column_letter(first_day_col + di)
            avg_c = ws3.cell(
                kwp_avg_row,
                col,
                f'=IF(GENERATION!{gen_cl}{tot_row}="","",GENERATION!{gen_cl}{tot_row}/\'KWH-KWPDC\'!$D${kwp_avg_row})',
            )
            avg_c.font = _BOLD_FONT
            avg_c.alignment = _RIGHT
            avg_c.number_format = "0.00"

            max_c = ws3.cell(
                kwp_max_row,
                col,
                f'=IF(COUNT({cl}{inv_start}:{cl}{inv_end})=0,"",MAX({cl}{inv_start}:{cl}{inv_end}))',
            )
            max_c.font = _BOLD_FONT
            max_c.alignment = _RIGHT
            max_c.number_format = "0.00"
        _apply_grid_borders(ws3, 1, 1, kwp_max_row, s_last_day)
        _highlight_daily_best_worst(ws3, "sy", data, inverters, dates, inv_start, s_first_day)

    # =========================================================
    # Sheet 4: Gen Loss Vs Average
    # =========================================================
    extra4 = ["Kwh Lost", "Revenue Lost INR ", "Daily", "Revenue Loss Daily"]
    if tariff is not None:
        extra4.append("Tariff (INR/kWh)")
    ws4 = _init_secondary_sheet("Gen Loss Vs Average", extra_headers=extra4)
    loss_col = s_last_day + 1
    rev_col = s_last_day + 2
    daily_col = s_last_day + 3
    rev_daily_col = s_last_day + 4
    tariff_col = s_last_day + 5

    ws4.column_dimensions[get_column_letter(loss_col)].width = 13
    ws4.column_dimensions[get_column_letter(rev_col)].width = 17
    ws4.column_dimensions[get_column_letter(daily_col)].width = 11
    ws4.column_dimensions[get_column_letter(rev_daily_col)].width = 18
    if tariff is not None:
        ws4.column_dimensions[get_column_letter(tariff_col)].width = 16

    loss_cl = get_column_letter(loss_col)
    daily_cl = get_column_letter(daily_col)
    tariff_cl = get_column_letter(tariff_col) if tariff is not None else None
    s_first_cl = get_column_letter(s_first_day)
    s_last_cl = get_column_letter(s_last_day)

    if tariff is not None:
        tc_cell = ws4.cell(2, tariff_col, tariff)
        tc_cell.font = _BOLD_FONT
        tc_cell.number_format = "0.0000"
        tc_cell.alignment = _RIGHT

    for idx, _inv in enumerate(inverters):
        r = inv_start + idx
        for di in range(n_days):
            col = s_first_day + di
            cl = get_column_letter(col)
            gen_cl = get_column_letter(first_day_col + di)
            c = ws4.cell(
                r,
                col,
                f'=IF(OR(GENERATION!{gen_cl}{r}="",\'KWH-KWPDC\'!{cl}${kwp_avg_row}=""),"",GENERATION!{gen_cl}{r}-($D{r}*\'KWH-KWPDC\'!{cl}${kwp_avg_row}))',
            )
            c.font = _BODY_FONT
            c.alignment = _RIGHT
            c.number_format = "0"

        kl_c = ws4.cell(r, loss_col, f"=SUM({s_first_cl}{r}:{s_last_cl}{r})")
        kl_c.font = _BODY_FONT
        kl_c.alignment = _RIGHT
        kl_c.number_format = "0"

        dl_c = ws4.cell(
            r,
            daily_col,
            f'=IF(COUNT({s_first_cl}{r}:{s_last_cl}{r})=0,"",{loss_cl}{r}/COUNT({s_first_cl}{r}:{s_last_cl}{r}))',
        )
        dl_c.font = _BODY_FONT
        dl_c.alignment = _RIGHT
        dl_c.number_format = "0"

        if tariff is not None:
            rv_c = ws4.cell(r, rev_col, f"={loss_cl}{r}*${tariff_cl}$2")
            rv_c.font = _BODY_FONT
            rv_c.alignment = _RIGHT
            rv_c.number_format = "0"
            rvd_c = ws4.cell(
                r,
                rev_daily_col,
                f'=IF({daily_cl}{r}="","",{daily_cl}{r}*${tariff_cl}$2)',
            )
            rvd_c.font = _BODY_FONT
            rvd_c.alignment = _RIGHT
            rvd_c.number_format = "0.0"
        else:
            rv_c = ws4.cell(r, rev_col, "N/A")
            rv_c.font = _BODY_FONT
            rv_c.alignment = _CENTER
            rvd_c = ws4.cell(r, rev_daily_col, "N/A")
            rvd_c.font = _BODY_FONT
            rvd_c.alignment = _CENTER

    if n_inv > 0:
        max_c4 = tariff_col if tariff is not None else rev_daily_col
        _apply_grid_borders(ws4, 1, 1, inv_end, max_c4)
        _highlight_daily_best_worst(
            ws4, "loss_vs_avg_kwh", data, inverters, dates, inv_start, s_first_day, highlight_negative=True
        )

    # =========================================================
    # Sheet 5: Gen. Loss Vs Top Performing Inv
    # =========================================================
    ws5 = _init_secondary_sheet(
        "Gen. Loss Vs Top Performing Inv",
        extra_headers=["Kwh Lost", "Revenue Lost INR "],
    )
    ws5.column_dimensions[get_column_letter(loss_col)].width = 13
    ws5.column_dimensions[get_column_letter(rev_col)].width = 17

    for idx, _inv in enumerate(inverters):
        r = inv_start + idx
        for di in range(n_days):
            col = s_first_day + di
            cl = get_column_letter(col)
            gen_cl = get_column_letter(first_day_col + di)
            c = ws5.cell(
                r,
                col,
                f'=IF(OR(GENERATION!{gen_cl}{r}="",\'KWH-KWPDC\'!{cl}${kwp_max_row}=""),"",GENERATION!{gen_cl}{r}-($D{r}*\'KWH-KWPDC\'!{cl}${kwp_max_row}))',
            )
            c.font = _BODY_FONT
            c.alignment = _RIGHT
            c.number_format = "0"

        kl_c = ws5.cell(r, loss_col, f"=SUM({s_first_cl}{r}:{s_last_cl}{r})")
        kl_c.font = _BODY_FONT
        kl_c.alignment = _RIGHT
        kl_c.number_format = "0"

        if tariff is not None:
            rv_c = ws5.cell(r, rev_col, f"={loss_cl}{r}*'Gen Loss Vs Average'!${tariff_cl}$2")
            rv_c.font = _BODY_FONT
            rv_c.alignment = _RIGHT
            rv_c.number_format = "0"
        else:
            rv_c = ws5.cell(r, rev_col, "N/A")
            rv_c.font = _BODY_FONT
            rv_c.alignment = _CENTER
    if n_inv > 0:
        _apply_grid_borders(ws5, 1, 1, inv_end, rev_col)
        _highlight_daily_best_worst(ws5, "loss_vs_top_kwh", data, inverters, dates, inv_start, s_first_day)

    # =========================================================
    # Sheet 6: Daily CUF
    # =========================================================
    ws6 = _init_secondary_sheet("Daily CUF")
    for idx, _inv in enumerate(inverters):
        r = inv_start + idx
        for di in range(n_days):
            col = s_first_day + di
            gen_cl = get_column_letter(first_day_col + di)
            c = ws6.cell(
                r,
                col,
                f'=IF(GENERATION!{gen_cl}{r}="","",GENERATION!{gen_cl}{r}/(\'Daily CUF\'!$D{r}*24))',
            )
            c.font = _BODY_FONT
            c.alignment = _RIGHT
            c.number_format = "0.00%"
    if n_inv > 0:
        _apply_grid_borders(ws6, 1, 1, inv_end, s_last_day)
        _highlight_daily_best_worst(ws6, "cuf", data, inverters, dates, inv_start, s_first_day)

    # =========================================================
    # Sheet 7: Summary (Formatted Single-Page Executive Report)
    # =========================================================
    ws7 = wb.create_sheet("Summary")
    ws7.views.sheetView[0].showGridLines = True
    ws7.page_setup.orientation = ws7.ORIENTATION_LANDSCAPE
    ws7.page_setup.paperSize = ws7.PAPERSIZE_A4
    ws7.sheet_properties.pageSetUpPr.fitToPage = True
    ws7.page_setup.fitToWidth = 1
    ws7.page_setup.fitToHeight = 1

    _TITLE_FILL = PatternFill("solid", fgColor="1F4E78")
    _TITLE_FONT = Font(name="Calibri", bold=True, size=13, color="FFFFFF")
    _HDR_FILL = PatternFill("solid", fgColor="D9E2F3")
    _TOTAL_FILL = PatternFill("solid", fgColor="EDEDED")
    _BEST_FILL = PatternFill("solid", fgColor="E2EFDA")
    _GOLD_FILL = PatternFill("solid", fgColor="FFF2CC")
    _SILVER_FILL = PatternFill("solid", fgColor="F2F2F2")
    _WORST_FILL = PatternFill("solid", fgColor="FCE4D6")
    _ZEBRA_FILL = PatternFill("solid", fgColor="F9FAFB")
    _CUR_FMT = '"₹"#,##0.00;-"₹"#,##0.00;"₹"0.00'
    _KWH_FMT = "#,##0.0"

    # Row 1: Report Title Banner (A1:H1)
    ws7.merge_cells("A1:H1")
    ws7.row_dimensions[1].height = 30
    banner = ws7.cell(1, 1, f"{site_label_with_snapshot(site)} — Monthly DGPR Summary ({data['month_name']})")
    banner.font = _TITLE_FONT
    banner.fill = _TITLE_FILL
    banner.alignment = _CENTER
    _apply_grid_borders(ws7, 1, 1, 1, 8)
    ws7.row_dimensions[2].height = 10

    # Rows 3-5: CUF Performance Highlights (Best & Worst aligned to Inverter Ranking columns)
    sum_start = 8
    sum_end = max(sum_start, 7 + n_inv)
    rank_tot_row = sum_end + 1

    cuf_range = f"F{sum_start}:F{sum_end}"
    inv_range = f"B{sum_start}:B{sum_end}"
    ac_range = f"C{sum_start}:C{sum_end}"
    dc_range = f"D{sum_start}:D{sum_end}"
    gen_range = f"E{sum_start}:E{sum_end}"

    ws7.row_dimensions[3].height = 28
    hl_headers = [
        (1, "CUF Performance Highlights"),
        (2, "Inverter No."),
        (3, "Inverter Cap (kW)"),
        (4, "DC Capacity (kWp)"),
        (5, "Inverter Generation (kWh)"),
        (6, "Avg CUF"),
        (7, "CUF Rank"),
        (8, "Remark"),
    ]
    for col_i, h_txt in hl_headers:
        c = ws7.cell(3, col_i, h_txt)
        c.font = _DATE_HDR_FONT
        c.fill = _HDR_FILL
        c.alignment = _CENTER

    for sum_r, label, agg, row_fill, badge in (
        (4, "Best Performing Inverter (CUF)", "MAX", _BEST_FILL, "Best"),
        (5, "Worst Performing Inverter (CUF)", "MIN", _WORST_FILL, "Worst"),
    ):
        ws7.row_dimensions[sum_r].height = 22
        lbl_c = ws7.cell(sum_r, 1, label)
        lbl_c.font = _BOLD_FONT
        lbl_c.alignment = _LEFT
        lbl_c.fill = row_fill

        if n_inv > 0:
            match_expr = f"MATCH({agg}({cuf_range}),{cuf_range},0)"
            c_inv = ws7.cell(sum_r, 2, f'=IF(COUNT({cuf_range})=0,"",INDEX({inv_range},{match_expr}))')
            c_inv.font = _BOLD_FONT
            c_inv.alignment = _LEFT
            c_inv.fill = row_fill

            c_ac = ws7.cell(sum_r, 3, f'=IF(COUNT({cuf_range})=0,"",INDEX({ac_range},{match_expr}))')
            c_ac.font = _BODY_FONT
            c_ac.alignment = _CENTER
            c_ac.number_format = "0"
            c_ac.fill = row_fill

            c_dc = ws7.cell(sum_r, 4, f'=IF(COUNT({cuf_range})=0,"",INDEX({dc_range},{match_expr}))')
            c_dc.font = _BODY_FONT
            c_dc.alignment = _RIGHT
            c_dc.number_format = _KWH_FMT
            c_dc.fill = row_fill

            c_gen = ws7.cell(sum_r, 5, f'=IF(COUNT({cuf_range})=0,"",INDEX({gen_range},{match_expr}))')
            c_gen.font = _BODY_FONT
            c_gen.alignment = _RIGHT
            c_gen.number_format = _KWH_FMT
            c_gen.fill = row_fill

            c_cuf = ws7.cell(sum_r, 6, f'=IF(COUNT({cuf_range})=0,"",{agg}({cuf_range}))')
            c_cuf.font = _BOLD_FONT
            c_cuf.alignment = _RIGHT
            c_cuf.number_format = "0.00%"
            c_cuf.fill = row_fill

            rank_val = 1 if agg == "MAX" else f'=IF(COUNT({cuf_range})=0,"",COUNT({cuf_range}))'
            c_rk = ws7.cell(sum_r, 7, rank_val)
            c_rk.font = _BOLD_FONT
            c_rk.alignment = _CENTER
            c_rk.number_format = "0"
            c_rk.fill = row_fill

            c_rm = ws7.cell(sum_r, 8, badge)
            c_rm.font = _BOLD_FONT
            c_rm.alignment = _CENTER
            c_rm.fill = row_fill

    _apply_grid_borders(ws7, 3, 1, 5, 8)
    ws7.row_dimensions[6].height = 10

    # Row 7: Inverter CUF Ranking table
    ws7.row_dimensions[7].height = 28
    sum_headers = [
        "S.R. No.",
        "Inverter No.",
        "Inverter Capacity (kW)",
        "DC Capacity (kWp)",
        "Inverter Generation (kWh)",
        "Avg CUF",
        "CUF Rank",
        "Remark",
    ]
    for offset, h in enumerate(sum_headers):
        col = 1 + offset
        c = ws7.cell(7, col, h)
        c.font = _DATE_HDR_FONT
        c.fill = _HDR_FILL
        c.alignment = _CENTER

    for idx, inv in enumerate(inverters):
        r = sum_start + idx
        src_r = inv_start + idx
        ws7.row_dimensions[r].height = 20
        base_fill = _ZEBRA_FILL if idx % 2 == 1 else _CLEAR_FILL

        c_sr = ws7.cell(r, 1, inv.sr_no)
        c_sr.font = _BODY_FONT
        c_sr.alignment = _CENTER
        c_sr.fill = base_fill

        c_nm = ws7.cell(r, 2, inv.name)
        c_nm.font = _INV_NAME_FONT
        c_nm.alignment = _LEFT
        c_nm.fill = base_fill

        c_ac = ws7.cell(r, 3, inv.inverter_capacity_kw)
        c_ac.font = _BODY_FONT
        c_ac.alignment = _CENTER
        c_ac.number_format = "0"
        c_ac.fill = base_fill

        c_dc = ws7.cell(r, 4, f"=GENERATION!E{src_r}")
        c_dc.font = _BODY_FONT
        c_dc.alignment = _RIGHT
        c_dc.number_format = _KWH_FMT
        c_dc.fill = base_fill

        c_gn = ws7.cell(r, 5, f"=GENERATION!{tot_cl}{src_r}")
        c_gn.font = _BODY_FONT
        c_gn.alignment = _RIGHT
        c_gn.number_format = _KWH_FMT
        c_gn.fill = base_fill

        c_cf = ws7.cell(
            r,
            6,
            f"=IF(COUNT('Daily CUF'!{s_first_cl}{src_r}:{s_last_cl}{src_r})=0,\"\",AVERAGE('Daily CUF'!{s_first_cl}{src_r}:{s_last_cl}{src_r}))",
        )
        c_cf.font = _BODY_FONT
        c_cf.alignment = _RIGHT
        c_cf.number_format = "0.00%"
        c_cf.fill = base_fill

        c_rk = ws7.cell(r, 7, f'=IF(F{r}="","",RANK(F{r},$F${sum_start}:$F${sum_end},0))')
        c_rk.font = _BODY_FONT
        c_rk.alignment = _CENTER
        c_rk.number_format = "0"
        c_rk.fill = base_fill

        c_rm = ws7.cell(
            r,
            8,
            f'=IF(F{r}="","",IF(G{r}=1,"Best",IF(F{r}=MIN($F${sum_start}:$F${sum_end}),"Worst",IF(G{r}=2,"Gold",IF(G{r}=3,"Silver","")))))',
        )
        c_rm.font = _BOLD_FONT
        c_rm.alignment = _CENTER
        c_rm.fill = base_fill

    # Plant Total / Average row for Inverter table
    if n_inv > 0:
        ws7.row_dimensions[rank_tot_row].height = 22
        tot_lbl = ws7.cell(rank_tot_row, 1, "Plant Total / Average")
        tot_lbl.font = _BOLD_FONT
        tot_lbl.alignment = _LEFT
        tot_lbl.fill = _TOTAL_FILL
        ws7.cell(rank_tot_row, 2, f"{n_inv} Inverters").font = _BOLD_FONT
        ws7.cell(rank_tot_row, 2).alignment = _LEFT
        ws7.cell(rank_tot_row, 2).fill = _TOTAL_FILL

        c_tac = ws7.cell(rank_tot_row, 3, f"=SUM(C{sum_start}:C{sum_end})")
        c_tac.font = _BOLD_FONT
        c_tac.alignment = _CENTER
        c_tac.number_format = "#,##0"
        c_tac.fill = _TOTAL_FILL

        c_tdc = ws7.cell(rank_tot_row, 4, f"=SUM(D{sum_start}:D{sum_end})")
        c_tdc.font = _BOLD_FONT
        c_tdc.alignment = _RIGHT
        c_tdc.number_format = _KWH_FMT
        c_tdc.fill = _TOTAL_FILL

        c_tgn = ws7.cell(rank_tot_row, 5, f"=SUM(E{sum_start}:E{sum_end})")
        c_tgn.font = _BOLD_FONT
        c_tgn.alignment = _RIGHT
        c_tgn.number_format = _KWH_FMT
        c_tgn.fill = _TOTAL_FILL

        c_tcf = ws7.cell(rank_tot_row, 6, f'=IF(COUNT({cuf_range})=0,"",AVERAGE({cuf_range}))')
        c_tcf.font = _BOLD_FONT
        c_tcf.alignment = _RIGHT
        c_tcf.number_format = "0.00%"
        c_tcf.fill = _TOTAL_FILL

        for blank_col in (7, 8):
            bc = ws7.cell(rank_tot_row, blank_col, "")
            bc.fill = _TOTAL_FILL

        _apply_grid_borders(ws7, 7, 1, rank_tot_row, 8)
    else:
        _apply_grid_borders(ws7, 7, 1, 7, 8)

    # Dynamic Reference Parameters & Target vs Actual Comparison
    spacer1 = rank_tot_row + 1
    ws7.row_dimensions[spacer1].height = 10

    ref_start = spacer1 + 1
    r_days = ref_start + 1
    r_filed = ref_start + 2
    r_tariff = ref_start + 3
    r_ppr = ref_start + 4
    r_pgen = ref_start + 5
    r_pgii = ref_start + 6

    ws7.row_dimensions[ref_start].height = 26
    for col_i, h_txt in enumerate(["Reference Parameters (Settings)", "Value", "Unit / Notes"], start=1):
        c = ws7.cell(ref_start, col_i, h_txt)
        c.font = _DATE_HDR_FONT
        c.fill = _HDR_FILL
        c.alignment = _CENTER

    proj_pr = data["projected_pr"]
    proj_gen = data["projected_generation_kwh"]
    proj_gii = data["projected_gii"]
    count_row = tot_row if n_inv > 0 else net_row

    ref_rows = [
        (r_days, "Days in Month", n_days, "0", "calendar days"),
        (r_filed, "Days Filled", f"=COUNT(GENERATION!{first_dl}{count_row}:{last_dl}{count_row})", "0", "filled days"),
        (r_tariff, "Tariff (Settings)", tariff if tariff is not None else "N/A", '"₹"0.0000', "INR / kWh"),
        (r_ppr, "Projected PR (Settings)", (proj_pr / 100.0) if proj_pr is not None else "N/A", "0.00%", "%"),
        (r_pgen, "Projected Generation (Monthly)", proj_gen if proj_gen is not None else "N/A", _KWH_FMT, "kWh"),
        (r_pgii, "Projected GII (Monthly)", proj_gii if proj_gii is not None else "N/A", "0.000", "kWh/m²"),
    ]
    for idx_ref, (row_i, lbl, val, num_fmt, unit) in enumerate(ref_rows):
        ws7.row_dimensions[row_i].height = 21
        r_fill = _ZEBRA_FILL if idx_ref % 2 == 1 else _CLEAR_FILL
        c1 = ws7.cell(row_i, 1, lbl)
        c1.font = _BODY_FONT
        c1.alignment = _LEFT
        c1.fill = r_fill
        c2 = ws7.cell(row_i, 2, val)
        c2.font = _BOLD_FONT
        c2.alignment = _RIGHT if val != "N/A" else _CENTER
        c2.fill = r_fill
        if val != "N/A":
            c2.number_format = num_fmt
        c3 = ws7.cell(row_i, 3, unit)
        c3.font = _BODY_FONT
        c3.alignment = _LEFT
        c3.fill = r_fill
    _apply_grid_borders(ws7, ref_start, 1, r_pgii, 3)

    spacer2 = r_pgii + 1
    ws7.row_dimensions[spacer2].height = 10

    cmp_hdr = spacer2 + 1
    r_dyn = cmp_hdr + 1
    r_net = cmp_hdr + 2
    r_pr = cmp_hdr + 3
    r_gii = cmp_hdr + 4
    r_prev = cmp_hdr + 5

    ws7.row_dimensions[cmp_hdr].height = 28
    cmp_headers = [
        "Performance Summary (MTD)",
        "Full Month (Settings)",
        "Target (MTD)",
        "Actual (MTD)",
        "Difference (Actual - Target)",
        "Variance %",
    ]
    for col_i, h_txt in enumerate(cmp_headers, start=1):
        c = ws7.cell(cmp_hdr, col_i, h_txt)
        c.font = _DATE_HDR_FONT
        c.fill = _HDR_FILL
        c.alignment = _CENTER

    cmp_specs = [
        (
            r_dyn,
            "Target vs Actual Inverter Generation (kWh)",
            f'=IF(NOT(ISNUMBER(B{r_pgen})),"N/A",B{r_pgen})',
            f'=IF(OR(NOT(ISNUMBER(B{r_pgen})),B{r_days}=0),"N/A",B{r_pgen}*(B{r_filed}/B{r_days}))',
            f"=GENERATION!{tot_cl}{tot_row}",
            _KWH_FMT,
        ),
        (
            r_net,
            "Target vs Actual Meter Generation (kWh)",
            f"=B{r_dyn}",
            f"=C{r_dyn}",
            f"=GENERATION!{tot_cl}{net_row}",
            _KWH_FMT,
        ),
        (
            r_pr,
            "Projected vs Actual PR (Main Meter)",
            f'=IF(NOT(ISNUMBER(B{r_ppr})),"N/A",B{r_ppr})',
            f"=B{r_pr}",
            f'=IF(GENERATION!{tot_cl}{pr_main_row}="","N/A",GENERATION!{tot_cl}{pr_main_row})',
            "0.00%",
        ),
        (
            r_gii,
            "Projected vs Actual GII (Irradiation kWh/m²)",
            f'=IF(NOT(ISNUMBER(B{r_pgii})),"N/A",B{r_pgii})',
            f'=IF(OR(NOT(ISNUMBER(B{r_pgii})),B{r_days}=0),"N/A",B{r_pgii}*(B{r_filed}/B{r_days}))',
            f"=GENERATION!{tot_cl}{irr_row}",
            "0.000",
        ),
        (
            r_prev,
            "Targeted vs Actual Revenue (Targeted Gen × Tariff)",
            f'=IF(OR(NOT(ISNUMBER(B{r_tariff})),NOT(ISNUMBER(B{r_pgen}))),"N/A",B{r_pgen}*B{r_tariff})',
            f'=IF(OR(NOT(ISNUMBER(B{r_tariff})),NOT(ISNUMBER(C{r_dyn}))),"N/A",C{r_dyn}*B{r_tariff})',
            f'=IF(NOT(ISNUMBER(B{r_tariff})),"N/A",D{r_net}*B{r_tariff})',
            _CUR_FMT,
        ),
    ]
    for idx_cmp, (row_i, lbl, full_f, tgt_f, act_f, num_fmt) in enumerate(cmp_specs):
        ws7.row_dimensions[row_i].height = 24
        row_fill = _TOTAL_FILL if row_i == r_prev else (_ZEBRA_FILL if idx_cmp % 2 == 1 else _CLEAR_FILL)
        c1 = ws7.cell(row_i, 1, lbl)
        c1.font = _BOLD_FONT
        c1.alignment = _LEFT
        c1.fill = row_fill

        c2 = ws7.cell(row_i, 2, full_f)
        c2.font = _BODY_FONT
        c2.alignment = _RIGHT
        c2.number_format = num_fmt
        c2.fill = row_fill

        c3 = ws7.cell(row_i, 3, tgt_f)
        c3.font = _BODY_FONT
        c3.alignment = _RIGHT
        c3.number_format = num_fmt
        c3.fill = row_fill

        c4 = ws7.cell(row_i, 4, act_f)
        c4.font = _BOLD_FONT
        c4.alignment = _RIGHT
        c4.number_format = num_fmt
        c4.fill = row_fill

        c5 = ws7.cell(row_i, 5, f'=IF(OR(NOT(ISNUMBER(C{row_i})),NOT(ISNUMBER(D{row_i}))),"N/A",D{row_i}-C{row_i})')
        c5.font = _BODY_FONT
        c5.alignment = _RIGHT
        c5.number_format = num_fmt
        c5.fill = row_fill

        c6 = ws7.cell(row_i, 6, f'=IF(OR(NOT(ISNUMBER(C{row_i})),C{row_i}=0,NOT(ISNUMBER(D{row_i}))),"N/A",(D{row_i}-C{row_i})/C{row_i})')
        c6.font = _BOLD_FONT
        c6.alignment = _RIGHT
        c6.number_format = "0.00%"
        c6.fill = row_fill

    _apply_grid_borders(ws7, cmp_hdr, 1, r_prev, 6)

    spacer3 = r_prev + 1
    ws7.row_dimensions[spacer3].height = 10

    ext_hdr = spacer3 + 1
    r_max_day = ext_hdr + 1
    r_min_day = ext_hdr + 2
    ws7.row_dimensions[ext_hdr].height = 28
    ext_headers = [
        "Daily Generation Extremes",
        "Date",
        "Inverter Generation (kWh)",
        "Meter Generation (kWh)",
        "Irradiation (kWh/m²)",
        "PR Main Meter",
    ]
    for col_i, h_txt in enumerate(ext_headers, start=1):
        c = ws7.cell(ext_hdr, col_i, h_txt)
        c.font = _DATE_HDR_FONT
        c.fill = _HDR_FILL
        c.alignment = _CENTER

    day_gen_range = f"GENERATION!{first_dl}{count_row}:{last_dl}{count_row}"
    date_hdr_range = f"GENERATION!{first_dl}1:{last_dl}1"
    inv_day_range = f"GENERATION!{first_dl}{tot_row}:{last_dl}{tot_row}"
    net_day_range = f"GENERATION!{first_dl}{net_row}:{last_dl}{net_row}"
    irr_day_range = f"GENERATION!{first_dl}{irr_row}:{last_dl}{irr_row}"
    pr_day_range = f"GENERATION!{first_dl}{pr_main_row}:{last_dl}{pr_main_row}"

    for ext_r, lbl, agg, row_fill in (
        (r_max_day, "Maximum Generation Day", "MAX", _BEST_FILL),
        (r_min_day, "Minimum Generation Day", "MIN", _WORST_FILL),
    ):
        ws7.row_dimensions[ext_r].height = 22
        match_day = f"MATCH({agg}({day_gen_range}),{day_gen_range},0)"

        c_lbl = ws7.cell(ext_r, 1, lbl)
        c_lbl.font = _BOLD_FONT
        c_lbl.alignment = _LEFT
        c_lbl.fill = row_fill

        c_dt = ws7.cell(ext_r, 2, f'=IF(COUNT({day_gen_range})=0,"N/A",INDEX({date_hdr_range},{match_day}))')
        c_dt.font = _BOLD_FONT
        c_dt.alignment = _CENTER
        c_dt.number_format = _DATE_NUM_FMT
        c_dt.fill = row_fill

        inv_formula = (
            f'=IF(COUNT({day_gen_range})=0,"N/A",INDEX({inv_day_range},{match_day}))'
            if n_inv > 0
            else f'=IF(COUNT({day_gen_range})=0,"N/A",0)'
        )
        c_ig = ws7.cell(ext_r, 3, inv_formula)
        c_ig.font = _BOLD_FONT
        c_ig.alignment = _RIGHT
        c_ig.number_format = _KWH_FMT
        c_ig.fill = row_fill

        c_nb = ws7.cell(ext_r, 4, f'=IF(COUNT({day_gen_range})=0,"N/A",INDEX({net_day_range},{match_day}))')
        c_nb.font = _BODY_FONT
        c_nb.alignment = _RIGHT
        c_nb.number_format = _KWH_FMT
        c_nb.fill = row_fill

        c_ir = ws7.cell(ext_r, 5, f'=IF(COUNT({day_gen_range})=0,"N/A",INDEX({irr_day_range},{match_day}))')
        c_ir.font = _BODY_FONT
        c_ir.alignment = _RIGHT
        c_ir.number_format = "0.000"
        c_ir.fill = row_fill

        c_pr = ws7.cell(
            ext_r,
            6,
            f'=IF(COUNT({day_gen_range})=0,"N/A",IF(INDEX({pr_day_range},{match_day})="","N/A",INDEX({pr_day_range},{match_day})))',
        )
        c_pr.font = _BOLD_FONT
        c_pr.alignment = _RIGHT
        c_pr.number_format = "0.00%"
        c_pr.fill = row_fill

    _apply_grid_borders(ws7, ext_hdr, 1, r_min_day, 6)

    ws7.column_dimensions["A"].width = 48
    ws7.column_dimensions["B"].width = 20
    ws7.column_dimensions["C"].width = 22
    ws7.column_dimensions["D"].width = 22
    ws7.column_dimensions["E"].width = 22
    ws7.column_dimensions["F"].width = 16
    ws7.column_dimensions["G"].width = 12
    ws7.column_dimensions["H"].width = 15
    ws7.freeze_panes = "A8"

    # =========================================================
    # Sheet 8: Cleaning Register
    # =========================================================
    ws8 = wb.create_sheet("Cleaning Register")
    cycles_col = total_col + 1
    cycles_cl = get_column_letter(cycles_col)

    _style_meta_headers(
        ws8,
        1,
        ["S.R. No.", "Inverter No.", "Inverter Capacity (kW)", "Total Modules (nos)", "DC Capacity (kWp)"],
        row_height=28,
    )
    for di in range(n_days):
        col = first_day_col + di
        gen_cl = get_column_letter(col)
        c = ws8.cell(1, col, f"=GENERATION!{gen_cl}1")
        c.number_format = _DATE_NUM_FMT
        c.font = _DATE_HDR_FONT
        c.alignment = _CENTER
        c.border = _GRID

    c_tot_hdr = ws8.cell(1, total_col, "Total")
    c_tot_hdr.font = _DATE_HDR_FONT
    c_tot_hdr.alignment = _CENTER
    c_tot_hdr.border = _GRID

    c_cyc_hdr = ws8.cell(1, cycles_col, "Cycles Completed (cycles)")
    c_cyc_hdr.font = _DATE_HDR_FONT
    c_cyc_hdr.alignment = _CENTER
    c_cyc_hdr.border = _GRID

    for idx, inv in enumerate(inverters):
        r = inv_start + idx
        ws8.row_dimensions[r].height = 17
        c_sr = ws8.cell(r, 1, inv.sr_no)
        c_sr.font = _BODY_FONT
        c_sr.alignment = _CENTER

        c_nm = ws8.cell(r, 2, inv.name)
        c_nm.font = _INV_NAME_FONT
        c_nm.alignment = _LEFT

        c_ac = ws8.cell(r, 3, inv.inverter_capacity_kw)
        c_ac.font = _BODY_FONT
        c_ac.alignment = _CENTER

        c_md = ws8.cell(r, 4, inv.total_modules)
        c_md.font = _BODY_FONT
        c_md.alignment = _CENTER
        c_md.number_format = "0"

        c_dc = ws8.cell(r, 5, f"=GENERATION!E{r}")
        c_dc.font = _BODY_FONT
        c_dc.alignment = _CENTER
        c_dc.number_format = "0.0"

        for di, d in enumerate(dates):
            col = first_day_col + di
            cleaned_val = data["daily"][d]["inverters"][inv.id]["cleaned"]
            c = ws8.cell(r, col, cleaned_val)
            c.font = _BODY_FONT
            c.alignment = _RIGHT
            c.number_format = "0"

        ct = ws8.cell(r, total_col, f"=SUM({first_dl}{r}:{last_dl}{r})")
        ct.font = _BODY_FONT
        ct.alignment = _RIGHT
        ct.number_format = "0"

        cc = ws8.cell(r, cycles_col, f'=IF(D{r}=0,"",{tot_cl}{r}/D{r})')
        cc.font = _BODY_FONT
        cc.alignment = _RIGHT
        cc.number_format = "0.00"

    if n_inv > 0:
        ws8.row_dimensions[tot_row].height = 18
        d_tot = ws8.cell(tot_row, 4, f"=SUM(D{inv_start}:D{inv_end})")
        d_tot.font = _BOLD_FONT
        d_tot.alignment = _CENTER
        d_tot.number_format = "0"

        e_tot = ws8.cell(tot_row, 5, f"=SUM(E{inv_start}:E{inv_end})")
        e_tot.font = _BOLD_FONT
        e_tot.alignment = _CENTER
        e_tot.number_format = "0.0"

        for di in range(n_days):
            col = first_day_col + di
            cl = get_column_letter(col)
            c = ws8.cell(tot_row, col, f"=SUM({cl}{inv_start}:{cl}{inv_end})")
            c.font = _BOLD_FONT
            c.alignment = _RIGHT
            c.number_format = "0"

        ct_all = ws8.cell(tot_row, total_col, f"=SUM({first_dl}{tot_row}:{last_dl}{tot_row})")
        ct_all.font = _BOLD_FONT
        ct_all.alignment = _RIGHT
        ct_all.number_format = "0"

        cc_all = ws8.cell(tot_row, cycles_col, f'=IF(D{tot_row}=0,"",{tot_cl}{tot_row}/D{tot_row})')
        cc_all.font = _BOLD_FONT
        cc_all.alignment = _RIGHT
        cc_all.number_format = "0.00"

        _apply_grid_borders(ws8, 1, 1, tot_row, cycles_col)
    else:
        _apply_grid_borders(ws8, 1, 1, 1, cycles_col)

    ws8.column_dimensions["A"].width = 9.5
    ws8.column_dimensions["B"].width = 24
    ws8.column_dimensions["C"].width = 23
    ws8.column_dimensions["D"].width = 15
    ws8.column_dimensions["E"].width = 12.5
    for col in range(first_day_col, total_col + 1):
        ws8.column_dimensions[get_column_letter(col)].width = 11
    ws8.column_dimensions[cycles_cl].width = 18
    ws8.freeze_panes = "F2"

    _prepend_dgpr_row1_titles(wb, site_label_with_snapshot(site), data["month_name"])

    out = BytesIO()
    wb.save(out)
    return out.getvalue()


def dgpr_excel_response(site, year, month):
    content = build_dgpr_excel_bytes(site, year, month)
    safe_site = site.name.replace(" ", "_").replace(",", "")
    resp = HttpResponse(
        content,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    resp["Content-Disposition"] = f'attachment; filename="DGPR_{safe_site}_{year}-{month:02d}.xlsx"'
    return resp
