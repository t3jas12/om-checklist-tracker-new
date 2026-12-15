import re
from datetime import datetime, time, timedelta

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone


class Site(models.Model):
    name = models.CharField(max_length=160, unique=True)
    company = models.CharField(max_length=200, blank=True)
    location = models.CharField(max_length=200, blank=True)
    active = models.BooleanField(default=True)

    def __str__(self):
        return self.name


class SiteEquipment(models.Model):
    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="equipment")
    name = models.CharField(max_length=200)

    class Meta:
        ordering = ["name"]
        constraints = [models.UniqueConstraint(fields=["site", "name"], name="unique_equipment_per_site")]

    def __str__(self):
        return self.name


class UserSite(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="site_assignment")
    site = models.OneToOneField(Site, on_delete=models.CASCADE, related_name="user_assignment")

    def __str__(self):
        return f"{self.user} → {self.site}"


class SiteIncharge(models.Model):
    """Named site operator/incharge person (1 or multiple) sharing a site's User account, with photo & optional note."""

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="incharges")
    name = models.CharField(max_length=120)
    site_description = models.CharField(max_length=200, blank=True)
    photo_data_uri = models.TextField(blank=True)
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["site__name", "name"]
        constraints = [
            models.UniqueConstraint(fields=["site", "name"], name="unique_incharge_name_per_site"),
        ]

    @property
    def initials(self):
        parts = [p[0].upper() for p in (self.name or "").split() if p]
        return "".join(parts[:2]) or "?"

    def __str__(self):
        return f"{self.name} ({self.site.name})"


class SiteGalleryPhoto(models.Model):
    """Site-specific gallery photo uploaded by Admin for the user dashboard hero slideshow."""

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="gallery_photos")
    caption = models.CharField(max_length=120, blank=True)
    photo_data_uri = models.TextField()
    position = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["site__name", "position", "-created_at"]

    def __str__(self):
        return f"{self.site.name} gallery #{self.pk}"


class TeamMember(models.Model):
    """Organogram team member node with photo, name, role, and location."""

    role_key = models.CharField(max_length=40, unique=True)
    role_title = models.CharField(max_length=120)
    tier = models.PositiveSmallIntegerField(default=4)
    parent = models.ForeignKey("self", null=True, blank=True, on_delete=models.SET_NULL, related_name="subordinates")
    name = models.CharField(max_length=120, blank=True, default="")
    location = models.CharField(max_length=120, blank=True, default="")
    photo_data = models.TextField(blank=True, default="")

    class Meta:
        ordering = ["tier", "id"]

    @property
    def initials(self):
        parts = [p[0].upper() for p in (self.name or self.role_title or "").split() if p]
        return "".join(parts[:2]) or "TM"

    def __str__(self):
        return f"{self.name or self.role_title} (Tier {self.tier})"


class RepeatedIssueResolution(models.Model):
    """Tracks whether a repeated (>2 days) checklist issue has been marked resolved by the site user."""

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="repeated_issue_resolutions")
    template_name = models.CharField(max_length=160)
    item_label = models.CharField(max_length=255)
    is_resolved = models.BooleanField(default=False)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["site", "template_name", "item_label"],
                name="unique_repeated_issue_res",
            ),
        ]

    def __str__(self):
        return f"{self.site.name} · {self.item_label} ({'Resolved' if self.is_resolved else 'Not Resolved'})"


CATEGORY_CHOICES = [
    ("Inverters", "Inverters"),
    ("Transformers", "Transformers"),
    ("WMS & SCADA", "WMS & SCADA"),
    ("HT / LT Panels", "HT / LT Panels"),
    ("SMB / Combiner", "SMB / Combiner"),
    ("General", "General"),
]

CATEGORY_ORDER = {label: idx for idx, (label, _) in enumerate(CATEGORY_CHOICES)}


def infer_checklist_category(name="", equipment_name="", document_number=""):
    """Infer an equipment category group from template metadata."""
    text = f"{name} {equipment_name} {document_number}".lower()
    if re.search(r"\binv(?:erter)?\s*\d*\b", text) or "string monitoring" in text:
        return "Inverters"
    if "trafo" in text or "transformer" in text:
        return "Transformers"
    if any(tok in text for tok in ("wms", "scada", "cctv", "weather", "pyranometer")):
        return "WMS & SCADA"
    if any(tok in text for tok in ("11kv", "11 kv", "ht panel", "lt panel", "control panel", "switchgear")):
        return "HT / LT Panels"
    if any(tok in text for tok in ("smb", "combiner", "scb")):
        return "SMB / Combiner"
    return "General"


def resolve_equipment_label(site, template, site_category=None):
    """
    Resolve the equipment name specific to a checklist template on a site
    so Inverter sheets show the inverter, Transformer sheets show the transformer,
    and unrelated site equipment is not mixed in.
    """
    if template and (template.equipment_name or "").strip():
        return template.equipment_name.strip()

    tmpl_name = (template.name if template else "") or ""
    if site_category:
        tmpl_cat = site_category.strip()
    elif template and site is not None:
        sc_cat = (
            SiteChecklist.objects.filter(site=site, template=template)
            .values_list("category", flat=True)
            .first()
        )
        tmpl_cat = (sc_cat or "").strip() or template.resolved_category()
    elif template:
        tmpl_cat = template.resolved_category()
    else:
        tmpl_cat = ""

    if site is not None:
        all_equip = list(site.equipment.values_list("name", flat=True))
        if all_equip:
            m_inv = re.search(r"\binv(?:erter)?[\s_-]*(\d+)\b", tmpl_name, re.IGNORECASE)
            if m_inv:
                num = m_inv.group(1)
                numbered_matches = [
                    eq for eq in all_equip
                    if re.search(rf"\binv(?:erter)?[\s_-]*0*{re.escape(num)}\b", eq, re.IGNORECASE)
                ]
                if numbered_matches:
                    return ", ".join(numbered_matches)

            if tmpl_cat and tmpl_cat != "General":
                cat_matches = [eq for eq in all_equip if infer_checklist_category(eq) == tmpl_cat]
                if cat_matches:
                    return ", ".join(cat_matches)

    m_inv = re.search(r"\binv(?:erter)?[\s_-]*(\d+)\b", tmpl_name, re.IGNORECASE)
    if m_inv:
        return f"Inverter {m_inv.group(1)}"
    return tmpl_name


class ChecklistTemplate(models.Model):
    class TemplateKind(models.TextChoices):
        STANDARD = "standard", "Standard Checklist"
        HEALTHINESS = "healthiness", "Healthiness Check"
        INVERTER_MATRIX = "inverter_matrix", "Inverter PV Matrix"

    name = models.CharField(max_length=160)
    category = models.CharField(max_length=60, blank=True, default="")
    document_number = models.CharField(max_length=120, blank=True)
    company = models.CharField(max_length=200, blank=True)
    equipment_name = models.CharField(max_length=200, blank=True)
    template_kind = models.CharField(
        max_length=24, choices=TemplateKind.choices, default=TemplateKind.STANDARD
    )
    matrix_spec = models.JSONField(default=dict, blank=True)
    superseded_by = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="replaces"
    )
    replaced_at = models.DateTimeField(null=True, blank=True)
    version = models.PositiveIntegerField(default=1)
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name", "-version"]
        constraints = [models.UniqueConstraint(fields=["name", "version"], name="unique_template_version")]

    def resolved_category(self):
        return (self.category or "").strip() or infer_checklist_category(self.name, self.equipment_name, self.document_number)

    @property
    def active_items_count(self):
        return self.items.filter(active=True).count()

    def __str__(self):
        return f"{self.name} v{self.version}"


class ChecklistItem(models.Model):
    class AnswerType(models.TextChoices):
        NUMBER = "number", "Numeric reading"
        BOOLEAN = "boolean", "Yes / No"
        TEXT = "text", "Short value / text"
        CHOICES = "choices", "Dropdown choices"

    template = models.ForeignKey(ChecklistTemplate, on_delete=models.CASCADE, related_name="items")
    section = models.CharField(max_length=160, blank=True)
    checkpoint_no = models.PositiveIntegerField()
    description = models.TextField()
    standard = models.TextField(blank=True)
    method = models.CharField(max_length=120, blank=True)
    frequency = models.CharField(max_length=80, blank=True)
    answer_type = models.CharField(max_length=12, choices=AnswerType.choices, default=AnswerType.TEXT)
    # Comma-separated list of allowed option values when answer_type == "choices".
    # E.g. "Operational,Non Operational,Spare"
    choices = models.CharField(max_length=500, blank=True)
    unit = models.CharField(max_length=40, blank=True)
    required = models.BooleanField(default=True)
    active = models.BooleanField(default=True)
    position = models.PositiveIntegerField(default=0)

    def get_choices_list(self):
        """Return a list of option strings for a 'choices' type item."""
        if self.answer_type == self.AnswerType.CHOICES and self.choices:
            return [c.strip() for c in self.choices.split(",") if c.strip()]
        return []

    class Meta:
        ordering = ["position", "checkpoint_no"]
        constraints = [models.UniqueConstraint(fields=["template", "checkpoint_no"], name="unique_checkpoint_per_template")]

    def __str__(self):
        return f"{self.checkpoint_no}. {self.description[:70]}"


class SiteChecklist(models.Model):
    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="checklists")
    template = models.ForeignKey(ChecklistTemplate, on_delete=models.CASCADE, related_name="site_checklists")
    category = models.CharField(max_length=60, blank=True, default="")
    position = models.PositiveIntegerField(default=0)
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ["position", "template__name"]
        constraints = [models.UniqueConstraint(fields=["site", "template"], name="unique_template_per_site")]

    def resolved_category(self):
        return (self.category or "").strip() or self.template.resolved_category()

    def __str__(self):
        return f"{self.site} — {self.template}"


class Submission(models.Model):
    site = models.ForeignKey(Site, on_delete=models.PROTECT, related_name="submissions")
    template = models.ForeignKey(ChecklistTemplate, on_delete=models.PROTECT, related_name="submissions")
    submitted_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="checklist_submissions")
    checklist_date = models.DateField(db_index=True)
    submitted_at = models.DateTimeField(default=timezone.now)
    remarks = models.TextField(blank=True)
    signer_name = models.CharField(max_length=160, blank=True)
    equipment_snapshot = models.TextField(blank=True)
    is_on_time = models.BooleanField(default=True)

    class Meta:
        ordering = ["-checklist_date", "site__name"]
        indexes = [models.Index(fields=["site", "checklist_date"], name="sub_site_date_idx")]
        constraints = [models.UniqueConstraint(fields=["site", "template", "checklist_date"], name="one_submission_per_site_template_per_day")]

    def clean(self):
        if self.submitted_by_id and not self.submitted_by.is_superuser:
            assignment = getattr(self.submitted_by, "site_assignment", None)
            if assignment is None or assignment.site_id != self.site_id:
                raise ValidationError("This user is not assigned to the selected site.")
        if self.submitted_by_id:
            assignment = getattr(self.submitted_by, "site_assignment", None)
            if not self.submitted_by.is_superuser and assignment and UserSite.objects.filter(site_id=assignment.site_id).exclude(user_id=self.submitted_by_id).exists():
                raise ValidationError("This site is assigned to a different user.")

    def __str__(self):
        return f"{self.site} — {self.checklist_date}"


class Answer(models.Model):
    submission = models.ForeignKey(Submission, on_delete=models.CASCADE, related_name="answers")
    item = models.ForeignKey(ChecklistItem, on_delete=models.PROTECT, related_name="answers")
    value = models.CharField(max_length=300, blank=True)
    comment = models.TextField(blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["submission", "item"], name="one_answer_per_item")]

    def __str__(self):
        return f"{self.item.checkpoint_no}: {self.value}"


class GlobalSettings(models.Model):
    deadline = models.TimeField(default=time(17, 0))
    reward_enabled = models.BooleanField(default=True)
    points_per_checklist = models.PositiveIntegerField(default=1)
    points_per_dgpr = models.PositiveIntegerField(default=1)
    reward_required_pct = models.PositiveIntegerField(default=90)
    checklist_daily_points = models.PositiveIntegerField(default=5)
    dgpr_daily_points = models.PositiveIntegerField(default=5)
    combo_daily_bonus = models.PositiveIntegerField(default=2)
    checklist_only_daily_points = models.PositiveIntegerField(default=10)
    silver_points = models.PositiveIntegerField(default=200)
    silver_reward_name = models.CharField(max_length=160, default="Monthly O&M Excellence Gift", blank=True)
    gold_points = models.PositiveIntegerField(default=280)
    gold_reward_name = models.CharField(max_length=160, default="Gold Monthly Excellence Gift", blank=True)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def get_solo(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    @classmethod
    def is_open(cls, now=None):
        now = timezone.localtime(now) if now is not None else timezone.localtime()
        return now.time().replace(tzinfo=None) < cls.get_solo().deadline

    @classmethod
    def cutoff_summary(cls, now=None, settings_obj=None):
        now_local = timezone.localtime(now) if now is not None else timezone.localtime()
        solo = settings_obj or cls.get_solo()
        deadline = solo.deadline
        now_mins = now_local.hour * 60 + now_local.minute
        dl_mins = deadline.hour * 60 + deadline.minute
        sunrise_mins = 6 * 60
        is_open = now_local.time().replace(tzinfo=None) < deadline
        if not is_open:
            return {
                "settings_obj": solo,
                "deadline": deadline,
                "is_open": False,
                "is_urgent": False,
                "minutes_left": 0,
                "status_label": "Locked for today",
                "day_progress_pct": 100,
            }
        mins_left = max(0, dl_mins - now_mins)
        hours, mins = divmod(mins_left, 60)
        label = f"{hours}h {mins}m left" if hours else f"{mins}m left"
        if mins_left <= 60:
            label = f"Closing soon · {label}"
        span = max(60, dl_mins - sunrise_mins)
        elapsed = max(0, min(span, now_mins - sunrise_mins))
        pct = int(round((elapsed / span) * 100)) if now_mins >= sunrise_mins else 0
        return {
            "settings_obj": solo,
            "deadline": deadline,
            "is_open": True,
            "is_urgent": mins_left <= 60,
            "minutes_left": mins_left,
            "status_label": label,
            "day_progress_pct": pct,
        }

    def __str__(self):
        return f"Daily deadline: {self.deadline:%H:%M} IST"


def compute_permission_active_until_date(now=None):
    """Return the IST date whose GlobalSettings.deadline will auto-expire a newly issued grant."""
    now = timezone.localtime(now) if now is not None else timezone.localtime()
    if GlobalSettings.is_open(now=now):
        return now.date()
    return now.date() + timedelta(days=1)


class ChecklistDatePermission(models.Model):
    """Admin-granted permission allowing a site operator to fill/refill checklists for missed or locked dates until cutoff."""

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="checklist_permissions")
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
        related_name="granted_checklist_permissions",
    )
    granted_at = models.DateTimeField(default=timezone.now)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-granted_at"]
        indexes = [models.Index(fields=["site", "revoked_at", "active_until_date"], name="cl_perm_active_idx")]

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

    def covers_date(self, target_date, today=None):
        ref_today = today or timezone.localdate()
        if target_date > ref_today:
            return False
        if self.allow_all_past:
            return True
        if self.selected_dates and target_date.isoformat() in self.selected_dates:
            return True
        if self.start_date and self.end_date and self.start_date <= target_date <= self.end_date:
            return True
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
        return f"{self.site.name} · Checklist ({self.scope_display()}, until {self.active_until_date})"


def active_checklist_permissions_for_site(site, now=None):
    """Return all currently active (non-revoked, non-expired) checklist grants for a site."""
    if not site:
        return []
    now = timezone.localtime(now) if now is not None else timezone.localtime()
    today = now.date()
    candidates = ChecklistDatePermission.objects.filter(
        site=site,
        revoked_at__isnull=True,
        active_until_date__gte=today,
    ).select_related("granted_by")
    return [perm for perm in candidates if perm.is_active(now=now)]


def has_active_checklist_permission_for_date(site, target_date, now=None):
    if not site or target_date is None:
        return False
    now = timezone.localtime(now) if now is not None else timezone.localtime()
    today = now.date()
    if target_date > today:
        return False
    return any(perm.covers_date(target_date, today=today) for perm in active_checklist_permissions_for_site(site, now=now))


def can_user_edit_checklist_date(user, site, target_date, now=None):
    """Return True if operator can submit/refill checklists for `(site, target_date)` at `now`."""
    if not user or not user.is_authenticated or user.is_staff or not site or not site.active or target_date is None:
        return False
    now = timezone.localtime(now) if now is not None else timezone.localtime()
    today = now.date()
    if target_date > today:
        return False
    if target_date == today and GlobalSettings.is_open(now=now):
        return True
    return has_active_checklist_permission_for_date(site, target_date, now=now)


class MonthlyRewardRecord(models.Model):
    """Admin tracking of monthly reward eligibility & dispatch per site/operator."""

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="monthly_rewards")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="monthly_rewards",
    )
    year = models.PositiveIntegerField()
    month = models.PositiveSmallIntegerField()
    reward_given = models.BooleanField(default=False)
    reward_tier = models.CharField(max_length=40, blank=True)
    reward_label = models.CharField(max_length=160, blank=True)
    note = models.CharField(max_length=250, blank=True)
    marked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="marked_rewards",
    )
    marked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-year", "-month", "site__name"]
        constraints = [
            models.UniqueConstraint(fields=["site", "year", "month"], name="unique_reward_record_per_site_month"),
        ]

    def __str__(self):
        return f"{self.site.name} · {self.year}-{self.month:02d} ({'Given' if self.reward_given else 'Pending'})"


class MapSite(models.Model):
    """Site coordinates and DC capacity (MWp) displayed on the 3D India Operations Map."""

    name = models.CharField(max_length=120, unique=True)
    state = models.CharField(max_length=120, blank=True)
    latitude = models.FloatField()
    longitude = models.FloatField()
    generation_mwh = models.FloatField(default=0.0)
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return f"{self.name} ({self.generation_mwh:.1f} MWp)"


class StakeholderAccount(models.Model):
    """Read-only multi-site overview account managed in Admin Settings."""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="stakeholder_account",
    )
    display_name = models.CharField(max_length=120, blank=True, default="")
    sites = models.ManyToManyField(Site, blank=True, related_name="stakeholder_accounts")
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["user__username"]

    @property
    def effective_name(self):
        return (self.display_name or self.user.get_full_name() or self.user.username or "").strip()

    @property
    def initials(self):
        parts = [p[0].upper() for p in self.effective_name.split() if p]
        return "".join(parts[:2]) or "?"

    def __str__(self):
        return f"{self.effective_name} ({self.user.username})"
