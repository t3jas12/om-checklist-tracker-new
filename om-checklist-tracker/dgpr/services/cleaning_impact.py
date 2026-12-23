from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta

from checklist.models import Site
from dgpr.models import DgprDailyRecord, DgprInverter, DgprInverterGeneration, DgprSiteSetting


def _inv_daily_pr(gen_kwh: float, irr: float, dc_kwp: float) -> float | None:
    """Return inverter-level daily PR (%) = gen_kwh / (dc_kwp * irr) * 100."""
    if dc_kwp <= 0 or irr <= 0:
        return None
    return round((gen_kwh / (dc_kwp * irr)) * 100.0, 2)


def compute_cleaning_impact(
    sites: list[Site],
    start_date: date,
    end_date: date,
    window_days: int = 7,
) -> dict:
    """
    Detect inverter-wise cleaning cycles within [start_date, end_date] and compare
    average Generation (kWh) and average PR (%) for:
      - Before window: 7 days strictly before cleaning day [d - 7, d - 1]
      - After window:  7 days including cleaning day    [d, d + 6]
    """
    if not sites:
        return {
            "cycles": [],
            "summary": {
                "total_cycles": 0,
                "completed_cycles": 0,
                "avg_pr_gain": None,
                "avg_gen_gain_kwh": None,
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

    inverters = list(
        DgprInverter.objects.filter(site_id__in=site_ids, is_active=True).order_by("site__name", "sr_no", "name")
    )
    inv_ids = [inv.id for inv in inverters]

    site_tariff: dict[int, float] = {}
    for st in DgprSiteSetting.objects.filter(site_id__in=site_ids):
        if st.tariff_inr is not None:
            site_tariff[st.site_id] = float(st.tariff_inr)

    pad_start = start_date - timedelta(days=window_days + 2)
    pad_end = end_date + timedelta(days=window_days + 2)

    # Site-level daily irradiation lookup
    irr_by_site_date: dict[tuple[int, date], float] = {}
    for rec in DgprDailyRecord.objects.filter(
        site_id__in=site_ids, date__range=(pad_start, pad_end)
    ).values("site_id", "date", "irradiation"):
        irr_by_site_date[(rec["site_id"], rec["date"])] = float(rec["irradiation"] or 0.0)

    # Inverter-level daily generation & cleaning lookup
    inv_day_map: dict[int, dict[date, dict]] = defaultdict(dict)
    for row in (
        DgprInverterGeneration.objects.filter(
            inverter_id__in=inv_ids,
            daily_record__date__range=(pad_start, pad_end),
        )
        .select_related("daily_record")
        .values("inverter_id", "daily_record__site_id", "daily_record__date", "generation_kwh", "modules_cleaned")
    ):
        dt = row["daily_record__date"]
        sid = row["daily_record__site_id"]
        gen_kwh = float(row["generation_kwh"] or 0.0)
        cleaned = int(row["modules_cleaned"] or 0)
        irr = irr_by_site_date.get((sid, dt), 0.0)
        inv_day_map[row["inverter_id"]][dt] = {
            "gen_kwh": gen_kwh,
            "cleaned": cleaned,
            "irr": irr,
        }

    cycles: list[dict] = []
    for inv in inverters:
        day_map = inv_day_map.get(inv.id, {})
        if not day_map:
            continue

        site = site_map[inv.site_id]
        dc_kwp = float(inv.dc_capacity or 0.0)
        total_mods = int(inv.total_modules or 0)
        tariff = site_tariff.get(inv.site_id)

        clean_days = sorted(
            dt for dt, info in day_map.items()
            if start_date <= dt <= end_date and info["cleaned"] > 0
        )
        if not clean_days:
            continue

        # Group consecutive cleaning days on the same inverter into one cycle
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

            # 7 days strictly BEFORE cleaning start: [c_start - 7, c_start - 1]
            before_dates = [c_start - timedelta(days=i) for i in range(1, window_days + 1)]
            # 7 days AFTER INCLUDING cleaning day: [c_start, c_start + 6]
            after_dates = [c_start + timedelta(days=i) for i in range(0, window_days)]

            before_gens = [day_map[d]["gen_kwh"] for d in before_dates if d in day_map]
            after_gens = [day_map[d]["gen_kwh"] for d in after_dates if d in day_map]

            before_yields = [
                round(day_map[d]["gen_kwh"] / dc_kwp, 3)
                for d in before_dates if d in day_map and dc_kwp > 0
            ]
            after_yields = [
                round(day_map[d]["gen_kwh"] / dc_kwp, 3)
                for d in after_dates if d in day_map and dc_kwp > 0
            ]

            before_prs = [
                p for d in before_dates if d in day_map
                for p in [_inv_daily_pr(day_map[d]["gen_kwh"], day_map[d]["irr"], dc_kwp)]
                if p is not None
            ]
            after_prs = [
                p for d in after_dates if d in day_map
                for p in [_inv_daily_pr(day_map[d]["gen_kwh"], day_map[d]["irr"], dc_kwp)]
                if p is not None
            ]

            gen_before = round(sum(before_gens) / len(before_gens), 1) if before_gens else None
            gen_after = round(sum(after_gens) / len(after_gens), 1) if after_gens else None
            gen_gain = round(gen_after - gen_before, 1) if (gen_before is not None and gen_after is not None) else None

            yield_before = round(sum(before_yields) / len(before_yields), 2) if before_yields else None
            yield_after = round(sum(after_yields) / len(after_yields), 2) if after_yields else None
            yield_gain = round(yield_after - yield_before, 2) if (yield_before is not None and yield_after is not None) else None

            pr_before = round(sum(before_prs) / len(before_prs), 2) if before_prs else None
            pr_after = round(sum(after_prs) / len(after_prs), 2) if after_prs else None
            pr_gain = round(pr_after - pr_before, 2) if (pr_before is not None and pr_after is not None) else None

            # Status based on PR gain (or generation gain if PR unavailable)
            metric_gain = pr_gain if pr_gain is not None else gen_gain
            if metric_gain is not None:
                if (pr_gain is not None and pr_gain >= 1.5) or (pr_gain is None and gen_gain is not None and gen_gain > 0):
                    status = "effective"
                    status_label = "Effective"
                elif metric_gain > 0:
                    status = "marginal"
                    status_label = "Marginal"
                else:
                    status = "low"
                    status_label = "Low Impact"
            else:
                status = "pending"
                status_label = "Pending Data"

            est_gain_inr = None
            if tariff is not None and gen_gain is not None:
                est_gain_inr = round(gen_gain * window_days * tariff, 0)

            cycle_label = (
                c_start.strftime("%d %b")
                if c_start == c_end
                else f"{c_start.strftime('%d %b')}–{c_end.strftime('%d %b')}"
            )

            cycles.append({
                "site_id": site.id,
                "site_name": site.name,
                "inverter_id": inv.id,
                "inverter_name": inv.name,
                "start_date": c_start.isoformat(),
                "end_date": c_end.isoformat(),
                "cycle_label": cycle_label,
                "days_count": len(grp),
                "modules_cleaned": mods_cleaned,
                "total_modules": total_mods,
                "gen_before": gen_before,
                "gen_after": gen_after,
                "gen_gain": gen_gain,
                "yield_before": yield_before,
                "yield_after": yield_after,
                "yield_gain": yield_gain,
                "pr_before": pr_before,
                "pr_after": pr_after,
                "pr_gain": pr_gain,
                "est_gain_inr": est_gain_inr,
                "before_days_logged": len(before_gens),
                "after_days_logged": len(after_gens),
                "status": status,
                "status_label": status_label,
            })

    cycles.sort(key=lambda c: (c["start_date"], c["site_name"], c["inverter_name"]), reverse=True)

    pr_completed = [c for c in cycles if c["pr_gain"] is not None]
    gen_completed = [c for c in cycles if c["gen_gain"] is not None]
    yield_completed = [c for c in cycles if c["yield_gain"] is not None]
    avg_yield_gain = (
        round(sum(c["yield_gain"] for c in yield_completed) / len(yield_completed), 2)
        if yield_completed
        else None
    )
    avg_pr_gain = (
        round(sum(c["pr_gain"] for c in pr_completed) / len(pr_completed), 2)
        if pr_completed
        else None
    )
    avg_gen_gain_kwh = (
        round(sum(c["gen_gain"] for c in gen_completed) / len(gen_completed), 1)
        if gen_completed
        else None
    )
    est_vals = [c["est_gain_inr"] for c in cycles if c["est_gain_inr"] is not None]
    total_est_gain_inr = round(sum(est_vals), 0) if est_vals else 0.0

    by_site_gains: dict[str, list[float]] = defaultdict(list)
    for c in pr_completed:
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
            "completed_cycles": len(gen_completed),
            "avg_pr_gain": avg_pr_gain,
            "avg_gen_gain_kwh": avg_gen_gain_kwh,
            "avg_yield_gain": avg_yield_gain,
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
