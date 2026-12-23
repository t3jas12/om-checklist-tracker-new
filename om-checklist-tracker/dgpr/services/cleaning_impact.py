from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta

from django.db.models import Sum

from checklist.models import Site
from dgpr.models import DgprDailyRecord, DgprInverter, DgprSiteSetting


def _daily_pr_and_yield(gen_kwh: float, irr: float, dc_kwp: float) -> tuple[float | None, float | None]:
    """Return (pr_pct, specific_yield) for a single site-day."""
    if dc_kwp <= 0:
        return None, None
    spec_yield = gen_kwh / dc_kwp
    if irr <= 0:
        return None, round(spec_yield, 3)
    pr_pct = (gen_kwh / (dc_kwp * irr)) * 100.0
    return round(pr_pct, 2), round(spec_yield, 3)


def compute_cleaning_impact(
    sites: list[Site],
    start_date: date,
    end_date: date,
    window_days: int = 3,
    min_cleaned_ratio: float = 0.0,
) -> dict:
    """
    Detect cleaning cycles per site within [start_date, end_date] and compare
    average PR% in the `window_days` before vs `window_days` after each cycle.
    """
    if not sites:
        return {
            "cycles": [],
            "summary": {
                "total_cycles": 0,
                "completed_cycles": 0,
                "avg_pr_gain": None,
                "effective_count": 0,
                "marginal_count": 0,
                "low_impact_count": 0,
                "pending_count": 0,
                "total_est_gain_inr": 0.0,
                "has_tariff": False,
                "best_site": None,
                "window_days": window_days,
            },
        }

    site_ids = [s.id for s in sites]
    site_map = {s.id: s for s in sites}

    # DC capacity & total modules per site
    site_dc_kwp: dict[int, float] = defaultdict(float)
    site_total_modules: dict[int, int] = defaultdict(int)
    for inv in DgprInverter.objects.filter(site_id__in=site_ids, is_active=True):
        site_dc_kwp[inv.site_id] += float(inv.dc_capacity or 0.0)
        site_total_modules[inv.site_id] += int(inv.total_modules or 0)

    # Optional tariff per site
    site_tariff: dict[int, float] = {}
    for st in DgprSiteSetting.objects.filter(site_id__in=site_ids):
        if st.tariff_inr is not None:
            site_tariff[st.site_id] = float(st.tariff_inr)

    # Fetch records with extra padding for before/after windows
    pad_start = start_date - timedelta(days=window_days + 2)
    pad_end = end_date + timedelta(days=window_days + 2)

    qs = (
        DgprDailyRecord.objects.filter(
            site_id__in=site_ids,
            date__range=(pad_start, pad_end),
        )
        .annotate(
            gen_kwh=Sum("inverter_generations__generation_kwh"),
            cleaned=Sum("inverter_generations__modules_cleaned"),
        )
        .order_by("site_id", "date")
    )

    records_by_site: dict[int, dict[date, dict]] = defaultdict(dict)
    for r in qs:
        gen_kwh = float(r.gen_kwh or 0.0)
        irr = float(r.irradiation or 0.0)
        cleaned = int(r.cleaned or 0)
        dc_kwp = site_dc_kwp.get(r.site_id, 0.0)
        pr_pct, spec_yield = _daily_pr_and_yield(gen_kwh, irr, dc_kwp)
        records_by_site[r.site_id][r.date] = {
            "gen_kwh": gen_kwh,
            "irr": irr,
            "cleaned": cleaned,
            "pr_pct": pr_pct,
            "spec_yield": spec_yield,
        }

    cycles: list[dict] = []
    for sid in site_ids:
        site = site_map[sid]
        day_map = records_by_site.get(sid, {})
        if not day_map:
            continue

        total_mods = site_total_modules.get(sid, 0)
        dc_kwp = site_dc_kwp.get(sid, 0.0)
        tariff = site_tariff.get(sid)

        # Find cleaning days inside [start_date, end_date]
        clean_days = sorted(
            dt for dt, info in day_map.items()
            if start_date <= dt <= end_date and info["cleaned"] > 0
        )
        if not clean_days:
            continue

        # Group consecutive cleaning days into cycles
        groups: list[list[date]] = []
        for dt in clean_days:
            if groups and (dt - groups[-1][-1]).days == 1:
                groups[-1].append(dt)
            else:
                groups.append([dt])

        for grp in groups:
            c_start = grp[0]
            c_end = grp[-1]
            mods_cleaned = sum(day_map[d]["cleaned"] for d in grp)
            if min_cleaned_ratio > 0 and total_mods > 0:
                if (mods_cleaned / total_mods) < min_cleaned_ratio:
                    continue

            before_dates = [c_start - timedelta(days=i) for i in range(1, window_days + 1)]
            after_dates = [c_end + timedelta(days=i) for i in range(1, window_days + 1)]

            before_prs = [
                day_map[d]["pr_pct"] for d in before_dates
                if d in day_map and day_map[d]["pr_pct"] is not None
            ]
            after_prs = [
                day_map[d]["pr_pct"] for d in after_dates
                if d in day_map and day_map[d]["pr_pct"] is not None
            ]
            before_yields = [
                day_map[d]["spec_yield"] for d in before_dates
                if d in day_map and day_map[d]["spec_yield"] is not None
            ]
            after_yields = [
                day_map[d]["spec_yield"] for d in after_dates
                if d in day_map and day_map[d]["spec_yield"] is not None
            ]
            after_irrs = [
                day_map[d]["irr"] for d in after_dates
                if d in day_map and day_map[d]["irr"] > 0
            ]

            pr_before = round(sum(before_prs) / len(before_prs), 2) if before_prs else None
            pr_after = round(sum(after_prs) / len(after_prs), 2) if after_prs else None
            y_before = round(sum(before_yields) / len(before_yields), 2) if before_yields else None
            y_after = round(sum(after_yields) / len(after_yields), 2) if after_yields else None

            if pr_before is not None and pr_after is not None:
                pr_gain = round(pr_after - pr_before, 2)
                if pr_gain >= 1.5:
                    status = "effective"
                    status_label = "Effective"
                elif pr_gain > 0:
                    status = "marginal"
                    status_label = "Marginal"
                else:
                    status = "low"
                    status_label = "Low Impact"
            else:
                pr_gain = None
                status = "pending"
                status_label = "Pending Data"

            # Estimated revenue gain over the `window_days` after-window
            est_gain_inr = None
            if (
                tariff is not None
                and pr_gain is not None
                and dc_kwp > 0
                and after_irrs
            ):
                avg_irr_after = sum(after_irrs) / len(after_irrs)
                est_kwh_gain = (pr_gain / 100.0) * dc_kwp * avg_irr_after * window_days
                est_gain_inr = round(est_kwh_gain * tariff, 0)

            cycle_label = (
                c_start.strftime("%d %b")
                if c_start == c_end
                else f"{c_start.strftime('%d %b')}–{c_end.strftime('%d %b')}"
            )

            cycles.append({
                "site_id": sid,
                "site_name": site.name,
                "start_date": c_start.isoformat(),
                "end_date": c_end.isoformat(),
                "cycle_label": cycle_label,
                "days_count": len(grp),
                "modules_cleaned": mods_cleaned,
                "total_modules": total_mods,
                "pr_before": pr_before,
                "pr_after": pr_after,
                "pr_gain": pr_gain,
                "yield_before": y_before,
                "yield_after": y_after,
                "est_gain_inr": est_gain_inr,
                "before_days_logged": len(before_prs),
                "after_days_logged": len(after_prs),
                "status": status,
                "status_label": status_label,
            })

    # Sort newest cycle first
    cycles.sort(key=lambda c: (c["end_date"], c["site_name"]), reverse=True)

    completed = [c for c in cycles if c["pr_gain"] is not None]
    avg_pr_gain = (
        round(sum(c["pr_gain"] for c in completed) / len(completed), 2)
        if completed
        else None
    )
    est_vals = [c["est_gain_inr"] for c in completed if c["est_gain_inr"] is not None]
    total_est_gain_inr = round(sum(est_vals), 0) if est_vals else 0.0

    # Best site by average PR gain
    by_site_gains: dict[str, list[float]] = defaultdict(list)
    for c in completed:
        by_site_gains[c["site_name"]].append(c["pr_gain"])
    best_site = None
    best_avg = None
    for s_name, g_list in by_site_gains.items():
        avg_g = sum(g_list) / len(g_list)
        if best_avg is None or avg_g > best_avg:
            best_avg = avg_g
            best_site = {"name": s_name, "avg_pr_gain": round(avg_g, 2)}

    return {
        "cycles": cycles,
        "summary": {
            "total_cycles": len(cycles),
            "completed_cycles": len(completed),
            "avg_pr_gain": avg_pr_gain,
            "effective_count": sum(1 for c in cycles if c["status"] == "effective"),
            "marginal_count": sum(1 for c in cycles if c["status"] == "marginal"),
            "low_impact_count": sum(1 for c in cycles if c["status"] == "low"),
            "pending_count": sum(1 for c in cycles if c["status"] == "pending"),
            "total_est_gain_inr": total_est_gain_inr,
            "has_tariff": bool(site_tariff),
            "best_site": best_site,
            "window_days": window_days,
        },
    }
