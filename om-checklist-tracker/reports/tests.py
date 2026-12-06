from datetime import date, datetime, time
from io import StringIO
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from checklist.models import (
    Answer,
    ChecklistItem,
    ChecklistTemplate,
    Site,
    SiteChecklist,
    Submission,
    UserSite,
)
from dgpr.models import DgprDailyRecord, DgprInverter, DgprInverterGeneration
from reports.models import DailyReportLog, DailyReportRecipient, DailyReportSettings
from reports.services.digest import build_daily_digest
from reports.services.mailer import dispatch_daily_reports

User = get_user_model()
IST = ZoneInfo("Asia/Kolkata")


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class DailyMailReportsTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username="admin_user",
            password="Password123!",
            email="admin@example.com",
            is_staff=True,
            is_superuser=True,
        )
        self.operator = User.objects.create_user(
            username="op_alpha",
            password="Password123!",
            email="op@example.com",
            is_staff=False,
        )
        self.site_a = Site.objects.create(name="Alpha Solar", active=True)
        self.site_b = Site.objects.create(name="Beta Solar", active=True)
        UserSite.objects.create(user=self.operator, site=self.site_a)

        self.template = ChecklistTemplate.objects.create(
            name="Inverter 1 Checklist",
            category="Inverters",
            active=True,
        )
        self.item = ChecklistItem.objects.create(
            template=self.template,
            checkpoint_no=1,
            description="PV1 - Status Check",
            answer_type=ChecklistItem.AnswerType.CHOICES,
            choices="Operational,Non Operational,Spare",
            position=1,
        )
        SiteChecklist.objects.create(site=self.site_a, template=self.template, active=True)
        SiteChecklist.objects.create(site=self.site_b, template=self.template, active=True)

        self.target_date = date(2026, 12, 6)
        sub = Submission.objects.create(
            site=self.site_a,
            template=self.template,
            submitted_by=self.operator,
            checklist_date=self.target_date,
            remarks="String 1 needs inspection",
        )
        Answer.objects.create(submission=sub, item=self.item, value="Non Operational")

        self.inv_a = DgprInverter.objects.create(
            site=self.site_a,
            sr_no=1,
            name="Inverter 1",
            inverter_capacity_kw=320,
            total_modules=100,
            module_wp_kw=0.5,
            is_active=True,
        )
        rec_a = DgprDailyRecord.objects.create(
            site=self.site_a,
            date=self.target_date,
            irradiation=5.0,
            net_billed=200.0,
            updated_by=self.admin,
        )
        DgprInverterGeneration.objects.create(
            daily_record=rec_a,
            inverter=self.inv_a,
            generation_kwh=210.0,
            modules_cleaned=50,
        )

    def test_build_daily_digest_scoped_sites(self):
        digest = build_daily_digest(self.target_date, sites=[self.site_a])
        self.assertEqual(digest["checklist"]["sites_total"], 1)
        self.assertEqual(digest["checklist"]["sites_complete"], 1)
        self.assertEqual(digest["checklist"]["total_non_op"], 1)
        self.assertEqual(digest["dgpr"]["sites_total"], 1)
        self.assertEqual(digest["dgpr"]["sites_logged"], 1)
        self.assertAlmostEqual(digest["dgpr"]["total_plant_gen_kwh"], 210.0)
        self.assertAlmostEqual(digest["dgpr"]["total_net_billed_kwh"], 200.0)

    def test_recipient_routing_and_excel_attachments(self):
        settings_obj = DailyReportSettings.get_solo()
        settings_obj.enabled = True
        settings_obj.send_time = time(17, 15)
        settings_obj.attach_checklist_excel = True
        settings_obj.attach_dgpr_excel = True
        settings_obj.save()

        # Recipient 1: Site A only, Checklist + DGPR
        r1 = DailyReportRecipient.objects.create(
            name="Alpha Lead",
            email="alpha@example.com",
            all_sites=False,
            receive_checklist=True,
            receive_dgpr=True,
            is_active=True,
        )
        r1.sites.add(self.site_a)

        # Recipient 2: All sites, DGPR only
        DailyReportRecipient.objects.create(
            name="Gen Analyst",
            email="dgpr@example.com",
            all_sites=True,
            receive_checklist=False,
            receive_dgpr=True,
            is_active=True,
        )

        now_after = datetime(2026, 12, 6, 17, 20, tzinfo=IST)
        res = dispatch_daily_reports(target_date=self.target_date, now=now_after)
        self.assertEqual(res["sent"], 2)
        self.assertEqual(len(mail.outbox), 2)

        msg_alpha = next(m for m in mail.outbox if m.to == ["alpha@example.com"])
        self.assertIn("Alpha Solar", msg_alpha.body)
        self.assertNotIn("Beta Solar", msg_alpha.body)
        att_names_alpha = [att[0] for att in msg_alpha.attachments]
        self.assertIn("Checklist_Alpha_Solar_2026-12-06.xlsx", att_names_alpha)
        self.assertIn("DGPR_Alpha_Solar_2026-12.xlsx", att_names_alpha)

        msg_dgpr = next(m for m in mail.outbox if m.to == ["dgpr@example.com"])
        self.assertIn("DAILY DGPR SUMMARY", msg_dgpr.body)
        self.assertNotIn("DAILY CHECKLIST SUMMARY", msg_dgpr.body)
        att_names_dgpr = [att[0] for att in msg_dgpr.attachments]
        self.assertEqual(att_names_dgpr, ["DGPR_Alpha_Solar_2026-12.xlsx"])

    def test_schedule_gating_and_idempotency(self):
        settings_obj = DailyReportSettings.get_solo()
        settings_obj.enabled = False
        settings_obj.send_time = time(17, 15)
        settings_obj.save()

        DailyReportRecipient.objects.create(
            email="fleet@example.com",
            all_sites=True,
            receive_checklist=True,
            receive_dgpr=True,
        )

        # Disabled
        res1 = dispatch_daily_reports(
            target_date=self.target_date,
            now=datetime(2026, 12, 6, 18, 0, tzinfo=IST),
        )
        self.assertEqual(res1["status"], "disabled")
        self.assertEqual(len(mail.outbox), 0)

        # Enabled, but before send_time
        settings_obj.enabled = True
        settings_obj.save()
        res2 = dispatch_daily_reports(
            target_date=self.target_date,
            now=datetime(2026, 12, 6, 17, 0, tzinfo=IST),
        )
        self.assertEqual(res2["status"], "before_send_time")
        self.assertEqual(len(mail.outbox), 0)

        # At/after send_time -> sends once
        res3 = dispatch_daily_reports(
            target_date=self.target_date,
            now=datetime(2026, 12, 6, 17, 15, tzinfo=IST),
        )
        self.assertEqual(res3["sent"], 1)
        self.assertEqual(len(mail.outbox), 1)

        # Second scheduled run same day -> skipped (idempotent)
        res4 = dispatch_daily_reports(
            target_date=self.target_date,
            now=datetime(2026, 12, 6, 17, 25, tzinfo=IST),
        )
        self.assertEqual(res4["sent"], 0)
        self.assertEqual(res4["skipped"], 1)
        self.assertEqual(len(mail.outbox), 1)

    def test_management_command_dry_run_and_to(self):
        DailyReportRecipient.objects.create(email="lead@example.com", all_sites=True)
        out = StringIO()
        call_command("send_daily_summary", "--date", "2026-12-06", "--dry-run", stdout=out)
        self.assertIn("[DRY RUN]", out.getvalue())
        self.assertEqual(len(mail.outbox), 0)

        out2 = StringIO()
        call_command("send_daily_summary", "--date", "2026-12-06", "--to", "adhoc@example.com", stdout=out2)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["adhoc@example.com"])
        self.assertTrue(
            DailyReportLog.objects.filter(
                recipient_email="adhoc@example.com",
                trigger_source=DailyReportLog.TriggerSource.TEST,
                status=DailyReportLog.Status.SENT,
            ).exists()
        )

    def test_admin_ui_access_and_actions(self):
        url = reverse("reports:mail-settings")
        # Operator blocked
        self.client.force_login(self.operator)
        resp_op = self.client.get(url)
        self.assertEqual(resp_op.status_code, 302)

        # Admin allowed
        self.client.force_login(self.admin)
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)

        # Save settings
        resp_save = self.client.post(
            url,
            {
                "save_mail_settings": "1",
                "enabled": "on",
                "send_time": "18:30",
                "include_checklist": "on",
                "include_dgpr": "on",
                "attach_checklist_excel": "on",
                "attach_dgpr_excel": "on",
                "send_when_no_submissions": "on",
            },
        )
        self.assertRedirects(resp_save, url)
        s = DailyReportSettings.get_solo()
        self.assertTrue(s.enabled)
        self.assertEqual(s.send_time, time(18, 30))

        # Add site-specific recipient
        resp_add = self.client.post(
            url,
            {
                "add_recipient": "1",
                "name": "Site B Manager",
                "email": "beta@example.com",
                "sites": [str(self.site_b.id)],
                "receive_checklist": "on",
                "is_active": "on",
            },
        )
        self.assertRedirects(resp_add, url)
        rec = DailyReportRecipient.objects.get(email="beta@example.com")
        self.assertFalse(rec.receive_dgpr)
        self.assertEqual(list(rec.sites.all()), [self.site_b])

        # Preview works
        preview_resp = self.client.get(reverse("reports:preview-digest") + "?date=2026-12-06")
        self.assertEqual(preview_resp.status_code, 200)
        self.assertIn(b"Alpha Solar", preview_resp.content)
