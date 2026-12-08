from django import forms

from checklist.models import Site
from reports.models import DailyReportRecipient, DailyReportSettings


class DailyReportSettingsForm(forms.ModelForm):
    class Meta:
        model = DailyReportSettings
        fields = [
            "enabled",
            "send_time",
            "checklist_date_offset",
            "dgpr_date_offset",
            "weekly_enabled",
            "weekly_day",
            "weekly_send_time",
            "monthly_enabled",
            "monthly_day",
            "monthly_send_time",
            "include_checklist",
            "include_dgpr",
            "attach_checklist_excel",
            "attach_dgpr_excel",
            "send_when_no_submissions",
        ]
        widgets = {
            "send_time": forms.TimeInput(attrs={"type": "time"}, format="%H:%M"),
            "weekly_send_time": forms.TimeInput(attrs={"type": "time"}, format="%H:%M"),
            "monthly_send_time": forms.TimeInput(attrs={"type": "time"}, format="%H:%M"),
        }
        labels = {
            "enabled": "Enable automated daily emails",
            "send_time": "Daily send time (IST)",
            "checklist_date_offset": "Checklist report date",
            "dgpr_date_offset": "DGPR report date",
            "weekly_enabled": "Enable automated weekly 7-day summary",
            "weekly_day": "Weekly summary day (IST)",
            "weekly_send_time": "Weekly send time (IST)",
            "monthly_enabled": "Enable automated monthly executive rollup (previous month)",
            "monthly_day": "Monthly send day (IST)",
            "monthly_send_time": "Monthly send time (IST)",
            "include_checklist": "Include Daily Checklist summary",
            "include_dgpr": "Include Daily DGPR summary",
            "attach_checklist_excel": "Attach Checklist Excel (.xlsx)",
            "attach_dgpr_excel": "Attach DGPR Excel (.xlsx)",
            "send_when_no_submissions": "Send even if no sites submitted yet",
        }


class DailyReportRecipientForm(forms.ModelForm):
    sites = forms.ModelMultipleChoiceField(
        queryset=Site.objects.filter(active=True).order_by("name"),
        required=False,
        widget=forms.CheckboxSelectMultiple,
        label="Specific sites (leave unchecked if 'All active sites' is enabled)",
    )

    class Meta:
        model = DailyReportRecipient
        fields = [
            "name",
            "email",
            "all_sites",
            "sites",
            "receive_checklist",
            "receive_dgpr",
            "receive_weekly",
            "receive_monthly",
            "alert_only",
            "is_active",
        ]
        labels = {
            "name": "Recipient name / role (optional)",
            "email": "Email address",
            "all_sites": "Include all active sites",
            "receive_checklist": "Send Checklist report",
            "receive_dgpr": "Send DGPR report",
            "receive_weekly": "Include in weekly Monday 7-day summary",
            "receive_monthly": "Include in monthly 1st-of-month executive rollup",
            "alert_only": "Alert-Only Mode (send scheduled mail only if faults or missing filings exist)",
            "is_active": "Active",
        }

    def clean(self):
        cleaned = super().clean()
        if not cleaned.get("receive_checklist") and not cleaned.get("receive_dgpr"):
            raise forms.ValidationError("Select at least one report type (Checklist or DGPR).")
        if not cleaned.get("all_sites") and not cleaned.get("sites"):
            raise forms.ValidationError("Select at least one site, or check 'Include all active sites'.")
        return cleaned


class TestMailForm(forms.Form):
    test_email = forms.EmailField(
        label="Send test summary to",
        widget=forms.EmailInput(attrs={"placeholder": "recipient@example.com"}),
    )
    target_date = forms.DateField(
        required=False,
        label="Report date (defaults to today IST)",
        widget=forms.DateInput(attrs={"type": "date"}),
    )
