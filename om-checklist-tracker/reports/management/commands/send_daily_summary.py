from datetime import datetime

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from checklist.models import Site
from reports.models import DailyReportLog, DailyReportRecipient, DailyReportSettings
from reports.services.digest import build_daily_digest
from reports.services.mailer import (
    build_digest_subject,
    dispatch_daily_reports,
    send_digest_to_recipient,
)


class Command(BaseCommand):
    help = "Send daily O&M Checklist and DGPR summary emails to configured recipients."

    def add_arguments(self, parser):
        parser.add_argument(
            "--date",
            type=str,
            default="",
            help="Target date in YYYY-MM-DD (defaults to today in IST).",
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

        force = bool(options["force"])
        dry_run = bool(options["dry_run"])
        to_email = (options["to"] or "").strip()

        if to_email:
            settings_obj = DailyReportSettings.get_solo()
            if dry_run:
                digest = build_daily_digest(
                    target_date,
                    include_checklist=settings_obj.include_checklist,
                    include_dgpr=settings_obj.include_dgpr,
                )
                self.stdout.write(
                    f"[DRY RUN] Would send to {to_email}: {build_digest_subject(digest)}"
                )
                return

            status, err = send_digest_to_recipient(
                to_email,
                target_date,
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
                f"[DRY RUN] Date={target_date} | Enabled={settings_obj.enabled} | SendTime={settings_obj.send_time:%H:%M} IST | ActiveRecipients={len(recipients)}"
            )
            for rec in recipients:
                digest = build_daily_digest(
                    target_date,
                    sites=rec.target_sites(),
                    include_checklist=settings_obj.include_checklist and rec.receive_checklist,
                    include_dgpr=settings_obj.include_dgpr and rec.receive_dgpr,
                )
                self.stdout.write(
                    f"  -> {rec.email} | Scope: {rec.scope_display()} | Reports: {rec.report_types_display()} | Subject: {build_digest_subject(digest)}"
                )
            return

        result = dispatch_daily_reports(
            target_date=target_date,
            trigger_source=DailyReportLog.TriggerSource.MANUAL if force else DailyReportLog.TriggerSource.SCHEDULED,
            force=force,
        )
        self.stdout.write(
            f"Daily summary ({target_date}): status={result['status']}, "
            f"sent={result['sent']}, failed={result['failed']}, skipped={result['skipped']}."
        )
        if result["failed"] > 0:
            raise CommandError(f"{result['failed']} email(s) failed to send. Check DailyReportLog for details.")
