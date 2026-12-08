from datetime import datetime, timedelta

from django.conf import settings as django_settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required, user_passes_test
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.templatetags.static import static
from django.utils import timezone
from django.views.decorators.http import require_POST

from checklist.models import Site
from reports.forms import DailyReportRecipientForm, DailyReportSettingsForm, TestMailForm
from reports.models import DailyReportLog, DailyReportRecipient, DailyReportSettings
from reports.services.digest import build_daily_digest, build_monthly_digest, build_weekly_digest
from reports.services.mailer import (
    dispatch_daily_reports,
    dispatch_monthly_reports,
    dispatch_weekly_reports,
    previous_month_year_month,
    render_digest_email,
    render_monthly_email,
    render_weekly_email,
    resolve_daily_report_dates,
    send_digest_to_recipient,
)


def is_admin(user):
    return user.is_authenticated and user.is_staff


@login_required
@user_passes_test(is_admin)
def mail_settings(request):
    settings_obj = DailyReportSettings.get_solo()
    settings_form = DailyReportSettingsForm(instance=settings_obj)
    recipient_form = DailyReportRecipientForm()
    test_form = TestMailForm(
        initial={
            "test_email": request.user.email or "",
            "target_date": timezone.localdate(),
        }
    )

    if request.method == "POST":
        if "save_mail_settings" in request.POST:
            settings_form = DailyReportSettingsForm(request.POST, instance=settings_obj)
            if settings_form.is_valid():
                obj = settings_form.save(commit=False)
                obj.updated_by = request.user
                obj.save()
                messages.success(request, "Automated daily email settings updated.")
                return redirect("reports:mail-settings")

        elif "add_recipient" in request.POST:
            recipient_form = DailyReportRecipientForm(request.POST)
            if recipient_form.is_valid():
                rec = recipient_form.save()
                messages.success(request, f"Added recipient {rec.email}.")
                return redirect("reports:mail-settings")

        elif "send_test_mail" in request.POST:
            test_form = TestMailForm(request.POST)
            if test_form.is_valid():
                target_email = test_form.cleaned_data["test_email"]
                target_date = test_form.cleaned_data["target_date"] or timezone.localdate()
                checklist_date, dgpr_date = resolve_daily_report_dates(target_date, settings_obj)
                status, err = send_digest_to_recipient(
                    target_email,
                    target_date,
                    checklist_date=checklist_date,
                    dgpr_date=dgpr_date,
                    sites=list(Site.objects.filter(active=True).order_by("name")),
                    include_checklist=settings_obj.include_checklist,
                    include_dgpr=settings_obj.include_dgpr,
                    attach_checklist_excel=settings_obj.attach_checklist_excel,
                    attach_dgpr_excel=settings_obj.attach_dgpr_excel,
                    trigger_source=DailyReportLog.TriggerSource.TEST,
                    scope_label="All active sites (Test)",
                )
                if status == DailyReportLog.Status.SENT:
                    messages.success(request, f"Test summary for {target_date:%d/%m/%y} sent to {target_email}.")
                else:
                    messages.error(request, f"Failed to send test mail: {err}")
                return redirect("reports:mail-settings")

        elif "send_now" in request.POST:
            target_date = timezone.localdate()
            result = dispatch_daily_reports(
                target_date=target_date,
                trigger_source=DailyReportLog.TriggerSource.MANUAL,
                force=True,
            )
            if result["status"] == "no_recipients":
                messages.warning(request, "No active recipients configured.")
            elif result["failed"] > 0:
                messages.warning(
                    request,
                    f"Manual send finished: {result['sent']} sent, {result['failed']} failed, {result['skipped']} skipped.",
                )
            else:
                messages.success(
                    request,
                    f"Manual send finished: {result['sent']} sent, {result['skipped']} skipped.",
                )
            return redirect("reports:mail-settings")

        elif "send_weekly_now" in request.POST:
            end_date = timezone.localdate() - timedelta(days=1)
            result = dispatch_weekly_reports(
                end_date=end_date,
                trigger_source=DailyReportLog.TriggerSource.MANUAL,
                force=True,
            )
            if result["status"] == "no_recipients":
                messages.warning(request, "No active recipients configured for weekly reports.")
            elif result["failed"] > 0:
                messages.warning(
                    request,
                    f"Weekly manual send finished: {result['sent']} sent, {result['failed']} failed, {result['skipped']} skipped.",
                )
            else:
                messages.success(
                    request,
                    f"Weekly manual send finished (ending {end_date:%d/%m/%y}): {result['sent']} sent, {result['skipped']} skipped.",
                )
            return redirect("reports:mail-settings")

        elif "send_monthly_now" in request.POST:
            year, month = previous_month_year_month(timezone.localdate())
            result = dispatch_monthly_reports(
                year=year,
                month=month,
                trigger_source=DailyReportLog.TriggerSource.MANUAL,
                force=True,
            )
            if result["status"] == "no_recipients":
                messages.warning(request, "No active recipients configured for monthly reports.")
            elif result["failed"] > 0:
                messages.warning(
                    request,
                    f"Monthly manual send ({year}-{month:02d}) finished: {result['sent']} sent, {result['failed']} failed, {result['skipped']} skipped.",
                )
            else:
                messages.success(
                    request,
                    f"Monthly manual send ({year}-{month:02d}) finished: {result['sent']} sent, {result['skipped']} skipped.",
                )
            return redirect("reports:mail-settings")

    recipients = list(DailyReportRecipient.objects.prefetch_related("sites").order_by("email"))
    logs = list(DailyReportLog.objects.all()[:30])
    smtp_configured = bool(getattr(django_settings, "EMAIL_HOST", ""))

    return render(
        request,
        "reports/mail_settings.html",
        {
            "settings_obj": settings_obj,
            "settings_form": settings_form,
            "recipient_form": recipient_form,
            "test_form": test_form,
            "recipients": recipients,
            "logs": logs,
            "smtp_configured": smtp_configured,
            "email_backend": getattr(django_settings, "EMAIL_BACKEND", ""),
            "default_from_email": getattr(django_settings, "DEFAULT_FROM_EMAIL", ""),
            "today": timezone.localdate(),
        },
    )


@login_required
@user_passes_test(is_admin)
def edit_recipient(request, recipient_id):
    rec = get_object_or_404(DailyReportRecipient, pk=recipient_id)
    if request.method == "POST":
        form = DailyReportRecipientForm(request.POST, instance=rec)
        if form.is_valid():
            updated = form.save()
            messages.success(request, f"Updated recipient {updated.email}.")
            return redirect("reports:mail-settings")
    else:
        form = DailyReportRecipientForm(instance=rec)
    return render(
        request,
        "reports/edit_recipient.html",
        {
            "recipient": rec,
            "form": form,
        },
    )


@login_required
@user_passes_test(is_admin)
@require_POST
def toggle_recipient(request, recipient_id):
    rec = get_object_or_404(DailyReportRecipient, pk=recipient_id)
    rec.is_active = not rec.is_active
    rec.save(update_fields=["is_active"])
    state = "activated" if rec.is_active else "paused"
    messages.success(request, f"{rec.email} {state}.")
    return redirect("reports:mail-settings")


@login_required
@user_passes_test(is_admin)
@require_POST
def delete_recipient(request, recipient_id):
    rec = get_object_or_404(DailyReportRecipient, pk=recipient_id)
    email = rec.email
    rec.delete()
    messages.success(request, f"Removed recipient {email}.")
    return redirect("reports:mail-settings")


@login_required
@user_passes_test(is_admin)
def preview_digest(request):
    settings_obj = DailyReportSettings.get_solo()
    raw_date = (request.GET.get("date") or "").strip()
    if raw_date:
        try:
            target_date = datetime.strptime(raw_date, "%Y-%m-%d").date()
        except ValueError:
            target_date = timezone.localdate()
    else:
        target_date = timezone.localdate()

    checklist_date, dgpr_date = resolve_daily_report_dates(target_date, settings_obj)
    digest = build_daily_digest(
        target_date,
        include_checklist=settings_obj.include_checklist,
        include_dgpr=settings_obj.include_dgpr,
        checklist_date=checklist_date,
        dgpr_date=dgpr_date,
    )
    _, _, html_body, _ = render_digest_email(
        digest,
        recipient_name="Admin Preview",
        scope_label="All active sites",
        attach_checklist_excel=settings_obj.attach_checklist_excel,
        attach_dgpr_excel=settings_obj.attach_dgpr_excel,
        logo_src=static("company-logo-sunburst.png"),
    )
    return HttpResponse(html_body)


@login_required
@user_passes_test(is_admin)
def preview_monthly_digest(request):
    settings_obj = DailyReportSettings.get_solo()
    raw_month = (request.GET.get("month") or "").strip()
    if raw_month:
        try:
            dt = datetime.strptime(raw_month, "%Y-%m").date()
            year, month = dt.year, dt.month
        except ValueError:
            year, month = previous_month_year_month(timezone.localdate())
    else:
        year, month = previous_month_year_month(timezone.localdate())

    digest = build_monthly_digest(
        year,
        month,
        include_checklist=settings_obj.include_checklist,
        include_dgpr=settings_obj.include_dgpr,
    )
    _, _, html_body, _ = render_monthly_email(
        digest,
        recipient_name="Admin Preview",
        scope_label="All active sites",
        attach_checklist_excel=settings_obj.attach_checklist_excel,
        attach_dgpr_excel=settings_obj.attach_dgpr_excel,
        logo_src=static("company-logo-sunburst.png"),
    )
    return HttpResponse(html_body)


@login_required
@user_passes_test(is_admin)
def preview_weekly_digest(request):
    settings_obj = DailyReportSettings.get_solo()
    raw_date = (request.GET.get("date") or "").strip()
    if raw_date:
        try:
            end_date = datetime.strptime(raw_date, "%Y-%m-%d").date()
        except ValueError:
            end_date = timezone.localdate() - timedelta(days=1)
    else:
        end_date = timezone.localdate() - timedelta(days=1)

    digest = build_weekly_digest(
        end_date,
        include_checklist=settings_obj.include_checklist,
        include_dgpr=settings_obj.include_dgpr,
    )
    _, _, html_body, _ = render_weekly_email(
        digest,
        recipient_name="Admin Preview",
        scope_label="All active sites",
        attach_checklist_excel=settings_obj.attach_checklist_excel,
        attach_dgpr_excel=settings_obj.attach_dgpr_excel,
        logo_src=static("company-logo-sunburst.png"),
    )
    return HttpResponse(html_body)


@login_required
@user_passes_test(is_admin)
def preview_monthly_digest(request):
    settings_obj = DailyReportSettings.get_solo()
    raw_month = (request.GET.get("month") or "").strip()
    if raw_month:
        try:
            dt = datetime.strptime(raw_month, "%Y-%m").date()
            year, month = dt.year, dt.month
        except ValueError:
            year, month = previous_month_year_month(timezone.localdate())
    else:
        year, month = previous_month_year_month(timezone.localdate())

    digest = build_monthly_digest(
        year,
        month,
        include_checklist=settings_obj.include_checklist,
        include_dgpr=settings_obj.include_dgpr,
    )
    _, _, html_body, _ = render_monthly_email(
        digest,
        recipient_name="Admin Preview",
        scope_label="All active sites",
        attach_checklist_excel=settings_obj.attach_checklist_excel,
        attach_dgpr_excel=settings_obj.attach_dgpr_excel,
        logo_src=static("company-logo-sunburst.png"),
    )
    return HttpResponse(html_body)
