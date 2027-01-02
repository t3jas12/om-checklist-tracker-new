import base64
import re
from datetime import datetime

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import UserCreationForm
from django.db.models import Q
from django.utils import timezone

from .models import CATEGORY_CHOICES, ChecklistItem, ChecklistTemplate, GlobalSettings, MapSite, Site, SiteChecklist, SiteEquipment, SiteIncharge, StakeholderAccount

User = get_user_model()


class DeadlineForm(forms.ModelForm):
    class Meta:
        model = GlobalSettings
        fields = ["deadline"]
        widgets = {"deadline": forms.TimeInput(attrs={"type": "time"}, format="%H:%M")}


class RewardSettingsForm(forms.ModelForm):
    class Meta:
        model = GlobalSettings
        fields = [
            "reward_enabled",
            "points_per_checklist",
            "points_per_dgpr",
            "reward_required_pct",
            "silver_reward_name",
        ]
        labels = {
            "reward_enabled": "Enable monthly operator rewards system",
            "points_per_checklist": "Points per Checklist (on-time)",
            "points_per_dgpr": "Points per DPGR (on-time)",
            "reward_required_pct": "Monthly % required for reward (1–100%)",
            "silver_reward_name": "Monthly Reward / Gift name",
        }
        widgets = {
            "points_per_checklist": forms.NumberInput(attrs={"min": 1, "max": 100}),
            "points_per_dgpr": forms.NumberInput(attrs={"min": 0, "max": 100}),
            "reward_required_pct": forms.NumberInput(attrs={"min": 1, "max": 100}),
            "silver_reward_name": forms.TextInput(attrs={"placeholder": "e.g. Monthly O&M Excellence Gift"}),
        }

    def clean_reward_required_pct(self):
        val = self.cleaned_data.get("reward_required_pct")
        if val is None or val < 1 or val > 100:
            raise forms.ValidationError("Enter a percentage between 1 and 100.")
        return val

    def save(self, commit=True):
        instance = super().save(commit=False)
        instance.gold_points = 0
        instance.gold_reward_name = ""
        if commit:
            instance.save()
        return instance


class SiteForm(forms.ModelForm):
    class Meta:
        model = Site
        fields = ["name", "company", "location", "active"]


class EquipmentForm(forms.ModelForm):
    class Meta:
        model = SiteEquipment
        fields = ["name"]
        labels = {"name": "Equipment name"}


_ACCEPTED_UPLOAD_EXTS = (
    ".xlsx", ".xls", ".xlx", ".xlsm", ".xlsb", ".xltx", ".xltm", ".ods", ".csv", ".tsv", ".pdf",
)


class ChecklistUploadForm(forms.Form):
    template_name = forms.CharField(max_length=160, label="Checklist name", widget=forms.TextInput(attrs={"placeholder": "e.g. 11 KV Equipment Control Panel"}))
    category = forms.ChoiceField(
        choices=[("", "Auto-detect from name / equipment")] + CATEGORY_CHOICES,
        required=False,
        label="Checklist group (optional)",
    )
    sibling_count = forms.IntegerField(
        min_value=1,
        max_value=50,
        initial=1,
        required=False,
        label="Number of checklists to add (count)",
        widget=forms.NumberInput(attrs={"min": 1, "max": 50, "value": 1}),
    )
    file = forms.FileField(label="Checklist file (Excel .xlsx / .xls / .xlx, CSV, or PDF)")
    assign_to_sites = forms.ModelMultipleChoiceField(
        queryset=Site.objects.filter(active=True).order_by("name"),
        required=False,
        label="Assign to sites immediately (optional)",
        widget=forms.CheckboxSelectMultiple,
    )

    def clean_sibling_count(self):
        val = self.cleaned_data.get("sibling_count")
        return 1 if val in (None, "") else val

    def clean_file(self):
        f = self.cleaned_data["file"]
        name = f.name.lower()
        if not name.endswith(_ACCEPTED_UPLOAD_EXTS):
            raise forms.ValidationError("Accepted formats: .xlsx, .xls, .xlx, .xlsm, .xlsb, .ods, .csv, .tsv, or .pdf.")
        return f


class InverterMatrixUploadForm(forms.Form):
    template_name = forms.CharField(
        max_length=160,
        label="Inverter matrix name",
        widget=forms.TextInput(attrs={"placeholder": "e.g. DL4 Dhansa Inverter Checklist"}),
    )
    file = forms.FileField(label="Inverter workbook (.xlsx / .xlsm)")
    create_healthiness = forms.BooleanField(
        required=False,
        initial=True,
        label="Include mandatory Healthiness Check checklist (#1 before Inverters)",
    )
    assign_to_sites = forms.ModelMultipleChoiceField(
        queryset=Site.objects.filter(active=True).order_by("name"),
        required=False,
        label="Assign to sites immediately (optional)",
        widget=forms.CheckboxSelectMultiple,
    )

    def clean_file(self):
        f = self.cleaned_data["file"]
        if not f.name.lower().endswith((".xlsx", ".xlsm")):
            raise forms.ValidationError("Upload an Excel workbook (.xlsx or .xlsm) containing INVERTER sheets.")
        return f


class ChecklistTemplateEditForm(forms.ModelForm):
    category = forms.ChoiceField(
        choices=[("", "Auto-detect from name / equipment")] + CATEGORY_CHOICES,
        required=False,
        label="Checklist group",
    )

    class Meta:
        model = ChecklistTemplate
        fields = ["name", "category", "document_number", "company", "equipment_name", "active"]
        labels = {
            "name": "Checklist name",
            "document_number": "Document number",
            "company": "Company",
            "equipment_name": "Equipment name",
            "active": "Active",
        }

    def clean_name(self):
        name = self.cleaned_data["name"].strip()
        if not name:
            raise forms.ValidationError("Checklist name is required.")
        qs = ChecklistTemplate.objects.filter(name=name, version=self.instance.version)
        if self.instance.pk:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise forms.ValidationError(f"A checklist named '{name}' (v{self.instance.version}) already exists.")
        return name


class ChecklistItemCreateForm(forms.ModelForm):
    class Meta:
        model = ChecklistItem
        fields = [
            "checkpoint_no",
            "position",
            "section",
            "description",
            "standard",
            "method",
            "frequency",
            "answer_type",
            "choices",
            "unit",
            "required",
        ]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 2}),
            "standard": forms.Textarea(attrs={"rows": 2}),
        }

    def __init__(self, *args, template=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.template = template

    def clean_checkpoint_no(self):
        cp = self.cleaned_data.get("checkpoint_no")
        if cp is None or cp < 1:
            raise forms.ValidationError("Checkpoint number must be at least 1.")
        if self.template and ChecklistItem.objects.filter(template=self.template, checkpoint_no=cp).exists():
            raise forms.ValidationError(f"Checkpoint #{cp} already exists in this checklist.")
        return cp

    def clean(self):
        cleaned = super().clean()
        answer_type = cleaned.get("answer_type")
        choices = (cleaned.get("choices") or "").strip()
        if answer_type == ChecklistItem.AnswerType.CHOICES and not [c for c in choices.split(",") if c.strip()]:
            self.add_error("choices", "Provide at least one comma-separated option for Dropdown choices.")
        return cleaned


class SiteChecklistAssignForm(forms.ModelForm):
    category = forms.ChoiceField(
        choices=[("", "Use template group (auto)")] + CATEGORY_CHOICES,
        required=False,
        label="Group / section override (optional)",
    )

    class Meta:
        model = SiteChecklist
        fields = ["template", "category", "position", "active"]
        labels = {"template": "Checklist template", "position": "Sequence (0 = any order)"}

    def __init__(self, *args, site=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.site = site
        if site:
            assigned_ids = site.checklists.values_list("template_id", flat=True)
            self.fields["template"].queryset = ChecklistTemplate.objects.exclude(pk__in=assigned_ids).order_by("name", "-version")
        self.fields["position"].help_text = "Use 0 to let the operator choose any order. Positive numbers enforce sequence; the lowest pending sequence must be completed first."
        self.fields["position"].widget.attrs.update({"min": 0, "step": 1})

    def clean(self):
        cleaned = super().clean()
        template = cleaned.get("template")
        if template and self.site:
            if SiteChecklist.objects.filter(site=self.site, template=template).exists():
                raise forms.ValidationError("This template is already assigned to the site.")
        return cleaned


class UserProvisionForm(UserCreationForm):
    email = forms.EmailField(required=False)
    site = forms.ModelChoiceField(queryset=Site.objects.none())

    class Meta(UserCreationForm.Meta):
        model = User
        fields = ("username", "email", "first_name", "last_name", "site")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["site"].queryset = Site.objects.filter(active=True).order_by("name")

    def clean_username(self):
        username = self.cleaned_data["username"].strip()
        if username.lower() == "deadcalm":
            raise forms.ValidationError("This username is reserved and cannot be registered.")
        return username

    def clean_site(self):
        site = self.cleaned_data["site"]
        if hasattr(site, "user_assignment"):
            raise forms.ValidationError("This site already has an assigned user.")
        return site


class AdminCredentialChangeForm(forms.Form):
    new_username = forms.CharField(
        max_length=150,
        label="New Admin UserID",
        required=True,
        widget=forms.TextInput(attrs={"placeholder": "Enter new admin UserID"}),
    )
    new_password = forms.CharField(
        label="New Password",
        required=False,
        widget=forms.PasswordInput(attrs={"placeholder": "Leave blank to keep current password"}),
        help_text="Leave blank if you only want to change the UserID.",
    )
    confirm_password = forms.CharField(
        label="Confirm New Password",
        required=False,
        widget=forms.PasswordInput(attrs={"placeholder": "Re-enter new password"}),
    )
    verification_passcode = forms.CharField(
        label="Passcode Verification",
        required=True,
        widget=forms.PasswordInput(attrs={"placeholder": "Enter verification passcode"}),
        help_text="Required: Enter security verification passcode before finalizing changes.",
    )

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        if user and not self.is_bound:
            self.fields["new_username"].initial = user.username

    def clean_new_username(self):
        username = self.cleaned_data["new_username"].strip()
        if username.lower() == "deadcalm":
            raise forms.ValidationError("This UserID is reserved for the Primary Administrator and cannot be used.")
        existing = User.objects.filter(username__iexact=username)
        if self.user:
            existing = existing.exclude(pk=self.user.pk)
        if existing.exists():
            raise forms.ValidationError("A user with this UserID already exists. Please choose a different UserID.")
        return username

    def clean(self):
        cleaned_data = super().clean()
        new_password = cleaned_data.get("new_password")
        confirm_password = cleaned_data.get("confirm_password")
        if new_password:
            if len(new_password) < 6:
                self.add_error("new_password", "Password must be at least 6 characters long.")
            if new_password != confirm_password:
                self.add_error("confirm_password", "Passwords do not match.")
        return cleaned_data

    def clean_verification_passcode(self):
        passcode = self.cleaned_data.get("verification_passcode", "").strip()
        PRIMARY_PASSCODE = "TalfSolar"
        primary_user = User.objects.filter(username__iexact="deadcalm").first()
        is_valid = (
            passcode == PRIMARY_PASSCODE
            or (primary_user and primary_user.check_password(passcode))
            or (self.user and self.user.check_password(passcode))
        )
        if not is_valid:
            raise forms.ValidationError("Incorrect passcode. Credential changes cannot be finalized without valid verification.")
        return passcode


class UserEditForm(forms.ModelForm):
    site = forms.ModelChoiceField(queryset=Site.objects.none(), required=False, empty_label="Not assigned")

    class Meta:
        model = User
        fields = ("first_name", "last_name", "email", "is_active")

    def __init__(self, *args, **kwargs):
        self.edit_user = kwargs.get("instance")
        super().__init__(*args, **kwargs)
        current_site_id = None
        if self.edit_user:
            assignment = getattr(self.edit_user, "site_assignment", None)
            current_site_id = assignment.site_id if assignment else None
        sites = Site.objects.filter(active=True)
        if current_site_id:
            sites = Site.objects.filter(Q(active=True) | Q(pk=current_site_id))
        self.fields["site"].queryset = sites.order_by("name")
        if self.edit_user:
            self.fields["site"].initial = current_site_id

    def clean_site(self):
        site = self.cleaned_data.get("site")
        if site:
            assignment = getattr(site, "user_assignment", None)
            if assignment and assignment.user_id != self.edit_user.pk:
                raise forms.ValidationError("This site already has an assigned user.")
        return site


class MissedDatePermissionForm(forms.Form):
    TARGET_CHOICES = [
        ("checklist", "Checklist"),
        ("dgpr", "DPGR"),
        ("both", "Both (Checklist & DPGR)"),
    ]

    site = forms.ModelChoiceField(
        queryset=Site.objects.none(),
        label="Solar site",
    )
    permission_for = forms.ChoiceField(
        choices=TARGET_CHOICES,
        label="Grant permission for",
        initial="checklist",
    )
    allow_all_past = forms.BooleanField(
        required=False,
        label="Allow all missed / past dates",
    )
    start_date = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
        label="Dates from",
    )
    end_date = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
        label="To date (optional)",
    )
    selected_dates = forms.CharField(
        required=False,
        widget=forms.HiddenInput(),
    )
    note = forms.CharField(
        required=False,
        max_length=200,
        widget=forms.TextInput(attrs={"placeholder": "Reason / note (optional)"}),
        label="Reason / note (optional)",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["site"].queryset = Site.objects.filter(active=True).order_by("name")

    def clean(self):
        cleaned = super().clean()
        allow_all = cleaned.get("allow_all_past")
        start_d = cleaned.get("start_date")
        end_d = cleaned.get("end_date")
        raw_sel = (cleaned.get("selected_dates") or "").strip()
        today = timezone.localdate()

        parsed_selected = []
        if raw_sel:
            for token in raw_sel.split(","):
                tok = token.strip()
                if not tok:
                    continue
                try:
                    dt = datetime.strptime(tok, "%Y-%m-%d").date()
                except ValueError:
                    raise forms.ValidationError(f"Invalid calendar date selected: {tok}")
                if dt > today:
                    raise forms.ValidationError("Cannot grant permission for future dates.")
                parsed_selected.append(dt)
        parsed_selected = sorted(set(parsed_selected))

        if allow_all:
            cleaned["start_date"] = None
            cleaned["end_date"] = None
            cleaned["selected_dates"] = []
            return cleaned

        if not start_d and not parsed_selected:
            raise forms.ValidationError(
                "Select a 'Dates from' range, pick random day(s) on the calendar, or tick 'Allow all missed / past dates'."
            )

        if start_d:
            if not end_d:
                end_d = start_d
            if start_d > end_d:
                raise forms.ValidationError("'Dates from' cannot be after 'To date'.")
            if end_d > today:
                raise forms.ValidationError("Cannot grant permission for future dates.")
        elif end_d:
            raise forms.ValidationError("Enter 'Dates from' when setting a 'To date'.")

        cleaned["start_date"] = start_d
        cleaned["end_date"] = end_d
        cleaned["selected_dates"] = [d.isoformat() for d in parsed_selected]
        return cleaned


class MapSiteForm(forms.ModelForm):
    class Meta:
        model = MapSite
        fields = ["name", "state", "latitude", "longitude", "generation_mwh"]
        labels = {
            "name": "Site Name",
            "state": "State / Region",
            "latitude": "Latitude (°N)",
            "longitude": "Longitude (°E)",
            "generation_mwh": "DC Capacity (MWp)",
        }
        widgets = {
            "name": forms.TextInput(attrs={"placeholder": "e.g., Bhadla Solar Park"}),
            "state": forms.TextInput(attrs={"placeholder": "e.g., Rajasthan"}),
            "latitude": forms.NumberInput(attrs={"step": "0.0001", "min": "5.0", "max": "38.5", "placeholder": "e.g., 27.5396"}),
            "longitude": forms.NumberInput(attrs={"step": "0.0001", "min": "67.0", "max": "98.5", "placeholder": "e.g., 71.9153"}),
            "generation_mwh": forms.NumberInput(attrs={"step": "0.1", "min": "0", "placeholder": "e.g., 150.0"}),
        }

    def clean_latitude(self):
        lat = self.cleaned_data["latitude"]
        if not (5.0 <= lat <= 38.5):
            raise forms.ValidationError("Latitude must be within India (5.0°N to 38.5°N).")
        return lat

    def clean_longitude(self):
        lon = self.cleaned_data["longitude"]
        if not (67.0 <= lon <= 98.5):
            raise forms.ValidationError("Longitude must be within India (67.0°E to 98.5°E).")
        return lon

    def clean_generation_mwh(self):
        mwh = self.cleaned_data["generation_mwh"]
        if mwh < 0:
            raise forms.ValidationError("DC Capacity (MWp) cannot be negative.")
        return mwh


_DATA_URI_RE = re.compile(r"^data:image/(jpeg|png|webp|gif);base64,([A-Za-z0-9+/=]+)$")


def _detect_image_mime(raw_bytes):
    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw_bytes.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(raw_bytes) >= 12 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP":
        return "image/webp"
    return None


class SiteInchargeForm(forms.ModelForm):
    photo = forms.FileField(
        required=False,
        label="User Photo",
        widget=forms.ClearableFileInput(attrs={"accept": "image/png,image/jpeg,image/webp,image/gif"}),
    )
    cropped_photo_data_uri = forms.CharField(required=False, widget=forms.HiddenInput())
    remove_photo = forms.BooleanField(required=False, label="Remove existing photo")

    class Meta:
        model = SiteIncharge
        fields = ["site", "name", "site_description"]
        labels = {
            "site": "Site (User Account)",
            "name": "User / Incharge Name",
            "site_description": "Site Description (Optional)",
        }
        widgets = {
            "name": forms.TextInput(attrs={"placeholder": "e.g., Ramesh Kumar"}),
            "site_description": forms.TextInput(attrs={"placeholder": "Optional role/area note, e.g., Morning Shift · Block A"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["site"].queryset = Site.objects.filter(active=True).order_by("name")

    def clean_name(self):
        name = (self.cleaned_data.get("name") or "").strip()
        if not name:
            raise forms.ValidationError("Enter the user's name.")
        return name

    def clean(self):
        cleaned = super().clean()
        site = cleaned.get("site")
        name = cleaned.get("name")
        if site and name:
            dup_qs = SiteIncharge.objects.filter(site=site, name__iexact=name, active=True)
            if self.instance and self.instance.pk:
                dup_qs = dup_qs.exclude(pk=self.instance.pk)
            if dup_qs.exists():
                raise forms.ValidationError(f"'{name}' is already assigned to {site.name}.")

        cropped = (cleaned.get("cropped_photo_data_uri") or "").strip()
        uploaded = cleaned.get("photo")
        remove_photo = cleaned.get("remove_photo")
        resolved_uri = self.instance.photo_data_uri if (self.instance and self.instance.pk) else ""

        if remove_photo:
            resolved_uri = ""
        elif cropped:
            m = _DATA_URI_RE.match(cropped)
            if not m:
                raise forms.ValidationError("Invalid image format.")
            try:
                decoded = base64.b64decode(m.group(2), validate=True)
            except ValueError:
                raise forms.ValidationError("Invalid encoded photo data.")
            if len(decoded) > 450 * 1024:
                raise forms.ValidationError("Processed photo exceeds 450 KB.")
            resolved_uri = cropped
        elif uploaded is not None:
            if uploaded.size > 2 * 1024 * 1024:
                raise forms.ValidationError("Uploaded photo must be 2 MB or smaller.")
            raw = uploaded.read()
            mime = _detect_image_mime(raw)
            if not mime:
                raise forms.ValidationError("Upload a valid PNG, JPEG, WebP, or GIF image.")
            resolved_uri = f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"

        cleaned["resolved_photo_data_uri"] = resolved_uri
        return cleaned

    def save(self, commit=True):
        obj = super().save(commit=False)
        obj.name = self.cleaned_data["name"]
        obj.site_description = (self.cleaned_data.get("site_description") or "").strip()
        obj.photo_data_uri = self.cleaned_data.get("resolved_photo_data_uri", "")
        if commit:
            obj.save()
        return obj


class StakeholderAccountForm(forms.Form):
    """Create or update a read-only multi-site overview account in Admin Settings."""

    username = forms.CharField(
        max_length=150,
        label="UserID",
        widget=forms.TextInput(attrs={"placeholder": "e.g. portfolio_partner"}),
    )
    display_name = forms.CharField(
        max_length=120,
        required=False,
        label="Display name",
        widget=forms.TextInput(attrs={"placeholder": "e.g. GreenGrid Holdings"}),
    )
    password = forms.CharField(
        required=False,
        label="Password",
        widget=forms.PasswordInput(attrs={"placeholder": "Set password (leave blank when editing to keep current)"}),
    )
    sites = forms.ModelMultipleChoiceField(
        queryset=Site.objects.filter(active=True).order_by("name"),
        required=False,
        label="Assigned solar sites",
        widget=forms.CheckboxSelectMultiple,
    )
    active = forms.BooleanField(required=False, initial=True, label="Active access")

    def __init__(self, *args, instance=None, **kwargs):
        self.instance = instance
        if instance is not None and "initial" not in kwargs:
            kwargs["initial"] = {
                "username": instance.user.username,
                "display_name": instance.display_name or instance.user.first_name,
                "sites": list(instance.sites.values_list("id", flat=True)),
                "active": instance.active,
            }
        super().__init__(*args, **kwargs)
        self.fields["sites"].queryset = Site.objects.filter(active=True).order_by("name")

    def clean_username(self):
        uname = (self.cleaned_data.get("username") or "").strip()
        if not uname:
            raise forms.ValidationError("Enter a UserID.")
        if not re.match(r"^[\w.@+-]+$", uname):
            raise forms.ValidationError("Use letters, digits, or @/./+/-/_ only.")
        qs = User.objects.filter(username__iexact=uname)
        if self.instance and self.instance.pk:
            qs = qs.exclude(pk=self.instance.user_id)
        if qs.exists():
            raise forms.ValidationError(f"UserID '{uname}' is already in use.")
        return uname

    def clean_password(self):
        pwd = self.cleaned_data.get("password") or ""
        if not (self.instance and self.instance.pk) and not pwd:
            raise forms.ValidationError("Password is required when creating a new account.")
        if pwd and len(pwd) < 6:
            raise forms.ValidationError("Password must be at least 6 characters.")
        return pwd

    def save(self):
        uname = self.cleaned_data["username"]
        disp = (self.cleaned_data.get("display_name") or "").strip()
        pwd = self.cleaned_data.get("password") or ""
        selected_sites = list(self.cleaned_data.get("sites") or [])
        is_act = bool(self.cleaned_data.get("active"))

        if self.instance and self.instance.pk:
            acc = self.instance
            u = acc.user
            u.username = uname
            u.first_name = disp[:150]
            u.is_active = is_act
            if pwd:
                u.set_password(pwd)
            u.save()
            acc.display_name = disp
            acc.active = is_act
            acc.save()
            acc.sites.set(selected_sites)
            return acc

        u = User.objects.create_user(
            username=uname,
            password=pwd,
            first_name=disp[:150],
            is_staff=False,
            is_active=is_act,
        )
        acc = StakeholderAccount.objects.create(user=u, display_name=disp, active=is_act)
        acc.sites.set(selected_sites)
        return acc
