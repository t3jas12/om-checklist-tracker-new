from datetime import time

from django.conf import settings
from django.db import models

from checklist.models import Site


class DailyReportSettings(models.Model):
    """Singleton configuration for automated daily O&M and DGPR summary emails."""

    enabled = models.BooleanField(default=False)
    send_time = models.TimeField(
        default=time(17, 15),
        help_text="Time of day in IST (Asia/Kolkata) when scheduled emails are dispatched.",
    )
    include_checklist = models.BooleanField(default=True)
    include_dgpr = models.BooleanField(default=True)
    checklist_date_offset = models.PositiveSmallIntegerField(
        default=0,
        choices=[(0, "Today (same day)"), (1, "Yesterday (previous day)")],
        help_text="Which day's Checklist summary and Excel to send.",
    )
    dgpr_date_offset = models.PositiveSmallIntegerField(
        default=0,
        choices=[(0, "Today (same day)"), (1, "Yesterday (previous day)")],
        help_text="Which day's DGPR summary and Excel to send.",
    )
    attach_checklist_excel = models.BooleanField(default=True)
    attach_dgpr_excel = models.BooleanField(default=True)
    send_when_no_submissions = models.BooleanField(
        default=True,
        help_text="Still send the daily summary even if no sites have submitted data yet.",
    )
    weekly_enabled = models.BooleanField(default=False)
    weekly_day = models.PositiveSmallIntegerField(
        default=0,
        choices=[
            (0, "Monday"),
            (1, "Tuesday"),
            (2, "Wednesday"),
            (3, "Thursday"),
            (4, "Friday"),
            (5, "Saturday"),
            (6, "Sunday"),
        ],
        help_text="Day of the week (IST) when the weekly 7-day summary is sent.",
    )
    weekly_send_time = models.TimeField(
        default=time(9, 0),
        help_text="Time of day in IST when the weekly summary is dispatched.",
    )
    monthly_enabled = models.BooleanField(default=False)
    monthly_day = models.PositiveSmallIntegerField(
        default=1,
        choices=[(d, f"Day {d}") for d in range(1, 29)],
        help_text="Day of the month (1-28, IST) when the previous-month executive rollup is sent.",
    )
    monthly_send_time = models.TimeField(
        default=time(9, 0),
        help_text="Time of day in IST when the monthly rollup is dispatched.",
    )
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="updated_report_settings",
    )

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def get_solo(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def __str__(self):
        state = "Enabled" if self.enabled else "Disabled"
        return f"Daily Mail ({state} @ {self.send_time:%H:%M} IST)"


class DailyReportRecipient(models.Model):
    """Email recipient with per-recipient site and report-type routing."""

    name = models.CharField(max_length=120, blank=True)
    email = models.EmailField(unique=True)
    is_active = models.BooleanField(default=True)
    all_sites = models.BooleanField(
        default=False,
        help_text="Include all active sites instead of only specific selected sites.",
    )
    sites = models.ManyToManyField(Site, blank=True, related_name="report_recipients")
    receive_checklist = models.BooleanField(default=True)
    receive_dgpr = models.BooleanField(default=True)
    receive_weekly = models.BooleanField(default=True)
    receive_monthly = models.BooleanField(default=True)
    alert_only = models.BooleanField(
        default=False,
        help_text="Only send scheduled emails when faults, exceeded readings, or missing filings exist.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["email"]

    def target_sites(self):
        if self.all_sites:
            return list(Site.objects.filter(active=True).order_by("name"))
        return list(self.sites.filter(active=True).order_by("name"))

    def report_types_display(self):
        parts = []
        if self.receive_checklist:
            parts.append("Checklist")
        if self.receive_dgpr:
            parts.append("DGPR")
        label = " + ".join(parts) or "None"
        cadences = ["Daily"]
        if self.receive_weekly:
            cadences.append("Weekly")
        if self.receive_monthly:
            cadences.append("Monthly")
        return f"{label} ({', '.join(cadences)})"

    def scope_display(self):
        if self.all_sites:
            return "All active sites"
        names = [s.name for s in self.sites.filter(active=True).order_by("name")]
        return ", ".join(names) if names else "No sites selected"

    def __str__(self):
        label = f"{self.name} <{self.email}>" if self.name else self.email
        return f"{label} ({self.report_types_display()})"


class DailyReportLog(models.Model):
    """Audit trail and idempotency guard for daily summary emails."""

    class TriggerSource(models.TextChoices):
        SCHEDULED = "scheduled", "Scheduled"
        MANUAL = "manual", "Manual"
        TEST = "test", "Test"

    class Status(models.TextChoices):
        SENT = "sent", "Sent"
        FAILED = "failed", "Failed"
        SKIPPED = "skipped", "Skipped"

    class ReportKind(models.TextChoices):
        DAILY = "daily", "Daily"
        WEEKLY = "weekly", "Weekly"
        MONTHLY = "monthly", "Monthly"

    report_date = models.DateField(db_index=True)
    report_kind = models.CharField(
        max_length=12,
        choices=ReportKind.choices,
        default=ReportKind.DAILY,
    )
    recipient_email = models.EmailField()
    trigger_source = models.CharField(
        max_length=20,
        choices=TriggerSource.choices,
        default=TriggerSource.SCHEDULED,
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.SENT,
    )
    subject = models.CharField(max_length=255, blank=True)
    details = models.CharField(max_length=255, blank=True)
    error_message = models.TextField(blank=True)
    sent_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-sent_at"]

    def __str__(self):
        return f"{self.report_date} · {self.recipient_email} · {self.status}"
