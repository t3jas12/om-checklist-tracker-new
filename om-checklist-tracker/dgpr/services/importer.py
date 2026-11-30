import csv
import io
from datetime import date, datetime
from pathlib import Path

from django.db import transaction
from openpyxl import load_workbook

from checklist.services.workbook_import import _ZIP_MAGICS, _convert_via_libreoffice, _looks_like_text_csv
from dgpr.models import DgprDailyRecord, DgprInverter, DgprInverterGeneration


def _to_float(val):
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        return float(val)
    text = str(val).strip().replace(",", "")
    if not text or text in {"-", "—", "NA", "N/A", "#DIV/0!", "#VALUE!", "#REF!"}:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _to_int(val, default=0):
    f = _to_float(val)
    return int(round(f)) if f is not None else default


def _parse_date_cell(val):
    if val is None or val == "":
        return None
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    text = str(val).strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def import_dgpr_generation_sheet(site, uploaded_file, user=None):
    """
    Import a site's inverters and daily Generation / Irradiation / Net Billed
    from an uploaded DGPR Excel/CSV structured like the `GENERATION` sheet.
    """
    raw = uploaded_file.read() if hasattr(uploaded_file, "read") else uploaded_file
    name = getattr(uploaded_file, "name", "upload.xlsx")
    ext = Path(name).suffix.lower() or ".xlsx"

    rows = None
    cleaning_rows = None
    if ext == ".csv" or _looks_like_text_csv(raw):
        text = None
        for enc in ("utf-8-sig", "utf-8", "latin-1"):
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if text is None:
            raise ValueError("Unable to decode CSV file.")
        rows = list(csv.reader(io.StringIO(text)))
        cleaning_rows = rows
    else:
        xlsx_bytes = raw
        if not raw[:4] in _ZIP_MAGICS or ext in {".xls", ".xlx"}:
            converted = _convert_via_libreoffice(raw, ext)
            if converted:
                xlsx_bytes = converted
        wb = load_workbook(io.BytesIO(xlsx_bytes), data_only=True, read_only=True)
        ws = wb["GENERATION"] if "GENERATION" in wb.sheetnames else wb[wb.sheetnames[0]]
        rows = [list(r) for r in ws.iter_rows(values_only=True)]
        clean_sheet_name = next((s for s in wb.sheetnames if s.strip().lower() == "cleaning register"), None)
        if clean_sheet_name:
            cleaning_rows = [list(r) for r in wb[clean_sheet_name].iter_rows(values_only=True)]
        else:
            cleaning_rows = rows
        wb.close()

    hdr_idx = None
    date_cols = []
    col_map = {}
    for ri, row in enumerate(rows):
        lows = ["" if c is None else str(c).strip().lower() for c in row]
        if "inverter no." in lows and "dc capacity" in lows:
            hdr_idx = ri
            col_map = {
                "sr": lows.index("s.r. no.") if "s.r. no." in lows else 0,
                "name": lows.index("inverter no."),
                "ac": next((i for i, l in enumerate(lows) if "inverter capacity" in l), None),
                "modules": next((i for i, l in enumerate(lows) if "total modules" in l), None),
                "dc": lows.index("dc capacity"),
            }
            for ci, val in enumerate(row):
                if ci > col_map["dc"]:
                    d = _parse_date_cell(val)
                    if d is not None:
                        date_cols.append((ci, d))
            break

    if hdr_idx is None or not date_cols:
        raise ValueError("Could not locate a GENERATION header row with 'Inverter No.', 'DC Capacity', and date columns.")

    inv_specs = []
    inv_readings = {}  # (date, inv_name) -> kwh
    clean_readings = {}  # (date, inv_name) -> int modules_cleaned
    irr_by_date = {}
    net_by_date = {}

    for row in rows[hdr_idx + 1:]:
        label_a = "" if len(row) == 0 or row[0] is None else str(row[0]).strip().lower()
        sr_val = _to_int(row[col_map["sr"]], 0) if col_map["sr"] < len(row) else 0
        inv_name = "" if col_map["name"] >= len(row) or row[col_map["name"]] is None else str(row[col_map["name"]]).strip()

        if sr_val > 0 and inv_name:
            mods = _to_int(row[col_map["modules"]], 0) if col_map["modules"] is not None and col_map["modules"] < len(row) else 0
            dc_val = _to_float(row[col_map["dc"]]) if col_map["dc"] < len(row) else None
            ac_val = _to_float(row[col_map["ac"]]) if col_map["ac"] is not None and col_map["ac"] < len(row) else 0.0
            wp_kw = (dc_val / mods) if (dc_val and mods > 0) else 0.55
            inv_specs.append({
                "sr_no": sr_val,
                "name": inv_name,
                "inverter_capacity_kw": ac_val or 0.0,
                "total_modules": mods,
                "module_wp_kw": wp_kw,
            })
            for ci, d in date_cols:
                if ci < len(row):
                    v = _to_float(row[ci])
                    if v is not None:
                        inv_readings[(d, inv_name)] = v
        elif label_a == "irradiation":
            for ci, d in date_cols:
                if ci < len(row):
                    v = _to_float(row[ci])
                    if v is not None:
                        irr_by_date[d] = v
        elif label_a.startswith("net billed") and "difference" not in label_a:
            for ci, d in date_cols:
                if ci < len(row):
                    v = _to_float(row[ci])
                    if v is not None:
                        net_by_date[d] = v
            break  # reached end of first GENERATION table block

    # Optional Cleaning Register block (either separate sheet or appended block with 'cycles completed')
    if cleaning_rows:
        c_hdr_idx = None
        c_date_cols = []
        c_col_map = {}
        for ri, row in enumerate(cleaning_rows):
            lows = ["" if c is None else str(c).strip().lower() for c in row]
            if "inverter no." in lows and "dc capacity" in lows and "cycles completed" in lows:
                c_hdr_idx = ri
                c_col_map = {
                    "sr": lows.index("s.r. no.") if "s.r. no." in lows else 0,
                    "name": lows.index("inverter no."),
                    "dc": lows.index("dc capacity"),
                }
                for ci, val in enumerate(row):
                    if ci > c_col_map["dc"]:
                        d = _parse_date_cell(val)
                        if d is not None:
                            c_date_cols.append((ci, d))
                break
        if c_hdr_idx is not None and c_date_cols:
            for row in cleaning_rows[c_hdr_idx + 1:]:
                sr_val = _to_int(row[c_col_map["sr"]], 0) if c_col_map["sr"] < len(row) else 0
                inv_name = "" if c_col_map["name"] >= len(row) or row[c_col_map["name"]] is None else str(row[c_col_map["name"]]).strip()
                if sr_val <= 0 or not inv_name:
                    continue
                for ci, d in c_date_cols:
                    if ci < len(row):
                        v = _to_float(row[ci])
                        if v is not None and v >= 0:
                            clean_readings[(d, inv_name)] = int(round(v))

    all_active_dates = sorted(
        {d for d, _ in inv_readings.keys()}
        | {d for d, _ in clean_readings.keys()}
        | set(irr_by_date.keys())
        | set(net_by_date.keys())
    )
    if not inv_specs or not all_active_dates:
        raise ValueError("No valid inverter rows or daily data found in file.")

    with transaction.atomic():
        inv_names = [spec["name"] for spec in inv_specs]
        existing_invs = {inv.name: inv for inv in DgprInverter.objects.filter(site=site)}
        to_create_inv = []
        to_update_inv = []
        for spec in inv_specs:
            inv_obj = existing_invs.get(spec["name"])
            if inv_obj is None:
                to_create_inv.append(
                    DgprInverter(
                        site=site,
                        name=spec["name"],
                        sr_no=spec["sr_no"],
                        inverter_capacity_kw=spec["inverter_capacity_kw"],
                        total_modules=spec["total_modules"],
                        module_wp_kw=spec["module_wp_kw"],
                        is_active=True,
                    )
                )
            else:
                inv_obj.sr_no = spec["sr_no"]
                inv_obj.inverter_capacity_kw = spec["inverter_capacity_kw"]
                inv_obj.total_modules = spec["total_modules"]
                inv_obj.module_wp_kw = spec["module_wp_kw"]
                inv_obj.is_active = True
                to_update_inv.append(inv_obj)
        if to_create_inv:
            DgprInverter.objects.bulk_create(to_create_inv)
        if to_update_inv:
            DgprInverter.objects.bulk_update(
                to_update_inv,
                ["sr_no", "inverter_capacity_kw", "total_modules", "module_wp_kw", "is_active"],
            )
        inv_map = {
            inv.name: inv
            for inv in DgprInverter.objects.filter(site=site, name__in=inv_names)
        }

        existing_recs = {
            rec.date: rec
            for rec in DgprDailyRecord.objects.filter(site=site, date__in=all_active_dates)
        }
        to_create_rec = []
        to_update_rec = []
        for d in all_active_dates:
            irr_val = irr_by_date.get(d, 0.0)
            net_val = net_by_date.get(d, 0.0)
            rec_obj = existing_recs.get(d)
            if rec_obj is None:
                to_create_rec.append(
                    DgprDailyRecord(
                        site=site,
                        date=d,
                        irradiation=irr_val,
                        net_billed=net_val,
                        updated_by=user,
                    )
                )
            else:
                rec_obj.irradiation = irr_val
                rec_obj.net_billed = net_val
                rec_obj.updated_by = user
                to_update_rec.append(rec_obj)
        if to_create_rec:
            DgprDailyRecord.objects.bulk_create(to_create_rec)
        if to_update_rec:
            DgprDailyRecord.objects.bulk_update(to_update_rec, ["irradiation", "net_billed", "updated_by"])
        rec_map = {
            rec.date: rec
            for rec in DgprDailyRecord.objects.filter(site=site, date__in=all_active_dates)
        }

        existing_gens = {
            (ig.daily_record_id, ig.inverter_id): ig
            for ig in DgprInverterGeneration.objects.filter(daily_record__in=rec_map.values())
        }
        to_create_gen = []
        to_update_gen = []
        for d in all_active_dates:
            rec_obj = rec_map[d]
            for inv_name, inv_obj in inv_map.items():
                val = inv_readings.get((d, inv_name))
                cval = clean_readings.get((d, inv_name))
                if val is None and cval is None:
                    continue
                ig = existing_gens.get((rec_obj.id, inv_obj.id))
                if ig is None:
                    to_create_gen.append(
                        DgprInverterGeneration(
                            daily_record=rec_obj,
                            inverter=inv_obj,
                            generation_kwh=val,
                            modules_cleaned=cval,
                        )
                    )
                else:
                    changed = False
                    if val is not None and ig.generation_kwh != val:
                        ig.generation_kwh = val
                        changed = True
                    if cval is not None and ig.modules_cleaned != cval:
                        ig.modules_cleaned = cval
                        changed = True
                    if changed:
                        to_update_gen.append(ig)
        if to_create_gen:
            DgprInverterGeneration.objects.bulk_create(to_create_gen)
        if to_update_gen:
            DgprInverterGeneration.objects.bulk_update(to_update_gen, ["generation_kwh", "modules_cleaned"])

    first_d = all_active_dates[0]
    return {
        "year": first_d.year,
        "month": first_d.month,
        "inverters": len(inv_map),
        "days": len(all_active_dates),
    }
