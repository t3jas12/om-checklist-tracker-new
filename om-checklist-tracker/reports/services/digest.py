import calendar
from datetime import date, timedelta

from checklist.models import Site, Submission
from checklist.services.summary import build_executive_summary
from dgpr.models import DgprInverter
from dgpr.services.calculations import compute_monthly_dgpr


def build_daily_digest(
    target_date,
    sites=None,
    *,
    include_checklist=True,
    include_dgpr=True,
    checklist_date=None,
    dgpr_date=None,
):
    """
    Build a structured daily summary for `target_date` (or independent
    `checklist_date` / `dgpr_date` when Today/Yesterday offsets differ)
    scoped to `sites` (or all active sites if `sites is None`).
    """
    checklist_target_date = checklist_date or target_date
    dgpr_target_date = dgpr_date or target_date

    if sites is None:
        scoped_sites = list(Site.objects.filter(active=True).order_by("name"))
    else:
        scoped_sites = list(sites)

    site_ids = [s.id for s in scoped_sites]

    checklist_section = None
    checklist_submissions = []
    if include_checklist:
        checklist_submissions = list(
            Submission.objects.filter(checklist_date=checklist_target_date, site_id__in=site_ids)
            .select_related("site", "template", "submitted_by")
            .prefetch_related("answers__item")
            .order_by("site__name", "template__name")
        )
        subs_by_site = {}
        for sub in checklist_submissions:
            subs_by_site.setdefault(sub.site_id, []).append(sub)

        exec_summaries = build_executive_summary(checklist_submissions, sites=scoped_sites)
        exec_by_site = {item["site"].id: item for item in exec_summaries}

        site_rows = []
        sites_complete = 0
        total_non_op = 0
        total_exceeded = 0
        total_comments = 0

        for site in scoped_sites:
            assigned = list(
                site.checklists.filter(active=True)
                .select_related("template")
                .order_by("position", "template__name")
            )
            subs = subs_by_site.get(site.id, [])
            submitted_ids = {s.template_id for s in subs}
            pending_names = [sc.template.name for sc in assigned if sc.template_id not in submitted_ids]
            total_req = len(assigned) if assigned else 1
            completed_count = len(subs)
            is_complete = (completed_count >= total_req) if assigned else (completed_count > 0)
            if is_complete:
                sites_complete += 1
                status = "Complete"
            elif completed_count > 0:
                status = "Partial"
            else:
                status = "Pending"

            exec_item = exec_by_site.get(site.id, {})
            non_op = exec_item.get("total_non_operational", 0)
            exceeded = exec_item.get("total_exceeded", 0)
            comments = exec_item.get("total_comments", 0)
            total_non_op += non_op
            total_exceeded += exceeded
            total_comments += comments

            daily_rows = exec_item.get("daily_rows") or []
            review_checklists = daily_rows[0]["review_checklists"] if daily_rows else []

            site_rows.append({
                "site": site,
                "status": status,
                "is_complete": is_complete,
                "completed_count": completed_count,
                "total_required": len(assigned),
                "pending_names": pending_names,
                "non_operational_count": non_op,
                "exceeded_count": exceeded,
                "comments_count": comments,
                "review_checklists": review_checklists,
            })

        checklist_section = {
            "sites_total": len(scoped_sites),
            "sites_complete": sites_complete,
            "sites_pending": len(scoped_sites) - sites_complete,
            "total_submissions": len(checklist_submissions),
            "total_non_op": total_non_op,
            "total_exceeded": total_exceeded,
            "total_comments": total_comments,
            "site_rows": site_rows,
        }

    dgpr_section = None
    dgpr_sites = []
    if include_dgpr and site_ids:
        dgpr_site_ids = set(
            DgprInverter.objects.filter(site_id__in=site_ids, is_active=True)
            .values_list("site_id", flat=True)
            .distinct()
        )
        dgpr_sites = [s for s in scoped_sites if s.id in dgpr_site_ids]

        dgpr_rows = []
        logged_count = 0
        total_plant_gen = 0.0
        total_net_billed = 0.0
        total_cleaned = 0
        pr_samples = []

        for site in dgpr_sites:
            report = compute_monthly_dgpr(site, dgpr_target_date.year, dgpr_target_date.month)
            day_entry = report["daily"].get(dgpr_target_date, {})
            is_logged = bool(day_entry.get("is_logged"))
            plant_gen = day_entry.get("plant_total")
            net_billed = day_entry.get("net_billed")
            irr = day_entry.get("irradiation")
            net_diff = day_entry.get("net_diff")
            net_pr = day_entry.get("net_pr")
            cleaned = day_entry.get("cleaned_total") or 0
            tariff = report.get("tariff")

            if is_logged:
                logged_count += 1
                if plant_gen is not None:
                    total_plant_gen += float(plant_gen)
                if net_billed is not None:
                    total_net_billed += float(net_billed)
                total_cleaned += int(cleaned)
                if net_pr is not None:
                    pr_samples.append(net_pr * 100.0)

            dgpr_rows.append({
                "site": site,
                "is_logged": is_logged,
                "dc_capacity_kwp": report.get("total_dc_capacity"),
                "irradiation": irr,
                "plant_gen_kwh": plant_gen,
                "net_billed_kwh": net_billed,
                "net_diff_pct": (net_diff * 100.0) if net_diff is not None else None,
                "net_pr_pct": (net_pr * 100.0) if net_pr is not None else None,
                "cleaned_total": cleaned,
                "daily_revenue_inr": (
                    float(net_billed) * float(tariff)
                    if (is_logged and net_billed is not None and tariff is not None)
                    else None
                ),
                "mtd_plant_gen_kwh": report.get("total_plant_gen"),
                "mtd_net_pr_pct": (
                    report["total_net_pr"] * 100.0
                    if report.get("total_net_pr") is not None
                    else None
                ),
            })

        avg_pr = round(sum(pr_samples) / len(pr_samples), 2) if pr_samples else None
        dgpr_section = {
            "sites_total": len(dgpr_sites),
            "sites_logged": logged_count,
            "sites_pending": len(dgpr_sites) - logged_count,
            "total_plant_gen_kwh": total_plant_gen,
            "total_net_billed_kwh": total_net_billed,
            "avg_net_pr_pct": avg_pr,
            "total_cleaned_modules": total_cleaned,
            "site_rows": dgpr_rows,
        }

    has_any_data = bool(checklist_submissions) or bool(dgpr_section and dgpr_section["sites_logged"] > 0)

    return {
        "target_date": target_date,
        "checklist_date": checklist_target_date,
        "dgpr_date": dgpr_target_date,
        "sites": scoped_sites,
        "dgpr_sites": dgpr_sites,
        "include_checklist": include_checklist,
        "include_dgpr": include_dgpr,
        "has_any_data": has_any_data,
        "checklist": checklist_section,
        "dgpr": dgpr_section,
        "checklist_submissions": checklist_submissions,
    }


def _build_period_checklist_section(scoped_sites, site_ids, period_dates):
    """Aggregate checklist submissions, completion days, and faults over `period_dates`."""
    start_date, end_date = period_dates[0], period_dates[-1]
    total_days = len(period_dates)
    checklist_submissions = list(
        Submission.objects.filter(
            checklist_date__range=(start_date, end_date),
            site_id__in=site_ids,
        )
        .select_related("site", "template", "submitted_by")
        .prefetch_related("answers__item")
        .order_by("site__name", "checklist_date", "template__name")
    )
    subs_by_site_day = {}
    subs_by_site = {}
    for sub in checklist_submissions:
        subs_by_site.setdefault(sub.site_id, []).append(sub)
        subs_by_site_day.setdefault((sub.site_id, sub.checklist_date), []).append(sub)

    exec_summaries = build_executive_summary(checklist_submissions, sites=scoped_sites)
    exec_by_site = {item["site"].id: item for item in exec_summaries}

    site_rows = []
    total_days_complete = 0
    total_possible_site_days = len(scoped_sites) * total_days
    total_non_op = 0
    total_exceeded = 0
    total_comments = 0

    for site in scoped_sites:
        assigned_count = site.checklists.filter(active=True).count()
        days_complete = 0
        days_with_subs = 0
        for d in period_dates:
            day_subs = subs_by_site_day.get((site.id, d), [])
            if day_subs:
                days_with_subs += 1
            is_day_complete = (len(day_subs) >= assigned_count) if assigned_count else (len(day_subs) > 0)
            if is_day_complete:
                days_complete += 1

        total_days_complete += days_complete
        exec_item = exec_by_site.get(site.id, {})
        non_op = exec_item.get("total_non_operational", 0)
        exceeded = exec_item.get("total_exceeded", 0)
        comments = exec_item.get("total_comments", 0)
        total_non_op += non_op
        total_exceeded += exceeded
        total_comments += comments

        alert_days = [
            row
            for row in (exec_item.get("daily_rows") or [])
            if row["non_operational_count"] > 0 or row["exceeded_count"] > 0 or row["comments_count"] > 0
        ]

        site_rows.append({
            "site": site,
            "days_complete": days_complete,
            "days_with_subs": days_with_subs,
            "total_days": total_days,
            "total_submissions": len(subs_by_site.get(site.id, [])),
            "assigned_per_day": assigned_count,
            "non_operational_count": non_op,
            "exceeded_count": exceeded,
            "comments_count": comments,
            "alert_days": alert_days,
        })

    section = {
        "sites_total": len(scoped_sites),
        "total_days_complete": total_days_complete,
        "total_possible_site_days": total_possible_site_days,
        "total_submissions": len(checklist_submissions),
        "total_non_op": total_non_op,
        "total_exceeded": total_exceeded,
        "total_comments": total_comments,
        "site_rows": site_rows,
    }
    return section, checklist_submissions


def build_weekly_digest(end_date, sites=None, *, include_checklist=True, include_dgpr=True):
    """
    Build a 7-day rollup (`end_date - 6 days` through `end_date`) scoped to `sites`.
    """
    start_date = end_date - timedelta(days=6)
    all_week_dates = [start_date + timedelta(days=i) for i in range(7)]

    if sites is None:
        scoped_sites = list(Site.objects.filter(active=True).order_by("name"))
    else:
        scoped_sites = list(sites)

    site_ids = [s.id for s in scoped_sites]

    checklist_section = None
    checklist_submissions = []
    if include_checklist:
        checklist_section, checklist_submissions = _build_period_checklist_section(
            scoped_sites, site_ids, all_week_dates
        )

    dgpr_section = None
    dgpr_sites = []
    if include_dgpr and site_ids:
        dgpr_site_ids = set(
            DgprInverter.objects.filter(site_id__in=site_ids, is_active=True)
            .values_list("site_id", flat=True)
            .distinct()
        )
        dgpr_sites = [s for s in scoped_sites if s.id in dgpr_site_ids]

        month_keys = sorted({(d.year, d.month) for d in all_week_dates})
        end_month_key = (end_date.year, end_date.month)

        dgpr_rows = []
        total_plant_gen = 0.0
        total_net_billed = 0.0
        total_cleaned = 0
        total_logged_site_days = 0
        pr_samples = []

        for site in dgpr_sites:
            monthly_reports = {
                (y, m): compute_monthly_dgpr(site, y, m)
                for (y, m) in month_keys
            }
            end_report = monthly_reports[end_month_key]
            tariff = end_report.get("tariff")

            site_days_logged = 0
            site_plant_gen = 0.0
            site_net_billed = 0.0
            site_cleaned = 0
            site_pr_samples = []

            for d in all_week_dates:
                rep = monthly_reports[(d.year, d.month)]
                day_entry = rep["daily"].get(d, {})
                if day_entry.get("is_logged"):
                    site_days_logged += 1
                    if day_entry.get("plant_total") is not None:
                        site_plant_gen += float(day_entry["plant_total"])
                    if day_entry.get("net_billed") is not None:
                        site_net_billed += float(day_entry["net_billed"])
                    site_cleaned += int(day_entry.get("cleaned_total") or 0)
                    if day_entry.get("net_pr") is not None:
                        site_pr_samples.append(day_entry["net_pr"] * 100.0)

            total_logged_site_days += site_days_logged
            total_plant_gen += site_plant_gen
            total_net_billed += site_net_billed
            total_cleaned += site_cleaned
            pr_samples.extend(site_pr_samples)

            site_avg_pr = round(sum(site_pr_samples) / len(site_pr_samples), 2) if site_pr_samples else None
            dgpr_rows.append({
                "site": site,
                "days_logged": site_days_logged,
                "total_days": 7,
                "week_plant_gen_kwh": site_plant_gen,
                "week_net_billed_kwh": site_net_billed,
                "avg_net_pr_pct": site_avg_pr,
                "week_cleaned_total": site_cleaned,
                "week_revenue_inr": (site_net_billed * float(tariff)) if (tariff is not None and site_days_logged > 0) else None,
                "mtd_plant_gen_kwh": end_report.get("total_plant_gen"),
                "mtd_net_pr_pct": (end_report["total_net_pr"] * 100.0) if end_report.get("total_net_pr") is not None else None,
            })

        fleet_avg_pr = round(sum(pr_samples) / len(pr_samples), 2) if pr_samples else None
        dgpr_section = {
            "sites_total": len(dgpr_sites),
            "total_logged_site_days": total_logged_site_days,
            "total_possible_site_days": len(dgpr_sites) * 7,
            "total_plant_gen_kwh": total_plant_gen,
            "total_net_billed_kwh": total_net_billed,
            "avg_net_pr_pct": fleet_avg_pr,
            "total_cleaned_modules": total_cleaned,
            "site_rows": dgpr_rows,
        }

    has_any_data = bool(checklist_submissions) or bool(dgpr_section and dgpr_section["total_logged_site_days"] > 0)

    return {
        "start_date": start_date,
        "end_date": end_date,
        "sites": scoped_sites,
        "dgpr_sites": dgpr_sites,
        "include_checklist": include_checklist,
        "include_dgpr": include_dgpr,
        "has_any_data": has_any_data,
        "checklist": checklist_section,
        "dgpr": dgpr_section,
        "checklist_submissions": checklist_submissions,
    }


def build_monthly_digest(year, month, sites=None, *, include_checklist=True, include_dgpr=True):
    """Build a full calendar-month executive rollup for `(year, month)` scoped to `sites`."""
    days_in_month = calendar.monthrange(year, month)[1]
    start_date = date(year, month, 1)
    end_date = date(year, month, days_in_month)
    all_dates = [date(year, month, d) for d in range(1, days_in_month + 1)]

    if sites is None:
        scoped_sites = list(Site.objects.filter(active=True).order_by("name"))
    else:
        scoped_sites = list(sites)

    site_ids = [s.id for s in scoped_sites]

    checklist_section = None
    checklist_submissions = []
    if include_checklist:
        checklist_section, checklist_submissions = _build_period_checklist_section(
            scoped_sites, site_ids, all_dates
        )

    dgpr_section = None
    dgpr_sites = []
    if include_dgpr and site_ids:
        dgpr_site_ids = set(
            DgprInverter.objects.filter(site_id__in=site_ids, is_active=True)
            .values_list("site_id", flat=True)
            .distinct()
        )
        dgpr_sites = [s for s in scoped_sites if s.id in dgpr_site_ids]

        dgpr_rows = []
        total_plant_gen = 0.0
        total_net_billed = 0.0
        total_cleaned = 0
        total_logged_site_days = 0
        pr_samples = []

        for site in dgpr_sites:
            rep = compute_monthly_dgpr(site, year, month)
            days_logged = rep["logged_days_count"]
            plant_gen = rep["total_plant_gen"] or 0.0
            net_billed = rep["total_net_billed"] or 0.0
            net_pr_pct = (rep["total_net_pr"] * 100.0) if rep.get("total_net_pr") is not None else None
            cleaned = rep["total_cleaned_modules"] or 0
            gen_vs_target_pct = (
                rep["gen_vs_target_diff_pct"] * 100.0
                if rep.get("gen_vs_target_diff_pct") is not None
                else None
            )

            total_logged_site_days += days_logged
            total_plant_gen += float(plant_gen)
            total_net_billed += float(net_billed)
            total_cleaned += int(cleaned)
            if net_pr_pct is not None:
                pr_samples.append(net_pr_pct)

            dgpr_rows.append({
                "site": site,
                "days_logged": days_logged,
                "total_days": days_in_month,
                "month_plant_gen_kwh": float(plant_gen),
                "month_net_billed_kwh": float(net_billed),
                "month_net_pr_pct": net_pr_pct,
                "month_cleaned_total": int(cleaned),
                "month_revenue_inr": rep.get("actual_revenue_net_billed"),
                "projected_generation_kwh": rep.get("projected_generation_kwh"),
                "gen_vs_target_pct": gen_vs_target_pct,
            })

        fleet_avg_pr = round(sum(pr_samples) / len(pr_samples), 2) if pr_samples else None
        dgpr_section = {
            "sites_total": len(dgpr_sites),
            "total_logged_site_days": total_logged_site_days,
            "total_possible_site_days": len(dgpr_sites) * days_in_month,
            "total_plant_gen_kwh": total_plant_gen,
            "total_net_billed_kwh": total_net_billed,
            "avg_net_pr_pct": fleet_avg_pr,
            "total_cleaned_modules": total_cleaned,
            "site_rows": dgpr_rows,
        }

    has_any_data = bool(checklist_submissions) or bool(dgpr_section and dgpr_section["total_logged_site_days"] > 0)

    return {
        "year": year,
        "month": month,
        "month_name": start_date.strftime("%B %Y"),
        "start_date": start_date,
        "end_date": end_date,
        "sites": scoped_sites,
        "dgpr_sites": dgpr_sites,
        "include_checklist": include_checklist,
        "include_dgpr": include_dgpr,
        "has_any_data": has_any_data,
        "checklist": checklist_section,
        "dgpr": dgpr_section,
        "checklist_submissions": checklist_submissions,
    }


def digest_needs_attention(digest, *, kind="daily"):
    """Return True if the digest contains faults (Non-Op / Exceeded) or missing filings."""
    if digest.get("include_checklist") and digest.get("checklist"):
        cl = digest["checklist"]
        if cl.get("total_non_op", 0) > 0 or cl.get("total_exceeded", 0) > 0:
            return True
        if kind == "daily":
            if cl.get("sites_pending", 0) > 0:
                return True
        else:
            if cl.get("total_days_complete", 0) < cl.get("total_possible_site_days", 0):
                return True

    if digest.get("include_dgpr") and digest.get("dgpr") and digest["dgpr"].get("sites_total", 0) > 0:
        dg = digest["dgpr"]
        if kind == "daily":
            if dg.get("sites_pending", 0) > 0:
                return True
        else:
            if dg.get("total_logged_site_days", 0) < dg.get("total_possible_site_days", 0):
                return True

    return False
