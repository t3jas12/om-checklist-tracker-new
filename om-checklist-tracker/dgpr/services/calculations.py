import calendar
from datetime import date

from django.db.models import Q
from django.utils import timezone

from dgpr.models import (
    DgprDailyRecord,
    DgprInverter,
    DgprMonthlyTarget,
    DgprSiteSetting,
)


def compute_monthly_dgpr(site, year, month):
    """
    Compute all 6 DGPR sheets for `(site, year, month)`:
      1. GENERATION (inputs + PR per inverter + Net Billed + Net Billed Diff)
      2. KWH-KWPDC (Specific Yield + Plant Avg + Days Max)
      3. Difference Vs Average (% deviation vs Plant Avg)
      4. Gen Loss Vs Average (kWh diff vs Plant Avg + Revenue Lost + Daily)
      5. Gen. Loss Vs Top Performing Inv (kWh loss vs Days Max + Revenue Lost)
      6. Daily CUF (Gen / (DC Capacity * 24))
    """
    days_in_month = calendar.monthrange(year, month)[1]
    all_dates = [date(year, month, d) for d in range(1, days_in_month + 1)]
    month_start, month_end = all_dates[0], all_dates[-1]

    setting = DgprSiteSetting.objects.filter(site=site).first()
    tariff = setting.tariff_inr if (setting and setting.tariff_inr is not None) else None
    monthly_target = DgprMonthlyTarget.objects.filter(site=site, year=year, month=month).first()

    inverters = list(DgprInverter.objects.filter(site=site, is_active=True).order_by("sr_no", "name"))
    total_modules = sum(inv.total_modules for inv in inverters)
    total_dc_capacity = sum(inv.dc_capacity for inv in inverters)

    records_by_date = {
        rec.date: rec
        for rec in DgprDailyRecord.objects.filter(site=site, date__range=(month_start, month_end))
        .prefetch_related("inverter_generations")
        .order_by("date")
    }

    gen_by_inv_day = {inv.id: {} for inv in inverters}
    clean_by_inv_day = {inv.id: {} for inv in inverters}
    for d, rec in records_by_date.items():
        for ig in rec.inverter_generations.all():
            gen_by_inv_day.setdefault(ig.inverter_id, {})[d] = ig.generation_kwh
            clean_by_inv_day.setdefault(ig.inverter_id, {})[d] = ig.modules_cleaned

    daily = {}
    logged_dates = sorted(records_by_date.keys())
    logged_days_count = len(logged_dates)

    for d in all_dates:
        rec = records_by_date.get(d)
        is_logged = rec is not None
        irr = rec.irradiation if rec else None
        net_billed = rec.net_billed if rec else None

        inv_vals = {}
        day_inv_sum = 0.0
        day_cleaned_sum = 0
        has_any_inv = False
        sys_for_day = {}

        for inv in inverters:
            gkwh = gen_by_inv_day.get(inv.id, {}).get(d)
            cleaned = clean_by_inv_day.get(inv.id, {}).get(d)
            if cleaned is not None:
                day_cleaned_sum += cleaned
            if gkwh is not None:
                has_any_inv = True
                day_inv_sum += gkwh
                dc = inv.dc_capacity
                pr = (gkwh / (dc * irr)) if (dc > 0 and irr and irr > 0) else None
                sy = (gkwh / dc) if dc > 0 else None
                cuf = (gkwh / (dc * 24.0)) if dc > 0 else None
                if sy is not None:
                    sys_for_day[inv.id] = sy
                inv_vals[inv.id] = {"gen": gkwh, "pr": pr, "sy": sy, "cuf": cuf, "cleaned": cleaned}
            else:
                inv_vals[inv.id] = {"gen": None, "pr": None, "sy": None, "cuf": None, "cleaned": cleaned}

        plant_total = day_inv_sum if has_any_inv else None
        plant_avg_sy = (plant_total / total_dc_capacity) if (plant_total is not None and total_dc_capacity > 0) else None
        days_max_sy = max(sys_for_day.values()) if sys_for_day else None
        net_diff = ((net_billed - plant_total) / plant_total) if (net_billed is not None and plant_total and plant_total > 0) else None
        net_pr = (net_billed / (total_dc_capacity * irr)) if (net_billed is not None and total_dc_capacity > 0 and irr and irr > 0) else None

        for inv in inverters:
            entry = inv_vals[inv.id]
            dc = inv.dc_capacity
            gkwh = entry["gen"]
            sy = entry["sy"]
            entry["diff_vs_avg_pct"] = ((sy - plant_avg_sy) / plant_avg_sy) if (sy is not None and plant_avg_sy and plant_avg_sy > 0) else None
            entry["loss_vs_avg_kwh"] = (gkwh - (dc * plant_avg_sy)) if (gkwh is not None and plant_avg_sy is not None) else None
            entry["loss_vs_top_kwh"] = (gkwh - (dc * days_max_sy)) if (gkwh is not None and days_max_sy is not None) else None

        daily[d] = {
            "date": d,
            "is_logged": is_logged,
            "filled_by": rec.filled_by if rec else "",
            "irradiation": irr,
            "net_billed": net_billed,
            "plant_total": plant_total,
            "cleaned_total": day_cleaned_sum,
            "plant_avg_sy": plant_avg_sy,
            "days_max_sy": days_max_sy,
            "net_diff": net_diff,
            "net_pr": net_pr,
            "inverters": inv_vals,
        }

    # Monthly totals per inverter & plant
    total_irradiation = sum(daily[d]["irradiation"] or 0.0 for d in logged_dates)
    total_net_billed = sum(daily[d]["net_billed"] or 0.0 for d in logged_dates)
    total_plant_gen = sum(daily[d]["plant_total"] or 0.0 for d in logged_dates)
    total_net_diff = ((total_net_billed - total_plant_gen) / total_plant_gen) if total_plant_gen > 0 else None
    total_net_pr = (total_net_billed / (total_dc_capacity * total_irradiation)) if (total_dc_capacity > 0 and total_irradiation > 0) else None
    total_inv_pr = (total_plant_gen / (total_dc_capacity * total_irradiation)) if (total_dc_capacity > 0 and total_irradiation > 0) else None

    # Dynamic targets scaled until the point where the sheet has been filled
    fill_ratio = (logged_days_count / days_in_month) if days_in_month > 0 else 0.0
    last_logged_date = logged_dates[-1] if logged_dates else None
    proj_pr = monthly_target.projected_pr if monthly_target else None
    proj_pr_ratio = (proj_pr / 100.0) if proj_pr is not None else None
    proj_gen = monthly_target.projected_generation_kwh if monthly_target else None
    proj_gii = monthly_target.projected_gii if monthly_target else None

    dynamic_target_generation_kwh = (proj_gen * fill_ratio) if (proj_gen is not None and logged_days_count > 0) else None
    dynamic_target_gii = (proj_gii * fill_ratio) if (proj_gii is not None and logged_days_count > 0) else None

    gen_vs_target_diff_kwh = (total_plant_gen - dynamic_target_generation_kwh) if (dynamic_target_generation_kwh is not None and logged_days_count > 0) else None
    gen_vs_target_diff_pct = (gen_vs_target_diff_kwh / dynamic_target_generation_kwh) if (gen_vs_target_diff_kwh is not None and dynamic_target_generation_kwh and dynamic_target_generation_kwh > 0) else None

    net_billed_vs_target_diff_kwh = (total_net_billed - dynamic_target_generation_kwh) if (dynamic_target_generation_kwh is not None and logged_days_count > 0) else None
    net_billed_vs_target_diff_pct = (net_billed_vs_target_diff_kwh / dynamic_target_generation_kwh) if (net_billed_vs_target_diff_kwh is not None and dynamic_target_generation_kwh and dynamic_target_generation_kwh > 0) else None

    pr_vs_projected_diff = (total_net_pr - proj_pr_ratio) if (total_net_pr is not None and proj_pr_ratio is not None) else None
    pr_vs_projected_diff_pct = (pr_vs_projected_diff / proj_pr_ratio) if (pr_vs_projected_diff is not None and proj_pr_ratio and proj_pr_ratio > 0) else None

    gii_vs_projected_diff = (total_irradiation - dynamic_target_gii) if (dynamic_target_gii is not None and logged_days_count > 0) else None
    gii_vs_projected_diff_pct = (gii_vs_projected_diff / dynamic_target_gii) if (gii_vs_projected_diff is not None and dynamic_target_gii and dynamic_target_gii > 0) else None

    projected_monthly_revenue = (proj_gen * tariff) if (proj_gen is not None and tariff is not None) else None
    actual_revenue_net_billed = (total_net_billed * tariff) if (tariff is not None and logged_days_count > 0) else None
    actual_revenue_inv_gen = (total_plant_gen * tariff) if (tariff is not None and logged_days_count > 0) else None
    projected_revenue_target = (dynamic_target_generation_kwh * tariff) if (dynamic_target_generation_kwh is not None and tariff is not None) else None
    revenue_vs_projected_diff = (actual_revenue_net_billed - projected_revenue_target) if (actual_revenue_net_billed is not None and projected_revenue_target is not None) else None
    revenue_vs_projected_diff_pct = (revenue_vs_projected_diff / projected_revenue_target) if (revenue_vs_projected_diff is not None and projected_revenue_target and projected_revenue_target > 0) else None

    inv_totals = {}
    ranking_items = []
    for inv in inverters:
        gen_sum = sum(daily[d]["inverters"][inv.id]["gen"] or 0.0 for d in all_dates)
        dc = inv.dc_capacity
        pr_mtd = (gen_sum / (dc * total_irradiation)) if (dc > 0 and total_irradiation > 0) else None
        cuf_vals = [
            daily[d]["inverters"][inv.id]["cuf"]
            for d in all_dates
            if daily[d]["inverters"][inv.id]["cuf"] is not None
        ]
        cuf_mtd = (sum(cuf_vals) / len(cuf_vals)) if cuf_vals else None
        loss_avg_sum = sum(daily[d]["inverters"][inv.id]["loss_vs_avg_kwh"] or 0.0 for d in all_dates)
        loss_top_sum = sum(daily[d]["inverters"][inv.id]["loss_vs_top_kwh"] or 0.0 for d in all_dates)
        cleaned_sum = sum(daily[d]["inverters"][inv.id]["cleaned"] or 0 for d in all_dates)
        cycles_completed = (cleaned_sum / inv.total_modules) if inv.total_modules > 0 else None
        rev_avg = (loss_avg_sum * tariff) if (tariff is not None and logged_days_count > 0) else None
        daily_avg_loss = (loss_avg_sum / logged_days_count) if logged_days_count > 0 else None
        rev_daily_avg = (daily_avg_loss * tariff) if (tariff is not None and daily_avg_loss is not None) else None
        rev_top = (loss_top_sum * tariff) if (tariff is not None and logged_days_count > 0) else None

        inv_totals[inv.id] = {
            "gen_total": gen_sum if logged_days_count > 0 else None,
            "pr_total": pr_mtd,
            "cuf_mtd": cuf_mtd,
            "loss_vs_avg_kwh": loss_avg_sum if logged_days_count > 0 else None,
            "loss_vs_avg_rev": rev_avg,
            "loss_vs_avg_daily": daily_avg_loss,
            "loss_vs_avg_rev_daily": rev_daily_avg,
            "loss_vs_top_kwh": loss_top_sum if logged_days_count > 0 else None,
            "loss_vs_top_rev": rev_top,
            "cleaned_total": cleaned_sum,
            "cycles_completed": cycles_completed,
        }
        if cuf_mtd is not None:
            ranking_items.append({
                "inverter": inv,
                "gen_total": gen_sum,
                "pr_total": pr_mtd,
                "cuf_mtd": cuf_mtd,
            })

    ranking_items.sort(key=lambda item: item["cuf_mtd"], reverse=True)
    n_ranked = len(ranking_items)
    for idx, item in enumerate(ranking_items):
        rank = idx + 1
        is_best = idx == 0
        is_worst = idx == n_ranked - 1 and n_ranked > 1
        item["rank"] = rank
        item["is_best"] = is_best
        item["is_worst"] = is_worst
        if is_best:
            item["emoji"] = ""
            item["tier_label"] = "Best"
            item["tier_key"] = "diamond"
        elif is_worst:
            item["emoji"] = ""
            item["tier_label"] = "Worst"
            item["tier_key"] = "skull"
        elif rank == 2:
            item["emoji"] = ""
            item["tier_label"] = "Gold"
            item["tier_key"] = "gold"
        elif rank == 3:
            item["emoji"] = ""
            item["tier_label"] = "Silver"
            item["tier_key"] = "silver"
        else:
            item["emoji"] = ""
            item["tier_label"] = ""
            item["tier_key"] = ""

    best_cuf_inverter = ranking_items[0] if ranking_items else None
    worst_cuf_inverter = ranking_items[-1] if ranking_items else None
    cuf_spread = (
        best_cuf_inverter["cuf_mtd"] - worst_cuf_inverter["cuf_mtd"]
        if (best_cuf_inverter and worst_cuf_inverter)
        else None
    )

    gen_day_candidates = [
        (d, daily[d], daily[d]["plant_total"])
        for d in logged_dates
        if daily[d]["plant_total"] is not None
    ]
    if not gen_day_candidates:
        gen_day_candidates = [
            (d, daily[d], daily[d]["net_billed"])
            for d in logged_dates
            if daily[d]["net_billed"] is not None
        ]

    def _build_day_extreme(entry):
        d_obj, dr, _ = entry
        return {
            "date": d_obj,
            "plant_total": dr["plant_total"],
            "net_billed": dr["net_billed"],
            "irradiation": dr["irradiation"],
            "net_pr": dr["net_pr"],
        }

    max_gen_day = _build_day_extreme(max(gen_day_candidates, key=lambda x: x[2])) if gen_day_candidates else None
    min_gen_day = _build_day_extreme(min(gen_day_candidates, key=lambda x: x[2])) if gen_day_candidates else None

    total_cleaned_modules = sum(inv_totals[inv.id]["cleaned_total"] for inv in inverters)
    total_cleaning_cycles = (total_cleaned_modules / total_modules) if total_modules > 0 else None

    return {
        "site": site,
        "year": year,
        "month": month,
        "month_name": month_start.strftime("%B %Y"),
        "days_in_month": days_in_month,
        "all_dates": all_dates,
        "logged_dates": logged_dates,
        "logged_days_count": logged_days_count,
        "last_logged_date": last_logged_date,
        "fill_ratio": fill_ratio,
        "tariff": tariff,
        "monthly_target": monthly_target,
        "projected_pr": proj_pr,
        "projected_pr_ratio": proj_pr_ratio,
        "projected_generation_kwh": proj_gen,
        "projected_gii": proj_gii,
        "dynamic_target_generation_kwh": dynamic_target_generation_kwh,
        "dynamic_target_gii": dynamic_target_gii,
        "gen_vs_target_diff_kwh": gen_vs_target_diff_kwh,
        "gen_vs_target_diff_pct": gen_vs_target_diff_pct,
        "net_billed_vs_target_diff_kwh": net_billed_vs_target_diff_kwh,
        "net_billed_vs_target_diff_pct": net_billed_vs_target_diff_pct,
        "pr_vs_projected_diff": pr_vs_projected_diff,
        "pr_vs_projected_diff_pct": pr_vs_projected_diff_pct,
        "gii_vs_projected_diff": gii_vs_projected_diff,
        "gii_vs_projected_diff_pct": gii_vs_projected_diff_pct,
        "projected_monthly_revenue": projected_monthly_revenue,
        "actual_revenue_net_billed": actual_revenue_net_billed,
        "actual_revenue_inv_gen": actual_revenue_inv_gen,
        "projected_revenue_target": projected_revenue_target,
        "revenue_vs_projected_diff": revenue_vs_projected_diff,
        "revenue_vs_projected_diff_pct": revenue_vs_projected_diff_pct,
        "inverters": inverters,
        "total_modules": total_modules,
        "total_dc_capacity": total_dc_capacity,
        "total_cleaned_modules": total_cleaned_modules,
        "total_cleaning_cycles": total_cleaning_cycles,
        "daily": daily,
        "inv_totals": inv_totals,
        "inv_cuf_ranking": ranking_items,
        "best_cuf_inverter": best_cuf_inverter,
        "worst_cuf_inverter": worst_cuf_inverter,
        "cuf_spread": cuf_spread,
        "max_gen_day": max_gen_day,
        "min_gen_day": min_gen_day,
        "total_irradiation": total_irradiation if logged_days_count > 0 else None,
        "total_net_billed": total_net_billed if logged_days_count > 0 else None,
        "total_plant_gen": total_plant_gen if logged_days_count > 0 else None,
        "total_net_diff": total_net_diff,
        "total_net_pr": total_net_pr,
        "total_inv_pr": total_inv_pr,
    }


def parse_year_month(raw_val):
    """Parse 'YYYY-MM' or (year, month) into a validated (year, month) tuple or None."""
    if isinstance(raw_val, (tuple, list)) and len(raw_val) == 2:
        try:
            y, m = int(raw_val[0]), int(raw_val[1])
            if 1900 <= y <= 2100 and 1 <= m <= 12:
                return (y, m)
        except (TypeError, ValueError):
            return None
    if not isinstance(raw_val, str):
        return None
    val = raw_val.strip()
    if len(val) == 7 and val[4] == "-":
        try:
            y, m = int(val[:4]), int(val[5:7])
            if 1900 <= y <= 2100 and 1 <= m <= 12:
                return (y, m)
        except ValueError:
            return None
    return None


def list_site_dgpr_months(site, today=None, extra_months=None):
    """Return sorted (desc) list of dicts {str, label, year, month} available for multi-month filter."""
    today = today or timezone.localdate()
    ym_set = {(today.year, today.month)}
    if site is not None:
        for d in DgprDailyRecord.objects.filter(site=site).values_list("date", flat=True).distinct():
            ym_set.add((d.year, d.month))
        for y, m in DgprMonthlyTarget.objects.filter(site=site).values_list("year", "month"):
            ym_set.add((y, m))
    # Always include up to the past 6 months relative to today for convenient checkbox picking
    cy, cm = today.year, today.month
    for _ in range(6):
        ym_set.add((cy, cm))
        cm -= 1
        if cm == 0:
            cm = 12
            cy -= 1
    for item in extra_months or []:
        parsed = parse_year_month(item)
        if parsed:
            ym_set.add(parsed)

    out = []
    for y, m in sorted(ym_set, reverse=True):
        out.append({
            "year": y,
            "month": m,
            "str": f"{y:04d}-{m:02d}",
            "label": date(y, m, 1).strftime("%b %Y"),
        })
    return out


def compute_dgpr_period_pulse(
    site,
    *,
    selected_months=None,
    from_month=None,
    to_month=None,
    till_date=False,
    today=None,
):
    """
    Aggregate top KPI pulse metrics (Inverter Gen, Net Billed & Plant PR,
    Cumulative Irradiation, Module Cleaning Progress) across multiple months,
    a month range, or Till Date (plant's very first DGPR record up to today).
    """
    today = today or timezone.localdate()
    inverters = list(DgprInverter.objects.filter(site=site, is_active=True).order_by("sr_no", "name"))
    active_inv_ids = {inv.id for inv in inverters}
    total_modules = sum(inv.total_modules for inv in inverters)
    total_dc_capacity = sum(inv.dc_capacity for inv in inverters)

    records_qs = DgprDailyRecord.objects.filter(site=site).prefetch_related("inverter_generations").order_by("date")
    period_total_days = 0
    period_label = ""
    is_multi_period = False
    mode = "single"

    if till_date:
        mode = "till_date"
        is_multi_period = True
        records = list(records_qs.filter(date__lte=today))
        if records:
            first_date = records[0].date
            period_total_days = max(1, (today - first_date).days + 1)
            period_label = f"Till Date ({first_date:%b %Y} – {today:%d %b %Y})"
        else:
            period_total_days = 0
            period_label = f"Till Date ({today:%d %b %Y})"
    else:
        from_ym = parse_year_month(from_month)
        to_ym = parse_year_month(to_month)
        if from_ym or to_ym:
            mode = "range"
            start_ym = from_ym or to_ym
            end_ym = to_ym or from_ym
            if start_ym > end_ym:
                start_ym, end_ym = end_ym, start_ym
            start_date = date(start_ym[0], start_ym[1], 1)
            end_date = date(end_ym[0], end_ym[1], calendar.monthrange(end_ym[0], end_ym[1])[1])
            records = list(records_qs.filter(date__range=(start_date, end_date)))
            period_total_days = (end_date - start_date).days + 1
            if start_ym == end_ym:
                period_label = start_date.strftime("%B %Y")
                is_multi_period = False
            else:
                period_label = f"{start_date:%b %Y} – {end_date:%b %Y}"
                is_multi_period = True
        else:
            parsed_list = []
            seen = set()
            for item in selected_months or []:
                ym = parse_year_month(item)
                if ym and ym not in seen:
                    seen.add(ym)
                    parsed_list.append(ym)
            parsed_list.sort()
            if parsed_list:
                mode = "multi" if len(parsed_list) > 1 else "single"
                is_multi_period = len(parsed_list) > 1
                month_q = Q()
                for y, m in parsed_list:
                    month_q |= Q(date__year=y, date__month=m)
                    period_total_days += calendar.monthrange(y, m)[1]
                records = list(records_qs.filter(month_q))
                if len(parsed_list) == 1:
                    y, m = parsed_list[0]
                    period_label = date(y, m, 1).strftime("%B %Y")
                elif len(parsed_list) <= 3:
                    period_label = ", ".join(date(y, m, 1).strftime("%b %Y") for y, m in parsed_list)
                else:
                    period_label = f"{len(parsed_list)} Months Selected"
            else:
                records = []

    logged_days_count = len(records)
    total_irradiation = sum((rec.irradiation or 0.0) for rec in records)
    total_net_billed = sum((rec.net_billed or 0.0) for rec in records)

    total_plant_gen = 0.0
    total_cleaned_month = 0
    for rec in records:
        for ig in rec.inverter_generations.all():
            if ig.inverter_id not in active_inv_ids:
                continue
            if ig.generation_kwh is not None:
                total_plant_gen += ig.generation_kwh
            if ig.modules_cleaned is not None:
                total_cleaned_month += ig.modules_cleaned

    total_net_pr = (
        (total_net_billed / (total_dc_capacity * total_irradiation))
        if (logged_days_count > 0 and total_dc_capacity > 0 and total_irradiation > 0)
        else None
    )
    cleaning_pct = (
        round((total_cleaned_month / total_modules) * 100, 1)
        if total_modules > 0
        else None
    )

    return {
        "mode": mode,
        "is_multi_period": is_multi_period,
        "period_label": period_label,
        "logged_days_count": logged_days_count,
        "period_total_days": period_total_days,
        "total_plant_gen": total_plant_gen if logged_days_count > 0 else None,
        "total_net_billed": total_net_billed if logged_days_count > 0 else None,
        "total_irradiation": total_irradiation if logged_days_count > 0 else None,
        "total_net_pr": total_net_pr,
        "total_cleaned_month": total_cleaned_month,
        "total_modules": total_modules,
        "cleaning_pct": cleaning_pct,
    }

