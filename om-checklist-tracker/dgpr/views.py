import calendar
from datetime import date, datetime
from functools import wraps

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from checklist.models import GlobalSettings, Site, SiteIncharge
from checklist.services.portfolio import is_stakeholder, stakeholder_sites_qs

from .forms import (
    DgprDailyRecordForm,
    DgprDatePermissionForm,
    DgprInverterForm,
    DgprSettingsForm,
    DgprWorkbookImportForm,
)
from .models import (
    DgprDailyRecord,
    DgprDatePermission,
    DgprInverter,
    DgprInverterGeneration,
    DgprLowestInverterRemark,
    DgprMonthlyTarget,
    DgprSiteSetting,
    DgprUploadLog,
    active_dgpr_permissions_for_site,
    can_access_dgpr,
    can_user_edit_dgpr_date,
    compute_grant_active_until_date,
    operator_assigned_site,
)
from .services.calculations import (
    compute_dgpr_period_pulse,
    compute_monthly_dgpr,
    list_site_dgpr_months,
    parse_year_month,
)
from .services.exports import dgpr_excel_response
from .services.importer import import_dgpr_generation_sheet


def _dgpr_required(view_func):
    @login_required
    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        if not can_access_dgpr(request.user):
            raise PermissionDenied
        return view_func(request, *args, **kwargs)
    return _wrapped


def _dgpr_admin_required(view_func):
    @login_required
    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        if not request.user.is_staff:
            raise PermissionDenied
        return view_func(request, *args, **kwargs)
    return _wrapped


def _get_site_or_404(raw_site_id):
    try:
        site_pk = int(raw_site_id)
    except (TypeError, ValueError):
        raise PermissionDenied
    return get_object_or_404(Site, pk=site_pk)


def _resolve_site_and_month(request):
    req_site_id = (request.GET.get("site") or request.POST.get("site") or "").strip()

    if not request.user.is_staff:
        op_site = operator_assigned_site(request.user)
        if op_site is None or not can_access_dgpr(request.user, site=op_site):
            raise PermissionDenied
        if req_site_id and req_site_id != str(op_site.id):
            raise PermissionDenied
        sites = [op_site]
        site = op_site
    else:
        sites = list(Site.objects.filter(active=True).order_by("name"))
        if not sites:
            sites = list(Site.objects.order_by("name"))
        site = next((s for s in sites if str(s.id) == req_site_id), None) or (sites[0] if sites else None)

    today = timezone.localdate()
    month_raw = (request.GET.get("month") or request.POST.get("month") or "").strip()
    if month_raw:
        try:
            dt = datetime.strptime(month_raw, "%Y-%m")
            year, month = dt.year, dt.month
        except ValueError:
            year, month = today.year, today.month
    else:
        year, month = today.year, today.month
    month_name = date(year, month, 1).strftime("%B %Y")
    return sites, site, year, month, f"{year}-{month:02d}", month_name


def _dgpr_redirect(site_id, month_str, tab="filing", selected_date=None):
    base = reverse("dgpr:dashboard")
    extra = f"&date={selected_date:%Y-%m-%d}" if selected_date else ""
    return redirect(f"{base}?site={site_id}&month={month_str}&tab={tab}{extra}")


@_dgpr_required
def dashboard(request):
    sites, site, year, month, month_str, month_name = _resolve_site_and_month(request)
    is_dgpr_admin = request.user.is_staff
    tab = request.GET.get("tab") or "filing"
    valid_tabs = {
        "filing",
        "upload",
        "export",
        "remarks",
        "generation",
        "diff_avg",
        "kwh_kwpdc",
        "loss_avg",
        "loss_top",
        "daily_cuf",
        "cleaning",
        "summary",
        "settings",
    }
    if tab not in valid_tabs or (not is_dgpr_admin and tab in {"settings", "upload"}):
        tab = "filing"

    report = compute_monthly_dgpr(site, year, month) if site else None
    now = timezone.localtime()
    today = now.date()
    cutoff_info = GlobalSettings.cutoff_summary(now=now)
    deadline = cutoff_info["deadline"]
    is_cutoff_open = cutoff_info["is_open"]
    default_date = today if (today.year == year and today.month == month) else date(year, month, 1)

    selected_date = default_date
    date_raw = (request.GET.get("date") or "").strip()
    if date_raw:
        try:
            parsed_d = datetime.strptime(date_raw, "%Y-%m-%d").date()
            if parsed_d.year == year and parsed_d.month == month:
                selected_date = parsed_d
        except ValueError:
            pass

    existing_record = (
        DgprDailyRecord.objects.filter(site=site, date=selected_date).first()
        if site
        else None
    )
    site_incharges = (
        list(SiteIncharge.objects.filter(site=site, active=True).order_by("name"))
        if site
        else []
    )
    incharge_names_lower = {inc.name.strip().lower(): inc.name for inc in site_incharges}
    raw_session_filler = (request.session.get("last_filled_by") or "").strip()
    if existing_record and existing_record.filled_by:
        default_filled_by = existing_record.filled_by
    elif len(site_incharges) == 1:
        default_filled_by = site_incharges[0].name
    elif site_incharges:
        default_filled_by = incharge_names_lower.get(raw_session_filler.lower(), site_incharges[0].name)
    else:
        default_filled_by = (
            raw_session_filler
            or request.user.get_full_name()
            or request.user.username
        )
    if existing_record:
        daily_form = DgprDailyRecordForm(
            instance=existing_record,
            initial={"filled_by": default_filled_by},
        )
        inv_gens = list(existing_record.inverter_generations.all())
        inv_val_map = {ig.inverter_id: ig.generation_kwh for ig in inv_gens}
        clean_val_map = {ig.inverter_id: ig.modules_cleaned for ig in inv_gens}
    else:
        daily_form = DgprDailyRecordForm(initial={"date": selected_date, "filled_by": default_filled_by})
        inv_val_map = {}
        clean_val_map = {}

    inverter_inputs = [
        {
            "inverter": inv,
            "kwh": "" if inv_val_map.get(inv.id) is None else inv_val_map.get(inv.id),
            "cleaned": "" if clean_val_map.get(inv.id) is None else clean_val_map.get(inv.id),
        }
        for inv in (report["inverters"] if report else [])
    ]

    active_permissions = active_dgpr_permissions_for_site(site, now=now) if site else []
    can_edit_selected_date = (
        can_user_edit_dgpr_date(request.user, site, selected_date, now=now) if site else False
    )

    logged_set = set(report["logged_dates"]) if report else set()
    days_in_month = calendar.monthrange(year, month)[1]
    day_tiles = []
    for d_num in range(1, days_in_month + 1):
        tile_d = date(year, month, d_num)
        day_tiles.append({
            "day": d_num,
            "date": tile_d,
            "is_logged": tile_d in logged_set,
            "is_selected": tile_d == selected_date,
            "is_today": tile_d == today,
            "is_editable": (
                True
                if is_dgpr_admin
                else (
                    tile_d <= today
                    and (
                        (tile_d == today and is_cutoff_open)
                        or any(perm.covers_date(tile_d, today=today) for perm in active_permissions)
                    )
                )
            ),
        })

    settings_form = DgprSettingsForm(
        initial={
            "tariff_inr": report["tariff"] if report else None,
            "projected_pr": report["projected_pr"] if report else None,
            "projected_generation_kwh": report["projected_generation_kwh"] if report else None,
            "projected_gii": report["projected_gii"] if report else None,
        }
    )

    total_modules = sum(inv.total_modules for inv in report["inverters"]) if report else 0
    total_cleaned_month = (
        sum((report["inv_totals"][inv.id]["cleaned_total"] or 0) for inv in report["inverters"])
        if report
        else 0
    )
    cleaning_pct = (
        round((total_cleaned_month / total_modules) * 100, 1)
        if total_modules > 0
        else None
    )
    solar_pulse = {
        "mode": "single",
        "is_multi_period": False,
        "period_label": month_name,
        "logged_days_count": report["logged_days_count"] if report else 0,
        "period_total_days": report["days_in_month"] if report else 0,
        "total_plant_gen": report["total_plant_gen"] if report else None,
        "total_net_billed": report["total_net_billed"] if report else None,
        "total_irradiation": report["total_irradiation"] if report else None,
        "total_net_pr": report["total_net_pr"] if report else None,
        "total_cleaned_month": total_cleaned_month,
        "total_modules": total_modules,
        "cleaning_pct": cleaning_pct,
    }

    raw_period_mode = (request.GET.get("period_mode") or "").strip()
    if raw_period_mode not in {"multi", "range", "till_date"}:
        raw_period_mode = ""

    selected_yms = []
    seen_yms = set()
    for x in request.GET.getlist("months"):
        ym = parse_year_month(x)
        if ym and ym not in seen_yms:
            seen_yms.add(ym)
            selected_yms.append(ym)
    selected_yms.sort()

    from_ym = parse_year_month(request.GET.get("from_month") or "")
    to_ym = parse_year_month(request.GET.get("to_month") or "")

    effective_mode = ""
    if is_dgpr_admin and site:
        if raw_period_mode == "till_date":
            effective_mode = "till_date"
            solar_pulse = compute_dgpr_period_pulse(site, till_date=True, today=today)
        elif raw_period_mode == "multi" and selected_yms:
            effective_mode = "multi"
            solar_pulse = compute_dgpr_period_pulse(
                site, selected_months=selected_yms, today=today
            )
        elif raw_period_mode == "range" and (from_ym or to_ym):
            effective_mode = "range"
            solar_pulse = compute_dgpr_period_pulse(
                site, from_month=from_ym, to_month=to_ym, today=today
            )
        elif raw_period_mode == "":
            if from_ym or to_ym:
                effective_mode = "range"
                solar_pulse = compute_dgpr_period_pulse(
                    site, from_month=from_ym, to_month=to_ym, today=today
                )
            elif selected_yms:
                effective_mode = "multi"
                solar_pulse = compute_dgpr_period_pulse(
                    site, selected_months=selected_yms, today=today
                )

    available_months = (
        list_site_dgpr_months(
            site,
            today=today,
            extra_months=[(year, month), *selected_yms, from_ym, to_ym],
        )
        if (is_dgpr_admin and site)
        else []
    )
    selected_month_strs = {f"{y:04d}-{m:02d}" for y, m in selected_yms} if effective_mode == "multi" else set()
    from_month_str = f"{from_ym[0]:04d}-{from_ym[1]:02d}" if from_ym else ""
    to_month_str = f"{to_ym[0]:04d}-{to_ym[1]:02d}" if to_ym else ""

    lowest_remark_obj = (
        DgprLowestInverterRemark.objects.filter(site=site, year=year, month=month).first()
        if site
        else None
    )
    detected_lowest_inv = ""
    if report and report.get("inverters") and report.get("inv_totals"):
        invs_list = report["inverters"]
        inv_totals = report["inv_totals"]
        if isinstance(inv_totals, dict):
            def _gen_val(inv):
                entry = inv_totals.get(inv.id)
                if isinstance(entry, dict):
                    return entry.get("gen_total") or 0
                return entry or 0

            if any(_gen_val(inv) > 0 for inv in invs_list):
                lowest_obj = min(invs_list, key=_gen_val)
                detected_lowest_inv = lowest_obj.name
        elif len(invs_list) == len(inv_totals) and any((t or 0) > 0 for t in inv_totals):
            min_idx = min(range(len(inv_totals)), key=lambda i: inv_totals[i] or 0)
            detected_lowest_inv = invs_list[min_idx].name
    lowest_inverter_name = (
        (lowest_remark_obj.lowest_inverter_name if lowest_remark_obj and lowest_remark_obj.lowest_inverter_name else "")
        or detected_lowest_inv
    )

    site_remarks_history = (
        list(DgprLowestInverterRemark.objects.filter(site=site).order_by("-year", "-month")[:12])
        if site
        else []
    )
    return render(request, "dgpr/dashboard.html", {
        "sites": sites,
        "site": site,
        "is_dgpr_admin": is_dgpr_admin,
        "year": year,
        "month": month,
        "month_str": month_str,
        "month_name": month_name,
        "tab": tab,
        "report": report,
        "today": today,
        "deadline": deadline,
        "cutoff_info": cutoff_info,
        "is_cutoff_open": is_cutoff_open,
        "selected_date": selected_date,
        "can_edit_selected_date": can_edit_selected_date,
        "existing_record": existing_record,
        "daily_form": daily_form,
        "inverter_inputs": inverter_inputs,
        "day_tiles": day_tiles,
        "active_permissions": active_permissions,
        "permission_form": DgprDatePermissionForm(),
        "settings_form": settings_form,
        "import_form": DgprWorkbookImportForm(),
        "solar_pulse": solar_pulse,
        "period_mode": effective_mode,
        "available_months": available_months,
        "selected_month_strs": selected_month_strs,
        "selected_months_count": len(selected_month_strs),
        "from_month_str": from_month_str,
        "to_month_str": to_month_str,
        "lowest_remark": lowest_remark_obj.remark if lowest_remark_obj else "",
        "lowest_inverter_name": lowest_inverter_name,
        "site_remarks_history": site_remarks_history,
        "site_incharges": site_incharges,
        "default_filled_by": default_filled_by,
        "upload_logs": (
            list(DgprUploadLog.objects.select_related("site", "uploaded_by").order_by("-uploaded_at")[:50])
            if is_dgpr_admin
            else []
        ),
    })


@_dgpr_required
@require_POST
def save_daily(request):
    site = _get_site_or_404(request.POST.get("site"))
    if not can_access_dgpr(request.user, site=site):
        raise PermissionDenied

    month_str = request.POST.get("month") or timezone.localdate().strftime("%Y-%m")
    form = DgprDailyRecordForm(request.POST)
    if not form.is_valid():
        messages.error(request, f"Please check the entered numbers: {form.errors.as_text()}")
        return _dgpr_redirect(site.id, month_str, tab="filing")

    cleaned = form.cleaned_data
    target_date = cleaned["date"]
    now = timezone.localtime()
    if not can_user_edit_dgpr_date(request.user, site, target_date, now=now):
        deadline = GlobalSettings.get_solo().deadline
        messages.error(
            request,
            f"DPGR filing for {target_date:%d %b %Y} is locked (cutoff: {deadline:%H:%M} IST). "
            "Ask your administrator to grant permission for missed dates.",
        )
        return _dgpr_redirect(site.id, target_date.strftime("%Y-%m"), tab="filing", selected_date=target_date)

    inverters = list(DgprInverter.objects.filter(site=site, is_active=True).order_by("sr_no", "name"))
    parsed_entries = []
    errors = []
    for inv in inverters:
        raw_gen = (request.POST.get(f"inv_{inv.id}") or "").strip()
        raw_clean = (request.POST.get(f"clean_{inv.id}") or "").strip()
        try:
            gen_val = float(raw_gen)
            if gen_val < 0:
                raise ValueError
        except ValueError:
            errors.append(f"{inv.name}: enter a valid non-negative generation (kWh).")
            continue

        clean_val = None
        if raw_clean != "":
            try:
                clean_val = int(raw_clean)
                if clean_val < 0:
                    raise ValueError
            except ValueError:
                errors.append(f"{inv.name}: modules cleaned must be a non-negative whole number.")
                continue

        parsed_entries.append((inv, gen_val, clean_val))

    if errors:
        for err in errors:
            messages.error(request, err)
        return _dgpr_redirect(site.id, target_date.strftime("%Y-%m"), tab="filing", selected_date=target_date)

    filled_by_val = (
        (cleaned.get("filled_by") or "").strip()[:160]
        or request.user.get_full_name()
        or request.user.username
    )
    request.session["last_filled_by"] = filled_by_val
    request.session.modified = True

    cutoff_deadline = GlobalSettings.get_solo().deadline
    now_on_time = (now.date() == target_date and now.time().replace(tzinfo=None) <= cutoff_deadline)
    existing_rec = DgprDailyRecord.objects.filter(site=site, date=target_date).first()
    if existing_rec:
        if existing_rec.is_on_time:
            final_on_time = True
        elif existing_rec.filed_at is None:
            upd_local = timezone.localtime(existing_rec.updated_at)
            final_on_time = (upd_local.date() == target_date and upd_local.time().replace(tzinfo=None) <= cutoff_deadline)
        else:
            final_on_time = now_on_time
        final_filed_at = existing_rec.filed_at or now
    else:
        final_on_time = now_on_time
        final_filed_at = now

    with transaction.atomic():
        rec, _ = DgprDailyRecord.objects.update_or_create(
            site=site,
            date=target_date,
            defaults={
                "irradiation": cleaned["irradiation"],
                "net_billed": cleaned["net_billed"],
                "filled_by": filled_by_val,
                "best_inverter_reason": request.POST.get("best_inverter_reason", "").strip(),
                "worst_inverter_reason": request.POST.get("worst_inverter_reason", "").strip(),
                "is_on_time": final_on_time,
                "filed_at": final_filed_at,
                "updated_by": request.user,
            },
        )
        for inv, gen_val, clean_val in parsed_entries:
            DgprInverterGeneration.objects.update_or_create(
                daily_record=rec,
                inverter=inv,
                defaults={
                    "generation_kwh": gen_val,
                    "modules_cleaned": clean_val,
                },
            )

    messages.success(request, f"Saved DPGR entry for {site.name} ({rec.date:%d %b %Y}).")
    return _dgpr_redirect(site.id, rec.date.strftime("%Y-%m"), tab="filing", selected_date=rec.date)


@_dgpr_admin_required
@require_POST
def grant_permission(request):
    site = _get_site_or_404(request.POST.get("site"))
    month_str = request.POST.get("month") or timezone.localdate().strftime("%Y-%m")
    selected_date_raw = (request.POST.get("selected_date") or "").strip()
    selected_date = None
    if selected_date_raw:
        try:
            selected_date = datetime.strptime(selected_date_raw, "%Y-%m-%d").date()
        except ValueError:
            pass

    form = DgprDatePermissionForm(request.POST)
    if not form.is_valid():
        for err_list in form.errors.values():
            for err in err_list:
                messages.error(request, err)
        return _dgpr_redirect(site.id, month_str, tab="filing", selected_date=selected_date)

    cleaned = form.cleaned_data
    now = timezone.localtime()
    active_until = compute_grant_active_until_date(now=now)
    deadline = GlobalSettings.get_solo().deadline

    perm = DgprDatePermission.objects.create(
        site=site,
        allow_all_past=cleaned["allow_all_past"],
        start_date=cleaned["start_date"],
        end_date=cleaned["end_date"],
        selected_dates=cleaned.get("selected_dates", []),
        active_until_date=active_until,
        note=cleaned.get("note", "").strip(),
        granted_by=request.user,
        granted_at=now,
    )
    scope = (
        "all missed dates"
        if perm.allow_all_past
        else (f"{perm.start_date:%d %b %Y}" if perm.start_date == perm.end_date else f"{perm.start_date:%d %b %Y} to {perm.end_date:%d %b %Y}")
    )
    messages.success(
        request,
        f"Granted DPGR filing access for {site.name} ({scope}) until {active_until:%d %b %Y} {deadline:%H:%M} IST.",
    )
    return _dgpr_redirect(site.id, month_str, tab="filing", selected_date=selected_date)


@_dgpr_admin_required
@require_POST
def revoke_permission(request, permission_id):
    perm = get_object_or_404(DgprDatePermission, pk=permission_id)
    month_str = request.POST.get("month") or timezone.localdate().strftime("%Y-%m")
    perm.revoked_at = timezone.now()
    perm.save(update_fields=["revoked_at"])
    messages.info(request, f"Revoked missed-date DPGR permission for {perm.site.name}.")
    return _dgpr_redirect(perm.site_id, month_str, tab="filing")


@_dgpr_admin_required
@require_POST
def save_settings(request):
    _, site, year, month, month_str, month_name = _resolve_site_and_month(request)
    if not site:
        messages.error(request, "Create an active site first.")
        return redirect("manage-sites")

    form = DgprSettingsForm(request.POST)
    if not form.is_valid():
        messages.error(request, f"Please check settings values: {form.errors.as_text()}")
        return _dgpr_redirect(site.id, month_str, tab="settings")

    cleaned = form.cleaned_data
    with transaction.atomic():
        DgprSiteSetting.objects.update_or_create(
            site=site,
            defaults={"tariff_inr": cleaned["tariff_inr"]},
        )
        DgprMonthlyTarget.objects.update_or_create(
            site=site,
            year=year,
            month=month,
            defaults={
                "projected_pr": cleaned["projected_pr"],
                "projected_generation_kwh": cleaned["projected_generation_kwh"],
                "projected_gii": cleaned["projected_gii"],
            },
        )

    messages.success(request, f"Saved DPGR settings for {site.name} ({month_name}).")
    return _dgpr_redirect(site.id, month_str, tab="settings")


@_dgpr_admin_required
@require_POST
def upload_projection_sheet(request):
    _, site, year, month, month_str, month_name = _resolve_site_and_month(request)
    if not site:
        messages.error(request, "Create an active site first.")
        return redirect("manage-sites")

    uploaded = request.FILES.get("projection_file")
    if not uploaded:
        messages.error(request, "Please select an .xlsx projection workbook to upload.")
        return _dgpr_redirect(site.id, month_str, tab="settings")

    from dgpr.services.projections import parse_projection_workbook

    try:
        rows = parse_projection_workbook(uploaded)
    except Exception as exc:
        messages.error(request, f"Could not parse projection workbook: {exc}")
        return _dgpr_redirect(site.id, month_str, tab="settings")

    with transaction.atomic():
        for row in rows:
            DgprMonthlyTarget.objects.update_or_create(
                site=site,
                year=row["year"],
                month=row["month"],
                defaults={
                    "projected_pr": row["projected_pr"],
                    "projected_generation_kwh": row["projected_generation_kwh"],
                    "projected_gii": row["projected_gii"],
                },
            )

    years = sorted({r["year"] for r in rows})
    yr_span = f"{years[0]}–{years[-1]}" if len(years) > 1 else str(years[0])
    messages.success(
        request,
        f"Imported {len(rows)} monthly projections ({yr_span}) for {site.name}. Current month ({month_name}) targets are now active.",
    )
    return _dgpr_redirect(site.id, month_str, tab="settings")


@_dgpr_admin_required
@require_POST
def delete_projections(request):
    _, site, _, _, month_str, _ = _resolve_site_and_month(request)
    if not site:
        messages.error(request, "Create an active site first.")
        return redirect("manage-sites")

    deleted_count, _ = DgprMonthlyTarget.objects.filter(site=site).delete()
    if deleted_count:
        messages.success(request, f"Deleted all {deleted_count} monthly projection entries for {site.name}.")
    else:
        messages.info(request, f"No saved projections found for {site.name}.")
    return _dgpr_redirect(site.id, month_str, tab="settings")


@_dgpr_admin_required
def setup_view(request):
    sites, site, year, month, month_str, month_name = _resolve_site_and_month(request)
    if not site:
        messages.error(request, "Create an active site first.")
        return redirect("manage-sites")

    inverters = list(DgprInverter.objects.filter(site=site).order_by("sr_no", "name"))
    inv_form = DgprInverterForm(initial={"sr_no": len(inverters) + 1, "name": f"Inverter {len(inverters) + 1}", "module_wp_kw": 0.55})
    return render(request, "dgpr/setup.html", {
        "sites": sites,
        "site": site,
        "month_str": month_str,
        "month_name": month_name,
        "inv_form": inv_form,
        "inverters": inverters,
        "import_form": DgprWorkbookImportForm(),
    })


@_dgpr_admin_required
@require_POST
def add_inverter(request):
    site = _get_site_or_404(request.POST.get("site"))
    month_str = request.POST.get("month") or timezone.localdate().strftime("%Y-%m")
    form = DgprInverterForm(request.POST)
    if form.is_valid():
        inv = form.save(commit=False)
        inv.site = site
        inv.save()
        messages.success(request, f"Added/updated '{inv.name}' for {site.name} (DC: {inv.dc_capacity:.1f} kWp).")
    else:
        messages.error(request, f"Invalid inverter values: {form.errors.as_text()}")
    return redirect(f"{reverse('dgpr:setup')}?site={site.id}&month={month_str}")


@_dgpr_admin_required
@require_POST
def delete_inverter(request, inverter_id):
    inv = get_object_or_404(DgprInverter, pk=inverter_id)
    site_id = inv.site_id
    month_str = request.POST.get("month") or timezone.localdate().strftime("%Y-%m")
    name = inv.name
    inv.delete()
    messages.success(request, f"Removed inverter '{name}'.")
    return redirect(f"{reverse('dgpr:setup')}?site={site_id}&month={month_str}")


@_dgpr_admin_required
@require_POST
def import_excel(request):
    site = _get_site_or_404(request.POST.get("site"))
    month_str = request.POST.get("month") or timezone.localdate().strftime("%Y-%m")
    from_tab = (request.POST.get("from_tab") or "").strip()
    err_redirect = _dgpr_redirect(site.id, month_str, tab="upload") if from_tab == "upload" else redirect(f"{reverse('dgpr:setup')}?site={site.id}&month={month_str}")
    form = DgprWorkbookImportForm(request.POST, request.FILES)
    if not form.is_valid():
        messages.error(request, "Please select an Excel or CSV file.", extra_tags="upload-popup")
        return err_redirect

    uploaded_file = form.cleaned_data["file"]
    file_name = (getattr(uploaded_file, "name", "") or "uploaded-sheet")[:255]
    file_size_kb = max(1, int(round((getattr(uploaded_file, "size", 0) or 0) / 1024))) if getattr(uploaded_file, "size", 0) else 0

    try:
        res = import_dgpr_generation_sheet(site=site, uploaded_file=uploaded_file, user=request.user)
    except Exception as exc:
        DgprUploadLog.objects.create(
            site=site,
            uploaded_by=request.user,
            file_name=file_name,
            file_size_kb=file_size_kb,
            target_month=month_str[:7],
            status=DgprUploadLog.STATUS_FAILED,
            notes=str(exc),
        )
        messages.error(request, f"Import failed: {exc}", extra_tags="upload-popup")
        return err_redirect

    imported_month = f"{res['year']}-{res['month']:02d}"
    DgprUploadLog.objects.create(
        site=site,
        uploaded_by=request.user,
        file_name=file_name,
        file_size_kb=file_size_kb,
        target_month=imported_month,
        inverters_count=int(res.get("inverters") or 0),
        days_count=int(res.get("days") or 0),
        status=DgprUploadLog.STATUS_SUCCESS,
        notes=f"Imported {res['inverters']} inverter(s) and {res['days']} day(s)",
    )
    messages.success(
        request,
        f"Imported {res['inverters']} inverter(s) and {res['days']} day(s) into {site.name} ({imported_month}).",
        extra_tags="upload-popup",
    )
    return _dgpr_redirect(site.id, imported_month, tab="generation")


@login_required
def export_xlsx(request):
    if is_stakeholder(request.user):
        raw_site = (request.GET.get("site") or "").strip()
        allowed = stakeholder_sites_qs(request.user)
        site = allowed.filter(pk=raw_site).first() if raw_site.isdigit() else allowed.first()
        if not site:
            raise PermissionDenied
        raw_month = (request.GET.get("month") or "").strip()
        today = timezone.localdate()
        year, month = today.year, today.month
        if raw_month:
            try:
                dt = datetime.strptime(raw_month, "%Y-%m")
                year, month = dt.year, dt.month
            except ValueError:
                pass
        return dgpr_excel_response(site, year, month)
    if not can_access_dgpr(request.user):
        raise PermissionDenied
    _, site, year, month, _, _ = _resolve_site_and_month(request)
    if not site:
        raise PermissionDenied
    return dgpr_excel_response(site, year, month)


@_dgpr_required
@require_POST
def save_lowest_inverter_remark(request):
    _, site, year, month, month_str, month_name = _resolve_site_and_month(request)
    if not site:
        messages.error(request, "No active site selected.")
        return redirect("dgpr:dashboard")

    remark = request.POST.get("remark", "").strip()
    lowest_inv = request.POST.get("lowest_inverter_name", "").strip()[:120]
    DgprLowestInverterRemark.objects.update_or_create(
        site=site,
        year=year,
        month=month,
        defaults={
            "lowest_inverter_name": lowest_inv,
            "remark": remark,
            "updated_by": request.user,
        },
    )
    messages.success(request, f"Saved lowest performing inverter remark for {site.name} ({month_name}).")
    return _dgpr_redirect(site.id, month_str, tab="remarks")


@_dgpr_required
@require_POST
def toggle_alert_status(request):
    from django.utils.http import url_has_allowed_host_and_scheme
    from .models import DgprAlertResolution

    site = _get_site_or_404(request.POST.get("site_id"))
    if not request.user.is_staff and not can_access_dgpr(request.user, site=site):
        raise PermissionDenied

    raw_date = (request.POST.get("alert_date") or "").strip()
    alert_type = (request.POST.get("alert_type") or "net_billed_diff").strip()[:40]
    try:
        alert_date = datetime.strptime(raw_date, "%Y-%m-%d").date()
    except ValueError:
        messages.error(request, "Invalid alert date.")
        return redirect("dashboard")

    raw_status = request.POST.get("status")
    is_resolved = raw_status == "1"
    note = (request.POST.get("note") or "").strip()[:500]

    DgprAlertResolution.objects.update_or_create(
        site=site,
        alert_date=alert_date,
        alert_type=alert_type,
        defaults={
            "is_resolved": is_resolved,
            "note": note,
            "updated_by": request.user,
        },
    )
    status_lbl = "Resolved" if is_resolved else "Not Resolved"
    messages.success(request, f"Marked DGPR alert for {site.name} ({alert_date:%d %b %Y}) as {status_lbl}.")

    next_url = (request.POST.get("next") or request.META.get("HTTP_REFERER") or "").strip()
    if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        return redirect(next_url)
    return redirect("dashboard")
