from datetime import datetime, timedelta

from django.conf import settings
from django.db import models
from django.utils import timezone

from checklist.models import GlobalSettings, Site


def operator_assigned_site(user):
    if not user or not user.is_authenticated:
        return None
    assignment = getattr(user, "site_assignment", None)
    if assignment is None:
        return None
    return assignment.site


def can_access_dgpr(user, site=None):
    """Admins always have access; operators have access when their active site has DGPR inverters."""
    if not user or not user.is_authenticated:
        return False
    if user.is_staff:
        return True
    op_site = operator_assigned_site(user)
    if op_site is None or not op_site.active:
        return False
    if site is not None and site.pk != op_site.pk:
        return False
    return DgprInverter.objects.filter(site=op_site, is_active=True).exists()


class DgprSiteSetting(models.Model):
    """Optional per-site DGPR parameters (e.g., optional tariff)."""

    site = models.OneToOneField(Site, on_delete=models.CASCADE, related_name="dgpr_setting")
    tariff_inr = models.FloatField(
        null=True,
        blank=True,
        help_text="Optional Tariff (INR/kWh). Leave blank to show N/A in revenue columns.",
    )

    def __str__(self):
        return f"{self.site.name} DGPR Settings"


class DgprMonthlyTarget(models.Model):
    """Optional per-site monthly projected targets (PR, Generation, GII Irradiation)."""

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="dgpr_monthly_targets")
    year = models.PositiveIntegerField()
    month = models.PositiveSmallIntegerField()
    projected_pr = models.FloatField(
        null=True,
        blank=True,
        help_text="Projected PR (%)",
    )
    projected_generation_kwh = models.FloatField(
        null=True,
        blank=True,
        help_text="Projected Generation (kWh)",
    )
    projected_gii = models.FloatField(
        null=True,
        blank=True,
        help_text="Projected GII / Irradiation (kWh/m²)",
    )

    class Meta:
        ordering = ["-year", "-month"]
        constraints = [
            models.UniqueConstraint(fields=["site", "year", "month"], name="unique_dgpr_target_per_site_month"),
        ]

    def __str__(self):
        return f"{self.site.name} · {self.year}-{self.month:02d} Targets"


class DgprInverter(models.Model):
    """Per-site predefined inverter configuration matching the DGPR GENERATION sheet."""

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="dgpr_inverters")
    sr_no = models.PositiveIntegerField(default=1)
    name = models.CharField(max_length=80, help_text="e.g. Inverter 1")
    inverter_capacity_kw = models.FloatField(help_text="Inverter Capacity (KW), e.g. 320")
    total_modules = models.PositiveIntegerField(help_text="Total Modules, e.g. 840")
    module_wp_kw = models.FloatField(
        default=0.55,
        help_text="Module rating in kWp (e.g. 0.55 for 550W; DC Capacity = Total Modules × Module kWp)",
    )
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["site__name", "sr_no", "name"]
        constraints = [
            models.UniqueConstraint(fields=["site", "name"], name="unique_dgpr_inverter_per_site"),
        ]

    @property
    def dc_capacity(self):
        return round(self.total_modules * self.module_wp_kw, 6)

    def __str__(self):
        return f"{self.site.name} — {self.name}"


class DgprDailyRecord(models.Model):
    """Site daily DGPR inputs: Irradiation & Net Billed (plus per-inverter generations)."""

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="dgpr_daily_records")
    date = models.DateField(db_index=True)
    irradiation = models.FloatField(default=0.0, help_text="Daily Irradiation (kWh/m²)")
    net_billed = models.FloatField(default=0.0, help_text="Daily Net Billed (kWh)")
    filled_by = models.CharField(max_length=160, blank=True, default="")
    best_inverter_reason = models.TextField(blank=True, default="", help_text="Daily reason for best performing inverter")
    worst_inverter_reason = models.TextField(blank=True, default="", help_text="Daily reason for worst performing inverter")
    is_on_time = models.BooleanField(default=False)
    filed_at = models.DateTimeField(null=True, blank=True)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["date"]
        constraints = [
            models.UniqueConstraint(fields=["site", "date"], name="unique_dgpr_daily_record_per_site_date"),
        ]

    def __str__(self):
        return f"{self.site.name} · {self.date}"


class DgprInverterGeneration(models.Model):
    """Daily generation (kWh) and cleaning count per inverter."""

    daily_record = models.ForeignKey(DgprDailyRecord, on_delete=models.CASCADE, related_name="inverter_generations")
    inverter = models.ForeignKey(DgprInverter, on_delete=models.CASCADE, related_name="daily_generations")
    generation_kwh = models.FloatField(null=True, blank=True, default=0.0)
    modules_cleaned = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Number of modules cleaned for this inverter on this date",
    )

    class Meta:
        ordering = ["inverter__sr_no", "inverter__name"]
        constraints = [
            models.UniqueConstraint(fields=["daily_record", "inverter"], name="unique_dgpr_inv_gen_per_day"),
        ]

    def __str__(self):
        return f"{self.daily_record} · {self.inverter.name}: {self.generation_kwh}"


def compute_grant_active_until_date(now=None):
    """Return the IST date whose GlobalSettings.deadline will auto-expire a newly issued grant."""
    now = timezone.localtime(now) if now is not None else timezone.localtime()
    if GlobalSettings.is_open(now=now):
        return now.date()
    return now.date() + timedelta(days=1)


class DgprDatePermission(models.Model):
    """Admin-granted permission allowing a site operator to fill missed DGPR dates until cutoff."""

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="dgpr_permissions")
    allow_all_past = models.BooleanField(default=False)
    start_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)
    selected_dates = models.JSONField(default=list, blank=True)
    active_until_date = models.DateField(
        help_text="Grant auto-expires at GlobalSettings.deadline on this IST date.",
    )
    note = models.CharField(max_length=200, blank=True)
    granted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="granted_dgpr_permissions",
    )
    granted_at = models.DateTimeField(default=timezone.now)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-granted_at"]
        indexes = [models.Index(fields=["site", "revoked_at", "active_until_date"], name="dgpr_perm_active_idx")]

    def is_active(self, now=None):
        if self.revoked_at is not None:
            return False
        now = timezone.localtime(now) if now is not None else timezone.localtime()
        today = now.date()
        if today < self.active_until_date:
            return True
        if today == self.active_until_date:
            return GlobalSettings.is_open(now=now)
        return False

    def expires_at_display(self):
        deadline = GlobalSettings.get_solo().deadline
        return datetime.combine(self.active_until_date, deadline)

    def covers_date(self, target_date, today=None):
        ref_today = today or timezone.localdate()
        if target_date > ref_today:
            return False
        if self.allow_all_past:
            return True
        if self.selected_dates and target_date.isoformat() in self.selected_dates:
            return True
        if self.start_date and self.end_date:
            return self.start_date <= target_date <= self.end_date
        return False

    def scope_display(self):
        parts = []
        if self.allow_all_past:
            parts.append("All missed / past dates")
        if self.start_date and self.end_date:
            if self.start_date == self.end_date:
                parts.append(f"{self.start_date:%d %b %Y}")
            else:
                parts.append(f"{self.start_date:%d %b %Y} – {self.end_date:%d %b %Y}")
        if self.selected_dates:
            formatted = []
            for ds in self.selected_dates:
                try:
                    formatted.append(datetime.strptime(ds, "%Y-%m-%d").strftime("%d %b %Y"))
                except ValueError:
                    formatted.append(ds)
            parts.append("Selected: " + ", ".join(formatted))
        return " · ".join(parts) or "Custom dates"

    def __str__(self):
        scope = "All missed dates" if self.allow_all_past else f"{self.start_date} to {self.end_date}"
        return f"{self.site.name} · {scope} (until {self.active_until_date})"


def active_dgpr_permissions_for_site(site, now=None):
    """Return all currently active (non-revoked, non-expired) grants for a site."""
    if not site:
        return []
    now = timezone.localtime(now) if now is not None else timezone.localtime()
    today = now.date()
    candidates = DgprDatePermission.objects.filter(
        site=site,
        revoked_at__isnull=True,
        active_until_date__gte=today,
    ).select_related("granted_by")
    return [perm for perm in candidates if perm.is_active(now=now)]


def can_user_edit_dgpr_date(user, site, target_date, now=None):
    """Return True if user can submit/edit DGPR entries for `(site, target_date)` at `now`."""
    if not user or not user.is_authenticated or not site or target_date is None:
        return False
    if user.is_staff:
        return True
    if not can_access_dgpr(user, site=site):
        return False
    now = timezone.localtime(now) if now is not None else timezone.localtime()
    today = now.date()
    if target_date > today:
        return False
    if target_date == today and GlobalSettings.is_open(now=now):
        return True
    return any(perm.covers_date(target_date, today=today) for perm in active_dgpr_permissions_for_site(site, now=now))


class DgprLowestInverterRemark(models.Model):
    """Monthly admin/site remark explaining the lowest performing inverter for a site."""

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="lowest_inverter_remarks")
    year = models.PositiveIntegerField()
    month = models.PositiveSmallIntegerField()
    lowest_inverter_name = models.CharField(max_length=120, blank=True, default="")
    remark = models.TextField(blank=True, default="")
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-year", "-month", "site__name"]
        constraints = [
            models.UniqueConstraint(
                fields=["site", "year", "month"],
                name="unique_lowest_inv_remark_per_site_month",
            )
        ]

    def __str__(self):
        return f"{self.site.name} · {self.year}-{self.month:02d} Remark"


class DgprUploadLog(models.Model):
    """Audit history of DPGR Excel/CSV workbook uploads & imports."""

    STATUS_SUCCESS = "success"
    STATUS_FAILED = "failed"
    STATUS_CHOICES = [
        (STATUS_SUCCESS, "Success"),
        (STATUS_FAILED, "Failed"),
    ]

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="dgpr_upload_logs")
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL
    )
    uploaded_at = models.DateTimeField(auto_now_add=True, db_index=True)
    file_name = models.CharField(max_length=255)
    file_size_kb = models.PositiveIntegerField(default=0)
    target_month = models.CharField(max_length=7, blank=True, default="")
    inverters_count = models.PositiveIntegerField(default=0)
    days_count = models.PositiveIntegerField(default=0)
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=STATUS_SUCCESS)
    notes = models.TextField(blank=True, default="")

    class Meta:
        ordering = ["-uploaded_at"]

    def __str__(self):
        return f"{self.site.name} · {self.file_name} ({self.status})"


class DgprAlertResolution(models.Model):
    """Tracks Resolved / Not Resolved status and optional note for a DGPR alert."""

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="dgpr_alert_resolutions")
    alert_date = models.DateField(db_index=True)
    alert_type = models.CharField(max_length=40, default="net_billed_diff")
    is_resolved = models.BooleanField(default=False)
    note = models.TextField(blank=True, default="")
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-alert_date", "site__name"]
        constraints = [
            models.UniqueConstraint(
                fields=["site", "alert_date", "alert_type"],
                name="unique_dgpr_alert_resolution",
            )
        ]

    def __str__(self):
        status = "Resolved" if self.is_resolved else "Not Resolved"
        return f"{self.site.name} · {self.alert_date} ({self.alert_type}) — {status}"
