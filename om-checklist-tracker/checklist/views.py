import calendar
import json
import re
from datetime import date, datetime, timedelta

from django.contrib import messages
from django.contrib.auth import get_user_model, update_session_auth_hash
from django.contrib.auth import views as auth_views
from django.contrib.auth.decorators import login_required, user_passes_test
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, models, transaction
from django.db.models import Count, Max, ProtectedError, Q, Sum
from django.http import HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone

from .forms import (
    AdminCredentialChangeForm,
    ChecklistItemCreateForm,
    ChecklistTemplateEditForm,
    ChecklistUploadForm,
    DeadlineForm,
    EquipmentForm,
    InverterMatrixUploadForm,
    MapSiteForm,
    MissedDatePermissionForm,
    RewardSettingsForm,
    SiteChecklistAssignForm,
    SiteForm,
    SiteInchargeForm,
    StakeholderAccountForm,
    UserEditForm,
    UserProvisionForm,
    _detect_image_mime,
)
from .models import (
    CATEGORY_CHOICES,
    CATEGORY_ORDER,
    Answer,
    ChecklistDatePermission,
    ChecklistItem,
    ChecklistTemplate,
    GlobalSettings,
    MapSite,
    MonthlyRewardRecord,
    Site,
    SiteChecklist,
    SiteEquipment,
    SiteGalleryPhoto,
    SiteIncharge,
    StakeholderAccount,
    Submission,
    UserSite,
    active_checklist_permissions_for_site,
    can_user_edit_checklist_date,
    compute_permission_active_until_date,
    has_active_checklist_permission_for_date,
    resolve_equipment_label,
)
from .services.exports import (
    build_monthly_workbook_preview,
    excel_response,
    pdf_response,
    range_excel_response,
    range_pdf_response,
)
from .services.portfolio import (
    CEA_COAL_KG_PER_KWH,
    CEA_CO2_KG_PER_KWH,
    EPA_CO2_KG_PER_TREE,
    build_portfolio_overview_payload,
    compute_cea_environmental_impact,
    get_stakeholder_account,
    is_stakeholder,
    stakeholder_sites_qs,
)
from .services.rewards import (
    build_incharge_lookup,
    evaluate_fleet_user_rankings,
    evaluate_site_monthly_rewards,
    evaluate_user_reward_history,
    resolve_incharge_avatar,
)
from .services.summary import build_executive_summary, inspect_submission_issues, summarize_submission_choices
from .services.inverter_matrix import (
    build_matrix_pages,
    collect_inverter_matrix_post,
    create_inverter_matrix_templates,
    parse_inverter_matrix_workbook,
    replace_previous_checklists,
    sync_inverter_matrix_template,
)
from .services.workbook_import import import_uploaded_csv, import_uploaded_excel, import_uploaded_pdf

from dgpr.models import (
    DgprDailyRecord,
    DgprDatePermission,
    DgprInverter,
    DgprInverterGeneration,
    active_dgpr_permissions_for_site,
    can_access_dgpr,
)

User = get_user_model()


def is_admin(user):
    return user.is_authenticated and user.is_staff


def can_view_analytics(user):
    return is_admin(user) or is_stakeholder(user)


def _require_operator_role(user):
    if is_stakeholder(user):
        raise PermissionDenied


class CustomLoginView(auth_views.LoginView):
    """Redirect already-authenticated users to dashboard, drop ?next= deep links, and always land on /."""

    template_name = "registration/login.html"
    redirect_authenticated_user = True

    def get(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            return redirect(self.get_success_url())
        if "next" in request.GET:
            return redirect("login")
        return super().get(request, *args, **kwargs)

    def get_success_url(self):
        return reverse("dashboard")


def assigned_site(user):
    try:
        return user.site_assignment.site
    except (AttributeError, User.site_assignment.RelatedObjectDoesNotExist):
        return None


def _draft_session_key(user, site, checklist_date, template):
    return f"checklist_draft_{user.pk}_{site.pk}_{checklist_date.isoformat()}_{template.pk}"


def _collect_checklist_values(request, items):
    errors = []
    values = {}
    for item in items:
        value = request.POST.get(f"item_{item.id}", "").strip()
        comment = request.POST.get(f"comment_{item.id}", "").strip()
        if item.required and not value:
            errors.append(item.checkpoint_no)
        if len(value) > 300:
            errors.append(item.checkpoint_no)
        if item.answer_type == "number" and value:
            try:
                float(value)
            except ValueError:
                errors.append(item.checkpoint_no)
        if item.answer_type == "boolean" and value and value not in {"YES", "NO"}:
            errors.append(item.checkpoint_no)
        if item.answer_type == "choices" and value:
            allowed = {c.strip() for c in item.choices.split(",") if c.strip()}
            if allowed and value not in allowed:
                errors.append(item.checkpoint_no)
        values[str(item.id)] = {"value": value, "comment": comment}
    remarks = request.POST.get("remarks", "").strip()
    return values, remarks, sorted(set(errors))


def _preview_rows(items, values):
    return [{"item": item, **values.get(str(item.id), {"value": "", "comment": ""})} for item in items]


def _group_checklist_items(checklist_status_list):
    """Group site checklist options into ordered category sections."""
    groups = {}
    for item in checklist_status_list:
        cat = item.get("category") or item["template"].resolved_category()
        groups.setdefault(cat, []).append(item)

    ordered = []
    for cat in sorted(groups.keys(), key=lambda c: (CATEGORY_ORDER.get(c, 99), c.lower())):
        items = groups[cat]
        submitted_count = sum(1 for it in items if it.get("submission") is not None)
        available_count = sum(1 for it in items if it.get("available"))
        non_op_count = sum(
            it["choice_summary"]["non_operational_count"]
            for it in items
            if it.get("choice_summary")
        )
        ordered.append({
            "category": cat,
            "items": items,
            "total": len(items),
            "submitted_count": submitted_count,
            "available_count": available_count,
            "all_done": bool(items) and submitted_count == len(items),
            "non_op_count": non_op_count,
        })
    return ordered


def _site_category_map(site=None):
    qs = SiteChecklist.objects.select_related("template")
    if site is not None:
        qs = qs.filter(site=site)
    return {(sc.site_id, sc.template_id): sc.resolved_category() for sc in qs}


def _filter_submissions_by_category(submissions, category, site_cat_map):
    if not category:
        return submissions
    return [
        sub for sub in submissions
        if site_cat_map.get((sub.site_id, sub.template_id), sub.template.resolved_category()) == category
    ]


def _parse_filter_dates(request, default_start, default_end):
    month_start = default_end.replace(day=1)
    month_end = default_end.replace(day=calendar.monthrange(default_end.year, default_end.month)[1])
    if request.GET.get("all_days") == "1":
        earliest = Submission.objects.order_by("checklist_date").values_list("checklist_date", flat=True).first()
        start_date = earliest or month_start
        end_date = default_end
    elif request.GET.get("month", "").strip():
        try:
            m_dt = datetime.strptime(request.GET.get("month", "").strip(), "%Y-%m").date()
            start_date = m_dt.replace(day=1)
            end_date = m_dt.replace(day=calendar.monthrange(m_dt.year, m_dt.month)[1])
        except ValueError:
            start_date, end_date = month_start, month_end
    else:
        start_str = request.GET.get("start_date", "").strip()
        end_str = request.GET.get("end_date", "").strip()
        try:
            start_date = datetime.strptime(start_str, "%Y-%m-%d").date() if start_str else default_start
        except ValueError:
            start_date = default_start
        try:
            end_date = datetime.strptime(end_str, "%Y-%m-%d").date() if end_str else default_end
        except ValueError:
            end_date = default_end
    if start_date > end_date:
        start_date, end_date = end_date, start_date
    return start_date, end_date


@login_required
@user_passes_test(is_admin)
def executive_summary(request):
    today = timezone.localdate()
    month_start = today.replace(day=1)
    month_end = today.replace(day=calendar.monthrange(today.year, today.month)[1])
    active_tab = request.GET.get("tab", "review").strip()
    if active_tab not in {"review", "preview"}:
        active_tab = "review"

    all_sites = list(Site.objects.filter(active=True).order_by("name"))
    site_id = request.GET.get("site", "").strip()
    default_start, default_end = (month_start, month_end) if active_tab == "preview" else (today, today)
    start_date, end_date = _parse_filter_dates(request, default_start, default_end)

    if request.GET.get("all_days") == "1":
        active_preset = "all"
    elif request.GET.get("month", "").strip() or (start_date == month_start and end_date in (month_end, today) and start_date != today):
        active_preset = "month"
    elif start_date == today and end_date == today:
        active_preset = "today"
    else:
        active_preset = ""

    qs = (
        Submission.objects.filter(checklist_date__range=[start_date, end_date])
        .select_related("site", "template", "submitted_by")
        .prefetch_related("answers__item")
        .order_by("-checklist_date", "site__name", "-submitted_at")
    )
    if site_id:
        qs = qs.filter(site_id=site_id)

    submissions = list(qs)
    target_sites = [s for s in all_sites if str(s.pk) == site_id] if site_id else all_sites
    selected_site_obj = target_sites[0] if (site_id and target_sites) else None
    executive_summaries = build_executive_summary(submissions, sites=target_sites)
    total_non_op = sum(item["total_non_operational"] for item in executive_summaries)
    sites_with_issues = sum(1 for item in executive_summaries if item["total_non_operational"] > 0)
    total_alerts = sum(
        item["total_non_operational"] + item["total_exceeded"] + item["total_comments"]
        for item in executive_summaries
    )
    sites_with_alerts = sum(1 for item in executive_summaries if item["has_yellow_alert"])
    workbook_preview = (
        build_monthly_workbook_preview(submissions, selected_site_obj, start_date, end_date)
        if active_tab == "preview"
        else None
    )

    return render(request, "checklist/executive_summary.html", {
        "today": today,
        "active_tab": active_tab,
        "active_preset": active_preset,
        "all_sites": all_sites,
        "selected_site": site_id,
        "selected_site_obj": selected_site_obj,
        "start_date": start_date,
        "end_date": end_date,
        "current_month_str": today.strftime("%Y-%m"),
        "selected_month_str": start_date.strftime("%Y-%m"),
        "executive_summaries": executive_summaries,
        "total_non_op": total_non_op,
        "sites_with_issues": sites_with_issues,
        "total_alerts": total_alerts,
        "sites_with_alerts": sites_with_alerts,
        "workbook_preview": workbook_preview,
    })


def _build_operator_shift_calendar(
    request,
    site,
    *,
    today,
    selected_date,
    now_open,
    active_checklist_grants,
    active_dgpr_grants,
    has_dgpr_access,
    site_dc_kwp,
    assigned_pairs=None,
):
    """Build month calendar grid, compliance streak, and per-day quick links for the Operator Dashboard."""
    raw_cal_month = (request.GET.get("cal_month") or "").strip()
    if raw_cal_month:
        try:
            cal_anchor = datetime.strptime(raw_cal_month, "%Y-%m").date().replace(day=1)
        except ValueError:
            cal_anchor = selected_date.replace(day=1)
    else:
        cal_anchor = selected_date.replace(day=1)

    current_month_first = today.replace(day=1)
    if cal_anchor > current_month_first:
        cal_anchor = current_month_first

    days_in_month = calendar.monthrange(cal_anchor.year, cal_anchor.month)[1]
    cal_start = cal_anchor
    cal_end = cal_anchor.replace(day=days_in_month)

    prev_first = (cal_start - timedelta(days=1)).replace(day=1)
    next_first = (cal_end + timedelta(days=1)).replace(day=1)
    prev_cal_month = prev_first.strftime("%Y-%m")
    next_cal_month = next_first.strftime("%Y-%m") if next_first <= current_month_first else None

    if assigned_pairs is None:
        assigned = list(
            site.checklists.filter(active=True, template__active=True)
            .select_related("template")
            .order_by("position", "template__name", "template_id")
        )
        assigned_pairs = [(sc.template, sc.position) for sc in assigned]
        if not assigned_pairs:
            fallback = ChecklistTemplate.objects.filter(active=True).order_by("-version").first()
            if fallback:
                assigned_pairs = [(fallback, None)]
    assigned_templates = [t for t, _ in assigned_pairs]
    checklist_total = len(assigned_templates)

    # Fetch submissions for calendar month + trailing 60 days for streak computation
    streak_lookback = min(cal_start, today - timedelta(days=60))
    all_subs = (
        Submission.objects.filter(site=site, checklist_date__range=[streak_lookback, max(cal_end, today)])
        .select_related("template")
        .order_by("checklist_date", "submitted_at")
    )
    subs_by_day = {}
    for sub in all_subs:
        subs_by_day.setdefault(sub.checklist_date, []).append(sub)

    dgpr_by_day = {}
    if has_dgpr_access:
        dgpr_qs = (
            DgprDailyRecord.objects.filter(site=site, date__range=[streak_lookback, max(cal_end, today)])
            .prefetch_related("inverter_generations")
        )
        for rec in dgpr_qs:
            dgpr_by_day[rec.date] = rec

    def _day_is_complete(d):
        d_subs = subs_by_day.get(d, [])
        done_ids = {s.template_id for s in d_subs}
        cl_ok = checklist_total == 0 or all(t.id in done_ids for t in assigned_templates)
        dgpr_ok = (not has_dgpr_access) or (d in dgpr_by_day)
        return cl_ok and dgpr_ok

    # Streak ending today (or yesterday if today isn't completed yet)
    streak_days = 0
    cursor = today if _day_is_complete(today) else (today - timedelta(days=1))
    while cursor >= streak_lookback and _day_is_complete(cursor):
        streak_days += 1
        cursor -= timedelta(days=1)

    dgpr_dash_url = reverse("dgpr:dashboard")
    history_url = reverse("history")
    dashboard_url = reverse("dashboard")
    checklist_form_url = reverse("checklist-form")

    leading_blanks = list(range(cal_start.weekday()))  # Monday = 0
    days_payload = []
    completed_days_count = 0
    partial_days_count = 0
    elapsed_days = 0
    unlocked_days_count = 0

    for day_num in range(1, days_in_month + 1):
        d = cal_anchor.replace(day=day_num)
        d_str = d.strftime("%Y-%m-%d")
        is_today = d == today
        is_future = d > today
        if not is_future:
            elapsed_days += 1

        day_subs = subs_by_day.get(d, [])
        done_map = {s.template_id: s for s in day_subs}
        done_names = [t.name for t in assigned_templates if t.id in done_map]
        pending_names = [t.name for t in assigned_templates if t.id not in done_map]
        cl_done = len(done_names)
        cl_all_done = checklist_total > 0 and cl_done >= checklist_total

        dgpr_rec = dgpr_by_day.get(d)
        dgpr_done = dgpr_rec is not None
        dgpr_summary = None
        if dgpr_rec:
            ig_list = list(dgpr_rec.inverter_generations.all())
            tot_gen = round(sum(ig.generation_kwh or 0.0 for ig in ig_list), 1)
            tot_clean = sum(ig.modules_cleaned or 0 for ig in ig_list)
            net_pr_pct = (
                round((float(dgpr_rec.net_billed or 0.0) / (site_dc_kwp * dgpr_rec.irradiation)) * 100, 1)
                if (site_dc_kwp > 0 and dgpr_rec.irradiation and dgpr_rec.irradiation > 0)
                else None
            )
            dgpr_summary = {
                "gen_kwh": tot_gen,
                "cleaned_modules": tot_clean,
                "pr_pct": net_pr_pct,
            }

        cl_perm = d < today and any(p.covers_date(d, today=today) for p in active_checklist_grants)
        dgpr_perm = has_dgpr_access and d < today and any(p.covers_date(d, today=today) for p in active_dgpr_grants)
        admin_unlocked = cl_perm or dgpr_perm
        if admin_unlocked and not is_future:
            unlocked_days_count += 1

        checklist_editable = (is_today and now_open) or cl_perm
        dgpr_editable = has_dgpr_access and ((is_today and now_open) or dgpr_perm)

        if is_future:
            status = "future"
        elif (checklist_total == 0 or cl_all_done) and (not has_dgpr_access or dgpr_done):
            status = "complete"
            completed_days_count += 1
        elif cl_done > 0 or dgpr_done:
            status = "partial"
            partial_days_count += 1
        elif admin_unlocked:
            status = "unlocked"
        elif is_today:
            status = "open"
        else:
            status = "missed"

        first_sub = day_subs[0] if day_subs else None
        review_url = (
            reverse("submission-review", args=[first_sub.id])
            if first_sub
            else (f"{history_url}?month={d:%Y-%m}" if (cl_done > 0) else "")
        )
        checklist_url = (
            f"{dashboard_url}?date={d_str}&cal_month={cal_anchor:%Y-%m}"
            if checklist_editable
            else ""
        )
        click_url = ""
        if checklist_editable:
            if cl_perm:
                avail_templates = [t for t, _ in assigned_pairs]
            else:
                first_seq_id = next(
                    (t.pk for t, pos in assigned_pairs if pos and t.pk not in done_map),
                    None,
                )
                avail_templates = [
                    t
                    for t, pos in assigned_pairs
                    if (pos in (0, None) and t.pk not in done_map) or (first_seq_id is not None and t.pk == first_seq_id)
                ]
            if len(avail_templates) == 1:
                click_url = f"{checklist_form_url}?template_id={avail_templates[0].id}&date={d_str}"
            else:
                click_url = checklist_url
        elif dgpr_editable:
            click_url = f"{dgpr_dash_url}?date={d_str}&month={d:%Y-%m}&tab=filing"
        elif review_url:
            click_url = review_url

        dgpr_url = (
            f"{dgpr_dash_url}?date={d_str}&month={d:%Y-%m}&tab=filing"
            if (has_dgpr_access and (dgpr_editable or dgpr_done))
            else ""
        )

        days_payload.append({
            "day": day_num,
            "date": d_str,
            "label": d.strftime("%a, %d %b %Y"),
            "is_today": is_today,
            "is_selected": d == selected_date,
            "is_future": is_future,
            "status": status,
            "checklist_done": cl_done,
            "checklist_total": checklist_total,
            "checklist_state": "done" if cl_all_done else ("partial" if cl_done > 0 else "none"),
            "done_names": done_names,
            "pending_names": pending_names,
            "has_dgpr_access": has_dgpr_access,
            "dgpr_done": dgpr_done,
            "dgpr_summary": dgpr_summary,
            "admin_unlocked": admin_unlocked,
            "cl_perm": cl_perm,
            "dgpr_perm": dgpr_perm,
            "checklist_editable": checklist_editable,
            "dgpr_editable": dgpr_editable,
            "checklist_url": checklist_url,
            "click_url": click_url,
            "dgpr_url": dgpr_url,
            "review_url": review_url,
        })

    compliance_pct = int(round((completed_days_count / elapsed_days) * 100)) if elapsed_days else 0
    default_focus_date = (
        selected_date.strftime("%Y-%m-%d")
        if cal_start <= selected_date <= cal_end
        else (today.strftime("%Y-%m-%d") if cal_start <= today <= cal_end else cal_end.strftime("%Y-%m-%d"))
    )

    return {
        "year": cal_anchor.year,
        "month": cal_anchor.month,
        "month_label": cal_anchor.strftime("%B %Y"),
        "month_str": cal_anchor.strftime("%Y-%m"),
        "prev_month": prev_cal_month,
        "next_month": next_cal_month,
        "is_current_month": cal_anchor == current_month_first,
        "leading_blanks": leading_blanks,
        "days": days_payload,
        "completed_days": completed_days_count,
        "partial_days": partial_days_count,
        "elapsed_days": elapsed_days,
        "days_in_month": days_in_month,
        "compliance_pct": compliance_pct,
        "streak_days": streak_days,
        "unlocked_days_count": unlocked_days_count,
        "default_focus_date": default_focus_date,
    }


def _resolve_site_dc_totals(site, active_invs=None, templates=None):
    """Return (dc_kwp, inverter_count, total_modules) preferring assigned Inverter Matrix / Healthiness checklists."""
    if active_invs is None:
        active_invs = list(DgprInverter.objects.filter(site=site, is_active=True))
    dc_kwp = round(sum(inv.dc_capacity for inv in active_invs), 2)
    inv_count = len(active_invs)
    mod_total = sum(inv.total_modules for inv in active_invs)

    if templates is None:
        templates = [
            sc.template
            for sc in site.checklists.filter(active=True, template__active=True).select_related("template")
        ]
    matrix_templates = [
        t
        for t in templates
        if t and t.template_kind in (
            ChecklistTemplate.TemplateKind.INVERTER_MATRIX,
            ChecklistTemplate.TemplateKind.HEALTHINESS,
        )
    ]
    matrix_templates.sort(
        key=lambda t: (
            0 if t.template_kind == ChecklistTemplate.TemplateKind.INVERTER_MATRIX else 1,
            -(t.id or 0),
        )
    )
    for tpl in matrix_templates:
        spec = tpl.matrix_spec or {}
        if tpl.template_kind == ChecklistTemplate.TemplateKind.INVERTER_MATRIX:
            inverters = spec.get("inverters") or []
            tpl_inv_count = len(inverters)
            rows = [r for inv in inverters for r in (inv.get("rows") or [])]
        else:
            rows = spec.get("rows") or []
            tpl_inv_count = len(rows)
        tpl_mod_total = sum(int(float(r.get("modules") or 0)) for r in rows)
        tpl_kw_total = round(sum(float(r.get("connected_kw") or 0) for r in rows), 2)
        if tpl_inv_count > 0 and tpl_kw_total > 0:
            dc_kwp = tpl_kw_total
            inv_count = tpl_inv_count
            if tpl_mod_total > 0:
                mod_total = tpl_mod_total
            break
    return dc_kwp, inv_count, mod_total


def _build_admin_shift_calendar(
    request,
    all_sites,
    *,
    today,
    now_local,
    now_open,
    active_tab,
    by_site_incharges,
    by_key_incharges,
    reward_settings=None,
):
    """Build interactive Admin Shift Calendar (All-Sites Combined heatmap OR Site-filtered drill-down)."""
    raw_site = (request.GET.get("cal_site") or "").strip()
    selected_site = next((s for s in all_sites if str(s.id) == raw_site), None)

    raw_cal_month = (request.GET.get("cal_month") or "").strip()
    current_month_first = today.replace(day=1)
    cal_anchor = current_month_first
    if raw_cal_month:
        try:
            cal_anchor = datetime.strptime(raw_cal_month, "%Y-%m").date().replace(day=1)
        except ValueError:
            cal_anchor = current_month_first
    if cal_anchor > current_month_first:
        cal_anchor = current_month_first

    days_in_month = calendar.monthrange(cal_anchor.year, cal_anchor.month)[1]
    cal_start = cal_anchor
    cal_end = cal_anchor.replace(day=days_in_month)
    prev_cal_month = (cal_start - timedelta(days=1)).replace(day=1).strftime("%Y-%m")
    next_first = (cal_end + timedelta(days=1)).replace(day=1)
    next_cal_month = next_first.strftime("%Y-%m") if next_first <= current_month_first else None

    raw_cal_date = (request.GET.get("cal_date") or "").strip()
    cal_selected_date = today if cal_anchor == current_month_first else cal_end
    if raw_cal_date:
        try:
            parsed_d = datetime.strptime(raw_cal_date, "%Y-%m-%d").date()
            if cal_start <= parsed_d <= cal_end:
                cal_selected_date = parsed_d
        except ValueError:
            pass

    if reward_settings is None:
        reward_settings = GlobalSettings.get_solo()
    month_str = cal_anchor.strftime("%Y-%m")
    site_name_by_id = {s.id: s.name for s in all_sites}
    inactive_incharge_keys = {
        (row["site_id"], (row["name"] or "").strip().lower())
        for row in SiteIncharge.objects.filter(site__in=all_sites, active=False).values("site_id", "name")
        if (row["site_id"], (row["name"] or "").strip().lower()) not in by_key_incharges
    }

    def _collect_checklist_fillers(subs_iter):
        by_person = {}
        for sub in subs_iter:
            f_name = (sub.signer_name or "").strip()
            if not f_name:
                continue
            if sub.submitted_by_id and not sub.submitted_by.is_active:
                continue
            key = f_name.lower()
            if (sub.site_id, key) in inactive_incharge_keys:
                continue
            entry = by_person.get(key)
            s_name = site_name_by_id.get(sub.site_id, "")
            if entry is None:
                f_av, f_desc, f_init = resolve_incharge_avatar(
                    sub.site_id, f_name, by_site_incharges, by_key_incharges
                )
                entry = {
                    "name": f_name,
                    "photo_data_uri": f_av,
                    "initials": f_init,
                    "site_description": f_desc or s_name,
                    "sites": set([s_name]) if s_name else set(),
                    "count": 0,
                }
                by_person[key] = entry
            elif s_name:
                entry["sites"].add(s_name)
            entry["count"] += 1

        results = sorted(by_person.values(), key=lambda x: (-x["count"], x["name"].lower()))
        for item in results:
            sites_sorted = sorted(item.pop("sites"))
            item["sites_label"] = ", ".join(sites_sorted) if sites_sorted else item["site_description"]
        return results

    if selected_site is not None:
        active_invs = [inv for inv in selected_site.dgpr_inverters.all() if inv.is_active]
        site_dc_kwp, _, _ = _resolve_site_dc_totals(selected_site, active_invs=active_invs)
        has_dgpr_access = len(active_invs) > 0
        active_cl_grants = active_checklist_permissions_for_site(selected_site, now=now_local)
        active_dg_grants = active_dgpr_permissions_for_site(selected_site, now=now_local) if active_invs else []

        shift_cal = _build_operator_shift_calendar(
            request,
            selected_site,
            today=today,
            selected_date=cal_selected_date,
            now_open=now_open,
            active_checklist_grants=active_cl_grants,
            active_dgpr_grants=active_dg_grants,
            has_dgpr_access=has_dgpr_access,
            site_dc_kwp=site_dc_kwp,
        )
        cal_reward = evaluate_site_monthly_rewards(
            selected_site,
            cal_anchor.year,
            cal_anchor.month,
            settings_obj=reward_settings,
            today=today,
        )
        selected_tile = None
        for tile in shift_cal["days"]:
            pts_info = cal_reward["daily_points_by_date"].get(tile["date"], {})
            tile["points"] = pts_info.get("points", 0)
            tile["possible"] = pts_info.get("possible", cal_reward["max_daily_points"])
            tile["has_late"] = pts_info.get("has_late", False)
            tile["dgpr_state"] = "done" if tile["dgpr_done"] else "none"
            tile["click_url"] = (
                f"?tab={active_tab}&cal_site={selected_site.id}&cal_month={month_str}&cal_date={tile['date']}"
                if not tile["is_future"]
                else ""
            )
            if tile["date"] == cal_selected_date.strftime("%Y-%m-%d"):
                selected_tile = tile

        day_subs = list(
            Submission.objects.filter(site=selected_site, checklist_date=cal_selected_date)
            .select_related("template", "submitted_by")
            .order_by("submitted_at")
        )
        d_iso = cal_selected_date.strftime("%Y-%m-%d")
        sub_rows = []
        for sub in day_subs:
            f_name = (
                sub.signer_name
                or sub.submitted_by.get_full_name()
                or sub.submitted_by.username
            ).strip()
            f_avatar, f_desc, f_init = resolve_incharge_avatar(
                selected_site.id, f_name, by_site_incharges, by_key_incharges
            )
            sub_rows.append({
                "template_name": sub.template.name,
                "filler_name": f_name,
                "filler_avatar": f_avatar,
                "filler_initials": f_init,
                "filler_desc": f_desc,
                "submitted_at": sub.submitted_at,
                "is_on_time": sub.is_on_time,
                "review_url": f"?tab=review&site={selected_site.id}&template={sub.template_id}&start_date={d_iso}&end_date={d_iso}",
                "excel_url": reverse("export-submission", args=[sub.id, "xlsx"]),
                "pdf_url": reverse("export-submission", args=[sub.id, "pdf"]),
            })

        day_dgpr_info = None
        if has_dgpr_access:
            rec = (
                DgprDailyRecord.objects.filter(site=selected_site, date=cal_selected_date)
                .prefetch_related("inverter_generations")
                .select_related("updated_by")
                .first()
            )
            if rec:
                ig_list = list(rec.inverter_generations.all())
                gen_kwh = round(sum(ig.generation_kwh or 0.0 for ig in ig_list), 1)
                pr_pct = (
                    round((float(rec.net_billed or 0.0) / (site_dc_kwp * rec.irradiation)) * 100, 1)
                    if (site_dc_kwp > 0 and rec.irradiation and rec.irradiation > 0)
                    else None
                )
                d_filler = (
                    rec.filled_by
                    or (rec.updated_by.get_full_name() if rec.updated_by else "")
                    or (rec.updated_by.username if rec.updated_by else "")
                ).strip()
                d_av, _, d_init = resolve_incharge_avatar(
                    selected_site.id, d_filler, by_site_incharges, by_key_incharges
                )
                day_dgpr_info = {
                    "filed": True,
                    "gen_kwh": gen_kwh,
                    "net_billed": rec.net_billed,
                    "pr_pct": pr_pct,
                    "filler_name": d_filler,
                    "filler_avatar": d_av,
                    "filler_initials": d_init,
                    "dgpr_url": f"{reverse('dgpr:dashboard')}?site={selected_site.id}&month={month_str}&tab=filing&date={d_iso}",
                }
            else:
                day_dgpr_info = {"filed": False}

        month_site_subs = (
            Submission.objects.filter(site=selected_site, checklist_date__range=[cal_start, cal_end])
            .select_related("submitted_by")
            .order_by("submitted_at")
        )
        incharges = _collect_checklist_fillers(month_site_subs)
        account_fallback = None

        return {
            "mode": "site",
            "selected_site": selected_site,
            "selected_site_id": str(selected_site.id),
            "incharges": incharges,
            "account_fallback": account_fallback,
            "shift_calendar": shift_cal,
            "cal_reward": cal_reward,
            "selected_date": cal_selected_date,
            "selected_tile": selected_tile,
            "day_detail": {
                "mode": "site",
                "date": cal_selected_date,
                "status": selected_tile["status"] if selected_tile else "open",
                "submissions": sub_rows,
                "pending_names": selected_tile["pending_names"] if selected_tile else [],
                "dgpr": day_dgpr_info,
                "points": selected_tile.get("points", 0) if selected_tile else 0,
                "possible": selected_tile.get("possible", cal_reward["max_daily_points"]) if selected_tile else 0,
                "review_day_url": f"?tab=review&site={selected_site.id}&start_date={d_iso}&end_date={d_iso}",
            },
        }

    # Mode 2: All Sites Combined Fleet Heatmap
    subs_list = list(
        Submission.objects.filter(site__in=all_sites, checklist_date__range=[cal_start, cal_end])
        .select_related("template", "submitted_by")
        .order_by("submitted_at")
    )
    subs_by_site_day = {}
    for s in subs_list:
        subs_by_site_day.setdefault((s.site_id, s.checklist_date), []).append(s)

    dgpr_qs = (
        DgprDailyRecord.objects.filter(site__in=all_sites, date__range=[cal_start, cal_end])
        .prefetch_related("inverter_generations")
        .select_related("updated_by")
    )
    dgpr_by_site_day = {(r.site_id, r.date): r for r in dgpr_qs}

    site_meta = []
    for s in all_sites:
        req_ids = {
            sc.template_id
            for sc in s.checklists.all()
            if sc.active and sc.template.active
        }
        active_invs = [inv for inv in s.dgpr_inverters.all() if inv.is_active]
        site_meta.append({
            "site": s,
            "req_ids": req_ids,
            "cl_total": len(req_ids),
            "has_dgpr": len(active_invs) > 0,
        })

    total_sites = len(site_meta)
    dgpr_sites_total = sum(1 for m in site_meta if m["has_dgpr"])
    leading_blanks = list(range(cal_start.weekday()))
    days_payload = []
    completed_days_count = 0
    partial_days_count = 0
    elapsed_days = 0
    selected_day_sites = []

    for day_num in range(1, days_in_month + 1):
        d = cal_anchor.replace(day=day_num)
        d_str = d.strftime("%Y-%m-%d")
        is_today = d == today
        is_future = d > today
        if not is_future:
            elapsed_days += 1

        full_sites = 0
        partial_sites = 0
        cl_full_sites = 0
        cl_any_sites = 0
        dgpr_done_sites = 0

        for m in site_meta:
            s = m["site"]
            d_subs = subs_by_site_day.get((s.id, d), [])
            done_ids = {sub.template_id for sub in d_subs}
            cl_done = len(done_ids & m["req_ids"]) if m["req_ids"] else len(d_subs)
            cl_total = m["cl_total"]
            cl_all = (cl_total == 0 and len(d_subs) > 0) or (cl_total > 0 and cl_done >= cl_total)
            if cl_all:
                cl_full_sites += 1
            if cl_done > 0 or len(d_subs) > 0:
                cl_any_sites += 1

            dg_rec = dgpr_by_site_day.get((s.id, d)) if m["has_dgpr"] else None
            dg_done = dg_rec is not None
            if dg_done:
                dgpr_done_sites += 1

            site_done = cl_all and (not m["has_dgpr"] or dg_done)
            site_part = (not site_done) and (cl_done > 0 or len(d_subs) > 0 or dg_done)
            if site_done:
                full_sites += 1
            elif site_part:
                partial_sites += 1

            if d == cal_selected_date:
                first_sub = d_subs[0] if d_subs else None
                if first_sub:
                    f_name = (
                        first_sub.signer_name
                        or first_sub.submitted_by.get_full_name()
                        or first_sub.submitted_by.username
                    ).strip()
                    f_av, _, f_init = resolve_incharge_avatar(s.id, f_name, by_site_incharges, by_key_incharges)
                else:
                    s_incs = by_site_incharges.get(s.id, [])
                    f_name = s_incs[0].name if len(s_incs) == 1 else ""
                    f_av = s_incs[0].photo_data_uri if len(s_incs) == 1 else ""
                    f_init = s_incs[0].initials if len(s_incs) == 1 else "?"
                dg_gen = None
                if dg_rec:
                    dg_gen = round(sum(ig.generation_kwh or 0.0 for ig in dg_rec.inverter_generations.all()), 1)
                selected_day_sites.append({
                    "site": s,
                    "status": "complete" if site_done else ("partial" if site_part else ("open" if is_today else "missed")),
                    "cl_done": cl_done,
                    "cl_total": cl_total,
                    "has_dgpr": m["has_dgpr"],
                    "dgpr_done": dg_done,
                    "dgpr_gen_kwh": dg_gen,
                    "filler_name": f_name,
                    "filler_avatar": f_av,
                    "filler_initials": f_init,
                    "filter_url": f"?tab={active_tab}&cal_site={s.id}&cal_month={month_str}&cal_date={d_str}",
                    "review_url": f"?tab=review&site={s.id}&start_date={d_str}&end_date={d_str}" if first_sub else "",
                })

        if is_future:
            status = "future"
        elif total_sites > 0 and full_sites == total_sites:
            status = "complete"
            completed_days_count += 1
        elif full_sites > 0 or partial_sites > 0:
            status = "partial"
            partial_days_count += 1
        elif is_today:
            status = "open"
        else:
            status = "missed"

        cl_state = "done" if (total_sites > 0 and cl_full_sites == total_sites) else ("partial" if cl_any_sites > 0 else "none")
        dg_state = "done" if (dgpr_sites_total > 0 and dgpr_done_sites == dgpr_sites_total) else ("partial" if dgpr_done_sites > 0 else "none")

        days_payload.append({
            "day": day_num,
            "date": d_str,
            "label": d.strftime("%a, %d %b %Y"),
            "is_today": is_today,
            "is_selected": d == cal_selected_date,
            "is_future": is_future,
            "status": status,
            "full_sites": full_sites,
            "total_sites": total_sites,
            "dgpr_done_sites": dgpr_done_sites,
            "dgpr_sites_total": dgpr_sites_total,
            "checklist_state": cl_state,
            "dgpr_state": dg_state,
            "has_dgpr_access": dgpr_sites_total > 0,
            "click_url": f"?tab={active_tab}&cal_month={month_str}&cal_date={d_str}" if not is_future else "",
        })

    compliance_pct = int(round((completed_days_count / elapsed_days) * 100)) if elapsed_days else 0
    selected_tile = next((t for t in days_payload if t["date"] == cal_selected_date.strftime("%Y-%m-%d")), None)

    fleet_incharges = _collect_checklist_fillers(subs_list)

    return {
        "mode": "fleet",
        "selected_site": None,
        "selected_site_id": "",
        "incharges": fleet_incharges,
        "account_fallback": None,
        "shift_calendar": {
            "year": cal_anchor.year,
            "month": cal_anchor.month,
            "month_label": cal_anchor.strftime("%B %Y"),
            "month_str": month_str,
            "prev_month": prev_cal_month,
            "next_month": next_cal_month,
            "is_current_month": cal_anchor == current_month_first,
            "leading_blanks": leading_blanks,
            "days": days_payload,
            "completed_days": completed_days_count,
            "partial_days": partial_days_count,
            "elapsed_days": elapsed_days,
            "days_in_month": days_in_month,
            "compliance_pct": compliance_pct,
        },
        "cal_reward": None,
        "selected_date": cal_selected_date,
        "selected_tile": selected_tile,
        "day_detail": {
            "mode": "fleet",
            "date": cal_selected_date,
            "status": selected_tile["status"] if selected_tile else "open",
            "sites": selected_day_sites,
            "full_sites": selected_tile["full_sites"] if selected_tile else 0,
            "total_sites": total_sites,
        },
    }


@login_required
def dashboard(request):
    now_local = timezone.localtime()
    today = timezone.localdate()
    cutoff_info = GlobalSettings.cutoff_summary(now=now_local)
    if is_admin(request.user):
        active_tab = request.GET.get("tab", "status")
        all_sites = list(
            Site.objects.filter(active=True)
            .prefetch_related("checklists__template", "equipment", "user_assignment__user", "dgpr_inverters")
            .order_by("name")
        )

        # Today's status tab data
        today_submissions = list(
            Submission.objects.filter(checklist_date=today)
            .select_related("site", "template", "submitted_by")
            .prefetch_related("answers__item")
        )
        site_submissions = {}
        for s in today_submissions:
            s.choice_summary = summarize_submission_choices(s, list(s.answers.all()))
            site_submissions.setdefault(s.site_id, []).append(s)

        today_dgpr_records = {
            rec.site_id: rec
            for rec in DgprDailyRecord.objects.filter(date=today).prefetch_related("inverter_generations")
        }

        site_cat_map = _site_category_map() if active_tab == "review" else {}
        by_site_incharges, by_key_incharges = build_incharge_lookup(all_sites)
        rows = []
        fleet_dc_kwp = 0.0
        fleet_inverters = 0
        fleet_today_gen_kwh = 0.0
        fleet_today_net_kwh = 0.0
        fleet_dgpr_logged = 0
        fleet_non_op_total = 0
        fleet_pr_samples = []
        completed_sites_count = 0

        for site in all_sites:
            assigned_checklists = sorted(
                (sc for sc in site.checklists.all() if sc.active),
                key=lambda sc: (sc.position, sc.template.name.lower()),
            )
            subs = site_submissions.get(site.id, [])
            submitted_template_ids = {s.template_id for s in subs}
            total_req = len(assigned_checklists) if assigned_checklists else 1
            completed_count = len(subs)
            is_complete = completed_count >= total_req if assigned_checklists else (completed_count > 0)
            if is_complete:
                completed_sites_count += 1
            choice_subs = [s for s in subs if s.choice_summary]
            non_op_today = sum(s.choice_summary["non_operational_count"] for s in choice_subs)
            alert_choice_subs = [s for s in choice_subs if s.choice_summary["non_operational_count"] > 0]
            fleet_non_op_total += non_op_today

            active_invs = [inv for inv in site.dgpr_inverters.all() if inv.is_active]
            site_dc_kwp, _, _ = _resolve_site_dc_totals(
                site,
                active_invs=active_invs,
                templates=[sc.template for sc in assigned_checklists],
            )
            fleet_dc_kwp += site_dc_kwp
            fleet_inverters += len(active_invs)

            dgpr_rec = today_dgpr_records.get(site.id)
            dgpr_today_gen = None
            dgpr_today_pr_pct = None
            if dgpr_rec is not None:
                fleet_dgpr_logged += 1
                inv_gens = [ig.generation_kwh for ig in dgpr_rec.inverter_generations.all() if ig.generation_kwh is not None]
                dgpr_today_gen = round(sum(inv_gens), 1) if inv_gens else 0.0
                fleet_today_gen_kwh += dgpr_today_gen
                fleet_today_net_kwh += float(dgpr_rec.net_billed or 0.0)
                if site_dc_kwp > 0 and dgpr_rec.irradiation and dgpr_rec.irradiation > 0:
                    dgpr_today_pr_pct = round((float(dgpr_rec.net_billed or 0.0) / (site_dc_kwp * dgpr_rec.irradiation)) * 100, 1)
                    fleet_pr_samples.append(dgpr_today_pr_pct)

            group_counts = {}
            for sc in assigned_checklists:
                cat = sc.resolved_category()
                grp = group_counts.setdefault(cat, {"category": cat, "total": 0, "submitted": 0})
                grp["total"] += 1
                if sc.template_id in submitted_template_ids:
                    grp["submitted"] += 1
            group_progress = [
                group_counts[c]
                for c in sorted(group_counts.keys(), key=lambda k: (CATEGORY_ORDER.get(k, 99), k.lower()))
            ]

            site_incharges_list = by_site_incharges.get(site.id, [])
            first_sub = subs[0] if subs else None
            if first_sub:
                filler_name = (
                    first_sub.signer_name
                    or first_sub.submitted_by.get_full_name()
                    or first_sub.submitted_by.username
                ).strip()
                filler_avatar, filler_desc, filler_initials = resolve_incharge_avatar(
                    site.id, filler_name, by_site_incharges, by_key_incharges
                )
            elif len(site_incharges_list) == 1:
                only_inc = site_incharges_list[0]
                filler_name = only_inc.name
                filler_avatar = only_inc.photo_data_uri
                filler_desc = only_inc.site_description
                filler_initials = only_inc.initials
            else:
                filler_name = ""
                filler_avatar = ""
                filler_desc = ""
                filler_initials = "?"

            checklist_status_items = [
                {
                    "name": sc.template.name,
                    "filled": sc.template_id in submitted_template_ids,
                }
                for sc in assigned_checklists
            ]
            rows.append({
                "site": site,
                "submissions": subs,
                "first_submission": first_sub,
                "filler_name": filler_name,
                "filler_avatar": filler_avatar,
                "filler_initials": filler_initials,
                "filler_desc": filler_desc,
                "site_incharges": site_incharges_list,
                "assigned_checklists": assigned_checklists,
                "group_progress": group_progress,
                "completed_count": completed_count,
                "total_required": total_req,
                "remaining_count": max(0, total_req - completed_count),
                "checklist_status_items": checklist_status_items,
                "is_complete": is_complete,
                "choice_subs": choice_subs,
                "alert_choice_subs": alert_choice_subs,
                "non_op_today": non_op_today,
                "dgpr_inverter_count": len(active_invs),
                "dgpr_dc_kwp": site_dc_kwp,
                "dgpr_today_rec": dgpr_rec,
                "dgpr_today_gen": dgpr_today_gen,
                "dgpr_today_pr_pct": dgpr_today_pr_pct,
            })

        total_checklists_today = sum(r["total_required"] for r in rows)
        completed_checklists_today = sum(r["completed_count"] for r in rows)
        pending_checklists_today = sum(
            max(0, r["total_required"] - r["completed_count"]) for r in rows
        )

        # MTD Target-Relative KPIs (Option A: dynamic to logged DPGR days; Option B: no 4.2 fallback)
        days_in_cur_month = calendar.monthrange(today.year, today.month)[1]
        active_site_ids = [r["site"].id for r in rows]
        site_dc_map = {r["site"].id: r["dgpr_dc_kwp"] for r in rows}
        mtd_rows = list(
            DgprDailyRecord.objects.filter(
                site_id__in=active_site_ids,
                date__year=today.year,
                date__month=today.month,
                date__lte=today,
            )
            .values("site_id")
            .annotate(
                logged_days=Count("date", distinct=True),
                net_kwh=Sum("net_billed"),
                irr_sum=Sum("irradiation"),
            )
        ) if active_site_ids else []
        mtd_distinct_days = (
            DgprDailyRecord.objects.filter(
                site_id__in=active_site_ids,
                date__year=today.year,
                date__month=today.month,
                date__lte=today,
            )
            .values("date")
            .distinct()
            .count()
        ) if active_site_ids else 0
        from dgpr.models import DgprMonthlyTarget as _DgprMonthlyTarget
        target_by_site = {
            t.site_id: t
            for t in _DgprMonthlyTarget.objects.filter(
                site_id__in=active_site_ids,
                year=today.year,
                month=today.month,
            )
        } if active_site_ids else {}

        mtd_net_kwh = 0.0
        mtd_targeted_net_kwh = 0.0
        mtd_target_kwh = 0.0
        export_targeted_sites = 0
        all_pr_values = []
        targeted_pr_values = []
        targeted_proj_pr_values = []
        all_proj_pr_values = []
        all_gii_values = []
        targeted_gii_values = []
        targeted_proj_gii_values = []
        all_proj_gii_values = []
        site_kpi_data = {}

        for mr in mtd_rows:
            sid = mr["site_id"]
            l_days = int(mr["logged_days"] or 0)
            s_net = float(mr["net_kwh"] or 0.0)
            s_irr = float(mr["irr_sum"] or 0.0)
            mtd_net_kwh += s_net

            dc = site_dc_map.get(sid, 0.0)
            s_pr = (s_net / (dc * s_irr)) * 100.0 if (dc > 0 and s_irr > 0) else None
            if s_pr is not None:
                all_pr_values.append(s_pr)
            if l_days > 0:
                all_gii_values.append(s_irr)

            t_obj = target_by_site.get(sid)
            s_target_kwh = None
            s_proj_pr = None
            s_proj_gii = None
            if t_obj and l_days > 0:
                if t_obj.projected_generation_kwh and t_obj.projected_generation_kwh > 0:
                    s_target_kwh = (float(t_obj.projected_generation_kwh) / days_in_cur_month) * l_days
                    mtd_target_kwh += s_target_kwh
                    mtd_targeted_net_kwh += s_net
                    export_targeted_sites += 1
                if t_obj.projected_pr is not None and t_obj.projected_pr > 0:
                    s_proj_pr = float(t_obj.projected_pr)
                    all_proj_pr_values.append(s_proj_pr)
                    if s_pr is not None:
                        targeted_pr_values.append(s_pr)
                        targeted_proj_pr_values.append(s_proj_pr)
                if t_obj.projected_gii is not None and t_obj.projected_gii > 0:
                    s_proj_gii = (float(t_obj.projected_gii) / days_in_cur_month) * l_days
                    all_proj_gii_values.append(s_proj_gii)
                    targeted_gii_values.append(s_irr)
                    targeted_proj_gii_values.append(s_proj_gii)

            site_kpi_data[str(sid)] = {
                "net_kwh": round(s_net, 2),
                "target_kwh": round(s_target_kwh, 2) if s_target_kwh is not None else None,
                "pr_pct": round(s_pr, 2) if s_pr is not None else None,
                "proj_pr": round(s_proj_pr, 2) if s_proj_pr is not None else None,
                "gii": round(s_irr, 2) if l_days > 0 else None,
                "proj_gii": round(s_proj_gii, 2) if s_proj_gii is not None else None,
                "logged_days": l_days,
            }

        has_export_target = mtd_target_kwh > 0
        display_net_kwh = mtd_targeted_net_kwh if has_export_target else mtd_net_kwh
        export_target_pct = round((display_net_kwh / mtd_target_kwh) * 100.0, 1) if has_export_target else None
        export_diff_kwh = round(display_net_kwh - mtd_target_kwh, 1) if has_export_target else None
        export_diff_pct = (
            round(((display_net_kwh - mtd_target_kwh) / mtd_target_kwh) * 100.0, 1)
            if has_export_target
            else None
        )

        if targeted_pr_values and targeted_proj_pr_values:
            mtd_pr_pct = round(sum(targeted_pr_values) / len(targeted_pr_values), 1)
            projected_pr_pct = round(sum(targeted_proj_pr_values) / len(targeted_proj_pr_values), 1)
            pr_targeted_sites = len(targeted_pr_values)
        else:
            mtd_pr_pct = round(sum(all_pr_values) / len(all_pr_values), 1) if all_pr_values else None
            projected_pr_pct = round(sum(all_proj_pr_values) / len(all_proj_pr_values), 1) if all_proj_pr_values else None
            pr_targeted_sites = 0
        pr_diff_pts = (
            round(mtd_pr_pct - projected_pr_pct, 1)
            if (mtd_pr_pct is not None and projected_pr_pct is not None)
            else None
        )

        if targeted_gii_values and targeted_proj_gii_values:
            mtd_gii = round(sum(targeted_gii_values) / len(targeted_gii_values), 2)
            projected_gii = round(sum(targeted_proj_gii_values) / len(targeted_proj_gii_values), 2)
            gii_targeted_sites = len(targeted_gii_values)
        else:
            mtd_gii = round(sum(all_gii_values) / len(all_gii_values), 2) if all_gii_values else None
            projected_gii = round(sum(all_proj_gii_values) / len(all_proj_gii_values), 2) if all_proj_gii_values else None
            gii_targeted_sites = 0
        gii_diff = (
            round(mtd_gii - projected_gii, 2)
            if (mtd_gii is not None and projected_gii is not None)
            else None
        )
        gii_diff_pct = (
            round(((mtd_gii - projected_gii) / projected_gii) * 100.0, 1)
            if (mtd_gii is not None and projected_gii is not None and projected_gii > 0)
            else None
        )

        fleet_summary = {
            "total_sites": len(rows),
            "completed_sites": completed_sites_count,
            "pending_sites": max(0, len(rows) - completed_sites_count),
            "total_checklists": total_checklists_today,
            "completed_checklists": completed_checklists_today,
            "pending_checklists": pending_checklists_today,
            "dc_kwp": round(fleet_dc_kwp, 1),
            "inverters": fleet_inverters,
            "today_gen_kwh": round(fleet_today_gen_kwh, 1),
            "today_net_kwh": round(fleet_today_net_kwh, 1),
            "avg_pr_pct": round(sum(fleet_pr_samples) / len(fleet_pr_samples), 1) if fleet_pr_samples else None,
            "dgpr_logged": fleet_dgpr_logged,
            "non_op_total": fleet_non_op_total,
            "mtd_days": mtd_distinct_days,
            "days_in_month": days_in_cur_month,
            "mtd_net_kwh": round(display_net_kwh, 1),
            "mtd_target_kwh": round(mtd_target_kwh, 1) if has_export_target else None,
            "export_target_pct": export_target_pct,
            "export_diff_kwh": export_diff_kwh,
            "export_diff_pct": export_diff_pct,
            "export_targeted_sites": export_targeted_sites,
            "mtd_pr_pct": mtd_pr_pct,
            "projected_pr_pct": projected_pr_pct,
            "pr_diff_pts": pr_diff_pts,
            "pr_targeted_sites": pr_targeted_sites,
            "mtd_gii": mtd_gii,
            "projected_gii": projected_gii,
            "gii_diff": gii_diff,
            "gii_diff_pct": gii_diff_pct,
            "gii_targeted_sites": gii_targeted_sites,
        }
        site_kpi_payload = {
            "days_in_month": days_in_cur_month,
            "mtd_days": mtd_distinct_days,
            "sites": site_kpi_data,
        }

        # Inline review tab data (only queried when review tab is active)
        review_site_id = request.GET.get("site", "")
        review_template_id = request.GET.get("template", "")
        review_category = request.GET.get("category", "").strip()
        month_start = today.replace(day=1)
        month_end = today.replace(day=calendar.monthrange(today.year, today.month)[1])
        start_date = today
        end_date = today
        review_submissions = []
        string_summary_subs = []
        total_non_operational = 0
        all_templates = []
        if active_tab == "review":
            start_date, end_date = _parse_filter_dates(request, today, today)
            review_qs = (
                Submission.objects.filter(checklist_date__range=[start_date, end_date])
                .select_related("site", "template", "submitted_by")
                .prefetch_related("answers__item")
                .order_by("-checklist_date", "site__name", "-submitted_at")
            )
            if review_site_id:
                review_qs = review_qs.filter(site_id=review_site_id)
            if review_template_id:
                review_qs = review_qs.filter(template_id=review_template_id)

            review_submissions = _filter_submissions_by_category(list(review_qs), review_category, site_cat_map)
            for sub in review_submissions:
                sub.category = site_cat_map.get((sub.site_id, sub.template_id), sub.template.resolved_category())
                sub.choice_summary = summarize_submission_choices(sub, list(sub.answers.all()))
                if sub.choice_summary:
                    string_summary_subs.append(sub)
                    total_non_operational += sub.choice_summary["non_operational_count"]
            all_templates = list(ChecklistTemplate.objects.filter(active=True).order_by("name", "-version"))

        all_categories = [c[0] for c in CATEGORY_CHOICES]
        reward_settings = cutoff_info["settings_obj"]
        fleet_rankings = evaluate_fleet_user_rankings(
            today.year, today.month, settings_obj=reward_settings, today=today
        )
        admin_calendar = _build_admin_shift_calendar(
            request,
            all_sites,
            today=today,
            now_local=now_local,
            now_open=cutoff_info["is_open"],
            active_tab=active_tab,
            by_site_incharges=by_site_incharges,
            by_key_incharges=by_key_incharges,
            reward_settings=reward_settings,
        )

        repeated_issue_alerts = _get_repeated_issue_alerts(today)
        dgpr_alerts = _get_dgpr_alerts(today)
        from .services.offline_capacity import compute_offline_capacity
        offline_capacity = compute_offline_capacity(sites=all_sites, mode="latest")

        return render(request, "checklist/admin_dashboard.html", {
            "rows": rows,
            "fleet_summary": fleet_summary,
            "site_kpi_payload": site_kpi_payload,
            "offline_capacity": offline_capacity,
            "fleet_rankings": fleet_rankings,
            "admin_calendar": admin_calendar,
            "repeated_issue_alerts": repeated_issue_alerts,
            "dgpr_alerts": dgpr_alerts,
            "today": today,
            "deadline": cutoff_info["deadline"],
            "cutoff_info": cutoff_info,
            "active_tab": active_tab,
            "all_sites": all_sites,
            "all_templates": all_templates,
            "all_categories": all_categories,
            "review_site_id": review_site_id,
            "review_template_id": review_template_id,
            "review_category": review_category,
            "start_date": start_date,
            "end_date": end_date,
            "month_start": month_start,
            "month_end": month_end,
            "current_month_str": today.strftime("%Y-%m"),
            "review_submissions": review_submissions,
            "string_summary_subs": string_summary_subs,
            "total_non_operational": total_non_operational,
        })

    elif is_stakeholder(request.user):
        params = _parse_portfolio_filter_params(request)
        acc = get_stakeholder_account(request.user)
        overview = build_portfolio_overview_payload(request.user, **params)
        return render(request, "checklist/stakeholder_dashboard.html", {
            "account": acc,
            "overview": overview,
            "today": today,
            "selected_site_id": str(overview["selected_site"].id) if overview["selected_site"] else "",
            "live_query_qs": request.GET.urlencode(),
        })

    # Operator dashboard
    site = assigned_site(request.user)
    if site is None:
        return render(request, "checklist/no_site.html")

    active_checklist_grants = active_checklist_permissions_for_site(site, now=now_local)
    has_all_past_checklist_grant = any(p.allow_all_past for p in active_checklist_grants)
    discrete_dates = set()
    for p in active_checklist_grants:
        for ds in p.selected_dates or []:
            try:
                dt = datetime.strptime(ds, "%Y-%m-%d").date()
                if dt <= today:
                    discrete_dates.add(dt)
            except ValueError:
                pass
        if p.start_date and p.end_date:
            cur = p.start_date
            end_cap = min(p.end_date, today)
            steps = 0
            while cur <= end_cap and steps < 62:
                discrete_dates.add(cur)
                cur += timedelta(days=1)
                steps += 1
    unlocked_date_pills = sorted(discrete_dates, reverse=True)

    selected_date = today
    raw_date = (request.GET.get("date") or "").strip()
    if raw_date:
        try:
            parsed_d = datetime.strptime(raw_date, "%Y-%m-%d").date()
        except ValueError:
            parsed_d = today
        if parsed_d != today:
            if any(p.covers_date(parsed_d, today=today) for p in active_checklist_grants):
                selected_date = parsed_d
            else:
                messages.warning(request, f"Date {parsed_d:%d %b %Y} is locked. Showing today's checklists.")

    has_checklist_perm_for_date = any(p.covers_date(selected_date, today=today) for p in active_checklist_grants)
    date_editable = (
        selected_date <= today
        and ((selected_date == today and cutoff_info["is_open"]) or has_checklist_perm_for_date)
    )

    checklist_status_list = _checklist_options_for_site(
        site, selected_date, allow_refill=has_checklist_perm_for_date, prefetch_answers=True
    )
    by_site_incharges, by_key_incharges = build_incharge_lookup([site])
    for item in checklist_status_list:
        sub = item.get("submission")
        item["choice_summary"] = summarize_submission_choices(sub, list(sub.answers.all())) if sub else None
        if sub:
            f_name = (
                (sub.signer_name or "").strip()
                or (sub.submitted_by.get_full_name() if sub.submitted_by else "")
                or (sub.submitted_by.username if sub.submitted_by else "")
            ).strip()
            f_av, _, f_init = resolve_incharge_avatar(site.id, f_name, by_site_incharges, by_key_incharges)
            item["filler_name"] = f_name
            item["filler_avatar"] = f_av
            item["filler_initials"] = f_init
    assigned_pairs = [(item["template"], item["position"]) for item in checklist_status_list]
    req_ids = {item["template"].pk for item in checklist_status_list}
    grouped_checklists = _group_checklist_items(checklist_status_list)
    eligible_templates = [item["template"] for item in checklist_status_list if item["available"]]
    next_template = eligible_templates[0] if eligible_templates else None
    all_done = (
        bool(checklist_status_list)
        and all(item["submission"] is not None for item in checklist_status_list)
        and not has_checklist_perm_for_date
    )
    has_any = any(item["submission"] is not None for item in checklist_status_list)
    first_submission = next((item["submission"] for item in checklist_status_list if item["submission"]), None)

    checklist_total_count = len(checklist_status_list)
    checklist_submitted_count = sum(1 for item in checklist_status_list if item.get("submission") is not None)
    checklist_progress_pct = int(round((checklist_submitted_count / checklist_total_count) * 100)) if checklist_total_count else 0

    site_invs = list(DgprInverter.objects.filter(site=site, is_active=True))
    site_dc_kwp, site_inverter_count, site_total_modules = _resolve_site_dc_totals(
        site,
        active_invs=site_invs,
        templates=[item["template"] for item in checklist_status_list if item.get("template")],
    )
    today_dgpr_rec = DgprDailyRecord.objects.filter(site=site, date=today).prefetch_related("inverter_generations").first()
    today_dgpr = None
    if today_dgpr_rec:
        ig_list = list(today_dgpr_rec.inverter_generations.all())
        tot_gen = round(sum(ig.generation_kwh or 0.0 for ig in ig_list), 1)
        tot_clean = sum(ig.modules_cleaned or 0 for ig in ig_list)
        net_pr_pct = (
            round((float(today_dgpr_rec.net_billed or 0.0) / (site_dc_kwp * today_dgpr_rec.irradiation)) * 100, 1)
            if (site_dc_kwp > 0 and today_dgpr_rec.irradiation and today_dgpr_rec.irradiation > 0)
            else None
        )
        today_dgpr = {
            "gen_kwh": tot_gen,
            "irradiation": today_dgpr_rec.irradiation,
            "net_billed": today_dgpr_rec.net_billed,
            "pr_pct": net_pr_pct,
            "cleaned_modules": tot_clean,
        }
    has_dgpr_access = bool(site.active and site_invs)
    if (request.GET.get("tab") or "").strip() == "rewards":
        rm = (request.GET.get("reward_month") or "").strip()
        target_r = reverse("rewards") + (f"?reward_month={rm}" if rm else "")
        return redirect(target_r)

    active_dgpr_grants = active_dgpr_permissions_for_site(site, now=now_local) if site_invs else []
    shift_calendar = _build_operator_shift_calendar(
        request,
        site,
        today=today,
        selected_date=selected_date,
        now_open=cutoff_info["is_open"],
        active_checklist_grants=active_checklist_grants,
        active_dgpr_grants=active_dgpr_grants,
        has_dgpr_access=has_dgpr_access,
        site_dc_kwp=site_dc_kwp,
        assigned_pairs=assigned_pairs,
    )

    reward_settings = cutoff_info["settings_obj"]
    shift_cal_reward = evaluate_site_monthly_rewards(
        site,
        shift_calendar["year"],
        shift_calendar["month"],
        settings_obj=reward_settings,
        today=today,
        req_ids=req_ids,
        has_dgpr=bool(site_invs),
    )
    for d_tile in shift_calendar["days"]:
        pts_info = shift_cal_reward["daily_points_by_date"].get(d_tile["date"], {})
        d_tile["points"] = pts_info.get("points", 0)
        d_tile["possible"] = pts_info.get("possible", shift_cal_reward["max_daily_points"])
        d_tile["has_late"] = pts_info.get("has_late", False)

    fleet_rankings = evaluate_fleet_user_rankings(
        today.year,
        today.month,
        settings_obj=reward_settings,
        today=today,
    )

    return render(request, "checklist/user_dashboard.html", {
        "site": site,
        "repeated_issue_alerts": _get_repeated_issue_alerts(today, site_id=site.id) if site else [],
        "dgpr_alerts": _get_dgpr_alerts(today, site_id=site.id) if site else [],
        "submission": first_submission,
        "checklist_status_list": checklist_status_list,
        "grouped_checklists": grouped_checklists,
        "next_template": next_template,
        "eligible_count": len(eligible_templates),
        "all_done": all_done,
        "has_any": has_any,
        "today": today,
        "selected_date": selected_date,
        "is_backfill_date": selected_date != today,
        "deadline": cutoff_info["deadline"],
        "cutoff_info": cutoff_info,
        "open": date_editable,
        "has_checklist_perm_for_date": has_checklist_perm_for_date,
        "active_checklist_grants": active_checklist_grants,
        "has_all_past_checklist_grant": has_all_past_checklist_grant,
        "unlocked_date_pills": unlocked_date_pills,
        "checklist_total_count": checklist_total_count,
        "checklist_submitted_count": checklist_submitted_count,
        "checklist_progress_pct": checklist_progress_pct,
        "site_dc_kwp": site_dc_kwp,
        "site_inverter_count": site_inverter_count,
        "site_total_modules": site_total_modules,
        "site_gallery_photos": list(SiteGalleryPhoto.objects.filter(site=site).order_by("position", "-created_at")) if site else [],
        "today_dgpr": today_dgpr,
        "has_dgpr_access": has_dgpr_access,
        "active_dgpr_grants_count": len(active_dgpr_grants),
        "shift_calendar": shift_calendar,
        "shift_cal_reward": shift_cal_reward,
        "fleet_rankings": fleet_rankings,
        "reward_settings": reward_settings,
        "is_rewards_page": False,
    })


@login_required
def operator_rewards(request):
    _require_operator_role(request.user)
    if is_admin(request.user):
        return redirect(f"{reverse('manage-users')}#manage-rewards")
    site = assigned_site(request.user)
    if site is None:
        return render(request, "checklist/no_site.html")

    now_local = timezone.localtime()
    today = timezone.localdate()
    cutoff_info = GlobalSettings.cutoff_summary(now=now_local)
    reward_settings = cutoff_info["settings_obj"]

    site_invs = list(DgprInverter.objects.filter(site=site, is_active=True))
    site_dc_kwp, _, _ = _resolve_site_dc_totals(site, active_invs=site_invs)
    has_dgpr_access = bool(site.active and site_invs)
    active_checklist_grants = active_checklist_permissions_for_site(site, now=now_local)
    active_dgpr_grants = active_dgpr_permissions_for_site(site, now=now_local) if site_invs else []

    assigned = list(
        site.checklists.filter(active=True, template__active=True)
        .select_related("template")
        .order_by("position", "template__name", "template_id")
    )
    assigned_pairs = [(sc.template, sc.position) for sc in assigned]
    if not assigned_pairs:
        fallback = ChecklistTemplate.objects.filter(active=True).order_by("-version").first()
        if fallback:
            assigned_pairs = [(fallback, None)]
    req_ids = {t.pk for t, _ in assigned_pairs}

    raw_reward_month = (request.GET.get("reward_month") or "").strip()
    try:
        reward_anchor = (
            datetime.strptime(raw_reward_month, "%Y-%m").date().replace(day=1)
            if raw_reward_month
            else today.replace(day=1)
        )
    except ValueError:
        reward_anchor = today.replace(day=1)

    shift_calendar = _build_operator_shift_calendar(
        request,
        site,
        today=today,
        selected_date=today,
        now_open=cutoff_info["is_open"],
        active_checklist_grants=active_checklist_grants,
        active_dgpr_grants=active_dgpr_grants,
        has_dgpr_access=has_dgpr_access,
        site_dc_kwp=site_dc_kwp,
        assigned_pairs=assigned_pairs,
    )
    shift_cal_reward = evaluate_site_monthly_rewards(
        site,
        shift_calendar["year"],
        shift_calendar["month"],
        settings_obj=reward_settings,
        today=today,
        req_ids=req_ids,
        has_dgpr=bool(site_invs),
    )
    for d_tile in shift_calendar["days"]:
        pts_info = shift_cal_reward["daily_points_by_date"].get(d_tile["date"], {})
        d_tile["points"] = pts_info.get("points", 0)
        d_tile["possible"] = pts_info.get("possible", shift_cal_reward["max_daily_points"])
        d_tile["has_late"] = pts_info.get("has_late", False)

    if reward_anchor.year == shift_calendar["year"] and reward_anchor.month == shift_calendar["month"]:
        monthly_reward = shift_cal_reward
    else:
        monthly_reward = evaluate_site_monthly_rewards(
            site,
            reward_anchor.year,
            reward_anchor.month,
            settings_obj=reward_settings,
            today=today,
            req_ids=req_ids,
            has_dgpr=bool(site_invs),
        )

    reward_history = evaluate_user_reward_history(
        site,
        reward_anchor.year,
        reward_anchor.month,
        settings_obj=reward_settings,
        today=today,
        req_ids=req_ids,
        has_dgpr=bool(site_invs),
    )
    fleet_rankings = evaluate_fleet_user_rankings(
        reward_anchor.year,
        reward_anchor.month,
        settings_obj=reward_settings,
        today=today,
    )

    return render(request, "checklist/operator_rewards.html", {
        "site": site,
        "today": today,
        "selected_date": today,
        "is_backfill_date": False,
        "deadline": cutoff_info["deadline"],
        "cutoff_info": cutoff_info,
        "shift_calendar": shift_calendar,
        "shift_cal_reward": shift_cal_reward,
        "monthly_reward": monthly_reward,
        "reward_history": reward_history,
        "fleet_rankings": fleet_rankings,
        "reward_settings": reward_settings,
        "reward_month_str": reward_anchor.strftime("%Y-%m"),
        "is_rewards_page": True,
    })


def _resolve_checklist_target_date(request, today):
    raw = (request.GET.get("date") or request.POST.get("checklist_date") or request.POST.get("date") or "").strip()
    if not raw:
        return today
    try:
        return datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError:
        return today


def _checklist_options_for_site(site, target_date, *, allow_refill=False, prefetch_answers=False):
    """Return each active checklist with target_date submission, category, and sequence/refill eligibility."""
    assigned = list(
        site.checklists.filter(active=True, template__active=True)
        .select_related("template")
        .order_by("position", "template__name", "template_id")
    )
    assignments = [(sc.template, sc.position, sc.resolved_category()) for sc in assigned]
    if not assignments:
        fallback = ChecklistTemplate.objects.filter(active=True).order_by("-version").first()
        if fallback:
            assignments = [(fallback, None, fallback.resolved_category())]

    sub_qs = Submission.objects.filter(
        site=site,
        checklist_date=target_date,
        template_id__in=[template.pk for template, _, _ in assignments],
    )
    if prefetch_answers:
        sub_qs = sub_qs.prefetch_related("answers__item")
    submissions = {submission.template_id: submission for submission in sub_qs}
    if allow_refill:
        eligible_ids = {template.pk for template, _, _ in assignments}
    else:
        pending_unsequenced = {
            template.pk for template, position, _ in assignments
            if position in (0, None) and template.pk not in submissions
        }
        first_pending_sequenced = next((
            template.pk for template, position, _ in assignments
            if position and template.pk not in submissions
        ), None)
        eligible_ids = pending_unsequenced
        if first_pending_sequenced is not None:
            eligible_ids.add(first_pending_sequenced)

    return [
        {
            "template": template,
            "position": position,
            "category": category,
            "submission": submissions.get(template.pk),
            "available": template.pk in eligible_ids,
            "can_refill": allow_refill and (template.pk in submissions),
        }
        for template, position, category in assignments
    ]


def _get_next_template_for_site(site, today):
    """Return the first eligible checklist, retaining the legacy default route behavior."""
    return next((item["template"] for item in _checklist_options_for_site(site, today) if item["available"]), None)


def _all_templates_for_site(site):
    """Return ordered list of templates assigned to site, or global fallback."""
    return [item["template"] for item in _checklist_options_for_site(site, timezone.localdate())]


def _selected_eligible_template(request, site, target_date, *, allow_refill=False):
    """Resolve a requested checklist, or default only when exactly one is eligible."""
    requested_id = request.GET.get("template_id") or request.POST.get("template_id")
    eligible = [
        item["template"]
        for item in _checklist_options_for_site(site, target_date, allow_refill=allow_refill)
        if item["available"]
    ]
    if requested_id:
        try:
            requested_id = int(requested_id)
        except (TypeError, ValueError):
            return None, "That checklist selection is invalid. Choose an available checklist from the dashboard."
        template = next((item for item in eligible if item.pk == requested_id), None)
        if template is None:
            return None, "That checklist is not currently available. Choose an available checklist from the dashboard."
        return template, None
    if len(eligible) == 1:
        return eligible[0], None
    if len(eligible) > 1:
        return None, "Choose which available checklist you want to fill from the dashboard."
    return None, None


@login_required
def checklist_form(request):
    _require_operator_role(request.user)
    if is_admin(request.user):
        raise PermissionDenied
    site = assigned_site(request.user)
    if site is None or not site.active:
        return render(request, "checklist/no_site.html")
    now_local = timezone.localtime()
    today = now_local.date()
    target_date = _resolve_checklist_target_date(request, today)
    if target_date > today:
        messages.error(request, "Future checklist dates cannot be submitted.")
        return redirect("dashboard")

    allow_refill = has_active_checklist_permission_for_date(site, target_date, now=now_local)
    if not can_user_edit_checklist_date(request.user, site, target_date, now=now_local):
        deadline = GlobalSettings.get_solo().deadline
        if target_date == today:
            messages.error(request, "The submission cutoff has passed. Today's checklist is locked.")
        else:
            messages.error(
                request,
                f"Checklist entry for {target_date:%d %b %Y} is locked (cutoff: {deadline:%H:%M} IST). Ask your administrator for permission.",
            )
        return redirect("dashboard")

    template, selection_error = _selected_eligible_template(request, site, target_date, allow_refill=allow_refill)
    if selection_error:
        messages.error(request, selection_error)
        return redirect("dashboard" if target_date == today else f"{reverse('dashboard')}?date={target_date:%Y-%m-%d}")
    if template is None:
        if not _checklist_options_for_site(site, target_date, allow_refill=allow_refill):
            messages.info(request, "No active checklists are configured for this site.")
        else:
            messages.info(request, "All checklists for this date have been submitted.")
        return redirect("dashboard")

    checklist_options = _checklist_options_for_site(site, target_date, allow_refill=allow_refill)
    all_templates = [item["template"] for item in checklist_options]
    done_ids = {item["template"].pk for item in checklist_options if item["submission"]}
    checklist_progress = [{"template": t, "done": t.pk in done_ids} for t in all_templates]
    current_index = next((i for i, t in enumerate(all_templates) if t.pk == template.pk), 0)

    items = list(template.items.filter(active=True).order_by("position", "checkpoint_no"))
    draft_key = _draft_session_key(request.user, site, target_date, template)
    values = request.session.get(draft_key, {})
    if not isinstance(values, dict):
        values = {}
    valid_item_ids = {str(item.id) for item in items}
    if set(values) - valid_item_ids - {"remarks"}:
        values = {}
        request.session.pop(draft_key, None)

    existing_sub = None
    if allow_refill:
        existing_sub = (
            Submission.objects.filter(site=site, template=template, checklist_date=target_date)
            .prefetch_related("answers")
            .first()
        )
        if not values and existing_sub:
            for ans in existing_sub.answers.all():
                values[str(ans.item_id)] = {"value": ans.value, "comment": ans.comment}
            values["remarks"] = existing_sub.remarks

    remarks = values.get("remarks", "")
    display_values = {key: record.get("value", "") for key, record in values.items() if key != "remarks" and isinstance(record, dict)}
    display_comments = {key: record.get("comment", "") for key, record in values.items() if key != "remarks" and isinstance(record, dict)}

    prev_submission = (
        Submission.objects.filter(site=site, template=template, checklist_date__lt=target_date)
        .prefetch_related("answers")
        .order_by("-checklist_date", "-submitted_at")
        .first()
    )
    prev_values = {}
    if prev_submission:
        prev_ans_map = {str(a.item_id): a.value for a in prev_submission.answers.all()}
        for item in items:
            if str(item.id) in prev_ans_map:
                prev_values[str(item.id)] = prev_ans_map[str(item.id)]

    is_matrix = template.template_kind == ChecklistTemplate.TemplateKind.INVERTER_MATRIX
    ctx = {
        "site": site, "template": template, "template_id": template.pk, "items": items,
        "today": target_date, "actual_today": today, "checklist_date": target_date,
        "is_backfill_date": target_date != today,
        "is_refill": bool(existing_sub),
        "deadline": GlobalSettings.get_solo().deadline,
        "equipment_label": resolve_equipment_label(site, template),
        "checklist_progress": checklist_progress, "current_index": current_index,
        "total_checklists": len(all_templates),
        "prev_submission": prev_submission,
        "prev_values": prev_values,
    }
    if request.method == "POST":
        if not can_user_edit_checklist_date(request.user, site, target_date, now=now_local):
            messages.error(request, "The submission cutoff has passed. Your checklist was not submitted.")
            return redirect("dashboard")
        if is_matrix:
            values, remarks, missing = collect_inverter_matrix_post(request, template)
        else:
            values, remarks, missing = _collect_checklist_values(request, items)
        if missing:
            label = "Cells" if is_matrix else "Checkpoints"
            messages.error(request, f"Please complete all required fields and enter valid numbers. {label}: " + ", ".join(map(str, missing[:20])) + ("…" if len(missing) > 20 else ""))
            values["remarks"] = remarks
            display_values = {str(key): record["value"] for key, record in values.items() if key != "remarks"}
            display_comments = {str(key): record["comment"] for key, record in values.items() if key != "remarks"}
            if is_matrix:
                matrix_view = build_matrix_pages(template, values=display_values, comments=display_comments)
                return render(request, "checklist/inverter_matrix_form.html", {**ctx, "matrix_view": matrix_view, "values": display_values, "comments": display_comments, "remarks": remarks})
            return render(request, "checklist/checklist_form.html", {**ctx, "values": display_values, "comments": display_comments, "remarks": remarks})
        values["remarks"] = remarks
        request.session[draft_key] = values
        request.session.modified = True
        if is_matrix:
            display_values = {str(key): record["value"] for key, record in values.items() if key != "remarks"}
            display_comments = {str(key): record["comment"] for key, record in values.items() if key != "remarks"}
            matrix_view = build_matrix_pages(template, values=display_values, comments=display_comments)
            return render(request, "checklist/inverter_matrix_preview.html", {**ctx, "matrix_view": matrix_view, "remarks": remarks})
        return render(request, "checklist/checklist_preview.html", {**ctx, "rows": _preview_rows(items, values), "remarks": remarks})
    if is_matrix:
        matrix_view = build_matrix_pages(template, values=display_values, comments=display_comments)
        return render(request, "checklist/inverter_matrix_form.html", {**ctx, "matrix_view": matrix_view, "values": display_values, "comments": display_comments, "remarks": remarks})
    return render(request, "checklist/checklist_form.html", {**ctx, "values": display_values, "comments": display_comments, "remarks": remarks})


@login_required
def finalize_checklist(request):
    _require_operator_role(request.user)
    if is_admin(request.user):
        raise PermissionDenied
    site = assigned_site(request.user)
    now_local = timezone.localtime()
    today = now_local.date()
    target_date = _resolve_checklist_target_date(request, today)
    if site is None or not site.active:
        return redirect("dashboard")
    if target_date > today:
        messages.error(request, "Future checklist dates cannot be submitted.")
        return redirect("dashboard")

    allow_refill = has_active_checklist_permission_for_date(site, target_date, now=now_local)
    if not can_user_edit_checklist_date(request.user, site, target_date, now=now_local):
        messages.error(request, "The submission cutoff has passed. Today's checklist is locked.")
        return redirect("dashboard")

    template, selection_error = _selected_eligible_template(request, site, target_date, allow_refill=allow_refill)
    if selection_error:
        messages.error(request, selection_error)
        return redirect("dashboard")
    if template is None:
        messages.info(request, "All checklists for this date have been submitted or no checklist was selected.")
        return redirect("dashboard")

    date_q = f"&date={target_date:%Y-%m-%d}" if target_date != today else ""
    draft_key = _draft_session_key(request.user, site, target_date, template)
    values = request.session.get(draft_key)
    if not isinstance(values, dict):
        messages.error(request, "Your review draft has expired. Please enter the checklist again.")
        return redirect(f"{reverse('checklist-form')}?template_id={template.pk}{date_q}")
    remarks = values.get("remarks", "")
    items = list(template.items.filter(active=True).order_by("position", "checkpoint_no"))
    errors = []
    for item in items:
        record = values.get(str(item.id), {})
        value = record.get("value", "")
        if item.required and not value:
            errors.append(item.checkpoint_no)
        if len(value) > 300:
            errors.append(item.checkpoint_no)
        if item.answer_type == "number" and value:
            try:
                float(value)
            except ValueError:
                errors.append(item.checkpoint_no)
        if item.answer_type == "boolean" and value and value not in {"YES", "NO"}:
            errors.append(item.checkpoint_no)
        if item.answer_type == "choices" and value:
            allowed = {c.strip() for c in item.choices.split(",") if c.strip()}
            if allowed and value not in allowed:
                errors.append(item.checkpoint_no)
    if errors:
        messages.error(request, "The saved review is no longer valid. Please review the checklist again.")
        return redirect(f"{reverse('checklist-form')}?template_id={template.pk}{date_q}")

    checklist_options = _checklist_options_for_site(site, target_date, allow_refill=allow_refill)
    all_templates = [item["template"] for item in checklist_options]
    done_ids = {item["template"].pk for item in checklist_options if item["submission"]}
    available_after = [item["template"] for item in checklist_options if item["available"] and item["template"].pk != template.pk]
    is_last_checklist = len(available_after) == 0
    site_incharges = list(SiteIncharge.objects.filter(site=site, active=True).order_by("name"))
    incharge_names_lower = {inc.name.strip().lower(): inc.name for inc in site_incharges}
    session_filler = (request.session.get("last_filled_by") or "").strip()
    if len(site_incharges) == 1:
        default_filled_by = site_incharges[0].name
    elif site_incharges:
        default_filled_by = incharge_names_lower.get(session_filler.lower(), site_incharges[0].name)
    else:
        default_filled_by = (
            session_filler
            or request.user.get_full_name()
            or request.user.username
        )
    checklist_progress = [{"template": t, "done": t.pk in done_ids} for t in all_templates]
    current_index = next((i for i, t in enumerate(all_templates) if t.pk == template.pk), 0)
    ctx = {
        "site": site, "template": template, "template_id": template.pk, "items": items,
        "today": target_date, "actual_today": today, "checklist_date": target_date,
        "is_backfill_date": target_date != today,
        "remarks": remarks, "deadline": GlobalSettings.get_solo().deadline,
        "equipment_label": resolve_equipment_label(site, template),
        "rows": _preview_rows(items, values),
        "checklist_progress": checklist_progress, "current_index": current_index,
        "total_checklists": len(all_templates),
        "is_last_checklist": is_last_checklist,
        "existing_day_subs_count": len(done_ids),
        "default_filled_by": default_filled_by,
        "site_incharges": site_incharges,
    }

    if request.method == "GET":
        return render(request, "checklist/checklist_lockin.html", ctx)
    if request.method != "POST":
        return HttpResponseForbidden("Final confirmation must be submitted.")
    if request.POST.get("confirm_lockin") != "yes":
        messages.error(request, "Confirm that the reviewed checklist is accurate before locking it in.")
        return redirect(f"{reverse('finalize-checklist')}?template_id={template.pk}{date_q}")
    if not can_user_edit_checklist_date(request.user, site, target_date, now=now_local):
        messages.error(request, "The submission cutoff has passed. Your checklist was not submitted.")
        return redirect("dashboard")
    try:
        with transaction.atomic():
            locked_site = Site.objects.select_for_update().get(pk=site.pk, active=True)
            tx_now = timezone.localtime()
            if not can_user_edit_checklist_date(request.user, locked_site, target_date, now=tx_now):
                messages.error(request, "The submission cutoff has passed. Your checklist was not submitted.")
                return redirect("dashboard")
            tx_allow_refill = has_active_checklist_permission_for_date(locked_site, target_date, now=tx_now)
            still_eligible, _ = _selected_eligible_template(request, locked_site, target_date, allow_refill=tx_allow_refill)
            if still_eligible is None or still_eligible.pk != template.pk:
                messages.error(request, "This checklist is no longer available in the current sequence. Choose another checklist from the dashboard.")
                return redirect("dashboard")
            equip_snap = resolve_equipment_label(locked_site, template)
            filled_by_input = (request.POST.get("filled_by") or "").strip()[:160]
            signer = filled_by_input or (request.user.get_full_name() or request.user.username)
            request.session["last_filled_by"] = signer
            request.session.modified = True
            on_time_flag = (
                tx_now.date() == target_date
                and tx_now.time().replace(tzinfo=None) <= GlobalSettings.get_solo().deadline
            )
            if tx_allow_refill:
                submission, _ = Submission.objects.update_or_create(
                    site=locked_site,
                    template=template,
                    checklist_date=target_date,
                    defaults={
                        "submitted_by": request.user,
                        "submitted_at": tx_now,
                        "remarks": remarks,
                        "signer_name": signer,
                        "equipment_snapshot": equip_snap,
                        "is_on_time": on_time_flag,
                    },
                )
                for item in items:
                    Answer.objects.update_or_create(
                        submission=submission,
                        item=item,
                        defaults={
                            "value": values[str(item.id)]["value"],
                            "comment": values[str(item.id)].get("comment", ""),
                        },
                    )
            else:
                submission = Submission.objects.create(
                    site=locked_site, template=template, submitted_by=request.user, checklist_date=target_date,
                    remarks=remarks, signer_name=signer,
                    equipment_snapshot=equip_snap, is_on_time=on_time_flag,
                )
                Answer.objects.bulk_create([
                    Answer(submission=submission, item=item, value=values[str(item.id)]["value"], comment=values[str(item.id)].get("comment", ""))
                    for item in items
                ])
            if filled_by_input and request.POST.get("apply_filled_by_all_day") == "yes":
                Submission.objects.filter(site=locked_site, checklist_date=target_date).update(signer_name=signer)
    except (IntegrityError, ValidationError):
        messages.error(request, "A checklist was already submitted for this site and template today, or this submission could not be validated.")
        return redirect("dashboard")
    del request.session[draft_key]
    if target_date != today:
        messages.success(request, f"'{template.name}' saved for {target_date:%d %b %Y}.")
        return redirect("submission-review", submission_id=submission.pk)
    remaining = [item["template"] for item in _checklist_options_for_site(site, today) if item["available"]]
    if len(remaining) == 1:
        messages.success(request, f"'{template.name}' submitted. '{remaining[0].name}' is ready to fill.")
        return redirect("checklist-form")
    if len(remaining) > 1:
        messages.success(request, f"'{template.name}' submitted. Choose another available checklist from the dashboard.")
        return redirect("dashboard")
    messages.success(request, "All checklists locked and submitted successfully.")
    return redirect("submission-review", submission_id=submission.pk)


@login_required
def submission_review(request, submission_id):
    _require_operator_role(request.user)
    submission = get_object_or_404(Submission.objects.select_related("site", "template", "submitted_by").prefetch_related("answers__item"), pk=submission_id)
    if not (request.user.is_staff or (submission.submitted_by_id == request.user.id and not request.user.is_staff)):
        raise PermissionDenied
    answers = list(submission.answers.select_related("item").order_by("item__position", "item__checkpoint_no"))
    choice_summary = summarize_submission_choices(submission, answers)
    matrix_view = None
    if submission.template.template_kind == ChecklistTemplate.TemplateKind.INVERTER_MATRIX:
        matrix_view = build_matrix_pages(
            submission.template,
            answers_by_item_id={a.item_id: a for a in answers},
        )
    return render(request, "checklist/submission_review.html", {
        "submission": submission,
        "answers": answers,
        "choice_summary": choice_summary,
        "matrix_view": matrix_view,
        "equipment_label": resolve_equipment_label(submission.site, submission.template) or submission.equipment_snapshot,
    })


@login_required
def operator_excel_review(request, submission_id):
    _require_operator_role(request.user)
    submission = get_object_or_404(Submission.objects.select_related("site", "template", "submitted_by"), pk=submission_id)
    if not (request.user.is_staff or submission.submitted_by_id == request.user.id):
        raise PermissionDenied
    return excel_response(submission)


def _resolve_export_date_range(request):
    today = timezone.localdate()
    month_str = request.GET.get("month", "").strip()
    start_str = request.GET.get("start_date", "").strip()
    end_str = request.GET.get("end_date", "").strip()

    if month_str:
        try:
            m_dt = datetime.strptime(month_str, "%Y-%m").date()
            start_date = m_dt.replace(day=1)
            end_date = m_dt.replace(day=calendar.monthrange(m_dt.year, m_dt.month)[1])
            return start_date, end_date
        except ValueError:
            pass

    if start_str or end_str:
        try:
            start_date = datetime.strptime(start_str, "%Y-%m-%d").date() if start_str else today.replace(day=1)
        except ValueError:
            start_date = today.replace(day=1)
        try:
            end_date = datetime.strptime(end_str, "%Y-%m-%d").date() if end_str else today.replace(day=calendar.monthrange(today.year, today.month)[1])
        except ValueError:
            end_date = today.replace(day=calendar.monthrange(today.year, today.month)[1])
        if start_date > end_date:
            start_date, end_date = end_date, start_date
        return start_date, end_date

    start_date = today.replace(day=1)
    end_date = today.replace(day=calendar.monthrange(today.year, today.month)[1])
    return start_date, end_date


def _run_monthly_export(request, file_type, *, site=None, fallback_redirect="history"):
    if file_type not in {"xlsx", "pdf"}:
        return HttpResponseForbidden("Unsupported export format")

    start_date, end_date = _resolve_export_date_range(request)
    template_id = request.GET.get("template", "").strip()
    category = request.GET.get("category", "").strip()

    qs = (
        Submission.objects.filter(checklist_date__range=[start_date, end_date])
        .select_related("site", "template", "submitted_by")
        .prefetch_related("answers__item")
        .order_by("checklist_date", "site__name", "template__name")
    )
    if site is not None:
        qs = qs.filter(site=site)
    if template_id:
        qs = qs.filter(template_id=template_id)

    version_scope = (request.GET.get("version_scope") or "").strip().lower()
    if version_scope == "old":
        qs = qs.filter(template__superseded_by__isnull=False)
        version_label = "Old Version"
    elif version_scope == "new":
        qs = qs.filter(template__superseded_by__isnull=True)
        version_label = "New Version"
    else:
        version_label = ""

    submissions = _filter_submissions_by_category(list(qs), category, _site_category_map(site))
    if not submissions:
        ver_note = f" ({version_label})" if version_label else ""
        messages.warning(
            request,
            f"No submissions found{ver_note} for {site.name if site else 'the selected sites'} between {start_date:%d %b %Y} and {end_date:%d %b %Y}.",
        )
        return redirect(request.META.get("HTTP_REFERER") or fallback_redirect)

    if file_type == "xlsx":
        inverter_workbook_only = request.GET.get("inverter_workbook") == "1"
        return range_excel_response(
            submissions,
            site,
            start_date,
            end_date,
            inverter_workbook_only=inverter_workbook_only,
            template_id=template_id,
            version_label=version_label,
        )
    return range_pdf_response(submissions, site, start_date, end_date, version_label=version_label)


@login_required
def history(request):
    _require_operator_role(request.user)
    today = timezone.localdate()
    selected_month = request.GET.get("month", "").strip()
    selected_template = request.GET.get("template", "").strip()
    selected_site = request.GET.get("site", "").strip()
    selected_category = request.GET.get("category", "").strip()

    if is_admin(request.user):
        submissions_qs = Submission.objects.select_related("site", "template", "submitted_by").order_by("-checklist_date", "site__name")
        if selected_site:
            submissions_qs = submissions_qs.filter(site_id=selected_site)
        sites = list(Site.objects.order_by("name"))
        templates = list(ChecklistTemplate.objects.order_by("name", "-version"))
        operator_site = None
    else:
        operator_site = assigned_site(request.user)
        submissions_qs = Submission.objects.filter(submitted_by=request.user).select_related("site", "template").order_by("-checklist_date")
        sites = []
        templates = (
            list(ChecklistTemplate.objects.filter(site_checklists__site=operator_site).distinct().order_by("name", "-version"))
            if operator_site
            else []
        )

    if selected_template:
        submissions_qs = submissions_qs.filter(template_id=selected_template)
    if selected_month:
        try:
            m_dt = datetime.strptime(selected_month, "%Y-%m").date()
            m_start = m_dt.replace(day=1)
            m_end = m_dt.replace(day=calendar.monthrange(m_dt.year, m_dt.month)[1])
            submissions_qs = submissions_qs.filter(checklist_date__range=[m_start, m_end])
        except ValueError:
            selected_month = ""

    site_cat_map = _site_category_map(operator_site)
    page_num = request.GET.get("page")
    if selected_category:
        from .models import infer_checklist_category

        matching_ids = []
        for sid_pk, s_id, t_id, t_cat, t_name, t_equip, t_doc in submissions_qs.values_list(
            "id", "site_id", "template_id", "template__category", "template__name", "template__equipment_name", "template__document_number"
        ):
            resolved = site_cat_map.get((s_id, t_id)) or (t_cat or "").strip() or infer_checklist_category(t_name, t_equip, t_doc)
            if resolved == selected_category:
                matching_ids.append(sid_pk)
        paginator = Paginator(matching_ids, 50)
        page_obj = paginator.get_page(page_num)
        page_ids = list(page_obj.object_list)
        if page_ids:
            by_id = {
                sub.id: sub
                for sub in submissions_qs.filter(id__in=page_ids).prefetch_related("answers__item")
            }
            submissions_list = [by_id[pk] for pk in page_ids if pk in by_id]
        else:
            submissions_list = []
    else:
        paginator = Paginator(submissions_qs.prefetch_related("answers__item"), 50)
        page_obj = paginator.get_page(page_num)
        submissions_list = list(page_obj.object_list)

    for sub in submissions_list:
        sub.category = site_cat_map.get((sub.site_id, sub.template_id), sub.template.resolved_category())
        sub.choice_summary = summarize_submission_choices(sub, list(sub.answers.all()))

    site_overview_rows = []
    if is_admin(request.user):
        tmpl_meta = {t.id: (t.name, t.created_at) for t in templates}
        dates_by_site_template = {}
        template_map_by_site = {}
        for s_id, t_id, c_date in (
            Submission.objects.values_list("site_id", "template_id", "checklist_date").order_by("-checklist_date")
        ):
            dates_by_site_template.setdefault((s_id, t_id), []).append(c_date)
            if t_id in tmpl_meta:
                template_map_by_site.setdefault(s_id, {})[t_id] = tmpl_meta[t_id]

        overview_sites = list(
            Site.objects.prefetch_related("user_assignment__user", "checklists__template").order_by("name")
        )
        for s in overview_sites:
            try:
                assignment = s.user_assignment
            except UserSite.DoesNotExist:
                assignment = None
            assigned_user = assignment.user if assignment else None

            checklist_entries = []
            seen_tids = set()
            for sc in sorted(s.checklists.all(), key=lambda item: (item.position, item.template.name.lower())):
                seen_tids.add(sc.template_id)
                dates = sorted(set(dates_by_site_template.get((s.id, sc.template_id), [])), reverse=True)
                checklist_entries.append({
                    "name": sc.template.name,
                    "assigned": True,
                    "active": sc.active,
                    "dates": dates,
                    "latest_date": dates[0] if dates else None,
                    "created_at": sc.template.created_at,
                })
            for tid, (t_name, t_created) in sorted(template_map_by_site.get(s.id, {}).items(), key=lambda kv: kv[1][0].lower()):
                if tid in seen_tids:
                    continue
                dates = sorted(set(dates_by_site_template.get((s.id, tid), [])), reverse=True)
                checklist_entries.append({
                    "name": t_name,
                    "assigned": False,
                    "active": False,
                    "dates": dates,
                    "latest_date": dates[0] if dates else None,
                    "created_at": t_created,
                })
            all_site_dates = sorted({d for entry in checklist_entries for d in entry["dates"]}, reverse=True)
            site_overview_rows.append({
                "site": s,
                "assigned_user": assigned_user,
                "checklists": checklist_entries,
                "all_dates": all_site_dates,
                "latest_date": all_site_dates[0] if all_site_dates else None,
            })

    operator_logbook = None
    if not is_admin(request.user) and operator_site is not None:
        log_month_str = selected_month or today.strftime("%Y-%m")
        try:
            lm_dt = datetime.strptime(log_month_str, "%Y-%m").date()
        except ValueError:
            lm_dt = today.replace(day=1)
        lm_days = calendar.monthrange(lm_dt.year, lm_dt.month)[1]
        lm_start = lm_dt.replace(day=1)
        lm_end = lm_dt.replace(day=lm_days)
        logged_dates = set(
            Submission.objects.filter(
                site=operator_site, checklist_date__range=[lm_start, lm_end]
            ).values_list("checklist_date", flat=True)
        )
        day_pills = []
        for d_num in range(1, lm_days + 1):
            d_obj = date(lm_dt.year, lm_dt.month, d_num)
            day_pills.append({
                "day": d_num,
                "logged": d_obj in logged_dates,
                "is_today": d_obj == today,
                "is_future": d_obj > today,
            })
        operator_logbook = {
            "month_label": lm_start.strftime("%B %Y"),
            "days_in_month": lm_days,
            "logged_days_count": len(logged_dates),
            "day_pills": day_pills,
        }

    has_inverter_matrix = any(t.template_kind == ChecklistTemplate.TemplateKind.INVERTER_MATRIX for t in templates)
    has_replaced_versions = any(t.superseded_by_id is not None for t in templates)
    return render(request, "checklist/history.html", {
        "submissions": submissions_list,
        "page_obj": page_obj,
        "sites": sites,
        "templates": templates,
        "all_categories": [c[0] for c in CATEGORY_CHOICES],
        "operator_site": operator_site,
        "selected_site": selected_site,
        "selected_template": selected_template,
        "selected_category": selected_category,
        "selected_month": selected_month,
        "export_month": selected_month or today.strftime("%Y-%m"),
        "current_query": request.GET.urlencode(),
        "site_overview_rows": site_overview_rows,
        "operator_logbook": operator_logbook,
        "has_inverter_matrix": has_inverter_matrix,
        "has_replaced_versions": has_replaced_versions,
    })


@login_required
@user_passes_test(is_admin)
def delete_history_submissions(request):
    if request.method != "POST":
        return HttpResponseForbidden("Action must be submitted via POST.")
    raw_ids = request.POST.getlist("submission_ids")
    valid_ids = []
    for raw_id in raw_ids:
        try:
            parsed = int(str(raw_id).strip())
        except (TypeError, ValueError):
            continue
        if parsed > 0:
            valid_ids.append(parsed)

    return_query = request.POST.get("return_query", "").strip().lstrip("?")
    target_url = reverse("history") + (f"?{return_query}" if return_query else "")

    if not valid_ids:
        messages.warning(request, "No checklist submissions were selected.")
        return redirect(target_url)

    qs = Submission.objects.filter(pk__in=valid_ids)
    deleted_count = qs.count()
    if deleted_count == 0:
        messages.info(request, "The selected checklist submissions were already removed.")
        return redirect(target_url)

    with transaction.atomic():
        qs.delete()
    messages.success(request, f"Deleted {deleted_count} checklist submission(s) from the database.")
    return redirect(target_url)


@login_required
@user_passes_test(is_admin)
def export_submission(request, submission_id, file_type):
    submission = get_object_or_404(Submission.objects.select_related("site", "template", "submitted_by"), pk=submission_id)
    if file_type == "xlsx":
        return excel_response(submission)
    if file_type == "pdf":
        return pdf_response(submission)
    return HttpResponseForbidden("Unsupported export format")


@login_required
@user_passes_test(is_admin)
def export_monthly(request, file_type):
    site_id = request.GET.get("site", "").strip()
    site = get_object_or_404(Site, pk=site_id) if site_id else None
    return _run_monthly_export(request, file_type, site=site, fallback_redirect="dashboard")


@login_required
def operator_monthly_export(request, file_type):
    _require_operator_role(request.user)
    if is_admin(request.user):
        return export_monthly(request, file_type)
    site = assigned_site(request.user)
    if site is None:
        messages.error(request, "No site is assigned to your account.")
        return redirect("history")
    requested_site_id = request.GET.get("site", "").strip()
    if requested_site_id and str(site.pk) != requested_site_id:
        raise PermissionDenied
    return _run_monthly_export(request, file_type, site=site, fallback_redirect="history")


@login_required
@user_passes_test(is_admin)
def admin_settings(request):
    settings_obj = GlobalSettings.get_solo()
    deadline_form = DeadlineForm(instance=settings_obj)
    reward_form = RewardSettingsForm(instance=settings_obj)
    editing_map_site = None
    edit_map_site_id = request.GET.get("edit_map_site")
    if edit_map_site_id:
        editing_map_site = MapSite.objects.filter(pk=edit_map_site_id).first()
    map_form = MapSiteForm(instance=editing_map_site)
    editing_incharge = None
    edit_incharge_id = request.GET.get("edit_incharge")
    if edit_incharge_id:
        editing_incharge = SiteIncharge.objects.filter(pk=edit_incharge_id).first()
    incharge_form = SiteInchargeForm(instance=editing_incharge)
    editing_stakeholder = None
    edit_stakeholder_id = request.GET.get("edit_stakeholder")
    if edit_stakeholder_id:
        editing_stakeholder = StakeholderAccount.objects.select_related("user").filter(pk=edit_stakeholder_id).first()
    stakeholder_form = StakeholderAccountForm(instance=editing_stakeholder)
    target_admin = request.user
    credential_form = AdminCredentialChangeForm(user=target_admin)

    if request.method == "POST":
        if "save_deadline" in request.POST:
            deadline_form = DeadlineForm(request.POST, instance=settings_obj)
            if deadline_form.is_valid():
                settings_obj = deadline_form.save(commit=False)
                settings_obj.updated_by = request.user
                settings_obj.save()
                messages.success(request, "The shared daily cutoff was updated.")
                return redirect("admin-settings")
        elif "save_rewards" in request.POST:
            reward_form = RewardSettingsForm(request.POST, instance=settings_obj)
            if reward_form.is_valid():
                settings_obj = reward_form.save(commit=False)
                settings_obj.updated_by = request.user
                settings_obj.save()
                messages.success(request, "Monthly rewards & points settings were updated.")
                return redirect("admin-settings")
            for field_errors in reward_form.errors.values():
                for err in field_errors:
                    messages.error(request, err)
        elif "add_incharge" in request.POST or "save_incharge" in request.POST or "replace_incharge" in request.POST:
            incharge_id = request.POST.get("incharge_id")
            inc_instance = get_object_or_404(SiteIncharge, pk=incharge_id) if incharge_id else None
            is_replace = "replace_incharge" in request.POST and inc_instance is None
            replace_target_id = request.POST.get("replace_incharge_id")
            replace_mode = request.POST.get("replace_mode", "deactivate")

            if is_replace:
                if not replace_target_id:
                    messages.error(request, "Please select an existing site incharge to replace.")
                    return redirect(f"{reverse('admin-settings')}#incharge-settings")
                old_inc = get_object_or_404(SiteIncharge, pk=replace_target_id)
                old_name = old_inc.name
                old_site = old_inc.site
                same_name = (request.POST.get("name") or "").strip().lower() == old_name.strip().lower() and str(
                    request.POST.get("site") or ""
                ) == str(old_site.pk)
                incharge_form = SiteInchargeForm(
                    request.POST,
                    request.FILES,
                    instance=old_inc if same_name else None,
                )
                if incharge_form.is_valid():
                    with transaction.atomic():
                        new_inc = incharge_form.save(commit=False)
                        new_inc.active = True
                        new_inc.save()
                        sub_updated = Submission.objects.filter(
                            site=old_site, signer_name__iexact=old_name
                        ).update(signer_name=new_inc.name)
                        dgpr_updated = DgprDailyRecord.objects.filter(
                            site=old_site, filled_by__iexact=old_name
                        ).update(filled_by=new_inc.name)
                        if not same_name:
                            if replace_mode == "delete":
                                old_inc.delete()
                                action_text = "previous incharge removed"
                            else:
                                old_inc.active = False
                                old_inc.save(update_fields=["active"])
                                action_text = "previous incharge marked inactive"
                        else:
                            action_text = "updated in place"
                    messages.success(
                        request,
                        f"Replaced '{old_name}' with '{new_inc.name}' on {new_inc.site.name} "
                        f"({action_text}; transferred {sub_updated} checklist(s) and {dgpr_updated} DPGR record(s)).",
                    )
                    return redirect(f"{reverse('admin-settings')}#incharge-settings")
            else:
                if inc_instance is None:
                    post_site_id = request.POST.get("site")
                    post_name = (request.POST.get("name") or "").strip()
                    if post_site_id and post_name:
                        inc_instance = SiteIncharge.objects.filter(
                            site_id=post_site_id, name__iexact=post_name, active=False
                        ).first()
                incharge_form = SiteInchargeForm(request.POST, request.FILES, instance=inc_instance)
                if incharge_form.is_valid():
                    inc_obj = incharge_form.save(commit=False)
                    inc_obj.active = True
                    inc_obj.save()
                    action_word = "Updated" if "save_incharge" in request.POST else "Assigned"
                    messages.success(request, f"{action_word} '{inc_obj.name}' for {inc_obj.site.name}.")
                    return redirect(f"{reverse('admin-settings')}#incharge-settings")
            editing_incharge = inc_instance if "save_incharge" in request.POST else None
            for field_errors in incharge_form.errors.values():
                for err in field_errors:
                    messages.error(request, err)
        elif "delete_incharge" in request.POST:
            incharge_id = request.POST.get("incharge_id")
            inc_obj = get_object_or_404(SiteIncharge, pk=incharge_id)
            inc_name, inc_site = inc_obj.name, inc_obj.site.name
            if inc_obj.active:
                inc_obj.active = False
                inc_obj.save(update_fields=["active"])
            messages.success(request, f"Removed '{inc_name}' from {inc_site} (moved to inactive users).")
            return redirect(f"{reverse('admin-settings')}#incharge-settings")
        elif "restore_incharge" in request.POST:
            incharge_id = request.POST.get("incharge_id")
            inc_obj = get_object_or_404(SiteIncharge, pk=incharge_id)
            inc_obj.active = True
            inc_obj.save(update_fields=["active"])
            messages.success(request, f"Restored '{inc_obj.name}' as active for {inc_obj.site.name}.")
            return redirect(f"{reverse('admin-settings')}#incharge-settings")
        elif "permanent_delete_incharge" in request.POST:
            incharge_id = request.POST.get("incharge_id")
            inc_obj = get_object_or_404(SiteIncharge, pk=incharge_id)
            inc_name, inc_site = inc_obj.name, inc_obj.site.name
            inc_obj.delete()
            messages.success(request, f"Permanently deleted '{inc_name}' from {inc_site}.")
            return redirect(f"{reverse('admin-settings')}#incharge-settings")
        elif "add_map_site" in request.POST or "save_map_site" in request.POST:
            map_site_id = request.POST.get("map_site_id")
            instance = get_object_or_404(MapSite, pk=map_site_id) if map_site_id else None
            map_form = MapSiteForm(request.POST, instance=instance)
            if map_form.is_valid():
                site_obj = map_form.save()
                action_word = "Updated" if instance else "Added"
                messages.success(request, f"{action_word} '{site_obj.name}' ({site_obj.generation_mwh:.1f} MWp) on the 3D India Map.")
                return redirect("admin-settings")
            editing_map_site = instance
            for field_errors in map_form.errors.values():
                for err in field_errors:
                    messages.error(request, err)
        elif "delete_map_site" in request.POST:
            map_site_id = request.POST.get("map_site_id")
            site_obj = get_object_or_404(MapSite, pk=map_site_id)
            site_name = site_obj.name
            site_obj.delete()
            messages.success(request, f"Removed '{site_name}' from the 3D India Map.")
            return redirect("admin-settings")
        elif "add_stakeholder" in request.POST or "save_stakeholder" in request.POST:
            stakeholder_id = request.POST.get("stakeholder_id")
            st_instance = (
                get_object_or_404(StakeholderAccount.objects.select_related("user"), pk=stakeholder_id)
                if stakeholder_id
                else None
            )
            stakeholder_form = StakeholderAccountForm(request.POST, instance=st_instance)
            if stakeholder_form.is_valid():
                with transaction.atomic():
                    acc_obj = stakeholder_form.save()
                action_word = "Updated" if st_instance else "Created"
                messages.success(request, f"{action_word} portfolio account '{acc_obj.user.username}'.")
                return redirect(f"{reverse('admin-settings')}#stakeholder-settings")
            editing_stakeholder = st_instance
            for field_errors in stakeholder_form.errors.values():
                for err in field_errors:
                    messages.error(request, err)
        elif "delete_stakeholder" in request.POST:
            stakeholder_id = request.POST.get("stakeholder_id")
            acc_obj = get_object_or_404(StakeholderAccount.objects.select_related("user"), pk=stakeholder_id)
            acc_uname = acc_obj.user.username
            linked_user = acc_obj.user
            with transaction.atomic():
                acc_obj.delete()
                if not linked_user.is_staff and not hasattr(linked_user, "site_assignment"):
                    linked_user.delete()
            messages.success(request, f"Removed portfolio account '{acc_uname}'.")
            return redirect(f"{reverse('admin-settings')}#stakeholder-settings")
        elif "upload_gallery_photos" in request.POST:
            import base64

            gallery_site_id = request.POST.get("gallery_site")
            gallery_site = Site.objects.filter(pk=gallery_site_id).first() if gallery_site_id else None
            caption = (request.POST.get("gallery_caption") or "").strip()[:120]
            files = request.FILES.getlist("gallery_photos")
            if not gallery_site:
                messages.error(request, "Please select a site before uploading gallery photos.")
            elif not files:
                messages.error(request, "Please choose at least one image file to upload.")
            else:
                next_pos = (SiteGalleryPhoto.objects.filter(site=gallery_site).aggregate(Max("position"))["position__max"] or 0) + 1
                saved_count = 0
                skipped = []
                for f in files:
                    if f.size > 2 * 1024 * 1024:
                        skipped.append(f"{f.name} (> 2 MB)")
                        continue
                    raw = f.read()
                    mime = _detect_image_mime(raw)
                    if not mime:
                        skipped.append(f"{f.name} (invalid image)")
                        continue
                    data_uri = f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"
                    SiteGalleryPhoto.objects.create(
                        site=gallery_site,
                        caption=caption,
                        photo_data_uri=data_uri,
                        position=next_pos,
                    )
                    next_pos += 1
                    saved_count += 1
                if saved_count:
                    messages.success(request, f"Uploaded {saved_count} gallery photo(s) for {gallery_site.name}.")
                if skipped:
                    messages.warning(request, f"Skipped: {', '.join(skipped)}.")
                return redirect(f"{reverse('admin-settings')}#site-gallery-settings")
        elif "delete_gallery_photo" in request.POST:
            photo_id = request.POST.get("gallery_photo_id")
            photo_obj = get_object_or_404(SiteGalleryPhoto, pk=photo_id)
            site_label = photo_obj.site.name
            photo_obj.delete()
            messages.success(request, f"Removed gallery photo from {site_label}.")
            return redirect(f"{reverse('admin-settings')}#site-gallery-settings")
        elif "change_credentials" in request.POST:
            credential_form = AdminCredentialChangeForm(request.POST, user=target_admin)
            if credential_form.is_valid():
                new_username = credential_form.cleaned_data["new_username"]
                new_password = credential_form.cleaned_data.get("new_password")
                target_admin.username = new_username
                if new_password:
                    target_admin.set_password(new_password)
                target_admin.save()
                update_session_auth_hash(request, target_admin)
                messages.success(request, f"Admin credentials updated successfully! UserID is now '{new_username}'.")
                return redirect("admin-settings")

    daily_max_with_dgpr = settings_obj.points_per_checklist + settings_obj.points_per_dgpr
    map_sites = MapSite.objects.order_by("name")
    stakeholder_accounts = list(
        StakeholderAccount.objects.select_related("user").prefetch_related("sites").order_by("user__username")
    )
    site_incharges = list(
        SiteIncharge.objects.filter(active=True).select_related("site").order_by("site__name", "name")
    )
    inactive_incharges = list(
        SiteIncharge.objects.filter(active=False).select_related("site").order_by("site__name", "name")
    )
    incharge_counts = {}
    for inc in site_incharges:
        incharge_counts[inc.site_id] = incharge_counts.get(inc.site_id, 0) + 1
    for inc in site_incharges:
        inc.site_user_count = incharge_counts.get(inc.site_id, 0)

    matrix_templates = list(
        ChecklistTemplate.objects.filter(template_kind=ChecklistTemplate.TemplateKind.INVERTER_MATRIX)
        .prefetch_related("site_checklists__site")
        .order_by("name", "-version")
    )
    return render(request, "checklist/admin_settings.html", {
        "form": deadline_form,
        "reward_form": reward_form,
        "incharge_form": incharge_form,
        "editing_incharge": editing_incharge,
        "site_incharges": site_incharges,
        "inactive_incharges": inactive_incharges,
        "map_form": map_form,
        "editing_map_site": editing_map_site,
        "map_sites": map_sites,
        "stakeholder_form": stakeholder_form,
        "editing_stakeholder": editing_stakeholder,
        "stakeholder_accounts": stakeholder_accounts,
        "credential_form": credential_form,
        "target_admin": target_admin,
        "settings_obj": settings_obj,
        "daily_max_with_dgpr": daily_max_with_dgpr,
        "matrix_templates": matrix_templates,
        "gallery_sites": Site.objects.filter(active=True).order_by("name"),
        "gallery_photos": list(SiteGalleryPhoto.objects.select_related("site").order_by("site__name", "position", "-created_at")),
    })


def map_sites_json(request):
    sites = [
        {
            "id": s.id,
            "name": s.name,
            "state": s.state,
            "coordinates": [s.longitude, s.latitude],
            "generation_mwh": s.generation_mwh,
            "role": f"{s.generation_mwh:.1f} MWp DC Capacity",
        }
        for s in MapSite.objects.filter(active=True).order_by("name")
    ]
    return JsonResponse({"sites": sites})


def public_live_impact_json(request):
    """Public aggregate environmental impact endpoint using the stakeholder CEA/EPA formulas."""
    today = timezone.localdate()
    month_start = today.replace(day=1)
    active_gen_qs = DgprInverterGeneration.objects.filter(daily_record__site__active=True)

    totals = active_gen_qs.aggregate(
        lifetime_kwh=models.Sum("generation_kwh"),
        month_kwh=models.Sum(
            "generation_kwh",
            filter=Q(daily_record__date__gte=month_start, daily_record__date__lte=today),
        ),
        today_kwh=models.Sum("generation_kwh", filter=Q(daily_record__date=today)),
    )

    lifetime_impact = compute_cea_environmental_impact(totals["lifetime_kwh"] or 0.0)
    month_impact = compute_cea_environmental_impact(totals["month_kwh"] or 0.0)
    today_impact = compute_cea_environmental_impact(totals["today_kwh"] or 0.0)

    return JsonResponse({
        "ok": True,
        "brand": "Talf Solar Environmental Impact",
        "lifetime_impact": lifetime_impact,
        "month_impact": month_impact,
        "today_impact": today_impact,
        "formulas": {
            "co2_kg_per_kwh": CEA_CO2_KG_PER_KWH,
            "coal_kg_per_kwh": CEA_COAL_KG_PER_KWH,
            "epa_co2_kg_per_tree": EPA_CO2_KG_PER_TREE,
        },
        "updated_at": timezone.localtime().isoformat(),
    })


@login_required
@user_passes_test(is_admin)
def manage_permissions(request):
    now_local = timezone.localtime()
    today = now_local.date()
    cutoff_info = GlobalSettings.cutoff_summary(now=now_local)
    deadline = cutoff_info["deadline"]

    if request.method == "POST":
        form = MissedDatePermissionForm(request.POST)
        if form.is_valid():
            cleaned = form.cleaned_data
            site = cleaned["site"]
            target_kind = cleaned["permission_for"]
            active_until = compute_permission_active_until_date(now=now_local)
            note = (cleaned.get("note") or "").strip()
            selected_dates = cleaned.get("selected_dates") or []

            granted_labels = []
            with transaction.atomic():
                if target_kind in ("checklist", "both"):
                    cl_perm = ChecklistDatePermission.objects.create(
                        site=site,
                        allow_all_past=cleaned["allow_all_past"],
                        start_date=cleaned["start_date"],
                        end_date=cleaned["end_date"],
                        selected_dates=selected_dates,
                        active_until_date=active_until,
                        note=note,
                        granted_by=request.user,
                        granted_at=now_local,
                    )
                    granted_labels.append("Checklist")
                    scope_str = cl_perm.scope_display()
                if target_kind in ("dgpr", "both"):
                    dgpr_perm = DgprDatePermission.objects.create(
                        site=site,
                        allow_all_past=cleaned["allow_all_past"],
                        start_date=cleaned["start_date"],
                        end_date=cleaned["end_date"],
                        selected_dates=selected_dates,
                        active_until_date=active_until,
                        note=note,
                        granted_by=request.user,
                        granted_at=now_local,
                    )
                    granted_labels.append("DPGR")
                    scope_str = dgpr_perm.scope_display()

            messages.success(
                request,
                f"Granted {' & '.join(granted_labels)} missed/refill access for {site.name} ({scope_str}) until {active_until:%d %b %Y} {deadline:%H:%M} IST.",
            )
            return redirect("manage-permissions")
        else:
            for err_list in form.errors.values():
                for err in err_list:
                    messages.error(request, err)
    else:
        initial = {}
        pre_site = (request.GET.get("site") or "").strip()
        if pre_site.isdigit():
            initial["site"] = int(pre_site)
        pre_kind = (request.GET.get("for") or "").strip()
        if pre_kind in {"checklist", "dgpr", "both"}:
            initial["permission_for"] = pre_kind
        form = MissedDatePermissionForm(initial=initial)

    filter_site = (request.GET.get("filter_site") or "").strip()
    filter_module = (request.GET.get("filter_module") or "").strip()
    filter_status = (request.GET.get("filter_status") or "").strip()

    cl_qs = ChecklistDatePermission.objects.select_related("site", "granted_by").order_by("-granted_at")
    dgpr_qs = DgprDatePermission.objects.select_related("site", "granted_by").order_by("-granted_at")

    def _serialize_perm(perm, mod_key, mod_label):
        if perm.revoked_at is not None:
            st, st_label = "revoked", "Revoked"
        elif perm.is_active(now=now_local):
            st, st_label = "active", "Active"
        else:
            st, st_label = "expired", "Expired"
        return {
            "id": perm.id,
            "module": mod_key,
            "module_label": mod_label,
            "site": perm.site,
            "scope_display": perm.scope_display(),
            "active_until_date": perm.active_until_date,
            "note": perm.note,
            "granted_by": perm.granted_by,
            "granted_at": perm.granted_at,
            "revoked_at": perm.revoked_at,
            "status": st,
            "status_label": st_label,
        }

    all_records = (
        [_serialize_perm(p, "checklist", "Checklist") for p in cl_qs]
        + [_serialize_perm(p, "dgpr", "DPGR") for p in dgpr_qs]
    )
    all_records.sort(key=lambda item: item["granted_at"], reverse=True)
    active_grants = [r for r in all_records if r["status"] == "active"]

    filtered_records = [
        r for r in all_records
        if (not filter_site or str(r["site"].id) == filter_site)
        and (not filter_module or r["module"] == filter_module)
        and (not filter_status or r["status"] == filter_status)
    ]

    all_sites = list(Site.objects.order_by("name"))
    records_by_site = {}
    for rec in filtered_records:
        records_by_site.setdefault(rec["site"].id, []).append(rec)

    sitewise_records = []
    for s in all_sites:
        if filter_site and str(s.id) != filter_site:
            continue
        s_recs = records_by_site.get(s.id, [])
        if (filter_module or filter_status) and not s_recs:
            continue
        sitewise_records.append({
            "site": s,
            "records": s_recs,
            "total_count": len(s_recs),
            "active_count": sum(1 for r in s_recs if r["status"] == "active"),
            "checklist_count": sum(1 for r in s_recs if r["module"] == "checklist"),
            "dgpr_count": sum(1 for r in s_recs if r["module"] == "dgpr"),
        })

    return render(request, "checklist/manage_permissions.html", {
        "form": form,
        "active_grants": active_grants,
        "sitewise_records": sitewise_records,
        "all_sites": all_sites,
        "filter_site": filter_site,
        "filter_module": filter_module,
        "filter_status": filter_status,
        "total_records_count": len(filtered_records),
        "today": today,
        "deadline": deadline,
        "cutoff_info": cutoff_info,
    })


@login_required
@user_passes_test(is_admin)
def revoke_permission(request, module, permission_id):
    if request.method != "POST":
        return HttpResponseForbidden("Action must be submitted via POST.")
    if module == "checklist":
        perm = get_object_or_404(ChecklistDatePermission, pk=permission_id)
        label = "Checklist"
    elif module == "dgpr":
        perm = get_object_or_404(DgprDatePermission, pk=permission_id)
        label = "DPGR"
    else:
        return HttpResponseForbidden("Invalid permission module.")
    perm.revoked_at = timezone.now()
    perm.save(update_fields=["revoked_at"])
    messages.info(request, f"Revoked {label} missed/refill permission for {perm.site.name}.")
    return redirect("manage-permissions")


@login_required
@user_passes_test(is_admin)
def manage_users(request):
    if request.method == "POST":
        form = UserProvisionForm(request.POST)
        if form.is_valid():
            with transaction.atomic():
                user = form.save()
                UserSite.objects.create(user=user, site=form.cleaned_data["site"])
            messages.success(request, f"User {user.username} was created and assigned to {form.cleaned_data['site']}.")
            return redirect("manage-users")
    else:
        form = UserProvisionForm()
    users = (
        User.objects.filter(is_staff=False, stakeholder_account__isnull=True)
        .select_related("site_assignment__site")
        .annotate(submission_count=Count("checklist_submissions"))
        .order_by("username")
    )

    today = timezone.localdate()
    raw_month = (request.GET.get("reward_month") or "").strip()
    try:
        reward_anchor = datetime.strptime(raw_month, "%Y-%m").date().replace(day=1) if raw_month else today.replace(day=1)
    except ValueError:
        reward_anchor = today.replace(day=1)
    r_year, r_month = reward_anchor.year, reward_anchor.month
    reward_month_str = reward_anchor.strftime("%Y-%m")

    settings_obj = GlobalSettings.get_solo()
    active_sites = list(Site.objects.filter(active=True).select_related("user_assignment__user").order_by("name"))
    reward_rows = []
    eligible_count = 0
    given_count = 0
    for s in active_sites:
        eval_res = evaluate_site_monthly_rewards(s, r_year, r_month, settings_obj=settings_obj, today=today)
        assigned_user = getattr(getattr(s, "user_assignment", None), "user", None)
        eval_res["assigned_user"] = assigned_user
        if eval_res["eligible"]:
            eligible_count += 1
        if eval_res["reward_given"]:
            given_count += 1
        reward_rows.append(eval_res)

    return render(request, "checklist/manage_users.html", {
        "form": form,
        "users": users,
        "reward_rows": reward_rows,
        "reward_month_str": reward_month_str,
        "reward_month_label": reward_anchor.strftime("%B %Y"),
        "reward_year": r_year,
        "reward_month": r_month,
        "reward_settings": settings_obj,
        "eligible_count": eligible_count,
        "given_count": given_count,
    })


@login_required
@user_passes_test(is_admin)
def toggle_monthly_reward(request):
    if request.method != "POST":
        return HttpResponseForbidden("Action must be submitted via POST.")
    site = get_object_or_404(Site, pk=request.POST.get("site_id"))
    raw_month = (request.POST.get("reward_month") or "").strip()
    today = timezone.localdate()
    try:
        anchor = datetime.strptime(raw_month, "%Y-%m").date() if raw_month else today
    except ValueError:
        anchor = today
    y, m = anchor.year, anchor.month
    month_str = f"{y:04d}-{m:02d}"

    settings_obj = GlobalSettings.get_solo()
    eval_res = evaluate_site_monthly_rewards(site, y, m, settings_obj=settings_obj, today=today)
    assigned_user = getattr(getattr(site, "user_assignment", None), "user", None)

    record, _ = MonthlyRewardRecord.objects.get_or_create(
        site=site,
        year=y,
        month=m,
        defaults={"user": assigned_user},
    )
    action = (request.POST.get("action") or "toggle").strip()
    note = (request.POST.get("note") or "").strip()[:250]
    if action == "revoke" or (action == "toggle" and record.reward_given):
        record.reward_given = False
        record.marked_by = None
        record.marked_at = None
        if note:
            record.note = note
        record.save()
        messages.info(request, f"Marked reward for {site.name} ({month_str}) as pending.")
    else:
        record.user = assigned_user
        record.reward_given = True
        record.reward_tier = "Eligible" if eval_res["eligible"] else (record.reward_tier or "Manual")
        record.reward_label = eval_res["reward_name"] or record.reward_label or settings_obj.silver_reward_name
        if note:
            record.note = note
        record.marked_by = request.user
        record.marked_at = timezone.now()
        record.save()
        messages.success(request, f"Marked reward as given for {site.name} ({month_str})!")
    return redirect(f"{reverse('manage-users')}?reward_month={month_str}#manage-rewards")


@login_required
@user_passes_test(is_admin)
def edit_user(request, user_id):
    user = get_object_or_404(User.objects.filter(is_staff=False), pk=user_id)
    if request.method == "POST":
        form = UserEditForm(request.POST, instance=user)
        if form.is_valid():
            with transaction.atomic():
                form.save()
                site = form.cleaned_data.get("site")
                assignment = UserSite.objects.filter(user=user).first()
                if site:
                    if assignment:
                        assignment.site = site
                        assignment.save(update_fields=["site"])
                    else:
                        UserSite.objects.create(user=user, site=site)
                elif assignment:
                    assignment.delete()
            messages.success(request, f"User {user.username} was updated.")
            return redirect("manage-users")
    else:
        form = UserEditForm(instance=user)
    return render(request, "checklist/edit_user.html", {"form": form, "managed_user": user})


@login_required
@user_passes_test(is_admin)
def delete_user(request, user_id):
    if request.method != "POST":
        return HttpResponseForbidden("Action must be submitted via POST.")
    user = get_object_or_404(User.objects.filter(is_staff=False), pk=user_id)
    if user.pk == request.user.pk:
        raise PermissionDenied
    sub_count = Submission.objects.filter(submitted_by=user).count()
    if sub_count > 0:
        messages.error(
            request,
            f"Cannot delete '{user.username}' because they have {sub_count} recorded checklist submission(s). Mark them Inactive and unassign their site instead.",
        )
        return redirect("manage-users")
    username = user.username
    try:
        with transaction.atomic():
            user.delete()
    except ProtectedError:
        messages.error(
            request,
            f"Cannot delete '{username}' because existing records reference this account. Mark them Inactive instead.",
        )
        return redirect("manage-users")
    messages.success(request, f"User '{username}' was deleted.")
    return redirect("manage-users")


@login_required
@user_passes_test(is_admin)
def manage_sites(request):
    if request.method == "POST":
        form = SiteForm(request.POST)
        if form.is_valid():
            site = form.save()
            messages.success(request, "Site saved.")
            return redirect("manage-sites")
    else:
        form = SiteForm()
    today = timezone.localdate()
    sites = list(
        Site.objects.prefetch_related("user_assignment__user", "equipment", "checklists__template", "dgpr_inverters")
        .order_by("name")
    )
    today_sub_counts = {
        row["site_id"]: row["cnt"]
        for row in Submission.objects.filter(checklist_date=today).values("site_id").annotate(cnt=Count("id"))
    }
    today_dgpr_ids = set(DgprDailyRecord.objects.filter(date=today).values_list("site_id", flat=True))
    site_cards = []
    for s in sites:
        active_invs = [inv for inv in s.dgpr_inverters.all() if inv.is_active]
        active_checklists = [sc for sc in s.checklists.all() if sc.active]
        site_cards.append({
            "site": s,
            "inverter_count": len(active_invs),
            "dc_kwp": round(sum(inv.dc_capacity for inv in active_invs), 1),
            "checklist_count": len(active_checklists),
            "today_subs": today_sub_counts.get(s.id, 0),
            "today_dgpr": s.id in today_dgpr_ids,
        })
    return render(request, "checklist/manage_sites.html", {
        "form": form,
        "sites": sites,
        "site_cards": site_cards,
    })


@login_required
@user_passes_test(is_admin)
def delete_site(request, site_id):
    if request.method != "POST":
        return HttpResponseForbidden("Action must be submitted via POST.")
    site = get_object_or_404(Site, pk=site_id)
    sub_count = Submission.objects.filter(site=site).count()
    if sub_count > 0:
        messages.error(
            request,
            f"Cannot delete '{site.name}' because it has {sub_count} recorded checklist submission(s). Delete those submissions in History first or mark the site Inactive.",
        )
        return redirect("manage-sites")
    site_name = site.name
    try:
        with transaction.atomic():
            site.delete()
    except ProtectedError:
        messages.error(
            request,
            f"Cannot delete '{site_name}' because existing records reference this site. Mark it Inactive instead.",
        )
        return redirect("manage-sites")
    messages.success(request, f"Site '{site_name}' was deleted.")
    return redirect("manage-sites")


@login_required
@user_passes_test(is_admin)
def edit_site(request, site_id):
    site = get_object_or_404(Site.objects.prefetch_related("equipment", "user_assignment__user", "checklists__template"), pk=site_id)
    if request.method == "POST":
        form = SiteForm(request.POST, instance=site)
        if form.is_valid():
            form.save()
            messages.success(request, "Site details updated.")
            return redirect("edit-site", site_id=site.pk)
    else:
        form = SiteForm(instance=site)
    equipment_form = EquipmentForm()
    checklist_assign_form = SiteChecklistAssignForm(site=site)
    site_checklists = list(site.checklists.select_related("template").order_by("position", "template__name"))
    grouped_map = {}
    for sc in site_checklists:
        cat = sc.resolved_category()
        grouped_map.setdefault(cat, []).append(sc)
    grouped_site_checklists = [
        {"category": cat, "items": grouped_map[cat]}
        for cat in sorted(grouped_map.keys(), key=lambda c: (CATEGORY_ORDER.get(c, 99), c.lower()))
    ]
    return render(request, "checklist/edit_site.html", {
        "site": site,
        "form": form,
        "equipment_form": equipment_form,
        "checklist_assign_form": checklist_assign_form,
        "site_checklists": site_checklists,
        "grouped_site_checklists": grouped_site_checklists,
        "category_choices": CATEGORY_CHOICES,
    })


@login_required
@user_passes_test(is_admin)
def add_site_equipment(request, site_id):
    if request.method != "POST":
        return HttpResponseForbidden("Equipment changes must be submitted.")
    site = get_object_or_404(Site, pk=site_id)
    form = EquipmentForm(request.POST)
    if form.is_valid():
        equipment = form.save(commit=False)
        equipment.site = site
        try:
            equipment.save()
            messages.success(request, "Equipment added to the site.")
        except IntegrityError:
            messages.error(request, "That equipment is already listed for this site.")
    return redirect("edit-site", site_id=site.pk)


@login_required
@user_passes_test(is_admin)
def remove_site_equipment(request, site_id, equipment_id):
    if request.method != "POST":
        return HttpResponseForbidden("Equipment changes must be submitted.")
    equipment = get_object_or_404(SiteEquipment, pk=equipment_id, site_id=site_id)
    equipment.delete()
    messages.success(request, "Equipment removed from the site.")
    return redirect("edit-site", site_id=site_id)


@login_required
@user_passes_test(is_admin)
def assign_site_checklist(request, site_id):
    if request.method != "POST":
        return HttpResponseForbidden("Checklist assignment must be submitted.")
    site = get_object_or_404(Site, pk=site_id)
    form = SiteChecklistAssignForm(request.POST, site=site)
    if form.is_valid():
        sc = form.save(commit=False)
        sc.site = site
        try:
            sc.save()
            messages.success(request, f"Assigned '{sc.template.name}' to {site.name}.")
        except IntegrityError:
            messages.error(request, "That checklist is already assigned to this site.")
    else:
        for error in form.errors.values():
            messages.error(request, error.as_text())
    return redirect("edit-site", site_id=site.pk)


@login_required
@user_passes_test(is_admin)
def update_site_checklist_category(request, site_id, site_checklist_id):
    if request.method != "POST":
        return HttpResponseForbidden("Checklist changes must be submitted.")
    sc = get_object_or_404(SiteChecklist, pk=site_checklist_id, site_id=site_id)
    new_cat = request.POST.get("category", "").strip()[:60]
    sc.category = new_cat
    sc.save(update_fields=["category"])
    messages.success(request, f"Updated group for '{sc.template.name}' to '{sc.resolved_category()}'.")
    return redirect("edit-site", site_id=site_id)


@login_required
@user_passes_test(is_admin)
def remove_site_checklist(request, site_id, site_checklist_id):
    if request.method != "POST":
        return HttpResponseForbidden("Checklist changes must be submitted.")
    sc = get_object_or_404(SiteChecklist, pk=site_checklist_id, site_id=site_id)
    name = sc.template.name
    sc.delete()
    messages.success(request, f"Removed '{name}' from {sc.site.name}.")
    return redirect("edit-site", site_id=site_id)


def _sibling_name_for_index(base_name, index):
    """Return 'Inverter 1'..'Inverter N' when no number suffix exists, or increment trailing digits."""
    clean = (base_name or "").strip()
    m = re.search(r"(\d+)$", clean)
    if m:
        prefix = clean[: m.start(1)]
        num_str = m.group(1)
        new_num = int(num_str) + (index - 1)
        if len(num_str) > 1 and num_str.startswith("0"):
            return f"{prefix}{str(new_num).zfill(len(num_str))}"
        return f"{prefix}{new_num}"
    return f"{clean} {index}"


def _clone_sibling_checklists_on_upload(base_template, template_name, sibling_count, chosen_category=""):
    """
    Create (sibling_count - 1) numbered sibling ChecklistTemplate copies sharing
    all checkpoints and category of base_template. Returns [base_template, ...].
    """
    resolved_cat = (chosen_category or "").strip() or base_template.resolved_category()
    if sibling_count <= 1:
        if chosen_category:
            base_template.category = chosen_category
            base_template.save(update_fields=["category"])
        return [base_template], resolved_cat

    src_items = list(base_template.items.filter(active=True).order_by("position", "checkpoint_no"))
    with transaction.atomic():
        first_name = _sibling_name_for_index(template_name, 1)
        update_fields = []
        if first_name != base_template.name:
            next_v = (
                ChecklistTemplate.objects.filter(name=first_name)
                .exclude(pk=base_template.pk)
                .aggregate(models.Max("version"))["version__max"]
                or 0
            ) + 1
            base_template.name = first_name
            base_template.version = next_v
            update_fields.extend(["name", "version"])
        if base_template.category != resolved_cat:
            base_template.category = resolved_cat
            update_fields.append("category")
        if update_fields:
            base_template.save(update_fields=update_fields)

        created = [base_template]
        equip_base = (base_template.equipment_name or "").strip()
        equip_has_num = bool(equip_base and re.search(r"\d+$", equip_base))

        for idx in range(2, sibling_count + 1):
            sib_name = _sibling_name_for_index(template_name, idx)
            next_v = (
                ChecklistTemplate.objects.filter(name=sib_name)
                .aggregate(models.Max("version"))["version__max"]
                or 0
            ) + 1
            sib_equip = _sibling_name_for_index(equip_base, idx) if equip_has_num else equip_base
            sib = ChecklistTemplate.objects.create(
                name=sib_name,
                category=resolved_cat,
                document_number=base_template.document_number,
                company=base_template.company,
                equipment_name=sib_equip,
                version=next_v,
                active=True,
            )
            if src_items:
                ChecklistItem.objects.bulk_create([
                    ChecklistItem(
                        template=sib,
                        section=it.section,
                        checkpoint_no=it.checkpoint_no,
                        description=it.description,
                        standard=it.standard,
                        method=it.method,
                        frequency=it.frequency,
                        answer_type=it.answer_type,
                        choices=it.choices,
                        unit=it.unit,
                        required=it.required,
                        position=it.position,
                    )
                    for it in src_items
                ])
            created.append(sib)
        return created, resolved_cat


def _replaceable_templates_queryset():
    return (
        ChecklistTemplate.objects.filter(superseded_by__isnull=True)
        .exclude(template_kind=ChecklistTemplate.TemplateKind.HEALTHINESS)
        .prefetch_related("site_checklists__site")
        .order_by("name", "-version")
    )


@login_required
@user_passes_test(is_admin)
def manage_checklists(request):
    if request.GET.get("replaceable") == "1":
        rt_qs = _replaceable_templates_queryset()
        return JsonResponse({
            "templates": [
                {
                    "id": rt.id,
                    "name": rt.name,
                    "version": rt.version,
                    "sites": [sc.site.name for sc in rt.site_checklists.all() if sc.active],
                }
                for rt in rt_qs
            ]
        })

    selected_site = (request.GET.get("site") or request.POST.get("site_filter") or "").strip()
    filter_sites = list(
        Site.objects.filter(Q(active=True) | Q(checklists__isnull=False))
        .annotate(assigned_count=Count("checklists", distinct=True))
        .distinct()
        .order_by("name")
    )

    selected_site_obj = None
    if selected_site and selected_site not in {"unassigned", "all"}:
        try:
            selected_site_id = int(selected_site)
        except ValueError:
            selected_site = ""
        else:
            selected_site_obj = next((s for s in filter_sites if s.id == selected_site_id), None)
            if selected_site_obj is None:
                selected_site = ""

    initial_sites = [selected_site_obj.pk] if (selected_site_obj and selected_site_obj.active) else []
    initial = {"assign_to_sites": initial_sites} if initial_sites else {}
    form = ChecklistUploadForm(initial=initial)
    matrix_form = InverterMatrixUploadForm(initial=initial)

    if request.method == "POST":
        upload_mode = (request.POST.get("upload_mode") or "standard").strip()
        if upload_mode == "inverter_matrix":
            matrix_form = InverterMatrixUploadForm(request.POST, request.FILES)
            if matrix_form.is_valid():
                m_name = matrix_form.cleaned_data["template_name"].strip()
                upload_file = matrix_form.cleaned_data["file"]
                create_healthiness = bool(matrix_form.cleaned_data.get("create_healthiness", True))
                sites_to_assign = list(matrix_form.cleaned_data.get("assign_to_sites") or [])
                try:
                    parsed = parse_inverter_matrix_workbook(upload_file)
                    matrix_tmpl, health_tmpl = create_inverter_matrix_templates(
                        parsed, m_name, sites=sites_to_assign, create_healthiness=create_healthiness
                    )
                    replace_ids = request.POST.getlist("replace_template_ids")
                    replaced_names = (
                        replace_previous_checklists(
                            matrix_tmpl, replace_ids, new_healthiness_tmpl=health_tmpl
                        )
                        if replace_ids
                        else []
                    )
                    inv_cnt = len(parsed["inverters"])
                    tot_pvs = sum(len(inv["rows"]) for inv in parsed["inverters"])
                    spare_cnt = sum(1 for inv in parsed["inverters"] for r in inv["rows"] if r["is_spare"])
                    health_note = f" + prerequisite '{health_tmpl.name}'" if health_tmpl else ""
                    replace_note = (
                        f" Replaced {len(replaced_names)} previous checklist(s) ({', '.join(replaced_names)}) while preserving all saved DB history."
                        if replaced_names
                        else ""
                    )
                    messages.success(
                        request,
                        f"Inverter Matrix '{matrix_tmpl.name}' uploaded ({inv_cnt} inverters, {tot_pvs} PV rows, {spare_cnt} auto-marked Spare{health_note}).{replace_note}",
                        extra_tags="upload-popup",
                    )
                    return redirect(_edit_checklist_url(matrix_tmpl.pk, selected_site or (str(sites_to_assign[0].pk) if sites_to_assign else "")))
                except Exception as exc:
                    messages.error(request, f"Error processing Inverter workbook: {exc}", extra_tags="upload-popup")
            else:
                for field_errors in matrix_form.errors.values():
                    for err in field_errors:
                        messages.error(request, err, extra_tags="upload-popup")
        else:
            form = ChecklistUploadForm(request.POST, request.FILES)
            if form.is_valid():
                template_name = form.cleaned_data["template_name"].strip()
                upload_file = form.cleaned_data["file"]
                file_name = upload_file.name.lower()
                try:
                    if file_name.endswith((".xlsx", ".xls", ".xlx", ".xlsm", ".xlsb", ".xltx", ".xltm", ".ods")):
                        template, count = import_uploaded_excel(upload_file, template_name)
                    elif file_name.endswith((".csv", ".tsv")):
                        template, count = import_uploaded_csv(upload_file, template_name)
                    elif file_name.endswith(".pdf"):
                        template, count = import_uploaded_pdf(upload_file, template_name)
                    else:
                        messages.error(request, "Unsupported file format. Please upload .xlsx, .xls, .xlx, .csv, or .pdf.", extra_tags="upload-popup")
                        return redirect("manage-checklists")

                    chosen_category = (form.cleaned_data.get("category") or "").strip()
                    sibling_count = form.cleaned_data.get("sibling_count") or 1
                    created_templates, resolved_cat = _clone_sibling_checklists_on_upload(
                        template, template_name, sibling_count, chosen_category=chosen_category
                    )

                    # If sites were selected, assign all created checklists cleanly
                    sites_to_assign = list(form.cleaned_data.get("assign_to_sites") or [])
                    if sites_to_assign:
                        for s in sites_to_assign:
                            next_pos = (s.checklists.aggregate(models.Max("position"))["position__max"] or 0) + 1
                            for created_tmpl in created_templates:
                                SiteChecklist.objects.get_or_create(
                                    site=s,
                                    template=created_tmpl,
                                    defaults={"position": next_pos, "active": True},
                                )
                                next_pos += 1

                    if len(created_templates) > 1:
                        names_list = ", ".join(t.name for t in created_templates)
                        messages.success(
                            request,
                            f"Created {len(created_templates)} {resolved_cat} sibling checklists ({names_list}) with {count} checkpoints each.",
                            extra_tags="upload-popup",
                        )
                        redirect_site = selected_site or (str(sites_to_assign[0].pk) if sites_to_assign else "all")
                        return redirect(_manage_checklists_url(redirect_site))

                    messages.success(request, f"Checklist '{template.name}' (v{template.version}) uploaded with {count} checkpoints.", extra_tags="upload-popup")
                    return redirect("preview-checklist-template", template_id=template.id)
                except Exception as e:
                    messages.error(request, f"Error processing file: {e}", extra_tags="upload-popup")
                    return redirect("manage-checklists")
            else:
                for field_errors in form.errors.values():
                    for err in field_errors:
                        messages.error(request, err, extra_tags="upload-popup")

    templates = []
    if selected_site_obj is not None:
        site_links = list(
            SiteChecklist.objects.filter(site=selected_site_obj)
            .select_related("template")
            .prefetch_related("template__items", "template__site_checklists__site")
            .order_by("position", "template__name", "-template__version")
        )
        for sc in site_links:
            tmpl = sc.template
            tmpl.current_site_checklist = sc
            templates.append(tmpl)
    elif selected_site == "unassigned":
        templates = list(
            ChecklistTemplate.objects.filter(site_checklists__isnull=True)
            .prefetch_related("items", "site_checklists__site")
            .order_by("name", "-version")
        )
    elif selected_site == "all":
        templates = list(
            ChecklistTemplate.objects.prefetch_related("items", "site_checklists__site")
            .order_by("name", "-version")
        )

    return render(request, "checklist/manage_checklists.html", {
        "form": form,
        "matrix_form": matrix_form,
        "templates": templates,
        "filter_sites": filter_sites,
        "selected_site": selected_site,
        "selected_site_obj": selected_site_obj,
        "total_templates_count": ChecklistTemplate.objects.count(),
    })


def _manage_checklists_url(site_filter=""):
    base = reverse("manage-checklists")
    return f"{base}?site={site_filter}" if site_filter else base


def _edit_checklist_url(template_id, site_filter=""):
    base = reverse("edit-checklist-template", kwargs={"template_id": template_id})
    return f"{base}?site={site_filter}" if site_filter else base


def _edit_diff_session_key(template_id):
    return f"checklist_edit_diff_{template_id}"


def _resolve_similar_category_context(template, site_checklists, selected_site):
    """Return (target_site, source_category, sibling_site_checklists) for same-category propagation."""
    target_sc = None
    target_site = None
    if selected_site:
        for sc in site_checklists:
            if str(sc.site_id) == selected_site:
                target_sc = sc
                target_site = sc.site
                break
        if target_site is None and selected_site.isdigit():
            target_site = Site.objects.filter(pk=int(selected_site)).first()
    elif len(site_checklists) == 1:
        target_sc = site_checklists[0]
        target_site = target_sc.site

    if target_site is None:
        return None, template.resolved_category(), []

    source_category = target_sc.resolved_category() if target_sc else template.resolved_category()
    others = (
        SiteChecklist.objects.filter(site=target_site, active=True, template__active=True)
        .exclude(template=template)
        .select_related("template")
        .order_by("position", "template__name")
    )
    siblings = [sc for sc in others if sc.resolved_category() == source_category]
    return target_site, source_category, siblings


def _serialize_item_snapshot(item):
    return {
        "position": item.position,
        "checkpoint_no": item.checkpoint_no,
        "section": item.section,
        "description": item.description,
        "standard": item.standard,
        "method": item.method,
        "frequency": item.frequency,
        "answer_type": item.answer_type,
        "choices": item.choices,
        "unit": item.unit,
        "required": item.required,
    }


def _record_diff_in_session(request, template_id, diff_patch):
    """Merge diff_patch (item_updates, added_items, deleted_items, template_fields) into session."""
    key = _edit_diff_session_key(template_id)
    existing = request.session.get(key) or {}
    merged = {
        "template_fields": {**(existing.get("template_fields") or {}), **(diff_patch.get("template_fields") or {})},
        "item_updates": list(existing.get("item_updates") or []) + list(diff_patch.get("item_updates") or []),
        "added_items": list(existing.get("added_items") or []) + list(diff_patch.get("added_items") or []),
        "deleted_items": list(existing.get("deleted_items") or []) + list(diff_patch.get("deleted_items") or []),
    }
    has_any = any(merged.values())
    if has_any:
        request.session[key] = merged
        request.session.modified = True
    return merged


def _summarize_diff(diff):
    if not diff:
        return ""
    parts = []
    n_upd = len(diff.get("item_updates") or [])
    n_add = len(diff.get("added_items") or [])
    n_del = len(diff.get("deleted_items") or [])
    t_cnt = len(diff.get("template_fields") or {})
    if n_upd:
        parts.append(f"{n_upd} checkpoint edit{'s' if n_upd != 1 else ''}")
    if n_add:
        parts.append(f"{n_add} added checkpoint{'s' if n_add != 1 else ''}")
    if n_del:
        parts.append(f"{n_del} removed checkpoint{'s' if n_del != 1 else ''}")
    if t_cnt:
        parts.append("checklist details updated")
    return ", ".join(parts)


def _apply_diff_to_sibling_templates(diff, sibling_templates):
    """Apply saved/current change-set (item edits, additions, deletions, metadata) to sibling templates."""
    applied_names = []
    skipped_notes = []
    if not diff or not sibling_templates:
        return applied_names, skipped_notes

    tpl_fields = diff.get("template_fields") or {}
    item_updates = diff.get("item_updates") or []
    added_items = diff.get("added_items") or []
    deleted_items = diff.get("deleted_items") or []

    def _norm_desc(txt):
        return " ".join((txt or "").strip().lower().split())

    with transaction.atomic():
        for sib in sibling_templates:
            touched = False
            if tpl_fields:
                update_cols = []
                for fld in ("category", "company", "active"):
                    if fld in tpl_fields:
                        setattr(sib, fld, tpl_fields[fld])
                        update_cols.append(fld)
                if update_cols:
                    sib.save(update_fields=update_cols)
                    touched = True

            sib_items = list(sib.items.order_by("position", "checkpoint_no"))
            by_cp = {it.checkpoint_no: it for it in sib_items}
            by_desc = {_norm_desc(it.description): it for it in sib_items if _norm_desc(it.description)}

            # 1. Item field updates (match by old CP # or normalized description)
            pending_updates = {}
            cp_changes = {}
            for upd in item_updates:
                match_cp = upd.get("match_cp")
                match_desc = _norm_desc(upd.get("match_desc"))
                target_item = by_cp.get(match_cp)
                if target_item is None or (match_desc and _norm_desc(target_item.description) != match_desc):
                    alt = by_desc.get(match_desc)
                    if alt is not None:
                        target_item = alt
                if target_item is None:
                    continue
                changes = upd.get("changes") or {}
                if not changes:
                    continue
                for fld, val in changes.items():
                    if fld == "checkpoint_no":
                        cp_changes[target_item.id] = val
                    else:
                        setattr(target_item, fld, val)
                pending_updates[target_item.id] = target_item

            if cp_changes:
                max_existing = max((it.checkpoint_no for it in sib_items), default=0)
                max_new = max(cp_changes.values(), default=0)
                temp_base = max(max_existing, max_new) + 10000
                swap_objs = [it for it in sib_items if it.id in cp_changes and it.checkpoint_no != cp_changes[it.id]]
                if swap_objs:
                    for idx, it in enumerate(swap_objs, start=1):
                        it.checkpoint_no = temp_base + idx
                    ChecklistItem.objects.bulk_update(swap_objs, ["checkpoint_no"])
                for it in sib_items:
                    if it.id in cp_changes:
                        it.checkpoint_no = cp_changes[it.id]
                        pending_updates[it.id] = it

            if pending_updates:
                ChecklistItem.objects.bulk_update(
                    list(pending_updates.values()),
                    [
                        "position",
                        "checkpoint_no",
                        "section",
                        "description",
                        "standard",
                        "method",
                        "frequency",
                        "answer_type",
                        "choices",
                        "unit",
                        "required",
                    ],
                )
                touched = True

            # Refresh sibling items map after updates before adds/deletes
            sib_items = list(sib.items.order_by("position", "checkpoint_no"))
            by_cp = {it.checkpoint_no: it for it in sib_items}
            by_desc = {_norm_desc(it.description): it for it in sib_items if _norm_desc(it.description)}

            # 2. Added checkpoints
            for add_data in added_items:
                desc_key = _norm_desc(add_data.get("description"))
                existing = by_desc.get(desc_key)
                if existing is not None:
                    for fld in ("position", "section", "standard", "method", "frequency", "answer_type", "choices", "unit", "required"):
                        if fld in add_data:
                            setattr(existing, fld, add_data[fld])
                    existing.save()
                    touched = True
                else:
                    desired_cp = add_data.get("checkpoint_no") or 1
                    if desired_cp in by_cp:
                        desired_cp = max(by_cp.keys(), default=0) + 1
                    new_it = ChecklistItem.objects.create(
                        template=sib,
                        checkpoint_no=desired_cp,
                        position=add_data.get("position", desired_cp),
                        section=add_data.get("section", ""),
                        description=add_data.get("description", "Checkpoint"),
                        standard=add_data.get("standard", ""),
                        method=add_data.get("method", ""),
                        frequency=add_data.get("frequency", "Daily"),
                        answer_type=add_data.get("answer_type", ChecklistItem.AnswerType.TEXT),
                        choices=add_data.get("choices", ""),
                        unit=add_data.get("unit", ""),
                        required=bool(add_data.get("required", True)),
                    )
                    by_cp[new_it.checkpoint_no] = new_it
                    if desc_key:
                        by_desc[desc_key] = new_it
                    touched = True

            # 3. Deleted checkpoints (only delete if not in use by submitted answers)
            for del_info in deleted_items:
                del_cp = del_info.get("checkpoint_no")
                del_desc = _norm_desc(del_info.get("description"))
                target_item = by_desc.get(del_desc) or by_cp.get(del_cp)
                if target_item is None:
                    continue
                if Answer.objects.filter(item=target_item).exists():
                    skipped_notes.append(f"Skipped deleting #{target_item.checkpoint_no} on '{sib.name}' (already has operator answers).")
                    continue
                target_item.delete()
                touched = True

            if touched:
                applied_names.append(sib.name)

    return applied_names, skipped_notes


def _edit_inverter_matrix_template(request, template, selected_site):
    """Admin editor for Inverter Matrix templates: add/remove inverters & PVs and toggle Spare."""
    site_checklists = list(template.site_checklists.select_related("site").order_by("site__name"))
    assigned_site_ids = {sc.site_id for sc in site_checklists}
    unassigned_sites = list(
        Site.objects.filter(active=True).exclude(pk__in=assigned_site_ids).order_by("name")
    )
    spec = template.matrix_spec or {}
    health_id = spec.get("healthiness_template_id")
    healthiness_template = ChecklistTemplate.objects.filter(pk=health_id).first() if health_id else None

    if request.method == "POST":
        new_name = (request.POST.get("template_name") or "").strip()[:160]
        if new_name:
            template.name = new_name
        template.active = request.POST.get("template_active") == "on"

        # Update site assignment sequence / active status
        for sc in site_checklists:
            pos_raw = (request.POST.get(f"sc_position_{sc.id}", str(sc.position)) or "0").strip()
            active_raw = request.POST.get(f"sc_active_{sc.id}") == "on"
            try:
                pos_val = max(0, int(pos_raw))
            except ValueError:
                pos_val = sc.position
            sc.position = pos_val
            sc.active = active_raw
            sc.save(update_fields=["position", "active"])

        add_site_id = (request.POST.get("add_site_id") or "").strip()
        if add_site_id.isdigit():
            add_site = Site.objects.filter(pk=int(add_site_id), active=True).first()
            if add_site:
                next_pos = (add_site.checklists.aggregate(models.Max("position"))["position__max"] or 0) + 1
                if healthiness_template is not None:
                    SiteChecklist.objects.get_or_create(
                        site=add_site,
                        template=healthiness_template,
                        defaults={"category": "Inverters", "position": next_pos, "active": True},
                    )
                    next_pos += 1
                SiteChecklist.objects.get_or_create(
                    site=add_site,
                    template=template,
                    defaults={"category": "Inverters", "position": next_pos, "active": True},
                )

        raw_payload = request.POST.get("matrix_payload", "")
        try:
            payload = json.loads(raw_payload)
            if not isinstance(payload, dict):
                raise ValueError("Invalid matrix payload.")
            sync_inverter_matrix_template(template, payload)
            replace_ids = request.POST.getlist("replace_template_ids")
            replaced_names = (
                replace_previous_checklists(
                    template, replace_ids, new_healthiness_tmpl=healthiness_template
                )
                if replace_ids
                else []
            )
            replace_note = (
                f" Replaced {', '.join(replaced_names)} while keeping all historical submissions in the database."
                if replaced_names
                else ""
            )
            messages.success(request, f"Saved Inverter Matrix settings for '{template.name}'.{replace_note}")
            return redirect(_edit_checklist_url(template.pk, selected_site))
        except Exception as exc:
            messages.error(request, f"Could not save Inverter Matrix: {exc}")

    replaceable_qs = (
        ChecklistTemplate.objects.filter(superseded_by__isnull=True)
        .exclude(pk=template.pk)
        .exclude(template_kind=ChecklistTemplate.TemplateKind.HEALTHINESS)
        .prefetch_related("site_checklists__site")
        .order_by("name", "-version")
    )
    if healthiness_template is not None:
        replaceable_qs = replaceable_qs.exclude(pk=healthiness_template.pk)

    return render(request, "checklist/edit_inverter_matrix.html", {
        "template": template,
        "matrix_spec_data": template.matrix_spec or {"inverters": []},
        "healthiness_template": healthiness_template,
        "site_checklists": site_checklists,
        "unassigned_sites": unassigned_sites,
        "replaceable_templates": list(replaceable_qs),
        "selected_site": selected_site,
    })


@login_required
@user_passes_test(is_admin)
def edit_checklist_template(request, template_id):
    template = get_object_or_404(
        ChecklistTemplate.objects.prefetch_related("items", "site_checklists__site"),
        pk=template_id,
    )
    selected_site = (request.GET.get("site") or request.POST.get("site") or "").strip()
    if template.template_kind == ChecklistTemplate.TemplateKind.INVERTER_MATRIX:
        return _edit_inverter_matrix_template(request, template, selected_site)
    items = list(template.items.filter(active=True).order_by("position", "checkpoint_no"))
    site_checklists = list(template.site_checklists.select_related("site").order_by("site__name"))
    answered_item_ids = set(
        Answer.objects.filter(item__template=template).values_list("item_id", flat=True)
    )
    assigned_site_ids = {sc.site_id for sc in site_checklists}
    unassigned_sites = list(
        Site.objects.filter(active=True).exclude(pk__in=assigned_site_ids).order_by("name")
    )

    valid_answer_types = {val for val, _ in ChecklistItem.AnswerType.choices}
    item_rows = []
    sc_rows = []
    target_site, source_category, similar_checklists = _resolve_similar_category_context(
        template, site_checklists, selected_site
    )
    allowed_sibling_ids = {str(sc.template_id): sc.template for sc in similar_checklists}
    selected_similar_ids = []

    if request.method == "POST":
        submit_action = (request.POST.get("submit_action") or "save").strip()
        selected_similar_ids = [
            tid for tid in request.POST.getlist("apply_similar_ids") if tid in allowed_sibling_ids
        ]
        if submit_action == "apply_saved":
            if not selected_similar_ids:
                messages.warning(request, "Select at least one same-category checklist below Save Changes to apply edits to.")
                return redirect(_edit_checklist_url(template.pk, selected_site))
            saved_diff = request.session.get(_edit_diff_session_key(template.pk))
            if not saved_diff or not any(saved_diff.values()):
                messages.warning(request, "No recent saved edits found for this checklist yet. Edit and save changes first, or tick checklists before clicking Save Changes.")
                return redirect(_edit_checklist_url(template.pk, selected_site))
            sib_objs = [allowed_sibling_ids[tid] for tid in selected_similar_ids]
            applied_names, skipped_notes = _apply_diff_to_sibling_templates(saved_diff, sib_objs)
            request.session.pop(_edit_diff_session_key(template.pk), None)
            if applied_names:
                messages.success(
                    request,
                    f"Applied saved edits from '{template.name}' to {len(applied_names)} {source_category} checklist(s): {', '.join(applied_names)}.",
                )
            else:
                messages.info(request, f"Selected {source_category} checklists were already up to date with these changes.")
            for note in skipped_notes:
                messages.warning(request, note)
            return redirect(_edit_checklist_url(template.pk, selected_site))

        old_tpl_snap = {
            "category": template.category,
            "company": template.company,
            "active": template.active,
        }
        old_item_snaps = {it.id: _serialize_item_snapshot(it) for it in items}
        template_form = ChecklistTemplateEditForm(request.POST, instance=template)
        validation_errors = []

        # Validate site assignment sequence / category / active updates
        sc_updates = []
        for sc in site_checklists:
            pos_raw = request.POST.get(f"sc_position_{sc.id}", str(sc.position)).strip()
            cat_raw = request.POST.get(f"sc_category_{sc.id}", sc.category).strip()[:60]
            active_raw = request.POST.get(f"sc_active_{sc.id}") == "on"
            try:
                pos_val = int(pos_raw)
                if pos_val < 0:
                    raise ValueError
            except ValueError:
                validation_errors.append(f"Sequence order for site '{sc.site.name}' must be 0 or a positive whole number.")
                pos_val = pos_raw
            sc_rows.append({
                "sc": sc,
                "position": pos_val,
                "category": cat_raw,
                "active": active_raw,
                "is_selected_site": str(sc.site_id) == selected_site,
            })
            if isinstance(pos_val, int):
                sc_updates.append((sc, pos_val, cat_raw, active_raw))

        # Optional quick-assign to a new site
        add_site_id = request.POST.get("add_site_id", "").strip()
        add_site_pos_raw = request.POST.get("add_site_position", "0").strip() or "0"
        add_site_cat = request.POST.get("add_site_category", "").strip()[:60]
        add_site_obj = None
        add_site_pos = 0
        if add_site_id:
            try:
                add_site_obj = Site.objects.get(pk=int(add_site_id))
                add_site_pos = int(add_site_pos_raw)
                if add_site_pos < 0:
                    raise ValueError
            except (ValueError, Site.DoesNotExist):
                validation_errors.append("Select a valid site and non-negative sequence order when adding a site assignment.")

        # Validate checkpoint rows
        item_updates = []
        seen_cps = {}
        for item in items:
            pos_raw = request.POST.get(f"item_position_{item.id}", str(item.position)).strip()
            cp_raw = request.POST.get(f"item_checkpoint_no_{item.id}", str(item.checkpoint_no)).strip()
            section = request.POST.get(f"item_section_{item.id}", "").strip()[:160]
            description = request.POST.get(f"item_description_{item.id}", "").strip()
            standard = request.POST.get(f"item_standard_{item.id}", "").strip()
            method = request.POST.get(f"item_method_{item.id}", "").strip()[:120]
            frequency = request.POST.get(f"item_frequency_{item.id}", "").strip()[:80]
            answer_type = request.POST.get(f"item_answer_type_{item.id}", item.answer_type).strip()
            choices = request.POST.get(f"item_choices_{item.id}", "").strip()[:500]
            unit = request.POST.get(f"item_unit_{item.id}", "").strip()[:40]
            required = request.POST.get(f"item_required_{item.id}") == "on"

            try:
                pos_val = int(pos_raw)
                if pos_val < 0:
                    raise ValueError
            except ValueError:
                validation_errors.append(f"Row order for checkpoint #{item.checkpoint_no} must be 0 or a positive whole number.")
                pos_val = pos_raw

            try:
                cp_val = int(cp_raw)
                if cp_val < 1:
                    raise ValueError
            except ValueError:
                validation_errors.append(f"Checkpoint number '{cp_raw}' must be a positive integer (1 or higher).")
                cp_val = cp_raw
            else:
                if cp_val in seen_cps:
                    validation_errors.append(f"Checkpoint number #{cp_val} is duplicated. Each checkpoint must have a unique number.")
                seen_cps[cp_val] = item.id

            if not description:
                validation_errors.append(f"Description for checkpoint #{cp_raw or item.checkpoint_no} cannot be empty.")

            if answer_type not in valid_answer_types:
                validation_errors.append(f"Invalid input type for checkpoint #{cp_raw}.")

            if answer_type == ChecklistItem.AnswerType.CHOICES:
                parsed_choices = [c.strip() for c in choices.split(",") if c.strip()]
                if not parsed_choices:
                    validation_errors.append(f"Checkpoint #{cp_raw} uses Dropdown choices and needs at least one comma-separated option.")
                else:
                    choices = ",".join(parsed_choices)

            item_rows.append({
                "item": item,
                "has_answers": item.id in answered_item_ids,
                "position": pos_val,
                "checkpoint_no": cp_val,
                "section": section,
                "description": description,
                "standard": standard,
                "method": method,
                "frequency": frequency,
                "answer_type": answer_type,
                "choices": choices,
                "unit": unit,
                "required": required,
            })

            if isinstance(pos_val, int) and isinstance(cp_val, int):
                item_updates.append({
                    "obj": item,
                    "position": pos_val,
                    "checkpoint_no": cp_val,
                    "section": section,
                    "description": description,
                    "standard": standard,
                    "method": method,
                    "frequency": frequency,
                    "answer_type": answer_type,
                    "choices": choices if answer_type == ChecklistItem.AnswerType.CHOICES else "",
                    "unit": unit,
                    "required": required,
                })

        if template_form.is_valid() and not validation_errors:
            with transaction.atomic():
                template_form.save()
                for sc, pos_val, cat_raw, active_raw in sc_updates:
                    sc.position = pos_val
                    sc.category = cat_raw
                    sc.active = active_raw
                    sc.save(update_fields=["position", "category", "active"])

                if add_site_obj is not None:
                    SiteChecklist.objects.get_or_create(
                        site=add_site_obj,
                        template=template,
                        defaults={"position": add_site_pos, "category": add_site_cat, "active": True},
                    )

                if item_updates:
                    changed_cps = [u for u in item_updates if u["obj"].checkpoint_no != u["checkpoint_no"]]
                    if changed_cps:
                        max_existing = max((it.checkpoint_no for it in items), default=0)
                        max_new = max((u["checkpoint_no"] for u in item_updates), default=0)
                        temp_base = max(max_existing, max_new) + 10000
                        for idx, u in enumerate(changed_cps, start=1):
                            u["obj"].checkpoint_no = temp_base + idx
                        ChecklistItem.objects.bulk_update([u["obj"] for u in changed_cps], ["checkpoint_no"])

                    updated_objs = []
                    for u in item_updates:
                        obj = u["obj"]
                        obj.position = u["position"]
                        obj.checkpoint_no = u["checkpoint_no"]
                        obj.section = u["section"]
                        obj.description = u["description"]
                        obj.standard = u["standard"]
                        obj.method = u["method"]
                        obj.frequency = u["frequency"]
                        obj.answer_type = u["answer_type"]
                        obj.choices = u["choices"]
                        obj.unit = u["unit"]
                        obj.required = u["required"]
                        updated_objs.append(obj)
                    ChecklistItem.objects.bulk_update(
                        updated_objs,
                        [
                            "position",
                            "checkpoint_no",
                            "section",
                            "description",
                            "standard",
                            "method",
                            "frequency",
                            "answer_type",
                            "choices",
                            "unit",
                            "required",
                        ],
                    )

            # Build exact diff between previous DB state and newly saved state
            tpl_diff = {
                fld: getattr(template, fld)
                for fld in ("category", "company", "active")
                if getattr(template, fld) != old_tpl_snap.get(fld)
            }
            diff_item_updates = []
            for u in item_updates:
                obj = u["obj"]
                old_snap = old_item_snaps.get(obj.id, {})
                new_snap = _serialize_item_snapshot(obj)
                changed = {k: v for k, v in new_snap.items() if old_snap.get(k) != v}
                if changed:
                    diff_item_updates.append({
                        "match_cp": old_snap.get("checkpoint_no", obj.checkpoint_no),
                        "match_desc": old_snap.get("description", obj.description),
                        "changes": changed,
                    })

            current_diff = {
                "template_fields": tpl_diff,
                "item_updates": diff_item_updates,
                "added_items": [],
                "deleted_items": [],
            }
            if any(current_diff.values()):
                _record_diff_in_session(request, template.pk, current_diff)

            if selected_similar_ids:
                # Re-resolve siblings in case category override was updated
                _, resolved_cat_after, refreshed_siblings = _resolve_similar_category_context(
                    template, list(template.site_checklists.select_related("site")), selected_site
                )
                refreshed_map = {str(sc.template_id): sc.template for sc in refreshed_siblings}
                sib_objs = [
                    refreshed_map.get(tid) or allowed_sibling_ids[tid]
                    for tid in selected_similar_ids
                    if tid in refreshed_map or tid in allowed_sibling_ids
                ]
                diff_to_apply = request.session.pop(_edit_diff_session_key(template.pk), None) or current_diff
                applied_names, skipped_notes = _apply_diff_to_sibling_templates(diff_to_apply, sib_objs)
                if applied_names:
                    messages.success(
                        request,
                        f"Saved changes to '{template.name}' and applied edits to {len(applied_names)} {resolved_cat_after} checklist(s): {', '.join(applied_names)}.",
                    )
                else:
                    messages.success(request, f"Saved changes to '{template.name}'.")
                for note in skipped_notes:
                    messages.warning(request, note)
            else:
                messages.success(request, f"Saved changes to '{template.name}'.")
            return redirect(_edit_checklist_url(template.pk, selected_site))

        for err in validation_errors:
            messages.error(request, err)
        for field_errors in template_form.errors.values():
            for err in field_errors:
                messages.error(request, err)
    else:
        template_form = ChecklistTemplateEditForm(instance=template)
        for sc in site_checklists:
            sc_rows.append({
                "sc": sc,
                "position": sc.position,
                "category": sc.category,
                "active": sc.active,
                "is_selected_site": str(sc.site_id) == selected_site,
            })
        for item in items:
            item_rows.append({
                "item": item,
                "has_answers": item.id in answered_item_ids,
                "position": item.position,
                "checkpoint_no": item.checkpoint_no,
                "section": item.section,
                "description": item.description,
                "standard": item.standard,
                "method": item.method,
                "frequency": item.frequency,
                "answer_type": item.answer_type,
                "choices": item.choices,
                "unit": item.unit,
                "required": item.required,
            })

    # Keep the currently filtered site at the top of Site Order rows when present
    sc_rows.sort(key=lambda r: (not r["is_selected_site"], r["sc"].site.name.lower()))

    next_cp = (max((it.checkpoint_no for it in items), default=0)) + 1
    next_pos = (max((it.position for it in items), default=0)) + 1
    add_item_form = ChecklistItemCreateForm(
        template=template,
        initial={"checkpoint_no": next_cp, "position": next_pos, "frequency": "Daily", "required": True},
    )

    saved_diff = request.session.get(_edit_diff_session_key(template.pk))
    saved_diff_summary = _summarize_diff(saved_diff)

    return render(request, "checklist/edit_checklist.html", {
        "template": template,
        "template_form": template_form,
        "sc_rows": sc_rows,
        "item_rows": item_rows,
        "add_item_form": add_item_form,
        "unassigned_sites": unassigned_sites,
        "selected_site": selected_site,
        "target_site": target_site,
        "source_category": source_category,
        "similar_checklists": similar_checklists,
        "selected_similar_ids": selected_similar_ids,
        "saved_diff_summary": saved_diff_summary,
        "category_choices": CATEGORY_CHOICES,
        "answer_type_choices": ChecklistItem.AnswerType.choices,
    })


@login_required
@user_passes_test(is_admin)
def add_checklist_item(request, template_id):
    if request.method != "POST":
        return HttpResponseForbidden("Action must be submitted via POST.")
    template = get_object_or_404(ChecklistTemplate, pk=template_id)
    selected_site = request.POST.get("site", "").strip()
    form = ChecklistItemCreateForm(request.POST, template=template)
    if form.is_valid():
        item = form.save(commit=False)
        item.template = template
        if item.answer_type != ChecklistItem.AnswerType.CHOICES:
            item.choices = ""
        else:
            item.choices = ",".join(c.strip() for c in item.choices.split(",") if c.strip())
        item.save()
        _record_diff_in_session(
            request,
            template.pk,
            {"added_items": [_serialize_item_snapshot(item)]},
        )
        messages.success(request, f"Added checkpoint #{item.checkpoint_no} to '{template.name}'.")
    else:
        for field_errors in form.errors.values():
            for err in field_errors:
                messages.error(request, err)
    return redirect(_edit_checklist_url(template.pk, selected_site))


@login_required
@user_passes_test(is_admin)
def delete_checklist_item(request, template_id, item_id):
    if request.method != "POST":
        return HttpResponseForbidden("Action must be submitted via POST.")
    template = get_object_or_404(ChecklistTemplate, pk=template_id)
    item = get_object_or_404(ChecklistItem, pk=item_id, template=template)
    selected_site = request.POST.get("site", "").strip()
    if Answer.objects.filter(item=item).exists():
        messages.error(request, f"Checkpoint #{item.checkpoint_no} has existing submissions and cannot be deleted.")
    else:
        cp = item.checkpoint_no
        desc = item.description
        item.delete()
        _record_diff_in_session(
            request,
            template.pk,
            {"deleted_items": [{"checkpoint_no": cp, "description": desc}]},
        )
        messages.success(request, f"Removed checkpoint #{cp} from '{template.name}'.")
    return redirect(_edit_checklist_url(template.pk, selected_site))


@login_required
@user_passes_test(is_admin)
def delete_checklist_template(request, template_id):
    if request.method != "POST":
        return HttpResponseForbidden("Action must be submitted via POST.")
    template = get_object_or_404(ChecklistTemplate, pk=template_id)
    selected_site = (request.POST.get("site") or request.GET.get("site") or "").strip()
    if template.submissions.exists():
        template.active = False
        template.save(update_fields=["active"])
        messages.info(request, f"Checklist '{template.name}' is archived (has past submissions).")
    else:
        template.delete()
        messages.success(request, f"Checklist '{template.name}' deleted.")
    return redirect(_manage_checklists_url(selected_site))


@login_required
@user_passes_test(is_admin)
def preview_checklist_template(request, template_id):
    from collections import OrderedDict
    template = get_object_or_404(
        ChecklistTemplate.objects.prefetch_related("items", "site_checklists__site"),
        pk=template_id
    )
    selected_site = request.GET.get("site", "").strip()
    items = list(template.items.filter(active=True).order_by("position", "checkpoint_no"))

    sections_map = OrderedDict()
    for item in items:
        sec = item.section or "General Checks"
        sections_map.setdefault(sec, []).append(item)

    num_boolean = sum(1 for item in items if item.answer_type == ChecklistItem.AnswerType.BOOLEAN)
    num_numeric = sum(1 for item in items if item.answer_type == ChecklistItem.AnswerType.NUMBER)
    num_text = sum(1 for item in items if item.answer_type == ChecklistItem.AnswerType.TEXT)
    num_choices = sum(1 for item in items if item.answer_type == ChecklistItem.AnswerType.CHOICES)
    matrix_view = (
        build_matrix_pages(template)
        if template.template_kind == ChecklistTemplate.TemplateKind.INVERTER_MATRIX
        else None
    )

    return render(request, "checklist/preview_template.html", {
        "template": template,
        "items": items,
        "sections_map": sections_map.items(),
        "total_items": len(items),
        "total_sections": len(sections_map),
        "num_boolean": num_boolean,
        "num_numeric": num_numeric,
        "num_text": num_text,
        "num_choices": num_choices,
        "matrix_view": matrix_view,
        "assigned_sites": template.site_checklists.all(),
        "selected_site": selected_site,
    })


@login_required
@user_passes_test(can_view_analytics)
def analytics_dashboard(request):
    from dgpr.services.analytics import build_solar_analytics_payload

    try:
        range_days = int(request.GET.get("range", 30))
    except (TypeError, ValueError):
        range_days = 30
    site_id = request.GET.get("site")
    try:
        site_id_int = int(site_id) if site_id else None
    except (TypeError, ValueError):
        site_id_int = None

    initial_payload = build_solar_analytics_payload(
        request.user, range_days=range_days, site_id=site_id_int
    )
    if is_stakeholder(request.user):
        sites_qs = stakeholder_sites_qs(request.user)
    else:
        sites_qs = Site.objects.filter(active=True).order_by("name")
        if not request.user.is_staff:
            op_site = assigned_site(request.user)
            sites_qs = sites_qs.filter(pk=op_site.pk) if op_site else sites_qs.none()

    return render(request, "checklist/analytics.html", {
        "initial_payload": initial_payload,
        "available_sites": list(sites_qs),
        "selected_site_id": site_id_int,
        "selected_range": initial_payload["range_days"],
    })


@login_required
@user_passes_test(can_view_analytics)
def analytics_data_json(request):
    from dgpr.services.analytics import build_solar_analytics_payload

    def _int_param(name, default):
        try:
            return int(request.GET.get(name, default))
        except (TypeError, ValueError):
            return default

    range_days = _int_param("range", 1)
    site_id = request.GET.get("site")
    try:
        site_id_int = int(site_id) if site_id else None
    except (TypeError, ValueError):
        site_id_int = None

    payload = build_solar_analytics_payload(
        request.user,
        range_days=range_days,
        site_id=site_id_int,
        start_date_str=request.GET.get("start_date", "").strip() or None,
        end_date_str=request.GET.get("end_date", "").strip() or None,
        cmp_mode=request.GET.get("cmp_mode", "year"),
        cmp_year=_int_param("cmp_year", 0) or None,
        cmp_month=_int_param("cmp_month", 9),
        cmp_quarter=_int_param("cmp_quarter", 4),
        cmp_half=_int_param("cmp_half", 2),
        cmp_from=_int_param("cmp_from", 1),
        cmp_to=_int_param("cmp_to", 12),
        cmp_years=_int_param("cmp_years", 5),
        inv_month=request.GET.get("inv_month", "").strip() or None,
        health_start=request.GET.get("health_start", "").strip() or None,
        health_end=request.GET.get("health_end", "").strip() or None,
        cmp_start=request.GET.get("cmp_start", "").strip() or None,
        cmp_end=request.GET.get("cmp_end", "").strip() or None,
        max_gen_period=request.GET.get("max_gen_period", "").strip() or None,
        max_gen_site=request.GET.get("max_gen_site", "").strip() or None,
        max_gen_granularity=request.GET.get("max_gen_granularity", "daily").strip() or "daily",
        max_irr_period=request.GET.get("max_irr_period", "").strip() or None,
        max_irr_site=request.GET.get("max_irr_site", "").strip() or None,
        max_irr_granularity=request.GET.get("max_irr_granularity", "daily").strip() or "daily",
        clean_window=_int_param("clean_window", 3),
    )
    return JsonResponse(payload)


def _get_repeated_issue_alerts(today, site_id=None):
    from checklist.models import RepeatedIssueResolution

    try:
        alert_since = today - timedelta(days=13)
        qs = Submission.objects.filter(checklist_date__range=(alert_since, today))
        if site_id is not None:
            qs = qs.filter(site_id=site_id)
        recent_subs = qs.select_related("site", "template", "submitted_by").prefetch_related("answers__item")

        res_map = {}
        try:
            res_qs = RepeatedIssueResolution.objects.all()
            if site_id is not None:
                res_qs = res_qs.filter(site_id=site_id)
            res_map = {(r.site_id, r.template_name, r.item_label): r.is_resolved for r in res_qs}
        except Exception:
            res_map = {}

        issue_buckets = {}
        for r_sub in recent_subs:
            for ent in inspect_submission_issues(r_sub):
                if ent.get("severity") not in ("fault", "warn"):
                    continue
                item_label = (ent.get("label") or ent.get("item_label") or ent.get("observation") or "").strip()[:255]
                issue_type = (ent.get("issue_type") or "Issue").strip()
                val_txt = (ent.get("value") or "—").strip()
                exceed_txt = (ent.get("exceed_reason") or "").strip()
                comment_txt = (ent.get("comment") or "").strip()
                flag_detail = f"{issue_type}: {val_txt}"
                if exceed_txt:
                    flag_detail += f" ({exceed_txt})"
                if comment_txt:
                    flag_detail += f" — {comment_txt}"
                flag_detail = flag_detail[:180]

                key = (ent["site_id"], ent["site"], ent["template"], item_label)
                b = issue_buckets.setdefault(
                    key,
                    {
                        "site_id": ent["site_id"],
                        "site_name": ent["site"],
                        "template_name": ent["template"],
                        "item_label": item_label,
                        "severity": ent["severity"],
                        "dates": set(),
                        "latest_date": ent["date"],
                        "flag_detail": flag_detail,
                    },
                )
                b["dates"].add(ent["date"])
                if ent["date"] >= b["latest_date"]:
                    b["latest_date"] = ent["date"]
                    b["flag_detail"] = flag_detail
                if ent["severity"] == "fault":
                    b["severity"] = "fault"
        alerts = []
        for b in issue_buckets.values():
            if len(b["dates"]) > 2:
                sorted_dates = sorted(b["dates"])
                consecutive = 1
                idx_d = len(sorted_dates) - 2
                while idx_d >= 0 and sorted_dates[idx_d] == sorted_dates[idx_d + 1] - timedelta(days=1):
                    consecutive += 1
                    idx_d -= 1
                is_res = res_map.get((b["site_id"], b["template_name"], b["item_label"]), False)
                alerts.append(
                    {
                        "site_id": b["site_id"],
                        "site_name": b["site_name"],
                        "template_name": b["template_name"],
                        "item_label": b["item_label"],
                        "flag_detail": b["flag_detail"],
                        "severity": b["severity"],
                        "days_count": len(sorted_dates),
                        "consecutive_days": consecutive,
                        "first_date": sorted_dates[0],
                        "last_date": sorted_dates[-1],
                        "is_resolved": is_res,
                    }
                )
        alerts.sort(
            key=lambda x: (
                x["is_resolved"],
                -x["consecutive_days"],
                -x["days_count"],
                x["site_name"],
                x["item_label"],
            )
        )
        return alerts
    except Exception:
        return []


def _get_dgpr_alerts(today, site_id=None):
    """Return DGPR alerts where Net Billed vs Total Inverter Gen is > +5% or < -10%."""
    try:
        from collections import defaultdict
        from dgpr.models import DgprAlertResolution, DgprDailyRecord, DgprInverter

        alert_since = today - timedelta(days=13)
        qs = (
            DgprDailyRecord.objects.filter(
                date__range=(alert_since, today),
                net_billed__isnull=False,
            )
            .select_related("site")
            .prefetch_related("inverter_generations")
        )
        if site_id is not None:
            qs = qs.filter(site_id=site_id)

        # Map active inverters per site so we can flag missing readings
        inv_qs = DgprInverter.objects.filter(is_active=True).order_by("sr_no", "name")
        if site_id is not None:
            inv_qs = inv_qs.filter(site_id=site_id)
        active_invs_by_site = defaultdict(list)
        for inv in inv_qs:
            active_invs_by_site[inv.site_id].append((inv.id, inv.name))

        # Load saved Resolved / Not Resolved statuses and notes
        res_qs = DgprAlertResolution.objects.filter(alert_date__range=(alert_since, today)).select_related("updated_by")
        if site_id is not None:
            res_qs = res_qs.filter(site_id=site_id)
        res_map = {(r.site_id, r.alert_date, r.alert_type): r for r in res_qs}

        alerts = []
        for rec in qs:
            present_inv_ids = set()
            gen_vals = []
            for ig in rec.inverter_generations.all():
                if ig.generation_kwh is not None:
                    gen_vals.append(float(ig.generation_kwh))
                    present_inv_ids.add(ig.inverter_id)
            if not gen_vals:
                continue
            total_gen = sum(gen_vals)
            if total_gen <= 0:
                continue
            net_billed = float(rec.net_billed)
            diff_kwh = net_billed - total_gen
            diff_ratio = diff_kwh / total_gen
            if diff_ratio > 0.05 or diff_ratio < -0.10:
                active_invs = active_invs_by_site.get(rec.site_id, [])
                missing_names = [name for inv_id, name in active_invs if inv_id not in present_inv_ids]
                missing_count = len(missing_names)
                if missing_count > 3:
                    missing_summary = ", ".join(missing_names[:3]) + f" +{missing_count - 3} more"
                else:
                    missing_summary = ", ".join(missing_names)

                diff_pct = round(diff_ratio * 100.0, 1)
                res_obj = res_map.get((rec.site_id, rec.date, "net_billed_diff"))
                is_resolved = bool(res_obj.is_resolved) if res_obj else False
                note = (res_obj.note or "").strip() if res_obj else ""
                updated_by_name = ""
                if res_obj and res_obj.updated_by:
                    updated_by_name = res_obj.updated_by.get_full_name() or res_obj.updated_by.username

                alerts.append(
                    {
                        "site_id": rec.site_id,
                        "site_name": rec.site.name,
                        "date": rec.date,
                        "date_iso": rec.date.isoformat(),
                        "month_str": rec.date.strftime("%Y-%m"),
                        "net_billed_kwh": round(net_billed, 1),
                        "inverter_gen_kwh": round(total_gen, 1),
                        "diff_kwh": round(diff_kwh, 1),
                        "diff_kwh_display": f"+{round(diff_kwh, 1)}" if diff_kwh > 0 else f"{round(diff_kwh, 1)}",
                        "diff_pct": diff_pct,
                        "diff_pct_display": f"+{diff_pct}%" if diff_pct > 0 else f"{diff_pct}%",
                        "direction": "high" if diff_ratio > 0.05 else "low",
                        "missing_inverters_count": missing_count,
                        "missing_inverters_summary": missing_summary,
                        "is_resolved": is_resolved,
                        "note": note,
                        "updated_by_name": updated_by_name,
                        "severity": "fault",
                        "alert_type": "net_billed_diff",
                    }
                )
        alerts.sort(
            key=lambda x: (
                x["is_resolved"],
                -x["date"].toordinal(),
                -abs(x["diff_pct"]),
                x["site_name"],
            )
        )
        return alerts
    except Exception:
        return []


@login_required
@login_required
def offline_capacity_json(request):
    """Admin API endpoint returning combined offline capacity (kW DC) filtered by site and date."""
    if not _is_admin_user(request.user):
        return JsonResponse({"error": "Forbidden"}, status=403)
    from .services.offline_capacity import compute_offline_capacity

    site_param = (request.GET.get("site") or "all").strip()
    mode = (request.GET.get("mode") or "latest").strip().lower()
    date_str = (request.GET.get("date") or "").strip()

    if site_param and site_param != "all":
        try:
            sites = list(Site.objects.filter(id=int(site_param)))
        except (TypeError, ValueError):
            sites = []
    else:
        sites = list(Site.objects.all().order_by("name"))

    target_date = None
    if mode == "date" and date_str:
        try:
            target_date = date.fromisoformat(date_str)
        except ValueError:
            target_date = None
            mode = "latest"

    payload = compute_offline_capacity(sites=sites, mode=mode, target_date=target_date)
    return JsonResponse(payload)


def toggle_repeated_issue_status(request):
    from django.shortcuts import redirect
    from checklist.models import RepeatedIssueResolution

    if request.method != "POST":
        return redirect("dashboard")

    site_id = request.POST.get("site_id", "").strip()
    template_name = request.POST.get("template_name", "").strip()
    item_label = request.POST.get("item_label", "").strip()
    status_val = request.POST.get("status", "0").strip()
    is_resolved = status_val == "1"
    if site_id.isdigit() and template_name and item_label:
        site_obj = Site.objects.filter(id=int(site_id)).first()
        if site_obj:
            RepeatedIssueResolution.objects.update_or_create(
                site=site_obj,
                template_name=template_name,
                item_label=item_label,
                defaults={"is_resolved": is_resolved, "updated_by": request.user},
            )
    return redirect("dashboard")


def _ensure_team_members():
    from checklist.models import TeamMember

    defaults = [
        ("director", "Managing Director", 1, "Managing Director", "Corporate HQ"),
        ("head-om", "Head of O&M", 2, "Head of O&M", "All Solar Assets"),
        ("head-eng", "Head of Engineering", 2, "Head of Engineering", "Central Engineering"),
        ("head-scada", "Head of SCADA & Analytics", 2, "Head of SCADA & Analytics", "Central Monitoring"),
        ("head-hse", "Head of HSE & Compliance", 2, "Head of HSE & Compliance", "Corporate HQ"),
        ("central-lead", "Central Region Lead", 3, "Central Region Lead", "Madhya Pradesh Sites"),
        ("hse-lead", "HSE & Quality Lead", 3, "HSE & Quality Lead", "Fleet-wide Audits"),
        ("dl4-dhansa", "Site In-Charge", 4, "Site In-Charge", "DL4 Dhansa"),
        ("dl5-auchandi", "Site In-Charge", 4, "Site In-Charge", "DL5 Auchandi"),
        ("dl9-jhatikara", "Site In-Charge", 4, "Site In-Charge", "DL9 Jhatikara"),
        ("spm-narmadapuram", "Site In-Charge", 4, "Site In-Charge", "SPM Narmadapuram"),
    ]
    existing_keys = set(TeamMember.objects.values_list("role_key", flat=True))
    missing = [
        TeamMember(role_key=k, role_title=rt, tier=t, name=n, location=loc)
        for k, rt, t, n, loc in defaults
        if k not in existing_keys
    ]
    if missing:
        TeamMember.objects.bulk_create(missing)
    return list(TeamMember.objects.all())


@login_required
def our_team(request):
    """3-layer hierarchical O&M Operations Organogram with parent-child connectors."""
    members = _ensure_team_members()
    by_id = {m.id: {"member": m, "children": []} for m in members}
    roots = []
    for m in members:
        node = by_id[m.id]
        if m.parent_id and m.parent_id in by_id and m.parent_id != m.id:
            by_id[m.parent_id]["children"].append(node)
        else:
            roots.append(node)
    return render(request, "checklist/our_team.html", {"roots": roots})


@login_required
def our_team_settings(request):
    """Edit team member names, locations, custom layering (1-3), reporting leads, and photos."""
    import base64
    import uuid
    from django.contrib import messages
    from django.shortcuts import redirect
    from checklist.models import TeamMember

    members = _ensure_team_members()
    if request.method == "POST":
        action = request.POST.get("action", "save")
        if action == "add":
            new_name = request.POST.get("new_name", "").strip()
            new_loc = request.POST.get("new_location", "").strip()
            try:
                new_tier = max(1, min(3, int(request.POST.get("new_tier", 3))))
            except (TypeError, ValueError):
                new_tier = 3
            new_parent_id = request.POST.get("new_parent", "").strip()
            parent_obj = TeamMember.objects.filter(id=new_parent_id).first() if new_parent_id.isdigit() else None
            photo_data = ""
            photo_file = request.FILES.get("new_photo")
            if photo_file:
                raw = photo_file.read()
                mime = photo_file.content_type or "image/jpeg"
                photo_data = f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"
            TeamMember.objects.create(
                role_key=f"member-{uuid.uuid4().hex[:8]}",
                role_title=new_name or "Team Member",
                tier=new_tier,
                parent=parent_obj,
                name=new_name,
                location=new_loc,
                photo_data=photo_data,
            )
            messages.success(request, "New team member added.")
            return redirect("our-team-settings")

        if action.startswith("delete_"):
            del_id = action.split("_", 1)[1]
            if del_id.isdigit():
                TeamMember.objects.filter(id=int(del_id)).delete()
                messages.success(request, "Team member removed.")
            return redirect("our-team-settings")

        for m in members:
            m.name = request.POST.get(f"name_{m.id}", "").strip()
            m.location = request.POST.get(f"location_{m.id}", "").strip()
            try:
                m.tier = max(1, min(3, int(request.POST.get(f"tier_{m.id}", min(3, m.tier)))))
            except (TypeError, ValueError):
                pass
            p_id = request.POST.get(f"parent_{m.id}", "").strip()
            m.parent = TeamMember.objects.filter(id=int(p_id)).first() if (p_id.isdigit() and int(p_id) != m.id) else None
            photo_file = request.FILES.get(f"photo_{m.id}")
            if photo_file:
                raw = photo_file.read()
                mime = photo_file.content_type or "image/jpeg"
                m.photo_data = f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"
            m.save()
        messages.success(request, "Team member details updated.")
        return redirect("our-team-settings")
    return render(request, "checklist/our_team_settings.html", {"members": members})


@login_required
@user_passes_test(is_admin)
def save_inverter_remark(request):
    import json
    from dgpr.models import DgprLowestInverterRemark

    if request.method != "POST":
        return JsonResponse({"ok": False, "error": "POST required"}, status=405)

    try:
        body = json.loads(request.body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"ok": False, "error": "Invalid JSON"}, status=400)

    site_id = body.get("site_id")
    inv_month = str(body.get("inv_month") or "").strip()
    remark_text = str(body.get("remark") or "").strip()
    lowest_name = str(body.get("lowest_inverter_name") or "").strip()[:120]

    if "-" not in inv_month:
        return JsonResponse({"ok": False, "error": "Month (YYYY-MM) is required"}, status=400)
    try:
        yy, mm = [int(x) for x in inv_month.split("-", 1)]
        if not (1 <= mm <= 12 and 2000 <= yy <= 2100):
            raise ValueError()
    except ValueError:
        return JsonResponse({"ok": False, "error": "Invalid month format"}, status=400)

    site = get_object_or_404(Site, pk=site_id)
    obj, _ = DgprLowestInverterRemark.objects.update_or_create(
        site=site,
        year=yy,
        month=mm,
        defaults={
            "lowest_inverter_name": lowest_name,
            "remark": remark_text,
            "updated_by": request.user,
        },
    )
    return JsonResponse({"ok": True, "remark": obj.remark})


def _parse_portfolio_filter_params(request):
    raw_site = (request.GET.get("site") or "").strip()
    try:
        site_id_int = int(raw_site) if raw_site else None
    except ValueError:
        site_id_int = None
    site_ids_filter = []
    for val in request.GET.getlist("sites"):
        val_s = (val or "").strip()
        if val_s.isdigit():
            site_ids_filter.append(int(val_s))
    return {
        "site_id": site_id_int,
        "site_ids_filter": site_ids_filter or None,
        "compare_all": (request.GET.get("compare") or "").strip().lower() == "all",
        "period": (request.GET.get("period") or "month").strip().lower(),
        "custom_month": (request.GET.get("custom_month") or "").strip() or None,
        "start_date_str": (request.GET.get("start_date") or "").strip() or None,
        "end_date_str": (request.GET.get("end_date") or "").strip() or None,
    }


@login_required
def portfolio_live_json(request):
    """Live JSON endpoint powering real-time CO2, Trees Planted, and KPI updates."""
    if not (is_stakeholder(request.user) or is_admin(request.user)):
        raise PermissionDenied
    params = _parse_portfolio_filter_params(request)

    if is_admin(request.user):
        from .services.portfolio import CEA_CO2_KG_PER_KWH, compute_cea_environmental_impact
        from dgpr.models import DgprInverterGeneration

        sites_qs = Site.objects.filter(active=True)
        if params["site_ids_filter"]:
            sites_qs = sites_qs.filter(pk__in=params["site_ids_filter"])
        elif params["site_id"]:
            sites_qs = sites_qs.filter(pk=params["site_id"])
        sids = list(sites_qs.values_list("id", flat=True))
        life_kwh = float(
            DgprInverterGeneration.objects.filter(daily_record__site_id__in=sids).aggregate(
                t=models.Sum("generation_kwh")
            )["t"]
            or 0.0
        )
        life = compute_cea_environmental_impact(life_kwh)
        return JsonResponse({
            "ok": True,
            "lifetime_impact": life,
            "period_impact": life,
            "period_gen_kwh": round(life_kwh, 1),
            "period_net_kwh": 0.0,
            "pr_pct": 0.0,
            "cuf_pct": 0.0,
            "availability_pct": 100.0,
            "revenue_display": "",
            "cea_co2_factor": CEA_CO2_KG_PER_KWH,
        })

    ov = build_portfolio_overview_payload(request.user, **params)
    return JsonResponse({
        "ok": True,
        "lifetime_impact": ov["lifetime_impact"],
        "period_impact": ov["period_impact"],
        "period_gen_kwh": ov["period_gen_kwh"],
        "period_net_kwh": ov["period_net_kwh"],
        "pr_pct": ov["pr_pct"],
        "cuf_pct": ov["cuf_pct"],
        "availability_pct": ov["availability_pct"],
        "revenue_display": ov["revenue_display"] if ov["has_tariff"] else "",
        "tree_rings": ov["tree_rings"],
        "tree_rings_total": ov["tree_rings_total"],
    })


@login_required
def admin_compliance_by_date_json(request):
    """Return per-site checklist compliance counts (completed / total) for a given date."""
    if not _is_admin(request.user):
        return JsonResponse({"ok": False, "error": "Forbidden"}, status=403)

    today = current_ist_datetime().date()
    date_str = (request.GET.get("date") or "").strip()
    if date_str:
        try:
            target_date = date.fromisoformat(date_str)
        except ValueError:
            return JsonResponse({"ok": False, "error": "Invalid date"}, status=400)
    else:
        target_date = today

    all_sites = (
        Site.objects.filter(active=True)
        .prefetch_related("checklists", "dgpr_inverters")
        .order_by("name")
    )
    site_ids = [s.id for s in all_sites]
    from collections import defaultdict

    subs_by_site = defaultdict(int)
    for sid in Submission.objects.filter(
        checklist_date=target_date,
        site_id__in=site_ids,
    ).values_list("site_id", flat=True):
        subs_by_site[sid] += 1

    dgpr_done_site_ids = set(
        DgprDailyRecord.objects.filter(
            date=target_date,
            site_id__in=site_ids,
        ).values_list("site_id", flat=True)
    )

    sites_payload = []
    for site in all_sites:
        assigned_count = sum(1 for sc in site.checklists.all() if sc.active)
        normal_total = assigned_count if assigned_count else 1
        normal_completed = subs_by_site.get(site.id, 0)
        has_dgpr = any(inv.is_active for inv in site.dgpr_inverters.all())
        dgpr_total = 1 if has_dgpr else 0
        dgpr_completed = 1 if (has_dgpr and site.id in dgpr_done_site_ids) else 0
        total_req = normal_total + dgpr_total
        completed_count = normal_completed + dgpr_completed
        sites_payload.append({
            "site_id": site.id,
            "site_name": site.name,
            "total": total_req,
            "completed": completed_count,
            "pending": max(0, total_req - completed_count),
        })

    return JsonResponse({
        "ok": True,
        "date": target_date.isoformat(),
        "date_label": target_date.strftime("%b %d, %Y"),
        "is_today": target_date == today,
        "sites": sites_payload,
    })
