from datetime import datetime

from django import forms
from django.utils import timezone

from .models import DgprDailyRecord, DgprInverter


class DgprSettingsForm(forms.Form):
    tariff_inr = forms.FloatField(
        required=False,
        widget=forms.NumberInput(attrs={"step": "0.0001", "placeholder": "Optional (leave blank for N/A)"}),
    )
    projected_pr = forms.FloatField(
        required=False,
        widget=forms.NumberInput(attrs={"step": "0.01", "placeholder": "Optional % (e.g. 78.5)"}),
    )
    projected_generation_kwh = forms.FloatField(
        required=False,
        widget=forms.NumberInput(attrs={"step": "0.01", "placeholder": "Optional kWh (e.g. 295000)"}),
    )
    projected_gii = forms.FloatField(
        required=False,
        widget=forms.NumberInput(attrs={"step": "0.001", "placeholder": "Optional kWh/m² (e.g. 175.0)"}),
    )


class DgprInverterForm(forms.ModelForm):
    class Meta:
        model = DgprInverter
        fields = ["sr_no", "name", "inverter_capacity_kw", "total_modules", "module_wp_kw", "is_active"]
        widgets = {
            "inverter_capacity_kw": forms.NumberInput(attrs={"step": "0.01", "placeholder": "e.g. 320"}),
            "module_wp_kw": forms.NumberInput(attrs={"step": "0.001", "placeholder": "e.g. 0.55"}),
        }


class DgprDailyRecordForm(forms.ModelForm):
    filled_by = forms.CharField(
        required=False,
        max_length=160,
        label="Filled by (Operator / Incharge Name)",
        widget=forms.TextInput(attrs={"placeholder": "Enter name of person who filled DGPR"}),
    )

    class Meta:
        model = DgprDailyRecord
        fields = ["date", "irradiation", "net_billed", "filled_by"]
        widgets = {
            "date": forms.DateInput(attrs={"type": "date"}),
            "irradiation": forms.NumberInput(attrs={"step": "0.0001", "min": "0", "placeholder": "kWh/m²"}),
            "net_billed": forms.NumberInput(attrs={"step": "0.01", "min": "0", "placeholder": "kWh"}),
        }

    def clean_irradiation(self):
        val = self.cleaned_data.get("irradiation")
        if val is not None and val < 0:
            raise forms.ValidationError("Irradiation cannot be negative.")
        return val

    def clean_net_billed(self):
        val = self.cleaned_data.get("net_billed")
        if val is not None and val < 0:
            raise forms.ValidationError("Net Billed cannot be negative.")
        return val


class DgprWorkbookImportForm(forms.Form):
    file = forms.FileField(help_text="Upload an Excel/CSV file structured like the DGPR GENERATION sheet.")


class DgprDatePermissionForm(forms.Form):
    allow_all_past = forms.BooleanField(
        required=False,
        label="Allow all missed / past dates",
    )
    start_date = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
        label="Missed date (from)",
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
        widget=forms.TextInput(attrs={"placeholder": "Reason (optional)"}),
    )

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
                    raise forms.ValidationError(f"Invalid calendar date: {tok}")
                if dt > today:
                    raise forms.ValidationError("Cannot grant backfill permission for future dates.")
                parsed_selected.append(dt)
        parsed_selected = sorted(set(parsed_selected))

        if allow_all:
            cleaned["start_date"] = None
            cleaned["end_date"] = None
            cleaned["selected_dates"] = []
            return cleaned

        if not start_d and not parsed_selected:
            raise forms.ValidationError("Select a missed date (or enable 'Allow all missed / past dates').")
        if start_d:
            if not end_d:
                end_d = start_d
            if start_d > end_d:
                raise forms.ValidationError("'From date' cannot be after 'To date'.")
            if end_d > today:
                raise forms.ValidationError("Cannot grant backfill permission for future dates.")
        elif end_d:
            raise forms.ValidationError("Select 'From date' when setting 'To date'.")
        cleaned["start_date"] = start_d
        cleaned["end_date"] = end_d
        cleaned["selected_dates"] = [d.isoformat() for d in parsed_selected]
        return cleaned
