from datetime import date, datetime, time, timedelta
from io import BytesIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from openpyxl import Workbook, load_workbook

from .models import Answer, ChecklistItem, ChecklistTemplate, GlobalSettings, Site, SiteChecklist, SiteEquipment, SiteIncharge, Submission, UserSite

User = get_user_model()


class ChecklistWorkflowTests(TestCase):
    def setUp(self):
        self.site = Site.objects.create(name="North Solar")
        SiteEquipment.objects.create(site=self.site, name="Transformer 1")
        self.user = User.objects.create_user(username="operator", password="secure-test-password")
        UserSite.objects.create(user=self.user, site=self.site)
        self.template = ChecklistTemplate.objects.create(name="Test Trafo", version=1)
        self.number_item = ChecklistItem.objects.create(template=self.template, checkpoint_no=1, description="Winding temperature", standard="Below 80 C", answer_type="number", position=1)
        self.boolean_item = ChecklistItem.objects.create(template=self.template, checkpoint_no=2, description="Oil leak check", standard="No leakage", answer_type="boolean", position=2)
        settings = GlobalSettings.get_solo()
        settings.deadline = time(23, 59)
        settings.save()

    def form_data(self, **extra):
        values = {
            f"item_{self.number_item.id}": "62.5",
            f"comment_{self.number_item.id}": "Within expected range",
            f"item_{self.boolean_item.id}": "YES",
            f"comment_{self.boolean_item.id}": "No visible leak",
            "remarks": "Routine inspection completed",
        }
        values.update(extra)
        return values

    def post_preview(self, data=None):
        return self.client.post("/checklist/", data or self.form_data())

    def test_preview_does_not_persist_submission_and_shows_all_values(self):
        self.client.force_login(self.user)
        response = self.post_preview()
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "checklist/checklist_preview.html")
        self.assertContains(response, "62.5")
        self.assertContains(response, "Within expected range")
        self.assertContains(response, "Routine inspection completed")
        self.assertFalse(Submission.objects.exists())
        self.assertFalse(Answer.objects.exists())

    def test_user_can_finalize_after_review_and_read_saved_submission(self):
        self.client.force_login(self.user)
        self.post_preview()
        lockin = self.client.get("/checklist/finalize/")
        self.assertEqual(lockin.status_code, 200)
        self.assertTemplateUsed(lockin, "checklist/checklist_lockin.html")
        response = self.client.post("/checklist/finalize/", {"confirm_lockin": "yes"})
        submission = Submission.objects.get(site=self.site, checklist_date=timezone.localdate())
        self.assertRedirects(response, f"/submissions/{submission.pk}/review/")
        self.assertEqual(submission.answers.count(), 2)
        self.assertEqual(submission.answers.get(item=self.number_item).comment, "Within expected range")
        self.assertEqual(submission.remarks, "Routine inspection completed")
        review = self.client.get(f"/submissions/{submission.pk}/review/")
        self.assertEqual(review.status_code, 200)
        self.assertContains(review, "No visible leak")
        self.assertContains(review, "Routine inspection completed")
        self.assertEqual(submission.equipment_snapshot, "Transformer 1")

    def test_invalid_preview_does_not_create_draft_or_submission(self):
        self.client.force_login(self.user)
        response = self.post_preview(self.form_data(**{f"item_{self.number_item.id}": "not a number"}))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Submission.objects.exists())
        self.assertFalse(self.client.session.get("checklist_draft_" + str(self.user.pk)))

    def test_cutoff_is_checked_for_preview_and_final_lockin(self):
        settings = GlobalSettings.get_solo()
        settings.deadline = time(17, 0)
        settings.save()
        self.client.force_login(self.user)
        with patch("checklist.models.timezone.localtime", return_value=timezone.make_aware(datetime(2026, 11, 20, 16, 59))):
            self.post_preview()
        with patch("checklist.models.timezone.localtime", return_value=timezone.make_aware(datetime(2026, 11, 20, 16, 59))):
            self.client.get("/checklist/finalize/")
        with patch("checklist.models.timezone.localtime", return_value=timezone.make_aware(datetime(2026, 11, 20, 17, 0))):
            response = self.client.post("/checklist/finalize/", {"confirm_lockin": "yes"})
        self.assertRedirects(response, "/")
        self.assertFalse(Submission.objects.exists())

    def test_finalize_requires_existing_server_side_preview(self):
        self.client.force_login(self.user)
        response = self.client.get("/checklist/finalize/")
        self.assertRedirects(response, f"/checklist/?template_id={self.template.pk}")
        self.assertFalse(Submission.objects.exists())

    def test_lockin_requires_explicit_confirmation(self):
        self.client.force_login(self.user)
        self.post_preview()
        response = self.client.post("/checklist/finalize/", {})
        self.assertRedirects(response, f"/checklist/finalize/?template_id={self.template.pk}")
        self.assertFalse(Submission.objects.exists())

    def test_regular_user_cannot_review_another_users_submission_or_download_pdf(self):
        other = User.objects.create_user(username="other", password="secure-test-password")
        other_site = Site.objects.create(name="South Solar")
        UserSite.objects.create(user=other, site=other_site)
        submission = Submission.objects.create(site=other_site, template=self.template, submitted_by=other, checklist_date=date(2026, 11, 19))
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(f"/submissions/{submission.pk}/review/").status_code, 403)
        self.assertEqual(self.client.get(f"/admin/submissions/{submission.pk}/pdf/").status_code, 302)

    def test_operator_excel_review_contains_answers_and_comments(self):
        submission = Submission.objects.create(site=self.site, template=self.template, submitted_by=self.user, checklist_date=date(2026, 11, 19), remarks="All good")
        Answer.objects.create(submission=submission, item=self.number_item, value="65", comment="Checked")
        self.client.force_login(self.user)
        response = self.client.get(f"/submissions/{submission.pk}/excel/")
        self.assertEqual(response["Content-Type"], "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        workbook = load_workbook(BytesIO(response.content), data_only=True)
        self.assertIn("Submission review", workbook.sheetnames)
        rows = list(workbook["Submission review"].values)
        self.assertIn((1, "Winding temperature", "65", "Checked"), rows)
        self.assertIn(("Overall remarks", "All good", None, None), rows)

    def test_admin_can_export_pdf_and_excel(self):
        admin = User.objects.create_superuser(username="admin", password="strong-admin-password")
        submission = Submission.objects.create(site=self.site, template=self.template, submitted_by=admin, checklist_date=date(2026, 11, 19))
        Answer.objects.create(submission=submission, item=self.number_item, value="65", comment="Checked")
        self.client.force_login(admin)
        pdf = self.client.get(f"/admin/submissions/{submission.id}/pdf/")
        xlsx = self.client.get(f"/admin/submissions/{submission.id}/xlsx/")
        self.assertEqual(pdf["Content-Type"], "application/pdf")
        self.assertTrue(pdf.content.startswith(b"%PDF"))
        self.assertEqual(xlsx["Content-Type"], "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        workbook = load_workbook(BytesIO(xlsx.content), data_only=True)
        self.assertEqual(workbook["spv"]["Z7"].value, "65")
        self.assertIn("Submission review", workbook.sheetnames)

    def test_admin_can_edit_user_and_assignment(self):
        admin = User.objects.create_superuser(username="admin", password="strong-admin-password")
        second_site = Site.objects.create(name="East Solar")
        self.client.force_login(admin)
        response = self.client.post(f"/manage/users/{self.user.pk}/edit/", {
            "first_name": "Asha", "last_name": "Operator", "email": "asha@example.com",
            "is_active": "on", "site": str(second_site.pk),
        })
        self.assertRedirects(response, "/manage/users/")
        self.user.refresh_from_db()
        self.assertEqual(self.user.first_name, "Asha")
        self.assertEqual(self.user.email, "asha@example.com")
        self.assertEqual(self.user.site_assignment.site, second_site)
        self.assertEqual(self.user.username, "operator")

    def test_admin_cannot_assign_user_to_an_already_assigned_site(self):
        admin = User.objects.create_superuser(username="admin", password="strong-admin-password")
        other = User.objects.create_user(username="other", password="secure-test-password")
        UserSite.objects.create(user=other, site=Site.objects.create(name="West Solar"))
        self.client.force_login(admin)
        response = self.client.post(f"/manage/users/{self.user.pk}/edit/", {
            "first_name": "", "last_name": "", "email": "", "is_active": "on",
            "site": str(other.site_assignment.site_id),
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.user.site_assignment.site, self.site)

    def test_admin_can_edit_site_and_add_remove_equipment(self):
        admin = User.objects.create_superuser(username="admin", password="strong-admin-password")
        self.client.force_login(admin)
        response = self.client.post(f"/manage/sites/{self.site.pk}/edit/", {"name": "North Solar", "company": "Sun Co", "location": "Rajasthan", "active": "on"})
        self.assertRedirects(response, f"/manage/sites/{self.site.pk}/edit/")
        add_response = self.client.post(f"/manage/sites/{self.site.pk}/equipment/add/", {"name": "Inverter 1"})
        self.assertRedirects(add_response, f"/manage/sites/{self.site.pk}/edit/")
        equipment = SiteEquipment.objects.get(site=self.site, name="Inverter 1")
        remove_response = self.client.post(f"/manage/sites/{self.site.pk}/equipment/{equipment.pk}/remove/")
        self.assertRedirects(remove_response, f"/manage/sites/{self.site.pk}/edit/")
        self.assertFalse(SiteEquipment.objects.filter(pk=equipment.pk).exists())
        self.site.refresh_from_db()
        self.assertEqual(self.site.company, "Sun Co")

    def test_non_admin_cannot_edit_sites(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(f"/manage/sites/{self.site.pk}/edit/").status_code, 302)

    def test_duplicate_site_day_submission_is_rejected_by_database(self):
        admin = User.objects.create_superuser(username="admin", password="strong-admin-password")
        Submission.objects.create(site=self.site, template=self.template, submitted_by=admin, checklist_date=date(2026, 11, 20))
        with self.assertRaises(Exception):
            Submission.objects.create(site=self.site, template=self.template, submitted_by=admin, checklist_date=date(2026, 11, 20))

    def test_multiple_checklists_sequential_flow_for_operator(self):
        # Create a second template and assign both to self.site
        second_template = ChecklistTemplate.objects.create(name="Inverter Checks", version=1)
        item2 = ChecklistItem.objects.create(template=second_template, checkpoint_no=1, description="Grid Voltage", answer_type="number", position=1)
        SiteChecklist.objects.create(site=self.site, template=self.template, position=1)
        SiteChecklist.objects.create(site=self.site, template=second_template, position=2)

        self.client.force_login(self.user)
        # Step 1: submit the first template
        self.post_preview()
        finalize_resp = self.client.post("/checklist/finalize/", {"confirm_lockin": "yes"})
        # Should redirect to checklist-form to fill the second template
        self.assertRedirects(finalize_resp, "/checklist/")
        self.assertTrue(Submission.objects.filter(site=self.site, template=self.template).exists())
        self.assertFalse(Submission.objects.filter(site=self.site, template=second_template).exists())

        # Step 2: fill second template
        resp2 = self.client.get("/checklist/")
        self.assertEqual(resp2.status_code, 200)
        self.assertContains(resp2, "Inverter Checks")
        self.assertContains(resp2, "Grid Voltage")

        # Submit preview for second template
        post_resp = self.client.post("/checklist/", {f"item_{item2.id}": "415", "remarks": "Inverter ok"})
        self.assertEqual(post_resp.status_code, 200)
        # Lock in second template
        finalize2 = self.client.post("/checklist/finalize/", {"confirm_lockin": "yes"})
        sub2 = Submission.objects.get(site=self.site, template=second_template)
        # Should redirect to review page since all are complete
        self.assertRedirects(finalize2, f"/submissions/{sub2.pk}/review/")

    def test_zero_sequence_checklists_can_be_filled_in_any_order(self):
        second_template = ChecklistTemplate.objects.create(name="Second checklist", version=1)
        second_item = ChecklistItem.objects.create(
            template=second_template, checkpoint_no=1, description="Second check", answer_type="text", position=1
        )
        SiteChecklist.objects.create(site=self.site, template=self.template, position=0)
        SiteChecklist.objects.create(site=self.site, template=second_template, position=0)
        self.client.force_login(self.user)

        dashboard = self.client.get("/")
        self.assertEqual(dashboard.status_code, 200)
        self.assertEqual(sum(item["available"] for item in dashboard.context["checklist_status_list"]), 2)
        self.assertContains(dashboard, "Any order")
        self.assertEqual(dashboard.content.decode().count("Fill now →"), 2)

        # Select and preview the second checklist first, despite its name/order.
        entry = self.client.get(f"/checklist/?template_id={second_template.pk}")
        self.assertEqual(entry.status_code, 200)
        self.assertContains(entry, "Second check")
        preview = self.client.post("/checklist/", {"template_id": second_template.pk, f"item_{second_item.pk}": "ok"})
        self.assertEqual(preview.status_code, 200)
        lockin = self.client.get(f"/checklist/finalize/?template_id={second_template.pk}")
        self.assertEqual(lockin.status_code, 200)
        finalized = self.client.post("/checklist/finalize/", {"template_id": second_template.pk, "confirm_lockin": "yes"})
        self.assertTrue(Submission.objects.filter(site=self.site, template=second_template).exists())
        self.assertFalse(Submission.objects.filter(site=self.site, template=self.template).exists())
        self.assertRedirects(finalized, "/checklist/")

    def test_only_next_positive_sequence_is_available_and_cannot_be_skipped(self):
        second_template = ChecklistTemplate.objects.create(name="Second sequence", version=1)
        SiteChecklist.objects.create(site=self.site, template=self.template, position=1)
        SiteChecklist.objects.create(site=self.site, template=second_template, position=2)
        self.client.force_login(self.user)

        dashboard = self.client.get("/")
        statuses = {item["template"].pk: item for item in dashboard.context["checklist_status_list"]}
        self.assertTrue(statuses[self.template.pk]["available"])
        self.assertFalse(statuses[second_template.pk]["available"])
        self.assertContains(dashboard, "Fill now →")
        self.assertContains(dashboard, "Upcoming")

        blocked = self.client.get(f"/checklist/?template_id={second_template.pk}")
        self.assertRedirects(blocked, "/")
        self.assertFalse(Submission.objects.filter(site=self.site, template=second_template).exists())

    def test_unsequenced_checklists_are_available_alongside_sequence_lane(self):
        optional_template = ChecklistTemplate.objects.create(name="Any-order checklist", version=1)
        sequenced_template = ChecklistTemplate.objects.create(name="Sequenced checklist", version=1)
        later_template = ChecklistTemplate.objects.create(name="Later checklist", version=1)
        SiteChecklist.objects.create(site=self.site, template=optional_template, position=0)
        SiteChecklist.objects.create(site=self.site, template=sequenced_template, position=1)
        SiteChecklist.objects.create(site=self.site, template=later_template, position=2)
        self.client.force_login(self.user)

        dashboard = self.client.get("/")
        statuses = {item["template"].pk: item for item in dashboard.context["checklist_status_list"]}
        self.assertTrue(statuses[optional_template.pk]["available"])
        self.assertTrue(statuses[sequenced_template.pk]["available"])
        self.assertFalse(statuses[later_template.pk]["available"])
        self.assertEqual(dashboard.content.decode().count("Fill now →"), 2)

    def test_previous_ist_day_submissions_do_not_block_new_day(self):
        from unittest.mock import patch

        first_template = ChecklistTemplate.objects.create(name="Daily first", version=1)
        second_template = ChecklistTemplate.objects.create(name="Daily second", version=1)
        SiteChecklist.objects.create(site=self.site, template=first_template, position=0)
        SiteChecklist.objects.create(site=self.site, template=second_template, position=0)
        previous_day = date(2026, 11, 20)
        today = date(2026, 11, 21)
        Submission.objects.create(
            site=self.site, template=first_template, submitted_by=self.user, checklist_date=previous_day
        )
        Submission.objects.create(
            site=self.site, template=second_template, submitted_by=self.user, checklist_date=previous_day
        )
        self.client.force_login(self.user)

        # At the next IST local date, prior-day submissions no longer mark either checklist complete.
        with patch("checklist.views.timezone.localdate", return_value=today), patch(
            "checklist.views.GlobalSettings.is_open", return_value=True
        ):
            dashboard = self.client.get("/")
            self.assertEqual(dashboard.status_code, 200)
            statuses = {item["template"].pk: item for item in dashboard.context["checklist_status_list"]}
            self.assertTrue(statuses[first_template.pk]["available"])
            self.assertTrue(statuses[second_template.pk]["available"])
            self.assertIsNone(statuses[first_template.pk]["submission"])
            self.assertIsNone(statuses[second_template.pk]["submission"])

            entry = self.client.get(f"/checklist/?template_id={second_template.pk}")
            self.assertEqual(entry.status_code, 200)
            self.assertContains(entry, second_template.name)

            # The database permits a new submission for the same checklist on the new date.
            new_day_submission = Submission.objects.create(
                site=self.site, template=second_template, submitted_by=self.user, checklist_date=today
            )
            self.assertNotEqual(new_day_submission.checklist_date, previous_day)


    def test_admin_upload_excel_checklist_template(self):
        admin = User.objects.create_superuser(username="admin", password="strong-admin-password")
        self.client.force_login(admin)

        wb = Workbook()
        ws = wb.active
        ws.title = "Checks"
        ws.append(["Checkpoint", "Description", "Standard", "Method", "Frequency"])
        ws.append([1, "HT Breaker Trip Test", "No trip failure", "Visual", "Daily"])
        ws.append([2, "HT Busbar Temperature", "Below 55 C", "IR Gun", "Daily"])
        buf = BytesIO()
        wb.save(buf)
        buf.seek(0)
        upload_file = SimpleUploadedFile("ht_panel.xlsx", buf.read(), content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

        response = self.client.post("/manage/checklists/", {
            "template_name": "HT Panel Daily Inspection",
            "file": upload_file,
            "assign_to_sites": [self.site.pk],
        })
        new_template = ChecklistTemplate.objects.get(name="HT Panel Daily Inspection")
        self.assertRedirects(response, f"/manage/checklists/{new_template.pk}/preview/")
        self.assertEqual(new_template.items.count(), 2)
        item = new_template.items.get(checkpoint_no=2)
        self.assertEqual(item.answer_type, "number")
        self.assertEqual(item.unit, "°C")
        self.assertTrue(SiteChecklist.objects.filter(site=self.site, template=new_template).exists())

    def test_admin_preview_checklist_template(self):
        admin = User.objects.create_superuser(username="admin", password="strong-admin-password")
        self.client.force_login(admin)

        # Admin can view preview
        resp = self.client.get(f"/manage/checklists/{self.template.pk}/preview/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, self.template.name)
        self.assertContains(resp, "Winding temperature")
        self.assertContains(resp, "Yes / No")
        self.assertContains(resp, "Number")
        self.assertContains(resp, "TOTAL CHECKPOINTS")

        # Operator (non-staff) cannot view preview
        self.client.force_login(self.user)
        op_resp = self.client.get(f"/manage/checklists/{self.template.pk}/preview/")
        self.assertNotEqual(op_resp.status_code, 200)

    def test_import_uploaded_excel_multiline_headers_and_sections(self):
        wb = Workbook()
        ws = wb.active
        ws.title = "SolarInverter"
        ws.append(["", "", "", "", "", ""])
        ws.append(["", "Section", "Check\nPoint No.", "Job Description", "Standard", "Method/\nTool", "Frequency"])
        ws.append(["", "AC Cabinet", 1, "AC Breaker Status", "Closed", "Visual", "Daily"])
        ws.append(["", "", 2, "Inverter Temperature", "Below 70 C", "Digital Display", "Daily"])
        ws.append(["", "DC Combiner", 3, "DC String Fuse Check", "Intact", "Multimeter", "Daily"])
        buf = BytesIO()
        wb.save(buf)
        buf.seek(0)

        from checklist.services.workbook_import import import_uploaded_excel
        template, count = import_uploaded_excel(buf, "Solar Inverter Station")
        self.assertEqual(count, 3)
        self.assertEqual(template.items.count(), 3)
        item1 = template.items.get(checkpoint_no=1)
        self.assertEqual(item1.section, "AC Cabinet")
        self.assertEqual(item1.description, "AC Breaker Status")
        item2 = template.items.get(checkpoint_no=2)
        self.assertEqual(item2.section, "AC Cabinet")  # inherited section
        self.assertEqual(item2.answer_type, "number")
        item3 = template.items.get(checkpoint_no=3)
        self.assertEqual(item3.section, "DC Combiner")

    def test_admin_assign_and_remove_site_checklist(self):
        admin = User.objects.create_superuser(username="admin", password="strong-admin-password")
        self.client.force_login(admin)
        new_template = ChecklistTemplate.objects.create(name="Battery Bank Check", version=1)

        # Assign checklist
        assign_resp = self.client.post(f"/manage/sites/{self.site.pk}/checklists/assign/", {
            "template": str(new_template.pk),
            "position": "3",
            "active": "on",
        })
        self.assertRedirects(assign_resp, f"/manage/sites/{self.site.pk}/edit/")
        sc = SiteChecklist.objects.get(site=self.site, template=new_template)
        self.assertEqual(sc.position, 3)

        # Remove checklist
        remove_resp = self.client.post(f"/manage/sites/{self.site.pk}/checklists/{sc.pk}/remove/")
        self.assertRedirects(remove_resp, f"/manage/sites/{self.site.pk}/edit/")
        self.assertFalse(SiteChecklist.objects.filter(pk=sc.pk).exists())

    def test_admin_site_status_inline_review_tab(self):
        admin = User.objects.create_superuser(username="admin", password="strong-admin-password")
        sub = Submission.objects.create(site=self.site, template=self.template, submitted_by=self.user, checklist_date=date(2026, 11, 20), remarks="Routine checks fine")
        Answer.objects.create(submission=sub, item=self.number_item, value="70.5", comment="Stable")
        self.client.force_login(admin)

        # Access inline review tab for same day or date range
        response = self.client.get(f"/?tab=review&site={self.site.pk}&start_date=2026-11-20&end_date=2026-11-20")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "North Solar")
        self.assertContains(response, "Test Trafo")
        self.assertContains(response, "70.5")
        self.assertContains(response, "Routine checks fine")
        self.assertContains(response, "Stable")

    def test_admin_credential_change_with_valid_current_password(self):
        admin = User.objects.create_superuser(username="admin", password="strong-admin-password")
        self.client.force_login(admin)

        response = self.client.post("/admin-settings/", {
            "change_credentials": "1",
            "new_username": "site_admin",
            "new_password": "new-strong-password",
            "confirm_password": "new-strong-password",
            "verification_passcode": "strong-admin-password",
        })
        self.assertRedirects(response, "/admin-settings/")
        admin.refresh_from_db()
        self.assertEqual(admin.username, "site_admin")
        self.assertTrue(admin.check_password("new-strong-password"))

    def test_admin_credential_change_fails_with_invalid_current_password(self):
        admin = User.objects.create_superuser(username="admin", password="strong-admin-password")
        self.client.force_login(admin)

        response = self.client.post("/admin-settings/", {
            "change_credentials": "1",
            "new_username": "hacked_admin",
            "new_password": "hacked-password",
            "confirm_password": "hacked-password",
            "verification_passcode": "wrong-password",
        })
        self.assertEqual(response.status_code, 200)
        admin.refresh_from_db()
        self.assertEqual(admin.username, "admin")
        self.assertFalse(admin.check_password("hacked-password"))

    def test_admin_can_update_username_only_with_current_password(self):
        admin = User.objects.create_superuser(username="admin", password="strong-admin-password")
        self.client.force_login(admin)

        response = self.client.post("/admin-settings/", {
            "change_credentials": "1",
            "new_username": "new_admin_user",
            "new_password": "",
            "confirm_password": "",
            "verification_passcode": "strong-admin-password",
        })
        self.assertRedirects(response, "/admin-settings/")
        admin.refresh_from_db()
        self.assertEqual(admin.username, "new_admin_user")
        self.assertTrue(admin.check_password("strong-admin-password"))


class ElevenKVAndMonthlyExportTests(TestCase):
    SAMPLE_11KV_CSV = """\
,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
,,Document No. TEIPL/11KVEQUIPMENT,,,,,"Talf Energy India Pvt Ltd, Jhatikara DL9",,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
,,,,,,,Equipment Name : 11 KV Equipment Control Panel & LT Panel,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
Section,,"Check 
point no.",Job Description,Standard,"Method/
Tool",Frequency,Month-,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
,,,,,,,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21,22,23,24,25,26,27,28,29,31,31
Control room,HT panel(11Kv),1,Check current in all phases on 11kv HT panel,It should be balanced in all the phases,,D,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
,,2,Check voltage between all phases on 11kv HT Panel( RY/YB/BR),It should be balanced in all phases ( value notedown ),,D,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
,,3, Check annunciation on 11kv HT panel,Must be healthy,,D,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
,,4,Breaker healthy indication on 11kv HT panel,Must be healthy,,D,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
,,5, Check DC/AC supply status on 11kv HT panel,Must be healthy,,D,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
,,6,Check VCB spring charge indication on 11kv HT panel,Must be healthy,,D,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
,,7,Check MFM reading on 11kv HT panel,Reading must be visual/ appropriate,,D,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
,LT panel(800 Vac),8,Check AC breaker (MCCB) status,Must be healthy,,D,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
,,9,Check AC supply indication lamp,Must be glowing,,D,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
,,10,Check AC SPD status,Must be healthy,,D,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
,,11,Check panel physical healthness condition,Door handle/door look must be in working condition and rustfree.,,D,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
,,12,Check panel earthing connection,Confirm with match marking,,D,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
,,13,Panel surrounding area,Should be clean,,D,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
Legends,,,,Signature,Checked & done by,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
 IF OK :                   ,,,,,Verify by,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
 IF NOT OK : ,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
 D - Daily,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
 W - Weekly,,,,Note : If Found abnormal inform Maintenance Department.,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
"""

    def setUp(self):
        self.site = Site.objects.create(name="Jhatikara Site", company="Talf Energy India Pvt Ltd, Jhatikara DL9")
        self.admin = User.objects.create_superuser(username="admin", password="strong-admin-password")
        self.operator = User.objects.create_user(username="op1", password="secure-test-password")
        UserSite.objects.create(user=self.operator, site=self.site)

    def test_upload_11kv_csv_parses_metadata_subsections_and_answer_types(self):
        self.client.force_login(self.admin)
        upload = SimpleUploadedFile("11kv_equipment.csv", self.SAMPLE_11KV_CSV.encode("utf-8"), content_type="text/csv")
        response = self.client.post("/manage/checklists/", {
            "template_name": "11 KV Equipment Control Panel",
            "file": upload,
            "assign_to_sites": [self.site.pk],
        })
        template = ChecklistTemplate.objects.get(name="11 KV Equipment Control Panel")
        self.assertRedirects(response, f"/manage/checklists/{template.pk}/preview/")
        self.assertEqual(template.document_number, "TEIPL/11KVEQUIPMENT")
        self.assertEqual(template.company, "Talf Energy India Pvt Ltd, Jhatikara DL9")
        self.assertEqual(template.equipment_name, "11 KV Equipment Control Panel & LT Panel")
        self.assertEqual(template.items.count(), 13)

        cp1 = template.items.get(checkpoint_no=1)
        cp2 = template.items.get(checkpoint_no=2)
        cp8 = template.items.get(checkpoint_no=8)
        cp13 = template.items.get(checkpoint_no=13)
        self.assertEqual(cp1.section, "Control room — HT panel(11Kv)")
        self.assertEqual(cp1.answer_type, ChecklistItem.AnswerType.BOOLEAN)
        self.assertEqual(cp1.frequency, "Daily")
        self.assertEqual(cp2.section, "Control room — HT panel(11Kv)")
        self.assertEqual(cp2.answer_type, ChecklistItem.AnswerType.TEXT)
        self.assertEqual(cp8.section, "Control room — LT panel(800 Vac)")
        self.assertEqual(cp8.answer_type, ChecklistItem.AnswerType.BOOLEAN)
        self.assertEqual(cp13.answer_type, ChecklistItem.AnswerType.BOOLEAN)

    def test_monthly_excel_and_pdf_export_combines_all_days_in_month_matrix(self):
        from checklist.services.workbook_import import import_uploaded_csv

        template, count = import_uploaded_csv(
            SimpleUploadedFile("11kv.csv", self.SAMPLE_11KV_CSV.encode("utf-8")),
            "11 KV Equipment",
        )
        self.assertEqual(count, 13)
        SiteChecklist.objects.create(site=self.site, template=template, position=1)

        items = list(template.items.order_by("checkpoint_no"))
        for day_num, voltage_val, status_val in [(1, "11.1/11.0/11.1", "YES"), (15, "11.0/11.0/11.0", "YES"), (30, "10.9/11.0/11.1", "NO")]:
            sub = Submission.objects.create(
                site=self.site,
                template=template,
                submitted_by=self.operator,
                checklist_date=date(2026, 11, day_num),
                remarks=f"Day {day_num} check",
                signer_name="Operator One",
            )
            for item in items:
                val = voltage_val if item.checkpoint_no == 2 else (status_val if item.checkpoint_no == 1 else "YES")
                comment = "Phase imbalance noticed" if (day_num == 30 and item.checkpoint_no == 1) else ""
                Answer.objects.create(submission=sub, item=item, value=val, comment=comment)

        self.client.force_login(self.admin)
        xlsx_resp = self.client.get(f"/admin/export/monthly/xlsx/?site={self.site.pk}&month=2026-11")
        self.assertEqual(xlsx_resp.status_code, 200)
        self.assertEqual(xlsx_resp["Content-Type"], "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        wb = load_workbook(BytesIO(xlsx_resp.content), data_only=True)
        self.assertIn("11 KV Equipment", wb.sheetnames)
        self.assertIn("Comments & Remarks", wb.sheetnames)

        ws = wb["11 KV Equipment"]
        # Row 5 has day numbers starting at col 8 (H) because 7 metadata cols exist (Section + Sub-section + 5)
        self.assertEqual(ws.cell(5, 8).value, "Nov-1")
        self.assertEqual(ws.cell(5, 22).value, "Nov-15")
        self.assertEqual(ws.cell(5, 37).value, "Nov-30")
        # Row 6 = CP 1, Row 7 = CP 2
        self.assertEqual(ws.cell(6, 8).value, "YES")
        self.assertEqual(ws.cell(6, 37).value, "NO")
        self.assertEqual(ws.cell(7, 8).value, "11.1/11.0/11.1")
        self.assertEqual(ws.cell(7, 22).value, "11.0/11.0/11.0")
        self.assertEqual(ws.cell(7, 37).value, "10.9/11.0/11.1")

        pdf_resp = self.client.get(f"/admin/export/monthly/pdf/?site={self.site.pk}&month=2026-11")
        self.assertEqual(pdf_resp.status_code, 200)
        self.assertEqual(pdf_resp["Content-Type"], "application/pdf")
        self.assertTrue(pdf_resp.content.startswith(b"%PDF"))


    def test_operator_can_export_own_site_monthly_but_not_other_site(self):
        other_site = Site.objects.create(name="Other Site")
        template = ChecklistTemplate.objects.create(name="11 KV Test", version=1)
        item = ChecklistItem.objects.create(template=template, checkpoint_no=1, description="Status", answer_type="boolean", position=1)
        sub = Submission.objects.create(site=self.site, template=template, submitted_by=self.operator, checklist_date=date(2026, 11, 5))
        Answer.objects.create(submission=sub, item=item, value="YES")

        self.client.force_login(self.operator)
        ok_xlsx = self.client.get("/history/export/monthly/xlsx/?month=2026-11")
        self.assertEqual(ok_xlsx.status_code, 200)
        ok_pdf = self.client.get("/history/export/monthly/pdf/?month=2026-11")
        self.assertEqual(ok_pdf.status_code, 200)
        forbidden = self.client.get(f"/history/export/monthly/xlsx/?site={other_site.pk}&month=2026-11")
        self.assertEqual(forbidden.status_code, 403)
        admin_only = self.client.get(f"/admin/export/monthly/xlsx/?site={self.site.pk}&month=2026-11")
        self.assertEqual(admin_only.status_code, 302)

    def test_empty_monthly_export_redirects_with_warning(self):
        self.client.force_login(self.admin)
        resp = self.client.get(f"/admin/export/monthly/xlsx/?site={self.site.pk}&month=2026-01")
        self.assertEqual(resp.status_code, 302)


class WmsChecklistDynamicDropdownTests(TestCase):
    SAMPLE_WMS_CSV = """\
,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
,Document No. WMS/CHECKLIST,,"Talf Energy India Pvt Ltd, Jhatikara DL9",,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
,,,,,"Equipment Name:  WMS, SCADA & CCTV ",,,,,,,,,,,,,,,,,,,,,,Approved By :  ,,,,,,,,
Section,"Check 
point no.",Job Description,Standard,"Method/
Tool",Month-,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
,,,,,1.0,2.0,3.0,4.0,5.0,6.0,7.0,8.0,9.0,10.0,11.0,12.0,13.0,14.0,15.0,16.0,17.0,18.0,19.0,20.0,21.0,22.0,23.0,24.0,25.0,26.0,27.0,28.0,29.0,30.0,31.0
WMS,1.0,Cleaning of Pyranometer ,It should be clean,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
,2.0,"Visual inspection of Pyranometer,Temperature sensor,SCADA system",no damage and dirt found,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
Cleaning of  Module,3.0,Cleaning of Module,It should be clean ,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
,4.0, Module   cleaning cycle ,clean date (check ok only when cleaning done),,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
SCADA System,5.0,Inverter AC/DC KW Communication,Values must be visible on SCADA Portal,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
,6.0,WMS to SCADA portal data communication,No sign of communication Failure,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
,7.0,All Data Report Should be recorded properly,No sign of communication Failure/ Malfunctioning,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
,8.0,Alarm/Event/Trend data recording of inverter,No sign of communication Failure/ Malfunctioning,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
Battary Bank,9.0,Visual inspection of Battery ,"No any sign of any leakage, cracks, corrosion",,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
CCTV Camera,10.0,visual inspection of camera display screen,should be all CCTV camera funtional ok,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
,11.0,inspection of storage data of all CCTV cameras,Data must be store in DVR Storage drive,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
Auxiliary supply panel,12.0,Check auxiliary supply panel,should be in working condtion no any sign of failure,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
,13.0,Check supply to PV Area lighting pole,should be all light of PV area in working condition,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
,14.0,check indication lamp ,should be Glowing ,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
Remarks:,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
Legends:,,,Signature,check & done by,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
 IF OK :                   ,,,,verify by,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
 IF NOT OK : ,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
 D - Daily,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
 W - Weekly,,,Note : If Found abnormal inform Maintenance Department.,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,,
"""

    def setUp(self):
        self.site = Site.objects.create(name="Jhatikara Site", company="Talf Energy India Pvt Ltd, Jhatikara DL9")
        self.admin = User.objects.create_superuser(username="admin", password="strong-admin-password")
        self.operator = User.objects.create_user(username="op_wms", password="secure-test-password")
        UserSite.objects.create(user=self.operator, site=self.site)
        settings = GlobalSettings.get_solo()
        settings.deadline = time(23, 59)
        settings.save()

    def _build_wms_workbook_bytes(self):
        import csv
        import io
        from openpyxl.worksheet.datavalidation import DataValidation

        wb = Workbook()
        ws = wb.active
        ws.title = "WMS"
        for row in csv.reader(io.StringIO(self.SAMPLE_WMS_CSV)):
            ws.append(row)

        lists_ws = wb.create_sheet("Lists")
        lists_ws["A1"] = "Operational"
        lists_ws["A2"] = "Non Operational"
        lists_ws["A3"] = "Spare"

        # Default dropdown on all day cells F7:AJ20
        dv_default = DataValidation(type="list", formula1='"OK,Not OK"', allow_blank=True)
        dv_default.sqref = "F7:AJ20"
        ws.add_data_validation(dv_default)

        # Row-specific override on CP 4 (row 10): cleaning cycle dropdown
        dv_cycle = DataValidation(type="list", formula1='"Done,Pending,N/A"', allow_blank=True)
        dv_cycle.sqref = "F10:AJ10"
        ws.add_data_validation(dv_cycle)

        # Cross-sheet range reference on CP 9 (row 15): Battery bank status
        dv_battery = DataValidation(type="list", formula1="=Lists!$A$1:$A$3", allow_blank=True)
        dv_battery.sqref = "F15:AJ15"
        ws.add_data_validation(dv_battery)

        buf = BytesIO()
        wb.save(buf)
        return buf.getvalue()

    def test_wms_csv_import_handles_temperature_sensor_and_all_14_items(self):
        self.client.force_login(self.admin)
        upload = SimpleUploadedFile("wms.csv", self.SAMPLE_WMS_CSV.encode("utf-8"), content_type="text/csv")
        resp = self.client.post("/manage/checklists/", {
            "template_name": "WMS Checklist",
            "file": upload,
            "assign_to_sites": [self.site.pk],
        })
        tmpl = ChecklistTemplate.objects.get(name="WMS Checklist")
        self.assertRedirects(resp, f"/manage/checklists/{tmpl.pk}/preview/")
        self.assertEqual(tmpl.document_number, "WMS/CHECKLIST")
        self.assertEqual(tmpl.equipment_name, "WMS, SCADA & CCTV")
        self.assertEqual(tmpl.items.count(), 14)

        cp2 = tmpl.items.get(checkpoint_no=2)
        self.assertEqual(cp2.answer_type, ChecklistItem.AnswerType.BOOLEAN)
        self.assertEqual(cp2.unit, "")
        cp4 = tmpl.items.get(checkpoint_no=4)
        self.assertEqual(cp4.answer_type, ChecklistItem.AnswerType.BOOLEAN)

    def test_wms_excel_detects_cell_and_cross_sheet_dropdowns_and_exports_daily_and_monthly(self):
        self.client.force_login(self.admin)
        xlsx_bytes = self._build_wms_workbook_bytes()
        upload = SimpleUploadedFile(
            "wms.xlsx",
            xlsx_bytes,
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        self.client.post("/manage/checklists/", {
            "template_name": "WMS Checklist Excel",
            "file": upload,
            "assign_to_sites": [self.site.pk],
        })
        tmpl = ChecklistTemplate.objects.get(name="WMS Checklist Excel")
        self.assertEqual(tmpl.items.count(), 14)

        cp1 = tmpl.items.get(checkpoint_no=1)
        cp2 = tmpl.items.get(checkpoint_no=2)
        cp4 = tmpl.items.get(checkpoint_no=4)
        cp9 = tmpl.items.get(checkpoint_no=9)
        self.assertEqual(cp1.answer_type, ChecklistItem.AnswerType.CHOICES)
        self.assertEqual(cp1.get_choices_list(), ["OK", "Not OK"])
        self.assertEqual(cp2.answer_type, ChecklistItem.AnswerType.CHOICES)
        self.assertEqual(cp4.get_choices_list(), ["Done", "Pending", "N/A"])
        self.assertEqual(cp9.get_choices_list(), ["Operational", "Non Operational", "Spare"])

        # Operator sees dynamic dropdown options and submits daily checklist
        self.client.force_login(self.operator)
        form_resp = self.client.get(f"/checklist/?template_id={tmpl.pk}")
        self.assertEqual(form_resp.status_code, 200)
        self.assertContains(form_resp, '<option value="Done"')
        self.assertContains(form_resp, '<option value="Operational"')
        self.assertContains(form_resp, "WMS/CHECKLIST")

        post_data = {"template_id": tmpl.pk, "remarks": "All WMS systems checked"}
        for it in tmpl.items.all():
            if it.checkpoint_no == 4:
                post_data[f"item_{it.id}"] = "Done"
            elif it.checkpoint_no == 9:
                post_data[f"item_{it.id}"] = "Operational"
            else:
                post_data[f"item_{it.id}"] = "OK"

        preview_resp = self.client.post("/checklist/", post_data)
        self.assertEqual(preview_resp.status_code, 200)
        lockin_resp = self.client.post("/checklist/finalize/", {"template_id": tmpl.pk, "confirm_lockin": "yes"})
        sub = Submission.objects.get(site=self.site, template=tmpl)
        self.assertRedirects(lockin_resp, f"/submissions/{sub.pk}/review/")

        # Operator & Admin UI must NOT display choice summary pill badges for WMS/SCADA checklists
        op_dash = self.client.get("/")
        self.assertEqual(op_dash.status_code, 200)
        self.assertNotContains(op_dash, "Done: 1")
        op_review = self.client.get(f"/submissions/{sub.pk}/review/")
        self.assertEqual(op_review.status_code, 200)
        self.assertNotContains(op_review, "Status Summary")
        op_hist = self.client.get("/history/")
        self.assertEqual(op_hist.status_code, 200)
        self.assertNotContains(op_hist, "Non-Op / 14")

        # Daily Excel + PDF exports
        self.client.force_login(self.admin)
        admin_review = self.client.get(f"/?tab=review&site={self.site.pk}&template={tmpl.pk}")
        self.assertEqual(admin_review.status_code, 200)
        self.assertNotContains(admin_review, "Inverter / String Status Summary")
        self.assertNotContains(admin_review, "Done: 1")
        daily_xlsx = self.client.get(f"/admin/submissions/{sub.pk}/xlsx/")
        self.assertEqual(daily_xlsx.status_code, 200)
        dwb = load_workbook(BytesIO(daily_xlsx.content), data_only=False)
        dws = dwb["WMS Checklist Excel"]
        self.assertGreaterEqual(len(dws.data_validations.dataValidation), 14)
        daily_text = " | ".join(str(v) for row in dws.iter_rows(values_only=True) for v in row if v is not None)
        self.assertNotIn("Status Summary:", daily_text)

        daily_pdf = self.client.get(f"/admin/submissions/{sub.pk}/pdf/")
        self.assertEqual(daily_pdf.status_code, 200)
        self.assertTrue(daily_pdf.content.startswith(b"%PDF"))

        # Monthly Excel + PDF exports (no "<Option> Count" rows appended for WMS & SCADA)
        month_str = sub.checklist_date.strftime("%Y-%m")
        monthly_xlsx = self.client.get(f"/admin/export/monthly/xlsx/?site={self.site.pk}&month={month_str}")
        self.assertEqual(monthly_xlsx.status_code, 200)
        mwb = load_workbook(BytesIO(monthly_xlsx.content), data_only=False)
        mws = mwb["WMS Checklist Excel"]
        day_col = 6 + sub.checklist_date.day  # 6 meta cols + day (1-indexed)
        self.assertEqual(mws.cell(6, day_col).value, "OK")
        self.assertEqual(mws.cell(9, day_col).value, "Done")
        self.assertEqual(mws.cell(14, day_col).value, "Operational")
        self.assertGreaterEqual(len(mws.data_validations.dataValidation), 14)
        wms_all_cells = [str(v) for row in mws.iter_rows(values_only=True) for v in row if v is not None]
        self.assertFalse(any(val.endswith(" Count") for val in wms_all_cells))

        monthly_pdf = self.client.get(f"/admin/export/monthly/pdf/?site={self.site.pk}&month={month_str}")
        self.assertEqual(monthly_pdf.status_code, 200)
        self.assertTrue(monthly_pdf.content.startswith(b"%PDF"))

    def test_upload_legacy_xls_and_misnamed_csv_do_not_raise_badzipfile(self):
        import shutil
        import subprocess
        import tempfile
        from pathlib import Path

        self.client.force_login(self.admin)

        # 1. CSV content uploaded with .xlsx extension (common cause of BadZipFile)
        misnamed = SimpleUploadedFile(
            "wms_misnamed.xlsx",
            self.SAMPLE_WMS_CSV.encode("utf-8"),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        resp_csv = self.client.post("/manage/checklists/", {
            "template_name": "WMS Misnamed CSV",
            "file": misnamed,
        })
        tmpl_csv = ChecklistTemplate.objects.get(name="WMS Misnamed CSV")
        self.assertRedirects(resp_csv, f"/manage/checklists/{tmpl_csv.pk}/preview/")
        self.assertEqual(tmpl_csv.items.count(), 14)

        # 2. Genuine legacy binary .xls file (OLE2) converted via LibreOffice with dropdowns intact
        xlsx_bytes = self._build_wms_workbook_bytes()
        if shutil.which("soffice"):
            with tempfile.TemporaryDirectory() as tmp:
                p = Path(tmp)
                src = p / "wms.xlsx"
                src.write_bytes(xlsx_bytes)
                lo_profile = p / "lo_profile"
                lo_profile.mkdir()
                subprocess.run(
                    [
                        "soffice",
                        f"-env:UserInstallation=file://{lo_profile}",
                        "--headless",
                        "--norestore",
                        "--convert-to",
                        "xls",
                        "--outdir",
                        str(p),
                        str(src),
                    ],
                    check=True,
                    capture_output=True,
                    timeout=30,
                )
                xls_bytes = (p / "wms.xls").read_bytes()

            xls_upload = SimpleUploadedFile("wms_legacy.xls", xls_bytes, content_type="application/vnd.ms-excel")
            resp_xls = self.client.post("/manage/checklists/", {
                "template_name": "WMS Legacy XLS",
                "file": xls_upload,
            })
            tmpl_xls = ChecklistTemplate.objects.get(name="WMS Legacy XLS")
            self.assertRedirects(resp_xls, f"/manage/checklists/{tmpl_xls.pk}/preview/")
            self.assertEqual(tmpl_xls.items.count(), 14)
            self.assertEqual(tmpl_xls.items.get(checkpoint_no=4).get_choices_list(), ["Done", "Pending", "N/A"])

            # 3. .xlx extension accepted (OLE2 contents)
            xlx_upload = SimpleUploadedFile("wms_report.xlx", xls_bytes, content_type="application/octet-stream")
            resp_xlx = self.client.post("/manage/checklists/", {
                "template_name": "WMS XLX",
                "file": xlx_upload,
            })
            tmpl_xlx = ChecklistTemplate.objects.get(name="WMS XLX")
            self.assertRedirects(resp_xlx, f"/manage/checklists/{tmpl_xlx.pk}/preview/")
            self.assertEqual(tmpl_xlx.items.count(), 14)

        xlsm_upload = SimpleUploadedFile("wms_report.xlsm", xlsx_bytes, content_type="application/vnd.ms-excel.sheet.macroEnabled.12")
        resp_xlsm = self.client.post("/manage/checklists/", {
            "template_name": "WMS XLSM",
            "file": xlsm_upload,
        })
        tmpl_xlsm = ChecklistTemplate.objects.get(name="WMS XLSM")
        self.assertRedirects(resp_xlsm, f"/manage/checklists/{tmpl_xlsm.pk}/preview/")
        self.assertEqual(tmpl_xlsm.items.count(), 14)

    def test_upload_semicolon_csv_pdf_table_xml_html_and_xls_fallback_without_libreoffice(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import letter
        from reportlab.platypus import SimpleDocTemplate, Table, TableStyle
        import xlrd

        self.client.force_login(self.admin)

        # 1. Semicolon-separated CSV
        semi_csv = (
            "Document No.;WMS/SEMI\n"
            "Section;Check point no.;Job Description;Standard;Method/Tool\n"
            "WMS;1;Cleaning of Pyranometer;It should be clean;Visual\n"
            "Cleaning of Module;2;Module cleaning cycle;clean date (check ok only when cleaning done);Visual\n"
        )
        resp_semi = self.client.post("/manage/checklists/", {
            "template_name": "WMS Semicolon CSV",
            "file": SimpleUploadedFile("wms_semi.csv", semi_csv.encode("utf-8"), content_type="text/csv"),
        })
        tmpl_semi = ChecklistTemplate.objects.get(name="WMS Semicolon CSV")
        self.assertRedirects(resp_semi, f"/manage/checklists/{tmpl_semi.pk}/preview/")
        self.assertEqual(tmpl_semi.items.count(), 2)
        self.assertEqual(tmpl_semi.items.get(checkpoint_no=2).answer_type, ChecklistItem.AnswerType.BOOLEAN)

        # 2. PDF with structured table extracted via pdfplumber
        pdf_buf = BytesIO()
        doc = SimpleDocTemplate(pdf_buf, pagesize=letter)
        tbl = Table([
            ["Section", "Check point no.", "Job Description", "Standard", "Method/Tool"],
            ["WMS", "1", "Cleaning of Pyranometer", "It should be clean", "Visual"],
            ["SCADA", "2", "Inverter AC/DC KW Communication", "Values must be visible", "SCADA"],
        ])
        tbl.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.5, colors.black)]))
        doc.build([tbl])
        resp_pdf = self.client.post("/manage/checklists/", {
            "template_name": "WMS PDF Table",
            "file": SimpleUploadedFile("wms_table.pdf", pdf_buf.getvalue(), content_type="application/pdf"),
        })
        tmpl_pdf = ChecklistTemplate.objects.get(name="WMS PDF Table")
        self.assertRedirects(resp_pdf, f"/manage/checklists/{tmpl_pdf.pk}/preview/")
        self.assertEqual(tmpl_pdf.items.count(), 2)
        self.assertEqual(tmpl_pdf.items.get(checkpoint_no=1).description, "Cleaning of Pyranometer")

        # 3. HTML table saved with .xls extension when LibreOffice is absent
        html_xls = (
            "<html><body><table>"
            "<tr><td>Document No. WMS/HTML</td></tr>"
            "<tr><th>Section</th><th>Check point no.</th><th>Job Description</th><th>Standard</th></tr>"
            "<tr><td>WMS</td><td>1</td><td>Cleaning of Pyranometer</td><td>It should be clean</td></tr>"
            "</table></body></html>"
        ).encode("utf-8")
        with patch("checklist.services.workbook_import._convert_via_libreoffice", return_value=None):
            resp_html = self.client.post("/manage/checklists/", {
                "template_name": "WMS HTML XLS",
                "file": SimpleUploadedFile("wms_html.xls", html_xls, content_type="application/vnd.ms-excel"),
            })
            tmpl_html = ChecklistTemplate.objects.get(name="WMS HTML XLS")
            self.assertRedirects(resp_html, f"/manage/checklists/{tmpl_html.pk}/preview/")
            self.assertEqual(tmpl_html.items.count(), 1)

            # 4. Native binary OLE2 .xls parsed via xlrd fallback when LibreOffice is absent
            fake_rows = [
                ["Section", "Check point no.", "Job Description", "Standard"],
                ["WMS", 1.0, "Cleaning of Pyranometer", "It should be clean"],
            ]

            class _FakeSheet:
                name = "WMS"
                nrows = len(fake_rows)
                ncols = 4

                def cell(self, r, c):
                    val = fake_rows[r][c]
                    ctype = xlrd.XL_CELL_NUMBER if isinstance(val, float) else xlrd.XL_CELL_TEXT
                    return SimpleNamespace(ctype=ctype, value=val)

            fake_book = SimpleNamespace(nsheets=1, datemode=0, sheet_by_index=lambda idx: _FakeSheet())
            ole2_bytes = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64
            with patch("xlrd.open_workbook", return_value=fake_book):
                resp_xlrd = self.client.post("/manage/checklists/", {
                    "template_name": "WMS XLRD XLS",
                    "file": SimpleUploadedFile("wms_binary.xlx", ole2_bytes, content_type="application/octet-stream"),
                })
            tmpl_xlrd = ChecklistTemplate.objects.get(name="WMS XLRD XLS")
            self.assertRedirects(resp_xlrd, f"/manage/checklists/{tmpl_xlrd.pk}/preview/")
            self.assertEqual(tmpl_xlrd.items.count(), 1)
            self.assertEqual(tmpl_xlrd.items.get(checkpoint_no=1).description, "Cleaning of Pyranometer")

            # 5. XLSX read_only=True fallback when standard load_workbook fails
            real_xlsx = self._build_wms_workbook_bytes()
            from openpyxl import load_workbook as _real_load_wb

            def _load_side_effect(*args, **kwargs):
                if not kwargs.get("read_only"):
                    raise ValueError("Simulated XML style error")
                return _real_load_wb(*args, **kwargs)

            with patch("checklist.services.workbook_import.load_workbook", side_effect=_load_side_effect):
                resp_ro = self.client.post("/manage/checklists/", {
                    "template_name": "WMS ReadOnly XLSX",
                    "file": SimpleUploadedFile("wms_ro.xlsx", real_xlsx, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
                })
            tmpl_ro = ChecklistTemplate.objects.get(name="WMS ReadOnly XLSX")
            self.assertRedirects(resp_ro, f"/manage/checklists/{tmpl_ro.pk}/preview/")
            self.assertEqual(tmpl_ro.items.count(), 14)


class InverterStringSummaryTests(TestCase):
    def setUp(self):
        self.site = Site.objects.create(name="dhansa")
        self.admin = User.objects.create_superuser(username="admin", password="strong-admin-password")
        self.operator = User.objects.create_user(username="op_dhansa", password="secure-test-password")
        UserSite.objects.create(user=self.operator, site=self.site)
        self.inv3 = ChecklistTemplate.objects.create(name="inv3", version=1)
        self.items = [
            ChecklistItem.objects.create(
                template=self.inv3,
                section="Inverter 1",
                checkpoint_no=i,
                description=f"PV{i} - Status Check",
                answer_type=ChecklistItem.AnswerType.CHOICES,
                choices="Operational, Non-Operational, Spare",
                position=i,
            )
            for i in range(1, 7)
        ]

    def test_non_operational_string_count_for_day_inverter_and_site(self):
        target_day = date(2026, 11, 25)
        sub = Submission.objects.create(
            site=self.site,
            template=self.inv3,
            submitted_by=self.operator,
            checklist_date=target_day,
        )
        # PV1, PV4 -> Operational (2); PV3, PV6 -> Non-Operational (2); PV2, PV5 -> Spare (2)
        vals = ["Operational", "Spare", "Non-Operational", "Operational", "Spare", "Non-Operational"]
        for item, val in zip(self.items, vals):
            Answer.objects.create(submission=sub, item=item, value=val)

        # Submission review (operator/admin)
        self.client.force_login(self.operator)
        review_resp = self.client.get(f"/submissions/{sub.pk}/review/")
        self.assertEqual(review_resp.status_code, 200)
        self.assertContains(review_resp, "Non-Operational (2):")
        self.assertContains(review_resp, "PV3, PV6")

        # History
        hist_resp = self.client.get("/history/")
        self.assertEqual(hist_resp.status_code, 200)
        self.assertContains(hist_resp, "2 Non-Op / 6")
        self.assertContains(hist_resp, "2 Spare")

        # Admin Review tab filtered by site + inverter + day
        self.client.force_login(self.admin)
        dash_review = self.client.get(
            f"/?tab=review&site={self.site.pk}&template={self.inv3.pk}&start_date=2026-11-25&end_date=2026-11-25"
        )
        self.assertEqual(dash_review.status_code, 200)
        self.assertContains(dash_review, "Inverter / String Status Summary")
        self.assertContains(dash_review, "Total Non-Operational: 2")
        self.assertContains(dash_review, "2 / 6")
        self.assertContains(dash_review, "PV3, PV6")

        # Monthly Excel includes dynamic daily count rows
        xlsx_resp = self.client.get(f"/admin/export/monthly/xlsx/?site={self.site.pk}&template={self.inv3.pk}&month=2026-11")
        self.assertEqual(xlsx_resp.status_code, 200)
        wb = load_workbook(BytesIO(xlsx_resp.content), data_only=True)
        ws = wb["inv3"]
        day_col = 6 + 25  # 6 meta cols + day 25
        # Rows 6..11 = 6 PV items; Rows 12, 13, 14 = Operational Count, Non-Operational Count, Spare Count
        self.assertEqual(ws.cell(12, 3).value, "Operational Count")
        self.assertEqual(ws.cell(12, day_col).value, 2)
        self.assertEqual(ws.cell(13, 3).value, "Non-Operational Count")
        self.assertEqual(ws.cell(13, day_col).value, 2)
        self.assertEqual(ws.cell(14, 3).value, "Spare Count")
        self.assertEqual(ws.cell(14, day_col).value, 2)
        # Verify crisp borders, title banner, and landscape print setup
        self.assertIn("O&M MONTHLY CHECKLIST", ws.cell(1, 1).value)
        self.assertEqual(ws.cell(1, 1).border.top.style, "medium")
        self.assertEqual(ws.cell(6, day_col).border.left.style, "thin")
        self.assertEqual(ws.cell(12, 1).border.top.style, "medium")
        self.assertEqual(ws.page_setup.fitToWidth, 1)

    def test_executive_summary_shows_per_site_daily_non_operational_assets_in_red(self):
        other_site = Site.objects.create(name="Jhatikara")
        sub_day1 = Submission.objects.create(
            site=self.site,
            template=self.inv3,
            submitted_by=self.operator,
            checklist_date=date(2026, 11, 24),
        )
        for item, val in zip(self.items, ["Operational"] * 6):
            Answer.objects.create(submission=sub_day1, item=item, value=val)

        sub_day2 = Submission.objects.create(
            site=self.site,
            template=self.inv3,
            submitted_by=self.operator,
            checklist_date=date(2026, 11, 25),
        )
        for item, val in zip(
            self.items,
            ["Operational", "Spare", "Non-Operational", "Operational", "Spare", "Non-Operational"],
        ):
            Answer.objects.create(submission=sub_day2, item=item, value=val, comment="Faulty string" if val == "Non-Operational" else "")

        self.client.force_login(self.admin)

        # 1. Dedicated top-level /executive-summary/ page across all sites and days
        exec_resp = self.client.get("/executive-summary/?start_date=2026-11-24&end_date=2026-11-25")
        self.assertEqual(exec_resp.status_code, 200)
        self.assertContains(exec_resp, "dhansa")
        self.assertContains(exec_resp, "Jhatikara")
        self.assertContains(exec_resp, "2 Non-Operational Assets")
        self.assertContains(exec_resp, "PV3")
        self.assertContains(exec_resp, "PV6")
        self.assertContains(exec_resp, "#dc2626")  # red highlight
        self.assertContains(exec_resp, "All submitted assets operational")  # day 24 clean

        # 2. Dashboard stays clean (no Executive Summary section rendered on Dashboard) and top nav shows link
        with patch("checklist.views.timezone.localdate", return_value=date(2026, 11, 25)):
            status_resp = self.client.get("/")
        self.assertEqual(status_resp.status_code, 200)
        self.assertContains(status_resp, 'href="/executive-summary/"')
        self.assertNotContains(status_resp, "Executive Summary — Non-Operational Assets by Site")

        # 3. Non-staff operator & anonymous users cannot see or access /executive-summary/
        self.client.force_login(self.operator)
        op_dash = self.client.get("/")
        self.assertEqual(op_dash.status_code, 200)
        self.assertNotContains(op_dash, "Executive Summary")
        self.assertNotContains(op_dash, "/executive-summary/")
        op_hist = self.client.get("/history/")
        self.assertEqual(op_hist.status_code, 200)
        self.assertNotContains(op_hist, "/executive-summary/")
        op_resp = self.client.get("/executive-summary/")
        self.assertEqual(op_resp.status_code, 302)
        self.client.logout()
        anon_resp = self.client.get("/executive-summary/")
        self.assertEqual(anon_resp.status_code, 302)
        self.client.force_login(self.admin)

        # 4. Edit site page does NOT render Executive Summary (only the Executive Summary tab shows it)
        site_resp = self.client.get(f"/manage/sites/{self.site.pk}/edit/")
        self.assertEqual(site_resp.status_code, 200)
        self.assertNotContains(site_resp, "Executive Summary — Daily Non-Operational Assets")


class ChecklistGroupingTests(TestCase):
    def setUp(self):
        self.site = Site.objects.create(name="Dhansa Group Site")
        self.admin = User.objects.create_superuser(username="admin", password="strong-admin-password")
        self.operator = User.objects.create_user(username="op_grp", password="secure-test-password")
        UserSite.objects.create(user=self.operator, site=self.site)
        settings = GlobalSettings.get_solo()
        settings.deadline = time(23, 59)
        settings.save()

        self.inv1 = ChecklistTemplate.objects.create(name="inv1", version=1)
        self.inv3 = ChecklistTemplate.objects.create(name="inv3", version=1)
        self.trafo = ChecklistTemplate.objects.create(name="Trafo Daily Checklist", version=1)
        self.wms = ChecklistTemplate.objects.create(name="wms, scada and cctv", version=1)
        self.panel = ChecklistTemplate.objects.create(name="11kv equipment control panel", version=1)

        for tmpl in (self.inv1, self.inv3, self.trafo, self.wms, self.panel):
            ChecklistItem.objects.create(template=tmpl, checkpoint_no=1, description="Check", answer_type="boolean", position=1)
            SiteChecklist.objects.create(site=self.site, template=tmpl, position=0)

    def test_auto_inferred_categories_and_operator_grouped_dashboard(self):
        self.assertEqual(self.inv1.resolved_category(), "Inverters")
        self.assertEqual(self.inv3.resolved_category(), "Inverters")
        self.assertEqual(self.trafo.resolved_category(), "Transformers")
        self.assertEqual(self.wms.resolved_category(), "WMS & SCADA")
        self.assertEqual(self.panel.resolved_category(), "HT / LT Panels")

        self.client.force_login(self.operator)
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        groups = [g["category"] for g in resp.context["grouped_checklists"]]
        self.assertEqual(groups, ["Inverters", "Transformers", "WMS & SCADA", "HT / LT Panels"])
        self.assertContains(resp, "0 / 2 submitted")
        self.assertContains(resp, "0 / 1 submitted")

    def test_admin_can_override_group_per_site_and_export_monthly_by_group(self):
        sc_panel = SiteChecklist.objects.get(site=self.site, template=self.panel)
        self.client.force_login(self.admin)
        upd = self.client.post(f"/manage/sites/{self.site.pk}/checklists/{sc_panel.pk}/category/", {"category": "Transformers"})
        self.assertRedirects(upd, f"/manage/sites/{self.site.pk}/edit/")
        sc_panel.refresh_from_db()
        self.assertEqual(sc_panel.resolved_category(), "Transformers")

        # Create submissions for inv1, inv3, and trafo on same day, then export only "Inverters"
        today = timezone.localdate()
        for tmpl in (self.inv1, self.inv3, self.trafo):
            sub = Submission.objects.create(site=self.site, template=tmpl, submitted_by=self.operator, checklist_date=today)
            Answer.objects.create(submission=sub, item=tmpl.items.first(), value="YES")

        month_str = today.strftime("%Y-%m")
        xlsx_resp = self.client.get(f"/admin/export/monthly/xlsx/?site={self.site.pk}&category=Inverters&month={month_str}")
        self.assertEqual(xlsx_resp.status_code, 200)
        wb = load_workbook(BytesIO(xlsx_resp.content), data_only=True)
        self.assertIn("inv1", wb.sheetnames)
        self.assertIn("inv3", wb.sheetnames)
        self.assertNotIn("Trafo Daily Checklist", wb.sheetnames)

        # Admin Today's status displays group progress tags
        dash_resp = self.client.get("/")
        self.assertContains(dash_resp, "Inverters: 2/2")
        self.assertContains(dash_resp, "Transformers: 1/2")

    def test_exports_isolate_equipment_name_per_checklist_sheet(self):
        from .services.exports import excel_response

        SiteEquipment.objects.create(site=self.site, name="11kv ht panel")
        SiteEquipment.objects.create(site=self.site, name="5 mva transformer")
        SiteEquipment.objects.create(site=self.site, name="wms")

        # Simulate templates where inv3 has blank equipment_name while trafo/panel/wms have specific names
        self.trafo.equipment_name = "5 MVA Transformer - 1"
        self.trafo.save(update_fields=["equipment_name"])
        self.inv3.equipment_name = ""
        self.inv3.save(update_fields=["equipment_name"])
        self.panel.equipment_name = "11 KV Equipment Control Panel & LT Panel"
        self.panel.save(update_fields=["equipment_name"])
        self.wms.equipment_name = "WMS, SCADA & CCTV"
        self.wms.save(update_fields=["equipment_name"])

        today = timezone.localdate()
        legacy_snapshot = "11kv ht panel, 5 mva transformer, wms"
        subs = {}
        for tmpl in (self.trafo, self.inv3, self.panel, self.wms):
            sub = Submission.objects.create(
                site=self.site,
                template=tmpl,
                submitted_by=self.operator,
                checklist_date=today,
                equipment_snapshot=legacy_snapshot,
            )
            Answer.objects.create(submission=sub, item=tmpl.items.first(), value="YES")
            subs[tmpl.name] = sub

        # Daily Excel export per checklist shows only that checklist's equipment
        expected = {
            "Trafo Daily Checklist": ("5 MVA Transformer - 1", ["11kv ht panel", "Inverter 3", "WMS, SCADA & CCTV"]),
            "inv3": ("Inverter 3", ["5 mva transformer", "11kv ht panel"]),
            "11kv equipment control panel": ("11 KV Equipment Control Panel & LT Panel", ["5 mva transformer", "WMS, SCADA & CCTV"]),
            "wms, scada and cctv": ("WMS, SCADA & CCTV", ["5 mva transformer", "11kv ht panel"]),
        }
        for name, (must_have, must_exclude) in expected.items():
            daily_resp = excel_response(subs[name])
            wb_daily = load_workbook(BytesIO(daily_resp.content), data_only=True)
            ws_daily = wb_daily.active
            sheet_text = " | ".join(
                str(v) for row in ws_daily.iter_rows(values_only=True) for v in row if v is not None
            )
            self.assertIn(must_have, sheet_text)
            for excluded in must_exclude:
                self.assertNotIn(excluded, sheet_text)

        # Monthly multi-sheet Excel workbook keeps each sheet's equipment isolated
        self.client.force_login(self.admin)
        month_str = today.strftime("%Y-%m")
        monthly_resp = self.client.get(f"/admin/export/monthly/xlsx/?site={self.site.pk}&month={month_str}")
        self.assertEqual(monthly_resp.status_code, 200)
        wb_monthly = load_workbook(BytesIO(monthly_resp.content), data_only=True)
        for name, (must_have, must_exclude) in expected.items():
            sheet_name = name[:31]
            self.assertIn(sheet_name, wb_monthly.sheetnames)
            ws = wb_monthly[sheet_name]
            sheet_text = " | ".join(
                str(v) for row in ws.iter_rows(values_only=True) for v in row if v is not None
            )
            self.assertIn(must_have, sheet_text)
            for excluded in must_exclude:
                self.assertNotIn(excluded, sheet_text)


class ChecklistSiteFilterAndEditTests(TestCase):
    def setUp(self):
        self.site_a = Site.objects.create(name="Alpha Solar")
        self.site_b = Site.objects.create(name="Beta Solar")
        self.admin = User.objects.create_superuser(username="admin_edit", password="strong-admin-password")
        self.operator = User.objects.create_user(username="op_edit", password="secure-test-password")
        UserSite.objects.create(user=self.operator, site=self.site_a)

        self.tmpl_a = ChecklistTemplate.objects.create(name="Alpha Trafo", version=1)
        self.cp1 = ChecklistItem.objects.create(
            template=self.tmpl_a,
            section="Main",
            checkpoint_no=1,
            description="Oil temperature",
            standard="Below 80 C",
            answer_type="number",
            unit="°C",
            position=1,
        )
        self.cp2 = ChecklistItem.objects.create(
            template=self.tmpl_a,
            section="Main",
            checkpoint_no=2,
            description="Breather check",
            standard="Blue",
            answer_type="boolean",
            position=2,
        )
        self.sc_a = SiteChecklist.objects.create(site=self.site_a, template=self.tmpl_a, position=1)

        self.tmpl_b = ChecklistTemplate.objects.create(name="Beta Inverter", version=1)
        ChecklistItem.objects.create(
            template=self.tmpl_b,
            section="Inverter",
            checkpoint_no=1,
            description="DC Switch",
            answer_type="boolean",
            position=1,
        )
        self.sc_b = SiteChecklist.objects.create(site=self.site_b, template=self.tmpl_b, position=1)

        self.tmpl_unassigned = ChecklistTemplate.objects.create(name="Unassigned Check", version=1)

    def test_manage_checklists_requires_site_selection_and_filters_by_site(self):
        self.client.force_login(self.admin)

        # Default load: no checklists displayed until a site is selected, and replace modal starts hidden
        resp_default = self.client.get("/manage/checklists/")
        self.assertEqual(resp_default.status_code, 200)
        self.assertContains(resp_default, "Select a site to view its checklists")
        self.assertContains(resp_default, 'id="matrix-replace-modal" class="upload-popup-backdrop" hidden style="display:none;"')
        self.assertNotContains(resp_default, "Alpha Trafo")
        self.assertNotContains(resp_default, "Beta Inverter")

        resp_rep = self.client.get("/manage/checklists/?replaceable=1")
        self.assertEqual(resp_rep.status_code, 200)
        rep_names = [t["name"] for t in resp_rep.json()["templates"]]
        self.assertIn("Alpha Trafo", rep_names)

        # Selecting Alpha Solar shows only Alpha Trafo and Edit link
        resp_a = self.client.get(f"/manage/checklists/?site={self.site_a.pk}")
        self.assertEqual(resp_a.status_code, 200)
        self.assertContains(resp_a, "Alpha Trafo")
        self.assertContains(resp_a, f"/manage/checklists/{self.tmpl_a.pk}/edit/?site={self.site_a.pk}")
        self.assertNotContains(resp_a, "Beta Inverter")
        self.assertNotContains(resp_a, "Unassigned Check")

        # Selecting Unassigned shows only unassigned templates
        resp_unassigned = self.client.get("/manage/checklists/?site=unassigned")
        self.assertEqual(resp_unassigned.status_code, 200)
        self.assertContains(resp_unassigned, "Unassigned Check")
        self.assertNotContains(resp_unassigned, "Alpha Trafo")

        # Invalid site query param does not crash
        resp_invalid = self.client.get("/manage/checklists/?site=invalid")
        self.assertEqual(resp_invalid.status_code, 200)
        self.assertContains(resp_invalid, "Select a site to view its checklists")

    def test_admin_can_edit_checklist_name_site_order_and_swap_checkpoint_order(self):
        self.client.force_login(self.admin)

        get_resp = self.client.get(f"/manage/checklists/{self.tmpl_a.pk}/edit/?site={self.site_a.pk}")
        self.assertEqual(get_resp.status_code, 200)
        self.assertContains(get_resp, "Edit Alpha Trafo")

        post_data = {
            "site": str(self.site_a.pk),
            "name": "Alpha Trafo Updated",
            "category": "Transformers",
            "document_number": "DOC-99",
            "company": "Talf Energy",
            "equipment_name": "Transformer 1",
            "active": "on",
            f"sc_position_{self.sc_a.pk}": "3",
            f"sc_category_{self.sc_a.pk}": "Transformers",
            f"sc_active_{self.sc_a.pk}": "on",
            # Swap order and checkpoint numbers between cp1 and cp2, and convert cp2 to choices
            f"item_position_{self.cp1.pk}": "2",
            f"item_checkpoint_no_{self.cp1.pk}": "2",
            f"item_section_{self.cp1.pk}": "Thermal",
            f"item_description_{self.cp1.pk}": "Winding oil temperature",
            f"item_standard_{self.cp1.pk}": "Below 75 C",
            f"item_method_{self.cp1.pk}": "IR Gun",
            f"item_frequency_{self.cp1.pk}": "Daily",
            f"item_answer_type_{self.cp1.pk}": "number",
            f"item_choices_{self.cp1.pk}": "",
            f"item_unit_{self.cp1.pk}": "°C",
            f"item_required_{self.cp1.pk}": "on",
            f"item_position_{self.cp2.pk}": "1",
            f"item_checkpoint_no_{self.cp2.pk}": "1",
            f"item_section_{self.cp2.pk}": "Visual",
            f"item_description_{self.cp2.pk}": "Silica gel breather",
            f"item_standard_{self.cp2.pk}": "Blue",
            f"item_method_{self.cp2.pk}": "Visual",
            f"item_frequency_{self.cp2.pk}": "Daily",
            f"item_answer_type_{self.cp2.pk}": "choices",
            f"item_choices_{self.cp2.pk}": "Blue, Pink, Replaced",
            f"item_unit_{self.cp2.pk}": "",
            f"item_required_{self.cp2.pk}": "on",
        }
        post_resp = self.client.post(f"/manage/checklists/{self.tmpl_a.pk}/edit/?site={self.site_a.pk}", post_data)
        self.assertRedirects(post_resp, f"/manage/checklists/{self.tmpl_a.pk}/edit/?site={self.site_a.pk}")

        self.tmpl_a.refresh_from_db()
        self.sc_a.refresh_from_db()
        self.cp1.refresh_from_db()
        self.cp2.refresh_from_db()

        self.assertEqual(self.tmpl_a.name, "Alpha Trafo Updated")
        self.assertEqual(self.tmpl_a.document_number, "DOC-99")
        self.assertEqual(self.sc_a.position, 3)
        self.assertEqual(self.cp1.position, 2)
        self.assertEqual(self.cp1.checkpoint_no, 2)
        self.assertEqual(self.cp1.description, "Winding oil temperature")
        self.assertEqual(self.cp2.position, 1)
        self.assertEqual(self.cp2.checkpoint_no, 1)
        self.assertEqual(self.cp2.answer_type, "choices")
        self.assertEqual(self.cp2.get_choices_list(), ["Blue", "Pink", "Replaced"])

    def test_add_and_delete_checkpoint_item_and_protect_answered_items(self):
        self.client.force_login(self.admin)

        # Add checkpoint #3
        add_resp = self.client.post(f"/manage/checklists/{self.tmpl_a.pk}/items/add/", {
            "site": str(self.site_a.pk),
            "checkpoint_no": "3",
            "position": "3",
            "section": "Safety",
            "description": "Earthing bolt check",
            "standard": "Tight",
            "method": "Visual",
            "frequency": "Daily",
            "answer_type": "boolean",
            "required": "on",
        })
        self.assertRedirects(add_resp, f"/manage/checklists/{self.tmpl_a.pk}/edit/?site={self.site_a.pk}")
        cp3 = self.tmpl_a.items.get(checkpoint_no=3)

        # Delete unused checkpoint #3
        del_resp = self.client.post(f"/manage/checklists/{self.tmpl_a.pk}/items/{cp3.pk}/delete/", {
            "site": str(self.site_a.pk),
        })
        self.assertRedirects(del_resp, f"/manage/checklists/{self.tmpl_a.pk}/edit/?site={self.site_a.pk}")
        self.assertFalse(ChecklistItem.objects.filter(pk=cp3.pk).exists())

        # Answered checkpoint cannot be deleted
        sub = Submission.objects.create(
            site=self.site_a,
            template=self.tmpl_a,
            submitted_by=self.operator,
            checklist_date=date(2026, 11, 29),
        )
        Answer.objects.create(submission=sub, item=self.cp1, value="65")
        blocked_del = self.client.post(f"/manage/checklists/{self.tmpl_a.pk}/items/{self.cp1.pk}/delete/", {
            "site": str(self.site_a.pk),
        })
        self.assertRedirects(blocked_del, f"/manage/checklists/{self.tmpl_a.pk}/edit/?site={self.site_a.pk}")
        self.assertTrue(ChecklistItem.objects.filter(pk=self.cp1.pk).exists())

    def test_operator_cannot_edit_checklists(self):
        self.client.force_login(self.operator)
        self.assertEqual(self.client.get(f"/manage/checklists/{self.tmpl_a.pk}/edit/").status_code, 302)
        self.assertEqual(self.client.post(f"/manage/checklists/{self.tmpl_a.pk}/items/add/").status_code, 302)
        self.assertEqual(self.client.post(f"/manage/checklists/{self.tmpl_a.pk}/items/{self.cp1.pk}/delete/").status_code, 302)


class PreviewBackAndDeleteUserTests(TestCase):
    def setUp(self):
        self.site = Site.objects.create(name="Gamma Solar")
        self.admin = User.objects.create_superuser(username="admin_u", password="strong-admin-password")
        self.operator = User.objects.create_user(username="op_u", password="secure-test-password")
        UserSite.objects.create(user=self.operator, site=self.site)
        self.template = ChecklistTemplate.objects.create(name="Gamma Checklist", version=1)
        self.cp_bool = ChecklistItem.objects.create(
            template=self.template, checkpoint_no=1, description="Breaker OK", answer_type="boolean", position=1
        )
        self.cp_choice = ChecklistItem.objects.create(
            template=self.template,
            checkpoint_no=2,
            description="String Status",
            answer_type="choices",
            choices="Operational,Non Operational,Spare",
            position=2,
        )
        SiteChecklist.objects.create(site=self.site, template=self.template, position=1)
        gs = GlobalSettings.get_solo()
        gs.deadline = time(23, 59)
        gs.save()

    def test_preview_back_tab_restores_choices_for_editing(self):
        self.client.force_login(self.operator)

        preview = self.client.post("/checklist/", {
            "template_id": self.template.pk,
            f"item_{self.cp_bool.pk}": "YES",
            f"comment_{self.cp_bool.pk}": "Initial note",
            f"item_{self.cp_choice.pk}": "Non Operational",
            "remarks": "First draft",
        })
        self.assertEqual(preview.status_code, 200)
        self.assertTemplateUsed(preview, "checklist/checklist_preview.html")
        self.assertContains(preview, f'/checklist/?template_id={self.template.pk}')
        self.assertContains(preview, "Back &amp; Edit Choices")

        # Navigate back to form; previous selections must be pre-filled
        back_resp = self.client.get(f"/checklist/?template_id={self.template.pk}")
        self.assertEqual(back_resp.status_code, 200)
        self.assertContains(back_resp, '<option value="YES" selected>')
        self.assertContains(back_resp, '<option value="Non Operational" selected>')
        self.assertContains(back_resp, "Initial note")
        self.assertContains(back_resp, "First draft")

        # Redo selection and re-preview
        preview2 = self.client.post("/checklist/", {
            "template_id": self.template.pk,
            f"item_{self.cp_bool.pk}": "NO",
            f"item_{self.cp_choice.pk}": "Operational",
            "remarks": "Corrected draft",
        })
        self.assertEqual(preview2.status_code, 200)
        self.assertContains(preview2, "Operational")
        self.assertContains(preview2, "Corrected draft")

    def test_admin_can_delete_unused_user_and_protected_user_is_not_deleted(self):
        self.client.force_login(self.admin)

        # Manage users page shows Delete button
        list_resp = self.client.get("/manage/users/")
        self.assertEqual(list_resp.status_code, 200)
        self.assertContains(list_resp, f"/manage/users/{self.operator.pk}/delete/")

        # Edit user page also shows Delete user button
        edit_resp = self.client.get(f"/manage/users/{self.operator.pk}/edit/")
        self.assertEqual(edit_resp.status_code, 200)
        self.assertContains(edit_resp, f"/manage/users/{self.operator.pk}/delete/")

        # GET request to delete is rejected
        self.assertEqual(self.client.get(f"/manage/users/{self.operator.pk}/delete/").status_code, 403)

        # Deleting operator without submissions removes user and frees site
        del_resp = self.client.post(f"/manage/users/{self.operator.pk}/delete/")
        self.assertRedirects(del_resp, "/manage/users/")
        self.assertFalse(User.objects.filter(pk=self.operator.pk).exists())
        self.assertFalse(UserSite.objects.filter(site=self.site).exists())

        # Create another user with a submission -> protected from deletion cleanly
        op2 = User.objects.create_user(username="op_with_subs", password="secure-test-password")
        UserSite.objects.create(user=op2, site=self.site)
        Submission.objects.create(
            site=self.site, template=self.template, submitted_by=op2, checklist_date=date(2026, 11, 30)
        )
        protected_resp = self.client.post(f"/manage/users/{op2.pk}/delete/")
        self.assertRedirects(protected_resp, "/manage/users/")
        self.assertTrue(User.objects.filter(pk=op2.pk).exists())

        # Non-admin cannot delete users
        self.client.force_login(op2)
        self.assertEqual(self.client.post(f"/manage/users/{op2.pk}/delete/").status_code, 302)

    def test_fill_as_last_day_tickbox_provides_previous_day_readings(self):
        self.client.force_login(self.operator)

        # Without any previous submission, checkbox is disabled
        resp_empty = self.client.get(f"/checklist/?template_id={self.template.pk}")
        self.assertEqual(resp_empty.status_code, 200)
        self.assertContains(resp_empty, 'id="fill-last-day-cb"')
        self.assertContains(resp_empty, "No previous submission available")
        self.assertNotContains(resp_empty, 'id="prev-day-values"')

        # Create a previous day's submission
        prev_day = timezone.localdate() - timezone.timedelta(days=1)
        prev_sub = Submission.objects.create(
            site=self.site,
            template=self.template,
            submitted_by=self.operator,
            checklist_date=prev_day,
        )
        Answer.objects.create(submission=prev_sub, item=self.cp_bool, value="YES", comment="Old note")
        Answer.objects.create(submission=prev_sub, item=self.cp_choice, value="Spare")

        resp_with_prev = self.client.get(f"/checklist/?template_id={self.template.pk}")
        self.assertEqual(resp_with_prev.status_code, 200)
        self.assertContains(resp_with_prev, "Fill as last day")
        self.assertContains(resp_with_prev, 'id="prev-day-values"')
        self.assertEqual(resp_with_prev.context["prev_values"], {
            str(self.cp_bool.pk): "YES",
            str(self.cp_choice.pk): "Spare",
        })

    def test_admin_delete_site_and_protection(self):
        self.client.force_login(self.admin)

        unused_site = Site.objects.create(name="Temp Junk Site", company="O&M", location="Delhi")
        used_site = Site.objects.create(name="Active Site With History", company="O&M", location="Noida")
        sub = Submission.objects.create(
            site=used_site,
            template=self.template,
            submitted_by=self.admin,
            checklist_date=date(2026, 11, 20),
        )
        Answer.objects.create(submission=sub, item=self.cp_bool, value="YES")

        sites_page = self.client.get("/manage/sites/")
        self.assertEqual(sites_page.status_code, 200)
        self.assertContains(sites_page, f"/manage/sites/{unused_site.pk}/delete/")
        self.assertContains(sites_page, "Delete")

        # Site with submissions is protected until submissions are cleared
        resp_protected = self.client.post(f"/manage/sites/{used_site.pk}/delete/", follow=True)
        self.assertEqual(resp_protected.status_code, 200)
        self.assertTrue(Site.objects.filter(pk=used_site.pk).exists())
        self.assertContains(resp_protected, "Cannot delete")

        # Unused site can be deleted cleanly
        resp_deleted = self.client.post(f"/manage/sites/{unused_site.pk}/delete/", follow=True)
        self.assertEqual(resp_deleted.status_code, 200)
        self.assertFalse(Site.objects.filter(pk=unused_site.pk).exists())
        self.assertContains(resp_deleted, "was deleted")

        # Operator cannot delete a site
        self.client.force_login(self.operator)
        self.assertEqual(self.client.post(f"/manage/sites/{used_site.pk}/delete/").status_code, 302)
        self.assertTrue(Site.objects.filter(pk=used_site.pk).exists())

    def test_history_admin_bulk_delete_and_site_assignments_overview(self):
        other_site = Site.objects.create(name="Beta Plant", location="Jaipur")
        other_user = User.objects.create_user(username="op_beta", password="secure-test-password")
        UserSite.objects.create(user=other_user, site=other_site)
        SiteChecklist.objects.create(site=other_site, template=self.template, position=1, active=True)

        sub1 = Submission.objects.create(
            site=self.site,
            template=self.template,
            submitted_by=self.operator,
            checklist_date=date(2026, 11, 10),
        )
        Answer.objects.create(submission=sub1, item=self.cp_bool, value="YES")
        sub2 = Submission.objects.create(
            site=other_site,
            template=self.template,
            submitted_by=other_user,
            checklist_date=date(2026, 11, 11),
        )
        Answer.objects.create(submission=sub2, item=self.cp_bool, value="NO")

        # Operator should not see admin bulk delete controls or multi-site assignment matrix
        self.client.force_login(self.operator)
        op_hist = self.client.get("/history/")
        self.assertEqual(op_hist.status_code, 200)
        self.assertNotContains(op_hist, "history-delete-selected-btn")
        self.assertNotContains(op_hist, "Site assignments &amp; checklist dates")
        self.assertNotContains(op_hist, "op_beta")
        # Operator cannot POST to history bulk delete
        self.assertEqual(self.client.post("/history/delete/", {"submission_ids": [sub1.pk]}).status_code, 302)
        self.assertTrue(Submission.objects.filter(pk=sub1.pk).exists())

        # Admin sees bulk delete modals + site assignments & checklist dates section
        self.client.force_login(self.admin)
        admin_hist = self.client.get("/history/")
        self.assertEqual(admin_hist.status_code, 200)
        self.assertContains(admin_hist, "history-delete-selected-btn")
        self.assertContains(admin_hist, "history-page-delete-modal")
        self.assertContains(admin_hist, "history-db-delete-modal")
        self.assertContains(admin_hist, "Site assignments &amp; checklist dates")
        self.assertContains(admin_hist, "Beta Plant")
        self.assertContains(admin_hist, "op_beta")
        self.assertContains(admin_hist, "10 Nov 2026")
        self.assertContains(admin_hist, "11 Nov 2026")

        # Admin deletes selected submission permanently from database while preserving query filter
        del_resp = self.client.post(
            "/history/delete/",
            {"submission_ids": [sub1.pk], "return_query": f"site={other_site.pk}"},
        )
        self.assertRedirects(del_resp, f"/history/?site={other_site.pk}")
        self.assertFalse(Submission.objects.filter(pk=sub1.pk).exists())
        self.assertFalse(Answer.objects.filter(submission_id=sub1.pk).exists())
        self.assertTrue(Submission.objects.filter(pk=sub2.pk).exists())

    def test_site_status_hides_zero_non_op_badge_and_shows_role_disparity(self):
        today = timezone.localdate()
        self.template.category = "Inverters"
        self.template.save(update_fields=["category"])

        # 1. Submission with 0 Non-Operational items -> Admin Site Status must NOT display Non-Op badge
        sub_ok = Submission.objects.create(
            site=self.site,
            template=self.template,
            submitted_by=self.operator,
            checklist_date=today,
        )
        Answer.objects.create(submission=sub_ok, item=self.cp_bool, value="YES")
        Answer.objects.create(submission=sub_ok, item=self.cp_choice, value="Operational")

        self.client.force_login(self.admin)
        admin_dash_ok = self.client.get("/")
        self.assertEqual(admin_dash_ok.status_code, 200)
        self.assertContains(admin_dash_ok, 'data-site-theme-toggle')
        self.assertContains(admin_dash_ok, 'data-theme-palette-btn')
        self.assertNotContains(admin_dash_ok, 'class="role-chip role-admin"')
        self.assertContains(admin_dash_ok, "Inverter Export vs Target (MTD)")
        self.assertNotContains(admin_dash_ok, "0 Non-Op /")

        # Admin Sites tab shows solar site telemetry cards
        sites_resp = self.client.get("/manage/sites/")
        self.assertEqual(sites_resp.status_code, 200)
        self.assertContains(sites_resp, "Solar sites portfolio")
        self.assertContains(sites_resp, "DC Capacity")

        # 2. Switch answer to Non-Operational -> Non-Op alert badge MUST appear in Admin Site Status
        ans_choice = Answer.objects.get(submission=sub_ok, item=self.cp_choice)
        ans_choice.value = "Non-Operational"
        ans_choice.save(update_fields=["value"])

        admin_dash_alert = self.client.get("/")
        self.assertContains(admin_dash_alert, "1 Non-Op / 1")

        # 3. Operator sees Plant Shift Operations hub, logbook coverage, and sticky checklist fill bar
        self.client.force_login(self.operator)
        op_dash = self.client.get("/")
        self.assertEqual(op_dash.status_code, 200)
        self.assertContains(op_dash, 'data-site-theme-toggle')
        self.assertContains(op_dash, 'data-theme-palette-btn')
        self.assertNotContains(op_dash, 'class="role-chip role-operator"')
        self.assertContains(op_dash, "My solar plant today")
        self.assertNotContains(op_dash, "Solar sites portfolio")

        op_hist = self.client.get("/history/")
        self.assertEqual(op_hist.status_code, 200)
        self.assertContains(op_hist, "Monthly Plant Logbook Coverage")

        second_tmpl = ChecklistTemplate.objects.create(name="Inv 2", version=1)
        ChecklistItem.objects.create(template=second_tmpl, checkpoint_no=1, description="Check", answer_type="boolean", position=1)
        SiteChecklist.objects.create(site=self.site, template=second_tmpl, position=0, active=True)
        form_resp = self.client.get(f"/checklist/?template_id={second_tmpl.pk}")
        self.assertEqual(form_resp.status_code, 200)
        self.assertContains(form_resp, "fill-progress-bar")

    def test_permissions_tab_calendar_random_dates_and_checklist_refill(self):
        from datetime import datetime
        from unittest.mock import patch
        from checklist.models import ChecklistDatePermission
        from dgpr.models import DgprDatePermission

        gs = GlobalSettings.get_solo()
        gs.deadline = time(17, 0)
        gs.save()

        before_cutoff = timezone.make_aware(datetime(2026, 11, 30, 14, 0))
        after_cutoff = timezone.make_aware(datetime(2026, 11, 30, 17, 5))

        # Operator cannot access /manage/permissions/
        self.client.force_login(self.operator)
        self.assertEqual(self.client.get("/manage/permissions/").status_code, 302)

        # Admin sees Permissions tab and random-date calendar UI
        self.client.force_login(self.admin)
        with patch("django.utils.timezone.localtime", return_value=before_cutoff), patch(
            "django.utils.timezone.localdate", return_value=date(2026, 11, 30)
        ):
            perm_page = self.client.get("/manage/permissions/")
            self.assertEqual(perm_page.status_code, 200)
            self.assertContains(perm_page, 'href="/manage/permissions/"')
            self.assertContains(perm_page, "perm-cal-grid")
            self.assertContains(perm_page, "Grant permission for")

            # Existing submission on 2026-11-28 (to verify Refill)
            existing_sub = Submission.objects.create(
                site=self.site,
                template=self.template,
                submitted_by=self.operator,
                checklist_date=date(2026, 11, 28),
                remarks="Original entry",
            )
            Answer.objects.create(submission=existing_sub, item=self.cp_bool, value="NO")
            Answer.objects.create(submission=existing_sub, item=self.cp_choice, value="Non Operational")

            # Grant Checklist permission for two random calendar dates (2026-11-26 & 2026-11-28)
            g_resp = self.client.post("/manage/permissions/", {
                "site": self.site.pk,
                "permission_for": "checklist",
                "selected_dates": "2026-11-26,2026-11-28",
                "note": "Random dates audit",
            })
            self.assertRedirects(g_resp, "/manage/permissions/")
            cl_perm = ChecklistDatePermission.objects.get(site=self.site)
            self.assertEqual(cl_perm.selected_dates, ["2026-11-26", "2026-11-28"])
            self.assertEqual(cl_perm.active_until_date, date(2026, 11, 30))

        # Operator can now fill missed 2026-11-26 and refill 2026-11-28 before 17:00 cutoff
        self.client.force_login(self.operator)
        with patch("django.utils.timezone.localtime", return_value=before_cutoff), patch(
            "django.utils.timezone.localdate", return_value=date(2026, 11, 30)
        ):
            op_dash = self.client.get("/?date=2026-11-28")
            self.assertEqual(op_dash.status_code, 200)
            self.assertNotContains(op_dash, "Unlocked Missed / Refill Checklist Dates")
            self.assertContains(op_dash, "highlighted amber dates are open to fill.")
            self.assertContains(op_dash, "date=2026-11-26")
            self.assertContains(op_dash, "is-unlocked")
            self.assertContains(op_dash, "Refill")

            # Fill missed date 2026-11-26
            self.client.post("/checklist/", {
                "template_id": self.template.pk,
                "checklist_date": "2026-11-26",
                f"item_{self.cp_bool.pk}": "YES",
                f"item_{self.cp_choice.pk}": "Operational",
                "remarks": "Missed date filled",
            })
            fin_missed = self.client.post("/checklist/finalize/", {
                "template_id": self.template.pk,
                "checklist_date": "2026-11-26",
                "confirm_lockin": "yes",
            })
            self.assertEqual(fin_missed.status_code, 302)
            self.assertTrue(Submission.objects.filter(site=self.site, checklist_date=date(2026, 11, 26)).exists())

            # Refill already-submitted date 2026-11-28
            self.client.post("/checklist/", {
                "template_id": self.template.pk,
                "checklist_date": "2026-11-28",
                f"item_{self.cp_bool.pk}": "YES",
                f"item_{self.cp_choice.pk}": "Operational",
                "remarks": "Refilled entry",
            })
            self.client.post("/checklist/finalize/", {
                "template_id": self.template.pk,
                "checklist_date": "2026-11-28",
                "confirm_lockin": "yes",
            })
            existing_sub.refresh_from_db()
            self.assertEqual(existing_sub.remarks, "Refilled entry")
            self.assertEqual(Answer.objects.get(submission=existing_sub, item=self.cp_choice).value, "Operational")

            # Unlisted random date 2026-11-27 stays blocked
            blocked = self.client.get(f"/checklist/?template_id={self.template.pk}&date=2026-11-27")
            self.assertRedirects(blocked, "/")

        # After 17:00 cutoff passes, grant auto-expires
        with patch("django.utils.timezone.localtime", return_value=after_cutoff), patch(
            "django.utils.timezone.localdate", return_value=date(2026, 11, 30)
        ):
            expired_get = self.client.get(f"/checklist/?template_id={self.template.pk}&date=2026-11-26")
            self.assertRedirects(expired_get, "/")

        # Admin can grant for Both (Checklist & DGPR) with allow_all_past and revoke from Permissions tab
        self.client.force_login(self.admin)
        with patch("django.utils.timezone.localtime", return_value=before_cutoff), patch(
            "django.utils.timezone.localdate", return_value=date(2026, 11, 30)
        ):
            self.client.post("/manage/permissions/", {
                "site": self.site.pk,
                "permission_for": "both",
                "allow_all_past": "on",
                "note": "Full backfill window",
            })
            self.assertEqual(ChecklistDatePermission.objects.filter(site=self.site, allow_all_past=True).count(), 1)
            dgpr_perm = DgprDatePermission.objects.get(site=self.site, allow_all_past=True)
            self.client.post(f"/manage/permissions/dgpr/{dgpr_perm.pk}/revoke/")
            dgpr_perm.refresh_from_db()
            self.assertIsNotNone(dgpr_perm.revoked_at)

            # Sitewise permission record shows active and revoked entries per site & supports filters
            rec_page = self.client.get(f"/manage/permissions/?filter_site={self.site.pk}")
            self.assertEqual(rec_page.status_code, 200)
            self.assertContains(rec_page, "Sitewise permission record")
            self.assertContains(rec_page, "Random dates audit")
            self.assertContains(rec_page, "Full backfill window")
            self.assertContains(rec_page, "Revoked")

            revoked_only = self.client.get(f"/manage/permissions/?filter_site={self.site.pk}&filter_module=dgpr&filter_status=revoked")
            self.assertEqual(revoked_only.status_code, 200)
            self.assertContains(revoked_only, "1 record")
            self.assertContains(revoked_only, "Checklist: 0")
            self.assertContains(revoked_only, "DPGR: 1")
            sitewise_html = revoked_only.content.decode().split("Sitewise permission record", 1)[1]
            self.assertIn("Full backfill window", sitewise_html)
            self.assertNotIn("Random dates audit", sitewise_html)

    def test_admin_dashboard_hides_fleet_dc_capacity_and_renders_clear_compliance_card(self):
        self.client.force_login(self.admin)
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertNotIn("Fleet DC Capacity", html)
        self.assertIn("Checklist Compliance Today", html)
        self.assertIn('<span data-compliance-pending>1</span> of <span data-compliance-total>1</span> pending', html)
        self.assertIn("0 completed · All sites (1)", html)
        self.assertIn('data-compliance-filter', html)

    def test_executive_summary_defaults_to_today_shows_issues_yellow_alert_and_workbook_preview(self):
        from datetime import datetime
        from unittest.mock import patch

        trafo_tmpl = ChecklistTemplate.objects.create(name="Trafo Check", category="Transformers", version=1)
        cp_temp = ChecklistItem.objects.create(
            template=trafo_tmpl,
            section="Oil",
            checkpoint_no=1,
            description="Winding Temp",
            standard="Below 80 C",
            answer_type="number",
            unit="°C",
            position=1,
        )
        SiteChecklist.objects.create(site=self.site, template=trafo_tmpl, category="Transformers", position=2)

        # Earlier day in same month has 1 Non-Operational asset
        past_sub = Submission.objects.create(
            site=self.site,
            template=self.template,
            submitted_by=self.operator,
            checklist_date=date(2026, 11, 10),
        )
        Answer.objects.create(submission=past_sub, item=self.cp_bool, value="YES")
        Answer.objects.create(submission=past_sub, item=self.cp_choice, value="Non Operational", comment="Trip coil")

        # Today has 0 Non-Op, 1 exceeded numeric value + comment + submission remark on Trafo
        today_sub = Submission.objects.create(
            site=self.site,
            template=trafo_tmpl,
            submitted_by=self.operator,
            checklist_date=date(2026, 11, 30),
            remarks="Monitor oil seal",
        )
        Answer.objects.create(submission=today_sub, item=cp_temp, value="86", comment="Hotspot observed")

        now_dt = timezone.make_aware(datetime(2026, 11, 30, 14, 0))
        self.client.force_login(self.admin)
        with patch("django.utils.timezone.localtime", return_value=now_dt), patch(
            "django.utils.timezone.localdate", return_value=date(2026, 11, 30)
        ):
            # Default /executive-summary/ shows Today's values (0 Non-Op, 1 site reviewed today, yellow alert for today's exceeded/comments)
            default_resp = self.client.get("/executive-summary/")
            self.assertEqual(default_resp.status_code, 200)
            self.assertContains(default_resp, "30 Nov 2026 (Today)")
            self.assertContains(default_resp, "0 Non-Op")
            self.assertContains(default_resp, "⚠ Issue / Comment Alert")
            self.assertContains(default_resp, "Exceeded Value")
            self.assertContains(default_resp, "Hotspot observed")
            self.assertContains(default_resp, "Monitor oil seal")
            self.assertNotContains(default_resp, "Trip coil")

            # Filtering "This month" shows the whole month's values including 2026-11-10
            month_resp = self.client.get("/executive-summary/?month=2026-11")
            self.assertEqual(month_resp.status_code, 200)
            self.assertContains(month_resp, "1 Non-Op")
            self.assertContains(month_resp, "Trip coil")
            self.assertContains(month_resp, "Hotspot observed")

            # Preview tab renders matrix sheets and "Issues & Observations Register"
            preview_resp = self.client.get("/executive-summary/?tab=preview&month=2026-11")
            self.assertEqual(preview_resp.status_code, 200)
            self.assertContains(preview_resp, "Monthly Administrative Workbook Preview")
            self.assertContains(preview_resp, "Issues &amp; Observations Register")
            self.assertContains(preview_resp, "Hotspot observed")
            self.assertContains(preview_resp, "Trip coil")

            # Downloadable monthly workbook contains "Issues & Observations Register"
            xlsx_resp = self.client.get(f"/admin/export/monthly/xlsx/?site={self.site.pk}&month=2026-11")
            self.assertEqual(xlsx_resp.status_code, 200)
            wb = load_workbook(BytesIO(xlsx_resp.content), data_only=True)
            self.assertIn("Issues & Observations Register", wb.sheetnames)
            iws = wb["Issues & Observations Register"]
            sheet_text = " | ".join(
                str(v) for row in iws.iter_rows(values_only=True) for v in row if v is not None
            )
            self.assertIn("Exceeded Value", sheet_text)
            self.assertIn("Hotspot observed", sheet_text)
            self.assertIn("Monitor oil seal", sheet_text)
            self.assertIn("Trip coil", sheet_text)

    def test_operator_dashboard_shift_calendar_features(self):
        import json
        from datetime import datetime
        from unittest.mock import patch
        from checklist.models import ChecklistDatePermission

        ChecklistDatePermission.objects.create(
            site=self.site,
            selected_dates=["2026-11-26"],
            active_until_date=date(2026, 11, 30),
            granted_by=self.admin,
        )
        for day_d in (date(2026, 11, 29), date(2026, 11, 30)):
            s = Submission.objects.create(
                site=self.site,
                template=self.template,
                submitted_by=self.operator,
                checklist_date=day_d,
            )
            Answer.objects.create(submission=s, item=self.cp_bool, value="YES")
            Answer.objects.create(submission=s, item=self.cp_choice, value="Operational")

        now_dt = timezone.make_aware(datetime(2026, 11, 30, 11, 0))
        self.client.force_login(self.operator)
        with patch("django.utils.timezone.localtime", return_value=now_dt), patch(
            "django.utils.timezone.localdate", return_value=date(2026, 11, 30)
        ):
            resp = self.client.get("/")
            self.assertEqual(resp.status_code, 200)
            html = resp.content.decode()
            self.assertIn("operator-main-layout", html)
            self.assertIn("operator-side-col", html)
            self.assertIn("SHIFT CALENDAR", html)
            self.assertIn("November 2026", html)
            self.assertIn("2/30 done", html)
            self.assertIn("2d streak", html)
            self.assertIn("★ 1 unlocked", html)
            self.assertIn("data-cal-month-picker", html)
            self.assertIn('data-selected-ym="2026-11"', html)
            self.assertNotIn("shift-day-detail", html)

            # Admin-unlocked missed date redirects straight to open and fill that day's checklist
            self.assertIn(f"/checklist/?template_id={self.template.pk}&amp;date=2026-11-26", html)
            # Completed past date links to review record; locked empty date is not a link
            day_29_sub = Submission.objects.get(site=self.site, checklist_date=date(2026, 11, 29))
            self.assertIn(f"/submissions/{day_29_sub.pk}/review/", html)

            # Previous month switcher renders October 2026
            prev_resp = self.client.get("/?cal_month=2026-10")
            self.assertEqual(prev_resp.status_code, 200)
            self.assertContains(prev_resp, "October 2026")
            self.assertContains(prev_resp, "Now")

    def test_edit_checklist_applies_same_changes_to_similar_category_on_same_site(self):
        # Set up two other Inverters checklists + one Transformers checklist on self.site, plus another site
        inv2 = ChecklistTemplate.objects.create(name="Inverter 2 Daily", category="Inverters", version=1)
        inv2_cp1 = ChecklistItem.objects.create(
            template=inv2, section="Main", checkpoint_no=1, description="DC Switch", answer_type="boolean", position=1
        )
        inv2_cp2 = ChecklistItem.objects.create(
            template=inv2,
            section="Strings",
            checkpoint_no=2,
            description="String 1",
            standard="Operational",
            answer_type="choices",
            choices="Operational,Non Operational",
            position=2,
        )
        SiteChecklist.objects.create(site=self.site, template=inv2, category="Inverters", position=2)

        inv3 = ChecklistTemplate.objects.create(name="Inverter 3 Daily", category="Inverters", version=1)
        inv3_cp1 = ChecklistItem.objects.create(
            template=inv3, section="Main", checkpoint_no=1, description="DC Switch", answer_type="boolean", position=1
        )
        inv3_cp2 = ChecklistItem.objects.create(
            template=inv3,
            section="Strings",
            checkpoint_no=2,
            description="String 1",
            standard="Operational",
            answer_type="choices",
            choices="Operational,Non Operational",
            position=2,
        )
        SiteChecklist.objects.create(site=self.site, template=inv3, category="Inverters", position=3)

        trafo = ChecklistTemplate.objects.create(name="Trafo Check", category="Transformers", version=1)
        ChecklistItem.objects.create(
            template=trafo, section="Main", checkpoint_no=1, description="Oil check", answer_type="boolean", position=1
        )
        SiteChecklist.objects.create(site=self.site, template=trafo, category="Transformers", position=4)

        other_site = Site.objects.create(name="Gamma Plant")
        other_inv = ChecklistTemplate.objects.create(name="Gamma Inverter 1", category="Inverters", version=1)
        other_inv_cp2 = ChecklistItem.objects.create(
            template=other_inv,
            section="Strings",
            checkpoint_no=2,
            description="String 1",
            standard="Operational",
            answer_type="choices",
            choices="Operational,Non Operational",
            position=2,
        )
        SiteChecklist.objects.create(site=other_site, template=other_inv, category="Inverters", position=1)

        self.template.category = "Inverters"
        self.template.save(update_fields=["category"])

        self.client.force_login(self.admin)
        edit_url = f"/manage/checklists/{self.template.pk}/edit/?site={self.site.pk}"
        page = self.client.get(edit_url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, f"Apply same changes to other Inverters checklists ({self.site.name})")
        self.assertContains(page, "Inverter 2 Daily")
        self.assertContains(page, "Inverter 3 Daily")
        self.assertNotContains(page, "Gamma Inverter 1")
        sync_html = page.content.decode().split("similar-sync-box", 1)[1].split("<!-- Standalone delete forms", 1)[0]
        self.assertNotIn("Trafo Check", sync_html)

        sc_self = SiteChecklist.objects.get(site=self.site, template=self.template)
        # 1. Save edit on self.template first (update cp_choice choices & standard), without ticking siblings yet
        self.client.post(edit_url, {
            "site": str(self.site.pk),
            "name": self.template.name,
            "category": self.template.category,
            "document_number": self.template.document_number,
            "company": self.template.company,
            "equipment_name": self.template.equipment_name,
            "active": "on",
            f"sc_position_{sc_self.pk}": str(sc_self.position),
            f"sc_category_{sc_self.pk}": sc_self.category,
            f"sc_active_{sc_self.pk}": "on",
            f"item_position_{self.cp_bool.pk}": "1",
            f"item_checkpoint_no_{self.cp_bool.pk}": "1",
            f"item_section_{self.cp_bool.pk}": "Main",
            f"item_description_{self.cp_bool.pk}": self.cp_bool.description,
            f"item_standard_{self.cp_bool.pk}": self.cp_bool.standard,
            f"item_method_{self.cp_bool.pk}": self.cp_bool.method,
            f"item_frequency_{self.cp_bool.pk}": self.cp_bool.frequency,
            f"item_answer_type_{self.cp_bool.pk}": "boolean",
            f"item_required_{self.cp_bool.pk}": "on",
            f"item_position_{self.cp_choice.pk}": "2",
            f"item_checkpoint_no_{self.cp_choice.pk}": "2",
            f"item_section_{self.cp_choice.pk}": "Strings",
            f"item_description_{self.cp_choice.pk}": self.cp_choice.description,
            f"item_standard_{self.cp_choice.pk}": "Operational / Spare",
            f"item_method_{self.cp_choice.pk}": "Visual",
            f"item_frequency_{self.cp_choice.pk}": "Daily",
            f"item_answer_type_{self.cp_choice.pk}": "choices",
            f"item_choices_{self.cp_choice.pk}": "Operational,Non Operational,Spare,Faulty",
            f"item_required_{self.cp_choice.pk}": "on",
            "submit_action": "save",
        })

        # 2. Below Save Changes, select ONLY inv2 and apply saved changes
        apply_resp = self.client.post(edit_url, {
            "site": str(self.site.pk),
            "submit_action": "apply_saved",
            "apply_similar_ids": [str(inv2.pk)],
        })
        self.assertRedirects(apply_resp, edit_url)

        inv2_cp2.refresh_from_db()
        inv3_cp2.refresh_from_db()
        other_inv_cp2.refresh_from_db()
        self.assertEqual(inv2_cp2.choices, "Operational,Non Operational,Spare,Faulty")
        self.assertEqual(inv2_cp2.standard, "Operational / Spare")
        # Untouched sibling & other site keep old values
        self.assertEqual(inv3_cp2.choices, "Operational,Non Operational")
        self.assertEqual(other_inv_cp2.choices, "Operational,Non Operational")

        # 3. Also test adding a checkpoint and saving & applying directly to inv3
        self.client.post(f"/manage/checklists/{self.template.pk}/items/add/", {
            "site": str(self.site.pk),
            "checkpoint_no": "3",
            "position": "3",
            "section": "Safety",
            "description": "Earthing Check",
            "standard": "Tight",
            "method": "Visual",
            "frequency": "Daily",
            "answer_type": "boolean",
            "required": "on",
        })
        self.client.post(edit_url, {
            "site": str(self.site.pk),
            "submit_action": "apply_saved",
            "apply_similar_ids": [str(inv3.pk)],
        })
        self.assertTrue(inv3.items.filter(checkpoint_no=3, description="Earthing Check").exists())
        inv3_cp1.refresh_from_db()
        self.assertEqual(inv3_cp1.description, "DC Switch")
        # Another site's inverter checklist stays unaffected
        self.assertFalse(other_inv.items.filter(description="Earthing Check").exists())

    def test_upload_checklist_creates_numbered_category_siblings_by_count(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        new_site = Site.objects.create(name="Delta Solar Park")
        csv_content = (
            "Section,Check point no.,Job Description,Standard,Method/Tool,Frequency\n"
            "Main,1,DC Switch Status,OK,Visual,Daily\n"
            "Strings,2,String 1 Status,Operational,SCADA,Daily\n"
        ).encode("utf-8")

        self.client.force_login(self.admin)
        get_page = self.client.get(f"/manage/checklists/?site={new_site.pk}")
        self.assertEqual(get_page.status_code, 200)
        self.assertContains(get_page, "Only 1 checklist")
        self.assertContains(get_page, "Multiple siblings (count):")

        # Upload with sibling_count = 3 -> creates Inverter 1, Inverter 2, Inverter 3 on new_site
        resp = self.client.post("/manage/checklists/", {
            "site_filter": str(new_site.pk),
            "template_name": "Inverter",
            "category": "Inverters",
            "sibling_count": "3",
            "assign_to_sites": [str(new_site.pk)],
            "file": SimpleUploadedFile("inverter_daily.csv", csv_content, content_type="text/csv"),
        })
        self.assertRedirects(resp, f"/manage/checklists/?site={new_site.pk}")

        created = list(
            ChecklistTemplate.objects.filter(name__in=["Inverter 1", "Inverter 2", "Inverter 3"]).order_by("name")
        )
        self.assertEqual([t.name for t in created], ["Inverter 1", "Inverter 2", "Inverter 3"])
        for idx, tmpl in enumerate(created, start=1):
            self.assertEqual(tmpl.resolved_category(), "Inverters")
            self.assertEqual(tmpl.items.count(), 2)
            sc = SiteChecklist.objects.get(site=new_site, template=tmpl)
            self.assertEqual(sc.position, idx)

        # Editing Inverter 1 immediately lists Inverter 2 & Inverter 3 below Save Changes
        edit_resp = self.client.get(f"/manage/checklists/{created[0].pk}/edit/?site={new_site.pk}")
        self.assertEqual(edit_resp.status_code, 200)
        self.assertContains(edit_resp, "Inverter 2")
        self.assertContains(edit_resp, "Inverter 3")

    def test_filled_by_box_on_last_checklist_and_dgpr_saves_and_displays(self):
        from datetime import datetime
        from unittest.mock import patch
        from dgpr.models import DgprDailyRecord, DgprInverter

        DgprInverter.objects.create(
            site=self.site, sr_no=1, name="Inverter 1", inverter_capacity_kw=320, total_modules=500, module_wp_kw=0.55
        )
        second_tmpl = ChecklistTemplate.objects.create(name="Gamma Second", version=1)
        cp_sec = ChecklistItem.objects.create(
            template=second_tmpl, checkpoint_no=1, description="Door check", answer_type="boolean", position=1
        )
        SiteChecklist.objects.create(site=self.site, template=second_tmpl, position=2)

        now_dt = timezone.make_aware(datetime(2026, 11, 30, 10, 30))
        self.client.force_login(self.operator)
        with patch("django.utils.timezone.localtime", return_value=now_dt), patch(
            "django.utils.timezone.localdate", return_value=date(2026, 11, 30)
        ):
            # Submit 1st checklist with default name
            self.client.post(f"/checklist/?template_id={self.template.pk}", {
                "template_id": str(self.template.pk),
                f"item_{self.cp_bool.pk}": "YES",
                f"item_{self.cp_choice.pk}": "Operational",
            })
            self.client.post("/checklist/finalize/", {
                "template_id": str(self.template.pk),
                "confirm_lockin": "yes",
                "filled_by": "op_u",
            })

            # Submit 2nd (last) checklist & enter colleague name + apply to all day
            self.client.post(f"/checklist/?template_id={second_tmpl.pk}", {
                "template_id": str(second_tmpl.pk),
                f"item_{cp_sec.pk}": "YES",
            })
            lockin_get = self.client.get(f"/checklist/finalize/?template_id={second_tmpl.pk}")
            self.assertContains(lockin_get, "Filled by (Site Incharge / Operator Name)")
            self.assertContains(lockin_get, 'name="apply_filled_by_all_day"')

            self.client.post("/checklist/finalize/", {
                "template_id": str(second_tmpl.pk),
                "confirm_lockin": "yes",
                "filled_by": "Ramesh Kumar (Relief)",
                "apply_filled_by_all_day": "yes",
            })

            sub1 = Submission.objects.get(site=self.site, template=self.template, checklist_date=date(2026, 11, 30))
            sub2 = Submission.objects.get(site=self.site, template=second_tmpl, checklist_date=date(2026, 11, 30))
            self.assertEqual(sub1.signer_name, "Ramesh Kumar (Relief)")
            self.assertEqual(sub2.signer_name, "Ramesh Kumar (Relief)")
            self.assertTrue(sub1.is_on_time)
            self.assertTrue(sub2.is_on_time)

            # DGPR filing also includes Filled by box pre-filled & saved on DgprDailyRecord
            dgpr_get = self.client.get(f"/dgpr/?site={self.site.pk}&month=2026-11&tab=filing&date=2026-11-30")
            self.assertContains(dgpr_get, "Filled by (Operator / Incharge Name)")
            self.client.post("/dgpr/daily/save/", {
                "site": str(self.site.pk),
                "month": "2026-11",
                "date": "2026-11-30",
                "irradiation": "5.2",
                "net_billed": "1400",
                "filled_by": "Suresh Site Incharge",
                f"inv_{DgprInverter.objects.get(site=self.site).pk}": "1450",
            })
            rec = DgprDailyRecord.objects.get(site=self.site, date=date(2026, 11, 30))
            self.assertEqual(rec.filled_by, "Suresh Site Incharge")
            self.assertTrue(rec.is_on_time)

        # Admin sees Filled by names in Dashboard, History, and DGPR
        self.client.force_login(self.admin)
        with patch("django.utils.timezone.localtime", return_value=now_dt), patch(
            "django.utils.timezone.localdate", return_value=date(2026, 11, 30)
        ):
            dash = self.client.get("/")
            self.assertContains(dash, "Ramesh Kumar (Relief)")
            hist = self.client.get("/history/")
            self.assertContains(hist, "Ramesh Kumar (Relief)")
            dgpr_adm = self.client.get(f"/dgpr/?site={self.site.pk}&month=2026-11&tab=filing&date=2026-11-30")
            self.assertContains(dgpr_adm, "Suresh Site Incharge")

    def test_monthly_rewards_settings_user_tab_calendar_gift_and_admin_manage_rewards(self):
        from datetime import datetime
        from unittest.mock import patch
        from checklist.models import ChecklistItem, ChecklistTemplate, MonthlyRewardRecord, SiteChecklist
        from dgpr.models import DgprDailyRecord, DgprInverter

        DgprInverter.objects.create(
            site=self.site, sr_no=1, name="Inverter 1", inverter_capacity_kw=320, total_modules=500, module_wp_kw=0.55
        )
        # Add a 2nd active checklist so site daily max = 2 checklists + 1 DGPR = 3 pts/day
        template_2 = ChecklistTemplate.objects.create(
            name="Transformer Daily",
            category="Transformer",
            version=1,
            active=True,
        )
        ChecklistItem.objects.create(
            template=template_2,
            checkpoint_no=1,
            description="Oil level OK",
            answer_type="boolean",
            position=1,
        )
        SiteChecklist.objects.create(site=self.site, template=template_2, position=2)

        # 1. Admin configures checklist-wise points & monthly % target in Settings tab
        self.client.force_login(self.admin)
        settings_resp = self.client.post("/admin-settings/", {
            "save_rewards": "1",
            "reward_enabled": "on",
            "points_per_checklist": "1",
            "points_per_dgpr": "1",
            "reward_required_pct": "90",
            "silver_reward_name": "Solar Champion Gift",
        })
        self.assertRedirects(settings_resp, "/admin-settings/")
        gs = GlobalSettings.get_solo()
        self.assertEqual(gs.points_per_checklist, 1)
        self.assertEqual(gs.points_per_dgpr, 1)
        self.assertEqual(gs.reward_required_pct, 90)
        self.assertEqual(gs.gold_points, 0)
        self.assertEqual(gs.gold_reward_name, "")

        # 2. Simulate Days 1, 2 (both full: 3/3 -> 6/6) and Day 3 (missed DGPR -> 8/9)
        for day_num in (1, 2, 3):
            dt_on_time = timezone.make_aware(datetime(2026, 11, day_num, 11, 0))
            d_val = date(2026, 11, day_num)
            for tpl in (self.template, template_2):
                s = Submission.objects.create(
                    site=self.site,
                    template=tpl,
                    submitted_by=self.operator,
                    checklist_date=d_val,
                    submitted_at=dt_on_time,
                    signer_name="Vikram Lead",
                    is_on_time=True,
                )
                if tpl == self.template:
                    Answer.objects.create(submission=s, item=self.cp_bool, value="YES")
            if day_num in (1, 2):
                DgprDailyRecord.objects.create(
                    site=self.site,
                    date=d_val,
                    irradiation=5.1,
                    net_billed=1200,
                    filled_by="Vikram Lead",
                    is_on_time=True,
                    filed_at=dt_on_time,
                    updated_by=self.operator,
                )

        # Verify MTD running ratio after Day 1 = (3/3), Day 2 = (6/6), Day 3 = (8/9)
        self.client.force_login(self.operator)
        for day_num, expected_ratio in ((1, "(3/3)"), (2, "(6/6)"), (3, "(8/9)")):
            day_now = timezone.make_aware(datetime(2026, 11, day_num, 14, 0))
            with patch("django.utils.timezone.localtime", return_value=day_now), patch(
                "django.utils.timezone.localdate", return_value=date(2026, 11, day_num)
            ):
                r_chk = self.client.get(f"/?cal_month=2026-11")
                self.assertEqual(r_chk.status_code, 200)
                self.assertIn(expected_ratio, r_chk.content.decode())

        # Day 3 missed-date backfill attempt (is_on_time=False on DGPR) -> still 0 pts (remains 8/9)
        backfill_time = timezone.make_aware(datetime(2026, 11, 4, 12, 0))
        DgprDailyRecord.objects.create(
            site=self.site,
            date=date(2026, 11, 3),
            irradiation=4.9,
            net_billed=1100,
            filled_by="Backfill Helper",
            is_on_time=False,
            filed_at=backfill_time,
            updated_by=self.operator,
        )

        # At 90% of Nov (30 * 3 = 90 -> 81 pts required), 8/9 is In Progress (not yet eligible)
        now_day3 = timezone.make_aware(datetime(2026, 11, 3, 18, 0))
        with patch("django.utils.timezone.localtime", return_value=now_day3), patch(
            "django.utils.timezone.localdate", return_value=date(2026, 11, 3)
        ):
            rew_inprog = self.client.get("/rewards/?reward_month=2026-11")
            self.assertEqual(rew_inprog.status_code, 200)
            rew_inprog_html = rew_inprog.content.decode()
            self.assertIn("(8/9)", rew_inprog_html)
            self.assertIn("88.9%", rew_inprog_html)
            self.assertIn("81", rew_inprog_html)
            self.assertIn("Backfill Helper", rew_inprog_html)
            self.assertIn("Late / Backfill", rew_inprog_html)

        # Lower threshold to 8% (ceil(90 * 8 / 100) = 8 pts) to verify full Eligibility + Grant flow
        self.client.force_login(self.admin)
        self.client.post("/admin-settings/", {
            "save_rewards": "1",
            "reward_enabled": "on",
            "points_per_checklist": "1",
            "points_per_dgpr": "1",
            "reward_required_pct": "8",
            "silver_reward_name": "Solar Champion Gift",
        })

        self.client.force_login(self.operator)
        with patch("django.utils.timezone.localtime", return_value=now_day3), patch(
            "django.utils.timezone.localdate", return_value=date(2026, 11, 3)
        ):
            cal_resp = self.client.get("/?cal_month=2026-11")
            self.assertEqual(cal_resp.status_code, 200)
            cal_html = cal_resp.content.decode()
            self.assertLess(cal_html.index('href="/rewards/"'), cal_html.index('href="/history/"'))
            self.assertNotIn("Shift &amp; Checklists", cal_html)
            self.assertIn("shift-reward-card", cal_html)
            self.assertIn("Solar Champion Gift", cal_html)
            self.assertIn("(8/9)", cal_html)
            self.assertIn("Eligible!", cal_html)

            rew_resp = self.client.get("/rewards/?reward_month=2026-11")
            self.assertEqual(rew_resp.status_code, 200)
            rew_html = rew_resp.content.decode()
            self.assertIn("SHIFT CALENDAR", rew_html)
            self.assertIn("shift-reward-card", rew_html)
            self.assertIn("Solar Champion Gift", rew_html)
            self.assertIn("(8/9)", rew_html)
            self.assertIn("Vikram Lead", rew_html)

        # Admin inspects Users -> Manage rewards and marks reward given
        self.client.force_login(self.admin)
        with patch("django.utils.timezone.localtime", return_value=now_day3), patch(
            "django.utils.timezone.localdate", return_value=date(2026, 11, 3)
        ):
            users_resp = self.client.get("/manage/users/?reward_month=2026-11")
            self.assertEqual(users_resp.status_code, 200)
            self.assertContains(users_resp, "Manage rewards · November 2026")
            self.assertContains(users_resp, "(8/9)")
            self.assertContains(users_resp, "Vikram Lead")
            self.assertContains(users_resp, "🎁 Eligible")
            self.assertContains(users_resp, "Solar Champion Gift")

            toggle_resp = self.client.post("/manage/users/rewards/toggle/", {
                "site_id": str(self.site.pk),
                "reward_month": "2026-11",
                "action": "give",
                "note": "Dispatched Amazon Voucher",
            })
            self.assertRedirects(
                toggle_resp, "/manage/users/?reward_month=2026-11#manage-rewards", fetch_redirect_response=False
            )
            rec = MonthlyRewardRecord.objects.get(site=self.site, year=2026, month=11)
            self.assertTrue(rec.reward_given)
            self.assertEqual(rec.reward_tier, "Eligible")
            self.assertEqual(rec.reward_label, "Solar Champion Gift")
            self.assertEqual(rec.note, "Dispatched Amazon Voucher")


class NavAndFloatPrecisionTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username="navadmin", password="secret", is_staff=True, is_superuser=True
        )

    def test_analytics_top_nav_and_map_dc_capacity_mwp_labels(self):
        self.client.force_login(self.admin)
        resp = self.client.get("/admin-settings/")
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()

        # Analytics is a top-level pill next to Operations, removed from Monitoring dropdown
        mon_start = html.index("Monitoring")
        ops_start = html.index("Operations")
        analytics_pos = html.index('class="reui-nav-trigger" href="/analytics/"')
        admin_start = html.index("Administration")
        self.assertNotIn('href="/analytics/"', html[mon_start:ops_start])
        self.assertGreater(analytics_pos, ops_start)
        self.assertLess(analytics_pos, admin_start)

        # Theme toggle replaces role chip in account header and syncs om-site-theme
        self.assertIn('data-site-theme-toggle', html)
        self.assertIn('om-site-theme', html)
        self.assertIn('app.css?v=47', html)
        self.assertIn('theme-transition', html)

        # Map settings uses DC Capacity (MWp) instead of Generation (MWh)
        self.assertIn("DC Capacity (MWp)", html)
        self.assertNotIn("Generation (MWh)", html)

        # Adding a map site reports MWp in flash message and /api/map-sites/
        post_resp = self.client.post("/admin-settings/", {
            "save_map_site": "1",
            "name": "Bikaner Solar",
            "state": "Rajasthan",
            "latitude": "28.0229",
            "longitude": "73.3119",
            "generation_mwh": "50.5",
        }, follow=True)
        self.assertEqual(post_resp.status_code, 200)
        self.assertContains(post_resp, "50.5 MWp")
        api_resp = self.client.get("/api/map-sites/")
        self.assertEqual(api_resp.status_code, 200)
        self.assertContains(api_resp, "50.5 MWp DC Capacity")

    def test_workbook_import_strips_ieee754_float_tails(self):
        import io
        from openpyxl import Workbook
        from django.core.files.uploadedfile import SimpleUploadedFile
        from checklist.services.workbook_import import _cell_text, import_uploaded_excel

        # Direct IEEE-754 binary64 arithmetic artifacts like Excel 28 * 0.55 and 56 * 0.55
        self.assertEqual(_cell_text(28 * 0.55), "15.4")
        self.assertEqual(_cell_text(56 * 0.55), "30.8")
        self.assertEqual(_cell_text(0.55), "0.55")
        self.assertEqual(
            _cell_text("Connected Capacity in Kw: 15.400000000000002"),
            "Connected Capacity in Kw: 15.4",
        )

        wb = Workbook()
        ws = wb.active
        ws.title = "PV Checklist"
        ws.append(["String", "Total Modules", "Module Wp", "Connected Capacity in Kw", "Status Check"])
        ws.append(["PV1", 28, 0.55, 28 * 0.55, ""])
        ws.append(["PV2", 56, 0.55, 56 * 0.55, ""])

        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        uploaded = SimpleUploadedFile(
            "pv_strings.xlsx",
            buf.read(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        tpl, count = import_uploaded_excel(uploaded, template_name="PV String Float Test")
        self.assertEqual(count, 2)
        stds = list(tpl.items.order_by("checkpoint_no").values_list("standard", flat=True))
        self.assertEqual(stds[0], "Total Modules: 28 | Module Wp: 0.55 | Connected Capacity in Kw: 15.4")
        self.assertEqual(stds[1], "Total Modules: 56 | Module Wp: 0.55 | Connected Capacity in Kw: 30.8")


class SiteInchargeAndRankingTests(TestCase):
    PNG_1X1 = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
        b"\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82"
    )

    def setUp(self):
        self.admin = User.objects.create_user(
            username="rankadmin", password="secret", is_staff=True, is_superuser=True
        )
        GlobalSettings.objects.update_or_create(pk=1, defaults={"deadline": time(23, 59), "reward_enabled": True})
        self.site_a = Site.objects.create(name="Dhansa Solar")
        self.site_b = Site.objects.create(name="Auchandi Solar")
        self.op_a = User.objects.create_user(username="op_dhansa", password="secret")
        self.op_b = User.objects.create_user(username="op_auchandi", password="secret")
        UserSite.objects.create(user=self.op_a, site=self.site_a)
        UserSite.objects.create(user=self.op_b, site=self.site_b)

        self.tmpl_a1 = ChecklistTemplate.objects.create(name="Inv 1", version=1)
        ChecklistItem.objects.create(
            template=self.tmpl_a1, checkpoint_no=1, description="Check", answer_type="boolean", position=1
        )
        self.tmpl_a2 = ChecklistTemplate.objects.create(name="Inv 2", version=1)
        ChecklistItem.objects.create(
            template=self.tmpl_a2, checkpoint_no=1, description="Check", answer_type="boolean", position=1
        )
        SiteChecklist.objects.create(site=self.site_a, template=self.tmpl_a1, position=0, active=True)
        SiteChecklist.objects.create(site=self.site_a, template=self.tmpl_a2, position=1, active=True)
        SiteChecklist.objects.create(site=self.site_b, template=self.tmpl_a1, position=0, active=True)

    def test_admin_settings_assigns_incharges_with_photos_and_renders_avatars_and_rankings(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from .models import SiteIncharge

        self.client.force_login(self.admin)

        # Reject invalid non-image upload
        bad_file = SimpleUploadedFile("bad.txt", b"not-an-image", content_type="text/plain")
        bad_resp = self.client.post("/admin-settings/", {
            "add_incharge": "1",
            "site": str(self.site_a.pk),
            "name": "Bad Upload",
            "photo": bad_file,
        }, follow=True)
        self.assertContains(bad_resp, "valid PNG, JPEG, WebP, or GIF")
        self.assertFalse(SiteIncharge.objects.filter(name="Bad Upload").exists())

        # Assign 2 users to Dhansa (multi-user) and 1 user to Auchandi (single user)
        for site_obj, nm, desc in [
            (self.site_a, "Ramesh Kumar", "Shift Lead · Block A"),
            (self.site_a, "Suresh Yadav", ""),
            (self.site_b, "Anil Sharma", "Single Incharge"),
        ]:
            img = SimpleUploadedFile(f"{nm}.png", self.PNG_1X1, content_type="image/png")
            r = self.client.post("/admin-settings/", {
                "add_incharge": "1",
                "site": str(site_obj.pk),
                "name": nm,
                "site_description": desc,
                "photo": img,
            }, follow=True)
            self.assertEqual(r.status_code, 200)

        self.assertEqual(SiteIncharge.objects.filter(site=self.site_a).count(), 2)
        self.assertEqual(SiteIncharge.objects.filter(site=self.site_b).count(), 1)
        ramesh = SiteIncharge.objects.get(site=self.site_a, name="Ramesh Kumar")
        self.assertTrue(ramesh.photo_data_uri.startswith("data:image/png;base64,"))
        self.assertEqual(ramesh.site_description, "Shift Lead · Block A")

        # Operator A (multi-user site) sees picker on lock-in, Operator B (single-user) sees auto-selected card
        today = timezone.localdate()
        self.client.force_login(self.op_a)
        item_a1 = self.tmpl_a1.items.first()
        post_draft_a = self.client.post(f"/checklist/?template_id={self.tmpl_a1.pk}", {
            "template_id": str(self.tmpl_a1.pk),
            f"item_{item_a1.id}": "YES",
            "remarks": "All good",
        })
        self.assertEqual(post_draft_a.status_code, 200)
        lock_a = self.client.get(f"/checklist/finalize/?template_id={self.tmpl_a1.pk}")
        self.assertEqual(lock_a.status_code, 200)
        self.assertContains(lock_a, "data-incharge-picker")
        self.assertContains(lock_a, "Suresh Yadav")

        # Operator A submits checklist as Ramesh Kumar via picker
        fin_a1 = self.client.post("/checklist/finalize/", {
            "template_id": str(self.tmpl_a1.pk),
            "checklist_date": today.isoformat(),
            "filled_by": "Ramesh Kumar",
            "confirm_lockin": "yes",
        })
        self.assertEqual(fin_a1.status_code, 302)

        # Operator A submits second checklist as Ramesh Kumar (2 pts total)
        item_a2 = self.tmpl_a2.items.first()
        self.client.post(f"/checklist/?template_id={self.tmpl_a2.pk}", {
            "template_id": str(self.tmpl_a2.pk),
            f"item_{item_a2.id}": "YES",
        })
        self.client.post("/checklist/finalize/", {
            "template_id": str(self.tmpl_a2.pk),
            "checklist_date": today.isoformat(),
            "filled_by": "Ramesh Kumar",
            "confirm_lockin": "yes",
        })

        # Operator B (single-user site) sees auto-selected card and submits (1 pt)
        self.client.force_login(self.op_b)
        self.client.post(f"/checklist/?template_id={self.tmpl_a1.pk}", {
            "template_id": str(self.tmpl_a1.pk),
            f"item_{item_a1.id}": "YES",
        })
        lock_b = self.client.get(f"/checklist/finalize/?template_id={self.tmpl_a1.pk}")
        self.assertEqual(lock_b.status_code, 200)
        self.assertContains(lock_b, "incharge-single-card")
        self.assertContains(lock_b, "Anil Sharma")
        self.client.post("/checklist/finalize/", {
            "template_id": str(self.tmpl_a1.pk),
            "checklist_date": today.isoformat(),
            "filled_by": "Anil Sharma",
            "confirm_lockin": "yes",
        })

        # Admin Dashboard shows avatar in Site Status + Ranking below Site Status (only on status tab)
        self.client.force_login(self.admin)
        admin_dash = self.client.get("/")
        self.assertEqual(admin_dash.status_code, 200)
        admin_html = admin_dash.content.decode()
        self.assertIn("incharge-avatar sm", admin_html)
        self.assertIn("data:image/png;base64,", admin_html)
        self.assertIn("id=\"points-ranking\"", admin_html)
        self.assertGreater(admin_html.index('id="points-ranking"'), admin_html.index("Assigned user"))
        self.assertIn("leader-gold-star", admin_html)

        review_tab = self.client.get("/?tab=review")
        self.assertNotContains(review_tab, 'id="points-ranking"')

        # User Dashboard and User Rewards both show all-sites ranking with Gold Star for leader
        # User Dashboard and User Rewards both show all-sites ranking with Gold Star for leader
        self.client.force_login(self.op_b)
        for url in ("/", "/rewards/"):
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200)
            body = resp.content.decode()
            self.assertIn('id="points-ranking"', body)
            rank_html = body[body.index('id="points-ranking"'):]
            self.assertIn("Ramesh Kumar", rank_html)
            self.assertIn("Suresh Yadav", rank_html)
            self.assertIn("Anil Sharma", rank_html)
            self.assertIn("leader-gold-star", rank_html)
            self.assertIn("data:image/png;base64,", rank_html)
            self.assertLess(rank_html.index("Ramesh Kumar"), rank_html.index("Anil Sharma"))
            self.assertLess(rank_html.index("Anil Sharma"), rank_html.index("Suresh Yadav"))

        # User header strips leading TALF prefix and shows uploaded avatar across all user pages
        talf_user = User.objects.create_user(
            username="talf_spm",
            password="secret",
            first_name="TALF",
            last_name="Narmadapuram SPM",
        )
        site_spm = Site.objects.create(name="Narmadapuram SPM")
        UserSite.objects.create(user=talf_user, site=site_spm)
        img_spm = SimpleUploadedFile("spm.png", self.PNG_1X1, content_type="image/png")
        self.client.force_login(self.admin)
        self.client.post("/admin-settings/", {
            "add_incharge": "1",
            "site": str(site_spm.pk),
            "name": "Vikram Lead",
            "photo": img_spm,
        })
        self.client.force_login(talf_user)
        for u_url in ("/", "/rewards/", "/history/"):
            u_resp = self.client.get(u_url)
            self.assertEqual(u_resp.status_code, 200)
            u_html = u_resp.content.decode()
            acct_section = u_html[u_html.index('class="account"'):u_html.index("</header>")]
            self.assertNotIn("TALF Narmadapuram SPM", acct_section)
            self.assertIn("Narmadapuram SPM", acct_section)
            self.assertIn("header-user-avatar", acct_section)
            self.assertIn("data:image/png;base64,", acct_section)


class SessionSecurityAndNavigationTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username="secadmin", password="secret", is_staff=True, is_superuser=True
        )
        self.site = Site.objects.create(name="Sec Solar")
        self.op = User.objects.create_user(username="secop", password="secret")
        UserSite.objects.create(user=self.op, site=self.site)

    def test_authenticated_user_cannot_view_login_and_no_store_headers_set(self):
        for acct in (self.admin, self.op):
            self.client.force_login(acct)
            resp = self.client.get("/login/")
            self.assertRedirects(resp, "/", fetch_redirect_response=False)

            dash = self.client.get("/")
            self.assertEqual(dash.status_code, 200)
            self.assertIn("no-store", dash.get("Cache-Control", ""))

    def test_login_ignores_next_deep_link_and_lands_on_dashboard(self):
        next_get = self.client.get("/login/?next=/manage/users/")
        self.assertRedirects(next_get, "/login/", fetch_redirect_response=False)

        login_page = self.client.get("/login/")
        self.assertEqual(login_page.status_code, 200)
        self.assertIn("no-store", login_page.get("Cache-Control", ""))
        self.assertNotIn('name="next"', login_page.content.decode())

        post_resp = self.client.post("/login/?next=/manage/users/", {
            "username": "secadmin",
            "password": "secret",
        })
        self.assertRedirects(post_resp, "/", fetch_redirect_response=False)

    def test_idle_timeout_logs_out_after_fifteen_minutes(self):
        import time as py_time

        for acct, target_url in ((self.admin, "/manage/users/"), (self.op, "/rewards/")):
            self.client.force_login(acct)
            self.assertEqual(self.client.get(target_url).status_code, 200)

            # 6 minutes idle stays authenticated
            sess = self.client.session
            sess["_last_activity_ts"] = py_time.time() - 360
            sess.save()
            still_ok = self.client.get(target_url)
            self.assertEqual(still_ok.status_code, 200)

            # > 15 minutes idle logs out and redirects to /login/
            sess = self.client.session
            sess["_last_activity_ts"] = py_time.time() - 905
            sess.save()
            expired_resp = self.client.get(target_url)
            self.assertRedirects(expired_resp, "/login/", fetch_redirect_response=False)
            self.assertFalse(expired_resp.wsgi_request.user.is_authenticated)

    def test_fmt_power_kpi_converts_above_five_digits_to_mw(self):
        from checklist.templatetags.checklist_tags import fmt_power_kpi

        self.assertEqual(fmt_power_kpi(14840.0, "kWp,1"), "14840.0 kWp")
        self.assertEqual(fmt_power_kpi(125430.5, "kWh,1"), "125430.5 kWh")
        self.assertEqual(fmt_power_kpi(99999999.0, "kW,0"), "99999999 kW")
        self.assertEqual(fmt_power_kpi(100000000.0, "kW,1"), "100000.000 MW")
        self.assertEqual(fmt_power_kpi(125430500.0, "kWh,1"), "125430.500 MWh")
        self.assertEqual(fmt_power_kpi(105500000.0, "kWp,1"), "105500.000 MWp")


class AdminShiftCalendarTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username="caladmin", password="secret", is_staff=True, is_superuser=True
        )
        GlobalSettings.objects.update_or_create(pk=1, defaults={"deadline": time(23, 59), "reward_enabled": True})
        self.site_a = Site.objects.create(name="Cal Dhansa")
        self.site_b = Site.objects.create(name="Cal Auchandi")
        self.op_a = User.objects.create_user(username="calop_a", password="secret")
        UserSite.objects.create(user=self.op_a, site=self.site_a)

        self.tmpl_1 = ChecklistTemplate.objects.create(name="Inv 1", version=1)
        ChecklistItem.objects.create(
            template=self.tmpl_1, checkpoint_no=1, description="Check", answer_type="boolean", position=1
        )
        self.tmpl_2 = ChecklistTemplate.objects.create(name="Trafo 1", version=1)
        ChecklistItem.objects.create(
            template=self.tmpl_2, checkpoint_no=1, description="Check", answer_type="boolean", position=1
        )
        SiteChecklist.objects.create(site=self.site_a, template=self.tmpl_1, position=0, active=True)
        SiteChecklist.objects.create(site=self.site_a, template=self.tmpl_2, position=1, active=True)
        SiteChecklist.objects.create(site=self.site_b, template=self.tmpl_1, position=0, active=True)

        from .models import SiteIncharge
        SiteIncharge.objects.create(site=self.site_a, name="Ramesh Kumar", site_description="Shift Lead")
        SiteIncharge.objects.create(site=self.site_a, name="Suresh Yadav")

    def test_admin_calendar_fleet_mode_site_filter_incharges_and_day_drilldown(self):
        today = timezone.localdate()
        Submission.objects.create(
            site=self.site_a,
            template=self.tmpl_1,
            submitted_by=self.op_a,
            checklist_date=today,
            submitted_at=timezone.now(),
            signer_name="Ramesh Kumar",
            is_on_time=True,
        )

        self.client.force_login(self.admin)

        # 1. Default All Sites Combined heatmap mode
        fleet_resp = self.client.get("/")
        self.assertEqual(fleet_resp.status_code, 200)
        fleet_html = fleet_resp.content.decode()
        self.assertIn('id="admin-shift-calendar"', fleet_html)
        self.assertIn("HEATMAP", fleet_html)
        self.assertNotIn("FLEET HEATMAP", fleet_html)
        self.assertIn("SITE INCHARGE", fleet_html)
        self.assertIn("Ramesh Kumar", fleet_html)
        self.assertIn("data-cal-yr-input", fleet_html)
        self.assertIn("All Sites Combined (2)", fleet_html)
        self.assertNotIn('id="cal-day-detail"', fleet_html)
        self.assertNotIn("DAY DRILL-DOWN", fleet_html)

        # Blank signer_name (user ID fallback) and inactive SiteIncharge should NOT appear in SITE INCHARGE
        Submission.objects.create(
            site=self.site_a,
            template=self.tmpl_2,
            submitted_by=self.op_a,
            checklist_date=today,
            submitted_at=timezone.now(),
            signer_name="",
            is_on_time=True,
        )
        SiteIncharge.objects.create(site=self.site_a, name="Inactive Person", active=False)
        Submission.objects.create(
            site=self.site_a,
            template=self.tmpl_1,
            submitted_by=self.op_a,
            checklist_date=today - timedelta(days=1) if today.day > 1 else today,
            submitted_at=timezone.now(),
            signer_name="Inactive Person",
            is_on_time=True,
        )

        # 2. Filter by Site A -> shows checklist filler (Ramesh Kumar), not unassigned Suresh Yadav, not blank/inactive
        site_resp = self.client.get(f"/?cal_site={self.site_a.pk}&cal_date={today.isoformat()}")
        self.assertEqual(site_resp.status_code, 200)
        site_html = site_resp.content.decode()
        cal_section = site_html[site_html.index('id="admin-shift-calendar"'):]
        incharge_block = cal_section[cal_section.index('class="admin-cal-incharges"'):cal_section.index('class="shift-cal-head"')]
        self.assertIn("Ramesh Kumar", incharge_block)
        self.assertNotIn("Suresh Yadav", incharge_block)
        self.assertNotIn("Inactive Person", incharge_block)
        self.assertNotIn(self.op_a.username, incharge_block)
        self.assertIn("SITE REWARD", cal_section)
        self.assertIn("data-cal-month-picker", cal_section)

    def test_upload_popup_modal_renders_on_checklist_and_dpgr_uploads(self):
        self.client.force_login(self.admin)
        # 1. Checklist upload with invalid extension triggers Upload Failed popup modal
        bad_file = SimpleUploadedFile("bad.txt", b"not-a-spreadsheet", content_type="text/plain")
        resp = self.client.post(
            reverse("manage-checklists"),
            {"template_name": "Bad Upload", "file": bad_file},
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertIn("data-upload-popup", html)
        self.assertIn("Upload Failed", html)

        # 2. DPGR import without file triggers Upload Failed popup modal
        dpgr_resp = self.client.post(
            reverse("dgpr:import-excel"),
            {"site": self.site_a.pk, "month": "2026-12", "from_tab": "upload"},
            follow=True,
        )
        self.assertEqual(dpgr_resp.status_code, 200)
        dpgr_html = dpgr_resp.content.decode()
        self.assertIn("data-upload-popup", dpgr_html)
        self.assertIn("Upload Failed", dpgr_html)
        self.assertIn("Please select an Excel or CSV file.", dpgr_html)

    def test_percentage_leaderboard_includes_previous_days_and_dpgr_upload_history(self):
        from dgpr.models import DgprInverter, DgprUploadLog
        from .services.rewards import evaluate_fleet_user_rankings

        # Site A has 2 checklists (tmpl_1, tmpl_2) + 1 DPGR inverter -> 3 items/day
        DgprInverter.objects.create(
            site=self.site_a, name="INV-1", inverter_capacity_kw=500, total_modules=100, is_active=True
        )
        # Site B has only 1 checklist (tmpl_1) and no DPGR -> 1 item/day
        site_b = Site.objects.create(name="Beta Mini Solar")
        SiteChecklist.objects.create(site=site_b, template=self.tmpl_1, position=1, active=True)
        op_b = User.objects.create_user(username="op_beta", password="pass")
        UserSite.objects.create(user=op_b, site=site_b)
        SiteIncharge.objects.create(site=site_b, name="Vikram Singh", active=True)

        # Simulate site made online on Dec 3 with backfilled Dec 1 & Dec 2 entries (submitted today, is_on_time=False)
        today_ref = date(2026, 12, 3)
        for day_num in (1, 2, 3):
            d = date(2026, 12, day_num)
            # Beta Mini completes 1/1 every day -> 3/3 = 100.0%
            Submission.objects.create(
                site=site_b,
                template=self.tmpl_1,
                submitted_by=op_b,
                checklist_date=d,
                submitted_at=timezone.now(),
                signer_name="Vikram Singh",
                is_on_time=(day_num == 3),
            )
            # Site A completes 2/3 per day -> 6/9 = 66.7% (more raw items than Beta's 3, but lower %)
            Submission.objects.create(
                site=self.site_a,
                template=self.tmpl_1,
                submitted_by=self.op_a,
                checklist_date=d,
                submitted_at=timezone.now(),
                signer_name="Ramesh Kumar",
                is_on_time=(day_num == 3),
            )
            Submission.objects.create(
                site=self.site_a,
                template=self.tmpl_2,
                submitted_by=self.op_a,
                checklist_date=d,
                submitted_at=timezone.now(),
                signer_name="Ramesh Kumar",
                is_on_time=(day_num == 3),
            )

        res = evaluate_fleet_user_rankings(2026, 12, today=today_ref)
        by_name = {r["name"]: r for r in res["rankings"]}
        self.assertEqual(by_name["Vikram Singh"]["completion_pct"], 100.0)
        self.assertEqual(by_name["Vikram Singh"]["completed_items"], 3)
        self.assertEqual(by_name["Vikram Singh"]["possible_items"], 3)
        self.assertTrue(by_name["Vikram Singh"]["is_leader"])

        self.assertEqual(by_name["Ramesh Kumar"]["completion_pct"], 66.7)
        self.assertEqual(by_name["Ramesh Kumar"]["completed_items"], 6)
        self.assertEqual(by_name["Ramesh Kumar"]["possible_items"], 9)
        self.assertFalse(by_name["Ramesh Kumar"]["is_leader"])

        # DPGR upload history renders recorded uploads on tab=upload
        DgprUploadLog.objects.create(
            site=self.site_a,
            uploaded_by=self.admin,
            file_name="dec_dpgr.xlsx",
            file_size_kb=42,
            target_month="2026-12",
            inverters_count=1,
            days_count=9,
            status=DgprUploadLog.STATUS_SUCCESS,
            notes="Imported 1 inverter(s) and 9 day(s)",
        )
        self.client.force_login(self.admin)
        up_resp = self.client.get(f"{reverse('dgpr:dashboard')}?site={self.site_a.pk}&tab=upload")
        self.assertEqual(up_resp.status_code, 200)
        up_html = up_resp.content.decode()
        self.assertIn('id="dpgr-upload-history"', up_html)
        self.assertIn("dec_dpgr.xlsx", up_html)
        self.assertIn("2026-12", up_html)

    def test_stakeholder_role_settings_site_scoping_cea_impact_and_access_isolation(self):
        from dgpr.models import DgprDailyRecord, DgprInverter, DgprInverterGeneration, DgprSiteSetting
        from .models import StakeholderAccount

        # Create investor/stakeholder account via Admin Settings assigned strictly to self.site_a (not self.site_b)
        self.client.force_login(self.admin)
        settings_resp = self.client.post(
            reverse("admin-settings"),
            {
                "add_stakeholder": "1",
                "username": "partner_alpha",
                "display_name": "Alpha Solar Holdings",
                "password": "partner-pass-123",
                "sites": [str(self.site_a.pk)],
                "active": "on",
            },
            follow=True,
        )
        self.assertEqual(settings_resp.status_code, 200)
        acc = StakeholderAccount.objects.get(user__username="partner_alpha")
        self.assertEqual(list(acc.sites.values_list("id", flat=True)), [self.site_a.pk])
        self.assertEqual(acc.effective_name, "Alpha Solar Holdings")

        # Seed DGPR data on Site A (1000 kWh gen, 950 kWh net billed, tariff 4.0 -> INR 3800) and Site B (5000 kWh - unassigned!)
        today = timezone.localdate()
        inv_a = DgprInverter.objects.create(
            site=self.site_a, name="INV-A1", inverter_capacity_kw=500, total_modules=1000, module_wp_kw=0.55, is_active=True
        )
        rec_a = DgprDailyRecord.objects.create(site=self.site_a, date=today, irradiation=5.0, net_billed=950.0, is_on_time=True)
        DgprInverterGeneration.objects.create(daily_record=rec_a, inverter=inv_a, generation_kwh=1000.0, modules_cleaned=200)
        DgprSiteSetting.objects.create(site=self.site_a, tariff_inr=4.0)

        inv_b = DgprInverter.objects.create(
            site=self.site_b, name="INV-B1", inverter_capacity_kw=500, total_modules=1000, module_wp_kw=0.55, is_active=True
        )
        rec_b = DgprDailyRecord.objects.create(site=self.site_b, date=today, irradiation=5.0, net_billed=4900.0, is_on_time=True)
        DgprInverterGeneration.objects.create(daily_record=rec_b, inverter=inv_b, generation_kwh=5000.0, modules_cleaned=500)

        # Stakeholder logs in -> sees Site A + updated CEA/EPA impact (1000 kWh * 0.708 = 708.0 kg CO2, 708/21 = 34 Trees, 1000*0.5 = 500.0 kg Coal)
        self.client.force_login(acc.user)
        dash_resp = self.client.get("/")
        self.assertEqual(dash_resp.status_code, 200)
        html = dash_resp.content.decode()
        self.assertIn("Cal Dhansa", html)
        self.assertNotIn("Cal Auchandi", html)
        self.assertIn("Co2 Reduction Updated CEA Baseline (Tonnes)", html)
        self.assertIn("708.0 kg", html)
        self.assertIn("34 Trees", html)
        self.assertIn("500.0 kg", html)
        self.assertIn("5.00 kWh/m", html)
        self.assertIn("₹3,800", html)
        # Zero investor jargon or internal staff/leaderboard noise on the page
        self.assertNotIn("investor", html.lower())
        self.assertNotIn("points-ranking", html.lower())

        # Live JSON endpoint returns exact updated CEA/EPA counts
        live_resp = self.client.get(reverse("api-overview-live"))
        self.assertEqual(live_resp.status_code, 200)
        live_data = live_resp.json()
        self.assertEqual(live_data["period_impact"]["trees_count"], 34)
        self.assertEqual(live_data["period_impact"]["co2_kg"], 708.0)

        # Analytics & DPGR read-only Excel export allowed for assigned site, blocked for unassigned/write routes
        an_resp = self.client.get(reverse("analytics"))
        self.assertEqual(an_resp.status_code, 200)
        self.assertContains(an_resp, "Cal Dhansa")
        self.assertNotContains(an_resp, "Cal Auchandi")

        exp_ok = self.client.get(f"{reverse('dgpr:export-xlsx')}?site={self.site_a.pk}&month={today:%Y-%m}")
        self.assertEqual(exp_ok.status_code, 200)
        exp_blocked = self.client.get(f"{reverse('dgpr:export-xlsx')}?site={self.site_b.pk}&month={today:%Y-%m}")
        self.assertEqual(exp_blocked.status_code, 403)

        for url_name in ("checklist-form", "history", "rewards", "admin-settings", "dgpr:dashboard"):
            self.assertIn(self.client.get(reverse(url_name)).status_code, (302, 403))

        # 2. Multi-site assignment -> Radial Last-Month Tree Ring widget replaces standalone Trees box + custom period filters
        self.client.force_login(self.admin)
        self.client.post(
            reverse("admin-settings"),
            {
                "save_stakeholder": "1",
                "stakeholder_id": str(acc.pk),
                "username": "partner_alpha",
                "display_name": "Alpha Solar Holdings",
                "sites": [str(self.site_a.pk), str(self.site_b.pk)],
                "active": "on",
            },
            follow=True,
        )
        last_m_end = today.replace(day=1) - timedelta(days=1)
        last_m_rec_a = DgprDailyRecord.objects.create(site=self.site_a, date=last_m_end, irradiation=4.8, net_billed=900.0)
        DgprInverterGeneration.objects.create(daily_record=last_m_rec_a, inverter=inv_a, generation_kwh=1000.0, modules_cleaned=100)
        last_m_rec_b = DgprDailyRecord.objects.create(site=self.site_b, date=last_m_end, irradiation=5.1, net_billed=1900.0)
        DgprInverterGeneration.objects.create(daily_record=last_m_rec_b, inverter=inv_b, generation_kwh=2000.0, modules_cleaned=200)

        self.client.force_login(acc.user)
        # Default landing displays ONLY the best performing site (Cal Auchandi = 5000 kWh vs Cal Dhansa = 1000 kWh), NO comparing rings
        default_resp = self.client.get("/")
        self.assertEqual(default_resp.status_code, 200)
        default_html = default_resp.content.decode()
        self.assertNotIn('class="panel impact-ring-card"', default_html)
        self.assertIn("TOP PERFORMING SOLAR PLANT", default_html)
        self.assertIn("Cal Auchandi", default_html)

        # Explicit multi-site comparison shows the radial comparing rings card with percentile scaling over selected period
        multi_resp = self.client.get(f"/?sites={self.site_a.pk}&sites={self.site_b.pk}")
        self.assertEqual(multi_resp.status_code, 200)
        multi_html = multi_resp.content.decode()
        self.assertIn('class="panel impact-ring-card"', multi_html)
        self.assertIn("Co2 Reduction Updated CEA Baseline (Tonnes)", multi_html)
        self.assertIn("Standard Coal Savings (Tonnes)", multi_html)
        # Current month trees: Site A = round(708/21)=34, Site B = round(3540/21)=169 -> total 203
        self.assertIn('data-default-total="203"', multi_html)
        # Site B (max) fills 100% of ring, Site A fills 20%; inline value pills render on rings
        self.assertIn("100%", multi_html)
        self.assertIn("20%", multi_html)
        self.assertIn('class="impact-ring-pill"', multi_html)
        self.assertIn(">169</text>", multi_html)
        self.assertIn(">34</text>", multi_html)

        # Custom month & single-site toggle shows 3-box view without comparing rings
        cm_resp = self.client.get(f"/?sites={self.site_a.pk}&period=custom_month&custom_month={last_m_end:%Y-%m}")
        self.assertEqual(cm_resp.status_code, 200)
        cm_html = cm_resp.content.decode()
        self.assertNotIn('class="panel impact-ring-card"', cm_html)
        self.assertIn(last_m_end.strftime("%B %Y"), cm_html)

        cd_resp = self.client.get(f"/?compare=all&period=custom_days&start_date={last_m_end.isoformat()}&end_date={today.isoformat()}")
        self.assertEqual(cd_resp.status_code, 200)
        self.assertIn('class="panel impact-ring-card"', cd_resp.content.decode())

    def test_public_live_impact_endpoint_matches_stakeholder_formulas(self):
        from dgpr.models import DgprDailyRecord, DgprInverter, DgprInverterGeneration

        today = timezone.localdate()
        inv_a = DgprInverter.objects.create(
            site=self.site_a, name="INV-PUB-1", inverter_capacity_kw=500, total_modules=1000, module_wp_kw=0.55, is_active=True
        )
        rec_a = DgprDailyRecord.objects.create(site=self.site_a, date=today, irradiation=5.0, net_billed=950.0, is_on_time=True)
        DgprInverterGeneration.objects.create(daily_record=rec_a, inverter=inv_a, generation_kwh=1000.0, modules_cleaned=100)

        # Unauthenticated login-page client can fetch aggregate totals without private site leakage
        self.client.logout()
        resp = self.client.get(reverse("api-public-impact"))
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["brand"], "Talf Solar Environmental Impact")
        self.assertEqual(payload["lifetime_impact"]["gen_kwh"], 1000.0)
        self.assertEqual(payload["lifetime_impact"]["co2_kg"], 708.0)
        self.assertEqual(payload["lifetime_impact"]["coal_kg"], 500.0)
        self.assertEqual(payload["lifetime_impact"]["trees_count"], 34)
        self.assertEqual(payload["formulas"]["co2_kg_per_kwh"], 0.708)
        self.assertEqual(payload["formulas"]["coal_kg_per_kwh"], 0.5)
        self.assertEqual(payload["formulas"]["epa_co2_kg_per_tree"], 21.0)
        self.assertNotIn("Cal Dhansa", resp.content.decode())

        from django.template.loader import render_to_string

        login_resp = self.client.get(reverse("login"))
        self.assertEqual(login_resp.status_code, 200)
        login_html = login_resp.content.decode()
        self.assertIn("Welcome back", login_html)
        self.assertNotIn("ts-live-panel", login_html)
        self.assertNotIn("india-site-map", login_html)

        led_html = render_to_string("components/environmental_led_panel.html")
        self.assertIn("TALF SOLAR ENVIRONMENTAL IMPACT", led_html)
        self.assertIn('data-ts-live-url="/api/public-impact/"', led_html)
        self.assertIn("GENERATION", led_html)
        self.assertIn("COAL SAVING", led_html)
        self.assertIn("CO₂ REDUCED (CEA)", led_html)
        self.assertIn("TREES PLANTED (U.S. EPA)", led_html)
        self.assertLess(led_html.index("GENERATION"), led_html.index("COAL SAVING"))
        self.assertLess(led_html.index("COAL SAVING"), led_html.index("CO₂ REDUCED (CEA)"))
        self.assertLess(led_html.index("CO₂ REDUCED (CEA)"), led_html.index("TREES PLANTED (U.S. EPA)"))
        self.assertNotIn("UPDATED EVERY 30s", led_html)
        self.assertNotIn("ts-live-badge", led_html)
        self.assertNotIn("SOLAR O&amp;M", led_html)


class PerformanceOptimizationTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser("perfadmin", "perf@example.com", "secret")
        self.site = Site.objects.create(name="Perf Solar Plant", active=True)
        self.op = User.objects.create_user("perfop", password="secret")
        UserSite.objects.create(user=self.op, site=self.site)
        SiteIncharge.objects.create(site=self.site, name="Perf Incharge", active=True)
        self.tmpl = ChecklistTemplate.objects.create(name="Perf Checklist", version=1, category="General")
        ChecklistItem.objects.create(template=self.tmpl, checkpoint_no=1, description="Check 1", answer_type="boolean")
        SiteChecklist.objects.create(site=self.site, template=self.tmpl, position=1, active=True)

    def test_session_activity_writes_are_throttled_for_rapid_clicks(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        self.client.force_login(self.admin)
        # First request initializes _last_activity_ts
        self.assertEqual(self.client.get("/executive-summary/").status_code, 200)
        # Immediate second request within 60s should perform 0 write queries
        with CaptureQueriesContext(connection) as ctx:
            resp = self.client.get("/executive-summary/")
        self.assertEqual(resp.status_code, 200)
        writes = [q["sql"] for q in ctx if not q["sql"].lstrip().startswith("SELECT")]
        self.assertEqual(writes, [])

    def test_analytics_cache_and_signal_invalidation(self):
        from django.core.cache import cache
        from django.db import connection
        from django.test import override_settings
        from django.test.utils import CaptureQueriesContext
        from dgpr.models import DgprDailyRecord, DgprInverter, DgprInverterGeneration
        from dgpr.services.analytics import build_solar_analytics_payload

        inv = DgprInverter.objects.create(
            site=self.site, sr_no=1, name="INV-1", inverter_capacity_kw=320, total_modules=800, is_active=True
        )
        today = timezone.localdate()
        rec = DgprDailyRecord.objects.create(site=self.site, date=today, irradiation=5.5, net_billed=1000.0, is_on_time=True)
        DgprInverterGeneration.objects.create(daily_record=rec, inverter=inv, generation_kwh=1050.0, modules_cleaned=50)

        cache.clear()
        with override_settings(ANALYTICS_CACHE_SECONDS=30):
            first = build_solar_analytics_payload(self.admin, range_days=30)
            self.assertEqual(first["summary"]["gen_mwh"], 1.05)

            with CaptureQueriesContext(connection) as ctx:
                second = build_solar_analytics_payload(self.admin, range_days=30)
            # Only Site list lookup runs before cache hit
            self.assertLessEqual(len(ctx), 1)
            self.assertEqual(second["summary"]["gen_mwh"], 1.05)

            # Updating generation invalidates analytics cache automatically via post_save signal
            ig = rec.inverter_generations.first()
            ig.generation_kwh = 2050.0
            ig.save()
            refreshed = build_solar_analytics_payload(self.admin, range_days=30)
            self.assertEqual(refreshed["summary"]["gen_mwh"], 2.05)

    def test_history_pagination_renders_second_page(self):
        base_day = date(2026, 10, 1)
        for offset in range(55):
            Submission.objects.create(
                site=self.site,
                template=self.tmpl,
                submitted_by=self.op,
                checklist_date=base_day + timedelta(days=offset),
                is_on_time=True,
            )
        self.client.force_login(self.admin)
        p1 = self.client.get("/history/")
        self.assertEqual(p1.status_code, 200)
        self.assertContains(p1, "Page 1 / 2")
        p2 = self.client.get("/history/?page=2")
        self.assertEqual(p2.status_code, 200)
        self.assertContains(p2, "Page 2 / 2")

    def test_sync_backup_db_safety_guards(self):
        from django.core.management import CommandError, call_command

        with self.assertRaises(CommandError):
            call_command("sync_backup_db", source_url="", target_url="")

        same = "postgresql://user:pass@aws-0-ap-south-1.pooler.supabase.com:5432/postgres"
        with self.assertRaises(CommandError):
            call_command("sync_backup_db", source_url=same, target_url=same)

    def test_repeated_issue_alerts_render_and_toggle_for_admin_and_operator(self):
        item = self.tmpl.items.first()
        today = timezone.localdate()
        for offset in range(3):
            sub = Submission.objects.create(
                site=self.site,
                template=self.tmpl,
                submitted_by=self.op,
                checklist_date=today - timedelta(days=offset),
                is_on_time=True,
            )
            Answer.objects.create(submission=sub, item=item, value="NO")

        first_dt_str = (today - timedelta(days=2)).strftime("%d %b %Y")
        self.client.force_login(self.admin)
        admin_resp = self.client.get("/")
        self.assertEqual(admin_resp.status_code, 200)
        self.assertContains(admin_resp, "3 days in a row")
        self.assertContains(admin_resp, f"Checklist: <strong style=\"color:var(--ink);\">{self.tmpl.name}</strong>")
        self.assertContains(admin_resp, "Flagging: Non-Op / Abnormal: NO")
        self.assertContains(admin_resp, f"First flagged: {first_dt_str}")

        self.client.force_login(self.op)
        op_resp = self.client.get("/")
        self.assertEqual(op_resp.status_code, 200)
        self.assertContains(op_resp, "3 days in a row")
        self.assertContains(op_resp, f"Checklist: <strong style=\"color:var(--ink);\">{self.tmpl.name}</strong>")
        self.assertContains(op_resp, "Flagging: Non-Op / Abnormal: NO")
        self.assertContains(op_resp, f"First flagged: {first_dt_str}")

        toggle_resp = self.client.post(
            "/alerts/toggle/",
            {
                "site_id": str(self.site.id),
                "template_name": self.tmpl.name,
                "item_label": "Check 1",
                "status": "1",
            },
        )
        self.assertEqual(toggle_resp.status_code, 302)
        op_after = self.client.get("/")
        self.assertContains(op_after, "Check 1")


class InverterMatrixChecklistWorkflowTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser("matadmin", "mat@example.com", "secret")
        self.site = Site.objects.create(name="DL4 Dhansa", company="Talf Energy Pvt Ltd", location="Delhi")
        self.op = User.objects.create_user("matop", password="secret")
        UserSite.objects.create(user=self.op, site=self.site)
        SiteIncharge.objects.create(site=self.site, name="Matrix Filler", active=True)
        GlobalSettings.objects.create(deadline=time(23, 59))

    def _build_workbook_bytes(self, num_inverters=8):
        from io import BytesIO
        from openpyxl import Workbook

        wb = Workbook()
        wb.remove(wb.active)

        for idx in range(1, num_inverters + 1):
            ws = wb.create_sheet(f"INVERTER {idx}" if idx > 1 else "INVERTER1")
            ws.merge_cells("A1:G1")
            ws["A1"] = "DL4 Dhansa"
            ws.merge_cells("A2:G2")
            ws["A2"] = "Agrivoltaics (Single Axis Tracker)"
            ws.merge_cells("A3:G3")
            ws["A3"] = f"Inverter No.{idx}"
            ws.append([
                "Inverter Input No.",
                "MPPT No.",
                "Total Modules Connected (nos)",
                "Module Capacity (KW)",
                "Connected Capacity (KW)",
                "String Configuration",
                "Status",
            ])
            pv_count = 4 if idx % 2 == 1 else 6
            for p in range(1, pv_count + 1):
                is_zero = (idx == 2 and p == 5)
                mods = None if is_zero else (28 if p % 2 == 1 else 56)
                row_num = 4 + p
                ws.append([
                    f"PV{p}",
                    (p + 1) // 2,
                    mods,
                    0.55,
                    f"=D{row_num}*C{row_num}" if mods else 0,
                    "Series" if (mods == 28) else "Parallel",
                    None,
                ])
            if pv_count >= 2:
                ws.merge_cells("B5:B6")

        hws = wb.create_sheet("Healthiness Check")
        hws.merge_cells("A1:G1")
        hws["A1"] = "DL4 Dhansa"
        hws.merge_cells("A2:G2")
        hws["A2"] = "Agrivoltaics (Single Axis Tracker)"
        hws.append([
            "Inverter No",
            "Total Modules Connected (nos)",
            "Module Capacity (KW)",
            "Connected Capacity (KW)",
            "Status",
            "Faults If Any (Describe Fault)",
            "Fault Frequency in a day",
        ])
        for idx in range(1, num_inverters + 1):
            hws.append([f"Inverter {idx}", 140, 0.55, 77.0, None, None, None])

        from openpyxl.worksheet.datavalidation import DataValidation
        dv_health = DataValidation(
            type="list",
            formula1='"Healthy,Non-Operational,Operational with Alarms/Faults"',
            allow_blank=True,
        )
        hws.add_data_validation(dv_health)
        dv_health.add(f"E4:E{3 + num_inverters}")

        out = BytesIO()
        wb.save(out)
        return out.getvalue()

    def test_upload_edit_healthiness_first_7_inverter_pages_and_excel_exports(self):
        import json
        from io import BytesIO
        from openpyxl import load_workbook

        # 1. Admin uploads 8-inverter + Healthiness workbook via separate Inverter Matrix uploader
        self.client.force_login(self.admin)
        wb_bytes = self._build_workbook_bytes(num_inverters=8)
        upload = SimpleUploadedFile(
            "Dhansa_Inverters.xlsx",
            wb_bytes,
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        up_resp = self.client.post(
            reverse("manage-checklists"),
            {
                "upload_mode": "inverter_matrix",
                "template_name": "Dhansa Inverter Matrix",
                "file": upload,
                "create_healthiness": "on",
                "assign_to_sites": [str(self.site.pk)],
            },
            follow=True,
        )
        self.assertEqual(up_resp.status_code, 200)

        matrix_tmpl = ChecklistTemplate.objects.get(
            name="Dhansa Inverter Matrix",
            template_kind=ChecklistTemplate.TemplateKind.INVERTER_MATRIX,
        )
        health_tmpl = ChecklistTemplate.objects.get(
            name="Dhansa Inverter Matrix - Healthiness Check",
            template_kind=ChecklistTemplate.TemplateKind.HEALTHINESS,
        )
        status_item = health_tmpl.items.filter(description__endswith="Status").first()
        self.assertIsNotNone(status_item)
        self.assertEqual(
            status_item.get_choices_list(),
            ["Healthy", "Non-Operational", "Operational with Alarms/Faults"],
        )
        sc_health = SiteChecklist.objects.get(site=self.site, template=health_tmpl)
        sc_matrix = SiteChecklist.objects.get(site=self.site, template=matrix_tmpl)
        self.assertLess(sc_health.position, sc_matrix.position)

        # Standard settings shortcut lists the uploaded Matrix template
        settings_resp = self.client.get(reverse("admin-settings"))
        self.assertContains(settings_resp, "Dhansa Inverter Matrix")

        # 2. Admin editor page seeds matrix-spec-seed as a JSON object (not double-encoded string)
        edit_get = self.client.get(reverse("edit-checklist-template", args=[matrix_tmpl.pk]))
        self.assertEqual(edit_get.status_code, 200)
        edit_html = edit_get.content.decode()
        seed_start = edit_html.index('<script id="matrix-spec-seed" type="application/json">') + len('<script id="matrix-spec-seed" type="application/json">')
        seed_end = edit_html.index("</script>", seed_start)
        seeded_obj = json.loads(edit_html[seed_start:seed_end])
        self.assertIsInstance(seeded_obj, dict)
        self.assertEqual(len(seeded_obj["inverters"]), 8)

        # Admin edits Matrix: increase PVs on Inverter 1 & explicitly toggle PV1 on Inverter 1 to Spare
        spec = dict(matrix_tmpl.matrix_spec)
        spec["inverters"][0]["rows"][0]["is_spare"] = True
        spec["inverters"][0]["rows"].append({
            "pv_no": 5,
            "pv_label": "PV5",
            "mppt_no": "3",
            "modules": 28,
            "module_kw": 0.55,
            "connected_kw": 15.4,
            "string_config": "Series",
            "is_spare": False,
        })
        edit_resp = self.client.post(
            reverse("edit-checklist-template", args=[matrix_tmpl.pk]),
            {
                "template_name": matrix_tmpl.name,
                "template_active": "on",
                f"sc_position_{sc_matrix.id}": str(sc_matrix.position),
                f"sc_active_{sc_matrix.id}": "on",
                "matrix_payload": json.dumps(spec),
            },
            follow=True,
        )
        self.assertEqual(edit_resp.status_code, 200)
        matrix_tmpl.refresh_from_db()
        self.assertTrue(matrix_tmpl.matrix_spec["inverters"][0]["rows"][0]["is_spare"])
        self.assertEqual(len(matrix_tmpl.matrix_spec["inverters"][0]["rows"]), 5)

        # 3. Operator sees Healthiness Check #1 ready and Matrix #2 waiting until #1 is filled
        self.client.force_login(self.op)
        dash_before = self.client.get(reverse("dashboard")).content.decode()
        self.assertIn("Dhansa Inverter Matrix - Healthiness Check", dash_before)
        self.assertIn("Dhansa Inverter Matrix", dash_before)

        blocked_resp = self.client.get(f"{reverse('checklist-form')}?template_id={matrix_tmpl.pk}", follow=True)
        self.assertContains(blocked_resp, "not currently available")

        # Submit Healthiness Check #1 using exact extracted dropdown choice
        h_post = {"template_id": str(health_tmpl.pk), "remarks": "Healthiness verified"}
        for item in health_tmpl.items.filter(active=True):
            if item.answer_type == ChecklistItem.AnswerType.CHOICES:
                h_post[f"item_{item.id}"] = item.get_choices_list()[0]
            elif item.answer_type == ChecklistItem.AnswerType.NUMBER:
                h_post[f"item_{item.id}"] = "0"
            else:
                h_post[f"item_{item.id}"] = ""
        h_prev = self.client.post(f"{reverse('checklist-form')}?template_id={health_tmpl.pk}", h_post)
        self.assertEqual(h_prev.status_code, 200)
        self.client.post(
            f"{reverse('finalize-checklist')}?template_id={health_tmpl.pk}",
            {"confirm_lockin": "yes", "filled_by": "Matrix Filler"},
        )

        # 4. Now Inverter Matrix opens as a 2-page 7-inverter table UI (Page 1: Inv 1-7, Page 2: Inv 8)
        m_get = self.client.get(f"{reverse('checklist-form')}?template_id={matrix_tmpl.pk}")
        self.assertEqual(m_get.status_code, 200)
        m_html = m_get.content.decode()
        self.assertIn("Page 1 of 2 · Inverters 1–7", m_html)
        self.assertIn("Page 2 of 2 · Inverters 8–8", m_html)
        self.assertIn("matrix-spare-pill", m_html)

        # Spare cells should NOT have <select name="item_..."> dropdowns; active cells should
        inv1_pv1_id = matrix_tmpl.matrix_spec["inverters"][0]["rows"][0]["item_id"]
        inv2_pv5_id = matrix_tmpl.matrix_spec["inverters"][1]["rows"][4]["item_id"]
        inv1_pv2_id = matrix_tmpl.matrix_spec["inverters"][0]["rows"][1]["item_id"]
        self.assertNotIn(f'name="item_{inv1_pv1_id}"', m_html)
        self.assertNotIn(f'name="item_{inv2_pv5_id}"', m_html)
        self.assertIn(f'name="item_{inv1_pv2_id}"', m_html)

        # Submit active matrix cells (tamper test: even if POST sends Operational for Spare item, server locks it as Spare)
        m_post = {"template_id": str(matrix_tmpl.pk), "remarks": "All inverters checked", f"item_{inv1_pv1_id}": "Operational"}
        for inv in matrix_tmpl.matrix_spec["inverters"]:
            for r in inv["rows"]:
                if not r["is_spare"]:
                    iid = r["item_id"]
                    if iid == inv1_pv2_id:
                        m_post[f"item_{iid}"] = "Non Operational"
                        m_post[f"comment_{iid}"] = "MC4 connector burnt"
                    else:
                        m_post[f"item_{iid}"] = "Operational"

        prev_resp = self.client.post(f"{reverse('checklist-form')}?template_id={matrix_tmpl.pk}", m_post)
        self.assertEqual(prev_resp.status_code, 200)
        self.assertIn("Page 1 of 2 · Inverters 1–7", prev_resp.content.decode())
        self.assertIn("Non Operational", prev_resp.content.decode())

        fin_resp = self.client.post(
            f"{reverse('finalize-checklist')}?template_id={matrix_tmpl.pk}",
            {"confirm_lockin": "yes", "filled_by": "Matrix Filler"},
            follow=True,
        )
        self.assertEqual(fin_resp.status_code, 200)

        matrix_sub = Submission.objects.get(site=self.site, template=matrix_tmpl)
        self.assertEqual(Answer.objects.get(submission=matrix_sub, item_id=inv1_pv1_id).value, "Spare")
        self.assertEqual(Answer.objects.get(submission=matrix_sub, item_id=inv2_pv5_id).value, "Spare")
        fault_ans = Answer.objects.get(submission=matrix_sub, item_id=inv1_pv2_id)
        self.assertEqual(fault_ans.value, "Non Operational")
        self.assertEqual(fault_ans.comment, "MC4 connector burnt")

        # 5. Daily & Monthly Downloads: EXACT inverter tabs, NO Healthiness Check worksheet
        daily_resp = self.client.get(reverse("operator-excel-review", args=[matrix_sub.pk]))
        self.assertEqual(daily_resp.status_code, 200)
        daily_wb = load_workbook(BytesIO(daily_resp.content))
        self.assertEqual(len(daily_wb.sheetnames), 8)
        self.assertFalse(any("healthiness" in s.lower() for s in daily_wb.sheetnames))
        self.assertEqual(daily_wb["INVERTER1"]["G5"].value, "Spare")
        self.assertEqual(daily_wb["INVERTER1"]["G6"].value, "Non Operational")
        self.assertEqual(daily_wb["INVERTER1"]["E6"].value, "=C6*D6")

        today = timezone.localdate()
        month_resp = self.client.get(
            f"{reverse('operator-monthly-export', args=['xlsx'])}?month={today:%Y-%m}&inverter_workbook=1"
        )
        self.assertEqual(month_resp.status_code, 200)
        month_wb = load_workbook(BytesIO(month_resp.content))
        self.assertEqual(len(month_wb.sheetnames), 8)
        self.assertFalse(any("healthiness" in s.lower() for s in month_wb.sheetnames))
        day_col = 7 + (today.day - 1)
        self.assertEqual(month_wb["INVERTER1"].cell(5, day_col).value, "Spare")
        self.assertEqual(month_wb["INVERTER1"].cell(6, day_col).value, "Non Operational")

    def test_hero_pill_moved_and_midmonth_replace_preserves_old_and_new_monthly_exports(self):
        from io import BytesIO
        from openpyxl import load_workbook

        # 1. User dashboard keeps hero strictly plant-related and places checklist count in Daily Progress card
        self.client.force_login(self.admin)
        wb1_bytes = self._build_workbook_bytes(num_inverters=2)
        self.client.post(
            reverse("manage-checklists"),
            {
                "upload_mode": "inverter_matrix",
                "template_name": "Dhansa Matrix Alpha",
                "file": SimpleUploadedFile("alpha.xlsx", wb1_bytes, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
                "create_healthiness": "on",
                "assign_to_sites": [str(self.site.pk)],
            },
        )
        old_matrix = ChecklistTemplate.objects.get(name="Dhansa Matrix Alpha", template_kind=ChecklistTemplate.TemplateKind.INVERTER_MATRIX)
        old_health = ChecklistTemplate.objects.get(name="Dhansa Matrix Alpha - Healthiness Check")

        self.client.force_login(self.op)
        dash_html = self.client.get(reverse("dashboard")).content.decode()
        hero_section = dash_html[dash_html.index('class="site-banner plant-hero"'):dash_html.index('class="operator-hub-grid"')]
        progress_section = dash_html[dash_html.index('1 · DAILY CHECKLIST PROGRESS'):dash_html.index('class="operator-main-layout"')]
        self.assertNotIn("Checklists Today", hero_section)
        self.assertIn("0 / 2 Checklists Today", progress_section)

        # Operator records a Day 1 submission under old_matrix (preserving it in DB)
        today = timezone.localdate()
        day1 = today.replace(day=1)
        old_sub = Submission.objects.create(
            site=self.site,
            template=old_matrix,
            submitted_by=self.op,
            checklist_date=day1,
            signer_name="Matrix Filler",
            is_on_time=True,
        )
        old_answers = [
            Answer(
                submission=old_sub,
                item=it,
                value="Spare" if not it.required else "Operational",
            )
            for it in old_matrix.items.filter(active=True)
        ]
        Answer.objects.bulk_create(old_answers)

        # 2. Mid-month Admin uploads new Matrix workbook with Replace & Save selecting old_matrix
        self.client.force_login(self.admin)
        wb2_bytes = self._build_workbook_bytes(num_inverters=3)
        rep_resp = self.client.post(
            reverse("manage-checklists"),
            {
                "upload_mode": "inverter_matrix",
                "template_name": "Dhansa Matrix Beta",
                "file": SimpleUploadedFile("beta.xlsx", wb2_bytes, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
                "create_healthiness": "on",
                "replace_template_ids": [str(old_matrix.pk)],
            },
            follow=True,
        )
        self.assertEqual(rep_resp.status_code, 200)

        new_matrix = ChecklistTemplate.objects.get(name="Dhansa Matrix Beta", template_kind=ChecklistTemplate.TemplateKind.INVERTER_MATRIX)
        old_matrix.refresh_from_db()
        old_health.refresh_from_db()
        self.assertFalse(old_matrix.active)
        self.assertEqual(old_matrix.superseded_by_id, new_matrix.pk)
        self.assertFalse(old_health.active)
        self.assertTrue(SiteChecklist.objects.filter(site=self.site, template=new_matrix, active=True).exists())
        self.assertFalse(SiteChecklist.objects.filter(site=self.site, template=old_matrix, active=True).exists())
        # Old submission and answers are completely preserved in DB
        self.assertTrue(Submission.objects.filter(pk=old_sub.pk).exists())
        self.assertEqual(Answer.objects.filter(submission=old_sub).count(), len(old_answers))

        # Record a submission under the new matrix on today
        new_sub = Submission.objects.create(
            site=self.site,
            template=new_matrix,
            submitted_by=self.op,
            checklist_date=today,
            signer_name="Matrix Filler",
            is_on_time=True,
        )
        Answer.objects.bulk_create([
            Answer(submission=new_sub, item=it, value="Spare" if not it.required else "Non Operational")
            for it in new_matrix.items.filter(active=True)
        ])

        # 3. History shows both New Version & Old Version monthly download buttons and exports separate labeled workbooks
        hist_html = self.client.get(reverse("history")).content.decode()
        self.assertIn("New Version (Month)", hist_html)
        self.assertIn("Old Version (Month)", hist_html)

        old_resp = self.client.get(
            f"{reverse('export-monthly', args=['xlsx'])}?site={self.site.pk}&month={today:%Y-%m}&version_scope=old"
        )
        self.assertEqual(old_resp.status_code, 200)
        self.assertIn("Old_Version", old_resp["Content-Disposition"])
        old_wb = load_workbook(BytesIO(old_resp.content))
        self.assertEqual(len(old_wb.sheetnames), 2)
        self.assertIn("Old Version", str(old_wb["INVERTER1"]["A3"].value))
        self.assertEqual(old_wb["INVERTER1"].cell(5, 7).value, "Operational")

        new_resp = self.client.get(
            f"{reverse('export-monthly', args=['xlsx'])}?site={self.site.pk}&month={today:%Y-%m}&version_scope=new"
        )
        self.assertEqual(new_resp.status_code, 200)
        self.assertIn("New_Version", new_resp["Content-Disposition"])
        new_wb = load_workbook(BytesIO(new_resp.content))
        self.assertEqual(len(new_wb.sheetnames), 3)
        self.assertIn("New Version", str(new_wb["INVERTER1"]["A3"].value))
        self.assertEqual(new_wb["INVERTER1"].cell(5, 7 + (today.day - 1)).value, "Non Operational")

    def test_monthly_exports_sequential_dates_units_and_pdf_status_spacing(self):
        from checklist.services.exports import (
            _format_checklist_value,
            _format_pdf_status,
            build_monthly_workbook_preview,
        )

        self.assertEqual(_format_pdf_status("Non-Functional"), "Non Functional")
        self.assertEqual(_format_pdf_status("Non-Operational"), "Non Operational")

        std_tmpl = ChecklistTemplate.objects.create(name="Trafo Daily", category="Transformers", version=1)
        num_item = ChecklistItem.objects.create(
            template=std_tmpl,
            section="Winding",
            checkpoint_no=1,
            description="Winding Temp",
            standard="Max 85 °C",
            answer_type=ChecklistItem.AnswerType.NUMBER,
            unit="°C",
            position=1,
        )
        st_item = ChecklistItem.objects.create(
            template=std_tmpl,
            section="Cooling",
            checkpoint_no=2,
            description="Fan Status",
            answer_type=ChecklistItem.AnswerType.CHOICES,
            choices="Operational,Non-Functional",
            position=2,
        )
        self.assertEqual(_format_checklist_value("72", num_item), "72 °C")

        sub = Submission.objects.create(
            site=self.site,
            template=std_tmpl,
            submitted_by=self.op,
            checklist_date=date(2026, 12, 1),
            is_on_time=True,
        )
        Answer.objects.create(submission=sub, item=num_item, value="72")
        Answer.objects.create(submission=sub, item=st_item, value="Non-Functional")

        preview = build_monthly_workbook_preview([sub], self.site, date(2026, 12, 1), date(2026, 12, 3))
        sheet = preview["sheets"][0]
        self.assertEqual(sheet["day_headers"], ["Dec-1", "Dec-2", "Dec-3"])
        self.assertEqual(sheet["rows"][0]["cells"][0]["val"], "72 °C")

        self.client.force_login(self.admin)
        pdf_resp = self.client.get(
            f"{reverse('export-monthly', args=['pdf'])}?site={self.site.pk}&month=2026-12"
        )
        self.assertEqual(pdf_resp.status_code, 200)
        self.assertTrue(pdf_resp.content.startswith(b"%PDF"))

    def test_replace_site_incharge_transfers_data_and_deactivates_or_deletes(self):
        from dgpr.models import DgprDailyRecord

        self.client.force_login(self.admin)
        settings_resp = self.client.get(reverse("admin-settings"))
        self.assertEqual(settings_resp.status_code, 200)
        self.assertContains(settings_resp, "openReplaceInchargeBtn")
        self.assertContains(settings_resp, 'id="replaceInchargeModal"')

        other_site = Site.objects.create(name="Other Plant", active=True)
        tmpl = ChecklistTemplate.objects.create(name="Replace Incharge Test", version=1)
        old_inc = SiteIncharge.objects.create(site=self.site, name="Old Incharge", active=True)
        other_inc = SiteIncharge.objects.create(site=other_site, name="Old Incharge", active=True)

        sub_site = Submission.objects.create(
            site=self.site,
            template=tmpl,
            submitted_by=self.admin,
            checklist_date=date(2026, 12, 10),
            signer_name="Old Incharge",
        )
        sub_other = Submission.objects.create(
            site=other_site,
            template=tmpl,
            submitted_by=self.admin,
            checklist_date=date(2026, 12, 10),
            signer_name="Old Incharge",
        )
        dgpr_site = DgprDailyRecord.objects.create(
            site=self.site, date=date(2026, 12, 10), net_billed=100.0, filled_by="Old Incharge"
        )
        dgpr_other = DgprDailyRecord.objects.create(
            site=other_site, date=date(2026, 12, 10), net_billed=100.0, filled_by="Old Incharge"
        )

        # 1. Replace & mark previous incharge as inactive
        resp_deact = self.client.post(
            reverse("admin-settings"),
            {
                "replace_incharge": "1",
                "replace_incharge_id": str(old_inc.pk),
                "replace_mode": "deactivate",
                "site": str(self.site.pk),
                "name": "New Incharge",
                "site_description": "Day shift lead",
            },
        )
        self.assertEqual(resp_deact.status_code, 302)
        old_inc.refresh_from_db()
        self.assertFalse(old_inc.active)
        new_inc = SiteIncharge.objects.get(site=self.site, name="New Incharge")
        self.assertTrue(new_inc.active)

        sub_site.refresh_from_db()
        dgpr_site.refresh_from_db()
        sub_other.refresh_from_db()
        dgpr_other.refresh_from_db()
        self.assertEqual(sub_site.signer_name, "New Incharge")
        self.assertEqual(dgpr_site.filled_by, "New Incharge")
        # Other site untouched
        self.assertEqual(sub_other.signer_name, "Old Incharge")
        self.assertEqual(dgpr_other.filled_by, "Old Incharge")
        self.assertTrue(SiteIncharge.objects.filter(pk=other_inc.pk, active=True).exists())

        # 2. Replace & remove previous incharge permanently
        resp_del = self.client.post(
            reverse("admin-settings"),
            {
                "replace_incharge": "1",
                "replace_incharge_id": str(new_inc.pk),
                "replace_mode": "delete",
                "site": str(self.site.pk),
                "name": "Final Incharge",
                "site_description": "",
            },
        )
        self.assertEqual(resp_del.status_code, 302)
        self.assertFalse(SiteIncharge.objects.filter(pk=new_inc.pk).exists())
        self.assertTrue(SiteIncharge.objects.filter(site=self.site, name="Final Incharge", active=True).exists())
        sub_site.refresh_from_db()
        dgpr_site.refresh_from_db()
        self.assertEqual(sub_site.signer_name, "Final Incharge")
        self.assertEqual(dgpr_site.filled_by, "Final Incharge")

    def test_remove_incharge_marks_inactive_and_renders_below_active_users(self):
        from .models import SiteIncharge

        active_inc = SiteIncharge.objects.create(site=self.site, name="Active Person", active=True)
        removed_inc = SiteIncharge.objects.create(site=self.site, name="Removed Person", active=True)

        self.client.force_login(self.admin)
        resp = self.client.post(
            reverse("admin-settings"),
            {"delete_incharge": "1", "incharge_id": str(removed_inc.pk)},
        )
        self.assertEqual(resp.status_code, 302)
        removed_inc.refresh_from_db()
        self.assertFalse(removed_inc.active)

        html = self.client.get(reverse("admin-settings")).content.decode("utf-8")
        self.assertIn("2 Assigned", html)
        self.assertIn("incharge-row-inactive", html)
        table_html = html[html.index("<th>Access Mode</th>"):]
        self.assertIn("Removed Person", table_html)
        self.assertLess(table_html.index("Active Person"), table_html.index("Removed Person"))

        # Restore back to active
        resp_restore = self.client.post(
            reverse("admin-settings"),
            {"restore_incharge": "1", "incharge_id": str(removed_inc.pk)},
        )
        self.assertEqual(resp_restore.status_code, 302)
        removed_inc.refresh_from_db()
        self.assertTrue(removed_inc.active)

        # Remove again and test permanent delete
        self.client.post(
            reverse("admin-settings"),
            {"delete_incharge": "1", "incharge_id": str(removed_inc.pk)},
        )
        self.client.post(
            reverse("admin-settings"),
            {"permanent_delete_incharge": "1", "incharge_id": str(removed_inc.pk)},
        )
        self.assertFalse(SiteIncharge.objects.filter(pk=removed_inc.pk).exists())
        self.assertTrue(SiteIncharge.objects.filter(pk=active_inc.pk, active=True).exists())



















