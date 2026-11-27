from django.conf import settings
from django.db import models

from checklist.models import Site


def can_access_dgpr(user, site=None):
    """Admin-only for now; centralized so DGPR filers can be assigned later."""
    return bool(user and user.is_authenticated and user.is_staff)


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
    """Daily generation (kWh) per inverter."""

    daily_record = models.ForeignKey(DgprDailyRecord, on_delete=models.CASCADE, related_name="inverter_generations")
    inverter = models.ForeignKey(DgprInverter, on_delete=models.CASCADE, related_name="daily_generations")
    generation_kwh = models.FloatField(default=0.0)

    class Meta:
        ordering = ["inverter__sr_no", "inverter__name"]
        constraints = [
            models.UniqueConstraint(fields=["daily_record", "inverter"], name="unique_dgpr_inv_gen_per_day"),
        ]

    def __str__(self):
        return f"{self.daily_record} · {self.inverter.name}: {self.generation_kwh}"
