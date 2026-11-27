from django import forms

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
    class Meta:
        model = DgprDailyRecord
        fields = ["date", "irradiation", "net_billed"]
        widgets = {
            "date": forms.DateInput(attrs={"type": "date"}),
            "irradiation": forms.NumberInput(attrs={"step": "0.0001", "placeholder": "kWh/m²"}),
            "net_billed": forms.NumberInput(attrs={"step": "0.01", "placeholder": "kWh"}),
        }


class DgprWorkbookImportForm(forms.Form):
    file = forms.FileField(help_text="Upload an Excel/CSV file structured like the DGPR GENERATION sheet.")
