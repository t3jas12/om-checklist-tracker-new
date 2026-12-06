from datetime import timedelta

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string
from django.utils import timezone

from checklist.models import Site
from checklist.services.exports import build_range_excel_bytes
from dgpr.services.exports import build_dgpr_excel_bytes
from reports.models import DailyReportLog, DailyReportRecipient, DailyReportSettings
from reports.services.digest import build_daily_digest, build_weekly_digest


XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _slugify_filename(name):
    return "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in (name or "").strip()).strip("_") or "Site"


def build_digest_subject(digest):
    d_str = digest["target_date"].strftime("%d %b %Y")
    parts = []
    if digest["include_checklist"] and digest["checklist"]:
        cl = digest["checklist"]
        parts.append(f"Checklist {cl['sites_complete']}/{cl['sites_total']} Complete")
        if cl["total_non_op"] > 0:
            parts.append(f"{cl['total_non_op']} Non-Op")
    if digest["include_dgpr"] and digest["dgpr"] and digest["dgpr"]["sites_total"] > 0:
        dg = digest["dgpr"]
        parts.append(f"DGPR {dg['total_plant_gen_kwh']:.1f} kWh")
    summary_tail = " · ".join(parts) if parts else "Daily Report"
    return f"[O&M Daily Summary] {d_str} — {summary_tail}"


def build_digest_attachments(digest, *, attach_checklist_excel=True, attach_dgpr_excel=True):
    """Return list of `(filename, bytes, mimetype)` tuples for Excel attachments."""
    attachments = []
    target_date = digest["target_date"]

    if attach_checklist_excel and digest["include_checklist"] and digest["checklist_submissions"]:
        scoped_sites = digest["sites"]
        single_site = scoped_sites[0] if len(scoped_sites) == 1 else None
        site_slug = _slugify_filename(single_site.name) if single_site else "All_Sites"
        xlsx_bytes = build_range_excel_bytes(
            digest["checklist_submissions"],
            single_site,
            target_date,
            target_date,
        )
        attachments.append((
            f"Checklist_{site_slug}_{target_date:%Y-%m-%d}.xlsx",
            xlsx_bytes,
            XLSX_MIME,
        ))

    if attach_dgpr_excel and digest["include_dgpr"] and digest["dgpr_sites"]:
        for site in digest["dgpr_sites"]:
            site_slug = _slugify_filename(site.name)
            xlsx_bytes = build_dgpr_excel_bytes(site, target_date.year, target_date.month)
            attachments.append((
                f"DGPR_{site_slug}_{target_date:%Y-%m}.xlsx",
                xlsx_bytes,
                XLSX_MIME,
            ))

    return attachments


def render_digest_email(
    digest,
    *,
    recipient_name="",
    scope_label="All active sites",
    attach_checklist_excel=True,
    attach_dgpr_excel=True,
):
    attachments = build_digest_attachments(
        digest,
        attach_checklist_excel=attach_checklist_excel,
        attach_dgpr_excel=attach_dgpr_excel,
    )
    attachments_list = [att[0] for att in attachments]
    ctx = {
        "digest": digest,
        "recipient_name": recipient_name,
        "scope_label": scope_label,
        "attachments_list": attachments_list,
    }
    subject = build_digest_subject(digest)
    text_body = render_to_string("reports/daily_digest_email.txt", ctx)
    html_body = render_to_string("reports/daily_digest_email.html", ctx)
    return subject, text_body, html_body, attachments


def send_digest_to_recipient(
    recipient_email,
    target_date,
    *,
    sites=None,
    include_checklist=True,
    include_dgpr=True,
    attach_checklist_excel=True,
    attach_dgpr_excel=True,
    trigger_source=DailyReportLog.TriggerSource.SCHEDULED,
    recipient_name="",
    scope_label=None,
    send_when_no_submissions=True,
):
    digest = build_daily_digest(
        target_date,
        sites=sites,
        include_checklist=include_checklist,
        include_dgpr=include_dgpr,
    )

    if (
        not send_when_no_submissions
        and not digest["has_any_data"]
        and trigger_source == DailyReportLog.TriggerSource.SCHEDULED
    ):
        DailyReportLog.objects.create(
            report_date=target_date,
            recipient_email=recipient_email,
            trigger_source=trigger_source,
            status=DailyReportLog.Status.SKIPPED,
            subject=build_digest_subject(digest),
            details="Skipped: no checklist or DGPR submissions for today.",
        )
        return DailyReportLog.Status.SKIPPED, "No submissions for today."

    resolved_scope = scope_label
    if not resolved_scope:
        if sites is None:
            resolved_scope = "All active sites"
        else:
            names = [s.name for s in sites]
            resolved_scope = ", ".join(names) if names else "No sites"

    subject, text_body, html_body, attachments = render_digest_email(
        digest,
        recipient_name=recipient_name,
        scope_label=resolved_scope,
        attach_checklist_excel=attach_checklist_excel,
        attach_dgpr_excel=attach_dgpr_excel,
    )

    report_parts = []
    if include_checklist:
        report_parts.append("Checklist")
    if include_dgpr:
        report_parts.append("DGPR")
    details = f"{' + '.join(report_parts)} · {len(attachments)} attachment(s)"

    try:
        msg = EmailMultiAlternatives(
            subject=subject,
            body=text_body,
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=[recipient_email],
        )
        msg.attach_alternative(html_body, "text/html")
        for filename, content, mimetype in attachments:
            msg.attach(filename, content, mimetype)
        msg.send(fail_silently=False)

        DailyReportLog.objects.create(
            report_date=target_date,
            recipient_email=recipient_email,
            trigger_source=trigger_source,
            status=DailyReportLog.Status.SENT,
            subject=subject,
            details=details,
        )
        return DailyReportLog.Status.SENT, ""
    except Exception as exc:
        DailyReportLog.objects.create(
            report_date=target_date,
            recipient_email=recipient_email,
            trigger_source=trigger_source,
            status=DailyReportLog.Status.FAILED,
            subject=subject,
            details=details,
            error_message=str(exc),
        )
        return DailyReportLog.Status.FAILED, str(exc)


def dispatch_daily_reports(
    target_date=None,
    *,
    trigger_source=DailyReportLog.TriggerSource.SCHEDULED,
    force=False,
    now=None,
):
    """
    Dispatch daily summary emails to all active configured recipients.
    When `trigger_source == 'scheduled'` and `force=False`, enforces:
      1. `DailyReportSettings.enabled` is True
      2. Current IST time >= `DailyReportSettings.send_time`
      3. Idempotency via `DailyReportLog` (never sends duplicate scheduled mail for same date/email)
    """
    now_local = timezone.localtime(now) if now is not None else timezone.localtime()
    if target_date is None:
        target_date = now_local.date()

    settings_obj = DailyReportSettings.get_solo()

    if trigger_source == DailyReportLog.TriggerSource.SCHEDULED and not force:
        if not settings_obj.enabled:
            return {"status": "disabled", "sent": 0, "failed": 0, "skipped": 0}
        if now_local.time().replace(tzinfo=None) < settings_obj.send_time:
            return {"status": "before_send_time", "sent": 0, "failed": 0, "skipped": 0}

    recipients = list(DailyReportRecipient.objects.filter(is_active=True).prefetch_related("sites"))
    if not recipients:
        return {"status": "no_recipients", "sent": 0, "failed": 0, "skipped": 0}

    sent_count = 0
    failed_count = 0
    skipped_count = 0

    for rec in recipients:
        inc_cl = settings_obj.include_checklist and rec.receive_checklist
        inc_dgpr = settings_obj.include_dgpr and rec.receive_dgpr
        scoped_sites = rec.target_sites()

        if not (inc_cl or inc_dgpr) or not scoped_sites:
            skipped_count += 1
            continue

        if trigger_source == DailyReportLog.TriggerSource.SCHEDULED and not force:
            already_sent = DailyReportLog.objects.filter(
                report_date=target_date,
                report_kind=DailyReportLog.ReportKind.DAILY,
                recipient_email=rec.email,
                trigger_source=DailyReportLog.TriggerSource.SCHEDULED,
                status=DailyReportLog.Status.SENT,
            ).exists()
            if already_sent:
                skipped_count += 1
                continue

        status, _ = send_digest_to_recipient(
            rec.email,
            target_date,
            sites=scoped_sites,
            include_checklist=inc_cl,
            include_dgpr=inc_dgpr,
            attach_checklist_excel=settings_obj.attach_checklist_excel,
            attach_dgpr_excel=settings_obj.attach_dgpr_excel,
            trigger_source=trigger_source,
            recipient_name=rec.name,
            scope_label=rec.scope_display(),
            send_when_no_submissions=settings_obj.send_when_no_submissions,
        )
        if status == DailyReportLog.Status.SENT:
            sent_count += 1
        elif status == DailyReportLog.Status.FAILED:
            failed_count += 1
        else:
            skipped_count += 1

    return {
        "status": "completed",
        "sent": sent_count,
        "failed": failed_count,
        "skipped": skipped_count,
    }


def build_weekly_subject(digest):
    s_str = digest["start_date"].strftime("%d %b")
    e_str = digest["end_date"].strftime("%d %b %Y")
    parts = []
    if digest["include_checklist"] and digest["checklist"]:
        cl = digest["checklist"]
        parts.append(f"Checklist {cl['total_days_complete']}/{cl['total_possible_site_days']} Site-Days")
        if cl["total_non_op"] > 0:
            parts.append(f"{cl['total_non_op']} Non-Op")
    if digest["include_dgpr"] and digest["dgpr"] and digest["dgpr"]["sites_total"] > 0:
        dg = digest["dgpr"]
        parts.append(f"DGPR {dg['total_plant_gen_kwh']:.1f} kWh")
    summary_tail = " · ".join(parts) if parts else "Weekly Report"
    return f"[O&M Weekly Summary] {s_str}–{e_str} — {summary_tail}"


def build_weekly_attachments(digest, *, attach_checklist_excel=True, attach_dgpr_excel=True):
    attachments = []
    start_date = digest["start_date"]
    end_date = digest["end_date"]

    if attach_checklist_excel and digest["include_checklist"] and digest["checklist_submissions"]:
        scoped_sites = digest["sites"]
        single_site = scoped_sites[0] if len(scoped_sites) == 1 else None
        site_slug = _slugify_filename(single_site.name) if single_site else "All_Sites"
        xlsx_bytes = build_range_excel_bytes(
            digest["checklist_submissions"],
            single_site,
            start_date,
            end_date,
        )
        attachments.append((
            f"Checklist_Weekly_{site_slug}_{start_date:%Y-%m-%d}_to_{end_date:%Y-%m-%d}.xlsx",
            xlsx_bytes,
            XLSX_MIME,
        ))

    if attach_dgpr_excel and digest["include_dgpr"] and digest["dgpr_sites"]:
        month_keys = sorted({(start_date.year, start_date.month), (end_date.year, end_date.month)})
        for site in digest["dgpr_sites"]:
            site_slug = _slugify_filename(site.name)
            for y, m in month_keys:
                xlsx_bytes = build_dgpr_excel_bytes(site, y, m)
                attachments.append((
                    f"DGPR_{site_slug}_{y}-{m:02d}.xlsx",
                    xlsx_bytes,
                    XLSX_MIME,
                ))

    return attachments


def render_weekly_email(
    digest,
    *,
    recipient_name="",
    scope_label="All active sites",
    attach_checklist_excel=True,
    attach_dgpr_excel=True,
):
    attachments = build_weekly_attachments(
        digest,
        attach_checklist_excel=attach_checklist_excel,
        attach_dgpr_excel=attach_dgpr_excel,
    )
    attachments_list = [att[0] for att in attachments]
    ctx = {
        "digest": digest,
        "recipient_name": recipient_name,
        "scope_label": scope_label,
        "attachments_list": attachments_list,
    }
    subject = build_weekly_subject(digest)
    text_body = render_to_string("reports/weekly_digest_email.txt", ctx)
    html_body = render_to_string("reports/weekly_digest_email.html", ctx)
    return subject, text_body, html_body, attachments


def send_weekly_digest_to_recipient(
    recipient_email,
    end_date,
    *,
    log_date=None,
    sites=None,
    include_checklist=True,
    include_dgpr=True,
    attach_checklist_excel=True,
    attach_dgpr_excel=True,
    trigger_source=DailyReportLog.TriggerSource.SCHEDULED,
    recipient_name="",
    scope_label=None,
    send_when_no_submissions=True,
):
    digest = build_weekly_digest(
        end_date,
        sites=sites,
        include_checklist=include_checklist,
        include_dgpr=include_dgpr,
    )
    record_date = log_date or end_date

    if (
        not send_when_no_submissions
        and not digest["has_any_data"]
        and trigger_source == DailyReportLog.TriggerSource.SCHEDULED
    ):
        DailyReportLog.objects.create(
            report_date=record_date,
            report_kind=DailyReportLog.ReportKind.WEEKLY,
            recipient_email=recipient_email,
            trigger_source=trigger_source,
            status=DailyReportLog.Status.SKIPPED,
            subject=build_weekly_subject(digest),
            details="Skipped weekly: no submissions in 7-day window.",
        )
        return DailyReportLog.Status.SKIPPED, "No submissions in 7-day window."

    resolved_scope = scope_label
    if not resolved_scope:
        if sites is None:
            resolved_scope = "All active sites"
        else:
            names = [s.name for s in sites]
            resolved_scope = ", ".join(names) if names else "No sites"

    subject, text_body, html_body, attachments = render_weekly_email(
        digest,
        recipient_name=recipient_name,
        scope_label=resolved_scope,
        attach_checklist_excel=attach_checklist_excel,
        attach_dgpr_excel=attach_dgpr_excel,
    )

    report_parts = []
    if include_checklist:
        report_parts.append("Checklist")
    if include_dgpr:
        report_parts.append("DGPR")
    details = f"Weekly ({' + '.join(report_parts)}) · {len(attachments)} attachment(s)"

    try:
        msg = EmailMultiAlternatives(
            subject=subject,
            body=text_body,
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=[recipient_email],
        )
        msg.attach_alternative(html_body, "text/html")
        for filename, content, mimetype in attachments:
            msg.attach(filename, content, mimetype)
        msg.send(fail_silently=False)

        DailyReportLog.objects.create(
            report_date=record_date,
            report_kind=DailyReportLog.ReportKind.WEEKLY,
            recipient_email=recipient_email,
            trigger_source=trigger_source,
            status=DailyReportLog.Status.SENT,
            subject=subject,
            details=details,
        )
        return DailyReportLog.Status.SENT, ""
    except Exception as exc:
        DailyReportLog.objects.create(
            report_date=record_date,
            report_kind=DailyReportLog.ReportKind.WEEKLY,
            recipient_email=recipient_email,
            trigger_source=trigger_source,
            status=DailyReportLog.Status.FAILED,
            subject=subject,
            details=details,
            error_message=str(exc),
        )
        return DailyReportLog.Status.FAILED, str(exc)


def dispatch_weekly_reports(
    end_date=None,
    *,
    trigger_source=DailyReportLog.TriggerSource.SCHEDULED,
    force=False,
    now=None,
):
    """
    Dispatch the 7-day weekly summary (ending yesterday by default) on the configured
    day of week (Monday by default) at or after `weekly_send_time` (IST).
    """
    now_local = timezone.localtime(now) if now is not None else timezone.localtime()
    run_date = now_local.date()
    if end_date is None:
        end_date = run_date - timedelta(days=1)

    settings_obj = DailyReportSettings.get_solo()

    if trigger_source == DailyReportLog.TriggerSource.SCHEDULED and not force:
        if not settings_obj.weekly_enabled:
            return {"status": "disabled", "sent": 0, "failed": 0, "skipped": 0}
        if now_local.weekday() != settings_obj.weekly_day:
            return {"status": "wrong_weekday", "sent": 0, "failed": 0, "skipped": 0}
        if now_local.time().replace(tzinfo=None) < settings_obj.weekly_send_time:
            return {"status": "before_send_time", "sent": 0, "failed": 0, "skipped": 0}

    recipients = list(
        DailyReportRecipient.objects.filter(is_active=True, receive_weekly=True).prefetch_related("sites")
    )
    if not recipients:
        return {"status": "no_recipients", "sent": 0, "failed": 0, "skipped": 0}

    sent_count = 0
    failed_count = 0
    skipped_count = 0

    for rec in recipients:
        inc_cl = settings_obj.include_checklist and rec.receive_checklist
        inc_dgpr = settings_obj.include_dgpr and rec.receive_dgpr
        scoped_sites = rec.target_sites()

        if not (inc_cl or inc_dgpr) or not scoped_sites:
            skipped_count += 1
            continue

        if trigger_source == DailyReportLog.TriggerSource.SCHEDULED and not force:
            already_sent = DailyReportLog.objects.filter(
                report_date=run_date,
                report_kind=DailyReportLog.ReportKind.WEEKLY,
                recipient_email=rec.email,
                trigger_source=DailyReportLog.TriggerSource.SCHEDULED,
                status=DailyReportLog.Status.SENT,
            ).exists()
            if already_sent:
                skipped_count += 1
                continue

        status, _ = send_weekly_digest_to_recipient(
            rec.email,
            end_date,
            log_date=run_date,
            sites=scoped_sites,
            include_checklist=inc_cl,
            include_dgpr=inc_dgpr,
            attach_checklist_excel=settings_obj.attach_checklist_excel,
            attach_dgpr_excel=settings_obj.attach_dgpr_excel,
            trigger_source=trigger_source,
            recipient_name=rec.name,
            scope_label=rec.scope_display(),
            send_when_no_submissions=settings_obj.send_when_no_submissions,
        )
        if status == DailyReportLog.Status.SENT:
            sent_count += 1
        elif status == DailyReportLog.Status.FAILED:
            failed_count += 1
        else:
            skipped_count += 1

    return {
        "status": "completed",
        "sent": sent_count,
        "failed": failed_count,
        "skipped": skipped_count,
    }
