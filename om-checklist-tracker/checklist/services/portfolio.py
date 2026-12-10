import calendar
import math
from collections import defaultdict
from datetime import date, timedelta

from django.db.models import Avg, Sum
from django.utils import timezone

from checklist.models import Site, StakeholderAccount, Submission
from dgpr.models import (
    DgprDailyRecord,
    DgprInverter,
    DgprInverterGeneration,
    DgprMonthlyTarget,
    DgprSiteSetting,
)

# Updated CEA Baseline / Standard Coal / U.S. EPA Equivalent Tree Planting formulas
CEA_CO2_KG_PER_KWH = 0.708
CEA_COAL_KG_PER_KWH = 0.5
EPA_CO2_KG_PER_TREE = 21.0

MONTH_ABBR = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def get_stakeholder_account(user):
    """Return active StakeholderAccount for a non-staff user, or None."""
    if not user or not user.is_authenticated or user.is_staff:
        return None
    try:
        acc = user.stakeholder_account
    except (AttributeError, StakeholderAccount.DoesNotExist):
        return None
    if not acc.active:
        return None
    return acc


def is_stakeholder(user):
    """Return True if the logged-in user is an active read-only portfolio account."""
    return get_stakeholder_account(user) is not None


def stakeholder_sites_qs(user):
    """Return queryset of active Sites explicitly assigned to this StakeholderAccount."""
    acc = get_stakeholder_account(user)
    if acc is None:
        return Site.objects.none()
    return acc.sites.filter(active=True).order_by("name")


def compute_cea_environmental_impact(gen_kwh):
    """
    Convert PV generation (kWh) using the updated CEA / EPA formulas:
      - Co2 Reduction Updated CEA Baseline (Tonnes) = (gen_kwh * 0.708) / 1000
      - Standard Coal Savings (Tonnes) = (gen_kwh * 0.5) / 1000
      - Equivalent Tree Planting (U.S. EPA) = (co2_tonnes / 21) * 1000
    """
    val = max(0.0, float(gen_kwh or 0.0))
    co2_kg = val * CEA_CO2_KG_PER_KWH
    co2_tonnes = co2_kg / 1000.0
    coal_kg = val * CEA_COAL_KG_PER_KWH
    coal_tonnes = coal_kg / 1000.0
    trees_exact = (co2_tonnes / EPA_CO2_KG_PER_TREE) * 1000.0
    return {
        "gen_kwh": round(val, 2),
        "co2_kg": round(co2_kg, 1),
        "co2_tonnes": round(co2_tonnes, 2),
        "coal_kg": round(coal_kg, 1),
        "coal_tonnes": round(coal_tonnes, 2),
        "trees_exact": round(trees_exact, 1),
        "trees_count": int(round(trees_exact)),
    }


def format_inr_compact(amount):
    """Format INR currency cleanly without N/A clutter."""
    amt = float(amount or 0.0)
    if amt >= 10000000:
        return f"₹{amt / 10000000.0:.2f} Cr"
    if amt >= 100000:
        return f"₹{amt / 100000.0:.2f} L"
    return f"₹{amt:,.0f}"


def _resolve_period_window(period, today, custom_month=None, start_date_str=None, end_date_str=None):
    norm = (period or "month").strip().lower()
    if norm not in {"today", "7d", "30d", "month", "ytd", "all", "custom_month", "custom_days"}:
        norm = "month"
    if norm == "custom_month" and custom_month:
        try:
            yy, mm = [int(x) for x in str(custom_month).strip().split("-", 1)]
            if 1 <= mm <= 12 and 2000 <= yy <= 2100:
                m_start = date(yy, mm, 1)
                m_end = min(today, date(yy, mm, calendar.monthrange(yy, mm)[1]))
                if m_end < m_start:
                    m_end = m_start
                return norm, m_start, m_end, m_start.strftime("%B %Y")
        except (ValueError, TypeError):
            pass
        norm = "month"
    if norm == "custom_days" and (start_date_str or end_date_str):
        try:
            s_d = date.fromisoformat(str(start_date_str).strip()) if start_date_str else today
            e_d = date.fromisoformat(str(end_date_str).strip()) if end_date_str else s_d
            if e_d < s_d:
                s_d, e_d = e_d, s_d
            if e_d > today:
                e_d = today
            if s_d > e_d:
                s_d = e_d
            lbl = s_d.strftime("%d %b %Y") if s_d == e_d else f"{s_d.strftime('%d %b')} – {e_d.strftime('%d %b %Y')}"
            return norm, s_d, e_d, lbl
        except (ValueError, TypeError):
            pass
        norm = "month"
    if norm == "today":
        return norm, today, today, "Today"
    if norm == "7d":
        return norm, today - timedelta(days=6), today, "Last 7 Days"
    if norm == "30d":
        return norm, today - timedelta(days=29), today, "Last 30 Days"
    if norm == "ytd":
        return norm, date(today.year, 1, 1), today, f"Year {today.year} (YTD)"
    if norm == "all":
        return norm, date(2000, 1, 1), today, "All Time (Cumulative)"
    return "month", today.replace(day=1), today, today.strftime("%B %Y")


_RING_COLORS = ["#22d3ee", "#fb7185", "#a3e635", "#fbbf24", "#c084fc"]


def build_portfolio_overview_payload(
    user,
    site_id=None,
    site_ids_filter=None,
    compare_all=False,
    period="month",
    custom_month=None,
    start_date_str=None,
    end_date_str=None,
):
    """
    Build read-only plant performance, revenue, target, and CEA/MNRE environmental metrics
    scoped strictly to the StakeholderAccount's assigned active sites.
    By default (when no explicit multi-site comparison is selected), displays ONLY the best performing site.
    """
    today = timezone.localdate()
    all_assigned = list(stakeholder_sites_qs(user).prefetch_related("equipment"))
    all_assigned_ids = [s.id for s in all_assigned]

    norm_period, d_start, d_end, period_label = _resolve_period_window(
        period, today, custom_month=custom_month, start_date_str=start_date_str, end_date_str=end_date_str
    )
    if norm_period == "all" and all_assigned_ids:
        earliest_d = (
            DgprDailyRecord.objects.filter(site_id__in=all_assigned_ids)
            .order_by("date")
            .values_list("date", flat=True)
            .first()
        )
        if earliest_d:
            d_start = earliest_d

    # Rank assigned sites by period generation (falling back to lifetime generation) to identify best performer
    period_gen_rank = {
        r["daily_record__site_id"]: float(r["g"] or 0.0)
        for r in DgprInverterGeneration.objects.filter(
            daily_record__site_id__in=all_assigned_ids,
            daily_record__date__range=[d_start, d_end],
        )
        .values("daily_record__site_id")
        .annotate(g=Sum("generation_kwh"))
    } if all_assigned_ids else {}
    life_gen_rank = {
        r["daily_record__site_id"]: float(r["g"] or 0.0)
        for r in DgprInverterGeneration.objects.filter(daily_record__site_id__in=all_assigned_ids)
        .values("daily_record__site_id")
        .annotate(g=Sum("generation_kwh"))
    } if all_assigned_ids else {}

    best_site = None
    if all_assigned:
        best_site = max(
            all_assigned,
            key=lambda s: (
                period_gen_rank.get(s.id, 0.0),
                life_gen_rank.get(s.id, 0.0),
                -all_assigned.index(s),
            ),
        )

    selected_site = None
    selected_site_ids = []
    is_default_best = False

    if site_ids_filter:
        allowed_map = {s.id: s for s in all_assigned}
        picked = []
        for sid in site_ids_filter:
            if sid in allowed_map and sid not in [x.id for x in picked]:
                picked.append(allowed_map[sid])
        if len(picked) == 1:
            selected_site = picked[0]
            scoped_sites = [selected_site]
            selected_site_ids = [selected_site.id]
        elif len(picked) > 1:
            scoped_sites = picked[:5]
            selected_site_ids = [s.id for s in scoped_sites]
        else:
            selected_site = best_site
            scoped_sites = [best_site] if best_site else []
            selected_site_ids = [best_site.id] if best_site else []
            is_default_best = best_site is not None
    elif compare_all and len(all_assigned) > 1:
        top_ranked = sorted(
            all_assigned,
            key=lambda s: (-period_gen_rank.get(s.id, 0.0), -life_gen_rank.get(s.id, 0.0), s.name.lower()),
        )
        scoped_sites = top_ranked[:5]
        selected_site_ids = [s.id for s in scoped_sites]
    elif site_id:
        selected_site = next((s for s in all_assigned if s.id == site_id), None) or best_site
        scoped_sites = [selected_site] if selected_site else []
        selected_site_ids = [selected_site.id] if selected_site else []
    else:
        selected_site = best_site
        scoped_sites = [best_site] if best_site else []
        selected_site_ids = [best_site.id] if best_site else []
        is_default_best = best_site is not None

    site_ids = [s.id for s in scoped_sites]

    # 1. Hardware DC/AC/Modules across scoped sites
    inverters = list(
        DgprInverter.objects.filter(site_id__in=site_ids, is_active=True).order_by("site_id", "sr_no")
    )
    site_dc_kwp = defaultdict(float)
    site_ac_kw = defaultdict(float)
    site_modules = defaultdict(int)
    site_inv_count = defaultdict(int)
    for inv in inverters:
        site_dc_kwp[inv.site_id] += float(inv.dc_capacity or 0.0)
        site_ac_kw[inv.site_id] += float(inv.inverter_capacity_kw or 0.0)
        site_modules[inv.site_id] += int(inv.total_modules or 0)
        site_inv_count[inv.site_id] += 1

    tariffs = {
        ts.site_id: float(ts.tariff_inr)
        for ts in DgprSiteSetting.objects.filter(site_id__in=site_ids, tariff_inr__isnull=False)
        if ts.tariff_inr and ts.tariff_inr > 0
    }

    # 2. Lifetime Cumulative Totals (for live environmental impact baseline)
    lifetime_gen_kwh = float(
        DgprInverterGeneration.objects.filter(daily_record__site_id__in=site_ids).aggregate(
            total=Sum("generation_kwh")
        )["total"]
        or 0.0
    )
    lifetime_impact = compute_cea_environmental_impact(lifetime_gen_kwh)

    # 3. Period Generation, Net Billed, Irradiation, Cleaning
    rec_qs = DgprDailyRecord.objects.filter(site_id__in=site_ids, date__range=[d_start, d_end])
    days_by_site = defaultdict(int)
    for sid, _d_val in rec_qs.values_list("site_id", "date"):
        days_by_site[sid] += 1

    rec_agg_by_site = {}
    for sid in site_ids:
        site_recs = rec_qs.filter(site_id=sid)
        agg = site_recs.aggregate(net_kwh=Sum("net_billed"), irr_sum=Sum("irradiation"), irr_avg=Avg("irradiation"))
        rec_agg_by_site[sid] = {
            "net_kwh": float(agg["net_kwh"] or 0.0),
            "irr_sum": float(agg["irr_sum"] or 0.0),
            "irr_avg": float(agg["irr_avg"] or 0.0),
            "days": days_by_site.get(sid, 0),
        }

    inv_agg_by_site = {
        r["daily_record__site_id"]: {
            "gen_kwh": float(r["gen_kwh"] or 0.0),
            "cleaned": int(r["cleaned"] or 0),
        }
        for r in DgprInverterGeneration.objects.filter(
            daily_record__site_id__in=site_ids, daily_record__date__range=[d_start, d_end]
        )
        .values("daily_record__site_id")
        .annotate(gen_kwh=Sum("generation_kwh"), cleaned=Sum("modules_cleaned"))
    }

    # 4. Asset Availability (high-level operational %, no fault line-items leaked)
    from checklist.services.summary import summarize_submission_choices

    latest_sub_by_site_tmpl = {}
    recent_subs = (
        Submission.objects.filter(site_id__in=site_ids, checklist_date__range=[max(d_start, today - timedelta(days=7)), d_end])
        .select_related("template")
        .prefetch_related("answers__item")
        .order_by("checklist_date", "submitted_at")
    )
    for sub in recent_subs:
        latest_sub_by_site_tmpl[(sub.site_id, sub.template_id)] = summarize_submission_choices(sub, list(sub.answers.all()))

    non_op_by_site = defaultdict(int)
    total_units_by_site = defaultdict(int)
    for (sid, _tid), ch_sum in latest_sub_by_site_tmpl.items():
        if ch_sum:
            non_op_by_site[sid] += int(ch_sum.get("non_operational_count") or 0)
            total_units_by_site[sid] += int(ch_sum.get("total_count") or 0)

    # 5. Monthly Targets for Current Anchor Month (or scaled)
    targets_by_site = {
        t.site_id: t
        for t in DgprMonthlyTarget.objects.filter(site_id__in=site_ids, year=today.year, month=today.month)
    }

    total_dc_kwp = round(sum(site_dc_kwp.get(sid, 0.0) for sid in site_ids), 1)
    total_ac_kw = round(sum(site_ac_kw.get(sid, 0.0) for sid in site_ids), 1)
    total_modules = sum(site_modules.get(sid, 0) for sid in site_ids)
    total_inverters = sum(site_inv_count.get(sid, 0) for sid in site_ids)

    period_gen_kwh = 0.0
    period_net_kwh = 0.0
    period_cleaned = 0
    weighted_irr_num = 0.0
    weighted_irr_den = 0
    weighted_pr_num = 0.0
    weighted_pr_den = 0.0
    weighted_cuf_num = 0.0
    weighted_cuf_den = 0.0
    total_revenue_inr = 0.0
    has_any_tariff = False
    target_kwh_total = 0.0

    site_rows = []
    for s in scoped_sites:
        sid = s.id
        dc = round(site_dc_kwp.get(sid, 0.0), 1)
        inv_cnt = site_inv_count.get(sid, 0)
        rec = rec_agg_by_site.get(sid, {"net_kwh": 0.0, "irr_sum": 0.0, "irr_avg": 0.0, "days": 0})
        inv_a = inv_agg_by_site.get(sid, {"gen_kwh": 0.0, "cleaned": 0})
        g_kwh = inv_a["gen_kwh"]
        n_kwh = rec["net_kwh"]
        irr_sum = rec["irr_sum"]
        days_cnt = rec["days"]

        period_gen_kwh += g_kwh
        period_net_kwh += n_kwh
        period_cleaned += inv_a["cleaned"]

        if days_cnt > 0 and rec["irr_avg"] > 0:
            weighted_irr_num += rec["irr_avg"] * days_cnt
            weighted_irr_den += days_cnt

        pr_pct = round(min(100.0, (n_kwh / (dc * irr_sum)) * 100.0), 1) if (dc > 0 and irr_sum > 0 and n_kwh > 0) else 0.0
        if pr_pct <= 0 and dc > 0 and irr_sum > 0 and g_kwh > 0:
            pr_pct = round(min(100.0, (g_kwh / (dc * irr_sum)) * 100.0), 1)
        if dc > 0 and irr_sum > 0:
            weighted_pr_num += n_kwh if n_kwh > 0 else g_kwh
            weighted_pr_den += dc * irr_sum

        cuf_cap = site_ac_kw.get(sid, 0.0) or dc
        cuf_pct = round(min(100.0, (g_kwh / (cuf_cap * 24.0 * days_cnt)) * 100.0), 1) if (cuf_cap > 0 and days_cnt > 0) else 0.0
        if cuf_cap > 0 and days_cnt > 0:
            weighted_cuf_num += g_kwh
            weighted_cuf_den += cuf_cap * 24.0 * days_cnt

        spec_yield = round(g_kwh / dc / max(1, days_cnt), 2) if dc > 0 else 0.0
        tariff = tariffs.get(sid)
        rev_inr = None
        if tariff:
            has_any_tariff = True
            rev_inr = round(n_kwh * tariff, 2)
            total_revenue_inr += rev_inr

        tgt_obj = targets_by_site.get(sid)
        if tgt_obj and tgt_obj.projected_generation_kwh:
            target_kwh_total += float(tgt_obj.projected_generation_kwh)

        checked_units = total_units_by_site.get(sid, 0)
        non_op = non_op_by_site.get(sid, 0)
        site_avail = round(((checked_units - non_op) / checked_units) * 100.0, 1) if checked_units > 0 else 100.0

        site_imp = compute_cea_environmental_impact(g_kwh)
        site_rows.append({
            "site": s,
            "dc_kwp": dc,
            "inverters_count": inv_cnt,
            "modules_count": site_modules.get(sid, 0),
            "gen_kwh": round(g_kwh, 1),
            "net_billed_kwh": round(n_kwh, 1),
            "pr_pct": pr_pct,
            "cuf_pct": cuf_pct,
            "specific_yield": spec_yield,
            "avg_irr": round(rec["irr_avg"], 2),
            "cleaned_modules": inv_a["cleaned"],
            "days_logged": days_cnt,
            "co2_tonnes": site_imp["co2_tonnes"],
            "trees_count": site_imp["trees_count"],
            "revenue_inr": rev_inr,
            "revenue_display": format_inr_compact(rev_inr) if rev_inr is not None else "",
            "availability_pct": site_avail,
            "is_healthy": site_avail >= 95.0 and non_op == 0,
        })

    period_impact = compute_cea_environmental_impact(period_gen_kwh)
    fleet_pr_pct = round(min(100.0, (weighted_pr_num / weighted_pr_den) * 100.0), 1) if weighted_pr_den > 0 else 0.0
    fleet_cuf_pct = round(min(100.0, (weighted_cuf_num / weighted_cuf_den) * 100.0), 1) if weighted_cuf_den > 0 else 0.0
    fleet_avg_irr = round(weighted_irr_num / weighted_irr_den, 2) if weighted_irr_den > 0 else 0.0
    total_days_logged = sum(r["days_logged"] for r in site_rows)
    fleet_spec_yield = round(period_gen_kwh / total_dc_kwp / max(1, total_days_logged), 2) if total_dc_kwp > 0 else 0.0

    # Prior period average irradiation & generation for % increase/decrease comparison
    effective_days = max(1, (d_end - d_start).days + 1)
    prev_end = d_start - timedelta(days=1)
    prev_start = prev_end - timedelta(days=effective_days - 1)
    prev_avg_irr = round(
        float(
            DgprDailyRecord.objects.filter(site_id__in=site_ids, date__range=[prev_start, prev_end]).aggregate(
                avg_irr=Avg("irradiation")
            )["avg_irr"]
            or 0.0
        ),
        2,
    )
    irr_delta_pct = (
        round(((fleet_avg_irr - prev_avg_irr) / prev_avg_irr) * 100.0, 1)
        if prev_avg_irr > 0 and fleet_avg_irr > 0
        else None
    )
    prev_gen_kwh = float(
        DgprInverterGeneration.objects.filter(
            daily_record__site_id__in=site_ids, daily_record__date__range=[prev_start, prev_end]
        ).aggregate(g=Sum("generation_kwh"))["g"]
        or 0.0
    )
    co2_delta_pct = (
        round(((period_gen_kwh - prev_gen_kwh) / prev_gen_kwh) * 100.0, 1)
        if prev_gen_kwh > 0 and period_gen_kwh > 0
        else None
    )

    # Multi-site Radial Tree Ring widget (up to 5 selected sites, percentile-scaled against max site in selected period)
    tree_rings = []
    tree_rings_total = 0
    if len(scoped_sites) > 1:
        ring_sites = scoped_sites[:5]
        raw_ring_data = []
        for s in ring_sites:
            s_gen = inv_agg_by_site.get(s.id, {}).get("gen_kwh", 0.0)
            imp = compute_cea_environmental_impact(s_gen)
            raw_ring_data.append((s, imp["trees_exact"], imp["trees_count"]))
        # Sort highest tree count to outermost ring for clear percentile comparison
        raw_ring_data.sort(key=lambda item: (-item[1], item[0].name.lower()))
        max_trees_exact = max((t_ex for _, t_ex, _ in raw_ring_data), default=0.0)
        tree_rings_total = sum(t_cnt for _, _, t_cnt in raw_ring_data)
        # Outermost ring starts at r=109 and steps inward by 14px for thicker 11.5px strokes
        for idx, (s, t_exact, t_count) in enumerate(raw_ring_data):
            radius = 109 - (idx * 14)
            circ = round(2 * math.pi * radius, 2)
            sweep_deg = 280.0
            max_arc = circ * (sweep_deg / 360.0)
            ratio = (t_exact / max_trees_exact) if max_trees_exact > 0 else 0.0
            visual_ratio = ratio * 0.90  # Max percentile fills ~90% of the ring sweep
            if t_exact > 0 and visual_ratio < 0.06:
                visual_ratio = 0.06
            arc_len = round(max_arc * visual_ratio, 2)
            angle_rad = math.radians(140.0 + (sweep_deg * visual_ratio))
            tip_x = round(125.0 + radius * math.cos(angle_rad), 1)
            tip_y = round(125.0 + radius * math.sin(angle_rad), 1)
            lbl_str = f"{t_count:,}"
            pill_w = max(24, len(lbl_str) * 6 + 10)
            tree_rings.append({
                "index": idx,
                "site_id": s.id,
                "site_name": s.name,
                "short_name": s.name[:16] + ("…" if len(s.name) > 16 else ""),
                "trees_count": t_count,
                "trees_label": lbl_str,
                "trees_exact": t_exact,
                "color": _RING_COLORS[idx % len(_RING_COLORS)],
                "radius": radius,
                "circumference": circ,
                "track_len": round(max_arc, 2),
                "arc_len": arc_len,
                "tip_x": tip_x,
                "tip_y": tip_y,
                "pill_w": pill_w,
                "pill_x": round(tip_x - (pill_w / 2.0), 1),
                "pill_y": round(tip_y - 8.5, 1),
                "pct_of_max": round((t_exact / max_trees_exact) * 100.0, 1) if max_trees_exact > 0 else 0.0,
            })

    # Month-progress scaling for monthly target comparison
    days_in_cur_month = calendar.monthrange(today.year, today.month)[1]
    effective_days = max(1, (d_end - d_start).days + 1)
    scale_factor = (today.day / days_in_cur_month) if norm_period == "month" else min(1.0, effective_days / days_in_cur_month)
    scaled_target_kwh = round(target_kwh_total * scale_factor, 1) if norm_period in ("month", "today", "7d", "30d") else round(target_kwh_total, 1)
    target_pct = round(min(150.0, (period_gen_kwh / scaled_target_kwh) * 100.0), 1) if scaled_target_kwh > 0 else 0.0

    total_checked_all = sum(total_units_by_site.values())
    total_non_op_all = sum(non_op_by_site.values())
    fleet_availability_pct = round(((total_checked_all - total_non_op_all) / total_checked_all) * 100.0, 1) if total_checked_all > 0 else 100.0

    # 6. Monthly Generation Trend (Jan - Dec current year)
    month_gen_rows = (
        DgprInverterGeneration.objects.filter(
            daily_record__site_id__in=site_ids,
            daily_record__date__year=today.year,
        )
        .values("daily_record__date__month")
        .annotate(gen_kwh=Sum("generation_kwh"))
    )
    gen_by_m = {r["daily_record__date__month"]: float(r["gen_kwh"] or 0.0) for r in month_gen_rows}
    max_m_kwh = max(gen_by_m.values(), default=0.0)
    monthly_bars = []
    for m_idx in range(1, 13):
        m_kwh = gen_by_m.get(m_idx, 0.0)
        bar_h = round((m_kwh / max_m_kwh) * 100.0, 1) if max_m_kwh > 0 else 0.0
        monthly_bars.append({
            "label": MONTH_ABBR[m_idx - 1],
            "month_num": m_idx,
            "gen_kwh": round(m_kwh, 1),
            "gen_mwh": round(m_kwh / 1000.0, 2),
            "height_pct": bar_h,
            "is_current": m_idx == today.month,
        })

    return {
        "today": today,
        "period": norm_period,
        "period_label": period_label,
        "start_date": d_start,
        "end_date": d_end,
        "all_sites": all_assigned,
        "selected_site": selected_site,
        "selected_site_ids": selected_site_ids,
        "scoped_sites": scoped_sites,
        "is_default_best": is_default_best,
        "best_site_id": best_site.id if best_site else None,
        "is_multi_site": len(scoped_sites) > 1,
        "co2_delta_pct": co2_delta_pct,
        "tree_rings": tree_rings,
        "tree_rings_total": tree_rings_total,
        "custom_month": (custom_month or today.strftime("%Y-%m")).strip(),
        "custom_start": d_start.isoformat(),
        "custom_end": d_end.isoformat(),
        "portfolio_title": selected_site.name if selected_site else f"{len(scoped_sites)} Active Solar Plant{'s' if len(scoped_sites) != 1 else ''}",
        "total_dc_kwp": total_dc_kwp,
        "total_ac_kw": total_ac_kw,
        "total_inverters": total_inverters,
        "total_modules": total_modules,
        "availability_pct": fleet_availability_pct,
        "period_gen_kwh": round(period_gen_kwh, 1),
        "period_net_kwh": round(period_net_kwh, 1),
        "pr_pct": fleet_pr_pct,
        "cuf_pct": fleet_cuf_pct,
        "avg_irr": fleet_avg_irr,
        "prev_avg_irr": prev_avg_irr,
        "irr_delta_pct": irr_delta_pct,
        "specific_yield": fleet_spec_yield,
        "modules_cleaned": period_cleaned,
        "has_tariff": has_any_tariff,
        "revenue_inr": round(total_revenue_inr, 2),
        "revenue_display": format_inr_compact(total_revenue_inr),
        "target_kwh": scaled_target_kwh,
        "target_pct": target_pct,
        "period_impact": period_impact,
        "lifetime_impact": lifetime_impact,
        "monthly_bars": monthly_bars,
        "site_rows": site_rows,
        "current_month_str": today.strftime("%Y-%m"),
    }
