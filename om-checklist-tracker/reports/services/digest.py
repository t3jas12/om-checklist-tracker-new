from checklist.models import Site, Submission
from checklist.services.summary import build_executive_summary
from dgpr.models import DgprInverter
from dgpr.services.calculations import compute_monthly_dgpr


def build_daily_digest(target_date, sites=None, *, include_checklist=True, include_dgpr=True):
    """
    Build a structured daily summary for `target_date` scoped to `sites`
    (or all active sites if `sites is None`).
    """
    if sites is None:
        scoped_sites = list(Site.objects.filter(active=True).order_by("name"))
    else:
        scoped_sites = list(sites)

    site_ids = [s.id for s in scoped_sites]

    checklist_section = None
    checklist_submissions = []
    if include_checklist:
        checklist_submissions = list(
            Submission.objects.filter(checklist_date=target_date, site_id__in=site_ids)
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
            report = compute_monthly_dgpr(site, target_date.year, target_date.month)
            day_entry = report["daily"].get(target_date, {})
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
        "sites": scoped_sites,
        "dgpr_sites": dgpr_sites,
        "include_checklist": include_checklist,
        "include_dgpr": include_dgpr,
        "has_any_data": has_any_data,
        "checklist": checklist_section,
        "dgpr": dgpr_section,
        "checklist_submissions": checklist_submissions,
    }
