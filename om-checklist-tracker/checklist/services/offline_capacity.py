from __future__ import annotations

import re
from datetime import date

from django.utils import timezone

from checklist.models import ChecklistTemplate, Site, Submission


def _is_non_operational(val: str) -> bool:
    """Return True if an answer value indicates a non-operational / offline status."""
    txt = (val or "").strip().lower()
    if not txt or "spare" in txt:
        return False
    # Check "non operational", "non-operational", "not operational" before plain "operational"
    if re.search(r"\b(non[\s_-]*op\w*|not[\s_-]*op\w*|offline|off|fault\w*|trip\w*|down|damaged|broken)\b", txt):
        return True
    return False


def _row_capacity_kw(row: dict) -> float:
    """Return exact kW DC capacity for a single string row (modules * module_kw)."""
    if row.get("is_spare"):
        return 0.0
    modules = row.get("modules")
    module_kw = row.get("module_kw")
    try:
        m = float(modules) if modules is not None else 0.0
    except (TypeError, ValueError):
        m = 0.0
    try:
        kw = float(module_kw) if module_kw is not None else 0.0
    except (TypeError, ValueError):
        kw = 0.0
    if m <= 0 or kw <= 0:
        return 0.0
    return m * kw


def compute_offline_capacity(
    sites: list[Site] | None = None,
    mode: str = "latest",
    target_date: date | None = None,
) -> dict:
    """
    Compute combined Offline Capacity (kW DC) across sites from Inverter PV Matrix checklists.

    Rules:
    - Uses exact string capacity from sheet columns: modules * module_kw.
    - No double-counting: if an inverter is offline/off (all active strings non-operational
      OR its healthiness row is non-operational), count its full inverter capacity once
      instead of also adding its individual strings.
    - mode: "latest" (latest submission per site), "today", or "date" (exact target_date).
    """
    if sites is None:
        sites = list(Site.objects.all().order_by("name"))

    today = timezone.localdate()
    mode = (mode or "latest").strip().lower()
    if mode == "today":
        target_date = today

    matrix_subs_qs = (
        Submission.objects.filter(
            site__in=sites,
            template__template_kind=ChecklistTemplate.TemplateKind.INVERTER_MATRIX,
        )
        .select_related("site", "template")
        .prefetch_related("answers__item")
        .order_by("-checklist_date", "-submitted_at")
    )
    if mode in ("today", "date") and target_date is not None:
        matrix_subs_qs = matrix_subs_qs.filter(checklist_date=target_date)

    latest_sub_by_site: dict[int, Submission] = {}
    for sub in matrix_subs_qs:
        if sub.site_id not in latest_sub_by_site:
            latest_sub_by_site[sub.site_id] = sub

    total_strings_kw = 0.0
    total_inverters_kw = 0.0
    total_non_op_strings = 0
    total_offline_inverters = 0
    site_results = []

    for site in sites:
        sub = latest_sub_by_site.get(site.id)
        if not sub:
            site_results.append({
                "site_id": site.id,
                "site_name": site.name,
                "offline_kw": 0.0,
                "strings_kw": 0.0,
                "inverters_kw": 0.0,
                "non_op_strings": 0,
                "offline_inverters": 0,
                "checklist_date": None,
                "has_data": False,
            })
            continue

        spec = sub.template.matrix_spec or {}
        inverters = spec.get("inverters") or []
        healthiness_rows = spec.get("healthiness_rows") or []

        # Map answers by item.checkpoint_no and item.section|description (lowercased) for flexible matching
        answers_list = list(sub.answers.all())
        answers_by_key: dict[str, str] = {}
        for ans in answers_list:
            item = ans.item
            cp = str(item.checkpoint_no or "").strip().lower()
            if cp:
                answers_by_key[cp] = ans.value or ""
            sec = str(getattr(item, "section", "") or "").strip().lower()
            desc = str(getattr(item, "description", "") or "").strip().lower()
            if sec and desc:
                answers_by_key[f"{sec}|{desc}"] = ans.value or ""

        # Check healthiness-level inverter status if present
        health_off_names: set[str] = set()
        for hr in healthiness_rows:
            inv_no = (hr.get("inverter_no") or "").strip().lower()
            if not inv_no:
                continue
            for key, val in answers_by_key.items():
                if inv_no in key and "health" in key and _is_non_operational(val):
                    health_off_names.add(inv_no)
                    break

        site_strings_kw = 0.0
        site_inverters_kw = 0.0
        site_non_op_strings = 0
        site_offline_inverters = 0

        for inv in inverters:
            rows = inv.get("rows") or []
            inv_title = (inv.get("title") or inv.get("sheet_name") or "").strip().lower()
            inv_sheet = (inv.get("sheet_name") or "").strip().lower()

            active_rows = [r for r in rows if not r.get("is_spare")]
            inv_total_kw = sum(_row_capacity_kw(r) for r in active_rows)

            non_op_rows_kw = 0.0
            non_op_rows_count = 0

            for r in active_rows:
                row_kw = _row_capacity_kw(r)
                pv_label = str(r.get("pv_label") or f"PV-{r.get('pv_no', '')}").strip().lower()
                cp_key = str(r.get("checkpoint_no") or "").strip().lower()

                val = ""
                if cp_key and cp_key in answers_by_key:
                    val = answers_by_key[cp_key]
                else:
                    # Fallback match by inverter title/sheet + pv label
                    for k, v in answers_by_key.items():
                        if pv_label and pv_label in k and (inv_title in k or inv_sheet in k):
                            val = v
                            break

                if _is_non_operational(val):
                    non_op_rows_kw += row_kw
                    non_op_rows_count += 1

            # Check if entire inverter is offline (no double counting)
            inv_is_off = (
                (inv_title in health_off_names or inv_sheet in health_off_names)
                or (len(active_rows) > 0 and non_op_rows_count == len(active_rows))
            )

            if inv_is_off and inv_total_kw > 0:
                site_inverters_kw += inv_total_kw
                site_offline_inverters += 1
            elif non_op_rows_count > 0:
                site_strings_kw += non_op_rows_kw
                site_non_op_strings += non_op_rows_count

        site_offline_kw = site_strings_kw + site_inverters_kw
        total_strings_kw += site_strings_kw
        total_inverters_kw += site_inverters_kw
        total_non_op_strings += site_non_op_strings
        total_offline_inverters += site_offline_inverters

        site_results.append({
            "site_id": site.id,
            "site_name": site.name,
            "offline_kw": round(site_offline_kw, 2),
            "strings_kw": round(site_strings_kw, 2),
            "inverters_kw": round(site_inverters_kw, 2),
            "non_op_strings": site_non_op_strings,
            "offline_inverters": site_offline_inverters,
            "checklist_date": sub.checklist_date.isoformat(),
            "has_data": True,
        })

    total_offline_kw = total_strings_kw + total_inverters_kw
    if mode == "today":
        date_label = f"Today ({today.strftime('%d %b %Y')})"
    elif mode == "date" and target_date is not None:
        date_label = target_date.strftime("%d %b %Y")
    else:
        date_label = "Latest entry per site"

    return {
        "total_offline_kw": round(total_offline_kw, 2),
        "offline_strings_kw": round(total_strings_kw, 2),
        "offline_inverters_kw": round(total_inverters_kw, 2),
        "non_op_strings_count": total_non_op_strings,
        "offline_inverters_count": total_offline_inverters,
        "mode": mode,
        "date": target_date.isoformat() if target_date else "",
        "date_label": date_label,
        "sites": site_results,
    }
