import calendar
from datetime import date, datetime
import re
from typing import Any

import openpyxl


_MONTH_MAP = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4,
    "may": 5, "jun": 6, "jul": 7, "aug": 8,
    "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}


def _to_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip().replace(",", "").rstrip("*%")
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _parse_month_year(val: Any, fallback_year: int | None) -> tuple[int, int] | None:
    if isinstance(val, (datetime, date)):
        return val.year, val.month
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    m = re.match(r"^([A-Za-z]{3,9})[-/\s]+(\d{2,4})$", s)
    if m:
        mon_key = m.group(1)[:3].lower()
        mon = _MONTH_MAP.get(mon_key)
        yr = int(m.group(2))
        if yr < 100:
            yr += 2000
        if mon:
            return yr, mon
    mon_key = s[:3].lower()
    if mon_key in _MONTH_MAP and fallback_year:
        return fallback_year, _MONTH_MAP[mon_key]
    return None


def parse_projection_workbook(file_obj) -> list[dict]:
    """
    Parse a 25-year solar projection workbook (Sheet 1).
    Expects year-blocks with columns: Month | Irradiation | Generation | PR | [DC CUF].
    Divides monthly Irradiation and Generation by days in that month for daily targets.
    """
    wb = openpyxl.load_workbook(file_obj, data_only=True, read_only=True)
    ws = wb.worksheets[0]
    rows = list(ws.iter_rows(values_only=True))
    wb.close()

    if not rows:
        raise ValueError("The uploaded workbook is empty.")

    header_row_idx = None
    for idx, row in enumerate(rows[:10]):
        labels = [str(c).strip().lower() if c is not None else "" for c in row]
        if "month" in labels and "irradiation" in labels and "generation" in labels:
            header_row_idx = idx
            break

    if header_row_idx is None:
        raise ValueError(
            "Could not find header row with 'Month', 'Irradiation', 'Generation', and 'PR' on Sheet 1."
        )

    header_row = rows[header_row_idx]
    year_row = rows[header_row_idx - 1] if header_row_idx > 0 else ()

    month_cols = []
    for c_idx, cell in enumerate(header_row):
        if cell is not None and str(cell).strip().lower() == "month":
            yr_val = None
            if c_idx < len(year_row) and year_row[c_idx] is not None:
                m_yr = re.search(r"(20\d{2})", str(year_row[c_idx]))
                if m_yr:
                    yr_val = int(m_yr.group(1))
            month_cols.append((c_idx, yr_val))

    if not month_cols:
        raise ValueError("No 'Month' columns found in the projection sheet.")

    results: list[dict] = []
    seen: set[tuple[int, int]] = set()

    for start_col, block_year in month_cols:
        # Map relative column offsets within this block
        irr_col = gen_col = pr_col = None
        for offset in range(1, 6):
            c_idx = start_col + offset
            if c_idx >= len(header_row):
                break
            h_txt = str(header_row[c_idx] or "").strip().lower()
            if h_txt == "irradiation":
                irr_col = c_idx
            elif h_txt == "generation":
                gen_col = c_idx
            elif h_txt == "pr":
                pr_col = c_idx

        if irr_col is None or gen_col is None or pr_col is None:
            continue

        for r_idx in range(header_row_idx + 1, min(len(rows), header_row_idx + 15)):
            row = rows[r_idx]
            if start_col >= len(row):
                continue
            parsed_ym = _parse_month_year(row[start_col], block_year)
            if not parsed_ym:
                continue
            yr, mon = parsed_ym
            if (yr, mon) in seen:
                continue

            irr_m = _to_float(row[irr_col]) if irr_col < len(row) else None
            gen_m = _to_float(row[gen_col]) if gen_col < len(row) else None
            pr_val = _to_float(row[pr_col]) if pr_col < len(row) else None

            if irr_m is None and gen_m is None and pr_val is None:
                continue

            daily_irr = round(irr_m, 3) if irr_m is not None else None
            daily_gen = round(gen_m, 2) if gen_m is not None else None
            if pr_val is not None and 0 < pr_val <= 1.5:
                pr_val = round(pr_val * 100.0, 2)
            elif pr_val is not None:
                pr_val = round(pr_val, 2)

            seen.add((yr, mon))
            results.append({
                "year": yr,
                "month": mon,
                "projected_gii": daily_irr,
                "projected_generation_kwh": daily_gen,
                "projected_pr": pr_val,
            })

    if not results:
        raise ValueError("No valid monthly projection rows were found in Sheet 1.")

    return results
