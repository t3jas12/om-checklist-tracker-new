from calendar import monthrange
from collections import defaultdict
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.db.models import Avg, Count, Q, Sum
from django.utils import timezone

_ANALYTICS_VER_KEY = "om:analytics:ver"


def invalidate_analytics_cache():
    try:
        cache.incr(_ANALYTICS_VER_KEY)
    except ValueError:
        cache.set(_ANALYTICS_VER_KEY, 1, timeout=None)

from checklist.models import Site, Submission
from checklist.services.portfolio import is_stakeholder, stakeholder_sites_qs
from dgpr.models import (
    DgprDailyRecord,
    DgprInverter,
    DgprInverterGeneration,
    DgprLowestInverterRemark,
    DgprMonthlyTarget,
    DgprSiteSetting,
    operator_assigned_site,
)


def _safe_pct(num, den):
    if not den:
        return 0.0
    return round((num / den) * 100.0, 1)


MONTH_ABBR = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def build_monthly_comparison(
    site_ids,
    sites,
    anchor_year,
    mode="year",
    month=9,
    quarter=4,
    half=2,
    from_month=1,
    to_month=12,
    years_back=5,
    site_dc_kwp=None,
):
    """Build flexible comparison bars: full year by month, or month/quarter/half/custom range across N years.

    Includes nullable actual_* and projected_* series for Generation (MWh), Net Billed (MWh),
    Avg Irradiation (kWh/m²/day), and PR (%), strictly omitting missing actual/projected values.
    """
    mode = mode if mode in ("year", "month_yoy", "quarter_yoy", "half_yoy", "custom_yoy") else "year"
    years_back = max(2, min(15, int(years_back or 5)))
    month = max(1, min(12, int(month or 9)))
    quarter = max(1, min(4, int(quarter or 4)))
    half = max(1, min(2, int(half or 2)))
    from_month = max(1, min(12, int(from_month or 1)))
    to_month = max(1, min(12, int(to_month or 12)))

    if site_dc_kwp is None:
        site_dc_kwp = defaultdict(float)
        for inv in DgprInverter.objects.filter(site_id__in=site_ids, is_active=True):
            site_dc_kwp[inv.site_id] += inv.dc_capacity

    tariff_by_site = {
        r["site_id"]: float(r["tariff_inr"])
        for r in DgprSiteSetting.objects.filter(site_id__in=site_ids, tariff_inr__gt=0).values(
            "site_id", "tariff_inr"
        )
    }

    def _compute_bars(bucket_specs, target_years, target_months, date_group_field):
        """Query actual & projected metrics grouped by month (year mode) or year (multi-year modes)."""
        is_month_group = date_group_field == "month"
        inv_group_key = "daily_record__date__month" if is_month_group else "daily_record__date__year"
        rec_group_key = "date__month" if is_month_group else "date__year"

        inv_filter = {
            "daily_record__site_id__in": site_ids,
            "daily_record__date__year__in": target_years,
        }
        rec_filter = {
            "site_id__in": site_ids,
            "date__year__in": target_years,
        }
        tgt_filter = {
            "site_id__in": site_ids,
            "year__in": target_years,
        }
        if target_months is not None:
            inv_filter["daily_record__date__month__in"] = target_months
            rec_filter["date__month__in"] = target_months
            tgt_filter["month__in"] = target_months

        inv_by_bucket_site = defaultdict(lambda: defaultdict(float))
        for row in (
            DgprInverterGeneration.objects.filter(**inv_filter)
            .values(inv_group_key, "daily_record__site_id")
            .annotate(gen_kwh=Sum("generation_kwh"))
        ):
            bkey = row[inv_group_key]
            sid = row["daily_record__site_id"]
            val = float(row["gen_kwh"] or 0.0)
            if val > 0:
                inv_by_bucket_site[bkey][sid] += val

        rec_net_by_bucket_site = defaultdict(lambda: defaultdict(float))
        rec_irr_sum_by_bucket_site = defaultdict(lambda: defaultdict(float))
        rec_irr_pos_sum = defaultdict(float)
        rec_irr_pos_cnt = defaultdict(int)
        rec_irr_sites = defaultdict(set)
        for row in (
            DgprDailyRecord.objects.filter(**rec_filter)
            .values(rec_group_key, "site_id")
            .annotate(
                net_kwh=Sum("net_billed"),
                irr_pos_sum=Sum("irradiation", filter=Q(irradiation__gt=0)),
                irr_pos_cnt=Count("id", filter=Q(irradiation__gt=0)),
            )
        ):
            bkey = row[rec_group_key]
            sid = row["site_id"]
            net_v = float(row["net_kwh"] or 0.0)
            irr_v = float(row["irr_pos_sum"] or 0.0)
            irr_c = int(row["irr_pos_cnt"] or 0)
            if net_v > 0:
                rec_net_by_bucket_site[bkey][sid] += net_v
            if irr_c > 0 and irr_v > 0:
                rec_irr_sum_by_bucket_site[bkey][sid] += irr_v
                rec_irr_pos_sum[bkey] += irr_v
                rec_irr_pos_cnt[bkey] += irr_c
                rec_irr_sites[bkey].add(sid)

        tgt_gen_kwh = defaultdict(float)
        tgt_gen_sites = defaultdict(set)
        tgt_rev_inr = defaultdict(float)
        tgt_rev_sites = defaultdict(set)
        tgt_pr_vals = defaultdict(list)
        tgt_pr_sites = defaultdict(set)
        tgt_irr_daily_vals = defaultdict(list)
        tgt_irr_sum_by_bucket_site = defaultdict(lambda: defaultdict(float))
        tgt_irr_sites = defaultdict(set)
        for row in DgprMonthlyTarget.objects.filter(**tgt_filter).values(
            "site_id", "year", "month", "projected_generation_kwh", "projected_pr", "projected_gii"
        ):
            bkey = row["month"] if is_month_group else row["year"]
            sid = row["site_id"]
            p_gen = row["projected_generation_kwh"]
            p_pr = row["projected_pr"]
            p_gii = row["projected_gii"]
            if p_gen is not None and float(p_gen) > 0:
                tgt_gen_kwh[bkey] += float(p_gen)
                tgt_gen_sites[bkey].add(sid)
                tariff = tariff_by_site.get(sid)
                if tariff:
                    tgt_rev_inr[bkey] += float(p_gen) * tariff
                    tgt_rev_sites[bkey].add(sid)
            if p_pr is not None and float(p_pr) > 0:
                tgt_pr_vals[bkey].append(float(p_pr))
                tgt_pr_sites[bkey].add(sid)
            if p_gii is not None and float(p_gii) > 0:
                dim = monthrange(row["year"], row["month"])[1]
                tgt_irr_daily_vals[bkey].append(float(p_gii) / dim)
                tgt_irr_sum_by_bucket_site[bkey][sid] += float(p_gii)
                tgt_irr_sites[bkey].add(sid)

        bars = []
        for bkey, label in bucket_specs:
            gen_site_map = inv_by_bucket_site.get(bkey, {})
            net_site_map = rec_net_by_bucket_site.get(bkey, {})
            irr_site_map = rec_irr_sum_by_bucket_site.get(bkey, {})

            by_site = {
                s.name: round(gen_site_map.get(s.id, 0.0) / 1000.0, 2)
                for s in sites
            }
            gen_kwh_total = sum(gen_site_map.values())
            net_kwh_total = sum(net_site_map.values())

            actual_gen_mwh = round(gen_kwh_total / 1000.0, 2) if gen_kwh_total > 0 else None
            actual_net_billed_mwh = round(net_kwh_total / 1000.0, 2) if net_kwh_total > 0 else None
            actual_avg_irr = (
                round(rec_irr_pos_sum[bkey] / rec_irr_pos_cnt[bkey], 2)
                if rec_irr_pos_cnt[bkey] > 0
                else None
            )
            # Cumulative irradiation (kWh/m²): summed over days per site, averaged across sites when multiple selected
            actual_cum_irr = (
                round(sum(irr_site_map.values()) / len(irr_site_map), 2)
                if irr_site_map
                else None
            )

            # Capacity-weighted PR across sites with both positive DC capacity, irradiation, and generation
            pr_num = 0.0
            pr_den = 0.0
            pr_sites = set()
            for sid, s_gen in gen_site_map.items():
                s_dc = float(site_dc_kwp.get(sid, 0.0))
                s_irr = float(irr_site_map.get(sid, 0.0))
                if s_dc > 0 and s_irr > 0 and s_gen > 0:
                    pr_num += s_gen
                    pr_den += s_dc * s_irr
                    pr_sites.add(sid)
            actual_pr_pct = round(min(100.0, (pr_num / pr_den) * 100.0), 1) if pr_den > 0 else None

            projected_gen_mwh = round(tgt_gen_kwh[bkey] / 1000.0, 2) if tgt_gen_kwh[bkey] > 0 else None
            projected_net_billed_mwh = projected_gen_mwh
            projected_avg_irr = (
                round(sum(tgt_irr_daily_vals[bkey]) / len(tgt_irr_daily_vals[bkey]), 2)
                if tgt_irr_daily_vals[bkey]
                else None
            )
            tgt_irr_site_map = tgt_irr_sum_by_bucket_site.get(bkey, {})
            projected_cum_irr = (
                round(sum(tgt_irr_site_map.values()) / len(tgt_irr_site_map), 2)
                if tgt_irr_site_map
                else None
            )
            projected_pr_pct = (
                round(sum(tgt_pr_vals[bkey]) / len(tgt_pr_vals[bkey]), 1)
                if tgt_pr_vals[bkey]
                else None
            )

            rev_act_total = 0.0
            rev_act_sites = set()
            for sid, s_net in net_site_map.items():
                tariff = tariff_by_site.get(sid)
                if tariff and s_net > 0:
                    rev_act_total += s_net * tariff
                    rev_act_sites.add(sid)
            actual_revenue_inr = round(rev_act_total, 2) if rev_act_total > 0 else None
            projected_revenue_inr = round(tgt_rev_inr[bkey], 2) if tgt_rev_inr[bkey] > 0 else None

            bars.append(
                {
                    "label": label,
                    # Legacy non-null keys kept for backwards compatibility
                    "total_mwh": round(gen_kwh_total / 1000.0, 2),
                    "net_billed_mwh": round(net_kwh_total / 1000.0, 2),
                    "avg_irr": actual_avg_irr if actual_avg_irr is not None else 0.0,
                    "by_site": by_site,
                    # Nullable actual vs projected series (None omits bar when no data)
                    "actual_gen_mwh": actual_gen_mwh,
                    "projected_gen_mwh": projected_gen_mwh,
                    "actual_net_billed_mwh": actual_net_billed_mwh,
                    "projected_net_billed_mwh": projected_net_billed_mwh,
                    "actual_avg_irr": actual_avg_irr,
                    "projected_avg_irr": projected_avg_irr,
                    "actual_cum_irr": actual_cum_irr,
                    "projected_cum_irr": projected_cum_irr,
                    "actual_pr_pct": actual_pr_pct,
                    "projected_pr_pct": projected_pr_pct,
                    "actual_revenue_inr": actual_revenue_inr,
                    "projected_revenue_inr": projected_revenue_inr,
                    # Site counts for transparent tooltips
                    "actual_gen_sites": len(gen_site_map),
                    "projected_gen_sites": len(tgt_gen_sites[bkey]),
                    "actual_net_sites": len(net_site_map),
                    "projected_net_sites": len(tgt_gen_sites[bkey]),
                    "actual_irr_sites": len(rec_irr_sites[bkey]),
                    "projected_irr_sites": len(tgt_irr_sites[bkey]),
                    "actual_pr_sites": len(pr_sites),
                    "projected_pr_sites": len(tgt_pr_sites[bkey]),
                    "actual_revenue_sites": len(rev_act_sites),
                    "projected_revenue_sites": len(tgt_rev_sites[bkey]),
                }
            )
        return bars

    if mode == "year":
        bucket_specs = [(m_idx, MONTH_ABBR[m_idx - 1]) for m_idx in range(1, 13)]
        bars = _compute_bars(bucket_specs, [anchor_year], None, "month")
        return {
            "mode": mode,
            "title": "Generation Comparison",
            "subtitle": f"Monthly (Full Year) · Jan – Dec {anchor_year} across selected sites",
            "bars": bars,
        }

    # Multi-year modes
    static_title = "Generation Comparison"
    yr_start = anchor_year - years_back + 1
    if mode == "month_yoy":
        target_months = [month]
        title = static_title
        subtitle = f"Same Month Across Years · Every {MONTH_ABBR[month - 1]} ({yr_start}–{anchor_year}, Last {years_back} Years)"
        prefix = MONTH_ABBR[month - 1]
    elif mode == "quarter_yoy":
        q_start = (quarter - 1) * 3 + 1
        target_months = [q_start, q_start + 1, q_start + 2]
        title = static_title
        subtitle = f"Quarter Across Years · Q{quarter} ({MONTH_ABBR[q_start - 1]}–{MONTH_ABBR[q_start + 1]}) across {years_back} years ({yr_start}–{anchor_year})"
        prefix = f"Q{quarter}"
    elif mode == "half_yoy":
        target_months = list(range(1, 7)) if half == 1 else list(range(7, 13))
        h_span = "Jan–Jun" if half == 1 else "Jul–Dec"
        title = static_title
        subtitle = f"Half-Year Across Years · H{half} ({h_span}) across {years_back} years ({yr_start}–{anchor_year})"
        prefix = f"H{half}"
    else:  # custom_yoy
        if from_month <= to_month:
            target_months = list(range(from_month, to_month + 1))
        else:
            target_months = list(range(from_month, 13)) + list(range(1, to_month + 1))
        span_lbl = f"{MONTH_ABBR[from_month - 1]}–{MONTH_ABBR[to_month - 1]}"
        title = static_title
        subtitle = f"Custom Range Across Years · {span_lbl} across {years_back} years ({yr_start}–{anchor_year})"
        prefix = span_lbl

    target_years = list(range(anchor_year - years_back + 1, anchor_year + 1))
    bucket_specs = [(yr, f"{prefix} {yr}") for yr in target_years]
    bars = _compute_bars(bucket_specs, target_years, target_months, "year")

    return {
        "mode": mode,
        "title": title,
        "subtitle": subtitle,
        "bars": bars,
    }


def build_cleaning_impact(site_ids, sites, site_dc_kwp, start_date, end_date, window_days=3):
    """Build per-date module cleaning Pre vs Post comparison events across selected sites."""
    from collections import defaultdict

    window_days = window_days if window_days in (1, 3, 5) else 3
    if not site_ids:
        return {
            "window_days": window_days,
            "summary": {
                "events_count": 0,
                "total_modules_cleaned": 0,
                "avg_pr_gain_pts": None,
                "total_kwh_saved": None,
                "total_money_saved_inr": None,
                "has_tariff": False,
                "best_label": "",
                "best_pr_gain_pts": None,
            },
            "events": [],
        }

    tariff_by_site = {
        r["site_id"]: float(r["tariff_inr"])
        for r in DgprSiteSetting.objects.filter(site_id__in=site_ids, tariff_inr__gt=0).values(
            "site_id", "tariff_inr"
        )
    }
    site_name_map = {s.id: s.name for s in sites}

    fetch_start = start_date - timedelta(days=14)
    fetch_end = end_date + timedelta(days=14)

    rec_qs = (
        DgprDailyRecord.objects.filter(site_id__in=site_ids, date__range=(fetch_start, fetch_end))
        .prefetch_related("inverter_generations__inverter")
        .order_by("site_id", "date")
    )

    by_site_dates = defaultdict(list)
    for rec in rec_qs:
        sid = rec.site_id
        dc_kwp = float(site_dc_kwp.get(sid, 0.0) or 0.0)
        irr = float(rec.irradiation or 0.0) if rec.irradiation is not None else 0.0
        net_billed = float(rec.net_billed or 0.0) if rec.net_billed is not None else 0.0

        gen_total = 0.0
        cleaned_items = []
        total_cleaned = 0
        for ig in rec.inverter_generations.all():
            if ig.generation_kwh is not None and float(ig.generation_kwh) > 0:
                gen_total += float(ig.generation_kwh)
            mc = int(ig.modules_cleaned or 0)
            if mc > 0:
                inv = ig.inverter
                cleaned_items.append(
                    {
                        "sr_no": inv.sr_no,
                        "name": inv.name,
                        "modules": mc,
                        "total_modules": int(inv.total_modules or 0),
                    }
                )
                total_cleaned += mc

        cleaned_items.sort(key=lambda x: (x["sr_no"], x["name"]))
        is_valid = gen_total > 0 and irr > 0 and dc_kwp > 0
        pr_pct = min(100.0, (gen_total / (dc_kwp * irr)) * 100.0) if is_valid else None
        by_site_dates[sid].append(
            {
                "date": rec.date,
                "irr": irr if irr > 0 else None,
                "gen_kwh": gen_total if gen_total > 0 else None,
                "export_kwh": net_billed if net_billed > 0 else None,
                "pr_pct": pr_pct,
                "dc_kwp": dc_kwp,
                "is_valid": is_valid,
                "total_cleaned": total_cleaned,
                "cleaned_items": cleaned_items,
            }
        )

    events = []
    pr_gains = []
    kwh_saved_vals = []
    money_saved_vals = []
    total_modules_all = 0

    for sid, day_list in by_site_dates.items():
        day_list.sort(key=lambda x: x["date"])
        tariff = tariff_by_site.get(sid)
        sname = site_name_map.get(sid, f"Site {sid}")
        for idx, day_row in enumerate(day_list):
            d = day_row["date"]
            if not (start_date <= d <= end_date):
                continue
            if day_row["total_cleaned"] <= 0:
                continue

            pre_valid = [r for r in day_list[:idx] if r["is_valid"] and (d - r["date"]).days <= 14][-window_days:]
            post_valid = [r for r in day_list[idx + 1 :] if r["is_valid"] and (r["date"] - d).days <= 14][:window_days]

            def _avg(rows, key):
                vals = [r[key] for r in rows if r[key] is not None]
                return (sum(vals) / len(vals)) if vals else None

            pre_pr = _avg(pre_valid, "pr_pct")
            post_pr = _avg(post_valid, "pr_pct")
            pre_gen = _avg(pre_valid, "gen_kwh")
            post_gen = _avg(post_valid, "gen_kwh")
            pre_exp = _avg(pre_valid, "export_kwh")
            post_exp = _avg(post_valid, "export_kwh")
            pre_irr = _avg(pre_valid, "irr")
            post_irr = _avg(post_valid, "irr")

            pr_gain_pts = round(post_pr - pre_pr, 2) if (pre_pr is not None and post_pr is not None) else None
            pr_gain_pct = round(((post_pr - pre_pr) / pre_pr) * 100.0, 1) if (pre_pr and post_pr is not None) else None
            gen_gain_kwh = round(post_gen - pre_gen, 1) if (pre_gen is not None and post_gen is not None) else None
            gen_gain_pct = round(((post_gen - pre_gen) / pre_gen) * 100.0, 1) if (pre_gen and post_gen is not None) else None
            exp_gain_kwh = round(post_exp - pre_exp, 1) if (pre_exp is not None and post_exp is not None) else None
            exp_gain_pct = round(((post_exp - pre_exp) / pre_exp) * 100.0, 1) if (pre_exp and post_exp is not None) else None
            irr_diff = round(post_irr - pre_irr, 2) if (pre_irr is not None and post_irr is not None) else None
            irr_diff_pct = round(((post_irr - pre_irr) / pre_irr) * 100.0, 1) if (pre_irr and post_irr is not None) else None

            # Weather-normalized energy recovered (kWh/day) based on PR change at post-clean irradiation
            dc_kwp = day_row["dc_kwp"]
            est_kwh_saved = None
            money_saved_inr = None
            if pr_gain_pts is not None and post_irr is not None and dc_kwp > 0:
                est_kwh_saved = round(((post_pr - pre_pr) / 100.0) * dc_kwp * post_irr, 1)
                if tariff:
                    money_saved_inr = round(est_kwh_saved * tariff, 2)

            if pr_gain_pts is not None:
                pr_gains.append(pr_gain_pts)
            if est_kwh_saved is not None:
                kwh_saved_vals.append(est_kwh_saved)
            if money_saved_inr is not None:
                money_saved_vals.append(money_saved_inr)
            total_modules_all += day_row["total_cleaned"]

            pre_days = len(pre_valid)
            post_days = len(post_valid)
            if window_days == 1:
                confidence = "high" if (pre_days >= 1 and post_days >= 1) else "low"
            else:
                confidence = "high" if (pre_days >= 2 and post_days >= 2) else "low"

            events.append(
                {
                    "id": f"{sid}-{d.isoformat()}",
                    "site_id": sid,
                    "site_name": sname,
                    "date": d.isoformat(),
                    "date_label": d.strftime("%d %b %Y"),
                    "short_label": d.strftime("%d %b"),
                    "total_cleaned": day_row["total_cleaned"],
                    "cleaned_items": day_row["cleaned_items"],
                    "pre_days": pre_days,
                    "post_days": post_days,
                    "confidence": confidence,
                    "pre_pr": round(pre_pr, 1) if pre_pr is not None else None,
                    "post_pr": round(post_pr, 1) if post_pr is not None else None,
                    "pr_gain_pts": pr_gain_pts,
                    "pr_gain_pct": pr_gain_pct,
                    "pre_gen_kwh": round(pre_gen, 1) if pre_gen is not None else None,
                    "post_gen_kwh": round(post_gen, 1) if post_gen is not None else None,
                    "gen_gain_kwh": gen_gain_kwh,
                    "gen_gain_pct": gen_gain_pct,
                    "pre_export_kwh": round(pre_exp, 1) if pre_exp is not None else None,
                    "post_export_kwh": round(post_exp, 1) if post_exp is not None else None,
                    "export_gain_kwh": exp_gain_kwh,
                    "export_gain_pct": exp_gain_pct,
                    "pre_irr": round(pre_irr, 2) if pre_irr is not None else None,
                    "post_irr": round(post_irr, 2) if post_irr is not None else None,
                    "irr_diff": irr_diff,
                    "irr_diff_pct": irr_diff_pct,
                    "est_kwh_saved": est_kwh_saved,
                    "money_saved_inr": money_saved_inr,
                    "tariff_inr": tariff,
                }
            )

    events.sort(key=lambda x: (x["date"], x["site_name"]), reverse=True)
    # Find best PR recovery cycle
    scored = [e for e in events if e["pr_gain_pts"] is not None]
    best = max(scored, key=lambda x: x["pr_gain_pts"]) if scored else None

    return {
        "window_days": window_days,
        "summary": {
            "events_count": len(events),
            "total_modules_cleaned": total_modules_all,
            "avg_pr_gain_pts": round(sum(pr_gains) / len(pr_gains), 2) if pr_gains else None,
            "total_kwh_saved": round(sum(kwh_saved_vals), 1) if kwh_saved_vals else None,
            "total_money_saved_inr": round(sum(money_saved_vals), 2) if money_saved_vals else None,
            "has_tariff": bool(tariff_by_site),
            "best_label": f"{best['site_name']} · {best['date_label']}" if best else "",
            "best_pr_gain_pts": best["pr_gain_pts"] if best else None,
        },
        "events": events,
    }


def build_solar_analytics_payload(
    user,
    range_days=1,
    site_id=None,
    start_date_str=None,
    end_date_str=None,
    cmp_mode="year",
    cmp_year=None,
    cmp_month=9,
    cmp_quarter=4,
    cmp_half=2,
    cmp_from=1,
    cmp_to=12,
    cmp_years=5,
    inv_month=None,
    health_start=None,
    health_end=None,
    cmp_start=None,
    cmp_end=None,
    max_gen_period=None,
    max_gen_site=None,
    max_gen_granularity="daily",
    max_irr_period=None,
    max_irr_site=None,
    max_irr_granularity="daily",
    clean_window=3,
):
    """Aggregate live DGPR & Checklist data into a JSON-ready analytics payload."""
    from datetime import date as _date

    range_days = range_days if range_days in (1, 7, 14, 30, 90) else 1

    sites_qs = Site.objects.filter(active=True).order_by("name")
    if not user.is_staff:
        if is_stakeholder(user):
            sites_qs = stakeholder_sites_qs(user)
            if site_id:
                sites_qs = sites_qs.filter(pk=site_id)
        else:
            assigned = operator_assigned_site(user)
            sites_qs = sites_qs.filter(pk=assigned.pk) if assigned else sites_qs.none()
    elif site_id:
        sites_qs = sites_qs.filter(pk=site_id)

    sites = list(sites_qs)
    site_ids = [s.id for s in sites]

    cache_ttl = getattr(settings, "ANALYTICS_CACHE_SECONDS", 0)
    cache_key = None
    if cache_ttl > 0:
        ver = cache.get(_ANALYTICS_VER_KEY, 0)
        cache_key = (
            f"om:analytics:{ver}:{'staff' if user.is_staff else 'op'}:{','.join(map(str, site_ids))}:"
            f"{range_days}:{start_date_str or ''}:{end_date_str or ''}:{cmp_mode}:{cmp_year or ''}:"
            f"{cmp_month}:{cmp_quarter}:{cmp_half}:{cmp_from}:{cmp_to}:{cmp_years}:"
            f"{inv_month or ''}:{health_start or ''}:{health_end or ''}:{cmp_start or ''}:{cmp_end or ''}:"
            f"{max_gen_period or ''}:{max_gen_site or ''}:{max_gen_granularity or ''}:"
            f"{max_irr_period or ''}:{max_irr_site or ''}:{max_irr_granularity or ''}:{clean_window}"
        )
        cached = cache.get(cache_key)
        if cached is not None:
            return cached

    latest_dgpr = (
        DgprDailyRecord.objects.filter(site_id__in=site_ids)
        .order_by("-date")
        .values_list("date", flat=True)
        .first()
    )

    custom_range_active = False
    parsed_start = None
    parsed_end = None
    if start_date_str and end_date_str:
        try:
            parsed_start = _date.fromisoformat(str(start_date_str))
            parsed_end = _date.fromisoformat(str(end_date_str))
            if parsed_start <= parsed_end:
                custom_range_active = True
        except ValueError:
            parsed_start = parsed_end = None

    if custom_range_active:
        start_date = parsed_start
        end_date = parsed_end
        effective_days = max(1, (end_date - start_date).days + 1)
    else:
        end_date = latest_dgpr or timezone.localdate()
        start_date = end_date - timedelta(days=range_days - 1)
        effective_days = range_days

    prev_end = start_date - timedelta(days=1)
    prev_start = prev_end - timedelta(days=effective_days - 1)

    # Inverter DC/AC capacity per site
    inverters = list(
        DgprInverter.objects.filter(site_id__in=site_ids, is_active=True)
        .select_related("site")
        .order_by("site__name", "sr_no", "name")
    )
    site_dc_kwp = defaultdict(float)
    site_ac_kw = defaultdict(float)
    site_modules = defaultdict(int)
    site_inv_count = defaultdict(int)
    for inv in inverters:
        site_dc_kwp[inv.site_id] += inv.dc_capacity
        site_ac_kw[inv.site_id] += inv.inverter_capacity_kw
        site_modules[inv.site_id] += inv.total_modules
        site_inv_count[inv.site_id] += 1

    # Daily series for current & previous periods (also yields period totals without extra queries)
    def _daily_map(d0, d1):
        rec_rows = (
            DgprDailyRecord.objects.filter(site_id__in=site_ids, date__range=(d0, d1))
            .values("date")
            .annotate(
                net_kwh=Sum("net_billed"),
                irr_sum=Sum("irradiation"),
                irr=Avg("irradiation"),
                on_time=Count("id", filter=Q(is_on_time=True)),
                total=Count("id"),
            )
        )
        inv_rows = (
            DgprInverterGeneration.objects.filter(
                daily_record__site_id__in=site_ids, daily_record__date__range=(d0, d1)
            )
            .values("daily_record__date")
            .annotate(gen_kwh=Sum("generation_kwh"), cleaned=Sum("modules_cleaned"))
        )
        by_date = {}
        for r in rec_rows:
            by_date[r["date"]] = {
                "net_kwh": float(r["net_kwh"] or 0.0),
                "net_mwh": round((r["net_kwh"] or 0.0) / 1000.0, 3),
                "irr_sum": float(r["irr_sum"] or 0.0),
                "irr": round(r["irr"] or 0.0, 2),
                "on_time": int(r["on_time"] or 0),
                "total": int(r["total"] or 0),
                "gen_kwh": 0.0,
                "gen_mwh": 0.0,
                "cleaned": 0,
            }
        for r in inv_rows:
            dt = r["daily_record__date"]
            entry = by_date.setdefault(
                dt,
                {
                    "net_kwh": 0.0,
                    "net_mwh": 0.0,
                    "irr_sum": 0.0,
                    "irr": 0.0,
                    "on_time": 0,
                    "total": 0,
                    "gen_kwh": 0.0,
                    "gen_mwh": 0.0,
                    "cleaned": 0,
                },
            )
            entry["gen_kwh"] = float(r["gen_kwh"] or 0.0)
            entry["gen_mwh"] = round((r["gen_kwh"] or 0.0) / 1000.0, 3)
            entry["cleaned"] = int(r["cleaned"] or 0)
        return by_date

    cur_daily_map = _daily_map(start_date, end_date)
    prev_daily_map = _daily_map(prev_start, prev_end)

    sub_counts = Submission.objects.filter(
        site_id__in=site_ids,
        checklist_date__range=(min(prev_start, start_date), max(prev_end, end_date)),
    ).aggregate(
        cur=Count("id", filter=Q(checklist_date__range=(start_date, end_date))),
        prev=Count("id", filter=Q(checklist_date__range=(prev_start, prev_end))),
    )

    def _totals_from_daily(by_date, sub_count):
        gen_kwh = sum(v["gen_kwh"] for v in by_date.values())
        net_kwh = sum(v["net_kwh"] for v in by_date.values())
        irr_sum = sum(v["irr_sum"] for v in by_date.values())
        total_recs = sum(v["total"] for v in by_date.values())
        on_time_recs = sum(v["on_time"] for v in by_date.values())
        cleaned = sum(v["cleaned"] for v in by_date.values())
        return {
            "gen_mwh": round(gen_kwh / 1000.0, 2),
            "net_billed_mwh": round(net_kwh / 1000.0, 2),
            "avg_irr": round((irr_sum / total_recs) if total_recs else 0.0, 2),
            "modules_cleaned": int(cleaned),
            "total_dgpr": int(total_recs),
            "on_time_dgpr": int(on_time_recs),
            "checklists": int(sub_count or 0),
        }

    cur_tot = _totals_from_daily(cur_daily_map, sub_counts["cur"])
    prev_tot = _totals_from_daily(prev_daily_map, sub_counts["prev"])

    # Dynamic Target MWh across sites: sum (monthly_target / days_in_month) for each
    # site and each actually logged DPGR date within [start_date, end_date].
    site_logged_pairs = list(
        DgprDailyRecord.objects.filter(site_id__in=site_ids, date__range=(start_date, end_date))
        .values_list("site_id", "date")
        .distinct()
    )
    all_logged_dates = {dt for _, dt in site_logged_pairs}
    logged_days = len(all_logged_dates)

    target_map = {}
    gii_target_map = {}
    if all_logged_dates:
        ym_q = Q()
        for yr, mo in {(dt.year, dt.month) for dt in all_logged_dates}:
            ym_q |= Q(year=yr, month=mo)
        for row in DgprMonthlyTarget.objects.filter(ym_q, site_id__in=site_ids).values(
            "site_id", "year", "month", "projected_generation_kwh", "projected_gii"
        ):
            if row["projected_generation_kwh"] is not None:
                target_map[(row["site_id"], row["year"], row["month"])] = float(
                    row["projected_generation_kwh"]
                )
            if row["projected_gii"] is not None:
                gii_target_map[(row["site_id"], row["year"], row["month"])] = float(
                    row["projected_gii"]
                )

    dynamic_target_kwh = 0.0
    targeted_pairs = []
    dynamic_gii_target = 0.0
    gii_targeted_pairs = []
    for sid, dt in site_logged_pairs:
        days_in_mo = monthrange(dt.year, dt.month)[1]
        proj_kwh = target_map.get((sid, dt.year, dt.month))
        if proj_kwh is not None and proj_kwh > 0:
            dynamic_target_kwh += proj_kwh / days_in_mo
            targeted_pairs.append((sid, dt))
        proj_gii = gii_target_map.get((sid, dt.year, dt.month))
        if proj_gii is not None and proj_gii > 0:
            dynamic_gii_target += proj_gii / days_in_mo
            gii_targeted_pairs.append((sid, dt))

    scaled_target_mwh = round(dynamic_target_kwh / 1000.0, 2) if dynamic_target_kwh > 0 else None
    targeted_site_ids = {sid for sid, _ in targeted_pairs}
    logged_site_ids = {sid for sid, _ in site_logged_pairs}
    if scaled_target_mwh is not None and len(targeted_pairs) < len(site_logged_pairs):
        pair_q = Q()
        for sid, dt in targeted_pairs:
            pair_q |= Q(site_id=sid, date=dt)
        targeted_export_kwh = (
            DgprDailyRecord.objects.filter(pair_q).aggregate(total=Sum("net_billed"))["total"] or 0.0
        )
        target_actual_mwh = round(float(targeted_export_kwh) / 1000.0, 2)
    else:
        target_actual_mwh = cur_tot["net_billed_mwh"]

    logged_yms = {(dt.year, dt.month) for dt in all_logged_dates}
    if len(logged_yms) == 1:
        yr, mo = next(iter(logged_yms))
        base_days_label = f"{logged_days}/{monthrange(yr, mo)[1]} days"
    else:
        base_days_label = f"{logged_days} logged day{'s' if logged_days != 1 else ''}"
    target_days_label = base_days_label
    if scaled_target_mwh is not None and len(logged_site_ids) > 1 and len(targeted_site_ids) < len(logged_site_ids):
        target_days_label = f"{target_days_label} · {len(targeted_site_ids)}/{len(logged_site_ids)} sites"
    target_diff_mwh = (
        round(target_actual_mwh - scaled_target_mwh, 2)
        if scaled_target_mwh is not None and scaled_target_mwh > 0
        else None
    )
    target_diff_pct = (
        round(((target_actual_mwh - scaled_target_mwh) / scaled_target_mwh) * 100.0, 1)
        if scaled_target_mwh is not None and scaled_target_mwh > 0
        else None
    )

    scaled_gii_target = round(dynamic_gii_target, 2) if dynamic_gii_target > 0 else None
    gii_targeted_site_ids = {sid for sid, _ in gii_targeted_pairs}
    if scaled_gii_target is not None and len(gii_targeted_pairs) < len(site_logged_pairs):
        gii_pair_q = Q()
        for sid, dt in gii_targeted_pairs:
            gii_pair_q |= Q(site_id=sid, date=dt)
        targeted_irr_sum = (
            DgprDailyRecord.objects.filter(gii_pair_q).aggregate(total=Sum("irradiation"))["total"] or 0.0
        )
        target_irr_actual = round(float(targeted_irr_sum), 2)
    else:
        target_irr_actual = round(sum(v["irr_sum"] for v in cur_daily_map.values()), 2)

    target_irr_days_label = base_days_label
    if scaled_gii_target is not None and len(logged_site_ids) > 1 and len(gii_targeted_site_ids) < len(logged_site_ids):
        target_irr_days_label = f"{target_irr_days_label} · {len(gii_targeted_site_ids)}/{len(logged_site_ids)} sites"
    target_irr_diff = (
        round(target_irr_actual - scaled_gii_target, 2)
        if scaled_gii_target is not None and scaled_gii_target > 0
        else None
    )
    target_irr_diff_pct = (
        round(((target_irr_actual - scaled_gii_target) / scaled_gii_target) * 100.0, 1)
        if scaled_gii_target is not None and scaled_gii_target > 0
        else None
    )

    daily = []
    for i in range(effective_days):
        dt = start_date + timedelta(days=i)
        pdt = prev_start + timedelta(days=i)
        c_row = cur_daily_map.get(dt, {})
        p_row = prev_daily_map.get(pdt, {})
        daily.append(
            {
                "date": dt.isoformat(),
                "label": dt.strftime("%b %d"),
                "gen_mwh": c_row.get("gen_mwh", 0.0),
                "prev_gen_mwh": p_row.get("gen_mwh", 0.0),
                "net_mwh": c_row.get("net_mwh", 0.0),
                "irradiation": c_row.get("irr", 0.0),
                "cleaned": c_row.get("cleaned", 0),
                "on_time_dgpr": c_row.get("on_time", 0),
            }
        )

    # Site-by-site breakdown
    site_rec_rows = {
        r["site_id"]: r
        for r in DgprDailyRecord.objects.filter(site_id__in=site_ids, date__range=(start_date, end_date))
        .values("site_id")
        .annotate(
            net_kwh=Sum("net_billed"),
            irr_sum=Sum("irradiation"),
            irr_avg=Avg("irradiation"),
            recs=Count("id"),
            on_time=Count("id", filter=Q(is_on_time=True)),
        )
    }
    site_inv_rows = {
        r["daily_record__site_id"]: r
        for r in DgprInverterGeneration.objects.filter(
            daily_record__site_id__in=site_ids, daily_record__date__range=(start_date, end_date)
        )
        .values("daily_record__site_id")
        .annotate(gen_kwh=Sum("generation_kwh"), cleaned=Sum("modules_cleaned"))
    }
    site_sub_rows = {
        r["site_id"]: r["cnt"]
        for r in Submission.objects.filter(site_id__in=site_ids, checklist_date__range=(start_date, end_date))
        .values("site_id")
        .annotate(cnt=Count("id"))
    }

    today_ist = timezone.localdate()
    mtd_start = today_ist.replace(day=1)
    mtd_rec_rows = {
        r["site_id"]: r
        for r in DgprDailyRecord.objects.filter(site_id__in=site_ids, date__range=(mtd_start, today_ist))
        .values("site_id")
        .annotate(
            net_kwh=Sum("net_billed"),
            irr_sum=Sum("irradiation"),
            recs=Count("id"),
            on_time=Count("id", filter=Q(is_on_time=True)),
        )
    }
    mtd_inv_rows = {
        r["daily_record__site_id"]: r
        for r in DgprInverterGeneration.objects.filter(
            daily_record__site_id__in=site_ids, daily_record__date__range=(mtd_start, today_ist)
        )
        .values("daily_record__site_id")
        .annotate(gen_kwh=Sum("generation_kwh"))
    }

    site_breakdown = []
    for s in sites:
        r_rec = site_rec_rows.get(s.id, {})
        r_inv = site_inv_rows.get(s.id, {})
        gen_kwh = float(r_inv.get("gen_kwh") or 0.0)
        net_kwh = float(r_rec.get("net_kwh") or 0.0)
        dc_kwp = site_dc_kwp.get(s.id, 0.0)
        irr_sum = float(r_rec.get("irr_sum") or 0.0)
        specific_yield = round(gen_kwh / dc_kwp, 2) if dc_kwp > 0 else 0.0
        export_yield = round(net_kwh / dc_kwp, 2) if dc_kwp > 0 else 0.0
        pr_pct = round((gen_kwh / (dc_kwp * irr_sum)) * 100.0, 1) if (dc_kwp > 0 and irr_sum > 0) else 0.0
        recs = int(r_rec.get("recs") or 0)
        on_time = int(r_rec.get("on_time") or 0)
        cleaned = int(r_inv.get("cleaned") or 0)
        total_mods = site_modules.get(s.id, 0)
        cleaning_pct = min(100.0, _safe_pct(cleaned, total_mods)) if total_mods else 0.0
        mtd_gen_kwh = float(mtd_inv_rows.get(s.id, {}).get("gen_kwh") or 0.0)
        mtd_irr_sum = float(mtd_rec_rows.get(s.id, {}).get("irr_sum") or 0.0)
        mtd_pr_pct = round((mtd_gen_kwh / (dc_kwp * mtd_irr_sum)) * 100.0, 1) if (dc_kwp > 0 and mtd_irr_sum > 0) else 0.0

        site_breakdown.append(
            {
                "id": s.id,
                "name": s.name,
                "dc_kwp": round(dc_kwp, 1),
                "ac_kw": round(site_ac_kw.get(s.id, 0.0), 1),
                "inverters": site_inv_count.get(s.id, 0),
                "gen_mwh": round(gen_kwh / 1000.0, 2),
                "net_billed_mwh": round(net_kwh / 1000.0, 2),
                "specific_yield": specific_yield,
                "export_yield": export_yield,
                "avg_irradiation": round(float(r_rec.get("irr_avg") or 0.0), 2),
                "pr_pct": min(100.0, pr_pct),
                "mtd_pr_pct": min(100.0, mtd_pr_pct),
                "on_time_dgpr_pct": _safe_pct(on_time, recs),
                "checklist_pct": min(100.0, _safe_pct(site_sub_rows.get(s.id, 0), effective_days)),
                "cleaning_pct": round(cleaning_pct, 1),
                "modules_cleaned": cleaned,
            }
        )

    avail_dates = list(
        DgprDailyRecord.objects.filter(site_id__in=site_ids)
        .dates("date", "month", order="DESC")
    )
    available_inv_months = [
        {"value": d.strftime("%Y-%m"), "label": d.strftime("%b %Y")}
        for d in avail_dates
    ]
    db_years = sorted({d.year for d in avail_dates}, reverse=True)
    base_y = end_date.year
    available_years = sorted(set(db_years + list(range(base_y - 4, base_y + 1))), reverse=True)
    anchor_year = int(cmp_year) if (cmp_year and cmp_mode == "year") else (db_years[0] if db_years else end_date.year)
    comparison = build_monthly_comparison(
        site_ids=site_ids,
        sites=sites,
        anchor_year=anchor_year,
        mode=cmp_mode,
        month=cmp_month,
        quarter=cmp_quarter,
        half=cmp_half,
        from_month=cmp_from,
        to_month=cmp_to,
        years_back=cmp_years,
        site_dc_kwp=site_dc_kwp,
    )
    monthly = comparison["bars"] if cmp_mode == "year" else build_monthly_comparison(
        site_ids=site_ids,
        sites=sites,
        anchor_year=end_date.year,
        mode="year",
        site_dc_kwp=site_dc_kwp,
    )["bars"]

    # Inverter-level yield comparison (supports optional inv_month="YYYY-MM")
    import calendar
    from datetime import date as _date

    inv_start, inv_end = start_date, end_date
    inv_period_label = f"{start_date.strftime('%b %d')} – {end_date.strftime('%b %d, %Y')}"
    if inv_month and "-" in str(inv_month):
        try:
            yy, mm = [int(x) for x in str(inv_month).split("-", 1)]
            if 1 <= mm <= 12 and 2000 <= yy <= 2100:
                last_day = calendar.monthrange(yy, mm)[1]
                inv_start = _date(yy, mm, 1)
                inv_end = _date(yy, mm, last_day)
                inv_period_label = inv_start.strftime("%B %Y")
        except (TypeError, ValueError):
            inv_month = None

    inv_gen_rows = {
        r["inverter_id"]: r
        for r in DgprInverterGeneration.objects.filter(
            inverter__in=inverters,
            daily_record__date__range=(inv_start, inv_end),
        )
        .values("inverter_id")
        .annotate(gen_kwh=Sum("generation_kwh"), cleaned=Sum("modules_cleaned"))
    }
    inverter_list = []
    by_site_inv = defaultdict(list)
    for inv in inverters:
        row = inv_gen_rows.get(inv.id, {})
        g_kwh = float(row.get("gen_kwh") or 0.0)
        dc = inv.dc_capacity or 0.0
        item = {
            "id": inv.id,
            "sr_no": inv.sr_no,
            "name": inv.name,
            "site_id": inv.site_id,
            "site_name": inv.site.name,
            "ac_kw": inv.inverter_capacity_kw,
            "dc_kwp": round(dc, 1),
            "gen_kwh": round(g_kwh, 1),
            "specific_yield": round(g_kwh / dc, 2) if dc > 0 else 0.0,
            "modules_cleaned": int(row.get("cleaned") or 0),
        }
        inverter_list.append(item)
        by_site_inv[inv.site_id].append(item)

    remarks_by_site = {}
    if inv_month:
        remarks_by_site = {
            r.site_id: r.remark
            for r in DgprLowestInverterRemark.objects.filter(
                site_id__in=site_ids, year=inv_start.year, month=inv_start.month
            )
        }

    daily_remarks_by_site = defaultdict(list)
    for dr in (
        DgprDailyRecord.objects.filter(site_id__in=site_ids, date__range=(inv_start, inv_end))
        .exclude(best_inverter_reason="", worst_inverter_reason="")
        .order_by("-date")
    ):
        daily_remarks_by_site[dr.site_id].append(
            {
                "date": dr.date.isoformat(),
                "best_reason": dr.best_inverter_reason,
                "worst_reason": dr.worst_inverter_reason,
            }
        )

    inverters_by_site = []
    for s in sites:
        s_invs = by_site_inv.get(s.id, [])
        if not s_invs:
            continue
        total_kwh = sum(x["gen_kwh"] for x in s_invs)
        for x in s_invs:
            x["share_pct"] = round((x["gen_kwh"] / total_kwh) * 100.0, 1) if total_kwh > 0 else 0.0
        lowest_inv = min(s_invs, key=lambda x: (x["share_pct"], x["gen_kwh"]))
        inverters_by_site.append(
            {
                "site_id": s.id,
                "site_name": s.name,
                "total_kwh": round(total_kwh, 1),
                "total_dc_kwp": round(sum(x["dc_kwp"] for x in s_invs), 1),
                "lowest_inverter_name": lowest_inv["name"],
                "lowest_remark": remarks_by_site.get(s.id, ""),
                "daily_remarks": daily_remarks_by_site.get(s.id, []),
                "inverters": s_invs,
            }
        )

    inverter_list.sort(key=lambda x: x["specific_yield"], reverse=True)

    def _shift_month_back(d):
        import calendar
        y = d.year if d.month > 1 else d.year - 1
        m = d.month - 1 if d.month > 1 else 12
        max_d = calendar.monthrange(y, m)[1]
        return d.replace(year=y, month=m, day=min(d.day, max_d))

    def _pct_delta(cur, prev):
        if not prev:
            return None
        return round(((cur - prev) / prev) * 100.0, 1)

    def _custom_site_breakdown(r_start_str, r_end_str, include_prev_month=False):
        if not (r_start_str or r_end_str):
            r_start, r_end = mtd_start, today_ist
        else:
            try:
                r_start = _date.fromisoformat(r_start_str) if r_start_str else _date.fromisoformat(r_end_str)
                r_end = _date.fromisoformat(r_end_str) if r_end_str else r_start
                if r_end < r_start:
                    r_start, r_end = r_end, r_start
            except ValueError:
                return site_breakdown

        try:
            if not (r_start_str or r_end_str):
                r_rec_rows = mtd_rec_rows
                r_inv_rows = mtd_inv_rows
            else:
                r_rec_rows = {
                    r["site_id"]: r
                    for r in DgprDailyRecord.objects.filter(site_id__in=site_ids, date__range=(r_start, r_end))
                    .values("site_id")
                    .annotate(
                        net_kwh=Sum("net_billed"),
                        irr_sum=Sum("irradiation"),
                        recs=Count("id"),
                        on_time=Count("id", filter=Q(is_on_time=True)),
                    )
                }
                r_inv_rows = {
                    r["daily_record__site_id"]: r
                    for r in DgprInverterGeneration.objects.filter(
                        daily_record__site_id__in=site_ids, daily_record__date__range=(r_start, r_end)
                    )
                    .values("daily_record__site_id")
                    .annotate(gen_kwh=Sum("generation_kwh"))
                }
            p_rec_rows = {}
            p_inv_rows = {}
            if include_prev_month:
                p_start = _shift_month_back(r_start)
                p_end = _shift_month_back(r_end)
                p_rec_rows = {
                    r["site_id"]: r
                    for r in DgprDailyRecord.objects.filter(site_id__in=site_ids, date__range=(p_start, p_end))
                    .values("site_id")
                    .annotate(net_kwh=Sum("net_billed"))
                }
                p_inv_rows = {
                    r["daily_record__site_id"]: r
                    for r in DgprInverterGeneration.objects.filter(
                        daily_record__site_id__in=site_ids, daily_record__date__range=(p_start, p_end)
                    )
                    .values("daily_record__site_id")
                    .annotate(gen_kwh=Sum("generation_kwh"))
                }
            out = []
            for s in sites:
                r_rec = r_rec_rows.get(s.id, {})
                r_inv = r_inv_rows.get(s.id, {})
                gen_kwh = float(r_inv.get("gen_kwh") or 0.0)
                net_kwh = float(r_rec.get("net_kwh") or 0.0)
                dc_kwp = site_dc_kwp.get(s.id, 0.0)
                irr_sum = float(r_rec.get("irr_sum") or 0.0)
                specific_yield = round(gen_kwh / dc_kwp, 2) if dc_kwp > 0 else 0.0
                export_yield = round(net_kwh / dc_kwp, 2) if dc_kwp > 0 else 0.0
                pr_pct = round((gen_kwh / (dc_kwp * irr_sum)) * 100.0, 1) if (dc_kwp > 0 and irr_sum > 0) else 0.0
                recs = int(r_rec.get("recs") or 0)
                on_time = int(r_rec.get("on_time") or 0)
                mtd_gen_kwh = float(mtd_inv_rows.get(s.id, {}).get("gen_kwh") or 0.0)
                mtd_irr_sum = float(mtd_rec_rows.get(s.id, {}).get("irr_sum") or 0.0)
                mtd_pr_pct = round((mtd_gen_kwh / (dc_kwp * mtd_irr_sum)) * 100.0, 1) if (dc_kwp > 0 and mtd_irr_sum > 0) else 0.0
                p_gen_kwh = float(p_inv_rows.get(s.id, {}).get("gen_kwh") or 0.0)
                p_net_kwh = float(p_rec_rows.get(s.id, {}).get("net_kwh") or 0.0)
                p_yield = round(p_gen_kwh / dc_kwp, 2) if dc_kwp > 0 else 0.0
                p_export_yield = round(p_net_kwh / dc_kwp, 2) if dc_kwp > 0 else 0.0
                out.append(
                    {
                        "id": s.id,
                        "name": s.name,
                        "dc_kwp": round(dc_kwp, 1),
                        "gen_mwh": round(gen_kwh / 1000.0, 2),
                        "net_billed_mwh": round(net_kwh / 1000.0, 2),
                        "specific_yield": specific_yield,
                        "export_yield": export_yield,
                        "pr_pct": min(100.0, pr_pct),
                        "mtd_pr_pct": min(100.0, mtd_pr_pct),
                        "on_time_dgpr_pct": _safe_pct(on_time, recs),
                        "gen_mwh_delta_pct": _pct_delta(round(gen_kwh / 1000.0, 2), round(p_gen_kwh / 1000.0, 2)) if include_prev_month else None,
                        "net_billed_mwh_delta_pct": _pct_delta(round(net_kwh / 1000.0, 2), round(p_net_kwh / 1000.0, 2)) if include_prev_month else None,
                        "specific_yield_delta_pct": _pct_delta(specific_yield, p_yield) if include_prev_month else None,
                        "export_yield_delta_pct": _pct_delta(export_yield, p_export_yield) if include_prev_month else None,
                    }
                )
            return out
        except ValueError:
            return site_breakdown

    health_sites = _custom_site_breakdown(health_start, health_end)
    cmp_sites = _custom_site_breakdown(cmp_start, cmp_end, include_prev_month=True)

    mg_site_ids = site_ids
    if max_gen_site and str(max_gen_site).isdigit() and int(max_gen_site) in site_ids:
        mg_site_ids = [int(max_gen_site)]
    mg_qs = DgprInverterGeneration.objects.filter(daily_record__site_id__in=mg_site_ids)
    has_gran_filter = bool(
        max_gen_granularity
        and (
            max_gen_granularity.startswith("month:")
            or max_gen_granularity.startswith("quarter:")
            or max_gen_granularity.startswith("year:")
        )
    )
    if max_gen_period == "all" or has_gran_filter:
        pass
    elif max_gen_period and max_gen_period.startswith("year:"):
        try:
            mg_qs = mg_qs.filter(daily_record__date__year=int(max_gen_period.split(":", 1)[1]))
        except ValueError:
            mg_qs = mg_qs.filter(daily_record__date__range=(start_date, end_date))
    elif max_gen_period and max_gen_period.startswith("month:"):
        try:
            y_s, m_s = max_gen_period.split(":", 1)[1].split("-", 1)
            mg_qs = mg_qs.filter(daily_record__date__year=int(y_s), daily_record__date__month=int(m_s))
        except ValueError:
            mg_qs = mg_qs.filter(daily_record__date__range=(start_date, end_date))
    else:
        mg_qs = mg_qs.filter(daily_record__date__range=(start_date, end_date))

    if max_gen_granularity and max_gen_granularity.startswith("month:"):
        try:
            m_num = int(max_gen_granularity.split(":", 1)[1])
            if 1 <= m_num <= 12:
                mg_qs = mg_qs.filter(daily_record__date__month=m_num)
        except ValueError:
            pass
    elif max_gen_granularity and max_gen_granularity.startswith("quarter:"):
        try:
            q_num = int(max_gen_granularity.split(":", 1)[1])
            if 1 <= q_num <= 4:
                q_months = [1, 2, 3] if q_num == 1 else [4, 5, 6] if q_num == 2 else [7, 8, 9] if q_num == 3 else [10, 11, 12]
                mg_qs = mg_qs.filter(daily_record__date__month__in=q_months)
        except ValueError:
            pass
    elif max_gen_granularity and max_gen_granularity.startswith("year:"):
        try:
            y_num = int(max_gen_granularity.split(":", 1)[1])
            mg_qs = mg_qs.filter(daily_record__date__year=y_num)
        except ValueError:
            pass

    mg_rows = list(
        mg_qs.values("daily_record__date", "daily_record__site__name")
        .annotate(val_kwh=Sum("generation_kwh"))
        .order_by("-val_kwh")
    )
    best_row = mg_rows[0] if mg_rows else None
    best_label = best_row["daily_record__date"].strftime("%d %b %Y") if best_row else ""
    best_site = best_row["daily_record__site__name"] if best_row else ""

    max_kwh = float(best_row["val_kwh"] or 0.0) if best_row else 0.0
    avg_kwh = (sum(float(d["val_kwh"] or 0.0) for d in mg_rows) / len(mg_rows)) if mg_rows else 0.0
    diff_pct = round(((max_kwh - avg_kwh) / avg_kwh) * 100.0, 1) if avg_kwh > 0 else None
    diff_mwh = round((max_kwh - avg_kwh) / 1000.0, 2) if avg_kwh > 0 else None
    max_gen = {
        "mwh": round(max_kwh / 1000.0, 2),
        "kwh": round(max_kwh, 1),
        "avg_mwh": round(avg_kwh / 1000.0, 2),
        "diff_pct": diff_pct,
        "diff_mwh": diff_mwh,
        "date": best_label,
        "site_name": best_site,
    }

    mi_site_ids = site_ids
    if max_irr_site and str(max_irr_site).isdigit() and int(max_irr_site) in site_ids:
        mi_site_ids = [int(max_irr_site)]
    mi_qs = DgprDailyRecord.objects.filter(site_id__in=mi_site_ids, irradiation__gt=0)
    has_mi_gran = bool(
        max_irr_granularity
        and (
            max_irr_granularity.startswith("month:")
            or max_irr_granularity.startswith("quarter:")
            or max_irr_granularity.startswith("year:")
        )
    )
    if max_irr_period == "all" or has_mi_gran:
        pass
    else:
        mi_qs = mi_qs.filter(date__range=(start_date, end_date))

    if max_irr_granularity and max_irr_granularity.startswith("month:"):
        try:
            m_num = int(max_irr_granularity.split(":", 1)[1])
            if 1 <= m_num <= 12:
                mi_qs = mi_qs.filter(date__month=m_num)
        except ValueError:
            pass
    elif max_irr_granularity and max_irr_granularity.startswith("quarter:"):
        try:
            q_num = int(max_irr_granularity.split(":", 1)[1])
            if 1 <= q_num <= 4:
                q_months = [1, 2, 3] if q_num == 1 else [4, 5, 6] if q_num == 2 else [7, 8, 9] if q_num == 3 else [10, 11, 12]
                mi_qs = mi_qs.filter(date__month__in=q_months)
        except ValueError:
            pass
    elif max_irr_granularity and max_irr_granularity.startswith("year:"):
        try:
            y_num = int(max_irr_granularity.split(":", 1)[1])
            mi_qs = mi_qs.filter(date__year=y_num)
        except ValueError:
            pass

    mi_rows = list(
        mi_qs.annotate(inv_gen_sum=Sum("inverter_generations__generation_kwh"))
        .values("date", "site_id", "site__name", "irradiation", "inv_gen_sum")
        .order_by("-irradiation")
    )
    best_irr = mi_rows[0] if mi_rows else None
    max_irr_val = float(best_irr["irradiation"] or 0.0) if best_irr else 0.0
    avg_irr_val = (sum(float(r["irradiation"] or 0.0) for r in mi_rows) / len(mi_rows)) if mi_rows else 0.0
    mi_sy_vals = []
    for r in mi_rows:
        sid = r["site_id"]
        dc_val = float(site_dc_kwp.get(sid, 0.0) or 0.0)
        gen_val = float(r["inv_gen_sum"] or 0.0)
        if dc_val > 0 and gen_val > 0:
            mi_sy_vals.append(gen_val / dc_val)
    mi_spec_yield = (sum(mi_sy_vals) / len(mi_sy_vals)) if mi_sy_vals else 0.0
    irr_diff_pct = round(((max_irr_val - avg_irr_val) / avg_irr_val) * 100.0, 1) if avg_irr_val > 0 else None
    irr_diff_val = round(max_irr_val - avg_irr_val, 2) if avg_irr_val > 0 else None
    max_irr = {
        "val": round(max_irr_val, 2),
        "avg_val": round(avg_irr_val, 2),
        "specific_yield": round(mi_spec_yield, 2),
        "diff_pct": irr_diff_pct,
        "diff_val": irr_diff_val,
        "date": best_irr["date"].strftime("%d %b %Y") if best_irr else "",
        "site_name": best_irr["site__name"] if best_irr else "",
    }

    cleaning_impact = build_cleaning_impact(
        site_ids=site_ids,
        sites=sites,
        site_dc_kwp=site_dc_kwp,
        start_date=start_date,
        end_date=end_date,
        window_days=clean_window,
    )

    payload = {
        "range_days": effective_days,
        "custom_range": custom_range_active,
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "period_label": f"{start_date.strftime('%b %d')} – {end_date.strftime('%b %d, %Y')}",
        "year": anchor_year,
        "available_years": available_years,
        "comparison": comparison,
        "summary": {
            **cur_tot,
            "prev_gen_mwh": prev_tot["gen_mwh"],
            "prev_net_billed_mwh": prev_tot["net_billed_mwh"],
            "prev_avg_irr": prev_tot["avg_irr"],
            "prev_modules_cleaned": prev_tot["modules_cleaned"],
            "target_mwh": scaled_target_mwh,
            "target_actual_mwh": target_actual_mwh,
            "target_pct": _safe_pct(target_actual_mwh, scaled_target_mwh) if scaled_target_mwh else None,
            "target_diff_mwh": target_diff_mwh,
            "target_diff_pct": target_diff_pct,
            "target_irr_kwh_m2": scaled_gii_target,
            "target_irr_actual_kwh_m2": target_irr_actual,
            "target_irr_pct": _safe_pct(target_irr_actual, scaled_gii_target) if scaled_gii_target else None,
            "target_irr_diff": target_irr_diff,
            "target_irr_diff_pct": target_irr_diff_pct,
            "target_irr_days_label": target_irr_days_label,
            "logged_days": logged_days,
            "target_days_label": target_days_label,
            "on_time_dgpr_pct": _safe_pct(cur_tot["on_time_dgpr"], cur_tot["total_dgpr"]),
            "total_dc_kwp": round(sum(site_dc_kwp.values()), 1),
            "total_ac_kw": round(sum(site_ac_kw.values()), 1),
            "active_inverters": len(inverters),
        },
        "daily": daily,
        "sites": site_breakdown,
        "health_sites": health_sites,
        "cmp_sites": cmp_sites,
        "max_gen": max_gen,
        "max_irr": max_irr,
        "monthly": monthly,
        "inverters": inverter_list,
        "inverters_by_site": inverters_by_site,
        "inv_month": inv_month or "",
        "inv_period_label": inv_period_label,
        "available_inv_months": available_inv_months,
        "cleaning_impact": cleaning_impact,
    }
    if cache_key:
        cache.set(cache_key, payload, timeout=cache_ttl)
    return payload
