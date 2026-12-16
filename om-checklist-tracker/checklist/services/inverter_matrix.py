from __future__ import annotations

from datetime import timedelta
from io import BytesIO
from pathlib import Path
import re

from django.db import transaction
from django.db.models import Max
from django.utils import timezone
from openpyxl import Workbook, load_workbook
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from checklist.models import ChecklistItem, ChecklistTemplate, SiteChecklist
from checklist.services.workbook_import import _extract_dropdown_info


def _lookup_col_dropdown(dv_ranges, col_options, row_idx_1b: int, col_0b: int | None) -> str:
    """Return the most specific Excel list DataValidation options string for (row_idx_1b, col_0b)."""
    if col_0b is None:
        return ""
    matches = [
        (max_r - min_r, opts)
        for min_r, max_r, min_c, max_c, opts in dv_ranges
        if min_r <= row_idx_1b <= max_r and min_c <= col_0b <= max_c
    ]
    if matches:
        matches.sort(key=lambda pair: pair[0])
        return matches[0][1]
    return col_options.get(col_0b, "")


def _clean_text(val) -> str:
    if val is None:
        return ""
    return str(val).strip()


def _parse_float(val, raw_val=None) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return round(float(val), 4)
    txt = _clean_text(val)
    if txt:
        try:
            return round(float(txt), 4)
        except ValueError:
            pass
    raw_txt = _clean_text(raw_val)
    m_const = re.fullmatch(r"=\s*(-?\d+(?:\.\d+)?)", raw_txt)
    if m_const:
        return round(float(m_const.group(1)), 4)
    return None


def _parse_int_or_float(val, raw_val=None):
    num = _parse_float(val, raw_val=raw_val)
    if num is None:
        return None
    if abs(num - round(num)) < 1e-6:
        return int(round(num))
    return num


def _fmt_num_text(num) -> str:
    if num is None:
        return "0"
    val = round(float(num), 4)
    if abs(val - round(val)) < 1e-6:
        return str(int(round(val)))
    return f"{val:.4f}".rstrip("0").rstrip(".")


def _parse_pv_no(label: str, fallback: int) -> int:
    m = re.search(r"(\d+)", label or "")
    return int(m.group(1)) if m else fallback


def _merged_value_lookup(ws) -> dict[tuple[int, int], str]:
    """Return {(row, col): top_left_text} for every merged cell range on ws."""
    lookup = {}
    for m_range in ws.merged_cells.ranges:
        top_val = _clean_text(ws.cell(m_range.min_row, m_range.min_col).value)
        for r in range(m_range.min_row, m_range.max_row + 1):
            for c in range(m_range.min_col, m_range.max_col + 1):
                lookup[(r, c)] = top_val
    return lookup


def _find_header_row(ws, max_scan: int = 10) -> int | None:
    for r in range(1, min(ws.max_row, max_scan) + 1):
        row_text = " ".join(_clean_text(ws.cell(r, c).value).lower() for c in range(1, min(ws.max_column, 8) + 1))
        if "inverter input" in row_text or ("mppt" in row_text and "module" in row_text) or ("pv" in row_text and "module" in row_text):
            return r
    return None


def parse_inverter_matrix_workbook(file_or_path) -> dict:
    """
    Parse an uploaded multi-sheet Inverter workbook (INVERTER1..N + optional Healthiness Check).

    Returns:
      {
        "site_banner": str,
        "plant_type": str,
        "inverters": [
          {
            "key": "inv_1",
            "sheet_name": "INVERTER1",
            "title": "Inverter No.1",
            "col_label": "Inverter No.1",
            "rows": [
              {
                "pv_no": 1,
                "pv_label": "PV1",
                "mppt_no": "1",
                "modules": 28 | None,
                "module_kw": 0.55,
                "connected_kw": 15.4,
                "string_config": "Series" | "Parallel",
                "is_spare": bool,
              },
              ...
            ],
          },
          ...
        ],
        "healthiness_rows": [
          {"inverter_no": "Inverter 1", "modules": 840, "module_kw": 0.55, "connected_kw": 462.0},
          ...
        ],
        "has_healthiness_sheet": bool,
      }
    """
    if isinstance(file_or_path, (str, Path)):
        raw_bytes = Path(file_or_path).read_bytes()
    else:
        if hasattr(file_or_path, "seek"):
            file_or_path.seek(0)
        raw_bytes = file_or_path.read()
        if hasattr(file_or_path, "seek"):
            file_or_path.seek(0)

    wb_vals = load_workbook(BytesIO(raw_bytes), data_only=True)
    wb_raw = load_workbook(BytesIO(raw_bytes), data_only=False)

    inverters = []
    healthiness_rows = []
    has_healthiness_sheet = False
    site_banner = ""
    plant_type = ""

    for idx, sheet_name in enumerate(wb_vals.sheetnames, start=1):
        ws_val = wb_vals[sheet_name]
        ws_raw = wb_raw[sheet_name]
        sheet_clean = sheet_name.strip()
        low_name = sheet_clean.lower()
        inv_hdr_row = _find_header_row(ws_val)

        if "healthiness" in low_name or (idx == 1 and inv_hdr_row is None):
            has_healthiness_sheet = True
            if not site_banner:
                site_banner = _clean_text(ws_val.cell(1, 1).value)
            if not plant_type:
                plant_type = _clean_text(ws_val.cell(2, 1).value)
            hdr_r = 3
            for r in range(1, min(ws_val.max_row, 8) + 1):
                if "inverter no" in _clean_text(ws_val.cell(r, 1).value).lower():
                    hdr_r = r
                    break
            col_options, dv_ranges = _extract_dropdown_info(ws_raw, wb_vals, ws_raw)
            status_col_0b = None
            fault_col_0b = None
            freq_col_0b = None
            for c in range(1, ws_val.max_column + 1):
                ht = _clean_text(ws_val.cell(hdr_r, c).value).lower()
                if "status" in ht and status_col_0b is None:
                    status_col_0b = c - 1
                elif "freq" in ht and freq_col_0b is None:
                    freq_col_0b = c - 1
                elif ("fault" in ht or "remark" in ht) and fault_col_0b is None:
                    fault_col_0b = c - 1
            if status_col_0b is None:
                status_col_0b = 4
            for r in range(hdr_r + 1, ws_val.max_row + 1):
                inv_label = _clean_text(ws_val.cell(r, 1).value)
                if not inv_label:
                    continue
                mods = _parse_int_or_float(ws_val.cell(r, 2).value, ws_raw.cell(r, 2).value)
                mod_kw = _parse_float(ws_val.cell(r, 3).value, ws_raw.cell(r, 3).value)
                conn_kw = _parse_float(ws_val.cell(r, 4).value, ws_raw.cell(r, 4).value)
                if conn_kw is None and mods is not None and mod_kw is not None:
                    conn_kw = round(float(mods) * float(mod_kw), 4)
                status_choices = _lookup_col_dropdown(dv_ranges, col_options, r, status_col_0b)
                if not status_choices:
                    reserved = {c for c in (fault_col_0b, freq_col_0b) if c is not None}
                    for col_idx, opts in col_options.items():
                        if col_idx >= 4 and col_idx not in reserved and opts:
                            status_choices = opts
                            break
                fault_choices = _lookup_col_dropdown(dv_ranges, col_options, r, fault_col_0b)
                freq_choices = _lookup_col_dropdown(dv_ranges, col_options, r, freq_col_0b)
                healthiness_rows.append({
                    "inverter_no": inv_label,
                    "modules": mods or 0,
                    "module_kw": mod_kw if mod_kw is not None else 0.55,
                    "connected_kw": conn_kw if conn_kw is not None else 0.0,
                    "status_choices": status_choices,
                    "fault_choices": fault_choices,
                    "freq_choices": freq_choices,
                })
            continue

        merged_vals = _merged_value_lookup(ws_val)
        hdr_row = inv_hdr_row or 4
        banner_1 = _clean_text(ws_val.cell(1, 1).value)
        banner_2 = _clean_text(ws_val.cell(2, 1).value)
        inv_title = _clean_text(ws_val.cell(3, 1).value) if hdr_row >= 4 else ""
        if banner_1 and not site_banner:
            site_banner = banner_1
        if banner_2 and not plant_type:
            plant_type = banner_2
        if (
            not inv_title
            or "inverter input" in inv_title.lower()
            or (
                re.fullmatch(r"inverter\s*(?:no\.?)?\s*\d+", inv_title.lower())
                and not re.fullmatch(r"(?:inv|inverter)[\s_-]*\d+", low_name)
            )
        ):
            inv_title = sheet_clean

        rows = []
        last_mppt = ""
        seq_fallback = 1
        for r in range(hdr_row + 1, ws_val.max_row + 1):
            pv_label = _clean_text(ws_val.cell(r, 1).value)
            if not pv_label:
                continue
            mppt_val = merged_vals.get((r, 2)) or _clean_text(ws_val.cell(r, 2).value)
            if mppt_val:
                last_mppt = mppt_val
            else:
                mppt_val = last_mppt

            modules = _parse_int_or_float(ws_val.cell(r, 3).value, ws_raw.cell(r, 3).value)
            module_kw = _parse_float(ws_val.cell(r, 4).value, ws_raw.cell(r, 4).value)
            if module_kw is None:
                module_kw = 0.0
            raw_conn = _parse_float(ws_val.cell(r, 5).value, ws_raw.cell(r, 5).value)
            if modules is None or modules <= 0:
                connected_kw = 0.0
            elif raw_conn is not None and raw_conn > 0:
                connected_kw = raw_conn
            else:
                connected_kw = round(float(modules) * float(module_kw), 4)

            str_cfg = _clean_text(ws_val.cell(r, 6).value)
            if not str_cfg:
                raw_cfg = _clean_text(ws_raw.cell(r, 6).value)
                if raw_cfg.startswith("=") and modules is not None:
                    str_cfg = "Series" if float(modules) <= 28 else "Parallel"
                else:
                    str_cfg = "Series" if (modules is not None and float(modules) <= 28) else "Parallel"

            pv_no = _parse_pv_no(pv_label, seq_fallback)
            seq_fallback = pv_no + 1
            rows.append({
                "pv_no": pv_no,
                "pv_label": pv_label,
                "mppt_no": mppt_val,
                "modules": modules,
                "module_kw": module_kw,
                "connected_kw": connected_kw,
                "string_config": str_cfg,
                "is_spare": connected_kw <= 0,
            })

        if not rows:
            continue

        inv_index = len(inverters) + 1
        inverters.append({
            "key": f"inv_{inv_index}",
            "sheet_name": sheet_name.strip()[:31],
            "title": inv_title,
            "col_label": inv_title,
            "rows": rows,
        })

    wb_vals.close()
    wb_raw.close()

    if not inverters:
        raise ValueError(
            "No inverter worksheets found. Put the Inverter Healthiness sheet first, followed by one or more inverter sheets."
        )

    if not healthiness_rows:
        for idx, inv in enumerate(inverters, start=1):
            tot_mods = sum((r["modules"] or 0) for r in inv["rows"] if not r["is_spare"])
            tot_kw = round(sum(float(r["connected_kw"] or 0) for r in inv["rows"]), 2)
            first_mkw = next((r["module_kw"] for r in inv["rows"] if (r["module_kw"] or 0) > 0), 0.55)
            healthiness_rows.append({
                "inverter_no": inv.get("title") or inv.get("sheet_name") or f"Inverter {idx}",
                "modules": int(round(tot_mods)) if abs(tot_mods - round(tot_mods)) < 1e-6 else round(tot_mods, 2),
                "module_kw": first_mkw,
                "connected_kw": tot_kw,
            })

    return {
        "site_banner": site_banner,
        "plant_type": plant_type,
        "inverters": inverters,
        "healthiness_rows": healthiness_rows,
        "has_healthiness_sheet": has_healthiness_sheet,
    }


def _row_standard_text(row: dict) -> str:
    if row.get("is_spare"):
        return f"MPPT {row.get('mppt_no') or '-'} | Connected Capacity: 0 kW | Spare"
    return (
        f"MPPT {row.get('mppt_no') or '-'} | "
        f"Modules: {_fmt_num_text(row.get('modules'))} | "
        f"Module kW: {_fmt_num_text(row.get('module_kw'))} | "
        f"Connected Capacity: {_fmt_num_text(row.get('connected_kw'))} kW | "
        f"{row.get('string_config') or 'Series'}"
    )


def _create_healthiness_template(base_name: str, parsed: dict) -> ChecklistTemplate:
    h_name = f"{base_name} - Healthiness Check"[:160]
    next_ver = (ChecklistTemplate.objects.filter(name=h_name).aggregate(Max("version"))["version__max"] or 0) + 1
    h_tmpl = ChecklistTemplate.objects.create(
        name=h_name,
        category="Inverters",
        company=parsed.get("site_banner", "")[:200],
        equipment_name=parsed.get("plant_type", "")[:200],
        template_kind=ChecklistTemplate.TemplateKind.HEALTHINESS,
        matrix_spec={
            "site_banner": parsed.get("site_banner", ""),
            "plant_type": parsed.get("plant_type", ""),
            "rows": parsed.get("healthiness_rows", []),
        },
        version=next_ver,
        active=True,
    )
    cp_no = 1
    for h_row in parsed.get("healthiness_rows", []):
        inv_lbl = h_row.get("inverter_no") or f"Inverter {cp_no}"
        std = (
            f"Modules: {_fmt_num_text(h_row.get('modules'))} | "
            f"Module kW: {_fmt_num_text(h_row.get('module_kw'))} | "
            f"Connected Capacity: {_fmt_num_text(h_row.get('connected_kw'))} kW"
        )
        status_choices = (h_row.get("status_choices") or "Operational,Non Operational").strip()
        ChecklistItem.objects.create(
            template=h_tmpl,
            section=inv_lbl,
            checkpoint_no=cp_no,
            description=f"{inv_lbl} — Status",
            standard=std,
            method="SCADA / Visual",
            frequency="Daily",
            answer_type=ChecklistItem.AnswerType.CHOICES,
            choices=status_choices,
            required=True,
            position=cp_no,
            active=True,
        )
        cp_no += 1
        fault_choices = (h_row.get("fault_choices") or "").strip()
        ChecklistItem.objects.create(
            template=h_tmpl,
            section=inv_lbl,
            checkpoint_no=cp_no,
            description=f"{inv_lbl} — Faults If Any (Describe Fault)",
            standard="Leave blank if no fault",
            method="SCADA / Visual",
            frequency="Daily",
            answer_type=ChecklistItem.AnswerType.CHOICES if fault_choices else ChecklistItem.AnswerType.TEXT,
            choices=fault_choices,
            required=False,
            position=cp_no,
            active=True,
        )
        cp_no += 1
        freq_choices = (h_row.get("freq_choices") or "").strip()
        ChecklistItem.objects.create(
            template=h_tmpl,
            section=inv_lbl,
            checkpoint_no=cp_no,
            description=f"{inv_lbl} — Fault Frequency in a day",
            standard="Numeric count if faults occurred",
            method="SCADA Log",
            frequency="Daily",
            answer_type=ChecklistItem.AnswerType.CHOICES if freq_choices else ChecklistItem.AnswerType.NUMBER,
            choices=freq_choices,
            unit="" if freq_choices else "times/day",
            required=False,
            position=cp_no,
            active=True,
        )
        cp_no += 1
    return h_tmpl


@transaction.atomic
def create_inverter_matrix_templates(
    parsed: dict,
    base_name: str,
    sites=None,
    *,
    create_healthiness: bool = True,
) -> tuple[ChecklistTemplate, ChecklistTemplate | None]:
    """Create the Inverter Matrix template (+ optional prerequisite Healthiness Check) and link sites."""
    clean_name = (base_name or "").strip()[:160] or "Inverter Checklist"
    next_ver = (ChecklistTemplate.objects.filter(name=clean_name).aggregate(Max("version"))["version__max"] or 0) + 1

    healthiness_tmpl = (
        _create_healthiness_template(clean_name, parsed)
        if create_healthiness and parsed.get("healthiness_rows")
        else None
    )

    matrix_tmpl = ChecklistTemplate.objects.create(
        name=clean_name,
        category="Inverters",
        company=parsed.get("site_banner", "")[:200],
        equipment_name=parsed.get("plant_type", "")[:200],
        template_kind=ChecklistTemplate.TemplateKind.INVERTER_MATRIX,
        matrix_spec={},
        version=next_ver,
        active=True,
    )

    cp_no = 1
    stored_inverters = []
    for inv in parsed["inverters"]:
        inv_copy = {
            "key": inv["key"],
            "sheet_name": inv["sheet_name"],
            "title": inv["title"],
            "col_label": inv["col_label"],
            "rows": [],
        }
        for row in inv["rows"]:
            item = ChecklistItem.objects.create(
                template=matrix_tmpl,
                section=inv["title"],
                checkpoint_no=cp_no,
                description=f"{inv['title']} · {row['pv_label']} - Status Check",
                standard=_row_standard_text(row),
                method="Visual / SCADA",
                frequency="Daily",
                answer_type=ChecklistItem.AnswerType.CHOICES,
                choices="Operational,Non Operational,Spare",
                required=not row.get("is_spare", False),
                position=cp_no,
                active=True,
            )
            row_copy = dict(row)
            row_copy["item_id"] = item.id
            inv_copy["rows"].append(row_copy)
            cp_no += 1
        stored_inverters.append(inv_copy)

    matrix_tmpl.matrix_spec = {
        "site_banner": parsed.get("site_banner", ""),
        "plant_type": parsed.get("plant_type", ""),
        "healthiness_template_id": healthiness_tmpl.id if healthiness_tmpl else None,
        "inverters": stored_inverters,
    }
    matrix_tmpl.save(update_fields=["matrix_spec"])

    if sites:
        for site in sites:
            next_pos = (site.checklists.aggregate(Max("position"))["position__max"] or 0) + 1
            if healthiness_tmpl is not None:
                SiteChecklist.objects.get_or_create(
                    site=site,
                    template=healthiness_tmpl,
                    defaults={"category": "Inverters", "position": next_pos, "active": True},
                )
                next_pos += 1
            SiteChecklist.objects.get_or_create(
                site=site,
                template=matrix_tmpl,
                defaults={"category": "Inverters", "position": next_pos, "active": True},
            )

    return matrix_tmpl, healthiness_tmpl


@transaction.atomic
def replace_previous_checklists(
    new_matrix_tmpl: ChecklistTemplate,
    target_template_ids: list[int] | list[str],
    *,
    new_healthiness_tmpl: ChecklistTemplate | None = None,
) -> list[str]:
    """
    Replace selected previously uploaded checklists with new_matrix_tmpl WITHOUT deleting
    any historical Submission, Answer, or ChecklistItem records in the database.
    """
    clean_ids = []
    for raw_id in target_template_ids or []:
        if str(raw_id).isdigit():
            clean_ids.append(int(raw_id))
    if not clean_ids:
        return []

    exclude_ids = {new_matrix_tmpl.pk}
    if new_healthiness_tmpl is not None:
        exclude_ids.add(new_healthiness_tmpl.pk)

    old_templates = list(
        ChecklistTemplate.objects.filter(pk__in=clean_ids)
        .exclude(pk__in=exclude_ids)
        .prefetch_related("site_checklists__site")
    )
    if not old_templates:
        return []

    now = timezone.now()
    replaced_names = []
    sites_to_link = {}

    for old_tmpl in old_templates:
        replaced_names.append(old_tmpl.name)
        sc_links = list(old_tmpl.site_checklists.select_related("site"))
        active_links = [sc for sc in sc_links if sc.active] or sc_links
        for sc in active_links:
            sites_to_link.setdefault(sc.site_id, sc.site)

        old_tmpl.active = False
        old_tmpl.superseded_by = new_matrix_tmpl
        old_tmpl.replaced_at = now
        old_tmpl.save(update_fields=["active", "superseded_by", "replaced_at"])
        SiteChecklist.objects.filter(template=old_tmpl).update(active=False)

        old_health_id = (old_tmpl.matrix_spec or {}).get("healthiness_template_id")
        if old_health_id and old_health_id not in exclude_ids:
            old_health = ChecklistTemplate.objects.filter(pk=old_health_id).first()
            if old_health is not None:
                old_health.active = False
                old_health.superseded_by = new_healthiness_tmpl or new_matrix_tmpl
                old_health.replaced_at = now
                old_health.save(update_fields=["active", "superseded_by", "replaced_at"])
                SiteChecklist.objects.filter(template=old_health).update(active=False)

    for site in sites_to_link.values():
        next_pos = (site.checklists.aggregate(Max("position"))["position__max"] or 0) + 1
        if new_healthiness_tmpl is not None:
            sc_h, created_h = SiteChecklist.objects.get_or_create(
                site=site,
                template=new_healthiness_tmpl,
                defaults={"category": "Inverters", "position": next_pos, "active": True},
            )
            if not created_h and not sc_h.active:
                sc_h.active = True
                sc_h.position = next_pos
                sc_h.save(update_fields=["active", "position"])
            next_pos += 1
        sc_m, created_m = SiteChecklist.objects.get_or_create(
            site=site,
            template=new_matrix_tmpl,
            defaults={"category": "Inverters", "position": next_pos, "active": True},
        )
        if not created_m and not sc_m.active:
            sc_m.active = True
            sc_m.position = next_pos
            sc_m.save(update_fields=["active", "position"])

    return replaced_names


@transaction.atomic
def sync_inverter_matrix_template(template: ChecklistTemplate, updated_spec: dict) -> ChecklistTemplate:
    """
    Persist Admin edits to an Inverter Matrix template (added/removed inverters & PVs,
    edited capacities, Spare toggles) while keeping existing ChecklistItem IDs & audit history.
    """
    inverters = updated_spec.get("inverters") or []
    if not inverters:
        raise ValueError("Keep at least one inverter in the matrix.")

    existing_items = {it.id: it for it in template.items.all()}
    max_cp = max((it.checkpoint_no for it in existing_items.values()), default=0)
    # Shift active checkpoint_nos above max temporarily to avoid UniqueConstraint collisions during reorder
    offset = max_cp + 10000
    for it in existing_items.values():
        ChecklistItem.objects.filter(pk=it.pk).update(checkpoint_no=it.checkpoint_no + offset)
    for it in existing_items.values():
        it.checkpoint_no += offset

    active_item_ids = set()
    next_cp = 1
    normalized_inverters = []

    for inv_idx, inv in enumerate(inverters, start=1):
        title = (inv.get("title") or f"Inverter No.{inv_idx}").strip()[:160]
        sheet_name = (inv.get("sheet_name") or f"INVERTER {inv_idx}").strip()[:31]
        inv_rows_in = inv.get("rows") or []
        if not inv_rows_in:
            raise ValueError(f"{title} must have at least one PV input row.")

        norm_rows = []
        for r_idx, raw_row in enumerate(inv_rows_in, start=1):
            pv_label = (raw_row.get("pv_label") or f"PV{r_idx}").strip()[:40]
            pv_no = _parse_pv_no(pv_label, r_idx)
            mppt_no = (raw_row.get("mppt_no") or "").strip()[:30]
            modules = _parse_int_or_float(raw_row.get("modules"))
            module_kw = _parse_float(raw_row.get("module_kw"))
            if module_kw is None:
                module_kw = 0.55
            connected_kw = 0.0 if (modules is None or modules <= 0) else round(float(modules) * float(module_kw), 4)
            is_spare = bool(raw_row.get("is_spare")) or (connected_kw <= 0)
            string_config = (raw_row.get("string_config") or "Series").strip() or "Series"

            norm_row = {
                "pv_no": pv_no,
                "pv_label": pv_label,
                "mppt_no": mppt_no,
                "modules": modules,
                "module_kw": module_kw,
                "connected_kw": connected_kw,
                "string_config": string_config,
                "is_spare": is_spare,
            }

            raw_item_id = raw_row.get("item_id")
            item_obj = existing_items.get(int(raw_item_id)) if raw_item_id and str(raw_item_id).isdigit() else None
            if item_obj is not None and item_obj.id in active_item_ids:
                item_obj = None

            if item_obj is not None:
                item_obj.section = title
                item_obj.checkpoint_no = next_cp
                item_obj.description = f"{title} · {pv_label} - Status Check"
                item_obj.standard = _row_standard_text(norm_row)
                item_obj.choices = "Operational,Non Operational,Spare"
                item_obj.answer_type = ChecklistItem.AnswerType.CHOICES
                item_obj.required = not is_spare
                item_obj.position = next_cp
                item_obj.active = True
                item_obj.save()
            else:
                item_obj = ChecklistItem.objects.create(
                    template=template,
                    section=title,
                    checkpoint_no=next_cp,
                    description=f"{title} · {pv_label} - Status Check",
                    standard=_row_standard_text(norm_row),
                    method="Visual / SCADA",
                    frequency="Daily",
                    answer_type=ChecklistItem.AnswerType.CHOICES,
                    choices="Operational,Non Operational,Spare",
                    required=not is_spare,
                    position=next_cp,
                    active=True,
                )
            active_item_ids.add(item_obj.id)
            norm_row["item_id"] = item_obj.id
            norm_rows.append(norm_row)
            next_cp += 1

        normalized_inverters.append({
            "key": f"inv_{inv_idx}",
            "sheet_name": sheet_name,
            "title": title,
            "col_label": title,
            "rows": norm_rows,
        })

    # Deactivate removed items safely without deleting historical Answer rows
    for old_id, old_item in existing_items.items():
        if old_id not in active_item_ids:
            old_item.checkpoint_no = next_cp
            old_item.position = next_cp
            old_item.required = False
            old_item.active = False
            old_item.save(update_fields=["checkpoint_no", "position", "required", "active"])
            next_cp += 1

    old_spec = template.matrix_spec or {}
    template.company = (updated_spec.get("site_banner") or "").strip()[:200]
    template.equipment_name = (updated_spec.get("plant_type") or "").strip()[:200]
    template.matrix_spec = {
        "site_banner": (updated_spec.get("site_banner") or "").strip(),
        "plant_type": (updated_spec.get("plant_type") or "").strip(),
        "healthiness_template_id": old_spec.get("healthiness_template_id"),
        "inverters": normalized_inverters,
    }
    template.save(update_fields=["name", "active", "company", "equipment_name", "matrix_spec"])
    return template


def build_matrix_pages(
    template: ChecklistTemplate,
    *,
    values: dict | None = None,
    comments: dict | None = None,
    answers_by_item_id: dict | None = None,
    max_per_page: int = 7,
) -> dict:
    """
    Chunk inverters into pages of up to max_per_page (7) columns aligned by PV input number.
    """
    spec = template.matrix_spec or {}
    inverters = spec.get("inverters") or []
    values = values or {}
    comments = comments or {}
    answers_by_item_id = answers_by_item_id or {}

    pages = []
    active_count = 0
    spare_count = 0
    total_inverters = len(inverters)
    total_pages = max(1, (total_inverters + max_per_page - 1) // max_per_page)

    for page_idx in range(0, max(1, total_inverters), max_per_page):
        chunk = inverters[page_idx : page_idx + max_per_page]
        pv_order = []
        seen_pv = set()
        chunk_maps = []
        for inv in chunk:
            by_pv = {}
            for row in inv.get("rows", []):
                pv_key = int(row.get("pv_no") or 0)
                if pv_key not in seen_pv:
                    seen_pv.add(pv_key)
                    pv_order.append((pv_key, row.get("pv_label") or f"PV{pv_key}"))
                by_pv[pv_key] = row
            chunk_maps.append(by_pv)

        pv_order.sort(key=lambda pair: (pair[0], pair[1]))
        matrix_rows = []
        for pv_key, pv_label in pv_order:
            cells = []
            for by_pv in chunk_maps:
                raw_cell = by_pv.get(pv_key)
                if raw_cell is None:
                    cells.append(None)
                    continue
                item_id = raw_cell.get("item_id")
                is_spare = bool(raw_cell.get("is_spare"))
                if is_spare:
                    spare_count += 1
                else:
                    active_count += 1

                val = ""
                comment = ""
                if item_id in answers_by_item_id:
                    ans = answers_by_item_id[item_id]
                    val = (ans.value or "").strip()
                    comment = (ans.comment or "").strip()
                elif str(item_id) in values or item_id in values:
                    val = str(values.get(str(item_id), values.get(item_id, "")) or "").strip()
                    comment = str(comments.get(str(item_id), comments.get(item_id, "")) or "").strip()
                if is_spare and not val:
                    val = "Spare"

                cells.append({
                    **raw_cell,
                    "val": val,
                    "comment": comment,
                    "tooltip": _row_standard_text(raw_cell),
                })
            matrix_rows.append({"pv_no": pv_key, "pv_label": pv_label, "cells": cells})

        page_num = (page_idx // max_per_page) + 1
        start_num = page_idx + 1
        end_num = page_idx + len(chunk)
        pages.append({
            "page_num": page_num,
            "total_pages": total_pages,
            "range_label": f"Inverters {start_num}–{end_num}" if chunk else "Inverters",
            "inverters": chunk,
            "rows": matrix_rows,
        })

    return {
        "site_banner": spec.get("site_banner") or "",
        "plant_type": spec.get("plant_type") or "",
        "pages": pages,
        "total_pages": total_pages,
        "total_inverters": total_inverters,
        "active_cells_count": active_count,
        "spare_cells_count": spare_count,
    }


def collect_inverter_matrix_post(request, template: ChecklistTemplate) -> tuple[dict, str, list[str]]:
    """Collect posted matrix statuses & comments, forcing Spare on fixed Spare cells."""
    spec = template.matrix_spec or {}
    items_by_id = {it.id: it for it in template.items.filter(active=True)}
    spare_ids = set()
    cell_labels = {}
    for inv in spec.get("inverters") or []:
        inv_title = inv.get("title") or "Inverter"
        for row in inv.get("rows") or []:
            iid = row.get("item_id")
            if not iid:
                continue
            cell_labels[iid] = f"{inv_title} {row.get('pv_label') or ''}".strip()
            if row.get("is_spare"):
                spare_ids.add(iid)

    values = {}
    missing = []
    for iid, item in items_by_id.items():
        if iid in spare_ids:
            values[str(iid)] = {"value": "Spare", "comment": ""}
            continue
        raw_val = (request.POST.get(f"item_{iid}", "") or "").strip()
        raw_comment = (request.POST.get(f"comment_{iid}", "") or "").strip()
        if raw_val not in {"Operational", "Non Operational"}:
            missing.append(cell_labels.get(iid, str(item.checkpoint_no)))
            raw_val = ""
        values[str(iid)] = {"value": raw_val, "comment": raw_comment}

    remarks = (request.POST.get("remarks", "") or "").strip()
    return values, remarks, missing


def _write_inverter_sheet_base(
    ws,
    *,
    site_banner: str,
    plant_type: str,
    inv: dict,
    extra_col_labels: list[str],
):
    """Write Workbook 1's header rows, MPPT vertical merges, =C*D formulas, and metadata columns."""
    inv_rows = inv.get("rows") or []
    last_col = 6 + len(extra_col_labels)

    HDR_FILL = PatternFill("solid", fgColor="D9E1F2")
    BANNER_FILL = PatternFill("solid", fgColor="EEF4F0")
    TITLE_FONT = Font(bold=True, size=11, color="123B32")
    SUB_FONT = Font(bold=True, size=10, color="19352F")
    HDR_FONT = Font(bold=True, size=9.5, color="19352F")
    BODY_FONT = Font(size=9.5, color="19352F")
    CENTER = Alignment(horizontal="center", vertical="center", wrap_text=True)
    THIN = Side(style="thin", color="64748B")
    BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)

    for r_num, text, fnt in (
        (1, site_banner, TITLE_FONT),
        (2, plant_type, SUB_FONT),
        (3, inv.get("title") or inv.get("sheet_name") or "Inverter", SUB_FONT),
    ):
        if last_col > 1:
            ws.merge_cells(start_row=r_num, start_column=1, end_row=r_num, end_column=last_col)
        c = ws.cell(r_num, 1, text)
        c.font = fnt
        c.alignment = CENTER
        for ci in range(1, last_col + 1):
            ws.cell(r_num, ci).fill = BANNER_FILL
            ws.cell(r_num, ci).border = BORDER
        ws.row_dimensions[r_num].height = 20

    base_headers = [
        "Inverter Input No.",
        "MPPT No.",
        "Total Modules Connected (nos)",
        "Module Capacity (KW)",
        "Connected Capacity (KW)",
        "String Configuration",
    ]
    all_headers = base_headers + extra_col_labels
    for ci, h_text in enumerate(all_headers, start=1):
        c = ws.cell(4, ci, h_text)
        c.font = HDR_FONT
        c.fill = HDR_FILL
        c.alignment = CENTER
        c.border = BORDER
    ws.row_dimensions[4].height = 28

    col_widths = [18, 12, 20, 18, 20, 18] + [14 for _ in extra_col_labels]
    for ci, w in enumerate(col_widths, start=1):
        ws.column_dimensions[get_column_letter(ci)].width = w

    mppt_groups = []
    cur_mppt = None
    cur_start = None
    for idx, row in enumerate(inv_rows, start=5):
        ws.row_dimensions[idx].height = 19
        mods = row.get("modules")
        mod_kw = row.get("module_kw")
        c1 = ws.cell(idx, 1, row.get("pv_label") or f"PV{idx - 4}")
        c2 = ws.cell(idx, 2, int(row["mppt_no"]) if str(row.get("mppt_no") or "").isdigit() else (row.get("mppt_no") or ""))
        c3 = ws.cell(idx, 3, mods if (mods is not None and mods > 0) else None)
        c4 = ws.cell(idx, 4, mod_kw if mod_kw is not None else 0.55)
        c5 = ws.cell(idx, 5, f"=C{idx}*D{idx}" if (mods is not None and mods > 0) else 0)
        c6 = ws.cell(idx, 6, "" if row.get("is_spare") else (row.get("string_config") or "Series"))
        for cell in (c1, c2, c3, c4, c5, c6):
            cell.font = BODY_FONT
            cell.alignment = CENTER
            cell.border = BORDER
        c4.number_format = "0.00"
        c5.number_format = "0.##"

        mppt_str = str(row.get("mppt_no") or "").strip()
        if mppt_str and mppt_str == cur_mppt:
            pass
        else:
            if cur_mppt and cur_start is not None and (idx - 1) > cur_start:
                mppt_groups.append((cur_start, idx - 1))
            cur_mppt = mppt_str
            cur_start = idx
    if cur_mppt and cur_start is not None:
        end_row = 4 + len(inv_rows)
        if end_row > cur_start:
            mppt_groups.append((cur_start, end_row))

    for r_start, r_end in mppt_groups:
        ws.merge_cells(start_row=r_start, start_column=2, end_row=r_end, end_column=2)
        ws.cell(r_start, 2).alignment = CENTER


def _excel_status_fill(val: str):
    low = (val or "").strip().lower()
    if low == "operational":
        return PatternFill("solid", fgColor="E8F5EF")
    if low == "non operational":
        return PatternFill("solid", fgColor="FEE2E2")
    if low == "spare":
        return PatternFill("solid", fgColor="FEF3C7")
    return None


def _unique_sheet_name(used: set[str], raw_title: str) -> str:
    clean = "".join(ch for ch in (raw_title or "Sheet") if ch not in r'[]:*?/\\').strip() or "Sheet"
    cand = clean[:31]
    n = 2
    while cand in used:
        suffix = f" ({n})"
        cand = f"{clean[:31 - len(suffix)]}{suffix}"
        n += 1
    used.add(cand)
    return cand


def build_inverter_daily_workbook_bytes(submission) -> bytes:
    """
    Build the exact Workbook 1 format for a single day's Inverter Matrix submission,
    excluding any Healthiness Check worksheet.
    """
    template = submission.template
    spec = template.matrix_spec or {}
    site_banner = spec.get("site_banner") or submission.site.name
    plant_type = spec.get("plant_type") or submission.equipment_snapshot or template.equipment_name or "Solar PV Plant"
    answers_by_item = {a.item_id: a for a in submission.answers.all()}

    wb = Workbook()
    wb.remove(wb.active)
    used_names = set()
    THIN = Side(style="thin", color="64748B")
    BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
    CENTER = Alignment(horizontal="center", vertical="center", wrap_text=True)
    BODY_FONT = Font(size=9.5, color="19352F")

    for idx, inv in enumerate(spec.get("inverters") or [], start=1):
        ws = wb.create_sheet(_unique_sheet_name(used_names, inv.get("sheet_name") or f"INVERTER {idx}"))
        _write_inverter_sheet_base(
            ws,
            site_banner=site_banner,
            plant_type=plant_type,
            inv=inv,
            extra_col_labels=[f"Status ({submission.checklist_date:%d %b %Y})"],
        )
        for r_offset, row in enumerate(inv.get("rows") or [], start=5):
            ans = answers_by_item.get(row.get("item_id"))
            val = "Spare" if row.get("is_spare") else ((ans.value or "").strip() if ans else "")
            cell = ws.cell(r_offset, 7, val)
            cell.font = BODY_FONT
            cell.alignment = CENTER
            cell.border = BORDER
            fill = _excel_status_fill(val)
            if fill:
                cell.fill = fill
            if ans and (ans.comment or "").strip():
                cell.comment = Comment(ans.comment.strip(), "O&M Operator")

    out = BytesIO()
    wb.save(out)
    return out.getvalue()


def append_inverter_monthly_sheets(
    wb,
    used_names: set[str],
    subs,
    site,
    days,
    *,
    multi_group: bool = False,
    version_label: str = "",
):
    """Append INVERTER1..N monthly sheets (strictly excluding Healthiness Check) to wb."""
    subs_sorted = sorted(subs, key=lambda s: s.checklist_date)
    latest_sub = subs_sorted[-1]
    template = latest_sub.template
    sub_site = latest_sub.site
    spec = template.matrix_spec or {}
    site_banner = spec.get("site_banner") or sub_site.name
    plant_type = spec.get("plant_type") or template.equipment_name or "Solar PV Plant"

    day_answers = {}
    for s in subs_sorted:
        day_answers[s.checklist_date] = {a.item_id: a for a in s.answers.all()}

    THIN = Side(style="thin", color="64748B")
    BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
    CENTER = Alignment(horizontal="center", vertical="center", wrap_text=True)
    BODY_FONT = Font(size=9, color="19352F")
    day_headers = [f"{d:%b}-{d.day}" for d in days]

    for idx, inv in enumerate(spec.get("inverters") or [], start=1):
        base_sheet = inv.get("sheet_name") or f"INVERTER {idx}"
        raw_title = f"{sub_site.name[:10]}-{base_sheet}" if multi_group else base_sheet
        ws = wb.create_sheet(_unique_sheet_name(used_names, raw_title))
        inv_for_sheet = dict(inv)
        if version_label:
            base_inv_title = inv.get("title") or base_sheet
            inv_for_sheet["title"] = f"{base_inv_title} · {version_label} (v{template.version})"
        _write_inverter_sheet_base(
            ws,
            site_banner=site_banner,
            plant_type=plant_type,
            inv=inv_for_sheet,
            extra_col_labels=day_headers,
        )
        for r_offset, row in enumerate(inv.get("rows") or [], start=5):
            item_id = row.get("item_id")
            is_spare = bool(row.get("is_spare"))
            for di, day in enumerate(days):
                col_idx = 7 + di
                ans = day_answers.get(day, {}).get(item_id)
                if day in day_answers:
                    val = "Spare" if is_spare else ((ans.value or "").strip() if ans else "")
                else:
                    val = "Spare" if is_spare else ""
                cell = ws.cell(r_offset, col_idx, val)
                cell.font = BODY_FONT
                cell.alignment = CENTER
                cell.border = BORDER
                fill = _excel_status_fill(val)
                if fill:
                    cell.fill = fill
                if ans and (ans.comment or "").strip():
                    cell.comment = Comment(ans.comment.strip(), "O&M Operator")


def build_inverter_monthly_workbook_bytes(
    submissions,
    site,
    start_date,
    end_date,
    *,
    version_label: str = "",
) -> bytes:
    """
    Build the monthly / date-range Inverter Workbook matching Workbook 1's inverter tabs
    (INVERTER1..N) with one status column per date of the period, strictly excluding Healthiness Check.
    """
    matrix_subs = [
        sub for sub in submissions
        if getattr(sub.template, "template_kind", "") == ChecklistTemplate.TemplateKind.INVERTER_MATRIX
    ]
    total_days = max(1, (end_date - start_date).days + 1)
    days = [start_date + timedelta(days=i) for i in range(total_days)]

    wb = Workbook()
    wb.remove(wb.active)
    used_names = set()

    if not matrix_subs:
        ws = wb.create_sheet("No Data")
        ver_note = f" ({version_label})" if version_label else ""
        ws["A1"] = f"No inverter matrix submissions found{ver_note} for {site.name if site else 'selected sites'} ({start_date:%d %b %Y} – {end_date:%d %b %Y})."
        out = BytesIO()
        wb.save(out)
        return out.getvalue()

    by_site_tmpl = {}
    for sub in matrix_subs:
        by_site_tmpl.setdefault((sub.site_id, sub.template_id), []).append(sub)

    multi_group = len(by_site_tmpl) > 1
    for subs in by_site_tmpl.values():
        append_inverter_monthly_sheets(
            wb,
            used_names,
            subs,
            site,
            days,
            multi_group=multi_group,
            version_label=version_label,
        )

    out = BytesIO()
    wb.save(out)
    return out.getvalue()
