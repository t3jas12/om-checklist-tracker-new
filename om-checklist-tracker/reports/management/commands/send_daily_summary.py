from datetime import datetime, timedelta

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from checklist.models import Site
from reports.models import DailyReportLog, DailyReportRecipient, DailyReportSettings
from reports.services.digest import build_daily_digest, build_monthly_digest, build_weekly_digest
from reports.services.mailer import (
    build_digest_subject,
    build_monthly_subject,
    build_weekly_subject,
    dispatch_daily_reports,
    dispatch_monthly_reports,
    dispatch_weekly_reports,
    previous_month_year_month,
    resolve_daily_report_dates,
    send_digest_to_recipient,
    send_monthly_digest_to_recipient,
    send_weekly_digest_to_recipient,
)


class Command(BaseCommand):
    help = "Send daily, weekly, and monthly O&M Checklist and DGPR summary emails."

    def add_arguments(self, parser):
        parser.add_argument(
            "--date",
            type=str,
            default="",
            help="Target date in YYYY-MM-DD (defaults to today in IST; for --weekly, end date of 7-day window).",
        )
        parser.add_argument(
            "--weekly",
            action="store_true",
            help="Run only the 7-day weekly summary dispatch.",
        )
        parser.add_argument(
            "--monthly",
            action="store_true",
            help="Run only the monthly executive summary dispatch.",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Bypass enabled/send_time checks and duplicate-sent guard.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Preview what would be sent without sending any email.",
        )
        parser.add_argument(
            "--to",
            type=str,
            default="",
            help="Send a one-off test/summary email to this specific address (all active sites).",
        )

    def handle(self, *args, **options):
        raw_date = (options["date"] or "").strip()
        if raw_date:
            try:
                target_date = datetime.strptime(raw_date, "%Y-%m-%d").date()
            except ValueError as exc:
                raise CommandError(f"Invalid --date '{raw_date}'. Use YYYY-MM-DD.") from exc
        else:
            target_date = timezone.localdate()

        weekly_only = bool(options["weekly"])
        monthly_only = bool(options["monthly"])
        force = bool(options["force"])
        dry_run = bool(options["dry_run"])
        to_email = (options["to"] or "").strip()

        if to_email:
            settings_obj = DailyReportSettings.get_solo()
            if monthly_only:
                year, month = (target_date.year, target_date.month) if raw_date else previous_month_year_month(target_date)
                if dry_run:
                    digest = build_monthly_digest(
                        year,
                        month,
                        include_checklist=settings_obj.include_checklist,
                        include_dgpr=settings_obj.include_dgpr,
                    )
                    self.stdout.write(
                        f"[DRY RUN] Would send monthly to {to_email}: {build_monthly_subject(digest)}"
                    )
                    return

                status, err = send_monthly_digest_to_recipient(
                    to_email,
                    year,
                    month,
                    log_date=target_date,
                    sites=list(Site.objects.filter(active=True).order_by("name")),
                    include_checklist=settings_obj.include_checklist,
                    include_dgpr=settings_obj.include_dgpr,
                    attach_checklist_excel=settings_obj.attach_checklist_excel,
                    attach_dgpr_excel=settings_obj.attach_dgpr_excel,
                    trigger_source=DailyReportLog.TriggerSource.TEST,
                    scope_label="All active sites",
                )
                if status == DailyReportLog.Status.SENT:
                    self.stdout.write(self.style.SUCCESS(f"Sent monthly summary ({year}-{month:02d}) to {to_email}."))
                else:
                    raise CommandError(f"Failed to send monthly email to {to_email}: {err}")
                return

            if weekly_only:
                end_date = target_date if raw_date else (target_date - timedelta(days=1))
                if dry_run:
                    digest = build_weekly_digest(
                        end_date,
                        include_checklist=settings_obj.include_checklist,
                        include_dgpr=settings_obj.include_dgpr,
                    )
                    self.stdout.write(
                        f"[DRY RUN] Would send weekly to {to_email}: {build_weekly_subject(digest)}"
                    )
                    return

                status, err = send_weekly_digest_to_recipient(
                    to_email,
                    end_date,
                    log_date=target_date,
                    sites=list(Site.objects.filter(active=True).order_by("name")),
                    include_checklist=settings_obj.include_checklist,
                    include_dgpr=settings_obj.include_dgpr,
                    attach_checklist_excel=settings_obj.attach_checklist_excel,
                    attach_dgpr_excel=settings_obj.attach_dgpr_excel,
                    trigger_source=DailyReportLog.TriggerSource.TEST,
                    scope_label="All active sites",
                )
                if status == DailyReportLog.Status.SENT:
                    self.stdout.write(self.style.SUCCESS(f"Sent weekly summary ending {end_date} to {to_email}."))
                else:
                    raise CommandError(f"Failed to send weekly email to {to_email}: {err}")
                return

            checklist_date, dgpr_date = resolve_daily_report_dates(target_date, settings_obj)
            if dry_run:
                digest = build_daily_digest(
                    target_date,
                    include_checklist=settings_obj.include_checklist,
                    include_dgpr=settings_obj.include_dgpr,
                    checklist_date=checklist_date,
                    dgpr_date=dgpr_date,
                )
                self.stdout.write(
                    f"[DRY RUN] Would send to {to_email}: {build_digest_subject(digest)}"
                )
                return

            status, err = send_digest_to_recipient(
                to_email,
                target_date,
                checklist_date=checklist_date,
                dgpr_date=dgpr_date,
                sites=list(Site.objects.filter(active=True).order_by("name")),
                include_checklist=settings_obj.include_checklist,
                include_dgpr=settings_obj.include_dgpr,
                attach_checklist_excel=settings_obj.attach_checklist_excel,
                attach_dgpr_excel=settings_obj.attach_dgpr_excel,
                trigger_source=DailyReportLog.TriggerSource.TEST,
                scope_label="All active sites",
            )
            if status == DailyReportLog.Status.SENT:
                self.stdout.write(self.style.SUCCESS(f"Sent summary for {target_date} to {to_email}."))
            else:
                raise CommandError(f"Failed to send email to {to_email}: {err}")
            return

        if dry_run:
            settings_obj = DailyReportSettings.get_solo()
            recipients = list(DailyReportRecipient.objects.filter(is_active=True).prefetch_related("sites"))
            self.stdout.write(
                f"[DRY RUN] Date={target_date} | Daily={settings_obj.enabled}@{settings_obj.send_time:%H:%M} | "
                f"Weekly={settings_obj.weekly_enabled}@{settings_obj.get_weekly_day_display()} {settings_obj.weekly_send_time:%H:%M} | "
                f"ActiveRecipients={len(recipients)}"
            )
            for rec in recipients:
                if weekly_only:
                    end_date = target_date if raw_date else (target_date - timedelta(days=1))
                    digest = build_weekly_digest(
                        end_date,
                        sites=rec.target_sites(),
                        include_checklist=settings_obj.include_checklist and rec.receive_checklist,
                        include_dgpr=settings_obj.include_dgpr and rec.receive_dgpr,
                    )
                    subj = build_weekly_subject(digest)
                else:
                    checklist_date, dgpr_date = resolve_daily_report_dates(target_date, settings_obj)
                    digest = build_daily_digest(
                        target_date,
                        sites=rec.target_sites(),
                        include_checklist=settings_obj.include_checklist and rec.receive_checklist,
                        include_dgpr=settings_obj.include_dgpr and rec.receive_dgpr,
                        checklist_date=checklist_date,
                        dgpr_date=dgpr_date,
                    )
                    subj = build_digest_subject(digest)
                self.stdout.write(
                    f"  -> {rec.email} | Scope: {rec.scope_display()} | Reports: {rec.report_types_display()} | Subject: {subj}"
                )
            return

        trigger = DailyReportLog.TriggerSource.MANUAL if force else DailyReportLog.TriggerSource.SCHEDULED
        total_failed = 0

        if not weekly_only and not monthly_only:
            daily_res = dispatch_daily_reports(
                target_date=target_date,
                trigger_source=trigger,
                force=force,
            )
            total_failed += daily_res["failed"]
            self.stdout.write(
                f"Daily summary ({target_date}): status={daily_res['status']}, "
                f"sent={daily_res['sent']}, failed={daily_res['failed']}, skipped={daily_res['skipped']}."
            )

        if not monthly_only:
            end_date = target_date if (weekly_only and raw_date) else None
            weekly_res = dispatch_weekly_reports(
                end_date=end_date,
                trigger_source=trigger,
                force=force,
            )
            total_failed += weekly_res["failed"]
            self.stdout.write(
                f"Weekly summary ({target_date}): status={weekly_res['status']}, "
                f"sent={weekly_res['sent']}, failed={weekly_res['failed']}, skipped={weekly_res['skipped']}."
            )

        if not weekly_only:
            m_year, m_month = (target_date.year, target_date.month) if (monthly_only and raw_date) else (None, None)
            monthly_res = dispatch_monthly_reports(
                year=m_year,
                month=m_month,
                trigger_source=trigger,
                force=force,
            )
            total_failed += monthly_res["failed"]
            self.stdout.write(
                f"Monthly summary ({target_date}): status={monthly_res['status']}, "
                f"sent={monthly_res['sent']}, failed={monthly_res['failed']}, skipped={monthly_res['skipped']}."
            )

        if total_failed > 0:
            raise CommandError(f"{total_failed} email(s) failed to send. Check DailyReportLog for details.")
