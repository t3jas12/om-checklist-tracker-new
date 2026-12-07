from datetime import timedelta
from email.mime.image import MIMEImage
from pathlib import Path

from django.conf import settings
from django.core.mail import EmailMultiAlternatives, SafeMIMEMultipart
from django.template.loader import render_to_string
from django.utils import timezone

from checklist.models import Site
from checklist.services.exports import build_range_excel_bytes
from dgpr.services.exports import build_dgpr_excel_bytes
from reports.models import DailyReportLog, DailyReportRecipient, DailyReportSettings
from reports.services.digest import (
    build_daily_digest,
    build_monthly_digest,
    build_weekly_digest,
    digest_needs_attention,
)


XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
LOGO_CID = "company-logo"


def _load_company_logo_bytes():
    logo_path = Path(settings.BASE_DIR) / "static" / "company-logo-sunburst.png"
    if logo_path.is_file():
        return logo_path.read_bytes()
    return None


class _RelatedEmailMultiAlternatives(EmailMultiAlternatives):
    """Wrap multipart/alternative inside multipart/related when inline CID images exist."""

    def __init__(self, *args, inline_images=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.inline_images = list(inline_images or [])

    def _create_alternatives(self, msg):
        msg = super()._create_alternatives(msg)
        if self.inline_images:
            encoding = self.encoding or settings.DEFAULT_CHARSET
            related_msg = SafeMIMEMultipart(_subtype="related", encoding=encoding)
            related_msg.attach(msg)
            for cid, data, subtype, filename in self.inline_images:
                img = MIMEImage(data, _subtype=subtype)
                img.add_header("Content-ID", f"<{cid}>")
                img.add_header("Content-Disposition", "inline", filename=filename)
                related_msg.attach(img)
            return related_msg
        return msg


def _build_digest_email_message(subject, text_body, html_body, recipient_email, attachments, logo_bytes):
    inline_images = [(LOGO_CID, logo_bytes, "png", "company-logo-sunburst.png")] if logo_bytes else []
    msg = _RelatedEmailMultiAlternatives(
        subject=subject,
        body=text_body,
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[recipient_email],
        inline_images=inline_images,
    )
    msg.attach_alternative(html_body, "text/html")
    for filename, content, mimetype in attachments:
        msg.attach(filename, content, mimetype)
    return msg


def _slugify_filename(name):
    return "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in (name or "").strip()).strip("_") or "Site"


def resolve_daily_report_dates(run_date, settings_obj):
    """Return `(checklist_date, dgpr_date)` for `run_date` using configured Today/Yesterday offsets."""
    cl_date = run_date - timedelta(days=int(getattr(settings_obj, "checklist_date_offset", 0) or 0))
    dg_date = run_date - timedelta(days=int(getattr(settings_obj, "dgpr_date_offset", 0) or 0))
    return cl_date, dg_date


def build_digest_subject(digest):
    d_str = digest["target_date"].strftime("%d/%m/%y")
    cl_date = digest.get("checklist_date", digest["target_date"])
    dg_date = digest.get("dgpr_date", digest["target_date"])
    dates_differ = cl_date != dg_date

    parts = []
    if digest["include_checklist"] and digest["checklist"]:
        cl = digest["checklist"]
        cl_tag = f" ({cl_date:%d/%m/%y})" if (dates_differ or cl_date != digest["target_date"]) else ""
        parts.append(f"Checklist{cl_tag} {cl['sites_complete']}/{cl['sites_total']} Complete")
        if cl["total_non_op"] > 0:
            parts.append(f"{cl['total_non_op']} Non-Op")
    if digest["include_dgpr"] and digest["dgpr"] and digest["dgpr"]["sites_total"] > 0:
        dg = digest["dgpr"]
        dg_tag = f" ({dg_date:%d/%m/%y})" if (dates_differ or dg_date != digest["target_date"]) else ""
        parts.append(f"DGPR{dg_tag} {dg['total_plant_gen_kwh']:.1f} kWh")
    summary_tail = " · ".join(parts) if parts else "Daily Report"
    return f"[O&M Daily Summary] {d_str} — {summary_tail}"


def build_digest_attachments(digest, *, attach_checklist_excel=True, attach_dgpr_excel=True):
    """Return list of `(filename, bytes, mimetype)` tuples for Excel attachments."""
    attachments = []
    checklist_date = digest.get("checklist_date", digest["target_date"])
    dgpr_date = digest.get("dgpr_date", digest["target_date"])

    if attach_checklist_excel and digest["include_checklist"] and digest["checklist_submissions"]:
        scoped_sites = digest["sites"]
        single_site = scoped_sites[0] if len(scoped_sites) == 1 else None
        site_slug = _slugify_filename(single_site.name) if single_site else "All_Sites"
        xlsx_bytes = build_range_excel_bytes(
            digest["checklist_submissions"],
            single_site,
            checklist_date,
            checklist_date,
        )
        attachments.append((
            f"Checklist_{site_slug}_{checklist_date:%Y-%m-%d}.xlsx",
            xlsx_bytes,
            XLSX_MIME,
        ))

    if attach_dgpr_excel and digest["include_dgpr"] and digest["dgpr_sites"]:
        for site in digest["dgpr_sites"]:
            site_slug = _slugify_filename(site.name)
            xlsx_bytes = build_dgpr_excel_bytes(site, dgpr_date.year, dgpr_date.month)
            attachments.append((
                f"DGPR_{site_slug}_{dgpr_date:%Y-%m}.xlsx",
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
    logo_src=f"cid:{LOGO_CID}",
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
        "logo_src": logo_src,
    }
    subject = build_digest_subject(digest)
    text_body = render_to_string("reports/daily_digest_email.txt", ctx)
    html_body = render_to_string("reports/daily_digest_email.html", ctx)
    return subject, text_body, html_body, attachments


def send_digest_to_recipient(
    recipient_email,
    target_date,
    *,
    checklist_date=None,
    dgpr_date=None,
    sites=None,
    include_checklist=True,
    include_dgpr=True,
    attach_checklist_excel=True,
    attach_dgpr_excel=True,
    trigger_source=DailyReportLog.TriggerSource.SCHEDULED,
    recipient_name="",
    scope_label=None,
    send_when_no_submissions=True,
    alert_only=False,
):
    resolved_cl_date = checklist_date or target_date
    resolved_dg_date = dgpr_date or target_date
    digest = build_daily_digest(
        target_date,
        sites=sites,
        include_checklist=include_checklist,
        include_dgpr=include_dgpr,
        checklist_date=resolved_cl_date,
        dgpr_date=resolved_dg_date,
    )

    if (
        alert_only
        and trigger_source == DailyReportLog.TriggerSource.SCHEDULED
        and not digest_needs_attention(digest, kind="daily")
    ):
        DailyReportLog.objects.create(
            report_date=target_date,
            recipient_email=recipient_email,
            trigger_source=trigger_source,
            status=DailyReportLog.Status.SKIPPED,
            subject=build_digest_subject(digest),
            details="Skipped (Alert-Only): all filings complete and zero faults.",
        )
        return DailyReportLog.Status.SKIPPED, "No faults or missing filings."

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

    logo_bytes = _load_company_logo_bytes()
    subject, text_body, html_body, attachments = render_digest_email(
        digest,
        recipient_name=recipient_name,
        scope_label=resolved_scope,
        attach_checklist_excel=attach_checklist_excel,
        attach_dgpr_excel=attach_dgpr_excel,
        logo_src=f"cid:{LOGO_CID}" if logo_bytes else "",
    )

    report_parts = []
    if include_checklist:
        report_parts.append(f"Checklist ({resolved_cl_date:%d/%m/%y})")
    if include_dgpr:
        report_parts.append(f"DGPR ({resolved_dg_date:%d/%m/%y})")
    details = f"{' + '.join(report_parts)} · {len(attachments)} attachment(s)"

    try:
        msg = _build_digest_email_message(
            subject,
            text_body,
            html_body,
            recipient_email,
            attachments,
            logo_bytes,
        )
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
    checklist_date, dgpr_date = resolve_daily_report_dates(target_date, settings_obj)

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
            checklist_date=checklist_date,
            dgpr_date=dgpr_date,
            sites=scoped_sites,
            include_checklist=inc_cl,
            include_dgpr=inc_dgpr,
            attach_checklist_excel=settings_obj.attach_checklist_excel,
            attach_dgpr_excel=settings_obj.attach_dgpr_excel,
            trigger_source=trigger_source,
            recipient_name=rec.name,
            scope_label=rec.scope_display(),
            send_when_no_submissions=settings_obj.send_when_no_submissions,
            alert_only=rec.alert_only,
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
    s_str = digest["start_date"].strftime("%d/%m/%y")
    e_str = digest["end_date"].strftime("%d/%m/%y")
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
    logo_src=f"cid:{LOGO_CID}",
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
        "logo_src": logo_src,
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
    alert_only=False,
):
    digest = build_weekly_digest(
        end_date,
        sites=sites,
        include_checklist=include_checklist,
        include_dgpr=include_dgpr,
    )
    record_date = log_date or end_date

    if (
        alert_only
        and trigger_source == DailyReportLog.TriggerSource.SCHEDULED
        and not digest_needs_attention(digest, kind="weekly")
    ):
        DailyReportLog.objects.create(
            report_date=record_date,
            report_kind=DailyReportLog.ReportKind.WEEKLY,
            recipient_email=recipient_email,
            trigger_source=trigger_source,
            status=DailyReportLog.Status.SKIPPED,
            subject=build_weekly_subject(digest),
            details="Skipped weekly (Alert-Only): all filings complete and zero faults.",
        )
        return DailyReportLog.Status.SKIPPED, "No faults or missing filings."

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

    logo_bytes = _load_company_logo_bytes()
    subject, text_body, html_body, attachments = render_weekly_email(
        digest,
        recipient_name=recipient_name,
        scope_label=resolved_scope,
        attach_checklist_excel=attach_checklist_excel,
        attach_dgpr_excel=attach_dgpr_excel,
        logo_src=f"cid:{LOGO_CID}" if logo_bytes else "",
    )

    report_parts = []
    if include_checklist:
        report_parts.append("Checklist")
    if include_dgpr:
        report_parts.append("DGPR")
    details = f"Weekly ({' + '.join(report_parts)}) · {len(attachments)} attachment(s)"

    try:
        msg = _build_digest_email_message(
            subject,
            text_body,
            html_body,
            recipient_email,
            attachments,
            logo_bytes,
        )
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
            alert_only=rec.alert_only,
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


def previous_month_year_month(ref_date):
    prev_last_day = ref_date.replace(day=1) - timedelta(days=1)
    return prev_last_day.year, prev_last_day.month


def build_monthly_subject(digest):
    parts = []
    if digest["include_checklist"] and digest["checklist"]:
        cl = digest["checklist"]
        parts.append(f"Checklist {cl['total_days_complete']}/{cl['total_possible_site_days']} Site-Days")
        if cl["total_non_op"] > 0:
            parts.append(f"{cl['total_non_op']} Non-Op")
    if digest["include_dgpr"] and digest["dgpr"] and digest["dgpr"]["sites_total"] > 0:
        dg = digest["dgpr"]
        parts.append(f"DGPR {dg['total_plant_gen_kwh']:.1f} kWh")
    summary_tail = " · ".join(parts) if parts else "Monthly Report"
    return f"[O&M Monthly Summary] {digest['month_name']} — {summary_tail}"


def build_monthly_attachments(digest, *, attach_checklist_excel=True, attach_dgpr_excel=True):
    attachments = []
    start_date = digest["start_date"]
    end_date = digest["end_date"]
    year, month = digest["year"], digest["month"]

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
            f"Checklist_Monthly_{site_slug}_{year}-{month:02d}.xlsx",
            xlsx_bytes,
            XLSX_MIME,
        ))

    if attach_dgpr_excel and digest["include_dgpr"] and digest["dgpr_sites"]:
        for site in digest["dgpr_sites"]:
            site_slug = _slugify_filename(site.name)
            xlsx_bytes = build_dgpr_excel_bytes(site, year, month)
            attachments.append((
                f"DGPR_{site_slug}_{year}-{month:02d}.xlsx",
                xlsx_bytes,
                XLSX_MIME,
            ))

    return attachments


def render_monthly_email(
    digest,
    *,
    recipient_name="",
    scope_label="All active sites",
    attach_checklist_excel=True,
    attach_dgpr_excel=True,
    logo_src=f"cid:{LOGO_CID}",
):
    attachments = build_monthly_attachments(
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
        "logo_src": logo_src,
    }
    subject = build_monthly_subject(digest)
    text_body = render_to_string("reports/monthly_digest_email.txt", ctx)
    html_body = render_to_string("reports/monthly_digest_email.html", ctx)
    return subject, text_body, html_body, attachments


def send_monthly_digest_to_recipient(
    recipient_email,
    year,
    month,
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
    alert_only=False,
):
    digest = build_monthly_digest(
        year,
        month,
        sites=sites,
        include_checklist=include_checklist,
        include_dgpr=include_dgpr,
    )
    record_date = log_date or digest["end_date"]

    if (
        alert_only
        and trigger_source == DailyReportLog.TriggerSource.SCHEDULED
        and not digest_needs_attention(digest, kind="monthly")
    ):
        DailyReportLog.objects.create(
            report_date=record_date,
            report_kind=DailyReportLog.ReportKind.MONTHLY,
            recipient_email=recipient_email,
            trigger_source=trigger_source,
            status=DailyReportLog.Status.SKIPPED,
            subject=build_monthly_subject(digest),
            details="Skipped monthly (Alert-Only): all filings complete and zero faults.",
        )
        return DailyReportLog.Status.SKIPPED, "No faults or missing filings."

    if (
        not send_when_no_submissions
        and not digest["has_any_data"]
        and trigger_source == DailyReportLog.TriggerSource.SCHEDULED
    ):
        DailyReportLog.objects.create(
            report_date=record_date,
            report_kind=DailyReportLog.ReportKind.MONTHLY,
            recipient_email=recipient_email,
            trigger_source=trigger_source,
            status=DailyReportLog.Status.SKIPPED,
            subject=build_monthly_subject(digest),
            details=f"Skipped monthly ({digest['month_name']}): no submissions.",
        )
        return DailyReportLog.Status.SKIPPED, "No submissions in month."

    resolved_scope = scope_label
    if not resolved_scope:
        if sites is None:
            resolved_scope = "All active sites"
        else:
            names = [s.name for s in sites]
            resolved_scope = ", ".join(names) if names else "No sites"

    logo_bytes = _load_company_logo_bytes()
    subject, text_body, html_body, attachments = render_monthly_email(
        digest,
        recipient_name=recipient_name,
        scope_label=resolved_scope,
        attach_checklist_excel=attach_checklist_excel,
        attach_dgpr_excel=attach_dgpr_excel,
        logo_src=f"cid:{LOGO_CID}" if logo_bytes else "",
    )

    report_parts = []
    if include_checklist:
        report_parts.append("Checklist")
    if include_dgpr:
        report_parts.append("DGPR")
    details = f"Monthly {digest['month_name']} ({' + '.join(report_parts)}) · {len(attachments)} attachment(s)"

    try:
        msg = _build_digest_email_message(
            subject,
            text_body,
            html_body,
            recipient_email,
            attachments,
            logo_bytes,
        )
        msg.send(fail_silently=False)

        DailyReportLog.objects.create(
            report_date=record_date,
            report_kind=DailyReportLog.ReportKind.MONTHLY,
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
            report_kind=DailyReportLog.ReportKind.MONTHLY,
            recipient_email=recipient_email,
            trigger_source=trigger_source,
            status=DailyReportLog.Status.FAILED,
            subject=subject,
            details=details,
            error_message=str(exc),
        )
        return DailyReportLog.Status.FAILED, str(exc)


def dispatch_monthly_reports(
    year=None,
    month=None,
    *,
    trigger_source=DailyReportLog.TriggerSource.SCHEDULED,
    force=False,
    now=None,
):
    """
    Dispatch the previous calendar month's executive rollup on the configured day
    of the month (1st by default) at or after `monthly_send_time` (IST).
    """
    now_local = timezone.localtime(now) if now is not None else timezone.localtime()
    run_date = now_local.date()
    if year is None or month is None:
        year, month = previous_month_year_month(run_date)

    settings_obj = DailyReportSettings.get_solo()

    if trigger_source == DailyReportLog.TriggerSource.SCHEDULED and not force:
        if not settings_obj.monthly_enabled:
            return {"status": "disabled", "sent": 0, "failed": 0, "skipped": 0}
        if now_local.day != settings_obj.monthly_day:
            return {"status": "wrong_month_day", "sent": 0, "failed": 0, "skipped": 0}
        if now_local.time().replace(tzinfo=None) < settings_obj.monthly_send_time:
            return {"status": "before_send_time", "sent": 0, "failed": 0, "skipped": 0}

    recipients = list(
        DailyReportRecipient.objects.filter(is_active=True, receive_monthly=True).prefetch_related("sites")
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
                report_kind=DailyReportLog.ReportKind.MONTHLY,
                recipient_email=rec.email,
                trigger_source=DailyReportLog.TriggerSource.SCHEDULED,
                status=DailyReportLog.Status.SENT,
            ).exists()
            if already_sent:
                skipped_count += 1
                continue

        status, _ = send_monthly_digest_to_recipient(
            rec.email,
            year,
            month,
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
            alert_only=rec.alert_only,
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
