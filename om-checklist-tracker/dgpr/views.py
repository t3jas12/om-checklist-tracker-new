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

from checklist.models import Site

from .forms import (
    DgprDailyRecordForm,
    DgprInverterForm,
    DgprSettingsForm,
    DgprWorkbookImportForm,
)
from .models import (
    DgprDailyRecord,
    DgprInverter,
    DgprInverterGeneration,
    DgprMonthlyTarget,
    DgprSiteSetting,
    can_access_dgpr,
)
from .services.calculations import compute_monthly_dgpr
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


def _resolve_site_and_month(request):
    sites = list(Site.objects.filter(active=True).order_by("name"))
    if not sites:
        sites = list(Site.objects.order_by("name"))
    site_id = request.GET.get("site") or request.POST.get("site")
    site = next((s for s in sites if str(s.id) == str(site_id)), None) or (sites[0] if sites else None)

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
    tab = request.GET.get("tab") or "filing"
    valid_tabs = {"filing", "generation", "diff_avg", "kwh_kwpdc", "loss_avg", "loss_top", "daily_cuf", "summary", "settings"}
    if tab not in valid_tabs:
        tab = "filing"

    report = compute_monthly_dgpr(site, year, month) if site else None
    today = timezone.localdate()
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
    if existing_record:
        daily_form = DgprDailyRecordForm(instance=existing_record)
        inv_val_map = {
            ig.inverter_id: ig.generation_kwh
            for ig in existing_record.inverter_generations.all()
        }
    else:
        daily_form = DgprDailyRecordForm(initial={"date": selected_date})
        inv_val_map = {}

    inverter_inputs = [
        {"inverter": inv, "kwh": inv_val_map.get(inv.id, "")}
        for inv in (report["inverters"] if report else [])
    ]

    logged_set = set(report["logged_dates"]) if report else set()
    days_in_month = calendar.monthrange(year, month)[1]
    day_tiles = [
        {
            "day": d_num,
            "date": date(year, month, d_num),
            "is_logged": date(year, month, d_num) in logged_set,
            "is_selected": date(year, month, d_num) == selected_date,
        }
        for d_num in range(1, days_in_month + 1)
    ]

    settings_form = DgprSettingsForm(
        initial={
            "tariff_inr": report["tariff"] if report else None,
            "projected_pr": report["projected_pr"] if report else None,
            "projected_generation_kwh": report["projected_generation_kwh"] if report else None,
            "projected_gii": report["projected_gii"] if report else None,
        }
    )

    return render(request, "dgpr/dashboard.html", {
        "sites": sites,
        "site": site,
        "year": year,
        "month": month,
        "month_str": month_str,
        "month_name": month_name,
        "tab": tab,
        "report": report,
        "selected_date": selected_date,
        "existing_record": existing_record,
        "daily_form": daily_form,
        "inverter_inputs": inverter_inputs,
        "day_tiles": day_tiles,
        "settings_form": settings_form,
    })


@_dgpr_required
@require_POST
def save_daily(request):
    site = get_object_or_404(Site, pk=request.POST.get("site"))
    month_str = request.POST.get("month") or timezone.localdate().strftime("%Y-%m")
    form = DgprDailyRecordForm(request.POST)
    if not form.is_valid():
        messages.error(request, f"Please check the entered numbers: {form.errors.as_text()}")
        return _dgpr_redirect(site.id, month_str, tab="filing")

    cleaned = form.cleaned_data
    with transaction.atomic():
        rec, _ = DgprDailyRecord.objects.update_or_create(
            site=site,
            date=cleaned["date"],
            defaults={
                "irradiation": cleaned["irradiation"],
                "net_billed": cleaned["net_billed"],
                "updated_by": request.user,
            },
        )
        for inv in DgprInverter.objects.filter(site=site, is_active=True):
            raw = (request.POST.get(f"inv_{inv.id}") or "").strip()
            if raw != "":
                try:
                    DgprInverterGeneration.objects.update_or_create(
                        daily_record=rec,
                        inverter=inv,
                        defaults={"generation_kwh": float(raw)},
                    )
                except ValueError:
                    pass

    messages.success(request, f"Saved DGPR entry for {site.name} ({rec.date}).")
    return _dgpr_redirect(site.id, rec.date.strftime("%Y-%m"), tab="filing", selected_date=rec.date)


@_dgpr_required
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

    messages.success(request, f"Saved DGPR settings for {site.name} ({month_name}).")
    return _dgpr_redirect(site.id, month_str, tab="settings")


@_dgpr_required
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


@_dgpr_required
@require_POST
def add_inverter(request):
    site = get_object_or_404(Site, pk=request.POST.get("site"))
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


@_dgpr_required
@require_POST
def delete_inverter(request, inverter_id):
    inv = get_object_or_404(DgprInverter, pk=inverter_id)
    site_id = inv.site_id
    month_str = request.POST.get("month") or timezone.localdate().strftime("%Y-%m")
    name = inv.name
    inv.delete()
    messages.success(request, f"Removed inverter '{name}'.")
    return redirect(f"{reverse('dgpr:setup')}?site={site_id}&month={month_str}")


@_dgpr_required
@require_POST
def import_excel(request):
    site = get_object_or_404(Site, pk=request.POST.get("site"))
    month_str = request.POST.get("month") or timezone.localdate().strftime("%Y-%m")
    form = DgprWorkbookImportForm(request.POST, request.FILES)
    if not form.is_valid():
        messages.error(request, "Please select an Excel or CSV file.")
        return redirect(f"{reverse('dgpr:setup')}?site={site.id}&month={month_str}")

    try:
        res = import_dgpr_generation_sheet(site=site, uploaded_file=form.cleaned_data["file"], user=request.user)
    except Exception as exc:
        messages.error(request, f"Import failed: {exc}")
        return redirect(f"{reverse('dgpr:setup')}?site={site.id}&month={month_str}")

    imported_month = f"{res['year']}-{res['month']:02d}"
    messages.success(request, f"Imported {res['inverters']} inverter(s) and {res['days']} day(s) into {site.name} ({imported_month}).")
    return _dgpr_redirect(site.id, imported_month, tab="generation")


@_dgpr_required
def export_xlsx(request):
    _, site, year, month, _, _ = _resolve_site_and_month(request)
    if not site:
        raise PermissionDenied
    return dgpr_excel_response(site, year, month)
